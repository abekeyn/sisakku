# -*- coding: utf-8 -*-
"""請求（月次）汎用エンジン — 複数の請求先(取引先)に対応。

請求先マスタ（settingsにJSONで保持）ごとに、
  - 集計対象の顧客(customer_id)の当月出荷を伝票番号で重複排除して集計
  - 5kgあたりの単価で金額算出
  - テンプレートから請求書xlsx→PDFを生成
  - 承認待ちとして保存し、スマホへ承認通知
  - アプリで承認→定型文でメール送信→書類番号を確定
を行う。PC非依存（GitHub Actions＋Streamlitアプリ）。

スキーマ変更不要：マスタも承認待ちもすべて settings テーブルにJSONで保存する。
"""
from __future__ import annotations

import base64
import calendar
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

import sqlalchemy as sa

from lib import bg, config, db, logic
from lib.granada_cloud import (JP_DATE_FMT, TEMPLATE_XLSX, _kg_from_name,
                               _ntfy, _smtp_send, pdf_filename, xlsx_to_pdf)

CLIENTS_KEY = "billing_clients"
PENDING_KEY = "billing_pending"          # {f"{client_id}:{ym}": pending}
HISTORY_KEY = "billing_sent_history"
UNIT_KG = 5.0
TAX_RATE = 0.08  # 軽減税率（テンプレートのI18と一致させる）


def _unit_price_excl(price_incl_tax: float) -> int:
    """税込単価→テンプレートのH18（税抜単価）に書く値へ変換。"""
    return int(round(price_incl_tax / (1 + TAX_RATE)))

# 既定の請求先（初回はこれをマスタへ取り込む）。鉄板焼きかいか（グラナダ）様。
DEFAULT_CLIENTS = [{
    "id": "granada",
    "name": "鉄板焼きかいか（グラナダ）様",
    "invoice_to": "株式会社グラナダ 鉄板焼きかいか",
    "email": "keiri@granada-jp.net",
    "customer_id": 7,
    "price_per_5kg": 4000,
    "item_desc": "令和8年度　福島県産 コシヒカリ (精米) 5㎏",
    "subject_tmpl": "阿部農園　{month}月分請求につきまして",
    "body_tmpl": (
        "株式会社グラナダ\n経理部\nご担当者様\n\n"
        "いつもお世話になっております。\n阿部農園の阿部と申します。\n\n"
        "{year}年{month}月分の請求書を送付いたします。\n"
        "内容についてご確認の上、\nご不明点等ございましたらご返信をお願いいたします。\n\n"
        "以上、よろしくお願いいたします。\n"),
    "last_doc_no": 260004,
    "folder": "t_鉄板焼きかいか様",   # 発行書類の下に作る保存先フォルダ名
    "local_xlsx": str(config.DOCS_ROOT) + r"\t_鉄板焼きかいか様\グラナダ様請求書.xlsx",
    "active": True,
}]


# ===== マスタCRUD ===================================================================
import functools as _ft


def _locked(fn):
    """請求書・領収書のデータは1つの大きな設定値を丸ごと読み書きするため、同時に書くと
    片方の更新が消える。裏のタスク（lib/bg.py）と画面の処理が重ならないよう順番に実行する。"""
    @_ft.wraps(fn)
    def wrapper(*a, **kw):
        with bg.lock("billing"):
            return fn(*a, **kw)
    return wrapper


# ===== 請求先の並び順（会社の種類を除いた、ローマ字のアルファベット順） =====
_LEGAL_RE = re.compile(r"株式会社|有限会社|合同会社|合資会社|合名会社|一般社団法人|一般財団法人|公益社団法人|"
                       r"公益財団法人|社会福祉法人|医療法人|農事組合法人|相互会社|（株）|\(株\)|㈱|（有）|\(有\)|㈲")
_KANA = dict(zip(
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
    "がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉゃゅょゎゔ",
    "a i u e o ka ki ku ke ko sa shi su se so ta chi tsu te to na ni nu ne no ha hi fu he ho ma mi mu me mo "
    "ya yu yo ra ri ru re ro wa o n ga gi gu ge go za ji zu ze zo da ji zu de do ba bi bu be bo pa pi pu pe po "
    "a i u e o ya yu yo wa vu".split()))


def short_name(name: str) -> str:
    """一覧に出す名前。株式会社などの会社の種類と、末尾の「様」を外す（書類の宛名は変えない）。"""
    s = _LEGAL_RE.sub("", name or "").strip(" 　")
    return re.sub(r"様$", "", s).strip(" 　") or (name or "")


def _romaji(s: str) -> str:
    out = []
    for ch in unicodedata.normalize("NFKC", s or ""):
        if "ァ" <= ch <= "ヶ":
            ch = chr(ord(ch) - 0x60)          # カタカナ → ひらがな
        if ch in "っッー":
            continue
        if ch in _KANA:
            r = _KANA[ch]
            if ch in "ゃゅょ" and out and out[-1].endswith("i"):
                out[-1] = out[-1][:-1]         # きゃ → kya
            out.append(r)
        elif ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def client_sort_key(client: dict | None, name: str = "") -> tuple[str, str]:
    """並び順。請求先マスタの「並び順の読み」があればそれ、無ければ名前から。
    漢字で始まる名前は読みが分からないので、保存先フォルダの頭文字（k_京香様 の k）を使う。"""
    c = client or {}
    name = c.get("name") or name
    key = _romaji((c.get("yomi") or "").strip() or short_name(name))
    if not (key[:1].isascii() and key[:1].isalnum()):
        m = re.match(r"([A-Za-z])[_‗]", c.get("folder") or "")
        key = (m.group(1).lower() if m else "~") + key
    return (key, name)


def get_clients() -> list[dict]:
    cs = db.get_setting(CLIENTS_KEY)
    if not cs:
        db.set_setting(CLIENTS_KEY, DEFAULT_CLIENTS)
        return [dict(c) for c in DEFAULT_CLIENTS]
    return sorted(cs, key=client_sort_key)


def get_client(client_id: str) -> dict | None:
    return next((c for c in get_clients() if c["id"] == client_id), None)


def save_clients(clients: list[dict]) -> None:
    db.set_setting(CLIENTS_KEY, clients)


@_locked
def upsert_client(client: dict) -> None:
    cs = get_clients()
    for i, c in enumerate(cs):
        if c["id"] == client["id"]:
            cs[i] = client
            break
    else:
        cs.append(client)
    save_clients(cs)


@_locked
def delete_client(client_id: str) -> None:
    save_clients([c for c in get_clients() if c["id"] != client_id])


# ===== 集計 =======================================================================
def _price_per_5kg(client: dict) -> float:
    """請求先マスタの単価は「単位kg（unit_kg）あたり」。自動作成の帳票は5kg単位なので換算する。"""
    price = client.get("price_per_5kg", 4000)
    unit = float(client.get("unit_kg") or UNIT_KG) or UNIT_KG
    return price if abs(unit - UNIT_KG) < 1e-9 else price * UNIT_KG / unit


