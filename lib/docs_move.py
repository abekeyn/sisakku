# -*- coding: utf-8 -*-
"""発行書類フォルダの引っ越し（2026-12-19 OneDriveのデスクトップ → Googleドライブ）。【PC専用】

DBには書類ごとの保存先（synced_path）や台帳のパスが入っている。古い場所のままだと、同じ日に2通目を
出したときに名前の重なりを見つけられず、先の書類を上書きしてしまうので、まとめて新しい場所へ書き換える。
何度実行しても同じ結果になる。切り替えの途中で古い場所へ保存された書類があれば、ここで新しい場所へ写す。
古い場所のファイルは消さない。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from . import bg, config, db

KEYS = ("billing_pending", "billing_receipts", "quotes", "billing_clients", "payroll_folder", "quote_folder")


def _moved(value, hits: list):
    """値の中の古いパスを新しいパスへ置き換えたものを返す。置き換えた組を hits に足す。"""
    if isinstance(value, dict):
        return {k: _moved(v, hits) for k, v in value.items()}
    if isinstance(value, list):
        return [_moved(v, hits) for v in value]
    if isinstance(value, str) and len(value) < 600:
        old, s = str(config.OLD_DOCS_ROOT), value.replace("/", "\\")
        if s == old or s.startswith(old + "\\"):
            new = str(config.DOCS_ROOT) + s[len(old):]
            hits.append((s, new))
            return new
    return value


def run() -> dict:
    """古い場所を指す記録を新しい場所へ書き換える。{設定キー: 件数} を返す（変更が無ければ空）。"""
    if not config.DOCS_ROOT.exists():
        return {}
    done = {}
    with bg.lock("billing"):
        for key in KEYS:
            hits: list = []
            new = _moved(db.get_setting_live(key), hits)
            if not hits:
                continue
            for src, dst in hits:
                s, d = Path(src), Path(dst)
                # 新しい場所に無いか、切り替え後に古い場所へ保存された（＝そちらが新しい）ものだけ写す
                if s.is_file() and (not d.exists() or s.stat().st_mtime > d.stat().st_mtime + 2):
                    d.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(s, d)
            db.set_setting(key, new)
            done[key] = len(hits)
    return done
