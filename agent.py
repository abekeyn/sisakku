# -*- coding: utf-8 -*-
"""常駐エージェント（PCで実行）。

役割：
1. 予約されたヤマトCSVをデスクトップ『ヤマト出荷CSV』へ書き出す（6秒ごと）
2. アプリから「B2自動取得」の指示が来たら、ブラウザ自動操作で
   B2クラウドから発行済データを取得 → 照合 → 出荷完了 → BASE反映

B2クラウド操作（Playwright）はどれも「発行・印刷」「集荷依頼」「過去取得」の
別プロセス(python agent.py --b2 等)として起動し、常駐本体はそれを監視するだけ
にしている。PCのスリープ／ネットワーク不調でブラウザ自動操作がまれに応答不能
になることがあり、以前は常駐プロセス自体が巻き込まれて完全に停止し、手動で
プロセスを再起動するまで何もできなくなっていた（2026-09-05に実際に発生）。
別プロセス化しておけば、タイムアウトで確実に強制終了でき、常駐本体や他の
定期処理（CSV書き出し・請求同期等）は影響を受けずに動き続ける。

- 監視モード（常駐）:  python agent.py --watch
- 1回だけ実行:        python agent.py
- B2取得を今すぐ:     python agent.py --b2
"""
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import db, exporter  # noqa: E402

INTERVAL = 6  # 監視間隔（秒）
AGENT_PATH = str(Path(__file__).resolve())
AGENT_DIR = str(Path(__file__).resolve().parent)

# B2クラウド操作（Playwright）を子プロセスで実行する際の上限時間（秒）。
# 通常は1〜2分で終わるが、ハング時に手動介入なしで自己回復できるよう上限を設ける。
_JOB_TIMEOUTS = {
    "b2_fetch": 360,
    "b2_print": 360,
    "b2_pickup": 240,
    "b2_history": 900,
    "print_pdf": 240,
    "yamato_invoice": 600,
}
_JOBS: dict[str, dict] = {}  # name -> {"proc", "deadline", "result_key", "label"}


def _progress(key: str):
    """進捗をDBに書き込むコールバックを返す（アプリ側がポーリングして表示）。"""
    def cb(pct: int, step: str) -> None:
        db.set_setting(key, {"pct": int(pct), "step": step,
                             "at": datetime.now().isoformat(timespec="seconds")})
    return cb


def _kill_tree(pid: int) -> None:
    """子プロセスと、その配下で起動されたブラウザ等をまとめて強制終了する。"""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        pass