def _shipped_rows(ym: str) -> list[dict]:
    """ym（'YYYY-MM'）に出荷確定した注文。ヤマトの取込と二重になる行は除く（logic.history_duplicates）。"""
    like = ym.replace("-", "/")
    rows = [o for o in logic.countable_orders(db.list_orders())
            if o.get("status") == "shipped" and (o.get("ship_date") or "").startswith(like)]
    return sorted(rows, key=lambda o: (o.get("ship_date") or "", int(o.get("id") or 0)))


def month_shipments(client: dict, target_ym: str) -> dict:
    """請求先clientの集計対象顧客の、target_ym('YYYY-MM')の出荷を集計。"""
    cid = int(client.get("customer_id") or 0)
    raw = [o for o in _shipped_rows(target_ym) if cid and int(o.get("customer_id") or 0) == cid]
    return _summarize_shipments(raw, client)


def _summarize_shipments(raw: list[dict], client: dict, unit_kg: float = UNIT_KG) -> dict:
    """出荷行（raw）を数量・金額にまとめる。unit_kg あたりの単価で金額を出す。"""
    rows, total_kg = [], 0.0
    for r in raw:
        n = r.get("qty") or 1
        kg = (r.get("weight_kg") or _kg_from_name(r.get("product_name"))) * n
        if kg <= 0:
            continue
        total_kg += kg
        rows.append({"date": r.get("ship_date"), "product": (r.get("product_name") or "") + (f"（{n}個）" if n > 1 else ""),
                     "kg": kg, "denpyo": "".join(ch for ch in (r.get("tracking_no") or "") if ch.isdigit())})
    price = _price_per_5kg(client)
    qty = total_kg / unit_kg
    source = "yamato" if any(r.get("channel") == "import" for r in raw) else "seed"
    return {"qty": qty, "total_kg": total_kg, "count": len(rows), "rows": rows,
            "amount": int(round(qty * price)), "source": source, "warning": ""}


# ===== 請求先ごとの単価 ===============================================================
# 正は請求先マスタ（price_per_5kg＝unit_kg あたりの税込単価、price_excl＝税抜で決めている場合の税抜単価）。
# 納品ごとの請求書を確定するたびに、その単価をマスタへ写す（_learn_price）ので、古いまま残らない。
def line_total(kg: float, unit_kg: float, price: float, price_excl: float | None = None) -> int:
    """1品目の請求額（税込）。税抜単価があれば、税抜金額に消費税を掛けて出す。"""
    if price_excl:
        return int(round(round(price_excl * kg / unit_kg) * (100 + round(TAX_RATE * 100)) / 100))
    return int(round(kg / unit_kg * price))


def _base_name(name: str) -> str:
    """品名から末尾の重さ（「 5㎏」）を外す。"""
    return re.sub(r"[\s　]*[\d.]+[\s　]*(?:㎏|kg|KG|Kg|キロ)[\s　]*$", "", name or "").rstrip()


def _is_delivery(p: dict) -> bool:
    """納品ごとの請求書か（月の一括・月末の自動作成ではないもの）。"""
    return p.get("source") == "manual" and not p.get("monthly")


def _invoice_lines(p: dict, client: dict) -> list[dict]:
    """請求書1通を、品目・単価ごとの行にする。数量はkg、単価は「kg」あたり（30なら30kgあたり）。
    named＝請求書に品名を書いて作った行（複数品目の請求書）。"""
    from . import invoice_pdf

    items = invoice_pdf.clean_items(p.get("items"))
    if not items:
        ukg, kg = float(p.get("unit_kg") or UNIT_KG), float(p.get("total_kg") or 0)
        line = {"name": _base_name(client.get("item_desc", "")), "qty": kg, "unit": "kg",
                "kg": ukg, "price": float(p.get("unit_price") or 0), "rate": 8, "named": False}
        if ukg < 1:      # 0.45kgなどの小袋は個数のまま（kg単位の明細は、1kg以上あたりの単価しか表せない）
            line.update(name=item_with_unit(client.get("item_desc", ""), ukg), qty=round(kg / ukg, 6), unit="個")
        if p.get("unit_price_excl"):
            line["price_excl"] = float(p["unit_price_excl"])
        return [line]
    out = []
    for it in items:
        line = {**it, "named": True}
        if it["unit"] not in invoice_pdf._KG_UNITS and it["kg"] >= 1:      # 「5kg袋が4個」→ 20kg・5kgあたりの単価
            line.update(name=_base_name(it["name"]), qty=it["qty"] * it["kg"], unit="kg")
        out.append(line)
    return out


def _merge_lines(lines: list[dict]) -> list[dict]:
    """同じ品目・同じ単価の行を1行にまとめる。"""
    merged: dict[tuple, dict] = {}
    for ln in lines:
        k = (ln["name"], ln["unit"], ln["kg"], ln["price"], ln.get("price_excl"), ln["rate"])
        if k in merged:
            merged[k]["qty"] = round(merged[k]["qty"] + ln["qty"], 6)
            merged[k]["named"] = merged[k]["named"] or ln["named"]
        else:
            merged[k] = dict(ln)
    return list(merged.values())


def known_prices(client_id: str) -> list[dict]:
    """その請求先に、これまで請求した品目ごとの直近の単価（新しい順）。請求書の入力欄にそのまま使える形。"""
    client = get_client(client_id) or {}
    mine = sorted((p for p in get_pendings().values()
                   if p.get("client_id") == client_id and p.get("status") == "sent" and _is_delivery(p)),
                  key=lambda p: (p.get("issue_date", ""), p.get("prepared_at", "")), reverse=True)
    seen, out = set(), []
    for p in mine:
        for ln in _invoice_lines(p, client):
            k = (_base_name(ln["name"]), ln["kg"])
            if k in seen or not ln["price"]:
                continue
            seen.add(k)
            out.append({**{x: ln[x] for x in ("name", "unit", "kg", "price", "rate", "price_excl") if x in ln},
                        "date": p.get("issue_date", "")})
    return out


def _learn_price(p: dict, allp: dict) -> None:
    """確定した納品ごとの請求書の単価を、請求先マスタへ写す（1品目の請求書だけ。古い日付の直しでは写さない）。"""
    client = get_client(p.get("client_id"))
    price, unit = p.get("unit_price") or 0, float(p.get("unit_kg") or 0)
    if not client or not _is_delivery(p) or p.get("items") or price <= 0 or unit <= 0:
        return
    if any(q.get("client_id") == p["client_id"] and q.get("status") == "sent" and _is_delivery(q)
           and not q.get("items") and q.get("issue_date", "") > p.get("issue_date", "") for q in allp.values()):
        return
    price = int(price) if float(price).is_integer() else price
    new = {"price_per_5kg": price, "unit_kg": unit, "price_excl": p.get("unit_price_excl")}
    if all(client.get(k) == v for k, v in new.items()):
        return
    if unit != float(client.get("unit_kg") or UNIT_KG) and _base_name(client.get("item_desc", "")) != client.get("item_desc", ""):
        new["item_desc"] = item_with_unit(client["item_desc"], unit)
    upsert_client({**client, **new, "price_at": datetime.now().isoformat(timespec="seconds")})


def price_text(unit_kg: float, price: float) -> str:
    return f"{unit_kg:g}kg ¥{price:,.0f}"


