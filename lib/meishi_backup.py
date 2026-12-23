# -*- coding: utf-8 -*-
"""名刺の画像の控え。【PC専用】lib/backup.py が毎日呼ぶ。

画像はデータベースの外（Supabaseの保存領域）にあるので、毎日の控えとは別に写す。
- PCの data/backups/名刺画像 と、Googleドライブの「システム/名刺画像」に、新しい分だけを足す
- 本体から消えた画像は、KEEP_DAYS 日たったら控えからも消す（消したはずの個人情報を残し続けない）
- 戻す：  python -m lib.meishi_backup --restore   （置き場に無い画像だけを、控えから入れ直す）
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import select

from . import config, db, drive_backup, meishi, meishi_store

LOCAL = config.ROOT / "data" / "backups" / "名刺画像"
KEEP_DAYS = 30


def _drive() -> Path:
    return drive_backup.DEST / "システム" / "名刺画像"


def _wanted() -> set[str]:
    k = db.contact_cards
    with db._reading() as c:
        return {p for r in c.execute(select(k.c.front_path, k.c.back_path)).all() for p in r if p}


def _have(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.glob("????/*.jpg")} if root.exists() else set()


def run() -> str:
    if not (config.database_url() or meishi_store._local()):
        return "名刺画像: 対象なし"
    db.init_db()
    if meishi_store.configured():
        meishi.purge_old()
    want = _wanted()
    have = _have(LOCAL)
    if not want and not have:
        return "名刺画像: まだありません"
    if not meishi_store.configured():
        raise RuntimeError("名刺の画像を控えられません（PCに SUPABASE_SECRET_KEY がありません）")
    if not drive_backup.DRIVE_ROOT.exists():
        raise RuntimeError("Googleドライブにつながっていません")
    lost = []
    for p in sorted(want - have):
        data = meishi_store.get(p)
        if data is None:
            lost.append(p)
        else:
            drive_backup._put(LOCAL / p, data)
    on_drive = _have(_drive())
    for p in sorted((want & _have(LOCAL)) - on_drive):
        drive_backup._put(_drive() / p, (LOCAL / p).read_bytes())
    # 本体から消えた画像は、消えたと分かった日を記録し、期限が過ぎたら控えからも消す
    note = LOCAL / "消えた日.json"
    gone = json.loads(note.read_text(encoding="utf-8")) if note.exists() else {}
    today = date.today()
    gone = {p: gone.get(p, today.isoformat()) for p in (_have(LOCAL) | _have(_drive())) - want}
    expired = [p for p, d in gone.items() if date.fromisoformat(d) <= today - timedelta(days=KEEP_DAYS)]
    for p in expired:
        for root in (LOCAL, _drive()):
            (root / p).unlink(missing_ok=True)
        gone.pop(p)
    drive_backup._put(note, json.dumps(gone, ensure_ascii=False).encode("utf-8"))
    if lost:
        raise RuntimeError(f"名刺の画像が置き場に{len(lost)}枚ありません（--restore で控えから戻せるか確認）")
    return f"名刺画像: 新しく{len(want - have)}枚、合計{len(want)}枚、期限切れで{len(expired)}枚を削除"


def restore() -> tuple[int, int]:
    """記録にあるのに置き場に無い画像を、控えから入れ直す。（戻した数, 控えにも無い数）"""
    n = lost = 0
    for p in sorted(_wanted()):
        if meishi_store.get(p) is not None:
            continue
        src = next((r / p for r in (LOCAL, _drive()) if (r / p).exists()), None)
        if src is None:
            lost += 1
        else:
            meishi_store.put(p, src.read_bytes())
            n += 1
    return n, lost


if __name__ == "__main__":
    if "--restore" in sys.argv:
        print("戻した画像 %d枚、控えにも無い画像 %d枚" % restore())
    else:
        print(run())
