# -*- coding: utf-8 -*-
"""名刺の画像の置き場。Supabase の非公開の保存領域（Storage）に置く。

- 使うには、SUPABASE_SECRET_KEY（Supabaseの Settings → API Keys の Secret key）を秘密の設定に1つ足す。
  つなぐ先は DATABASE_URL から分かるので、ほかの設定は要らない
- 置き場（BUCKET）は最初の1回に自動で作る。公開の設定になっていたら、使わずに止まる
- 画像はログインした画面のサーバーが読んで表示する。外から開けるURLは作らない
- MEISHI_LOCAL_DIR があるときは、代わりにそのフォルダへ置く（練習用環境と試験のため）
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from . import config

BUCKET = "meishi"
_PATH = re.compile(r"^\d{4}/[0-9a-f]{32}\.jpg")
_bucket_ok = False
_bearer = False


class StoreError(Exception):
    """画面にそのまま出せる、保存・読み込みの失敗理由。"""


def _local() -> Path | None:
    p = os.environ.get("MEISHI_LOCAL_DIR")
    return Path(p) if p else None


def _base() -> str:
    """https://<プロジェクト番号>.supabase.co （DATABASE_URL の中の番号から作る）"""
    url = config.get_secret("SUPABASE_URL")
    if url:
        return url.rstrip("/")
    m = re.search(r"postgres\.([a-z0-9]{20})[:@]|@db\.([a-z0-9]{20})\.supabase\.co", config.database_url() or "")
    return f"https://{m[1] or m[2]}.supabase.co" if m else ""


def configured() -> bool:
    return bool(_local() or (config.get_secret("SUPABASE_SECRET_KEY") and _base()))


def _call(method: str, path: str, data: bytes | None = None, ctype: str = "application/json", extra: dict | None = None) -> bytes:
    key = config.get_secret("SUPABASE_SECRET_KEY")
    if not (key and _base()):
        raise StoreError("名刺の画像の置き場がまだ設定されていません。")
    global _bearer
    headers = {"apikey": key, "Content-Type": ctype, **(extra or {})}

    def send(bearer: bool) -> bytes:
        h = {**headers, "Authorization": f"Bearer {key}"} if bearer else headers
        req = urllib.request.Request(f"{_base()}/storage/v1/{path}", data=data, headers=h, method=method)
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    try:
        return send(_bearer)
    except urllib.error.HTTPError as e:
        # 新しい形の鍵（sb_secret_）は apikey だけで送るのが公式。古い形や、両方を求める場合は、もう一方で送り直す
        body = e.read()
        e.read = lambda *_: body
        if e.code not in (400, 401, 403) or _missing(e):
            raise
        try:
            out = send(not _bearer)
        except urllib.error.HTTPError:
            raise e from None
        _bearer = not _bearer
        return out


def _missing(e: urllib.error.HTTPError) -> bool:
    """「そのファイルや置き場が無い」という返事か（Supabaseは400で返すことがある）。"""
    if e.code == 404:
        return True
    try:
        return str(json.loads(e.read()).get("statusCode")) == "404"
    except (ValueError, AttributeError, OSError):
        return False


def _ensure_bucket() -> None:
    global _bucket_ok
    if _bucket_ok:
        return
    try:
        try:
            info = json.loads(_call("GET", f"bucket/{BUCKET}"))
        except urllib.error.HTTPError as e:
            if not _missing(e):
                raise
            _call("POST", "bucket", json.dumps({"id": BUCKET, "name": BUCKET, "public": False}).encode())
            info = json.loads(_call("GET", f"bucket/{BUCKET}"))
    except urllib.error.HTTPError as e:
        raise StoreError(f"名刺の画像の置き場につながりません（{e.code}）。鍵の設定を確認してください。") from e
    except OSError as e:
        raise StoreError("名刺の画像の置き場につながりません。もう一度お試しください。") from e
    if info.get("public") is not False:
        raise StoreError("名刺の画像の置き場が「公開」になっているため、保存を止めました。")
    _bucket_ok = True


def _check(path: str) -> str:
    if not _PATH.fullmatch(path or ""):
        raise StoreError("画像の場所の形が正しくありません。")
    return path


def put(path: str, data: bytes) -> None:
    _check(path)
    if _local():
        f = _local() / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        return
    _ensure_bucket()
    try:
        _call("POST", f"object/{BUCKET}/{path}", data, "image/jpeg", {"x-upsert": "true"})
    except OSError as e:           # HTTPError・URLError・時間切れを含む
        raise StoreError("名刺の画像を保存できませんでした。もう一度お試しください。") from e


def get(path: str) -> bytes | None:
    """画像を読む。置き場に無ければ None。"""
    _check(path)
    if _local():
        f = _local() / path
        return f.read_bytes() if f.exists() else None
    try:
        return _call("GET", f"object/authenticated/{BUCKET}/{path}")
    except urllib.error.HTTPError as e:
        if _missing(e):
            return None
        raise StoreError(f"名刺の画像を読めませんでした（{e.code}）。") from e
    except OSError as e:
        raise StoreError("名刺の画像を読めませんでした。もう一度お試しください。") from e


def delete(paths: list[str]) -> None:
    """完全に消す。すでに無いものは、消えたものとして扱う。"""
    paths = [_check(p) for p in paths if p]
    if not paths:
        return
    if _local():
        for p in paths:
            (_local() / p).unlink(missing_ok=True)
        return
    try:
        _call("DELETE", f"object/{BUCKET}", json.dumps({"prefixes": paths}).encode())
    except OSError as e:
        raise StoreError("名刺の画像を消せませんでした。もう一度お試しください。") from e