def monthly_invoices(client_id: str, ym: str, allp: dict | None = None) -> list[dict]:
    """その請求先の ym の「月分の請求書」（まとめて作成・月末の自動作成）。未確定・確定済みの両方。

    1か月につき1通だけにするための判定に使う（2回作ると請求も合計も倍になるため）。
    納品のたびに手入力した請求書は含めない。
    """
    allp = get_pendings() if allp is None else allp
    return [p for p in allp.values()
            if p.get("client_id") == client_id and p.get("target_ym") == ym
            and (p.get("monthly") or p.get("source") in ("yamato", "seed"))]


def _already_msg(ym: str, done: list[dict]) -> str:
    nos = "・".join(str(p.get("doc_number")) for p in done)
    return (f"{int(ym[5:])}月分の請求書は作成済みです（書類番号{nos}）。二重には作りません。"
            "直すときは、その請求書の「修正して作り直す／再発行」を使ってください")


def month_summary(ym: str) -> list[dict]:
    """全請求先の ym（'YYYY-MM'）の出荷集計と、その月の請求書の有無（一括作成の確認表用）。

    数えるのは、出荷確定した（発送済み・手渡し完了）出荷だけ。
    数量は請求先ごとの単位（unit_kg）で割った個数。金額＝個数×単価（税込）。
    納品ごとの請求書を確定している請求先は、その請求書の数量・単価をそのまま合計する
    （lines＝品目・単価ごとの行、inv_total＝納品ごとの請求額の合計）。無ければマスタの単価を使う。
    """
    by_cust: dict[int, list[dict]] = {}
    for r in _shipped_rows(ym):
        by_cust.setdefault(int(r.get("customer_id") or 0), []).append(r)
    existing: dict[str, list[dict]] = {}
    for k, p in get_pendings().items():
        if p.get("target_ym") == ym:
            existing.setdefault(p["client_id"], []).append(p)
    clients = get_clients()
    shared: dict[int, int] = {}
    for c in clients:
        if c.get("customer_id"):
            shared[c["customer_id"]] = shared.get(c["customer_id"], 0) + 1
    out = []
    for c in clients:
        unit_kg = float(c.get("unit_kg") or UNIT_KG)
        sm = _summarize_shipments(by_cust.get(c.get("customer_id") or -1, []), c, unit_kg)
        price = float(c.get("price_per_5kg", 4000))
        ex = existing.get(c["id"], [])
        count, total_kg, qty = sm["count"], sm["total_kg"], sm["qty"]
        warning, from_invoices = sm["warning"], False
        # 納品のたびに確定した請求書があれば、それが納品と単価の記録になっている（お客様に渡した金額そのもの）。
        # （月の一括作成で作った請求書そのものは含めない。含めると、作成済みの月の分が二重に見える）
        sent_inv = [p for p in ex if p.get("status") == "sent" and _is_delivery(p)]
        lines, excl, inv_total = [], c.get("price_excl"), sum(int(p.get("amount") or 0) for p in sent_inv)
        ship_kg = total_kg
        if sent_inv:
            lines = _merge_lines([ln for p in sent_inv for ln in _invoice_lines(p, c)])
            inv_kg = sum(float(p.get("total_kg") or 0) for p in sent_inv)
            if len(lines) == 1:
                unit_kg, price, excl = lines[0]["kg"] or unit_kg, lines[0]["price"], lines[0].get("price_excl")
            if ship_kg > inv_kg + 0.01:      # 請求書を出していない納品がある。数量は出荷のまま、単価だけ請求書に合わせる
                lines = []
            else:
                count, total_kg, from_invoices, warning = len(sent_inv), inv_kg, True, ""
            qty = total_kg / unit_kg
        if len(lines) > 1 or any(ln["named"] for ln in lines):
            from . import invoice_pdf
            amount = invoice_pdf.item_calc(lines)["total"]
        else:
            lines = []
            amount = line_total(total_kg, unit_kg, price, excl)
            if from_invoices and abs(amount - inv_total) > len(sent_inv):   # 納品ごとに端数や値引きを直接直している
                amount = inv_total
        out.append({
            "client_id": c["id"], "name": c["name"], "count": count, "total_kg": total_kg,
            "qty": qty, "unit_kg": unit_kg, "price": price, "from_invoices": from_invoices,
            "price_excl": excl, "lines": lines, "inv_total": inv_total, "inv_count": len(sent_inv),
            "ship_kg": ship_kg, "amount": amount, "warning": warning, "rows": sm["rows"],
            "existing": [{"status": p.get("status"), "amount": p.get("amount"), "issue_date": p.get("issue_date")}
                         for p in ex],
            "monthly": [{"status": p.get("status"), "amount": p.get("amount"), "doc_number": p.get("doc_number")}
                        for p in monthly_invoices(c["id"], ym, {str(i): p for i, p in enumerate(ex)})],
            "shared_customer": bool(c.get("customer_id")) and shared.get(c["customer_id"], 0) > 1,
        })
    return out


@_locked
def prepare_month(client_id: str, ym: str, issue_date: date, total_kg: float | None = None,
                  unit_kg: float | None = None, unit_price: float | None = None,
                  amount: int | None = None) -> dict:
    """ym の出荷をまとめた月の請求書を、その場で作る（未確定の下書き）。reportlabで即時生成。

    出荷の件数・数量は確定済みの出荷から出す。total_kg（数量の手修正）、unit_kg・unit_price
    （単位と単価。例：30kgあたり14,000円）、amount（金額の手修正）を渡すと、その値で作る。
    省略時は month_summary の単位・単価（納品ごとの請求書の単価。無ければ請求先マスタ）で計算する。
    """
    client = get_client(client_id)
    if not client:
        return {"ok": False, "msg": "請求先マスタが見つかりません"}
    done = monthly_invoices(client_id, ym, get_pendings(fresh=True))      # 画面の表が古くても、ここで必ず止める
    if done:
        return {"ok": False, "msg": _already_msg(ym, done)}
    row = next((r for r in month_summary(ym) if r["client_id"] == client_id), None)
    kg = float(total_kg) if total_kg is not None else (row["total_kg"] if row else 0.0)
    if not row or (row["count"] <= 0 and total_kg is None) or kg <= 0:
        return {"ok": False, "msg": f"{ym} の出荷がないため作成しませんでした"}
    same = abs(kg - row["total_kg"]) < 0.01
    if unit_price is None and row["lines"]:      # 単価の違う品目がある月：納品ごとの請求書の品目を、そのまま並べる
        if not same or (amount is not None and int(amount) != row["amount"]):
            return {"ok": False, "msg": "単価の違う品目が混ざっているため、この表では数量・金額を直せません。"
                    "納品ごとの請求書を直すか、作成した後に「修正して作り直す」で直してください"}
        r = prepare_manual(client_id, issue_date, 0, 0, items=row["lines"])
    else:
        ukg = float(unit_kg or row["unit_kg"])
        price = float(unit_price if unit_price is not None else row["price"])
        excl = row["price_excl"] if unit_price is None else None
        if amount is None:
            amount = row["amount"] if unit_price is None and same else line_total(kg, ukg, price, excl)
        r = prepare_manual(client_id, issue_date, kg / ukg, price, unit_kg=ukg,
                           amount_override=int(amount), unit_price_excl=excl)
    if not r.get("ok"):
        return r
    allp = get_pendings(fresh=True)
    p = allp[r["key"]]
    p["rows"] = row["rows"]
    p["warning"] = row["warning"]
    p["target_ym"] = ym
    p["month"] = int(ym[5:7])
    p["monthly"] = True
    allp[r["key"]] = p
    _save_pendings(allp)
    return {"ok": True, "key": r["key"], "amount": r["amount"], "qty": r["qty"],
            "total_kg": kg, "count": row["count"]}


