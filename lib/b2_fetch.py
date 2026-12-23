# -*- coding: utf-8 -*-
"""ヤマトB2クラウドから発行済データを自動取得する（ブラウザ自動操作）。

PCの常駐エージェントから実行する。流れ：
1. ヤマトビジネスメンバーズに自動ログイン
2. B2クラウドを開く
3. 発行済データを検索 → CSVダウンロード
4. 照合 → 伝票番号記録 → 出荷完了 → BASE反映（lib/shipping.py）

認証情報は .streamlit/secrets.toml（PC内のみ・Git除外）：
    YAMATO_CUSTOMER_CODE = "お客さまコード"
    YAMATO_ID = "ログインID（メールアドレス等）"
    YAMATO_PASSWORD = "パスワード"

※ 画面構成が変わると動かなくなることがある。失敗時は b2_debug/ に
   スクリーンショットを保存するので、それを見て直す。
"""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from . import config, db, shipping

ROOT = Path(__file__).resolve().parent.parent
DEBUG_DIR = ROOT / "b2_debug"

YBM_URL = (
    "https://bmypage.kuronekoyamato.co.jp/bmypage/servlet/"
    "jp.co.kuronekoyamato.wur.hmp.servlet.user.HMPLGI0010JspServlet"
)


def _yamato_creds() -> tuple[str, str]:
    """ヤマトのログイン情報を取得。設定(DB)を優先し、無ければ secrets.toml。

    クラウドではsecrets.tomlが無いのでDB(yamato_config)から読む。
    PCではsecrets.tomlがあるのでそちらを使える（DB未設定でも動く）。
    """
    cfg = db.get_setting("yamato_config") or {}
    code = (cfg.get("code") or config.get_secret("YAMATO_CUSTOMER_CODE", "") or "").strip()
    pw = (cfg.get("password") or config.get_secret("YAMATO_PASSWORD", "") or "").strip()
    return code, pw


class B2Error(Exception):
    pass


_FIX_KEYS = ("ください", "正しく", "必要です", "できない", "できません",
             "超え", "範囲", "設定されて", "確認して", "指定して",
             "入力して", "全角", "半角", "桁", "不正")

# フィールド個別のエラー文（例：「お届け先町・番地が入力されていません。」）。
# 画面上部の定型バナー（登録内容を訂正の上…）より、原因の特定に直接役立つので最優先で拾う。
_SPECIFIC_KEYS = ("入力されていません", "正しくありません", "一致しません",
                  "超えています", "登録されていません", "利用いただけません",
                  "選択してください", "設定されていません")
_GENERIC_BANNERS = (
    "登録内容を訂正の上、再度実行してください", "修正が必要です",
    # 個別行のエラーとは無関係に常時表示される定型注意書き（実際は誤検知の原因になった）
    "クロネコゆうメールとクロネコゆうパケットでは、営業所止め置きサービスをご利用いただけません",
)


def _find_error_edit_index(page) -> int:
    """取込み結果一覧で「修正必要」（Noセルが赤背景）の行を探し、
    その行の「編集」ボタンが全体で何番目かを返す（見つからなければ0）。

    複数件取り込んだとき、エラー行が2件目以降だと常に先頭行の編集ボタンを
    開いてしまい、無関係な行を見て原因を特定できない不具合があったため
    （行ごとに赤背景のNoセルで修正必要行を判別するようにした）。
    """
    js = """() => {
        const editEls = [...document.querySelectorAll(
            'a, button, input[type="button"], input[type="image"]')]
            .filter(el => {
                const t = (el.tagName === 'INPUT') ? (el.value || el.alt || '')
                                                    : (el.innerText || el.textContent || '');
                return (t || '').includes('編集');
            });
        for (let i = 0; i < editEls.length; i++) {
            const tr = editEls[i].closest('tr');
            if (!tr) continue;
            const cell = tr.querySelector('td, th');
            if (!cell) continue;
            const bg = getComputedStyle(cell).backgroundColor;
            const m = bg.match(/rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
            if (m && +m[1] >= 150 && +m[2] <= 90 && +m[3] <= 90) return i;
        }
        return -1;
    }"""
    try:
        idx = page.evaluate(js)
    except Exception:  # noqa: BLE001
        idx = -1
    return idx if isinstance(idx, int) and idx >= 0 else 0


def _close_edit_dialog(page) -> None:
    """取込み結果の「編集」ダイアログが開いたままだと、画面全体を覆って「印刷内容の確認へ」が
    押せなくなる（2026-11-12：19件を発行したことになったのに実際は何も発行されなかった）。
    理由を読み終えたら必ず閉じる。"""
    for _ in range(3):
        btn = _first_visible(page, ['a:has-text("閉じる")', 'button:has-text("閉じる")',
                                    'text="閉じる"'], 1200)
        if btn is None:
            return
        try:
            btn.click(timeout=3000)
        except Exception:  # noqa: BLE001
            try:
                btn.click(force=True)
            except Exception:  # noqa: BLE001
                return
        page.wait_for_timeout(600)


def _continue_air_notice(page) -> None:
    """沖縄・離島など飛行機輸送の区間を含むと、「航空危険物が含まれていないか確認してください。
    送り状発行処理を継続されますか？」のダイアログが出て先に進めなくなる（2026-11-12）。
    米はリチウム電池などの航空危険物ではないので、「伝票発行」（継続）を押して進める。
    ダイアログはページ本体ではなくフレームの中に出ることがあるので、全フレームを探す。"""
    deadline = time.time() + 6
    while time.time() < deadline:
        if "印刷内容の変更" in _body(page):      # 確認画面に進めた（ダイアログは出ていない）
            return
        for fr in page.frames:
            try:
                txt = fr.evaluate("() => document.body ? document.body.innerText : ''") or ""
            except Exception:  # noqa: BLE001
                continue
            if "航空危険物" not in txt:
                continue
            for loc in (fr.get_by_role("button", name="伝票発行"),
                        fr.get_by_role("link", name="伝票発行"),
                        fr.get_by_text("伝票発行", exact=True)):
                try:
                    if loc.count() > 0 and loc.last.is_visible():
                        try:
                            loc.last.click(timeout=3000)
                        except Exception:  # noqa: BLE001
                            loc.last.click(force=True)
                        page.wait_for_timeout(800)
                        return
                except Exception:  # noqa: BLE001
                    continue
        page.wait_for_timeout(300)


def _read_b2_fix_reason(page) -> str:
    """修正理由を読み、開いた編集ダイアログは必ず閉じる。"""
    try:
        return _read_b2_fix_reason_raw(page)
    finally:
        _close_edit_dialog(page)


