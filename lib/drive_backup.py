# -*- coding: utf-8 -*-
"""PCが壊れても消えないように、控えをGoogleドライブへ写す。【PC専用】lib/backup.py が毎日呼ぶ。

ドライブの「阿部農園_控え」の中：
  システム/kome_日付.json.gz    … データベース全体の控え（PCの data/backups と同じもの）
  Claude/作業メモ/              … Claudeの作業メモ（決めたことの記録）
  Claude/会話/<番号>/part_*.gz  … Claudeとの会話。増えた分だけを毎日足す（丸ごと書き直すと容量を使い切る）
  Claude/会話一覧.txt           … どの番号がどの会話か

メール見張りなど自動実行の記録（件数の98%）は控えない。PCから消えた会話やメモも、ドライブ側では消さない。
会話を戻す：  python -m lib.drive_backup --restore <空のフォルダ>
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
from pathlib import Path

DRIVE_ROOT = Path(r"G:\マイドライブ")
DEST = DRIVE_ROOT / "阿部農園_控え"
CLAUDE = Path.home() / ".claude" / "projects" / "C--Users-wolhp-OneDrive--------sisakku"
KEEP = 30
_AUTO = "<scheduled-task"      # 自動実行の会話は、最初の発言がこれで始まる


def _put(path: Path, data: bytes) -> None:
    """書いて読み直し、同じ中身だと確かめてから正式な名前にする。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    if tmp.read_bytes() != data:
        raise RuntimeError(f"ドライブへ書いた内容が一致しません: {path.name}")
    os.replace(tmp, path)


def _mirror(src: Path, dst: Path) -> bool:
    data = src.read_bytes()
    if dst.exists() and dst.stat().st_size == len(data) and dst.read_bytes() == data:
        return False
    _put(dst, data)
    return True


def _first_words(path: Path) -> tuple[str, str]:
    """会話の（始めた日, 最初の発言）。"""
    with path.open(encoding="utf-8", errors="ignore") as f:
        for i, line in enumerate(f):
            if i > 200:
                break
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("type") != "user" or j.get("isMeta"):
                continue
            m = (j.get("message") or {}).get("content")
            if isinstance(m, list):
                m = " ".join(x.get("text", "") for x in m if isinstance(x, dict))
            return (j.get("timestamp") or "")[:10], re.sub(r"\s+", " ", m or "").strip()
    return "", ""


def _chats() -> tuple[int, int]:
    """会話の増えた分を足す。（更新した会話の数, 控えてある会話の数）を返す。"""
    base = DEST / "Claude" / "会話"
    state_file = base / "記録.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    skip = set(state.get("_auto", []))
    updated = 0
    for f in sorted(CLAUDE.glob("*.jsonl")):
        cid = f.stem
        if cid in skip:
            continue
        old = state.get(cid)
        if old and f.stat().st_size == old["seen"]:
            continue
        if not old:
            day, words = _first_words(f)
            if words.startswith(_AUTO):
                skip.add(cid)
                continue
            if not words:
                continue           # 始まったばかり、または中身の無い会話
            old = {"size": 0, "sha": hashlib.sha256().hexdigest(), "parts": 0, "gen": 1, "day": day, "words": words[:80]}
        data = f.read_bytes()
        seen = len(data)
        data = data[:data.rfind(b"\n") + 1]      # 書いている途中の最後の行は、次回にまわす
        if hashlib.sha256(data[:old["size"]]).hexdigest() != old["sha"] or len(data) < old["size"]:
            # 前に控えた部分が書き換わっていた。前の控えは残し、別の組として最初から取り直す
            old = {**old, "size": 0, "parts": 0, "gen": old["gen"] + 1}
        new = data[old["size"]:]
        if new:
            part = base / cid / f"part_{old['gen']:02d}_{old['parts'] + 1:04d}.jsonl.gz"
            _put(part, gzip.compress(new, 6))
            old = {**old, "size": len(data), "sha": hashlib.sha256(data).hexdigest(), "parts": old["parts"] + 1}
            updated += 1
        state[cid] = {**old, "seen": seen}
        state["_auto"] = sorted(skip)
        _put(state_file, json.dumps(state, ensure_ascii=False).encode("utf-8"))
    state["_auto"] = sorted(skip)
    _put(state_file, json.dumps(state, ensure_ascii=False).encode("utf-8"))
    rows = sorted(((v["day"], k, v["words"]) for k, v in state.items() if k != "_auto"), reverse=True)
    _put(DEST / "Claude" / "会話一覧.txt",
         "\r\n".join(f"{d}  {k}  {w}" for d, k, w in rows).encode("utf-8-sig"))
    return updated, len(rows)


def restore_chats(dest: Path) -> int:
    """控えた会話を、元の形（番号.jsonl）で dest に作る。すでにあるファイルは上書きしない。"""
    base = DEST / "Claude" / "会話"
    state = json.loads((base / "記録.json").read_text(encoding="utf-8"))
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for cid, v in state.items():
        out = dest / f"{cid}.jsonl"
        if cid == "_auto" or out.exists():
            continue
        data = b"".join(gzip.decompress((base / cid / f"part_{v['gen']:02d}_{i:04d}.jsonl.gz").read_bytes())
                        for i in range(1, v["parts"] + 1))
        if hashlib.sha256(data).hexdigest() != v["sha"]:
            raise RuntimeError(f"会話の控えが壊れています: {cid}")
        out.write_bytes(data)
        n += 1
    return n


def run(db_backups: list[Path]) -> str:
    """db_backups は新しい順の控えの一覧（lib.backup.files()）。"""
    if not DRIVE_ROOT.exists():
        raise RuntimeError("Googleドライブにつながっていません")
    sysdir = DEST / "システム"
    n_db = sum(_mirror(p, sysdir / p.name) for p in db_backups[:KEEP])
    for old in sorted(sysdir.glob("kome_????-??-??.json.gz"), reverse=True)[KEEP:]:
        old.unlink()
    memo = [p for p in (CLAUDE / "memory").glob("*.md")]
    n_memo = sum(_mirror(p, DEST / "Claude" / "作業メモ" / p.name) for p in memo)
    n_chat, total = _chats()
    return f"ドライブへ保存: システム{n_db}件、作業メモ{n_memo}/{len(memo)}件、会話{n_chat}/{total}件を更新"


if __name__ == "__main__":
    if "--restore" in sys.argv:
        print(restore_chats(Path(sys.argv[sys.argv.index("--restore") + 1])), "件の会話を戻しました")
