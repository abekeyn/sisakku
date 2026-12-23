# -*- coding: utf-8 -*-
"""名刺の管理（データの読み書きと、重複さがし・書き出し）。画面は lib/meishi_ui.py。

- 人（contacts）と名刺（contact_cards）は別。名刺が替わっても人は1件のまま
- 写真は取り込んだ瞬間に下書きとして保存し、確認して「保存」したものだけが一覧に出る
- 名刺の内容で、顧客の住所などを書き換えることはしない（会社の住所と配送先は違うことがある）
- 消すときはまずゴミ箱へ。TRASH_DAYS 日たったら画像も含めて完全に消す
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps
from sqlalchemy import delete, func, insert, select, update

from . import db, logic, meishi_read, meishi_store

TRASH_DAYS = 30
JST = ZoneInfo("Asia/Tokyo")
FIELDS = meishi_read.FIELDS
LABELS = {"name": "氏名", "kana": "フリガナ", "company": "会社名", "department": "部署", "title": "役職",
          "tel": "電話", "mobile": "携帯", "email": "メール", "zip": "郵便番号", "address": "住所", "url": "ホームページ"}
# 会社が変わったら、前の会社のものが残らないように、空欄でもまとめて入れ替える項目
_COMPANY_FIELDS = ("company", "department", "title", "tel", "email", "zip", "address", "url")
PRESET_TAGS = ["飲食店", "宿泊", "小売", "農業", "資材・機械", "行政", "金融", "その他"]

C, K, L = db.contacts, db.contact_cards, db.contact_logs


def _now() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def tags_of(raw) -> list[str]:
    try:
        v = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _tags_json(tags) -> str:
    return json.dumps(list(dict.fromkeys(t.strip() for t in tags or [] if t and t.strip())), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 写真
# ---------------------------------------------------------------------------
def shrink(data: bytes, side: int, limit: int) -> bytes:
    """向きを直し、長い辺を side まで縮め、limit バイト以下のJPEGにする（撮影場所などの付帯情報は残さない）。"""
    try:
        im = Image.open(io.BytesIO(data))
        im.draft("RGB", (side * 2, side * 2))          # 大きな写真でも、メモリを使いすぎずに開く
        im = ImageOps.exif_transpose(im).convert("RGB")
    except Exception as e:  # noqa: BLE001  壊れた画像や、画像でないファイル
        raise meishi_store.StoreError("写真として開けませんでした。JPEGかPNGの写真を選んでください。") from e
    while True:
        im.thumbnail((side, side), Image.Resampling.LANCZOS)
        for q in (88, 78, 68, 58):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=q, optimize=True)
            if buf.tell() <= limit:
                return buf.getvalue()
        side = int(side * .85)


def _new_path() -> str:
    return f"{datetime.now(JST):%Y}/{uuid.uuid4().hex}.jpg"


def _store_photo(data: bytes) -> str:
    path = _new_path()
    meishi_store.put(path, shrink(data, 1600, 200_000))
    return path


def add_draft(front: bytes, back: bytes | None, exchanged_on: str, place: str, tags, note: str) -> int | None:
    """写真を下書きとして保存する。前に取り込んだ写真と同じなら、何もせず None を返す。"""
    h = hashlib.sha256(front).hexdigest()
    with db._reading() as c:
        if c.execute(select(K.c.id).where(K.c.src_hash == h)).first():
            return None
    paths = []
    try:
        paths.append(_store_photo(front))
        paths.append(_store_photo(back) if back else "")
        with db.get_engine().begin() as c:
            cid = c.execute(insert(K).values(
                front_path=paths[0], back_path=paths[1], src_hash=h, exchanged_on=exchanged_on, place=place.strip(),
                tags=_tags_json(tags), note=note.strip(), status="draft", is_current=0, created_at=_now(),
            )).inserted_primary_key[0]
    except Exception:
        _drop_photos(paths)              # 記録できなかった写真を置き場に残さない
        raise
    db.clear_cache("cards")
    return cid


def _drop_photos(paths) -> None:
    try:
        meishi_store.delete([p for p in paths if p])
    except meishi_store.StoreError:
        pass


def read_card(card_id: int) -> str:
    """下書きの写真を読み取って、結果を記録する。失敗したら理由を返す（写真は残る）。成功なら空文字。"""
    card = get_card(card_id)
    if not card:
        return "この名刺は見つかりません。"
    try:
        images = [meishi_store.get(p) for p in (card["front_path"], card["back_path"]) if p]
        if not images or None in images:
            raise meishi_store.StoreError("写真が見つかりません。")
        got = meishi_read.read(images)
        vals = {"raw_text": got["text"], "read_error": "",
                "read_json": json.dumps({"fields": got["fields"], "checks": got["checks"]}, ensure_ascii=False)}
        err = ""
    except (meishi_read.ReadError, meishi_store.StoreError) as e:
        err = str(e)
        vals = {"read_error": err}
    _update_card(card_id, vals)
    return err


def _update_card(card_id: int, vals: dict) -> None:
    with db.get_engine().begin() as c:
        c.execute(update(K).where(K.c.id == card_id).values(**vals))
    db.clear_cache("cards")


def rotate_photo(card_id: int, which: str) -> None:
    """写真を右へ90度回して保存し直す。which は front_path か back_path。"""
    card = get_card(card_id)
    data = meishi_store.get(card[which])
    if data is None:
        raise meishi_store.StoreError("写真が見つかりません。")
    buf = io.BytesIO()
    Image.open(io.BytesIO(data)).transpose(Image.Transpose.ROTATE_270).save(buf, "JPEG", quality=88)
    new = _new_path()
    meishi_store.put(new, shrink(buf.getvalue(), 1600, 200_000))
    _update_card(card_id, {which: new})
    _drop_photos([card[which]])


def join_as_back(card_id: int, front_card_id: int) -> None:
    """別々に取り込まれた下書き2枚を、1枚の名刺の表と裏にする。"""
    with db.get_engine().begin() as c:
        rows = {r["id"]: r for r in c.execute(select(K).where(K.c.id.in_([card_id, front_card_id]),
                                                              K.c.status == "draft")).mappings()}
        if len(rows) != 2 or rows[card_id]["back_path"] or rows[front_card_id]["back_path"]:
            raise meishi_store.StoreError("この2枚は、表と裏にまとめられません。")
        c.execute(update(K).where(K.c.id == front_card_id).values(back_path=rows[card_id]["front_path"],
                                                                 read_json="", raw_text="", read_error=""))
        c.execute(delete(K).where(K.c.id == card_id))
    db.clear_cache("cards")


def discard_draft(card_id: int) -> None:
    """確認前の写真を捨てる（画像も消す）。"""
    card = get_card(card_id)
    if not card or card["status"] != "draft":
        return
    meishi_store.delete([card["front_path"], card["back_path"]])
    with db.get_engine().begin() as c:
        c.execute(delete(K).where(K.c.id == card_id, K.c.status == "draft"))
    db.clear_cache("cards")


# ---------------------------------------------------------------------------
# 読む
# ---------------------------------------------------------------------------
@db._cacheable(ttl=120, tag="contacts")
def _all_contacts() -> list[dict]:
    with db._reading() as c:
        return [dict(r) for r in c.execute(select(C).order_by(C.c.id.desc())).mappings()]


def list_contacts() -> list[dict]:
    return [r for r in _all_contacts() if not r["deleted_at"]]


def list_trash() -> list[dict]:
    return sorted((r for r in _all_contacts() if r["deleted_at"]), key=lambda r: r["deleted_at"], reverse=True)


def get_contact(contact_id: int) -> dict | None:
    return next((r for r in _all_contacts() if r["id"] == contact_id), None)


@db._cacheable(ttl=120, tag="cards")
def list_cards() -> list[dict]:
    """名刺の一覧。重い全文と読み取り結果は含めない。"""
    cols = [x for x in K.c if x.name not in ("raw_text", "read_json", "src_hash")]
    with db._reading() as c:
        return [dict(r) for r in c.execute(
            select(*cols, (func.length(func.coalesce(K.c.read_json, "")) > 0).label("was_read")).order_by(K.c.id)
        ).mappings()]


def drafts() -> list[dict]:
    return [r for r in list_cards() if r["status"] == "draft"]


def cards_of(contact_id: int) -> list[dict]:
    """その人の名刺。いまの名刺が先、あとは新しい順。"""
    rows = [r for r in list_cards() if r["contact_id"] == contact_id]
    return sorted(rows, key=lambda r: (r["is_current"] or 0, r["exchanged_on"] or "", r["id"]), reverse=True)


def get_card(card_id: int) -> dict | None:
    with db._reading() as c:
        r = c.execute(select(K).where(K.c.id == card_id)).mappings().first()
    return dict(r) if r else None


def read_result(card: dict) -> tuple[dict, list[str]]:
    try:
        v = json.loads(card.get("read_json") or "{}")
    except ValueError:
        v = {}
    f = v.get("fields") or {}
    return {k: f.get(k, "") for k in FIELDS}, list(v.get("checks") or [])


# ---------------------------------------------------------------------------
# さがす
# ---------------------------------------------------------------------------
def _digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def all_tags(rows: list[dict]) -> list[str]:
    used = {t for r in rows for t in tags_of(r["tags"])}
    return PRESET_TAGS + sorted(used - set(PRESET_TAGS))


def search(rows: list[dict], q: str, tags=()) -> list[dict]:
    """空白で区切った言葉を全部含む人。電話番号は区切りの有無を問わない。会った場所や名刺のメモも対象。"""
    if tags:
        rows = [r for r in rows if set(tags) <= set(tags_of(r["tags"]))]
    words = [w for w in re.split(r"\s+", (q or "").strip()) if w]
    if not words:
        return rows
    extra: dict[int, str] = {}
    for k in list_cards():
        if k["contact_id"]:
            extra[k["contact_id"]] = extra.get(k["contact_id"], "") + f' {k["place"] or ""} {k["note"] or ""}'
    out = []
    for r in rows:
        hay = "\n".join(logic.normalize_text(x) for x in (
            *(r[f] or "" for f in FIELDS), r["note"] or "", " ".join(tags_of(r["tags"])), extra.get(r["id"], "")))
        hay = meishi_read._to_kana(hay)
        nums = [_digits(r["tel"]), _digits(r["mobile"]), _digits(r["zip"])]
        if all(meishi_read._to_kana(logic.normalize_text(w)) in hay
               or (re.fullmatch(r"[\d\-()（）－ー]+", w) and len(_digits(w)) >= 3 and any(_digits(w) in n for n in nums))
               for w in words):
            out.append(r)
    return out


def _same_text(s) -> str:
    """会社名や氏名を比べるための形（株式会社などの表記の違いを無視する）。"""
    s = logic.normalize_text(s or "")
    return re.sub(r"株式会社|有限会社|合同会社|\((?:株|有|同)\)|[・.,'’\-]", "", s)


def duplicates(values: dict, exclude: int | None = None) -> list[tuple[dict, str]]:
    """同じ人かもしれない相手。（人, 理由）を、確かな順に返す。まとめるかどうかは人が決める。"""
    mail, mob = (values.get("email") or "").strip().lower(), _digits(values.get("mobile"))
    name, comp = _same_text(values.get("name")), _same_text(values.get("company"))
    strong, weak = [], []
    for r in list_contacts():
        if r["id"] == exclude:
            continue
        why = []
        if len(mob) >= 10 and mob == _digits(r["mobile"]):
            why.append("携帯が同じ")
        if mail and mail == (r["email"] or "").strip().lower():
            why.append("メールが同じ")
        same_name = bool(name) and name == _same_text(r["name"])
        if why:
            strong.append((r, "・".join(why + (["氏名が同じ"] if same_name else []))))
        elif same_name and comp and comp == _same_text(r["company"]):
            weak.append((r, "氏名と会社名が同じ"))
        elif same_name:
            weak.append((r, "氏名が同じ（会社は違います）"))
    return strong + weak


def customer_matches(values: dict, customers: list) -> list[tuple[dict, str]]:
    """この名刺と同じ相手かもしれない顧客。（顧客, 理由）を、確かな順に返す。"""
    tels = {d for d in (_digits(values.get("tel")), _digits(values.get("mobile"))) if len(d) >= 10}
    comp, name = _same_text(values.get("company")), _same_text(values.get("name"))
    out = []
    for c in customers:
        cname, ccomp = _same_text(c["name"]), _same_text(c["company"])
        if tels and _digits(c["tel"]) in tels:
            out.append((0, c, "電話番号が同じ"))
        elif comp and comp in (cname, ccomp):
            out.append((1, c, "会社名が同じ"))
        elif name and name == cname:
            out.append((2, c, "名前が同じ"))
        elif len(comp) >= 3 and any(len(x) >= 3 and (comp in x or x in comp) for x in (cname, ccomp)):
            out.append((3, c, "会社名が似ている"))
    out.sort(key=lambda x: x[0])
    return [(c, why) for _, c, why in out[:5]]


# ---------------------------------------------------------------------------
# 書く
# ---------------------------------------------------------------------------
def _clean(values: dict) -> dict:
    v = {k: re.sub(r"\s+", " ", str(values.get(k) or "")).strip() for k in FIELDS}
    for k in ("tel", "mobile"):
        if v[k] and 10 <= len(_digits(v[k])) <= 13:
            v[k] = meishi_read.format_tel(v[k])
    v["email"] = v["email"].replace(" ", "")
    return v


def _join_note(old: str, new: str) -> str:
    old, new = (old or "").strip(), (new or "").strip()
    return old if not new or new in old else (old + "\n" + new).strip()


def confirm(card_id: int, values: dict, *, contact_id: int | None, customer_id: int | None, exchanged_on: str,
            place: str, tags, note: str, review_sec: int | None = None) -> int:
    """下書きを確定する。contact_id があれば、その人の新しい名刺として足す（前の名刺は過去の名刺になる）。"""
    v = _clean(values)
    if not (v["name"] or v["company"]):
        raise ValueError("氏名か会社名のどちらかは入れてください。")
    now = _now()
    with db.get_engine().begin() as c:
        card = c.execute(select(K).where(K.c.id == card_id).with_for_update()).mappings().first()
        if not card or card["status"] != "draft":
            raise ValueError("この名刺は、もう保存されているか、捨てられています。")
        before, _checks = read_result(card)
        was_read = bool(card["read_json"])
        if contact_id:
            old = c.execute(select(C).where(C.c.id == contact_id, C.c.deleted_at == "")).mappings().first()
            if not old:
                raise ValueError("まとめる相手が見つかりません。画面を開き直してください。")
            moved = bool(v["company"]) and _same_text(v["company"]) != _same_text(old["company"])
            new = {k: v[k] if v[k] or (moved and k in _COMPANY_FIELDS) else old[k] for k in FIELDS}
            newest = c.execute(select(func.max(K.c.exchanged_on)).where(K.c.contact_id == contact_id)).scalar() or ""
            is_new = (exchanged_on or "") >= newest        # 古い名刺を後から足したときは、いまの連絡先を変えない
            if not is_new:
                new = {k: old[k] or ("" if moved and k in _COMPANY_FIELDS else v[k]) for k in FIELDS}
            c.execute(update(C).where(C.c.id == contact_id).values(
                **new, tags=_tags_json(tags_of(old["tags"]) + list(tags or [])), note=_join_note(old["note"], note),
                customer_id=customer_id, updated_at=now))
            if is_new:
                c.execute(update(K).where(K.c.contact_id == contact_id).values(is_current=0))
        else:
            is_new = True
            contact_id = c.execute(insert(C).values(
                **v, tags=_tags_json(tags), note=(note or "").strip(), customer_id=customer_id, next_contact="",
                created_at=now, updated_at=now, deleted_at="")).inserted_primary_key[0]
        c.execute(update(K).where(K.c.id == card_id).values(
            contact_id=contact_id, status="confirmed", is_current=int(is_new), confirmed_at=now,
            exchanged_on=exchanged_on or "", place=(place or "").strip(), tags=_tags_json(tags), note=(note or "").strip(),
            review_sec=review_sec,
            fixed=json.dumps([k for k in FIELDS if v[k] != _clean(before)[k]] if was_read else None)))
    db.clear_cache("contacts", "cards")
    return contact_id


def save_contact(contact_id: int | None, values: dict, *, customer_id: int | None, tags, note: str) -> int:
    """名刺の写真が無い人の追加と、登録した人の修正。"""
    v = _clean(values)
    if not (v["name"] or v["company"]):
        raise ValueError("氏名か会社名のどちらかは入れてください。")
    vals = {**v, "tags": _tags_json(tags), "note": (note or "").strip(), "customer_id": customer_id, "updated_at": _now()}
    with db.get_engine().begin() as c:
        if contact_id:
            c.execute(update(C).where(C.c.id == contact_id).values(**vals))
        else:
            contact_id = c.execute(insert(C).values(**vals, created_at=_now(), next_contact="", deleted_at="")
                                   ).inserted_primary_key[0]
    db.clear_cache("contacts")
    return contact_id


def merge(keep_id: int, drop_id: int) -> None:
    """2人を1人にまとめる。keep の内容を優先し、空欄だけを drop で埋める。名刺は全部引き継ぐ。"""
    if keep_id == drop_id:
        raise ValueError("同じ人どうしはまとめられません。")
    with db.get_engine().begin() as c:
        rows = {r["id"]: r for r in c.execute(select(C).where(C.c.id.in_([keep_id, drop_id]), C.c.deleted_at == ""))
                .mappings()}
        if len(rows) != 2:
            raise ValueError("まとめる相手が見つかりません。画面を開き直してください。")
        a, b = rows[keep_id], rows[drop_id]
        c.execute(update(C).where(C.c.id == keep_id).values(
            **{k: a[k] or b[k] for k in FIELDS}, tags=_tags_json(tags_of(a["tags"]) + tags_of(b["tags"])),
            note=_join_note(a["note"], b["note"]), customer_id=a["customer_id"] or b["customer_id"], updated_at=_now()))
        has_current = c.execute(select(K.c.id).where(K.c.contact_id == keep_id, K.c.is_current == 1)).first()
        c.execute(update(K).where(K.c.contact_id == drop_id).values(
            contact_id=keep_id, **({"is_current": 0} if has_current else {})))
        c.execute(update(L).where(L.c.contact_id == drop_id).values(contact_id=keep_id))
        c.execute(delete(C).where(C.c.id == drop_id))
    db.clear_cache("contacts", "cards")


def to_trash(contact_id: int) -> None:
    _set_deleted(contact_id, _now())


def restore(contact_id: int) -> None:
    _set_deleted(contact_id, "")


def _set_deleted(contact_id: int, value: str) -> None:
    with db.get_engine().begin() as c:
        c.execute(update(C).where(C.c.id == contact_id).values(deleted_at=value, updated_at=_now()))
    db.clear_cache("contacts")


def purge(contact_id: int) -> None:
    """ゴミ箱の人を、名刺の画像も含めて完全に消す。画像を消せなかったときは、記録も残す（消し忘れを防ぐ）。"""
    with db._reading() as c:
        row = c.execute(select(C.c.deleted_at).where(C.c.id == contact_id)).first()
        cards = c.execute(select(K.c.front_path, K.c.back_path).where(K.c.contact_id == contact_id)).all()
    if not row or not row[0]:
        raise ValueError("ゴミ箱に無いものは、完全には消せません。")
    meishi_store.delete([p for r in cards for p in r if p])
    with db.get_engine().begin() as c:
        c.execute(delete(K).where(K.c.contact_id == contact_id))
        c.execute(delete(L).where(L.c.contact_id == contact_id))
        c.execute(delete(C).where(C.c.id == contact_id))
    db.clear_cache("contacts", "cards")


def purge_old() -> int:
    """ゴミ箱に入れて TRASH_DAYS 日たったものを、完全に消す。"""
    limit = (datetime.now(JST) - timedelta(days=TRASH_DAYS)).isoformat(timespec="seconds")
    old = [r["id"] for r in list_trash() if r["deleted_at"] < limit]
    for i in old:
        purge(i)
    return len(old)


# ---------------------------------------------------------------------------
# 書き出し・成績
# ---------------------------------------------------------------------------
def export_csv(customers: list) -> bytes:
    """全員分のCSV（Excelで開ける形）。名刺が複数ある人は、名刺ごとに1行。"""
    cname = {c["id"]: c["name"] for c in customers}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([*LABELS.values(), "タグ", "メモ", "結びついた顧客", "交換日", "会った場所", "いまの名刺", "表の画像", "裏の画像", "登録日"])
    for r in sorted(list_contacts(), key=lambda r: r["id"]):
        for k in cards_of(r["id"]) or [{}]:
            w.writerow([*(r[f] or "" for f in FIELDS), "、".join(tags_of(r["tags"])), r["note"] or "",
                        cname.get(r["customer_id"], ""), k.get("exchanged_on") or "", k.get("place") or "",
                        ("はい" if k.get("is_current") else "過去") if k else "",
                        *((k.get(p) or "").replace("/", "_") for p in ("front_path", "back_path")),
                        (r["created_at"] or "")[:10]])
    return buf.getvalue().encode("utf-8-sig")


def photo_paths() -> list[str]:
    """確認済みの名刺の画像（ゴミ箱の人は除く）。"""
    alive = {r["id"] for r in list_contacts()}
    return [k[p] for k in list_cards() if k["contact_id"] in alive for p in ("front_path", "back_path") if k[p]]


def export_photos(paths: list[str]) -> tuple[bytes, int]:
    """画像をまとめたZIPと、見つからなかった枚数。ファイル名はCSVの「表の画像」「裏の画像」と同じ。"""
    buf, missing = io.BytesIO(), 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for p in paths:
            data = meishi_store.get(p)
            if data is None:
                missing += 1
            else:
                z.writestr(p.replace("/", "_"), data)
    return buf.getvalue(), missing


def report() -> dict | None:
    """自動読み取りの成績（続けるかどうかを決めるため）。"""
    rows = [k for k in list_cards() if k["status"] == "confirmed" and k["fixed"] and json.loads(k["fixed"]) is not None]
    if not rows:
        return None
    fixed = [set(json.loads(k["fixed"])) for k in rows]
    secs = [k["review_sec"] for k in rows if k["review_sec"]]
    return {"n": len(rows), "contact_ok": sum(not (f & {"tel", "mobile", "email"}) for f in fixed),
            "sec": sum(secs) / len(secs) if secs else None,
            "by_field": {k: sum(k not in f for f in fixed) for k in FIELDS}}
