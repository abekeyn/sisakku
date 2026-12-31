# -*- coding: utf-8 -*-
"""設定値（DB接続先・パスワード等）の読み込み。

優先順位：
1. ローカルの .streamlit/secrets.toml（PCアプリ・常駐エージェント共通）
2. 環境変数
3. 環境変数 KOME_SECRETS_TOML（Google Cloud。secrets.toml の中身をまるごと1つに入れる）
4. Streamlit Cloud の st.secrets（クラウド公開時）

これにより、同じコードがローカル(SQLite)でもクラウド(PostgreSQL)でも動く。
"""
from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SECRETS_FILE = ROOT / ".streamlit" / "secrets.toml"

# 発行済み書類（請求書・領収書・給与明細）をためるPC上のフォルダ。
# この下に「k_京香様」「z_給与明細」のように、並び替え用の頭文字を付けた
# フォルダを置く。クラウド（Linux）にはこのパスが無いので、保存処理は
# 自動的に素通りし、PC常駐エージェントが後から書き出す。
# 2026-12-19にOneDriveのデスクトップからGoogleドライブへ移した（PCに書類を残さないため）。
# PCの起動直後などドライブがつながっていない間は「フォルダが無い」状態になり、つながってから保存される。
DRIVE_ROOT = Path(r"G:\マイドライブ")
DOCS_ROOT = DRIVE_ROOT / "発行書類"
OLD_DOCS_ROOT = Path(r"C:\Users\wolhp\OneDrive\デスクトップ\発行書類")


def _from_file(key: str):
    try:
        if _SECRETS_FILE.exists():
            data = tomllib.loads(_SECRETS_FILE.read_text(encoding="utf-8"))
            return data.get(key)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return None


@lru_cache(maxsize=1)
def _bundle() -> dict:
    try:
        return tomllib.loads(os.environ.get("KOME_SECRETS_TOML", ""))
    except tomllib.TOMLDecodeError:
        print("KOME_SECRETS_TOML を読めません（書き方の誤り）", flush=True)   # 中身は出さない
        return {}


def _from_st_secrets(key: str):
    try:
        import streamlit as st
        if key in st.secrets:
            return st.secrets[key]
    except Exception:  # noqa: BLE001  streamlit外やsecrets未設定でも落とさない
        return None
    return None


def get_secret(key: str, default=None):
    val = _from_file(key)
    if val:
        return val
    val = os.environ.get(key)
    if val:
        return val
    val = _bundle().get(key)
    if val:
        return val
    val = _from_st_secrets(key)
    if val:
        return val
    return default


def database_url() -> str | None:
    """PostgreSQL等の接続URL。未設定ならNone（＝ローカルSQLiteを使う）。"""
    return get_secret("DATABASE_URL")


def app_url() -> str:
    """このアプリのアドレス。通知のリンクやShopifyの戻り先に使う（2026-12-28 Google Cloud Runへ一本化）。

    本番のアドレスはDBの設定 app_url に置く。GitHub Actionsやクラウドの APP_URL には、止めた
    streamlit.app のアドレスが残っていることがあるので、それは使わない。
    """
    from . import db
    for u in (os.environ.get("APP_BASE_URL"), db.get_setting("app_url"), get_secret("APP_URL")):
        u = str(u or "").strip().rstrip("/")
        if u.startswith("http") and ".streamlit.app" not in u:
            return u
    return ""


def app_password() -> str | None:
    """アプリのログインパスワード（共有1つ）。未設定ならログイン不要。"""
    return get_secret("APP_PASSWORD")
