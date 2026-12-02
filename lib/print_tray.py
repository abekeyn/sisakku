# -*- coding: utf-8 -*-
"""まとめ印刷：A5の書類（請求書・納品書・領収書・お支払い案内）を、A4横1枚に左右2件ずつ並べる。

1件ずつ印刷するとA4横の左半分しか使わない（lib/printing._on_a4）ので、紙がもったいない。
印刷する書類をためておき、まとめて1つのPDFにして常駐プログラムへ送る。

請求書と領収書は番号だけを覚え、印刷するときに最新のPDFを読む（直して作り直した場合に、
古い金額のものを印刷しないため）。納品書とお支払い案内は、追加した時点のPDFを持つ。
"""
from __future__ import annotations

import base64
import io
import math
from datetime import datetime, timedelta

from . import billing, db

KEY = "print_tray"              # [{"id", "title", "b64"?}]
LAST_KEY = "print_tray_last"    # 直前に印刷へ送った中身（印刷できなかったとき戻せる）
RESTORE_MINUTES = 30

_A5 = (419.53, 595.28)
_A4_LANDSCAPE = (841.89, 595.28)


def items() -> list[dict]:
    return db.get_setting(KEY) or []


def sheets(count: int) -> int:
    return math.ceil(count / 2)


def is_a5(pdf_bytes: bytes) -> bool:
    """1ページのA5縦だけを、まとめ印刷の対象にする。"""
    import pypdfium2 as pdfium
    try:
        doc = pdfium.PdfDocument(pdf_bytes)
        if len(doc) != 1:
            return False
        w, h = doc[0].get_size()
    except Exception:  # noqa: BLE001
        return False
    return abs(w - _A5[0]) < 3 and abs(h - _A5[1]) < 3


def title_of(filename: str) -> str:
    return filename.removesuffix(".pdf").replace("_", " ")


def add(tray_id: str, filename: str, pdf_bytes: bytes) -> int:
    """追加して、いまの件数を返す。同じ書類をもう一度追加しても増えない。"""
    entry = {"id": tray_id, "title": title_of(filename)}
    if not tray_id.startswith(("inv:", "rcpt:")):
        entry["b64"] = base64.b64encode(pdf_bytes).decode("ascii")
    cur = [x for x in (db.get_setting_live(KEY) or []) if x["id"] != tray_id]
    cur.append(entry)
    db.set_setting(KEY, cur)
    return len(cur)


def remove(tray_id: str) -> None:
    db.set_setting(KEY, [x for x in (db.get_setting_live(KEY) or []) if x["id"] != tray_id])


def clear() -> None:
    db.set_setting(KEY, [])


def _current_pdf(item: dict) -> bytes | None:
    kind, _, ref = item["id"].partition(":")
    if kind == "inv":
        rec = billing.get_pendings(fresh=True).get(ref)
    elif kind == "rcpt":
        rec = (db.get_setting_live(billing.RECEIPTS_KEY) or {}).get(ref)
    else:
        return base64.b64decode(item["b64"]) if item.get("b64") else None
    return base64.b64decode(billing.pdf_of(rec)) if rec else None


def compose(pdfs: list[bytes]) -> bytes:
    """A5のPDFを順に、A4横の左・右へ実寸で並べる。"""
    import pypdfium2 as pdfium

    out = pdfium.PdfDocument.new()
    sources = [pdfium.PdfDocument(b) for b in pdfs]     # 保存し終わるまで開いておく
    for start in range(0, len(sources), 2):
        sheet = out.new_page(*_A4_LANDSCAPE)
        for side, src in enumerate(sources[start:start + 2]):
            left, bottom, _right, _top = src[0].get_mediabox()
            obj = src.page_as_xobject(0, out).as_pageobject()
            obj.transform(pdfium.PdfMatrix().translate(side * _A4_LANDSCAPE[0] / 2 - left, -bottom))
            sheet.insert_obj(obj)
        sheet.gen_content()
    buf = io.BytesIO()
    out.save(buf)
    return buf.getvalue()


def build() -> tuple[bytes | None, int, list[str]]:
    """(まとめたPDF, 件数, 見つからなかった書類名) を返す。"""
    pdfs, missing = [], []
    for item in db.get_setting_live(KEY) or []:
        pdf = _current_pdf(item)
        if pdf is None:
            missing.append(item["title"])
        else:
            pdfs.append(pdf)
    return (compose(pdfs) if pdfs else None), len(pdfs), missing


def mark_sent() -> None:
    db.set_setting(LAST_KEY, {"at": datetime.now().isoformat(timespec="seconds"),
                              "items": db.get_setting_live(KEY) or []})
    clear()


def last_sent() -> list[dict]:
    """直前に送った中身（一定時間だけ）。"""
    last = db.get_setting(LAST_KEY) or {}
    try:
        recent = datetime.now() - datetime.fromisoformat(last["at"]) < timedelta(minutes=RESTORE_MINUTES)
    except (KeyError, ValueError):
        return []
    return last.get("items") or [] if recent else []


def restore_last() -> None:
    db.set_setting(KEY, last_sent())
    db.set_setting(LAST_KEY, {})