# ===== 帳票生成 ===================================================================
def build_invoice_xlsx(client: dict, target_ym: str, qty: float, doc_no: int,
                       out_path: str | Path, unit_price: float | None = None) -> dict:
    """テンプレートを複製し、請求先固有の宛名・品名・当月値を埋めて保存。

    unit_price（税込・5kgあたり）を指定すると、テンプレートのH18（税抜単価）も
    書き換える。省略時は請求先マスタの price_per_5kg を使う（常に一致させる。
    以前はH18がテンプレート固定値のままで、マスタの単価変更がPDFに反映され
    ない不整合があった）。
    """
    from openpyxl import load_workbook
    y, m = int(target_ym[:4]), int(target_ym[5:7])
    issue = date(y, m, calendar.monthrange(y, m)[1])
    out_path = Path(out_path)
    price = unit_price if unit_price is not None else client.get("price_per_5kg", 4000)
    wb = load_workbook(TEMPLATE_XLSX)
    ws = wb[wb.sheetnames[0]]
    ws.title = f"請求書 {target_ym.replace('-', '')}"
    ws["B5"] = client["invoice_to"]                       # 宛名
    ws["B18"] = client.get("item_desc", ws["B18"].value)  # 品名
    ws["J1"] = issue
    ws["J1"].number_format = JP_DATE_FMT
    ws["J2"] = doc_no
    ws["B9"] = f"下記の通り、{m}月分をご請求申し上げます。"
    ws["F18"] = qty
    ws["H18"] = _unit_price_excl(price)
    # LibreOffice変換で1ページに収める（Excelと違い自動では収まらないため明示）
    from openpyxl.worksheet.properties import PageSetupProperties
    ws.print_area = "A1:J32"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return {"issue_date": issue.isoformat(), "sheet": ws.title}


def pdf_of(rec: dict) -> str:
    """請求書・領収書の記録のPDF（base64）。PDFは記録とは別の行にある。"""
    return rec.get("pdf_b64") or db.get_doc(rec["pdf_ref"])


def preload_pdfs(records) -> None:
    """これから表示する記録のPDFを、まとめて読んでおく。"""
    db.get_docs([r["pdf_ref"] for r in records if r.get("pdf_ref") and not r.get("pdf_b64")])


# ===== 承認フロー =================================================================
def get_pendings(fresh: bool = False) -> dict:
    """請求書の記録。内容を書き戻す処理では fresh=True で読む。
    控え(キャッシュ)のまま書き戻すと、別の場所で確定・送信した結果が「未確定」に戻り、二重送信につながる。"""
    return (db.get_setting_live(PENDING_KEY) if fresh else db.get_setting(PENDING_KEY)) or {}


def _save_pendings(p: dict) -> None:
    db.set_setting(PENDING_KEY, p)


@_locked
def prepare_client(client: dict, target_ym: str, soffice: str = "soffice",
                   workdir: str | Path = ".") -> dict:
    """1請求先の当月分を作成し承認待ちに登録。返り値はpendingの要約。"""
    y, m = int(target_ym[:4]), int(target_ym[5:7])
    done = monthly_invoices(client["id"], target_ym, get_pendings(fresh=True))
    if done:    # 先に手動でまとめて作ってあれば、自動作成では作らない（番号も払い出さない）
        return {"client_id": client["id"], "status": "already", "name": client["name"],
                "amount": done[0].get("amount") or 0,
                "unconfirmed": any(p.get("status") != "sent" for p in done)}
    s = month_shipments(client, target_ym)
    if s["count"] == 0 or s["qty"] <= 0:
        return {"client_id": client["id"], "status": "no_shipments",
                "name": client["name"], "warning": s["warning"]}

    doc_no = int(client.get("last_doc_no", 0)) + 1
    # 番号は作成した時点で予約する（送信時まで待つと、送信前の下書きが複数
    # あった場合に同じ番号を払い出してしまう。実際に佳ざわ様で2件の下書き
    # 請求書が両方260001になる不具合が発生した）。
    client["last_doc_no"] = doc_no
    upsert_client(client)
    price = _price_per_5kg(client)
    workdir = Path(workdir)
    xlsx = workdir / f"invoice_{client['id']}_{target_ym}.xlsx"
    info = build_invoice_xlsx(client, target_ym, s["qty"], doc_no, xlsx, unit_price=price)
    pdf = xlsx_to_pdf(xlsx, workdir, soffice=soffice)
    pending = {
        "client_id": client["id"], "client_name": client["name"],
        "email": client["email"], "target_ym": target_ym, "month": m,
        "issue_date": info["issue_date"], "doc_number": doc_no,
        "qty": s["qty"], "total_kg": s["total_kg"], "unit_kg": UNIT_KG, "unit_price": price,
        "amount": s["amount"], "rows": s["rows"], "source": s["source"],
        "warning": s["warning"], "monthly": True,
        "pdf_b64": base64.b64encode(pdf.read_bytes()).decode("ascii"),
        "pdf_name": pdf_filename(info["issue_date"]),
        "status": "pending", "prepared_at": datetime.now().isoformat(timespec="seconds"),
    }
    allp = get_pendings(fresh=True)
    allp[f"{client['id']}:{target_ym}"] = pending
    _save_pendings(allp)
    return {"client_id": client["id"], "name": client["name"],
            "amount": s["amount"], "qty": s["qty"], "status": "prepared"}