def _launch_job(name: str, flag: str, result_key: str, label: str, job_id: str = "") -> None:
    """B2クラウド操作を別プロセスで起動する（同じ種類が実行中なら何もしない）。"""
    if name in _JOBS:
        return
    args = [sys.executable, AGENT_PATH, flag] + ([job_id] if job_id else [])
    proc = subprocess.Popen(
        args, cwd=AGENT_DIR,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _JOBS[name] = {"proc": proc, "deadline": time.time() + _JOB_TIMEOUTS[name],
                   "result_key": result_key, "label": label}


def _poll_jobs() -> None:
    """実行中のB2操作を確認し、終わっていれば片付け、超過していれば強制終了する。

    結果(*_result)自体は子プロセス側が完了時にDBへ書き込む。ここでは
    タイムアウト検知と後始末（プロセスツリーの強制終了・失敗結果の記録）だけ行う。
    """
    for name in list(_JOBS):
        job = _JOBS[name]
        proc = job["proc"]
        if proc.poll() is not None:
            # 子プロセスが結果を書かないまま終わった（クラッシュ・強制終了など）場合は、
            # 画面がいつまでも待ち続けないよう、失敗として理由を残す
            try:
                cur = db.get_setting_live(job["result_key"])
                if cur is not None and cur.get("pending"):
                    db.set_setting(job["result_key"], {
                        "ok": False, "at": datetime.now().isoformat(timespec="seconds"),
                        "summary": f"処理が途中で異常終了しました（終了コード {proc.returncode}）。"
                                   "PCのログ（agent.log）を確認するか、もう一度お試しください。"})
            except Exception:  # noqa: BLE001
                pass
            del _JOBS[name]
            continue
        if time.time() > job["deadline"]:
            print(f'{job["label"]}：応答がないためタイムアウトで強制終了します', flush=True)
            _kill_tree(proc.pid)
            db.set_setting(job["result_key"], {
                "ok": False, "at": datetime.now().isoformat(timespec="seconds"),
                "summary": "タイムアウトしました（PCのスリープやネットワーク不調の可能性があります）。"
                           "もう一度お試しください。",
            })
            del _JOBS[name]


def _process_exports() -> int:
    written = exporter.process_pending()
    for p in written:
        print("書き出し:", p, flush=True)
    return len(written)


def _run_b2_fetch() -> None:
    """B2クラウドから発行済データを自動取得して出荷確定。結果をDBに記録。"""
    from lib import b2_fetch
    started = datetime.now().isoformat(timespec="seconds")
    prog = _progress("b2_fetch_progress")
    prog(5, "PCで処理を開始しました")
    try:
        # 画面で選んだ注文だけを出荷確定する（選んでいない人・精米前の人は確定しない）
        payload = db.get_setting_live("b2_fetch_payload") or {}
        order_ids = payload.get("order_ids")
        db.set_setting("b2_fetch_payload", {})   # 次回に古い選択が残らないよう消す
        r = b2_fetch.fetch_and_process(progress=prog, order_ids=order_ids)
        result = {
            "ok": True, "at": started,
            "summary": f'読込{r["rows"]}行／出荷確定{r["shipped"]}件／未照合{r["unmatched"]}行'
                       + ("（選んだ注文だけを確定）" if order_ids is not None else ""),
            "messages": r["messages"],
        }
        # 集荷依頼の個数の既定値に使う（今回出荷確定した件数）
        if r.get("shipped"):
            db.set_setting("last_shipped_count", r["shipped"])
        prog(100, "完了")
        print("B2取得 成功:", result["summary"], flush=True)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "at": started, "summary": f"失敗: {e}", "messages": []}
        prog(100, "失敗")
        print("B2取得 失敗:", e, flush=True)
        traceback.print_exc()
    db.set_setting("b2_fetch_result", result)


def _check_b2_request() -> bool:
    """アプリからの取得指示があれば実行する。"""
    req = db.get_setting("b2_fetch_request")
    done = db.get_setting("b2_fetch_handled")
    if req and req != done:
        db.set_setting("b2_fetch_handled", req)
        _launch_job("b2_fetch", "--b2", "b2_fetch_result", "伝票番号の取得・出荷確定")
        return True
    return False


def _run_b2_print(jid: str = "") -> None:
    """B2で送り状を発行し、PDFを既定プリンタへ印刷する。jid があれば待ち行列の1件分。"""
    import base64
    from lib import b2_fetch, printing
    started = datetime.now().isoformat(timespec="seconds")
    sfx = f"_{jid}" if jid else ""
    prog = _progress(f"b2_print_progress{sfx}")
    prog(5, "PCで処理を開始しました")
    try:
        if jid:
            job = db.get_setting(f"b2_print_job_{jid}") or {}
            b64 = job.get("csv_b64")
            db.set_setting(f"b2_print_job_{jid}", {"status": "running"})
        else:
            b64 = db.get_setting("b2_print_csv")
        if not b64:
            raise RuntimeError("印刷するデータがありません")
        csv_bytes = base64.b64decode(b64)
        r = b2_fetch.issue_and_print(csv_bytes, progress=prog)
        msg = r.get("message", "")
        if r.get("pdf"):
            prog(97, "プリンタへ送信中")
            ok, pmsg = printing.print_pdf(r["pdf"])
            msg += "／" + pmsg
        result = {"ok": bool(r.get("issued")), "at": started, "summary": msg}
        prog(100, "完了")
        print("B2発行・印刷:", msg, flush=True)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "at": started, "summary": f"失敗: {e}"}
        prog(100, "失敗")
        print("B2発行・印刷 失敗:", e, flush=True)
        traceback.print_exc()
    if jid:
        db.set_setting(f"b2_print_job_{jid}", {"status": "done"})
        db.set_setting(f"b2_print_result_{jid}", result)
    db.set_setting("b2_print_result", result)   # 「前回の結果」表示用