def _read_b2_fix_reason_raw(page) -> str:
    """『編集』を押して編集画面に入り、エラーの具体的な理由を読む。

    優先順位：①「○○が入力されていません」等のフィールド個別メッセージ（全文検索）
             ②赤文字の短いテキスト（フォールバック）
    ①のほうが「登録内容を訂正の上、再度実行してください」という定型バナーより
    はるかに原因特定に役立つため、見つかればそちらを優先する。
    """
    red_js = """() => {
        const out=[];
        document.querySelectorAll('*').forEach(el=>{
            if(el.children.length>0) return;
            const t=(el.textContent||'').trim();
            if(t.length<4 || t.length>80) return;
            const m=getComputedStyle(el).color.match(/rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
            if(m && +m[1]>=180 && +m[2]<=90 && +m[3]<=90 && !out.includes(t)) out.push(t);
        });
        return out.join('\\n');
    }"""
    try:
        edit_idx = _find_error_edit_index(page)
        ebtn = page.locator(
            'a:has-text("編集"), button:has-text("編集"), '
            'input[type="button"][value*="編集"], input[type="image"][alt*="編集"]'
        ).nth(edit_idx)
        target = page
        try:
            with page.context.expect_page(timeout=6000) as pinfo:
                ebtn.click(timeout=5000)
            target = pinfo.value
        except Exception:  # noqa: BLE001  同一タブ遷移 or クリック失敗
            try:
                ebtn.click(force=True)
            except Exception:  # noqa: BLE001
                ebtn.evaluate("el => el.click()")
        target.wait_for_load_state("domcontentloaded")
        target.wait_for_timeout(3000)
        _shot(target, "fix_edit")

        specific = []
        for fr in target.frames:
            try:
                body_text = fr.evaluate("() => document.body ? document.body.innerText : ''")
            except Exception:  # noqa: BLE001
                continue
            for line in (body_text or "").splitlines():
                line = line.strip()
                if not line or line in specific:
                    continue
                if any(b in line for b in _GENERIC_BANNERS):
                    continue
                if any(k in line for k in _SPECIFIC_KEYS):
                    specific.append(line)
        if specific:
            return " / ".join(specific[:5])[:400]

        reds = []
        for fr in target.frames:
            try:
                rt = fr.evaluate(red_js)
            except Exception:  # noqa: BLE001
                continue
            for s in (rt or "").splitlines():
                s = s.strip()
                if s and s not in reds and any(k in s for k in _FIX_KEYS):
                    reds.append(s)
        return " / ".join(reds[:5])[:400]
    except Exception:  # noqa: BLE001
        return ""


def _emit(progress, pct: int, step: str) -> None:
    """進捗コールバックを安全に呼ぶ（progressがNoneなら何もしない）。"""
    if progress:
        try:
            progress(pct, step)
        except Exception:  # noqa: BLE001  進捗通知の失敗で本処理を止めない
            pass