@_locked
def regenerate_pending(pending_key: str, qty: float, unit_price: float,
                       issue_date: date | None = None, unit_kg: float | None = None,
                       amount_override: int | None = None, allow_sent: bool = False,
                       items: list[dict] | None = None,
                       unit_price_excl: int | None = None) -> dict:
    """承認待ちの数量・単価（・発行日）を修正し、PDFをその場で作り直す（書類番号は変えない）。

    items（複数商品の明細行）を渡すと、その明細で作り直す（数量・単価・金額の引数は使わない）。

    LibreOffice/GitHub Actionsを使わず、アプリ内でreportlabにより即時生成する
    （lib/invoice_pdf.py）。手入力・修正はどのみち元のExcelテンプレートとの
    厳密な一致が必須ではないため、待ち時間のない即時発行を優先する。

    unit_kg: 1個あたりの重量（kg）。5kg単位以外（大口の30kg・60kgなど）にも
    対応するため、省略時は元のpendingの単位、それも無ければUNIT_KG(5kg)を使う。
    amount_override: 端数調整のため計算結果と異なる金額で確定したい場合に指定する。
    allow_sent: 確定済みの手入力請求書を直して再発行する（書類番号は変えず、システム上の
    記録もPCのファイルも同じものを上書きする。日付が変わって別名になるときは旧ファイルを消す）。
    """
    from . import invoice_pdf

    allp = get_pendings(fresh=True)
    p = allp.get(pending_key)
    if not p:
        return {"ok": False, "msg": "対象の請求書が見つかりません"}
    if p.get("status") == "sent" and not (allow_sent and p.get("source") == "manual"):
        return {"ok": False, "msg": "既に確定済みです"}
    old_path = _rec_path(p, "請求書") if p.get("status") == "sent" else ""
    client = get_client(p["client_id"])
    if not client:
        return {"ok": False, "msg": "請求先マスタが見つかりません"}

    issue_date = issue_date or date.fromisoformat(p["issue_date"])
    unit_kg = unit_kg or p.get("unit_kg") or UNIT_KG
    items = invoice_pdf.clean_items(items)
    if items:                       # 複数商品：明細の合計が請求額
        calc = invoice_pdf.item_calc(items)
        amount, qty, unit_price, total_kg = calc["total"], sum(i["qty"] for i in items), 0, calc["kg"]
        pdf = invoice_pdf.build_invoice_pdf(
            invoice_to=client["invoice_to"], item_desc="", qty=qty, unit_price=0,
            issue_date=issue_date, doc_no=p["doc_number"], items=items)
        p["items"] = items
    else:
        amount = amount_override if amount_override is not None else int(round(qty * unit_price))
        total_kg = qty * unit_kg
        pdf = invoice_pdf.build_invoice_pdf(
            invoice_to=client["invoice_to"], item_desc=item_with_unit(client.get("item_desc", ""), unit_kg),
            qty=qty, unit_price=unit_price, issue_date=issue_date, doc_no=p["doc_number"],
            amount=amount, unit_kg=unit_kg)
        p.pop("items", None)
    if unit_price_excl and not items:
        p["unit_price_excl"] = int(unit_price_excl)
    else:
        p.pop("unit_price_excl", None)
    p.update({
        "qty": qty, "total_kg": total_kg, "unit_kg": unit_kg, "unit_price": unit_price,
        "amount": amount, "issue_date": issue_date.isoformat(),
        "pdf_b64": base64.b64encode(pdf).decode("ascii"),
        "pdf_name": invoice_pdf.invoice_filename(issue_date, p["client_name"]),
        "edited": True, "edited_at": datetime.now().isoformat(timespec="seconds"),
    })
    if p.get("status") == "sent":
        p["synced_to_folder"] = False
        p["prev_path"] = old_path or p.get("prev_path", "")
    allp[pending_key] = p
    _save_pendings(allp)
    if p.get("status") == "sent":
        _learn_price(p, allp)
    return {"ok": True, "amount": amount, "qty": qty}


def item_with_unit(desc: str, unit_kg: float | None) -> str:
    """請求書の品名の末尾の重さ（「…(精米) 5㎏」）を、実際の単位（unit_kg）に合わせる。

    数量は「単位kgあたり何個」で出すので、品名の重さが単位と違うと、品名と量が食い違って見える
    （例：30kg単位で請求するのに品名が「5㎏」のまま）。末尾の重さを外して、単位の重さを付け直す。
    """
    base = _base_name(desc)
    if not unit_kg:
        return desc or ""
    return f"{base} {unit_kg:g}㎏".strip()


def build_delivery_note(p: dict, issue_date: date | None = None,
                        honorific: str = "御中") -> tuple[bytes, str]:
    """請求書の記録から納品書PDF（A5・請求書と同じ様式）をその場で作る。

    保存や番号の払い出しはしない（請求書と同じ書類番号・数量・単価・金額をそのまま使う）。
    """
    from . import invoice_pdf

    client = get_client(p["client_id"]) or {}
    d = issue_date or date.fromisoformat(p["issue_date"])
    if p.get("items"):              # 複数商品：請求書と同じ明細を、金額なしで載せる
        pdf = invoice_pdf.build_invoice_pdf(
            invoice_to=client.get("invoice_to") or p["client_name"], item_desc="",
            qty=p.get("qty") or 0, unit_price=0, issue_date=d, doc_no=p["doc_number"],
            doc_type="納品書", honorific=honorific, items=p["items"])
        return pdf, invoice_pdf.delivery_note_filename(d, p["client_name"])
    # 品名の末尾に1個あたりの重さ（「…(精米) 5㎏」）が付いていると、合計kgの欄と
    # 並んで数量が食い違って見えるため、納品書では外す。
    desc = re.sub(r"[\s　]*[\d.]+[\s　]*(?:㎏|kg|KG|Kg|キロ)[\s　]*$", "", client.get("item_desc", "") or "")
    pdf = invoice_pdf.build_invoice_pdf(
        invoice_to=client.get("invoice_to") or p["client_name"],
        item_desc=desc, qty=p["qty"], unit_price=p["unit_price"],
        issue_date=d, doc_no=p["doc_number"], amount=int(p["amount"]),
        doc_type="納品書", honorific=honorific,
        total_kg=p.get("total_kg") or (p["qty"] * (p.get("unit_kg") or UNIT_KG)))
    return pdf, invoice_pdf.delivery_note_filename(d, p["client_name"])


def last_invoice_of(client_id: str) -> dict | None:
    """その請求先の直近の請求書（発行日が新しいもの）。手入力で作るとき、品目・単価・数量を
    前回から引き継ぐために使う。破棄されたものは残らないので、保存されている分から選ぶ。"""
    mine = [p for p in get_pendings().values() if p.get("client_id") == client_id]
    if not mine:
        return None
    return max(mine, key=lambda p: (p.get("issue_date", ""), p.get("prepared_at", "")))