def _run_print_pdf(jid: str = "") -> None:
    """アプリから渡されたPDF（支払いQR・請求書・領収書など）を印刷する。B2には触れない。"""
    import base64
    from lib import printing
    started = datetime.now().isoformat(timespec="seconds")
    sfx = f"_{jid}" if jid else ""
    prog = _progress(f"print_pdf_progress{sfx}")
    prog(10, "PCで処理を開始しました")
    try:
        if jid:
            job = db.get_setting(f"print_pdf_job_{jid}") or {}
            b64 = job.get("b64")
            db.set_setting(f"print_pdf_job_{jid}", {"status": "running"})
        else:
            b64 = db.get_setting("print_pdf_b64")
        if not b64:
            raise RuntimeError("印刷するデータがありません")
        prog(40, "プリンタへ送信中")
        ok, pmsg = printing.print_pdf(base64.b64decode(b64))
        result = {"ok": bool(ok), "at": started, "summary": pmsg}
        print("PDF印刷:", pmsg, flush=True)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "at": started, "summary": f"失敗: {e}"}
        print("PDF印刷 失敗:", e, flush=True)
        traceback.print_exc()
    prog(100, "完了")
    if jid:
        db.set_setting(f"print_pdf_job_{jid}", {"status": "done"})
        db.set_setting(f"print_pdf_result_{jid}", result)
    db.set_setting("print_pdf_result", result)


# ---- 待ち行列：アプリが「{名前}_job_{ID}」を1件ずつ登録する。古い順に、同じ種類は1つずつ実行 ----
_QUEUE_SEEN: set[str] = set()
_QUEUE_WAIT: dict[str, list[str]] = {"b2_print": [], "print_pdf": []}
_QUEUE_CFG = {
    "b2_print": ("--b2-print", "送り状の発行・印刷"),
    "print_pdf": ("--print-pdf", "PDFの印刷"),
}


def _check_queue(name: str) -> bool:
    """待ち行列の新しい仕事を拾い、同じ種類が動いていなければ次の1件を起動する。"""
    prefix = f"{name}_job_"
    for key in db.list_setting_keys(prefix):
        jid = key[len(prefix):]
        if jid in _QUEUE_SEEN:
            continue
        _QUEUE_SEEN.add(jid)
        job = db.get_setting_live(key) or {}
        if job.get("status") == "queued":
            _QUEUE_WAIT[name].append((job.get("created") or "", jid))
        elif job.get("status") == "running":
            # 前回のエージェント停止で途中になった仕事は、二重実行を避けて失敗扱いにする
            db.set_setting(f"{name}_result_{jid}", {
                "ok": False, "at": datetime.now().isoformat(timespec="seconds"),
                "summary": "PCの常駐プログラムが途中で止まったため、実行されませんでした。もう一度お試しください。"})
            db.set_setting(key, {"status": "done"})
    waiting = _QUEUE_WAIT[name]
    if waiting and name not in _JOBS:
        waiting.sort()
        _created, jid = waiting.pop(0)
        flag, label = _QUEUE_CFG[name]
        _launch_job(name, flag, f"{name}_result_{jid}", label, jid)
        return True
    return False


def _check_print_pdf() -> bool:
    return _check_queue("print_pdf")


def _check_b2_print() -> bool:
    """アプリからの印刷・発行の依頼（待ち行列）を実行する。"""
    return _check_queue("b2_print")


def _run_b2_history() -> None:
    """ヤマトから過去の発行済データを取得し、顧客マスタ・過去注文を更新。"""
    from lib import b2_fetch
    started = datetime.now().isoformat(timespec="seconds")
    days = int(db.get_setting("b2_history_days") or 370)
    prog = _progress("b2_history_progress")
    prog(5, "PCで処理を開始しました")
    try:
        r = b2_fetch.fetch_history(days=days, progress=prog)
        result = {
            "ok": True, "at": started,
            "summary": f'顧客 +{r["customers"]}名／過去注文 +{r["orders"]}件 を取り込みました',
        }
        prog(100, "完了")
        print("過去取得:", result["summary"], flush=True)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "at": started, "summary": f"失敗: {e}"}
        prog(100, "失敗")
        print("過去取得 失敗:", e, flush=True)
        traceback.print_exc()
    db.set_setting("b2_history_result", result)


