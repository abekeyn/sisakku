# -*- coding: utf-8 -*-
"""ヤマトのWeb請求書（請求書・合計金額のPDF）を取りに行き、Googleドライブの年別フォルダに保存する。

PCの常駐エージェント（agent.py）が実行する。流れ：
1. ヤマトビジネスメンバーズにログイン（送り状の発行と同じログイン情報）
2. 「Web請求書提供サービス」→「請求書・請求明細書ダウンロード」の一覧を開く
3. まだ保存していない月の請求書（合計金額）を1件ずつダウンロード

一覧に残るのは13か月分。保存した記録は settings の yamato_invoice_state に持つので、
保存先のファイルを別のフォルダへ移しても取り直さない。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from . import b2_fetch, config, db

STATE_KEY = "yamato_invoice_state"
# 自動で取りに行く条件
FIRST_DAY = 2            # 月末締めの請求書が出そろうのは翌月に入ってから
GIVE_UP_DAY = 10         # この日までに前月分が出なければ、その月は「前月は請求なし」とみなす
MAX_FAILS = 3            # 失敗が続くときは、その月の自動取得をやめる（ログインの繰り返しを避ける）
HOURS = range(9, 22)     # ヤマトの利用時間内


# ---------------------------------------------------------------------------
# 記録と予定
# ---------------------------------------------------------------------------
def load_state() -> dict:
    return db.get_setting_live(STATE_KEY) or {}


def invoice_key(bill_no: str, bill_date: str) -> str:
    return f"{bill_date.replace('/', '')}_{bill_no}"


def prev_month_end(today: date) -> date:
    return date.fromordinal(today.replace(day=1).toordinal() - 1)


def is_due(state: dict, now: datetime) -> bool:
    """いま自動で取りに行くべきか。1日に1回まで、前月分が取れたらその月は終わり。"""
    month = now.strftime("%Y-%m")
    if now.day < FIRST_DAY or now.hour not in HOURS:
        return False
    if state.get("done_month") == month or state.get("last_try") == now.date().isoformat():
        return False
    return not (state.get("fail_month") == month and state.get("fails", 0) >= MAX_FAILS)


def folder_for(bill_date: str) -> Path:
    """締め日の年のフォルダ（例: G:\\マイドライブ\\2026年_請求書・領収書）。"""
    return config.DRIVE_ROOT / f"{bill_date[:4]}年_請求書・領収書"


def _filename(bill_date: str, bill_no: str, folder: Path) -> Path:
    stem = f"{bill_date.replace('/', '-')}_ヤマト運輸_請求書"     # 同じフォルダの他の書類と名前をそろえる
    path = folder / f"{stem}.pdf"
    if path.exists():                       # 同じ日の請求書が複数あるときは番号を付ける
        path = folder / f"{stem}_{bill_no}.pdf"
    return path


def parse_row(cells: list[str]) -> dict | None:
    """一覧の1行（[選択, 請求書番号, 請求年月日, 請求金額, 件数, ...]）を読む。"""
    if len(cells) < 4:
        return None
    bill_no, bill_date = cells[1].strip(), cells[2].strip()
    if not (bill_no.isdigit() and re.fullmatch(r"\d{4}/\d{2}/\d{2}", bill_date)):
        return None
    digits = re.sub(r"[^\d]", "", cells[3])
    return {"bill_no": bill_no, "date": bill_date, "amount": int(digits) if digits else 0}


# ---------------------------------------------------------------------------
# ブラウザ操作
# ---------------------------------------------------------------------------
_ROWS_JS = """() => [...document.querySelectorAll('input[name="_RB_BILL_KEY"]')].map(
    r => [...r.closest('tr').cells].map(c => c.innerText.trim()))"""


def _open_invoice_list(ctx, page):
    """ログイン後のページから、請求書の一覧を開いて返す。"""
    sel = """a[onclick*="useService('04'"]"""            # サービス一覧のリンク（隠れていても押せる）
    any_sel = f'{sel}, a:has-text("Web請求書提供サービス")'
    b2_fetch._wait_for(page, lambda: page.locator(any_sel).count() > 0, 8000)
    link = page.locator(sel).first
    if link.count() == 0:
        link = page.locator('a:has-text("Web請求書提供サービス")').first
    if link.count() == 0:
        raise b2_fetch.B2Error("「Web請求書提供サービス」が見つかりません: "
                               + b2_fetch._dump_page(page, "inv_menu"))
    page = b2_fetch._click_for_page(ctx, page, lambda: link.evaluate("el => el.click()"), 10000)
    page.wait_for_load_state("domcontentloaded")

    menu_sel = 'img[alt*="請求明細書ダウンロード"], a:has-text("請求明細書ダウンロード")'
    use_sel = ('a:has-text("このサービスを利用する"), button:has-text("このサービスを利用する"), '
               'input[value*="このサービスを利用する"], img[alt*="このサービスを利用する"]')
    b2_fetch._wait_for(page, lambda: page.locator(use_sel).count() > 0
                       or page.locator(menu_sel).count() > 0, 10000)
    if page.locator(menu_sel).count() == 0:
        use = b2_fetch._first_visible(page, [s.strip() for s in use_sel.split(",")], 4000)
        if use is not None:
            page = b2_fetch._click_for_page(ctx, page, use.click, 12000)
            page.wait_for_load_state("domcontentloaded")

    menu = b2_fetch._first_visible(page, [
        'a:has(img[alt*="請求明細書ダウンロード"])', 'img[alt*="請求明細書ダウンロード"]',
        'a:has-text("請求明細書ダウンロード")',
    ], 15000)
    if menu is None:
        raise b2_fetch.B2Error("請求書のメニューが開けませんでした: " + b2_fetch._dump_page(page, "inv_top"))
    menu.click()
    page.wait_for_load_state("domcontentloaded")
    if not b2_fetch._wait_for(page, lambda: page.locator('input[name="_RB_BILL_KEY"]').count() > 0, 15000):
        raise b2_fetch.B2Error("請求書の一覧が表示されません: " + b2_fetch._dump_page(page, "inv_list"))
    return page


def _download_row(ctx, page, index: int) -> bytes:
    """一覧の index 行目を選び、請求書（合計金額）のPDFを受け取る。"""
    got: dict = {}

    def on_download(d):
        got["download"] = d

    def on_response(r):
        try:
            if "application/pdf" in (r.headers.get("content-type") or ""):
                got["response"] = r
        except Exception:  # noqa: BLE001
            pass

    def hook(pg):
        pg.on("download", on_download)
        pg.on("response", on_response)

    before = list(ctx.pages)
    for pg in before:
        hook(pg)
    ctx.on("page", hook)
    try:
        page.locator('input[name="_RB_BILL_KEY"]').nth(index).check()
        button = b2_fetch._first_visible(page, [
            'a:has(img[alt*="合計金額"])', 'img[alt*="合計金額"]', 'a:has-text("合計金額")',
        ], 8000)
        if button is None:
            raise b2_fetch.B2Error("ダウンロードボタンが見つかりません: " + b2_fetch._dump_page(page, "inv_btn"))
        button.click()
        b2_fetch._wait_for(page, lambda: "download" in got or "response" in got, 30000)
        page.wait_for_timeout(800)
        if "download" in got:
            data = Path(got["download"].path()).read_bytes()
        elif "response" in got:
            data = got["response"].body()
        else:
            raise b2_fetch.B2Error("PDFを受け取れませんでした: " + b2_fetch._shot(page, "inv_nopdf"))
        if not data.startswith(b"%PDF"):
            raise b2_fetch.B2Error("受け取ったファイルがPDFではありません: " + b2_fetch._shot(page, "inv_notpdf"))
        return data
    finally:
        ctx.remove_listener("page", hook)
        for pg in before:
            pg.remove_listener("download", on_download)
            pg.remove_listener("response", on_response)
        for pg in ctx.pages:                # PDFが別の窓で開いたら閉じる
            if pg not in before:
                pg.close()


def fetch(progress=None, headful: bool = False) -> dict:
    """未保存の請求書をすべて保存する。{"new": [...], "listed": [...]} を返す。"""
    code, pw = b2_fetch._yamato_creds()
    if not (code and pw):
        raise b2_fetch.B2Error("ヤマトのログイン情報が未設定です（設定→印刷 か secrets.toml）")

    from playwright.sync_api import sync_playwright

    saved: dict = load_state().get("saved") or {}
    new: list[dict] = []
    with sync_playwright() as pl:
        browser = b2_fetch._launch_chromium(pl, headful)
        ctx = browser.new_context(locale="ja-JP", accept_downloads=True,
                                  viewport={"width": 1366, "height": 1000})
        try:
            b2_fetch._emit(progress, 15, "ヤマトにログイン中")
            page = b2_fetch._login_ybm(ctx, ctx.new_page(), code, pw)
            b2_fetch._emit(progress, 35, "請求書の一覧を開いています")
            page = _open_invoice_list(ctx, page)
            listed = [r for r in map(parse_row, page.evaluate(_ROWS_JS)) if r]
            if not listed:
                raise b2_fetch.B2Error("請求書の一覧を読めませんでした: " + b2_fetch._dump_page(page, "inv_rows"))
            todo = [r for r in listed if invoice_key(r["bill_no"], r["date"]) not in saved]
            for n, row in enumerate(todo, 1):
                b2_fetch._emit(progress, 40 + int(55 * n / (len(todo) + 1)),
                               f'{row["date"]} の請求書を保存中（{n}/{len(todo)}）')
                # 行の位置はダウンロードのたびに読み直す
                rows = [parse_row(c) for c in page.evaluate(_ROWS_JS)]
                index = next((i for i, r in enumerate(rows)
                              if r and (r["bill_no"], r["date"]) == (row["bill_no"], row["date"])), None)
                if index is None:
                    raise b2_fetch.B2Error("一覧の行が見つからなくなりました: " + b2_fetch._shot(page, "inv_lost"))
                data = _download_row(ctx, page, index)
                folder = folder_for(row["date"])
                folder.mkdir(exist_ok=True)     # ドライブ自体が無ければ失敗させる（親は作らない）
                path = _filename(row["date"], row["bill_no"], folder)
                path.write_bytes(data)
                entry = {**row, "file": path.name,
                         "saved_at": datetime.now().isoformat(timespec="seconds")}
                saved[invoice_key(row["bill_no"], row["date"])] = entry
                new.append(entry)
                _remember(saved)            # 途中で失敗しても、取れた分は記録しておく
        finally:
            ctx.close()
            browser.close()
    return {"new": new, "listed": listed}


def _remember(saved: dict) -> None:
    state = load_state()
    state["saved"] = saved
    db.set_setting(STATE_KEY, state)


def run(progress=None, now: datetime | None = None) -> dict:
    """取りに行って結果を記録する。画面に出す {"ok", "at", "summary"} を返す。"""
    now = now or datetime.now()
    month = now.strftime("%Y-%m")
    state = load_state()
    if not config.DRIVE_ROOT.exists():
        # ログイン前にやめる。last_try も失敗回数も増やさないので、つながれば同じ日に取りに行ける
        at, summary = now.isoformat(timespec="seconds"), "Googleドライブがつながっていないため、保存できませんでした"
        state.update(ok=False, at=at, summary=summary)
        db.set_setting(STATE_KEY, state)
        return {"ok": False, "at": at, "summary": summary}
    state["last_try"] = now.date().isoformat()   # 途中で落ちても、同じ日に何度もログインしない
    db.set_setting(STATE_KEY, state)
    at = now.isoformat(timespec="seconds")
    try:
        r = fetch(progress=progress)
    except Exception as e:  # noqa: BLE001
        state = load_state()
        fails = state.get("fails", 0) if state.get("fail_month") == month else 0
        state.update(fail_month=month, fails=fails + 1, ok=False, at=at, summary=f"失敗: {e}")
        db.set_setting(STATE_KEY, state)
        return {"ok": False, "at": at, "summary": f"失敗: {e}"}

    new = r["new"]
    if new:
        parts = "、".join(f'{x["date"]}締め ¥{x["amount"]:,}' for x in new[:6])
        summary = f"{len(new)}件を保存しました（{parts}）"
    else:
        summary = "新しい請求書はありませんでした"
    state = load_state()
    state.update(ok=True, at=at, summary=summary, fails=0)
    have_prev = any(x["date"] == prev_month_end(now.date()).strftime("%Y/%m/%d") for x in r["listed"])
    if have_prev or now.day >= GIVE_UP_DAY:
        state["done_month"] = month
    db.set_setting(STATE_KEY, state)
    return {"ok": True, "at": at, "summary": summary}