@_locked
def prepare_manual(client_id: str, issue_date: date, qty: float, unit_price: float,
                   unit_kg: float | None = None, amount_override: int | None = None,
                   items: list[dict] | None = None,
                   unit_price_excl: int | None = None) -> dict:
    """自動集計を使わず、発行日・数量・単価を手入力して請求書をその場で新規作成する。

    LibreOffice/GitHub Actionsを使わず、アプリ内でreportlabにより即時生成する。

    unit_kg: 1個あたりの重量（kg）。省略時は請求先マスタのunit_kg、それも無ければ
    UNIT_KG(5kg)。大口向けに30kg・60kgなど任意の単位で計算できるようにするため。
    amount_override: 端数調整のため計算結果と異なる金額で確定したい場合に指定する。
    unit_price_excl: 単価を税抜で入力したときの税抜単価。次回の引き継ぎで税抜のまま出すために記録する
    （金額の計算には、呼び出し側が渡す unit_price〔税込〕と amount_override を使う）。
    items: 複数商品の明細行（name・qty・unit・price〔税込〕・rate・kg）。渡すと、数量・単価・
    amount_override は使わず、明細の合計を請求額にする（税率は8%・10%を混ぜられる）。
    """
    from . import invoice_pdf

    client = get_client(client_id)
    if not client:
        return {"ok": False, "msg": "請求先マスタが見つかりません"}
    items = invoice_pdf.clean_items(items)
    target_ym = issue_date.strftime("%Y-%m")
    doc_no = int(client.get("last_doc_no", 0)) + 1
    # 番号は作成した時点で予約する（送信時まで待つと、送信前の下書きが複数
    # あった場合に同じ番号を払い出してしまう。実際に佳ざわ様で2件の下書き
    # 請求書が両方260001になる不具合が発生した）。
    client["last_doc_no"] = doc_no
    upsert_client(client)
    unit_kg = unit_kg or client.get("unit_kg") or UNIT_KG
    if items:
        calc = invoice_pdf.item_calc(items)
        amount, qty, unit_price, total_kg = calc["total"], sum(i["qty"] for i in items), 0, calc["kg"]
        pdf = invoice_pdf.build_invoice_pdf(
            invoice_to=client["invoice_to"], item_desc="", qty=qty, unit_price=0,
            issue_date=issue_date, doc_no=doc_no, items=items)
    else:
        amount = amount_override if amount_override is not None else int(round(qty * unit_price))
        total_kg = qty * unit_kg
        pdf = invoice_pdf.build_invoice_pdf(
            invoice_to=client["invoice_to"], item_desc=item_with_unit(client.get("item_desc", ""), unit_kg),
            qty=qty, unit_price=unit_price, issue_date=issue_date, doc_no=doc_no,
            amount=amount, unit_kg=unit_kg)
    pending = {
        "client_id": client["id"], "client_name": client["name"],
        "email": client["email"], "target_ym": target_ym, "month": issue_date.month,
        "issue_date": issue_date.isoformat(), "doc_number": doc_no,
        "qty": qty, "total_kg": total_kg, "unit_kg": unit_kg, "unit_price": unit_price,
        "amount": amount, "rows": [], "source": "manual", "warning": "",
        **({"items": items} if items else {}),
        **({"unit_price_excl": int(unit_price_excl)} if unit_price_excl and not items else {}),
        "pdf_b64": base64.b64encode(pdf).decode("ascii"),
        "pdf_name": invoice_pdf.invoice_filename(issue_date, client["name"]),
        "status": "pending", "prepared_at": datetime.now().isoformat(timespec="seconds"),
    }
    allp = get_pendings(fresh=True)
    # 同時に2件作っても別のキーになるよう、ミリ秒まで使い、既にあれば加算して避ける
    # （秒単位だと、同じ秒に作った2件目が1件目を上書きして消してしまう）
    stamp = int(datetime.now().timestamp() * 1000)
    while f"{client['id']}:{target_ym}:manual{stamp}" in allp:
        stamp += 1
    key = f"{client['id']}:{target_ym}:manual{stamp}"
    allp[key] = pending
    _save_pendings(allp)
    return {"ok": True, "key": key, "amount": amount, "qty": qty}


def prepare_all(target_ym: str | None = None, soffice: str = "soffice",
                workdir: str | Path = ".") -> dict:
    """全アクティブ請求先の当月分を作成し、まとめてスマホへ承認通知。"""
    if target_ym is None:
        target_ym = datetime.now().strftime("%Y-%m")
    m = int(target_ym[5:7])
    prepared, skipped, already = [], [], []
    for c in get_clients():
        if not c.get("active", True):
            continue
        r = prepare_client(c, target_ym, soffice=soffice, workdir=workdir)
        {"prepared": prepared, "already": already}.get(r["status"], skipped).append(r)
    waiting = [a for a in already if a["unconfirmed"]]
    if waiting:
        _ntfy("Invoice: CHECK DRAFT",
              f"📝 {m}月分は作成済みの未確定の請求書があるため、新しく作りませんでした。"
              "金額を確認してください。\n"
              + "\n".join(f"・{a['name']} ¥{a['amount']:,}" for a in waiting),
              priority="high", tags="warning")

    app_url = config.get_secret("APP_URL", "")
    click = f"{app_url.rstrip('/')}/?tab=billing" if app_url else ""
    actions = f"view, Open app, {click}, clear=true" if click else ""
    if prepared:
        lines = "\n".join(f"・{p['name']} ¥{p['amount']:,}" for p in prepared)
        warn = ("\n⚠️ 0件/要確認: " + "、".join(s["name"] for s in skipped)) if skipped else ""
        _ntfy("Invoice: APPROVE?",
              f"📨 {m}月分の請求書ができました（{len(prepared)}件）。送信してよろしいですか？\n"
              f"{lines}{warn}\n→ アプリで内容を確認し『送信する』を押してください。",
              priority="high", tags="rice,email", click=click, actions=actions)
    elif skipped:
        _ntfy("Invoice: NEEDS CHECK",
              f"⚠️ {m}月分は送信対象がありませんでした（{len(skipped)}件 要確認）。\n"
              + "、".join(s["name"] for s in skipped), priority="high", tags="warning")
    return {"target_ym": target_ym, "prepared": prepared, "skipped": skipped}


def _finalize_pending(pending_key: str, p: dict, allp: dict) -> None:
    """確定済みとして記録する（送信・手渡し確定の共通処理）。

    書類番号は作成時点で既に予約済み（prepare_client/prepare_manual）なので、
    ここでは更新しない。確定時に更新すると、確定前に他の下書きが新しい番号を
    既に払い出していた場合、番号を巻き戻して次回また重複させてしまう。
    """
    p["status"] = "sent"
    p["sent_at"] = datetime.now().isoformat(timespec="seconds")
    p["synced_to_xlsx"] = False
    p["synced_to_folder"] = False
    allp[pending_key] = p
    _save_pendings(allp)
    _learn_price(p, allp)
    hist = db.get_setting(HISTORY_KEY) or []
    hist.append({k: p[k] for k in ("client_id", "client_name", "target_ym",
                                   "doc_number", "amount", "sent_at")})
    db.set_setting(HISTORY_KEY, hist)


@_locked
def send_pending(pending_key: str) -> dict:
    """承認待ち1件をメールで顧客へ送信し、確定する。pending_key='client:ym'。"""
    allp = get_pendings(fresh=True)
    p = allp.get(pending_key)
    if not p:
        return {"ok": False, "msg": "対象の請求書が見つかりません"}
    if p.get("status") == "sent":
        return {"ok": False, "msg": "既に確定済みです"}
    client = get_client(p["client_id"])
    if not client:
        return {"ok": False, "msg": "請求先マスタが見つかりません"}
    y, m = int(p["target_ym"][:4]), p["month"]
    subject = client["subject_tmpl"].format(year=y, month=m)
    body = client["body_tmpl"].format(year=y, month=m)
    ok, msg = _smtp_send(subject, body, base64.b64decode(pdf_of(p)),
                         p["pdf_name"], to_addr=p["email"])
    if not ok:
        _ntfy("Invoice: SEND FAILED",
              f"⚠️ {p['client_name']} {m}月分の送信に失敗：{msg}",
              priority="high", tags="warning")
        return {"ok": False, "msg": msg}
    _finalize_pending(pending_key, p, allp)
    _ntfy("Invoice: SENT",
          f"✅ {p['client_name']} {m}月分を送信しました。\n"
          f"金額 ¥{p['amount']:,} / 宛先 {p['email']} / 書類番号 {p['doc_number']}",
          tags="white_check_mark")
    return {"ok": True, "msg": msg, "pending": p}