def _check_b2_history() -> bool:
    """アプリからの過去取得指示があれば実行する。"""
    req = db.get_setting("b2_history_request")
    done = db.get_setting("b2_history_handled")
    if req and req != done:
        db.set_setting("b2_history_handled", req)
        _launch_job("b2_history", "--b2-history", "b2_history_result", "過去データの取得")
        return True
    return False


def _run_yamato_invoice() -> None:
    """ヤマトのWeb請求書を取りに行き、Googleドライブの年別フォルダに保存する。"""
    from lib import yamato_invoice
    prog = _progress("yamato_invoice_progress")
    prog(5, "PCで処理を開始しました")
    result = yamato_invoice.run(progress=prog)
    prog(100, "完了" if result["ok"] else "失敗")
    print("ヤマト請求書:", result["summary"], flush=True)
    db.set_setting("yamato_invoice_result", result)


_invoice_next_check = 0.0  # 次に「今月分を取りに行くか」を確認するUNIX時刻


def _check_yamato_invoice() -> None:
    """アプリからの指示があれば実行する。指示がなくても、毎月2日以降に自動で取りに行く。"""
    global _invoice_next_check
    req = db.get_setting("yamato_invoice_request")
    if req and req != db.get_setting("yamato_invoice_handled"):
        db.set_setting("yamato_invoice_handled", req)
        _launch_job("yamato_invoice", "--yamato-invoice", "yamato_invoice_result", "ヤマト請求書の取得")
        return
    if time.time() < _invoice_next_check:
        return
    _invoice_next_check = time.time() + 600
    if _JOBS:                       # 送り状の発行などと同時にはログインしない
        return
    from lib import yamato_invoice
    if yamato_invoice.is_due(yamato_invoice.load_state(), datetime.now()):
        _launch_job("yamato_invoice", "--yamato-invoice", "yamato_invoice_result", "ヤマト請求書の取得")


def _run_b2_pickup() -> None:
    """ヤマトの集荷依頼を自動で行う。結果をDBに記録。"""
    from lib import b2_fetch
    started = datetime.now().isoformat(timespec="seconds")
    p = db.get_setting("b2_pickup_payload") or {}
    prog = _progress("b2_pickup_progress")
    prog(5, "PCで処理を開始しました")
    try:
        r = b2_fetch.request_pickup(
            date_label=p.get("date", ""), time_label=p.get("time", ""),
            count=int(p.get("count", 1)), note=p.get("note", ""),
            dry_run=bool(p.get("dry_run")),
            explore=bool(p.get("explore")), options_only=bool(p.get("options_only")), progress=prog,
        )
        if p.get("options_only"):
            # 依頼ではないので、前回の集荷依頼の結果は上書きせず、選べる時間帯だけ残す
            db.set_setting("b2_pickup_options", {
                "at": started, "ok": bool(r.get("ok")), "today": r.get("today", []),
                "dates": r.get("dates", []), "all": r.get("all", [])})
            db.set_setting("b2_pickup_result", {
                "ok": True, "at": started,
                "summary": "確認のみ（依頼はしていません）。" + r.get("message", "")})
            prog(100, "完了")
            print("集荷の選べる時間帯:", r.get("message", ""), flush=True)
            return
        result = {"ok": bool(r.get("ok")), "at": started, "summary": r.get("message", "")}
        prog(100, "完了")
        print("集荷依頼:", result["summary"], flush=True)
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "at": started, "summary": f"失敗: {e}"}
        if p.get("options_only"):
            db.set_setting("b2_pickup_options", {"at": started, "ok": False, "error": str(e)})
            db.set_setting("b2_pickup_result", {"ok": False, "at": started,
                                                "summary": f"選べる時間帯の確認に失敗: {e}"})
            prog(100, "失敗")
            print("集荷の選べる時間帯 取得失敗:", e, flush=True)
            return
        prog(100, "失敗")
        print("集荷依頼 失敗:", e, flush=True)
        traceback.print_exc()
    db.set_setting("b2_pickup_result", result)


def _check_b2_pickup() -> bool:
    """アプリからの集荷依頼指示があれば実行する。"""
    req = db.get_setting("b2_pickup_request")
    done = db.get_setting("b2_pickup_handled")
    if req and req != done:
        db.set_setting("b2_pickup_handled", req)
        _launch_job("b2_pickup", "--b2-pickup", "b2_pickup_result", "集荷依頼")
        return True
    return False


