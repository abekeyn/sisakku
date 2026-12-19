# -*- coding: utf-8 -*-
"""Google Cloud Run でアプリを動かすための起動プログラム。アプリ本体（Home.py）はPCと同じものを使う。

Streamlit をそのまま起動する前に、次の3つだけ足す。
1. 使っていない間は接続を切る仕組み（sleep.js）を、最初のページに入れる
2. 切れたあとも画面の状態を45分おぼえておく（Streamlit の標準は2分）
3. 開いた瞬間から、織り菱の幕を出す（lib/emblem.py）
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULTS = {"HIDDEN": 120, "IDLE": 600, "FORCE": 1200, "RENEW": 3000, "TICK": 5}   # 秒
REMEMBER_SEC = 45 * 60


def sleep_script() -> str:
    js = (HERE / "sleep.js").read_text(encoding="utf-8")
    for name, sec in DEFAULTS.items():
        js = js.replace(f"__{name}__", str(int(os.environ.get(f"KOME_SLEEP_{name}", sec))))
    return js


def patched_static() -> str:
    from streamlit import file_util
    dst = Path(tempfile.mkdtemp(prefix="kome_static_")) / "static"
    shutil.copytree(file_util.get_static_dir(), dst)
    index = dst / "index.html"
    html = index.read_text(encoding="utf-8")
    if html.count("<head>") != 1:
        raise RuntimeError("Streamlitのページの形が変わったため、自動切断を入れられません")
    html = html.replace("<head>", f"<head>\n<script>{sleep_script()}</script>")
    if html.count("<body>") == 1:          # 開いたときの幕を、アプリの読み込み前から出す
        from lib import emblem
        html = html.replace("<body>", "<body>" + emblem.veil_html())
        os.environ["KOME_VEIL_IN_PAGE"] = "1"
    index.write_text(html, encoding="utf-8")
    return str(dst)


def main() -> None:
    sys.path.insert(0, str(ROOT))
    from streamlit import file_util
    from streamlit.runtime.memory_session_storage import MemorySessionStorage

    static = patched_static()
    file_util.get_static_dir = lambda: static

    original = MemorySessionStorage.__init__

    def remember_longer(self, maxsize: int = 32, ttl_seconds: int = REMEMBER_SEC) -> None:
        original(self, maxsize=maxsize, ttl_seconds=ttl_seconds)
    MemorySessionStorage.__init__ = remember_longer

    from streamlit.web import cli
    sys.argv = ["streamlit", "run", os.environ.get("KOME_MAIN", str(ROOT / "Home.py")),
                "--server.port", os.environ.get("PORT", "8080"),
                "--server.address", os.environ.get("KOME_ADDRESS", "0.0.0.0"),
                "--server.headless", "true", "--server.fileWatcherType", "none"]
    sys.exit(cli.main())


if __name__ == "__main__":
    main()