@_locked
def confirm_pending(pending_key: str) -> dict:
    """メール送信を伴わずに最終確定する（手渡し・郵送などメール宛先が無い請求先向け）。

    確定した時点で書類番号は動かさず、そのままローカルの発行書類フォルダへ
    保存できるようにする（sync_invoices）。呼び出し側でsync_invoices()を
    続けて呼ぶこと（PC上ならその場で保存、クラウドなら常駐エージェントが
    次回のポーリングで保存する）。
    """
    allp = get_pendings(fresh=True)
    p = allp.get(pending_key)
    if not p:
        return {"ok": False, "msg": "対象の請求書が見つかりません"}
    if p.get("status") == "sent":
        return {"ok": False, "msg": "既に確定済みです"}
    if not get_client(p["client_id"]):
        return {"ok": False, "msg": "請求先マスタが見つかりません"}
    _finalize_pending(pending_key, p, allp)
    _ntfy("Invoice: CONFIRMED",
          f"✅ {p['client_name']} {p['month']}月分を確定しました（手渡し・郵送等）。\n"
          f"金額 ¥{p['amount']:,} / 書類番号 {p['doc_number']}",
          tags="white_check_mark")
    return {"ok": True, "pending": p}


@_locked
def discard_pending(pending_key: str) -> None:
    allp = get_pendings(fresh=True)
    if pending_key in allp:
        del allp[pending_key]
        _save_pendings(allp)


# ===== 領収書：発行記録とPC側フォルダ保存 ==========================================
RECEIPTS_KEY = "billing_receipts"  # {receipt_id: {...}}
RECEIPT_SEQ_KEY = "billing_receipt_seq"  # 領収書専用の通し番号（最後に払い出した番号）


@_locked
def next_receipt_no() -> int:
    """領収書専用の通し番号を1つ払い出す（請求書のdoc_numberとは独立の採番）。

    以前は請求書のdoc_numberをそのまま流用していたため、請求先ごとに別々に
    採番される請求書番号（どの請求先も最初の請求書は260001）とかぶり、
    領収書だけを見ると連番になっていなかった（例：全件260001）。
    """
    n = int(db.get_setting(RECEIPT_SEQ_KEY) or 260000) + 1
    db.set_setting(RECEIPT_SEQ_KEY, n)
    return n


def _receipt_matches(v: dict, client_id: str, issue_date: date, invoice_key: str) -> bool:
    """再発行として置き換える対象か。請求書に紐づく領収書は、その請求書のものだけ。
    紐づけ前に作った古い記録（invoice_key無し）は、同じ請求先・同じ発行日なら同じものとみなす。"""
    if invoice_key and v.get("invoice_key") == invoice_key:
        return True
    if v.get("invoice_key"):
        return False
    return v.get("client_id") == client_id and v.get("issue_date") == issue_date.isoformat()


def receipt_doc_no(client_id: str, issue_date: date, invoice_key: str = "") -> int:
    """領収書の書類番号。同じ請求書の再発行なら前回と同じ番号、初めてなら新しく払い出す。"""
    for v in (db.get_setting(RECEIPTS_KEY) or {}).values():
        if _receipt_matches(v, client_id, issue_date, invoice_key) and v.get("doc_number"):
            return int(v["doc_number"])
    return next_receipt_no()


def receipts_for(pending_key: str, p: dict) -> list[tuple[str, dict]]:
    """この請求書に紐づく発行済みの領収書（新しい順）。"""
    out = []
    for rid, v in (db.get_setting(RECEIPTS_KEY) or {}).items():
        if v.get("invoice_key") == pending_key or (
                not v.get("invoice_key") and v.get("client_id") == p["client_id"]
                and v.get("issue_date") == p["issue_date"]):
            out.append((rid, v))
    return sorted(out, key=lambda t: t[1].get("created_at", ""), reverse=True)


@_locked
def save_receipt(client_id: str, issue_date: date, doc_no, pdf_bytes: bytes,
                 filename: str, payment_method: str, amount: int,
                 invoice_key: str = "", honorific: str = "御中") -> str:
    """発行した領収書をDBに記録する（発行ボタンを押した時点で呼ぶ）。

    アプリ本体はクラウドでも動くためPCのフォルダへ直接は保存できない。
    ここでは記録を残し、実際のファイル書き出しは sync_receipts() が行う
    （PC上で使っているときは発行直後に、クラウド経由なら常駐エージェントが）。

    同じ請求書の領収書は「再発行」とみなして置き換える（記録もPCのファイルも
    増やさない）。前回書き出したファイルと名前が変わる場合（発行日が変わった等）は、
    sync_receipts() が旧ファイルを消す。
    """
    receipts = db.get_setting_live(RECEIPTS_KEY) or {}
    prev = ""
    for old in [k for k, v in receipts.items()
                if _receipt_matches(v, client_id, issue_date, invoice_key)]:
        v = receipts.pop(old)
        prev = prev or _rec_path(v, "領収書") or v.get("prev_path", "")
    rid = f"{client_id}:{issue_date.isoformat()}:{int(datetime.now().timestamp())}"
    receipts[rid] = {
        "client_id": client_id, "issue_date": issue_date.isoformat(), "doc_number": doc_no,
        "amount": amount, "payment_method": payment_method, "invoice_key": invoice_key,
        "honorific": honorific,
        "pdf_b64": base64.b64encode(pdf_bytes).decode("ascii"), "filename": filename,
        "created_at": datetime.now().isoformat(timespec="seconds"), "synced_to_folder": False,
        "prev_path": prev,
    }
    db.set_setting(RECEIPTS_KEY, receipts)
    return rid


def _folder_label(folder: Path) -> str:
    """フォルダ名から並び替え用の接頭辞を落とした表記を返す。

    発行書類の下は「k_京香様」のように頭文字を付けて並べているが、その接頭辞は
    ファイル名には入れない（20260829_京香様_領収書.pdf のままにする）。
    """
    return re.sub(r"^[0-9A-Za-z]{1,3}_", "", folder.name)


def folder_configured(client: dict) -> bool:
    """保存先が設定されているかどうか（フォルダが実在するかは問わない）。

    receipts_folder() はPCにフォルダが無いと None を返すため、クラウドでは
    「未設定」と「PCが手元に無いだけ」を区別できない。設定漏れの警告には
    こちらを使う。
    """
    return bool((client.get("folder") or "").strip()
                or (client.get("local_xlsx") or "").strip())


def receipts_folder(client: dict) -> Path | None:
    """請求先のローカル保存フォルダ。無ければ作る（PC以外ではNone）。

    folder（「発行書類」直下のフォルダ名。例：k_京香様）を優先する。設定されて
    いれば実体が無くても作成するので、取引先を増やすときにエクスプローラーで
    先にフォルダを用意しておく必要はない。
    folder が空のときは、従来どおり local_xlsx（Excel台帳のパス）から解決する。
    """
    name = (client.get("folder") or "").strip()
    if name:
        if not config.DOCS_ROOT.exists():
            return None      # クラウド等、発行書類フォルダが無い環境
        p = config.DOCS_ROOT / name
        p.mkdir(parents=True, exist_ok=True)
        return p
    xlsx = client.get("local_xlsx") or ""
    if not xlsx:
        return None
    p = Path(xlsx)
    if not p.exists():
        return None
    return p if p.is_dir() else p.parent