# 請求書・領収書・給与明細は、PDF入りの大きな設定（合計約5MB）に入っている。5分ごとに丸ごと読むと
# Supabaseの転送量(egress)の無料枠(月5.5GB)を使い切るため、中身の指紋（数十バイト）が前回の同期後と
# 変わったときだけ読みに行く。失敗したときは指紋を覚えず、30分後に再試行する。
_SYNC_KEYS = ("billing_pending", "billing_receipts", "payroll_slips", "billing_clients", "payroll_folder",
              "quotes", "quote_folder")
_sync_seen: dict = {}   # 同期の名前 -> 前回の同期が終わったときの指紋
_SYNC_RETRY_SEC = 1800


def _sync_digests() -> dict:
    return {k: db.get_setting_digest(k) for k in _SYNC_KEYS}


def _sync_needed(name: str) -> bool:
    """前回の同期後から、同期の対象データが変わっていれば True（初回は True）。"""
    try:
        return _sync_digests() != _sync_seen.get(name)
    except Exception:  # noqa: BLE001  指紋が取れなければ従来どおり同期する
        return True


def _sync_done(name: str) -> None:
    """同期が終わった時点の指紋を覚える（同期でDBを書き換えた分も含める）。"""
    try:
        _sync_seen[name] = _sync_digests()
    except Exception:  # noqa: BLE001
        _sync_seen.pop(name, None)


_docs_moved = False        # 発行書類の引っ越し（lib/docs_move.py）を済ませたか
_docs_missing_noted = False


def _docs_ready() -> bool:
    """発行書類フォルダ（Googleドライブ）が使えるか。使えない間は同期を済んだことにせず、後で試し直す。

    PCの起動直後はドライブがまだつながっていない。そのまま同期すると「保存先なし」で素通りし、
    次にデータが変わるまで保存されないままになる。つながらない状態が続くときはアプリのホームで知らせる。"""
    global _docs_moved, _docs_missing_noted
    from lib import config
    if not config.DOCS_ROOT.exists():
        if not _docs_missing_noted:
            if not db.get_setting_live("docs_missing_since"):
                db.set_setting("docs_missing_since", datetime.now().isoformat(timespec="seconds"))
            _docs_missing_noted = True
            print("発行書類フォルダ（Googleドライブ）がまだ使えません。つながり次第保存します", flush=True)
        return False
    if _docs_missing_noted or not _docs_moved:
        if db.get_setting_live("docs_missing_since"):
            db.set_setting("docs_missing_since", "")
        _docs_missing_noted = False
    if not _docs_moved:
        from lib import docs_move
        moved = docs_move.run()
        if moved:
            print("発行書類の保存先を新しい場所へ切り替え:", moved, flush=True)
        _docs_moved = True
    return True


_granada_next_check = 0.0  # 次にグラナダ同期を確認するUNIX時刻（負荷軽減のため間引く）


def _check_granada_sync() -> None:
    """クラウドで送信済みのグラナダ請求書を、ローカルExcel台帳へ追記。
    DB側の synced_to_xlsx で冪等。5分ごとに指紋を確認し、変わったときだけ同期する。"""
    global _granada_next_check
    import time as _t
    if _t.time() < _granada_next_check:
        return
    _granada_next_check = _t.time() + 300
    if not _docs_ready() or not _sync_needed("xlsx"):
        return
    try:
        from lib import billing
        synced = billing.sync_local_xlsx()
        for s in synced:
            print("請求書を台帳へ同期:", s.get("client"), s.get("sheet"), flush=True)
        _sync_done("xlsx")
    except Exception as e:  # noqa: BLE001
        _granada_next_check = _t.time() + _SYNC_RETRY_SEC
        print("請求台帳同期をスキップ（30分後に再試行）:", e, flush=True)


_receipt_next_check = 0.0  # 次に領収書同期を確認するUNIX時刻（負荷軽減のため間引く）


