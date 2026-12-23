# -*- coding: utf-8 -*-
"""データベース全体の控え（バックアップ）を1日1回、PCのOneDriveフォルダとGoogleドライブへ保存する。

- 実行：  .venv\\Scripts\\pythonw.exe -m lib.backup      （Windowsのタスク「阿部農園 毎日バックアップ」が呼ぶ）
- 確認：  .venv\\Scripts\\python.exe -m lib.backup --check  （一番新しい控えが読めるか、件数はいくつか）
- 保存先： data/backups/kome_YYYY-MM-DD.json.gz（1日1つ。新しい順に30個を残す）
- ドライブ： 同じ控えと、Claudeとの会話・作業メモを「阿部農園_控え」へ写す（lib/drive_backup.py）

業務のデータは読むだけで、書き込むのは「最後に控えを取った日時」（backup_last）だけ。
この日時が古くなると、アプリのホームに知らせが出る。控えには顧客の住所や設定のパスワードが
入っているので、data/ の外（特に公開しているGitHub）へは置かない。
戻すときは restore_into() を使う。中身のあるデータベースへは戻せない（上書き事故の防止）。
"""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import MetaData, create_engine, func, select, text
from sqlalchemy.pool import NullPool

from . import config, db, drive_backup, meishi_backup

BACKUP_DIR = config.ROOT / "data" / "backups"
KEEP = 30
MUST_HAVE = ("settings", "customers", "orders", "products")
_NAME = re.compile(r"^kome_\d{4}-\d{2}-\d{2}\.json\.gz$")


def _engine(url: str):
    """つながらないときに固まらないよう、待つのは20秒まで。"""
    url = db._normalize_url(url)
    args = {"connect_timeout": 20} if url.startswith("postgresql") else {}
    return create_engine(url, poolclass=NullPool, connect_args=args)


def files() -> list[Path]:
    """控えの一覧（新しい順）。名前の形が違うファイルには触らない。"""
    if not BACKUP_DIR.exists():
        return []
    return sorted((p for p in BACKUP_DIR.iterdir() if _NAME.match(p.name)), reverse=True)


def dump(url: str) -> dict:
    """全部の表を、同じ瞬間の状態で読み出す。"""
    engine = _engine(url)
    try:
        with engine.connect() as c:
            if engine.dialect.name == "postgresql":
                c.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            meta = MetaData()
            meta.reflect(bind=c)
            tables = {t.name: [dict(r) for r in c.execute(select(t)).mappings()]
                      for t in meta.sorted_tables}
            c.rollback()
    finally:
        engine.dispose()
    return {"format": 1, "at": datetime.now().isoformat(timespec="seconds"), "tables": tables}


def load(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def counts(data: dict) -> dict:
    return {k: len(v) for k, v in data["tables"].items()}


def run(force: bool = False) -> str:
    """今日の控えを作る（もうあれば何もしない）。失敗したら例外を出し、古い控えは消さない。"""
    path = BACKUP_DIR / f"kome_{datetime.now():%Y-%m-%d}.json.gz"
    if path.exists() and not force:
        return f"{path.name} は作成済みです"
    url = config.database_url()
    if not url:
        raise RuntimeError("データベースの接続先が設定されていません")
    data = dump(url)
    n = counts(data)
    empty = [t for t in MUST_HAVE if not n.get(t)]
    if empty:
        raise RuntimeError(f"中身が空の表があるため保存しません: {empty}")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    if load(tmp) != data:                  # 書いたものを読み直し、元と同じことを確かめてから正式な名前にする
        raise RuntimeError("保存した控えが元のデータと一致しません")
    os.replace(tmp, path)
    for old in files()[KEEP:]:
        old.unlink()
    return f"{path.name} を保存しました（{path.stat().st_size / 1e6:.1f}MB・{n}）"


def restore_into(path: Path, url: str) -> dict:
    """控えを、空のデータベースへ戻す。1件でも入っている表があれば何もせずに止まる。"""
    data = load(path)
    engine = _engine(url)
    try:
        db.metadata.create_all(engine)
        with engine.begin() as c:
            meta = MetaData()
            meta.reflect(bind=c)
            for name, rows in data["tables"].items():
                if name not in meta.tables:
                    raise RuntimeError(f"戻し先に表がありません: {name}")
                if c.execute(select(func.count()).select_from(meta.tables[name])).scalar():
                    raise RuntimeError(f"戻し先の {name} にデータが入っているため中止しました")
            for name, rows in data["tables"].items():
                t = meta.tables[name]
                if rows:
                    c.execute(t.insert(), rows)
                if engine.dialect.name == "postgresql" and "id" in t.c:   # 次の番号を続きから振る
                    c.execute(text(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                                   f"GREATEST((SELECT COALESCE(MAX(id), 1) FROM {name}), 1))"))
    finally:
        engine.dispose()
    return counts(data)


def _log(msg: str) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    with (BACKUP_DIR / "backup_history.txt").open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def main() -> int:
    if "--check" in sys.argv:
        newest = files()[0]
        print(newest, load(newest)["at"], counts(load(newest)))
        return 0
    try:
        _log(run(force="--force" in sys.argv))
        _log(drive_backup.run(files()))       # ドライブに写せなければ「控え済み」にせず、再試行とホームの知らせに任せる
        _log(meishi_backup.run())             # 名刺の画像（データベースの外にある）
        db.set_setting("backup_last", datetime.now().isoformat(timespec="seconds"))
        return 0
    except Exception as e:  # noqa: BLE001  失敗は記録に残し、タスクの再試行に任せる（接続先は記録しない）
        _log(f"失敗: {type(e).__name__}" + (f" {e}" if isinstance(e, RuntimeError) else ""))
        return 1


if __name__ == "__main__":
    sys.exit(main())