def _rec_path(rec: dict, suffix: str) -> str:
    """その記録を最後に書き出したファイルのパス。書き出し済みだが記録が無い古いものは、
    当時の命名規則（日付_フォルダ名_種別.pdf）から復元する。"""
    if rec.get("synced_path"):
        return rec["synced_path"]
    if not rec.get("synced_to_folder"):
        return ""
    folder = receipts_folder(get_client(rec["client_id"]) or {})
    if not folder:
        return ""
    return str(folder / f"{rec['issue_date'].replace('-', '')}_{_folder_label(folder)}_{suffix}.pdf")


def _write_synced(key: str, rec: dict, records: dict, suffix: str, folder: Path) -> Path:
    """PDFを発行書類フォルダへ書き出す。

    ・同じ日・同じ種別の別の書類（例：同じ日に2通の請求書）と名前がぶつかるときは、
      書類番号を付けて別名にする（上書きで片方が消えないように）
    ・同じ書類の再発行は同じ名前で上書きする。日付が変わって名前が変わるときは
      旧ファイルを消す（PCに重複して残さない）
    """
    owners = {}
    for k, r in records.items():
        if k != key and r.get("synced_to_folder"):
            pth = _rec_path(r, suffix)
            if pth:
                owners[pth] = k
    d = rec["issue_date"].replace("-", "")
    path = folder / f"{d}_{_folder_label(folder)}_{suffix}.pdf"
    if str(path) in owners:
        path = folder / f"{d}_{_folder_label(folder)}_{suffix}_{rec['doc_number']}.pdf"
    path.write_bytes(base64.b64decode(pdf_of(rec)))
    prev = rec.pop("prev_path", "") or ""
    if prev and prev != str(path) and prev not in owners:
        try:
            pp = Path(prev)
            if pp.exists() and pp.resolve().parent == folder.resolve():
                pp.unlink()
        except OSError:
            pass
    rec["synced_path"] = str(path)
    rec["synced_to_folder"] = True
    rec["synced_at"] = datetime.now().isoformat(timespec="seconds")
    return path


@_locked
def sync_receipts() -> list[dict]:
    """【PC側】未保存の領収書をクライアントのローカルフォルダ（発行書類/○○様/）へ書き出す。

    ファイル名はフォルダ名（例：鉄板焼きかいか様）から組み立てる。DB上の
    請求先名（例：鉄板焼きかいか（グラナダ）様、アプリ内部の識別用の長い表記）を
    そのまま使うと、既存の請求書PDF（発行書類/鉄板焼きかいか様/…_鉄板焼きかいか様_
    請求書.pdf）と命名規則がずれるため、フォルダ名に合わせて統一する。
    """
    out = []
    receipts = db.get_setting_live(RECEIPTS_KEY) or {}
    changed = False
    for rid, r in receipts.items():
        if r.get("synced_to_folder"):
            continue
        client = get_client(r["client_id"]) or {}
        folder = receipts_folder(client)
        if not folder:
            continue  # ローカルフォルダ未設定の請求先はPDFダウンロードのみ（クラウド保管）
        path = _write_synced(rid, r, receipts, "領収書", folder)
        changed = True
        out.append({"id": rid, "client": client.get("name", r["client_id"]),
                    "path": str(path)})
    if changed:
        db.set_setting(RECEIPTS_KEY, receipts)
    return out


def _has_ledger(client: dict) -> bool:
    """local_xlsx が実在するExcel台帳ファイルか（フォルダのパスや空欄は台帳ではない）。"""
    x = (client.get("local_xlsx") or "").strip()
    return bool(x) and Path(x).is_file()


@_locked
def sync_invoices() -> list[dict]:
    """【PC側】確定済み（送信・最終確定）だが未保存の請求書PDFを
    クライアントのローカルフォルダ（発行書類/○○様/）へ書き出す。

    Excel台帳（local_xlsx）を使っている請求先は sync_local_xlsx() 側で
    台帳への追記とあわせてPDFも出力されるため、ここでは対象外にする
    （二重に書き出さないため）。folder のみ設定している、手渡し・郵送中心の
    請求先が対象。
    """
    out = []
    allp = get_pendings(fresh=True)
    changed = False
    for key, p in allp.items():
        if p.get("status") != "sent" or p.get("synced_to_folder"):
            continue
        client = get_client(p["client_id"]) or {}
        if _has_ledger(client):
            continue
        folder = receipts_folder(client)
        if not folder:
            continue  # ローカルフォルダ未設定の請求先はPDFダウンロードのみ（クラウド保管）
        path = _write_synced(key, p, allp, "請求書", folder)
        changed = True
        out.append({"key": key, "client": client.get("name", p["client_id"]),
                    "path": str(path)})
    if changed:
        _save_pendings(allp)
    return out


# ===== PC側：ローカルExcel台帳へ同期追記 =========================================
@_locked
def sync_local_xlsx() -> list[dict]:
    """送信済みだがローカル台帳未反映の請求書を、各請求先のlocal_xlsxへ追記。"""
    out = []
    allp = get_pendings(fresh=True)
    changed = False
    for key, p in allp.items():
        if p.get("status") != "sent" or p.get("synced_to_xlsx"):
            continue
        client = get_client(p["client_id"]) or {}
        # local_xlsx にはExcel台帳のファイル、または領収書の保存先フォルダだけを
        # 設定している請求先がある。フォルダをExcelとして開こうとすると毎回失敗して
        # 同期が延々と再試行になるため、実ファイルのときだけ台帳追記を行う。
        if not _has_ledger(client):
            continue  # 台帳が無い請求先のPDFは sync_invoices() が保存する
        xlsx = client["local_xlsx"].strip()
        from lib import granada_invoice as gi  # win32com（PC専用）
        info = gi.generate(p["target_ym"], p["qty"], xlsx_path=Path(xlsx),
                           out_dir=Path(xlsx).parent, doc_no=p["doc_number"],
                           item_desc=client.get("item_desc") or None)
        p["synced_to_xlsx"] = True
        p["synced_at"] = datetime.now().isoformat(timespec="seconds")
        changed = True
        out.append({"client": p["client_name"], "sheet": info["sheet_name"]})
    if changed:
        _save_pendings(allp)
    return out


def main() -> None:
    """月次自動請求（--prepare）のみ。数量・単価の修正や手入力作成はアプリ内で
    即時に行う（lib/invoice_pdf.py）ため、GitHub Actions経由のCLIからは行わない。"""
    import argparse
    ap = argparse.ArgumentParser(description="月次請求 クラウド版（複数請求先）")
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--month")
    ap.add_argument("--soffice", default="soffice")
    ap.add_argument("--workdir", default=".")
    a = ap.parse_args()
    try:
        print(prepare_all(a.month, soffice=a.soffice, workdir=a.workdir))
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        _ntfy("Invoice: ERROR",
              f"❌ クラウド月次処理でエラー: {type(e).__name__}: {e}",
              priority="urgent", tags="rotating_light")
        raise


if __name__ == "__main__":
    main()