def _check_receipt_sync() -> None:
    """クラウドで発行された請求書・領収書・給与明細・見積書PDFをローカルフォルダへ書き出す。

    請求書・領収書は各請求先の発行書類/○○様/、給与明細は発行書類/給与明細/、
    見積書は取引先のフォルダ（無ければ発行書類/見積書/）。
    DB側の synced_to_folder で冪等。5分ごとに指紋を確認し、変わったときだけ同期する。"""
    global _receipt_next_check
    import time as _t
    if _t.time() < _receipt_next_check:
        return
    _receipt_next_check = _t.time() + 300
    if not _docs_ready() or not _sync_needed("folder"):
        return
    failed = False
    try:
        from lib import billing
        synced = billing.sync_invoices()
        for s in synced:
            print("請求書をフォルダへ保存:", s.get("client"), s.get("path"), flush=True)
    except Exception as e:  # noqa: BLE001
        failed = True
        print("請求書フォルダ同期をスキップ（30分後に再試行）:", e, flush=True)
    try:
        from lib import billing
        synced = billing.sync_receipts()
        for s in synced:
            print("領収書をフォルダへ保存:", s.get("client"), s.get("path"), flush=True)
    except Exception as e:  # noqa: BLE001
        failed = True
        print("領収書フォルダ同期をスキップ（30分後に再試行）:", e, flush=True)
    try:
        from lib import payslip
        for s in payslip.sync_payslips():
            print("給与明細をフォルダへ保存:", s.get("employee"), s.get("path"), flush=True)
    except Exception as e:  # noqa: BLE001
        failed = True
        print("給与明細フォルダ同期をスキップ（30分後に再試行）:", e, flush=True)
    try:
        from lib import quote
        for s in quote.sync_quotes():
            print("見積書をフォルダへ保存:", s.get("to"), s.get("path"), flush=True)
    except Exception as e:  # noqa: BLE001
        failed = True
        print("見積書フォルダ同期をスキップ（30分後に再試行）:", e, flush=True)
    if failed:
        _receipt_next_check = _t.time() + _SYNC_RETRY_SEC
    else:
        _sync_done("folder")


def main() -> None:
    db.init_db()
    if "--b2-test" in sys.argv:
        # 出荷確定せず、取得と照合の確認だけ行う
        from lib import b2_fetch
        r = b2_fetch.fetch_and_process(dry_run=True)
        print(f'[テスト] 読込{r["rows"]}行／照合可能{len(r["messages"])}件／未照合{r["unmatched"]}行')
        for m in r["messages"]:
            print(" ", m)
        return
    if "--b2" in sys.argv:
        _run_b2_fetch()
        return
    if "--b2-print" in sys.argv:
        i = sys.argv.index("--b2-print")
        _run_b2_print(sys.argv[i + 1] if len(sys.argv) > i + 1 else "")
        return
    if "--print-pdf" in sys.argv:
        i = sys.argv.index("--print-pdf")
        _run_print_pdf(sys.argv[i + 1] if len(sys.argv) > i + 1 else "")
        return
    if "--yamato-invoice" in sys.argv:
        _run_yamato_invoice()
        return
    if "--b2-pickup" in sys.argv:
        _run_b2_pickup()
        return
    if "--b2-history" in sys.argv:
        _run_b2_history()
        return
    if "--pickup-explore" in sys.argv:
        # 集荷依頼ページの構造を調べる（本番前の調整用）
        from lib import b2_fetch
        r = b2_fetch.request_pickup(explore=True, headful="--headful" in sys.argv)
        print(r.get("message", ""))
        return
    if "--watch" in sys.argv:
        print(f"常駐エージェント開始（{INTERVAL}秒ごとに監視）", flush=True)
        last_hb = 0.0
        while True:
            try:
                if time.time() - last_hb > 30:       # 生きていることをアプリに知らせる（30秒ごと）
                    db.set_setting("agent_heartbeat", datetime.now().isoformat(timespec="seconds"))
                    last_hb = time.time()
                _process_exports()
                _check_b2_request()
                _check_b2_print()
                _check_print_pdf()
                _check_b2_pickup()
                _check_b2_history()
                _check_yamato_invoice()
                _poll_jobs()
                _check_granada_sync()
                _check_receipt_sync()
            except Exception as e:  # noqa: BLE001  一時的なエラーで止めない
                print("一時エラー（次回再試行）:", e, flush=True)
            time.sleep(INTERVAL)
    else:
        n = _process_exports()
        print(f"{n} 件書き出しました。" if n else "予約された出力はありません。")


if __name__ == "__main__":
    main()