def _launch_chromium(pl, headful: bool):
    """Chromiumを起動。ブラウザ実体が消えていたら自動で入れ直して再試行する。

    ヤマトはヘッドレスブラウザを Access Denied にするため、通常表示モードで起動する。
    常駐処理では画面を最小化し、headful=True の調査時だけ通常の大きさで表示する。
    """
    import subprocess
    import sys as _sys
    launch_options = {"headless": False}
    if not headful:
        launch_options["args"] = ["--start-minimized"]
    try:
        return pl.chromium.launch(**launch_options)
    except Exception as e:  # noqa: BLE001
        if "Executable doesn't exist" not in str(e) and "playwright install" not in str(e):
            raise
        subprocess.run(
            [_sys.executable, "-m", "playwright", "install", "chromium", "chromium-headless-shell"],
            timeout=600, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return pl.chromium.launch(**launch_options)


def _shot(page, name: str) -> str:
    """デバッグ用スクリーンショットを保存してパスを返す。"""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        p = DEBUG_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{name}.png"
        page.screenshot(path=str(p), full_page=True)
        return str(p)
    except Exception:  # noqa: BLE001
        return ""


def _first_visible(page, selectors: list[str], timeout_ms: int = 8000):
    """候補セレクタのうち最初に見つかった要素を返す。"""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        time.sleep(0.4)
    return None


def _wait_for(page, cond, max_ms: int, poll_ms: int = 150) -> bool:
    """条件 cond() が真になるまで最大 max_ms 待つ（真になり次第すぐ返す）。

    以前は画面遷移のたびに固定で3〜6秒待っていた。上限を元の固定待ちと同じにしてあるので、
    条件が満たされなくても従来より遅くなることはなく、満たされれば即座に先へ進む。
    """
    deadline = time.time() + max_ms / 1000
    while True:
        try:
            if cond():
                return True
        except Exception:  # noqa: BLE001  遷移中の一時的な例外は無視して再判定
            pass
        if time.time() >= deadline:
            return False
        page.wait_for_timeout(poll_ms)


def _body(page) -> str:
    try:
        return page.inner_text("body", timeout=1500)
    except Exception:  # noqa: BLE001
        return ""


def _wait_change(page, before: str, max_ms: int, settle_ms: int = 600) -> bool:
    """画面（本文テキスト）が before から変わるまで待ち、描画が落ち着くまで少し待つ。"""
    ok = _wait_for(page, lambda: _body(page) != before, max_ms)
    if ok:
        page.wait_for_timeout(settle_ms)
    return ok


def _click_for_page(ctx, page, click_fn, max_ms: int = 8000):
    """クリックして、新しいタブが開けばそのページを、同じタブで遷移すれば元のページを返す。

    以前は ctx.expect_page(timeout=8000) で「新しいタブが開くか」を待っていたが、ヤマトの
    リンクの多くは同じタブで遷移するため、毎回この8〜10秒がまるごと無駄になっていた。
    新タブが出るか、同じタブのURLが変わった時点で返す。
    """
    before = list(ctx.pages)
    url0 = page.url
    click_fn()
    got: list = []

    def cond() -> bool:
        new = [pg for pg in ctx.pages if pg not in before]
        if new:
            got.append(new[-1])
            return True
        return page.url != url0

    _wait_for(page, cond, max_ms)
    return got[0] if got else page


def _login_ybm(ctx, page, code: str, pw: str):
    """ヤマトビジネスメンバーズにログインする（ログイン後のページを返す）。"""
    import re as _re

    # ---- ログイン ----
    page.goto(YBM_URL, wait_until="domcontentloaded", timeout=45000)
    _wait_for(page, lambda: page.locator('input[type="password"]').first.is_visible(), 2500)
    login_btn = _first_visible(page, [
        'text="ログイン"', 'a:has-text("ログイン")', 'button:has-text("ログイン")',
    ], 4000)
    if login_btn and _first_visible(page, ['input[type="password"]'], 1500) is None:
        login_btn.click()

    pw_input = _first_visible(page, ['input[type="password"]'], 12000)
    if pw_input is None:
        # ヤマト側のメンテナンス／利用時間外（7:00〜25:00、B2クラウドは4:00〜）を判別
        try:
            body = page.inner_text("body", timeout=2000)
        except Exception:  # noqa: BLE001
            body = ""
        if "ご利用時間外" in body or "メンテナンス" in body:
            raise B2Error(
                "ヤマトは現在ご利用時間外です（ご利用可能：7:00〜25:00／B2クラウドは4:00〜）。"
                "時間内にもう一度お試しください。"
            )
        raise B2Error("ログイン画面が見つかりません: " + _shot(page, "login_not_found"))
    texts = page.locator(
        'input[type="text"]:visible, input[type="tel"]:visible, input:not([type]):visible'
    )
    if texts.count() < 1:
        raise B2Error("ログイン入力欄が見つかりません: " + _shot(page, "login_inputs"))
    texts.nth(0).fill(code)
    pw_input.fill(pw)

    submit = _first_visible(page, ['input[type="submit"]', 'button[type="submit"]'], 2500)
    if submit is None:
        exact = _re.compile(r"^\s*ログイン\s*$")
        cand = page.get_by_role("button", name=exact)
        if cand.count() == 0:
            cand = page.get_by_role("link", name=exact)
        submit = cand.first if cand.count() > 0 else None
    if submit is not None:
        submit.click()
    else:
        pw_input.press("Enter")

    for _ in range(40):
        page.wait_for_timeout(500)
        try:
            if not page.locator('input[type="password"]').first.is_visible():
                break
        except Exception:  # noqa: BLE001
            break
    else:
        raise B2Error("ログインに失敗した可能性があります（コード/パスワードを確認）: " + _shot(page, "login_failed"))
    # ログイン後のメニュー（B2クラウド・集荷依頼のリンク）が出るまで。出たらすぐ先へ。
    _wait_for(page, lambda: page.locator('a:has-text("B2クラウド")').count() > 0, 3000)
    return page


def _login_and_open_b2(ctx, page, code: str, pw: str):
    """ヤマトビジネスメンバーズにログインし、B2クラウド本体のページを返す。"""
    page = _login_ybm(ctx, page, code, pw)

    # ---- B2クラウドを開く ----
    b2_link = _first_visible(page, [
        'a:has-text("B2クラウド")', 'text="送り状発行システムB2クラウド"',
        'a:has-text("送り状発行")', 'img[alt*="B2"]',
    ], 12000)
    if b2_link is None:
        raise B2Error("B2クラウドへのリンクが見つかりません: " + _shot(page, "b2_link"))
    b2 = _click_for_page(ctx, page, b2_link.click)
    b2.wait_for_load_state("domcontentloaded")
    _use_sel = 'a:has-text("このサービスを利用する"), button:has-text("このサービスを利用する")'
    _wait_for(b2, lambda: b2.locator(_use_sel).count() > 0
              or b2.get_by_text("外部データから発行").count() > 0, 4000)

    use_btn = _first_visible(b2, [
        'a:has-text("このサービスを利用する")', 'button:has-text("このサービスを利用する")',
    ], 800)
    if use_btn is not None:
        b2 = _click_for_page(ctx, b2, use_btn.click, 10000)
        b2.wait_for_load_state("domcontentloaded")
        _wait_for(b2, lambda: b2.get_by_text("外部データから発行").count() > 0, 6000)
        b2.wait_for_timeout(500)
    return b2


def issue_and_print(csv_bytes: bytes, pattern: str | None = None,
                    headful: bool = False, dry_run: bool = False,
                    explore: bool = False, progress=None) -> dict:
    """送り状CSVをB2クラウドの「外部データから発行」に通して送り状を発行する。

    手順：① データ取込み（パターン選択・ファイル選択・取込み開始）
         ② 取込み結果表示  ← dry_run はここで停止（発行しない＝安全）
         ③ 印刷内容の確認 → ④ 登録完了・印刷（PDFを取得）

    returns {"issued": bool, "pdf": bytes|None, "rows": int, "message": str}
    dry_run=True のときは取込み結果だけ確認し、発行・PDF取得はしない。
    """
    import re as _re
    import tempfile

    code, pw = _yamato_creds()
    if not (code and pw):
        raise B2Error("ヤマトのログイン情報が未設定です（設定→印刷 か secrets.toml）")
    pattern = pattern or config.get_secret("B2_IMPORT_PATTERN", "") or "基本レイアウト(csv,xls,xlsx)"

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pl:
        browser = _launch_chromium(pl, headful)
        ctx = browser.new_context(locale="ja-JP", accept_downloads=True,
                                  viewport={"width": 1366, "height": 1000})
        page = ctx.new_page()
        try:
            _emit(progress, 10, "ヤマトにログイン中")
            b2 = _login_and_open_b2(ctx, page, code, pw)
            _emit(progress, 30, "発行画面を開いています")

            # 「外部データから発行」のメニューカードを開く
            # （部分一致・DOM順で最初＝メニューカード。FAQの長文リンクは後方にある）
            import re as _re2
            link = b2.get_by_text(_re2.compile("外部データから発行")).first
            if link.count() == 0:
                raise B2Error("「外部データから発行」が見つかりません: " + _shot(b2, "issue_menu"))
            _before = _body(b2)
            try:
                # 通常クリックが効かない（要素が覆われている等）ときは8秒待っても無駄なので短く切り上げる
                link.click(timeout=2000)
            except Exception:  # noqa: BLE001
                link.click(force=True)
            _wait_for(b2, lambda: b2.locator("select").count() > 0
                      and _body(b2) != _before, 5000)
            b2.wait_for_timeout(400)

            # 取込みパターンを選択
            try:
                sel = b2.locator("select").first
                sel.select_option(label=pattern, timeout=4000)
            except Exception:  # noqa: BLE001  ラベル不一致時は部分一致で
                try:
                    opts = b2.locator("select").first.locator("option").all()
                    for o in opts:
                        if pattern.split("(")[0] in (o.inner_text() or ""):
                            b2.locator("select").first.select_option(value=o.get_attribute("value"))
                            break
                except Exception:  # noqa: BLE001
                    _shot(b2, "pattern_select")
            b2.wait_for_timeout(400)

            # ファイルをアップロード（全 input[type=file] に投入し、効いたものを採用）
            tmp = Path(tempfile.gettempdir()) / "abe_yamato_issue.csv"
            tmp.write_bytes(csv_bytes)
            _emit(progress, 45, "送り状データをアップロード中")
            _shot(b2, "issue_before_upload")
            file_inputs = []
            for fr in b2.frames:
                try:
                    for i in range(fr.locator('input[type="file"]').count()):
                        file_inputs.append(fr.locator('input[type="file"]').nth(i))
                except Exception:  # noqa: BLE001
                    continue
            if not file_inputs:
                raise B2Error("ファイル選択欄が見つかりません: " + _shot(b2, "no_file_input"))
            for fin in file_inputs:
                try:
                    fin.set_input_files(str(tmp), timeout=8000)
                except Exception:  # noqa: BLE001
                    continue
            _wait_for(b2, lambda: b2.get_by_text(_re.compile(r"取込み?開始")).count() > 0, 3500)
            b2.wait_for_timeout(700)
            _shot(b2, "after_upload")

            # 「取込み開始」をクリック（要素種別を問わずテキストで掴む）
            start = b2.get_by_text(_re.compile(r"取込み?開始")).last
            if start.count() == 0:
                raise B2Error("「取込み開始」が見つかりません: " + _shot(b2, "import_start"))
            _before = _body(b2)
            try:
                start.click(timeout=8000)
            except Exception:  # noqa: BLE001
                start.click(force=True)
            # 取込み結果（発行可能件数・修正必要件数など）が出るまで。出たらすぐ先へ。
            _wait_for(b2, lambda: _re.search(r"(発行可能件数|修正必要件数|エラー)", _body(b2)) is not None, 6000)
            b2.wait_for_timeout(500)
            _emit(progress, 60, "取り込み結果を確認中")
            _shot(b2, "import_result")

            body = ""
            try:
                body = b2.inner_text("body")
            except Exception:  # noqa: BLE001
                pass
            m = _re.search(r"(\d+)\s*件", body)
            rows = int(m.group(1)) if m else 0
            if "エラー" in body and "0" in (m.group(1) if m else "0"):
                raise B2Error("取込みでエラーが出ました（パターン/列の対応を確認）: " + _shot(b2, "import_error"))

            # 修正が必要な行があるか判定（住所不備・運賃管理番号など）。dry_runより前に判定。
            # 以前は1件でも修正必要があると全件を中断していたが、それだと同じ日の
            # 他の正常な注文まで巻き添えで発送できなくなる。修正必要な行はB2側で
            # 自動的に選択解除されているため、発行可能な行が残っていればそれだけ
            # 発行を進め、修正必要な行だけを保留として報告する。
            fix_m = _re.search(r"修正必要件数\s*([0-9]+)", body)
            fix_count = int(fix_m.group(1)) if fix_m else 0
            good_m = _re.search(r"発行可能件数\s*([0-9]+)", body)
            good_count = int(good_m.group(1)) if good_m else max(rows - fix_count, 0)

            fix_detail = ""
            if fix_count > 0:
                fix_detail = _read_b2_fix_reason(b2)
                if good_count <= 0:
                    raise B2Error(
                        "B2取込みで修正が必要な行があります"
                        + (f"：{fix_detail}" if fix_detail else "（住所・運賃管理番号・品名等）")
                        + " " + _shot(b2, "need_fix"))

            def _hold_note() -> str:
                if not fix_count:
                    return ""
                return (f"／{fix_count}件は修正が必要なため保留"
                        + (f"：{fix_detail}" if fix_detail else "") + f"（{_shot(b2, 'need_fix')}）")

            if dry_run:
                if fix_count:
                    return {"issued": False, "pdf": None, "rows": rows,
                            "message": f"[テスト] {good_count}件は発行可能です{_hold_note()}"}
                return {"issued": False, "pdf": None, "rows": rows,
                        "message": f"[テスト] 取込み確認OK（{rows}件・発行はしていません）"}

            if fix_count:
                # 修正必要な行が残ったまま「全行選択」をやり直すと再びその行を
                # 巻き込んでしまうため、選択操作はせずB2側の選択状態
                # （発行可能な行だけが選択済み）のまま進める。
                pass
            else:
                # 全行を選択（ヘッダーのチェックボックス／効かなければ行ごと）
                try:
                    b2.evaluate(
                        """() => {
                            const boxes=[...document.querySelectorAll('input[type=checkbox]')];
                            const all=boxes.find(b=>b.className.includes('allCheck'));
                            if(all && !all.checked) all.click();
                            if([...document.querySelectorAll('input[type=checkbox]:checked')].length<=1){
                                document.querySelectorAll('tbody tr input[type=checkbox]').forEach(b=>{if(!b.checked)b.click();});
                            }
                        }"""
                    )
                    b2.wait_for_timeout(300)
                except Exception:  # noqa: BLE001
                    pass

            # ② → ③「印刷内容の確認へ」
            conf = b2.get_by_text(_re.compile("印刷内容の確認")).last
            if conf.count() == 0:
                raise B2Error("「印刷内容の確認へ」が見つかりません: " + _shot(b2, "to_confirm"))
            _before = _body(b2)
            try:
                conf.click(timeout=8000)
            except Exception:  # noqa: BLE001
                conf.click(force=True)
            _continue_air_notice(b2)
            _wait_for(b2, lambda: "印刷内容の変更" in _body(b2), 6000)
            b2.wait_for_timeout(500)
            _shot(b2, "confirm_screen")
            if "印刷内容の変更" not in _body(b2):
                # 確認画面（手順③）に進めていない。このまま進めると「発行した」と誤って報告してしまう。
                raise B2Error("印刷内容の確認の画面に進めませんでした（画面が覆われている等）。"
                              "B2クラウドは発行していません: " + _shot(b2, "stuck_before_confirm"))

            if explore:
                return {"issued": False, "pdf": None, "rows": rows,
                        "message": f"[探索] 印刷内容の確認まで到達（{rows}件・発行はしていません）"}

            _emit(progress, 80, "送り状を発行しています")
            # ③ → ④ 発行（印刷）。PDFダウンロードまたは画面内プレビューの応答を待つ。
            # Chromeの更新後、PDFがダウンロードされず内蔵ビューアで開く場合がある。
            # その場合も通信応答からPDF本体を受け取れば、従来どおり自動印刷できる。
            holder = {}

            def _remember_pdf(response) -> None:
                try:
                    headers = response.headers
                    ctype = (headers.get("content-type") or "").lower()
                    dispo = (headers.get("content-disposition") or "").lower()
                    url = (response.url or "").lower()
                    if ("application/pdf" not in ctype and ".pdf" not in url
                            and "b2_okurijyo" not in url and "b2_okurijyo" not in dispo):
                        return
                    body = response.body()
                    if body.startswith(b"%PDF"):
                        holder["pdf"] = body
                except Exception:  # noqa: BLE001  PDF以外の応答や遷移中の切断は無視
                    pass

            ctx.on("response", _remember_pdf)
            for pg in ctx.pages:
                pg.on("download", lambda d: holder.__setitem__("d", d))
            ctx.on("page", lambda pg: pg.on("download", lambda d: holder.__setitem__("d", d)))

            issue_btn = None
            for pat in [r"発行開始", r"発行する", r"印刷開始", r"^\s*発行\s*$", r"登録"]:
                loc = b2.get_by_text(_re.compile(pat)).last
                if loc.count() > 0:
                    issue_btn = loc
                    break
            if issue_btn is None:
                raise B2Error("発行ボタンが見つかりません: " + _shot(b2, "issue_btn"))
            try:
                issue_btn.click(timeout=8000)
            except Exception:  # noqa: BLE001
                issue_btn.click(force=True)
            # 確認ダイアログ（OK/はい）が出るか、PDFの取得が始まるまで（最大4秒）
            _wait_for(b2, lambda: bool(holder.get("d") or holder.get("pdf")) or b2.locator(
                'button:has-text("OK"), button:has-text("はい")').count() > 0, 4000)
            okb = _first_visible(b2, ['button:has-text("OK")', 'button:has-text("はい")',
                                      'button:has-text("発行")'], 1500)
            if okb:
                try:
                    okb.click()
                except Exception:  # noqa: BLE001
                    pass

            _emit(progress, 92, "PDFを取得しています")
            for _ in range(80):
                if holder.get("d") or holder.get("pdf"):
                    break
                b2.wait_for_timeout(500)
            _shot(b2, "issue_done")
            issued_rows = good_count if fix_count else rows
            if holder.get("d"):
                return {"issued": True, "pdf": Path(holder["d"].path()).read_bytes(),
                        "rows": issued_rows,
                        "message": f"発行しPDFを取得しました（{issued_rows}件）{_hold_note()}"}
            if holder.get("pdf"):
                return {"issued": True, "pdf": holder["pdf"], "rows": issued_rows,
                        "message": f"発行しPDFを取得しました（{issued_rows}件）{_hold_note()}"}
            return {"issued": True, "pdf": None, "rows": issued_rows,
                    "message": (f"発行しました（{issued_rows}件）。"
                                f"PDFの自動取得はできませんでした（画面を確認）。{_hold_note()}")}
        finally:
            ctx.close()
            browser.close()


def _download_issued(days: int = 7, headful: bool = False, progress=None) -> bytes | None:
    """B2クラウドにログインし、発行済データCSV(bytes)をダウンロードして返す。

    対象期間は「出荷予定日の開始日 = 今日 - days」に絞る。
    対象0件なら None を返す。失敗時は B2Error。
    """
    import re as _re

    code, pw = _yamato_creds()
    if not (code and pw):
        raise B2Error("ヤマトのログイン情報が未設定です（設定→印刷 か secrets.toml）")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pl:
        browser = _launch_chromium(pl, headful)
        ctx = browser.new_context(
            locale="ja-JP",
            accept_downloads=True,
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.new_page()
        try:
            _emit(progress, 15, "ヤマトにログイン中")
            b2 = _login_and_open_b2(ctx, page, code, pw)
            _emit(progress, 40, "発行済データを検索中")

            # ---- 3. 発行済データの検索 ----
            # 「発行済データの検索」メニューカードを開く。※単に「発行済データ」だと
            # 下部FAQの「…発行済データを削除できますか？」を誤クリックするので、
            # 「発行済データの検索」で厳密に指定する。
            hist = _first_visible(b2, [
                'a:has-text("発行済データの検索")',
                'text="発行済データの検索"',
                ':has-text("発行済データの検索"):not(:has(*))',
            ], 15000)
            if hist is None:
                raise B2Error("「発行済データの検索」メニューが見つかりません: " + _shot(b2, "menu"))
            _before = _body(b2)
            try:
                hist.click(timeout=2000)
            except Exception:  # noqa: BLE001
                try:
                    hist.click(force=True)
                except Exception:  # noqa: BLE001
                    hist.evaluate("el => el.click()")
            _wait_change(b2, _before, 5000)
            # まだトップメニューのままなら、DOMクリックで確実に起動
            if b2.get_by_text("発行済データの検索").count() > 1 or \
                    b2.locator('text="送り状を発行する"').count() > 0:
                try:
                    b2.evaluate(
                        """() => { const el=[...document.querySelectorAll('a,div,span,button')]
                            .find(e => (e.textContent||'').trim().startsWith('発行済データの検索'));
                            if(el) el.click(); }""")
                    _wait_change(b2, _body(b2), 1)  # ここでは固定待ちを避け、直後の検索期間の入力で待つ
                    _wait_for(b2, lambda: b2.locator('input[type="text"]').count() > 0, 4000)
                except Exception:  # noqa: BLE001
                    pass

            # 検索期間を直近に絞る（出荷予定日の開始日を書き換え）
            try:
                from datetime import date as _date, timedelta as _td
                date_from = (_date.today() - _td(days=days)).strftime("%Y/%m/%d")
                for inp in b2.locator('input[type="text"]').all():
                    v = inp.input_value() or ""
                    if _re.match(r"\d{4}/\d{2}/\d{2}$", v.strip()):
                        inp.fill(date_from)
                        inp.press("Escape")  # カレンダー(datepicker)を閉じる
                        break
            except Exception:  # noqa: BLE001  期間はデフォルト(90日)のままでも動く
                pass
            # 開いたままのカレンダーが残っていれば閉じる
            try:
                b2.keyboard.press("Escape")
                b2.wait_for_timeout(200)
            except Exception:  # noqa: BLE001
                pass

            # 検索ボタンを押す。「検索」は複数あり(キーワード検索用など)非表示の
            # ものが先頭に来ることがあるので、表示されているものを優先して押す。
            exact_search = _re.compile(r"^\s*検索\s*$")
            clicked = False
            for loc in (b2.get_by_role("button", name=exact_search),
                        b2.get_by_role("link", name=exact_search),
                        b2.locator('input[type="button"][value="検索"], '
                                   'input[type="submit"][value="検索"]'),
                        b2.get_by_text("検索", exact=True)):
                for i in range(loc.count()):
                    el = loc.nth(i)
                    try:
                        if el.is_visible():
                            el.click(timeout=8000)
                            clicked = True
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if clicked:
                    break
            if not clicked:
                # 表示判定で拾えない時はJSでDOMクリック（表示されている検索を優先）
                clicked = bool(b2.evaluate(
                    """() => { const els=[...document.querySelectorAll('input,button,a')]
                        .filter(e => /^\\s*検索\\s*$/.test((e.value||e.innerText||'').trim()));
                        const v = els.find(e => e.offsetParent!==null) || els[0];
                        if(v){ v.click(); return true; } return false; }"""))
            if not clicked:
                raise B2Error("検索ボタンが見つかりません: " + _shot(b2, "search_btn"))
            # 検索結果（伝票番号の並ぶ一覧）か「該当なし」が出るまで。出たらすぐ先へ。
            _wait_for(b2, lambda: _re.search(r"\d{4}-\d{4}-\d{4}|該当する|0\s*件|見つかりません",
                                             _body(b2)) is not None, 6000)
            b2.wait_for_timeout(500)

            # 検索結果が0件なら、ここで終了（出荷確定するものなし）
            checked = b2.evaluate(
                """() => {
                    const boxes = [...document.querySelectorAll('input[type=checkbox]')];
                    const all = boxes.find(b => b.className.includes('allCheck'));
                    if (all && !all.checked) { all.click(); }
                    let n = 0;
                    document.querySelectorAll('input[type=checkbox]').forEach(b => {
                        if (b.checked) n++;
                        // 全選択で連動しない場合に備え、行内のものを個別クリック
                    });
                    if (n <= 1) {
                        boxes.forEach(b => {
                            if (!b.className.includes('allCheck') && !b.checked) {
                                const tr = b.closest('tr');
                                if (tr && /\\d{4}-\\d{4}-\\d{4}/.test(tr.innerText||'')) b.click();
                            }
                        });
                    }
                    return [...document.querySelectorAll('input[type=checkbox]')]
                        .filter(b => b.checked && !b.className.includes('allCheck')).length;
                }"""
            )
            b2.wait_for_timeout(300)
            if not checked:
                return None  # 0件＝この期間に発行済データが無い

            # ---- 4. 「外部ファイルに出力」→ CSVダウンロード ----
            _emit(progress, 65, "データをダウンロード中")
            out_btn = _first_visible(b2, [
                'button:has-text("外部ファイルに出力")', 'a:has-text("外部ファイルに出力")',
                'input[value*="外部ファイル"]',
            ], 10000)
            if out_btn is None:
                raise B2Error("「外部ファイルに出力」が見つかりません: " + _shot(b2, "output_btn"))

            # ダイアログ「発行済データ外部出力」は別フレームの可能性 → 全フレームから探す
            def _frame_with(text: str):
                for fr in b2.frames:
                    try:
                        if fr.get_by_text(text, exact=False).count() > 0:
                            return fr
                    except Exception:  # noqa: BLE001
                        continue
                return None

            out_btn.click()
            _wait_for(b2, lambda: _frame_with("ファイル出力") is not None, 2800)
            b2.wait_for_timeout(400)
            _shot(b2, "after_output_click")

            dlg = _frame_with("ファイル出力") or b2.main_frame

            # 「1行目に見出しを出力する」にチェック（解析に必須）
            try:
                dlg.evaluate(
                    """() => {
                        const lbl = [...document.querySelectorAll('*')].find(
                            e => (e.textContent||'').includes('1行目に見出し') && e.children.length===0);
                        let cb = null;
                        if (lbl) {
                            const row = lbl.closest('div,li,label,tr') || document;
                            cb = row.querySelector('input[type=checkbox]');
                        }
                        if (!cb) cb = document.querySelector('input[type=checkbox]');
                        if (cb && !cb.checked) cb.click();
                    }"""
                )
            except Exception:  # noqa: BLE001  見出しなしでも parse は耐性あり
                pass

            # どのページ/ポップアップで発火してもダウンロードを捕捉する
            holder = {}

            def _on_dl(d):
                holder["d"] = d

            for pg in ctx.pages:
                pg.on("download", _on_dl)
            ctx.on("page", lambda pg: pg.on("download", _on_dl))

            # 「ファイル出力」を native click（信頼イベントでダウンロードを発火させる）
            btn = dlg.get_by_role("button", name=_re.compile("ファイル出力"))
            if btn.count() == 0:
                btn = dlg.get_by_text(_re.compile(r"^\s*ファイル出力\s*$"))
            if btn.count() == 0:
                raise B2Error("「ファイル出力」ボタンが見つかりません: " + _shot(b2, "file_output"))
            btn.first.click()
            # 「ダウンロード準備が完了しました」ダイアログ（またはダウンロード開始）を待つ
            _wait_for(b2, lambda: bool(holder.get("d")) or _frame_with("ダウンロード準備") is not None
                      or _frame_with("ファイルダウンロード") is not None, 3500)
            b2.wait_for_timeout(300)

            # 第2ダイアログ「ファイルダウンロード」の［ダウンロード］を押す
            def _click_download():
                dl_frame = _frame_with("ダウンロード準備") or _frame_with("ファイルダウンロード") or dlg
                loc = dl_frame.get_by_role("button", name=_re.compile(r"^\s*ダウンロード\s*$"))
                if loc.count() == 0:
                    loc = dl_frame.get_by_text(_re.compile(r"^\s*ダウンロード\s*$"))
                if loc.count() > 0:
                    loc.first.click()
                    return True
                return False

            for _ in range(10):
                if holder.get("d"):
                    break
                try:
                    _click_download()
                except Exception:  # noqa: BLE001
                    pass
                _wait_for(b2, lambda: bool(holder.get("d")), 1500)
            if not holder.get("d"):
                raise B2Error("ファイル出力のダウンロードが発火しませんでした: " + _shot(b2, "no_download"))
            download = holder["d"]
            tmp = Path(download.path())
            return tmp.read_bytes()
        finally:
            ctx.close()
            browser.close()


def fetch_and_process(days: int = 7, headful: bool = False, dry_run: bool = False,
                      progress=None, order_ids=None) -> dict:
    """B2クラウドから発行済データを取得し、出荷確定まで実行する。

    dry_run=True なら照合結果の確認だけ行い、出荷確定・BASE反映はしない。
    order_ids を渡すと、その注文だけを出荷確定する（None なら未出荷すべて）。
    returns {"rows", "shipped", "unmatched", "messages"}
    """
    raw = _download_issued(days=days, headful=headful, progress=progress)
    if raw is None:
        return {"rows": 0, "shipped": 0, "unmatched": 0,
                "messages": ["B2クラウドに対象期間の発行済データがありませんでした"]}
    if dry_run:
        from . import db, yamato
        rows = yamato.parse_issued_for_tracking(raw)
        unshipped = shipping.unshipped_orders(order_ids)
        matches, unmatched = shipping.match_tracking(rows, unshipped)
        return {
            "rows": len(rows), "shipped": 0, "unmatched": len(unmatched),
            "messages": [f'[テスト] 照合可能: {o["customer_name"]}様 → {r["tracking"]}'
                         for r, o in matches],
        }
    _emit(progress, 85, "伝票番号を照合して出荷確定中")
    return shipping.process_issued_csv(raw, order_ids=order_ids)


def fetch_history(days: int = 370, headful: bool = False, progress=None) -> dict:
    """B2クラウドから過去の発行済データを取得し、顧客マスタと過去注文を更新する。

    出荷確定やBASE反映はしない（あくまで履歴の取り込み）。
    同じ伝票番号の注文は重複登録しない。
    returns {"customers", "orders", "sender"}
    """
    from . import seed
    raw = _download_issued(days=days, headful=headful, progress=progress)
    if raw is None:
        return {"customers": 0, "orders": 0, "sender": False}
    _emit(progress, 85, "顧客マスタを更新中")
    return seed.import_issued_csv(raw, import_history=True)


def _dump_page(page, name: str) -> str:
    """ページのスクショ＋本文＋入力要素一覧を b2_debug に保存（本番前の構造調査用）。"""
    shot = _shot(page, name)
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        info = page.evaluate(
            """() => {
                const q = s => [...document.querySelectorAll(s)];
                const lab = el => (el.getAttribute('aria-label')||el.name||el.id||
                    el.placeholder||(el.value||'').slice(0,20)||'').trim();
                const sels = q('select').map(s => ({
                    label: lab(s),
                    options: [...s.options].map(o => o.text.trim()).slice(0,40),
                }));
                const inputs = q('input').map(i => ({type:i.type, label:lab(i)}));
                const tareas = q('textarea').map(t => ({label: lab(t),
                    maxlength: t.getAttribute('maxlength')||''}));
                const btns = [...q('button'), ...q('a'), ...q('input[type=button]'),
                              ...q('input[type=submit]')]
                    .map(b => (b.value||b.innerText||'').trim()).filter(Boolean).slice(0,60);
                return {selects: sels, inputs: inputs, textareas: tareas, buttons: btns};
            }"""
        )
        import json as _json
        txt = DEBUG_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{name}.txt"
        txt.write_text(_json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        return f"{shot} / {txt}"
    except Exception:  # noqa: BLE001
        return shot


def request_pickup(date_label: str = "", time_label: str = "", count: int = 1,
                   note: str = "", headful: bool = False, dry_run: bool = False,
                   explore: bool = False, options_only: bool = False, progress=None) -> dict:
    """ヤマトビジネスメンバーズの集荷依頼を自動で行う。

    - count : 集荷してもらう荷物の個数（今日の発行件数を想定）
    - date_label : 集荷希望日（例 "2026/06/14"）。空なら画面の既定
    - time_label : 集荷希望時間帯（例 "午前中"）。空なら画面の既定
    returns {"ok": bool, "message": str}
    explore=True : 集荷依頼ページの構造を b2_debug にダンプして停止（本番前の調査）
    options_only=True : 選べる日付・時間帯だけ読んで返す（依頼は送らない）
    dry_run=True : 入力まで行い、最終確定（依頼送信）はしない
    """
    import re as _re

    code, pw = _yamato_creds()
    if not (code and pw):
        raise B2Error("ヤマトのログイン情報が未設定です（設定→印刷 か secrets.toml）")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pl:
        browser = _launch_chromium(pl, headful)
        ctx = browser.new_context(locale="ja-JP",
                                  viewport={"width": 1366, "height": 1000})
        page = ctx.new_page()
        try:
            _emit(progress, 20, "ヤマトにログイン中")
            page = _login_ybm(ctx, page, code, pw)
            _wait_for(page, lambda: page.locator('a:has-text("集荷依頼"), a:has-text("集荷")').count() > 0, 2000)
            _emit(progress, 50, "集荷依頼ページを開いています")

            # ---- 集荷依頼メニューを開く ----
            # 集荷依頼は ybmCommonJs.useService(...) で起動する隠れたリンク。
            # 非表示でも発火できるよう DOM の click() を evaluate で直接呼ぶ。
            link = page.locator('a:has-text("集荷依頼")').first
            if link.count() == 0:
                link = page.locator('a:has-text("集荷")').first
            if link.count() == 0:
                info = _dump_page(page, "pickup_menu_not_found")
                raise B2Error("集荷依頼メニューが見つかりません（調査ダンプを保存）: " + info)
            # DOMクリックでonclick発火（新タブでも同じタブ遷移でも可）
            page = _click_for_page(ctx, page, lambda: link.evaluate("el => el.click()"))
            page.wait_for_load_state("domcontentloaded")
            _wait_for(page, lambda: page.locator(
                'a:has-text("このサービスを利用する"), button:has-text("このサービスを利用する"), '
                'input[value*="このサービスを利用する"], select[name=shukaYmd]').count() > 0, 4000)

            # 集荷依頼の案内ページ → 「このサービスを利用する」で実フォームへ
            use_btn = _first_visible(page, [
                'a:has-text("このサービスを利用する")',
                'button:has-text("このサービスを利用する")',
                'input[value*="このサービスを利用する"]',
            ], 1500)
            if use_btn is not None:
                _u0 = page.url
                np2 = _click_for_page(ctx, page, use_btn.click)
                if np2 is page and page.url == _u0:  # 反応しなかったときだけ押し直す
                    try:
                        use_btn.evaluate("el => el.click()")
                    except Exception:  # noqa: BLE001
                        pass
                page = np2
                page.wait_for_load_state("domcontentloaded")
                _wait_for(page, lambda: page.locator("select[name=shukaYmd]").count() > 0, 4000)
                page.wait_for_timeout(400)

            if options_only:
                # 依頼は送らず、いま選べる日付・時間帯だけを読む（当日は受付締切で時間帯が減る）
                def _real(nm):
                    return [o for o in _select_options(page, nm) if "選択し" not in o and o.strip()]
                return {"ok": True, "dates": _real("shukaYmd"),
                        "today": _real("shukaTimeToday"), "all": _real("shukaTimeAll"),
                        "message": "選べる時間帯：" + "、".join(_real("shukaTimeToday") or ["なし"])}

            # ====== ステップ1: 集荷の日時・個数を入力 ======
            # 探索モードは妥当な既定値（最初の候補日・指定なし・1個）で埋めてから進める
            jp_date = ""
            if date_label:
                m = _re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", date_label)
                if m:
                    y, mo, d = (int(x) for x in m.groups())
                    jp_date = f"{y}年{mo}月{d}日"

            if jp_date:
                if not _select_by_name_text(page, "shukaYmd", jp_date):
                    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                    avail = [o for o in _select_options(page, "shukaYmd")
                             if "選択し" not in o and o.strip()]
                    av = "、".join(avail) or "—"
                    d0 = _dt.now(_tz(_td(hours=9))).date()
                    today_jp = f"{d0.year}年{d0.month}月{d0.day}日"
                    _shot(page, "pickup_nodate")
                    if jp_date == today_jp:
                        raise B2Error(
                            f"本日（{jp_date}）の集荷は受付締切を過ぎているため指定できません。"
                            f"翌日以降を選んでください。集荷可能日：{av}")
                    raise B2Error(
                        f"集荷希望日 {jp_date} は選べません。集荷可能日：{av}")
            elif explore:
                _select_first_real(page, "shukaYmd")

            tlabel = time_label or ("指定なし" if explore else "")
            if tlabel:
                # 当日は時間帯が締切で絞られる。shukaTimeAll/Today の両方を試す
                ok_t = (_select_by_name_text(page, "shukaTimeAll", tlabel)
                        or _select_by_name_text(page, "shukaTimeToday", tlabel))
                if not ok_t and not explore:
                    bands, seen = [], set()
                    for nm in ("shukaTimeAll", "shukaTimeToday"):
                        for o in _select_options(page, nm):
                            if "選択し" not in o and o.strip() and o not in seen:
                                seen.add(o)
                                bands.append(o)
                    raise B2Error(
                        f"集荷時間帯「{tlabel}」は選べません（受付締切を過ぎている可能性）。"
                        f"選べる時間帯：{'、'.join(bands) or '—'}")

            page.evaluate(
                """(n) => { const el=document.querySelector('input[name=nimotsuTakkyu]');
                   if(el){ el.value=String(n);
                     el.dispatchEvent(new Event('input',{bubbles:true}));
                     el.dispatchEvent(new Event('change',{bubbles:true})); } }""",
                int(count) or 1)

            # 集荷依頼に関するご要望（任意）
            if note:
                page.evaluate(
                    """(t) => { const el=document.querySelector('textarea[name=shukaComment]');
                       if(el){ el.value=t;
                         el.dispatchEvent(new Event('input',{bubbles:true}));
                         el.dispatchEvent(new Event('change',{bubbles:true})); } }""",
                    note)

            _emit(progress, 75, "集荷の日時・個数を入力中")
            page.wait_for_timeout(300)
            _shot(page, "pickup_filled")

            if explore:
                # 「次へ」だけで 確認(step3) まで進めて各画面をダンプ（最終確定はしない）
                _dump_page(page, "pickup_step1")
                _click_named(page, "action:ShukaDataInputAction_doNext")
                page.wait_for_timeout(3500)
                info2 = _dump_page(page, "pickup_step2")
                _click_named(page, "action:ShukaDataInputAction_doNext")
                page.wait_for_timeout(3500)
                info3 = _dump_page(page, "pickup_step3")
                return {"ok": False,
                        "message": f"[探索] step2={info2} / step3={info3}（確定はしていません）"}

            if dry_run:
                return {"ok": False,
                        "message": f"[確認] 個数{count}・{jp_date} {tlabel} を入力しました"
                                   "（依頼は送信していません）。画面を確認してください。"}

            # ====== ステップ1→2→3→確定 ======
            _before = _body(page)
            if not _click_named(page, "action:ShukaDataInputAction_doNext"):
                raise B2Error("「次へ」が見つかりません: " + _dump_page(page, "pickup_next1"))
            _wait_change(page, _before, 3500)
            _shot(page, "pickup_step2")
            # 住所選択ステップにも「次へ」があれば進む
            _before = _body(page)
            _click_named(page, "action:ShukaDataInputAction_doNext")
            _wait_change(page, _before, 3500)
            _shot(page, "pickup_step3")

            # 確認画面 → 集荷依頼を確定（最終送信）
            _before = _body(page)
            if not _click_pickup_confirm(page):
                raise B2Error("集荷依頼の確定ボタンが見つかりません: " + _dump_page(page, "pickup_confirm"))
            _wait_change(page, _before, 4000, settle_ms=1000)
            _shot(page, "pickup_done")
            return {"ok": True,
                    "message": f"集荷を依頼しました（宅急便{count}個・{jp_date} {tlabel}）"}
        finally:
            ctx.close()
            browser.close()


def _select_by_name_text(page, name: str, text: str) -> bool:
    """select[name=NAME] で、テキストに text を含むオプションを選ぶ。"""
    try:
        return bool(page.evaluate(
            """(a) => { const [n,v]=a;
                const s=document.querySelector("select[name='"+n+"']");
                if(!s) return false;
                const o=[...s.options].find(o=>o.text.includes(v));
                if(o){ s.value=o.value; s.dispatchEvent(new Event('change',{bubbles:true})); return true; }
                return false; }""", [name, text]))
    except Exception:  # noqa: BLE001
        return False


def _select_first_real(page, name: str) -> bool:
    """select[name=NAME] の最初の実オプション(index1)を選ぶ。"""
    try:
        return bool(page.evaluate(
            """(n) => { const s=document.querySelector("select[name='"+n+"']");
                if(!s||s.options.length<2) return false;
                s.selectedIndex=1; s.dispatchEvent(new Event('change',{bubbles:true})); return true; }""",
            name))
    except Exception:  # noqa: BLE001
        return False


def _select_options(page, name: str) -> list:
    """select[name=NAME] のオプション文字列一覧（エラーメッセージ用）。"""
    try:
        return page.evaluate(
            """(n) => { const s=document.querySelector("select[name='"+n+"']");
                return s ? [...s.options].map(o=>o.text.trim()) : []; }""", name)
    except Exception:  # noqa: BLE001
        return []


def _click_named(page, name: str) -> bool:
    """name属性が完全一致する要素（image/submit/button等）をクリックする。"""
    loc = page.locator("[name=\"" + name + "\"]").first
    if loc.count() == 0:
        return False
    try:
        loc.click(timeout=6000)
    except Exception:  # noqa: BLE001
        try:
            loc.evaluate("el => el.click()")
        except Exception:  # noqa: BLE001
            return False
    return True


def _click_pickup_confirm(page) -> bool:
    """確認画面で最終確定ボタン（確定）を押す。

    実画面で確認したaction名 ShukaDataConfirmAction_doDecision を優先。
    """
    import re as _re
    for nm in ['action:ShukaDataConfirmAction_doDecision',
               'action:ShukaConfirmAction_doRegist',
               'action:ShukaConfirmAction_doComplete']:
        if page.locator("[name=\"" + nm + "\"]").count() > 0:
            return _click_named(page, nm)
    for pat in [r"この内容で.*依頼", r"集荷を依頼", r"依頼を確定", r"依頼する", r"^\s*確定\s*$", r"登録"]:
        b = page.get_by_role("button", name=_re.compile(pat))
        if b.count() == 0:
            b = page.get_by_text(_re.compile(pat))
        if b.count() > 0:
            try:
                b.first.click(timeout=6000)
            except Exception:  # noqa: BLE001
                b.first.click(force=True)
            return True
    return False


def _select_option_by_text(page, label_patterns: list[str], value_text: str) -> bool:
    """ラベル（name/id/aria）が label_patterns のいずれかに一致する select で、
    value_text を部分一致するオプションを選ぶ。"""
    import json as _json
    try:
        return bool(page.evaluate(
            """(args) => {
                const [pats, val] = args;
                const res = pats.map(p => new RegExp(p));
                for (const s of document.querySelectorAll('select')) {
                    const k = (s.name||s.id||s.getAttribute('aria-label')||'');
                    if (res.some(r => r.test(k))) {
                        const o = [...s.options].find(o => o.text.includes(val));
                        if (o) {
                            s.value = o.value;
                            s.dispatchEvent(new Event('change',{bubbles:true}));
                            return true;
                        }
                    }
                }
                return false;
            }""", [label_patterns, value_text]))
    except Exception:  # noqa: BLE001
        return False
