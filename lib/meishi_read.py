# -*- coding: utf-8 -*-
"""名刺の画像を文字にして、氏名・会社名・電話などの項目に分ける。

- 文字の読み取りは Google Cloud Vision（月1,000画像まで無料）。1か月 MONTHLY_LIMIT 画像で自動的に止める
- 鍵：Google Cloud で動いているときは、そのサーバー自身の権限を使うので鍵は要らない。
  それ以外の場所では GOOGLE_VISION_API_KEY があるときだけ使える
- Visionが返すのは文字と位置だけなので、項目分けはこのファイルの決まり（parse）で行う。
  迷った項目は checks に入れ、確認画面で色を付ける。確定するのは必ず人
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import statistics
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import insert, select, update

from . import config, db

MONTHLY_LIMIT = 900
_URL = "https://vision.googleapis.com/v1/images:annotate"
_META = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_token: tuple[str, float] = ("", 0.0)

FIELDS = ("name", "kana", "company", "department", "title", "tel", "mobile", "email", "zip", "address", "url")


class ReadError(Exception):
    """画面にそのまま出せる、読み取りの失敗理由。"""


# ---------------------------------------------------------------------------
# 今月の回数（無料枠を超えないように、送る前に数える）
# ---------------------------------------------------------------------------
def _month_key() -> str:
    # Googleの請求の月は米国太平洋時間で区切られるので、それに合わせる
    return "meishi_reads_" + datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m")


def used_this_month() -> int:
    return int(db.get_setting(_month_key(), 0) or 0)


def _reserve(n: int) -> None:
    """n画像ぶんの枠を取る。上限を超えるなら、1枚も送らずに止める。"""
    key, t = _month_key(), db.settings
    with db.get_engine().begin() as c:
        row = c.execute(select(t.c.value).where(t.c.key == key).with_for_update()).first()
        now = int(json.loads(row[0])) if row else 0
        if now + n > MONTHLY_LIMIT:
            raise ReadError(f"今月の読み取りは上限（{MONTHLY_LIMIT}画像）に達しました。料金がかからないように止めています。"
                            "写真は保存してあるので、来月読み取るか、手で入力してください。")
        if row:
            c.execute(update(t).where(t.c.key == key).values(value=json.dumps(now + n)))
        else:
            c.execute(insert(t).values(key=key, value=json.dumps(n)))
    db.clear_cache("setting:" + key)


# ---------------------------------------------------------------------------
# Google Cloud Vision
# ---------------------------------------------------------------------------
def available() -> bool:
    return bool(os.environ.get("K_SERVICE") or config.get_secret("GOOGLE_VISION_API_KEY"))


def _auth_headers() -> dict:
    global _token
    if not os.environ.get("K_SERVICE"):
        key = config.get_secret("GOOGLE_VISION_API_KEY")
        if not key:
            raise ReadError("この場所では自動読み取りを使えません。手で入力してください。")
        return {"X-Goog-Api-Key": key}
    if _token[1] < time.time() + 60:
        req = urllib.request.Request(_META, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read())
        _token = (d["access_token"], time.time() + int(d["expires_in"]))
    return {"Authorization": "Bearer " + _token[0]}


def _annotate(images: list[bytes]) -> list[dict]:
    """画像をVisionへ送り、画像ごとの結果を返す。画像はどこにも保存させない（即時処理）。"""
    body = json.dumps({"requests": [{
        "image": {"content": base64.b64encode(b).decode("ascii")},
        "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
        "imageContext": {"languageHints": ["ja"]},
    } for b in images]}).encode("utf-8")
    try:
        headers = {"Content-Type": "application/json", **_auth_headers()}
        with urllib.request.urlopen(urllib.request.Request(_URL, data=body, headers=headers), timeout=60) as r:
            out = json.loads(r.read())["responses"]
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ReadError("Googleの読み取り機能（Cloud Vision API）がまだ使えない設定です。") from e
        raise ReadError(f"読み取りに失敗しました（{e.code}）。少し待って、もう一度お試しください。") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ReadError("読み取りの通信に失敗しました。もう一度お試しください。") from e
    for r in out:
        if r.get("error"):
            raise ReadError("画像を読み取れませんでした。撮り直すか、手で入力してください。")
    return out


def read(images: list[bytes]) -> dict:
    """名刺1枚（表、あれば裏）を読む。{"text": 全文, "fields": {...}, "checks": [迷った項目]}"""
    _reserve(len(images))
    sides = [lines_of(r) for r in _annotate(images)]
    fields, checks = parse(sides[0])
    for extra in sides[1:]:                       # 裏は、表に無かった項目だけを足す
        f2, c2 = parse(extra)
        front_empty = not sides[0]
        for k in FIELDS:
            if fields[k] or not f2[k] or (k in ("name", "kana", "title", "department") and not front_empty):
                continue
            fields[k] = f2[k]
            checks = [c for c in checks if c != k] + ([k] if k in c2 or k in ("company", "address") else [])
    return {"text": "\n―― 裏 ――\n".join("\n".join(ln["text"] for ln in s) for s in sides),
            "fields": fields, "checks": sorted(set(checks), key=FIELDS.index)}


# ---------------------------------------------------------------------------
# Visionの結果 → 行（文字・大きさ・中心の位置・確からしさ）
# ---------------------------------------------------------------------------
def _box(node: dict) -> list[tuple[float, float]]:
    return [(v.get("x", 0), v.get("y", 0)) for v in (node.get("boundingBox") or {}).get("vertices", [])]


def lines_of(resp: dict) -> list[dict]:
    out: list[dict] = []
    buf: dict = {}

    def flush():
        text = re.sub(r"\s+", " ", buf.get("t", "")).strip()
        if text:
            out.append({"text": text, "size": statistics.median(buf["s"]) if buf["s"] else 0.0,
                        "x": statistics.fmean(p[0] for p in buf["p"]) if buf["p"] else 0.0,
                        "y": statistics.fmean(p[1] for p in buf["p"]) if buf["p"] else 0.0,
                        "conf": min(buf["c"], default=1.0)})
        buf.update(t="", s=[], p=[], c=[])

    flush()
    for page in (resp.get("fullTextAnnotation") or {}).get("pages", []):
        for block in page.get("blocks", []):
            for para in block.get("paragraphs", []):
                for word in para.get("words", []):
                    if word.get("confidence"):
                        buf["c"].append(word["confidence"])
                    for sym in word.get("symbols", []):
                        buf["t"] += sym.get("text", "")
                        b = _box(sym)
                        if len(b) == 4:
                            # 写真が横向きでも変わらないように、1文字の長いほうの辺を文字の大きさとする
                            buf["s"].append(max(math.dist(b[0], b[1]), math.dist(b[1], b[2])))
                            buf["p"].extend(b)
                        kind = (((sym.get("property") or {}).get("detectedBreak")) or {}).get("type", "")
                        if kind in ("SPACE", "SURE_SPACE"):
                            buf["t"] += " "
                        elif kind in ("EOL_SURE_SPACE", "LINE_BREAK", "HYPHEN"):
                            flush()
                flush()
    return out


# ---------------------------------------------------------------------------
# 行 → 項目
# ---------------------------------------------------------------------------
_PREFS = ("北海道|青森県|岩手県|宮城県|秋田県|山形県|福島県|茨城県|栃木県|群馬県|埼玉県|千葉県|東京都|神奈川県|"
          "新潟県|富山県|石川県|福井県|山梨県|長野県|岐阜県|静岡県|愛知県|三重県|滋賀県|京都府|大阪府|兵庫県|"
          "奈良県|和歌山県|鳥取県|島根県|岡山県|広島県|山口県|徳島県|香川県|愛媛県|高知県|福岡県|佐賀県|長崎県|"
          "熊本県|大分県|宮崎県|鹿児島県|沖縄県")
_ADDR = re.compile(rf"(?:{_PREFS}|[一-龥]{{2,3}}[都道府県](?=[一-龥ぁ-んァ-ヶ]{{1,7}}[市区町村郡]))"
                   r".*?[市区町村郡].*")
_CITY = re.compile(r"[一-龥ぁ-んァ-ヶ]{1,7}(?:市|区|郡)[一-龥ぁ-んァ-ヶ].*\d.*")
_ADDR_NEXT = re.compile(r"^(?:字|大字|\d+[-の番丁]|\d+$)|(?:ビル|ビルディング|マンション|ハイツ|タワー|棟|\d階|\d+F|\d号室?|番地)", re.I)
_ZIP = re.compile(r"〒?\s*(?<![\d-])(\d{3})\s?-\s?(\d{4})(?![\d-])")
_MAIL = re.compile(r"[A-Za-z0-9._%+\-]+\s?@\s?[A-Za-z0-9\-]+(?:\s?\.\s?[A-Za-z0-9\-]+)+")
_WEB = re.compile(r"(?:https?\s?:\s?//\s?|www\s?\.\s?)[A-Za-z0-9\-._~/?#%&=+]+"
                  r"|(?<![@\w.\-])(?:[a-z0-9\-]+\.)+(?:jp|com|net|org|shop|farm|info|biz|tokyo)(?:/[A-Za-z0-9\-._~/?#%&=+]*)?(?![\w@])",
                  re.I)
_TEL = re.compile(r"(?<![\d-])(?:\+\s?81[\s\-.]?(?:\(0\))?[\s\-.]?|\(?0)\d{1,4}\)?[\s\-.(/]{0,2}\d{1,4}[\s\-.)/]{0,2}\d{3,4}(?![\d])")
_FAX = re.compile(r"(?:FAX|ファックス|ファクス|ファクシミリ|(?:^|[^A-Za-z])F)[\s.:/)\]】]*$", re.I)
_LABEL = re.compile(r"(?:E\s?-?\s?mail|mail|メール(?:アドレス)?|TEL|FAX|電話(?:番号)?|携帯(?:電話)?|直通|代表(?=[\s:]|$)|URL|HP|"
                    r"Web(?:site)?|Mobile|Phone|ホームページ|フリーダイヤル|(?<![A-Za-z])[TFMEH](?![A-Za-z]))[\s.:：/)]*", re.I)
_CO_STRONG = re.compile(r"株式会社|有限会社|合同会社|合資会社|合名会社|\((?:株|有|同|資|名|農)\)|[社財]団法人|協同組合|組合法人|"
                        r"特定非営利活動法人|NPO法人|学校法人|医療法人|社会福祉法人|Co\.?\s?,?\s?Ltd|\bInc\b|\bLLC\b|Corporation", re.I)
_CO_ONLY = re.compile(r"^(?:株式会社|有限会社|合同会社|(?:一般|公益)?[社財]団法人|特定非営利活動法人)$")
_CO_WEAK = re.compile(r"農園|ファーム|farm|食堂|レストラン|居酒屋|ホテル|hotel|旅館|温泉|商店|商会|酒造|米穀|製作所|工業|産業|"
                      r"銀行|信用金庫|市役所|役場|県庁|農協|^JA|大学|高校|病院|クリニック|事務所|カフェ|cafe|キッチン|ダイニング|"
                      r"弁当|(?:店|亭|屋|庵|荘|館|園|堂|社|局|所)$", re.I)
_TITLES = ("代表取締役|取締役|代表社員|業務執行社員|執行役員|監査役|社長|副社長|会長|副会長|専務理事|専務|常務理事|常務|理事長|理事|"
           "代表|本部長|支社長|支店長|副支店長|事業部長|部長代理|次長|副部長|部長|課長代理|課長補佐|課長|係長|主任|主査|主事|主幹|"
           "局長|所長|室長|工場長|センター長|店長|副店長|店主|女将|若女将|総支配人|副支配人|支配人|総料理長|副料理長|料理長|シェフ|オーナー|園主|"
           "農場長|組合長|マネージャー|マネジャー|リーダー|チーフ|ディレクター|プロデューサー|アドバイザー|コンサルタント|"
           "エンジニア|デザイナー|バイヤー|参与|顧問|相談役|参事|技師|社員|担当")
_TITLE_HEAD = re.compile(rf"^(?:{_TITLES})+")
_TITLE_TOK = re.compile(rf"^(?:[一-龥ァ-ヶーA-Za-z・]{{0,10}})(?:{_TITLES})(?:兼[一-龥ァ-ヶー]+)?$")
_TITLE_EN = re.compile(r"\b(?:President|CEO|COO|CFO|CTO|Director|Manager|Owner|Chef|Sales|Representative)\b", re.I)
_DEPT_TOK = re.compile(r"^[一-龥ぁ-んァ-ヶーA-Za-z0-9・]{2,}(?:部|課|室|係|局|グループ|チーム|センター|支店|支社|本店|本社|営業所|事業所|工場|支所|出張所)$")
_NAMES_LIKE_DEPT = {"長谷部", "日下部", "曽我部", "長曽我部", "物部", "阿部", "安部", "服部", "渡部", "磯部", "園部", "軽部", "矢部", "岡部"}
_CJK_NAME = re.compile(r"^[一-龥々〆ヶヵぁ-んァ-ヶー]{2,8}$")
_KANA = re.compile(r"^[ぁ-んァ-ヶー・ ]{3,16}$")
_LATIN_NAME = re.compile(r"^[A-Z][A-Za-z\-]+ [A-Z][A-Za-z\-]+$")
_DASH = re.compile(r"(?<=[\d)])\s*[‐‑‒–—―−ーｰ─~]\s*(?=[\d(])")
_TLD = re.compile(r"\.(?:jp|com|net|org|info|biz|shop|farm|io|tokyo|me|cc|tv|dev|app)$")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").replace("\u3000", " ")
    return re.sub(r"\s+", " ", _DASH.sub("-", s)).strip()


def format_tel(raw: str) -> str:
    """電話番号を 090-0000-0000 の形にそろえる。区切りが読めなければ、分かる範囲で区切る。"""
    s = _norm(raw)
    s = re.sub(r"^\+\s?81[\s\-.]?(?:\(0\))?[\s\-.]?0?", "0", s)
    parts = [p for p in re.split(r"\D+", s) if p]
    d = "".join(parts)
    if len(parts) == 3 and 10 <= len(d) <= 11:
        return "-".join(parts)
    if len(d) == 11:
        return f"{d[:3]}-{d[3:7]}-{d[7:]}"
    if len(d) == 10 and d.startswith(("03", "06")):
        return f"{d[:2]}-{d[2:6]}-{d[6:]}"
    if len(d) == 10 and d.startswith(("0120", "0800")):
        return f"{d[:4]}-{d[4:7]}-{d[7:]}"
    if len(d) == 10 and len(parts) == 2 and len(parts[0]) <= 5:
        return "-".join(parts)
    return d


def _to_kana(s: str) -> str:
    return re.sub(r"[ぁ-ゖ]", lambda m: chr(ord(m[0]) + 0x60), s)


def parse(lines: list[dict]) -> tuple[dict, list[str]]:
    """行の一覧から項目を取り出す。（項目, 迷った項目の名前）を返す。"""
    f = {k: "" for k in FIELDS}
    checks: set[str] = set()
    rows = [{**ln, "t": _norm(ln["text"]), "i": i} for i, ln in enumerate(lines)]
    rows = [r for r in rows if r["t"]]
    if not rows:
        return f, ["name", "company"]
    mid = statistics.median(r["size"] for r in rows) or 1.0

    # ---- 1. 書式で決まるもの（メール・URL・郵便番号・電話） ----
    zip_row = None
    for n, r in enumerate(rows):
        t = r["t"]
        m = _MAIL.search(t)
        if m:
            mail = re.sub(r"\s", "", m[0]).strip(".-").lower()
            if not f["email"]:
                f["email"] = mail
                if r["conf"] < .8 or not _TLD.search(mail):
                    checks.add("email")
            t = t[:m.start()] + " " + t[m.end():]
        m = _WEB.search(t)
        if m:
            f["url"] = f["url"] or re.sub(r"\s", "", m[0]).rstrip(".")
            t = t[:m.start()] + " " + t[m.end():]
        m = _ZIP.search(t)
        if m and ("〒" in m[0] or not re.search(r"\d", t[:m.start()])):
            if not f["zip"]:
                f["zip"], zip_row = f"{m[1]}-{m[2]}", n
            t = t[:m.start()] + " " + t[m.end():]
        end, rest = 0, ""
        for m in _TEL.finditer(t):
            digits = re.sub(r"\D", "", re.sub(r"^\+\s?81[\s\-.]?(?:\(0\))?0?", "0", m[0]))
            if len(digits) not in (10, 11):
                continue
            label = t[end:m.start()]
            rest += _FAX.sub(" ", label) + " "
            end = m.end()
            if not label.strip() and n and len(rows[n - 1]["t"]) <= 8:
                label = rows[n - 1]["t"]             # 「FAX」だけの行の次に番号がある形
            is_fax = bool(_FAX.search(label)) and not re.search(r"TEL|電話|(?:^|\W)T\W*[/・&]", label, re.I)
            if is_fax:
                continue
            key = "mobile" if digits.startswith(("070", "080", "090")) else "tel"
            if not f[key]:
                f[key] = format_tel(m[0])
                if r["conf"] < .8 or (len(digits) == 11) != (digits.startswith(("050", "070", "080", "090"))):
                    checks.add(key)
        t = rest + t[end:]
        r["rest"] = re.sub(r"\s+", " ", _LABEL.sub(" ", t)).strip(" :/|・,、") if t != r["t"] or _LABEL.match(t) else t

    # ---- 2. 住所 ----
    used: set[int] = set()

    def address_from(n: int, text: str) -> None:
        used.add(n)
        f["address"] = text.strip()
        for j in range(n + 1, min(n + 3, len(rows))):       # 番地や建物名が次の行に分かれている形
            nx = rows[j]
            if nx["rest"] == nx["t"] and _ADDR_NEXT.search(nx["t"]) and len(nx["t"]) <= 30 \
                    and not _CO_STRONG.search(nx["t"]) and nx["size"] < mid * 1.4:
                f["address"] += " " + nx["t"]
                used.add(j)
            else:
                break

    for n, r in enumerate(rows):
        m = _ADDR.search(r["rest"])
        nxt = rows[n + 1]["rest"] if n + 1 < len(rows) else ""
        if m and (re.search(r"\d", m[0]) or zip_row in (n, n - 1) or re.match(r"[\d字]", nxt)):
            address_from(n, m[0])
            break
    if not f["address"]:
        for n, r in enumerate(rows):
            m = _CITY.search(r["rest"])
            if m:
                address_from(n, m[0])
                checks.add("address")
                break
    if not f["address"] and zip_row is not None:
        n = zip_row if rows[zip_row]["rest"] else zip_row + 1
        if n < len(rows) and len(rows[n]["rest"]) >= 5:
            address_from(n, rows[n]["rest"])
            checks.add("address")
    if f["address"] and not re.search(r"\d", f["address"]):
        checks.add("address")

    # ---- 3. 会社名 ----
    best = None
    for n, r in enumerate(rows):
        t = r["rest"]
        if n in used or not t or len(t) > 40:
            continue
        strong, weak = bool(_CO_STRONG.search(t)), bool(_CO_WEAK.search(t))
        if not (strong or weak) or (not strong and _is_dept_or_title(t)):
            continue
        if not strong and re.search(r"[をはがにへ]|ます|です|。|、", t):
            continue                                  # 「〜を作る農園」のような宣伝文
        score = (10 if strong else 3) + min(r["size"] / mid, 3) - n * .05
        if best is None or score > best[0]:
            best = (score, n, strong)
    if best:
        n = best[1]
        used.add(n)
        f["company"] = rows[n]["rest"]
        if _CO_ONLY.match(f["company"]) and n + 1 < len(rows) and n + 1 not in used \
                and not _is_dept_or_title(rows[n + 1]["rest"].replace(" ", "")):   # 「株式会社」だけで改行
            f["company"] += rows[n + 1]["rest"]
            used.add(n + 1)
        if not best[2]:
            checks.add("company")
        # 「株式会社○○ 営業部」のように部署や役職まで1行のとき
        head, *tail = f["company"].split(" ")
        while tail and _is_dept_or_title(tail[-1]):
            tok = tail.pop()
            key = "title" if _TITLE_TOK.match(tok) else "department"
            f[key] = (tok + " " + f[key]).strip()
        f["company"] = " ".join([head, *tail])

    # ---- 4. 部署・役職・氏名 ----
    names, kanas = [], []
    for n, r in enumerate(rows):
        t = r["rest"]
        if n in used or not t:
            continue
        toks = t.split(" ")
        if len(toks) > 2 and all(len(x) == 1 for x in toks) and _is_dept_or_title("".join(toks)):
            toks = ["".join(toks)]                                # 「代 表 取 締 役」
        flat = t.replace(" ", "")
        if _KANA.match(t) and not _CO_WEAK.search(flat) and not _is_dept_or_title(flat) and not _FAX.search(flat):
            kanas.append(r)
        left, had_title = [], False
        for tok in toks:
            tok = tok.strip("()【】[]/|・")
            if not tok:
                continue
            if _TITLE_TOK.match(tok) and not _surname_like(tok):
                f["title"] = (f["title"] + " " + tok).strip()
                had_title = True
            elif _is_dept(tok):
                f["department"] = (f["department"] + " " + tok).strip()
                had_title = True
            else:
                m = _TITLE_HEAD.match(tok)
                if m and _CJK_NAME.match(tok[m.end():]):          # 「代表取締役見本太郎」
                    f["title"] = (f["title"] + " " + m[0]).strip()
                    tok, had_title = tok[m.end():], True
                left.append(tok)
        if not left:
            continue
        whole = "".join(left)
        if _CJK_NAME.match(whole) and not re.search(r"\d", whole):
            shown = whole if all(len(x) == 1 for x in left) and len(left) > 2 else " ".join(left)
            score = 2.2 * min(r["size"] / mid, 3)
            score += 1.5 if len(left) == 2 else 0
            score += 1.0 if 3 <= len(whole) <= 5 else (-1.5 if len(whole) > 6 else 0)
            score += 1.2 if had_title else 0
            score += 1.0 if re.search(r"[一-龥]", whole) else -2.0
            score -= 2.5 if re.search(r"[のをはがにとでへ]", whole) and len(whole) > 4 else 0
            score -= 2.0 if _CO_WEAK.search(whole) else 0
            names.append((score, r, shown))
        elif _LATIN_NAME.match(" ".join(left)) and not _TITLE_EN.search(t):
            names.append((-1.0 + r["size"] / mid, r, " ".join(left)))
    names.sort(key=lambda x: -x[0])
    if names:
        score, r, f["name"] = names[0]
        if score < 3 or r["conf"] < .7 or (len(names) > 1 and names[1][0] > score - 1.0):
            checks.add("name")
        near = [k for k in kanas if k is not r and k["size"] < r["size"] * 1.05]
        if near:
            k = min(near, key=lambda k: math.dist((k["x"], k["y"]), (r["x"], r["y"])))
            if math.dist((k["x"], k["y"]), (r["x"], r["y"])) < r["size"] * 9:
                # 1文字だけ離れて読まれた分は、前の文字につなぐ（ミホン タロ ウ → ミホン タロウ）
                f["kana"] = re.sub(r" (?=[ァ-ヶー](?: |$))", "", _to_kana(k["rest"]).strip())
    else:
        checks.add("name")
    if not f["company"]:
        # 決め手の言葉が無いときは、名前以外でいちばん大きい文字を候補にする（ロゴの店名など）
        rest = [r for n, r in enumerate(rows) if n not in used and r["rest"] == r["t"] and (not names or r is not names[0][1])
                and 2 <= len(r["t"]) <= 20 and not _is_dept_or_title(r["t"]) and r not in kanas]
        if rest:
            top = max(rest, key=lambda r: r["size"])
            if top["size"] >= mid * 1.15:
                f["company"] = top["t"]
        checks.add("company")
    return f, sorted(checks, key=FIELDS.index)


def _surname_like(tok: str) -> bool:
    return tok in _NAMES_LIKE_DEPT


def _is_dept(tok: str) -> bool:
    return bool(_DEPT_TOK.match(tok)) and not _surname_like(tok) and not _CO_STRONG.search(tok)


def _is_dept_or_title(t: str) -> bool:
    toks = [x for x in t.split(" ") if x]
    return bool(toks) and all((_TITLE_TOK.match(x) or _is_dept(x)) and not _surname_like(x) for x in toks)
