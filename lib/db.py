# -*- coding: utf-8 -*-
"""データベース層（SQLite / PostgreSQL 両対応）。

- ローカル（PC）：DATABASE_URL未設定なら data/app.db（SQLite）
- クラウド：DATABASE_URL（Supabase等のPostgreSQL）を設定すると自動でそちらを使う

SQLAlchemyで方言差を吸収。アプリ各所からはこのモジュール経由でアクセスする。
返却する行は辞書ライク（row["name"] でアクセス可）。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import (Column, Float, Integer, MetaData, String, Table, Text,
                        create_engine, delete, event, exc, insert, select, text, update)
from sqlalchemy.engine import Engine

from . import config

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "app.db"

_engine: Engine | None = None

metadata = MetaData()

settings = Table(
    "settings", metadata,
    Column("key", String(255), primary_key=True),
    Column("value", Text),
)

customers = Table(
    "customers", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(255), nullable=False),
    Column("kana", String(255), default=""),
    Column("tel", String(64), default=""),
    Column("zip", String(32), default=""),
    Column("address", String(512), default=""),
    Column("address2", String(512), default=""),
    Column("company", String(255), default=""),
    Column("honorific", String(16), default="様"),
    Column("note", Text, default=""),
    Column("created_at", String(64)),
    Column("addr_updated_at", String(64), default=""),  # 手動で住所を編集した日時（履歴取込の上書き防止用）
)

products = Table(
    "products", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(255), nullable=False, unique=True),
    Column("category", String(32), nullable=False),
    Column("weight_kg", Float, default=0),
    Column("needs_milling", Integer, default=0),
    Column("yamato_name", String(255), nullable=False),
    Column("sort_order", Integer, default=0),
    Column("active", Integer, default=1),
    Column("price", Float, default=0),   # 単価(円)。売上＝単価×個数
    Column("ship_type", String(16), default=""),   # 発送方法の初期値。""=宅急便(発払い) / "nekopos"=ネコポス
)

orders = Table(
    "orders", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("customer_id", Integer, nullable=False),
    Column("product_id", Integer, nullable=False),
    Column("qty", Integer, default=1),
    Column("channel", String(32), default="manual"),
    Column("order_date", String(32)),
    Column("ship_date", String(32), default=""),
    Column("delivery_date", String(32), default=""),
    Column("delivery_time", String(16), default=""),
    Column("milling_kg_override", Float),
    Column("note", Text, default=""),
    Column("status", String(16), default="pending"),
    Column("external_id", String(128), default=""),
    Column("dispatch_ref", Text, default=""),
    Column("tracking_no", String(64), default=""),   # ヤマト伝票番号
    Column("handover", Integer, default=0),           # 1=手渡し（送り状不要）
    Column("ship_type", String(16), default=""),      # 発送方法。""=商品の設定どおり / "takkyubin" / "nekopos"
    Column("created_at", String(64)),
)

# 食糧法第48条の帳簿のうち、注文データからは分からない分（買受＝仕入・自家生産
# 入庫・とう精・実地棚卸）を手入力でためる。注文側は一切書き換えず、この差分を
# 重ねて帳簿を作る。
ledger_entries = Table(
    "ledger_entries", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("entry_date", String(32)),          # YYYY-MM-DD
    Column("kind", String(16)),                # buy/produce/mill/stock/adjust
    Column("rice_type", String(8)),            # うるち / もち
    Column("form", String(8)),                 # 玄米 / 精米
    Column("qty_kg", Float, default=0),
    Column("qty_out_kg", Float, default=0),    # とう精の産出（精米kg）
    Column("counterparty", String(255), default=""),
    Column("note", Text, default=""),
    Column("created_at", String(64)),
    Column("location", String(64), default=""),   # 保管場所（在庫画面用。実地棚卸は場所・品種ごとの合計が帳簿の在庫になる）
    Column("variety", String(64), default=""),    # 品種（同上）
    Column("to_location", String(64), default=""),  # 保管場所の移動（kind=move）の移動先
)

export_jobs = Table(
    "export_jobs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("filename", String(255), nullable=False),
    Column("content_b64", Text, nullable=False),
    Column("status", String(16), default="pending"),
    Column("created_at", String(64)),
    Column("written_at", String(64), default=""),
    Column("written_path", String(512), default=""),
)


# 名刺（lib/meishi.py）。人と名刺を分け、異動や転職で名刺が替わっても人は1件のまま、古い名刺を履歴に残す。
# 画像はここに入れず、非公開の置き場（lib/meishi_store.py）に置いて、場所だけを記録する。
contacts = Table(
    "contacts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(255), default=""),
    Column("kana", String(255), default=""),
    Column("company", String(255), default=""),
    Column("department", String(255), default=""),
    Column("title", String(255), default=""),
    Column("tel", String(64), default=""),
    Column("mobile", String(64), default=""),
    Column("email", String(255), default=""),
    Column("zip", String(32), default=""),
    Column("address", String(512), default=""),
    Column("url", String(512), default=""),
    Column("tags", Text, default="[]"),               # タグの一覧（JSON）
    Column("note", Text, default=""),
    Column("next_contact", String(32), default=""),   # 次回連絡日（次の版で使う）
    Column("customer_id", Integer),                   # 顧客との結びつき。空でもよい
    Column("created_at", String(64)),
    Column("updated_at", String(64), default=""),
    Column("deleted_at", String(64), default=""),     # ゴミ箱に入れた日時。30日で完全に消す
)

contact_cards = Table(
    "contact_cards", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", Integer),                    # 確認が済むまでは空
    Column("exchanged_on", String(32), default=""),   # 交換日 YYYY-MM-DD
    Column("place", String(255), default=""),
    Column("tags", Text, default="[]"),
    Column("note", Text, default=""),
    Column("front_path", String(255), default=""),
    Column("back_path", String(255), default=""),
    Column("src_hash", String(64), default=""),       # 元の写真の指紋（同じ写真を二重に取り込まない）
    Column("raw_text", Text, default=""),             # 読み取った全文
    Column("read_json", Text, default=""),            # 人が直す前の値と、迷った項目
    Column("read_error", Text, default=""),
    Column("status", String(16), default="draft"),    # draft / confirmed
    Column("is_current", Integer, default=0),         # 1=いまの名刺 / 0=過去の名刺
    Column("fixed", Text, default=""),                # 人が直した項目（JSON）。読み取りの成績を出すため
    Column("review_sec", Integer),                    # 確認にかかった秒数
    Column("created_at", String(64)),
    Column("confirmed_at", String(64), default=""),
)

# やり取りの履歴（次の版で使う。表だけ先に用意）
contact_logs = Table(
    "contact_logs", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("contact_id", Integer, nullable=False),
    Column("log_date", String(32), default=""),
    Column("kind", String(32), default=""),
    Column("body", Text, default=""),
    Column("created_at", String(64)),
)
_PRIVATE_TABLES = (contacts, contact_cards, contact_logs)


def _normalize_url(url: str) -> str:
    """Supabase等の postgres:// / postgresql:// を psycopg3用に正規化。"""
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def get_engine() -> Engine:
    global _engine
    if _engine is not None:
        return _engine
    url = config.database_url()
    if url:
        _engine = create_engine(
            _normalize_url(url),
            pool_recycle=1800,    # 30分で接続を再生成
            # Supabaseの同時接続は、クラウド・PC常駐・その子プロセスの全部を合わせて15本まで。
            # 超えるとエラーで画面が落ちるので、1つのプロセスは6本までにする（足りなければ空くのを待つ）。
            pool_size=3, max_overflow=3,
        )
        _ping_before_write(_engine)
    else:
        DATA_DIR.mkdir(exist_ok=True)
        _engine = create_engine(
            f"sqlite:///{DB_PATH.as_posix()}",
            connect_args={"check_same_thread": False},
        )
    return _engine


# ---------------------------------------------------------------------------
# 通信の往復を減らす（DBまで遠いので、1往復ごとに待ち時間になる）
# 普通に読むと「接続の確認・BEGIN・SELECT・ROLLBACK」の4往復かかる。読むだけの処理は
# 自動コミットでSELECTの1往復だけにし、接続が切れていたら新しい接続で1回だけ読み直す。
# 書き込みは二重に実行できないので、これまでどおり毎回、接続を確認してから行う。
# ---------------------------------------------------------------------------
_READING = threading.local()


def _ping_before_write(engine: Engine) -> None:
    """接続を使う前に、切れていないか確かめる（_reading の読み込みと、作りたての接続は除く）。"""
    @event.listens_for(engine, "connect")
    def _on_connect(_dbapi_con, record):
        record.info["fresh"] = True

    @event.listens_for(engine, "checkout")
    def _on_checkout(dbapi_con, record, _proxy):
        if dbapi_con.closed:                            # 切れていると分かっている（通信なしで判定）
            raise exc.InvalidatePoolError()
        if record.info.pop("fresh", False) or getattr(_READING, "on", False):
            return
        try:
            engine.dialect.do_ping(dbapi_con)
        except engine.dialect.loaded_dbapi.Error as e:
            raise exc.InvalidatePoolError() from e      # 溜めてある接続を捨てて、つなぎ直す


class _reading:
    """SELECT専用の接続。`with _reading() as c: c.execute(...)` の形で使う。"""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, stmt, params=None):
        eng = get_engine()
        if eng.dialect.name != "postgresql":
            with eng.connect() as c:
                return c.execute(stmt, params).freeze()()
        eng = eng.execution_options(isolation_level="AUTOCOMMIT")     # 接続の置き場は元と共通
        for last in (False, True):
            _READING.on = not last      # 読み直すときは、接続を確かめてから使う
            try:
                c = eng.connect()
            finally:
                _READING.on = False
            try:
                return c.execute(stmt, params).freeze()()
            except (exc.OperationalError, exc.InterfaceError):      # 通信の失敗（SQLの誤りは含まない）
                if not c.invalidated:
                    c.invalidate()      # この接続は使い回さない
                if last:
                    raise
            finally:
                c.close()


def _schema_ready() -> bool:
    """必要な表と列が全部そろっているか（1回の問い合わせで調べる）。"""
    if get_engine().dialect.name != "postgresql":
        return False
    rows = _reading().execute(text(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema()")).all()
    have = {(r[0], r[1]) for r in rows}
    return all((t.name, c.name) in have for t in metadata.sorted_tables for c in t.columns)


def init_db() -> None:
    if _schema_ready():
        return              # そろっていれば、下の確認（約40往復）は要らない
    engine = get_engine()
    with engine.begin() as c:
        metadata.create_all(c)
        if engine.dialect.name == "postgresql":
            # Supabaseは、作ったままの表を外部のAPIから読める状態にする。名刺の表は行の保護を入れて閉じる
            # （このアプリは表の持ち主として直接つなぐので、読み書きできる）。表の作成と同時に行い、片方だけにはしない
            for t in _PRIVATE_TABLES:
                c.execute(text(f"ALTER TABLE {t.name} ENABLE ROW LEVEL SECURITY"))
    # マイグレーション：既存テーブルに不足カラムがあれば追加
    from sqlalchemy import inspect as _inspect
    cols = [c["name"] for c in _inspect(engine).get_columns("orders")]
    if "tracking_no" not in cols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE orders ADD COLUMN tracking_no VARCHAR(64) DEFAULT ''"))
    if "handover" not in cols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE orders ADD COLUMN handover INTEGER DEFAULT 0"))
    if "ship_type" not in cols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE orders ADD COLUMN ship_type VARCHAR(16) DEFAULT ''"))
    pcols = [c["name"] for c in _inspect(engine).get_columns("products")]
    if "price" not in pcols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE products ADD COLUMN price FLOAT DEFAULT 0"))
    if "ship_type" not in pcols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE products ADD COLUMN ship_type VARCHAR(16) DEFAULT ''"))
    ccols = [c["name"] for c in _inspect(engine).get_columns("customers")]
    if "addr_updated_at" not in ccols:
        with engine.begin() as c:
            c.execute(text("ALTER TABLE customers ADD COLUMN addr_updated_at VARCHAR(64) DEFAULT ''"))
    lcols = [c["name"] for c in _inspect(engine).get_columns("ledger_entries")]
    for col in ("location", "variety", "to_location"):
        if col not in lcols:
            with engine.begin() as c:
                c.execute(text(f"ALTER TABLE ledger_entries ADD COLUMN {col} VARCHAR(64) DEFAULT ''"))


# ---------------------------------------------------------------------------
# 読み取りキャッシュ（速度対策）
# クラウドではアプリ(米国)→DB(ソウル)の往復が遅いため、読み取り結果を短時間キャッシュする。
# - 書き込み時は、書いた対象のタグだけを破棄する（以前は全部破棄していたため、1つ保存するたびに
#   巨大な請求書データまで読み直して遅かった）。
# - 設定(settings)は書いた値をそのままキャッシュへ入れる（書いた直後の読み直しをなくす）。
# - 裏で動くタスク（lib/bg.py）の別スレッドからも安全に使える。
# Streamlit実行中のみ有効（常駐エージェント等では素通し）。
# ---------------------------------------------------------------------------
import functools as _functools
import pickle as _pickle
import threading as _threading
import time as _time

_CACHE: dict = {}          # key -> (期限, タグ, pickleした値)
_VERS: dict = {}           # タグ -> 版（読み込み中に書き込まれた古い結果を捨てるため）
_CLOCK = _threading.RLock()


def _cache_enabled() -> bool:
    try:
        from streamlit import runtime
        return bool(runtime.exists())
    except Exception:  # noqa: BLE001
        return False


def _cacheable(ttl: int, tag=None):
    """読み取り関数をキャッシュする。tag は文字列、または引数から文字列を返す関数。"""
    def deco(fn):
        if not _cache_enabled():
            return fn

        @_functools.wraps(fn)
        def wrapper(*a, **kw):
            t = tag(*a, **kw) if callable(tag) else (tag or fn.__name__)
            key = (fn.__name__, a, tuple(sorted(kw.items())))
            now = _time.time()
            with _CLOCK:
                hit = _CACHE.get(key)
                ver = _VERS.get(t, 0)
                if hit and hit[0] > now:
                    return _pickle.loads(hit[2])
            val = fn(*a, **kw)
            with _CLOCK:
                if _VERS.get(t, 0) == ver:   # 読んでいる間に書き込まれていなければ保存
                    _CACHE[key] = (now + ttl, t, _pickle.dumps(val))
            return val
        return wrapper
    return deco


def clear_cache(*tags: str) -> None:
    """書き込み後にキャッシュを破棄する。タグを指定するとそのタグだけ、省略すると全部。"""
    with _CLOCK:
        if not tags:
            _CACHE.clear()
            for k in list(_VERS):
                _VERS[k] += 1
            return
        for t in tags:
            _VERS[t] = _VERS.get(t, 0) + 1
        for k in [k for k, v in _CACHE.items() if v[1] in tags]:
            _CACHE.pop(k, None)


def _prime_cache(fn_name: str, args: tuple, tag: str, value, ttl: int) -> None:
    """書いた値をそのままキャッシュへ入れる（書き込み直後の読み直しを省く）。"""
    if not _cache_enabled():
        return
    with _CLOCK:
        _VERS[tag] = _VERS.get(tag, 0) + 1
        _CACHE[(fn_name, args, ())] = (_time.time() + ttl, tag, _pickle.dumps(value))


# ---------------------------------------------------------------------------
# 設定 (settings)
# ---------------------------------------------------------------------------
@_cacheable(ttl=120, tag=lambda key: "setting:" + key)
def _get_setting_raw(key: str):
    with _reading() as c:
        row = c.execute(select(settings.c.value).where(settings.c.key == key)).first()
    return None if row is None else row[0]


# 請求書・領収書・見積・給与明細のPDF入りの大きな設定（合計4MB前後）。読むたびに転送量(egress)を
# 食うため、通常より長くキャッシュする。書いた値は同じプロセスでキャッシュに反映される。
_BIG_SETTING_KEYS = frozenset({"billing_pending", "billing_receipts", "quotes", "payroll_slips"})


_BIG_LAST: dict = {}       # key -> (中身の指紋, 値)。期限切れでも中身が同じなら読み直さない


@_cacheable(ttl=60, tag=lambda key: "setting:" + key)
def _get_setting_raw_big(key: str):
    last = _BIG_LAST.get(key)
    if last is not None and get_engine().dialect.name == "postgresql" and get_setting_digest(key) == last[0]:
        return last[1]          # 数MBを取り直さず、指紋(数十バイト)の確認だけで済ませる
    with _reading() as c:
        row = c.execute(select(settings.c.value).where(settings.c.key == key)).first()
    raw = None if row is None else row[0]
    if raw is None:
        _BIG_LAST.pop(key, None)
    else:
        _BIG_LAST[key] = (hashlib.md5(raw.encode("utf-8")).hexdigest(), raw)
    return raw


def prefetch_settings(keys) -> None:
    """まだキャッシュに無い（期限切れの）小さな設定を、1回の問い合わせでまとめて読んでおく。
    読み方が違うだけで、値と有効期限は get_setting で1件ずつ読んだ場合と同じ。"""
    if not _cache_enabled():
        return
    now = _time.time()
    with _CLOCK:
        missing = {}
        for k in keys:
            if k in _BIG_SETTING_KEYS:
                continue
            hit = _CACHE.get(("_get_setting_raw", (k,), ()))
            if not hit or hit[0] <= now:
                missing[k] = _VERS.get("setting:" + k, 0)
    if len(missing) < 2:
        return
    with _reading() as c:
        rows = c.execute(select(settings.c.key, settings.c.value)
                         .where(settings.c.key.in_(list(missing)))).all()
    found = {r[0]: r[1] for r in rows}
    with _CLOCK:
        for k, ver in missing.items():
            if _VERS.get("setting:" + k, 0) == ver:      # 読んでいる間に書き込まれていなければ保存
                _CACHE[("_get_setting_raw", (k,), ())] = (now + 120, "setting:" + k, _pickle.dumps(found.get(k)))


def get_setting(key: str, default=None):
    raw = _get_setting_raw_big(key) if key in _BIG_SETTING_KEYS else _get_setting_raw(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


def get_setting_live(key: str, default=None):
    """キャッシュを使わず最新値を読む（進捗バーのポーリング用）。"""
    with _reading() as c:
        row = c.execute(select(settings.c.value).where(settings.c.key == key)).first()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return row[0]


def get_setting_digest(key: str):
    """設定の中身の指紋（値は転送しない）。大きな設定が変わったかだけを軽く調べる用。
    無ければ None。PostgreSQLはサーバー側でmd5を計算するので、通信は数十バイトで済む。"""
    eng = get_engine()
    with _reading() as c:
        if eng.dialect.name == "postgresql":
            row = c.execute(text("SELECT md5(value) FROM settings WHERE key = :k"),
                            {"k": key}).first()
            return None if row is None else row[0]
        row = c.execute(select(settings.c.value).where(settings.c.key == key)).first()
    return None if row is None else str(hash(row[0]))


def delete_setting(key: str) -> None:
    with get_engine().begin() as c:
        c.execute(delete(settings).where(settings.c.key == key))
    clear_cache("setting:" + key)


def list_setting_keys(prefix: str) -> list[str]:
    """prefix で始まる設定のキー一覧（値は読まない）。キャッシュは使わない。"""
    bs = chr(92)
    like = prefix.replace(bs, bs * 2).replace("%", bs + "%").replace("_", bs + "_") + "%"
    with _reading() as c:
        rows = c.execute(select(settings.c.key).where(settings.c.key.like(like, escape=bs))).all()
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# 請求書・領収書のPDFは、1件ずつ別の行に持つ
# ---------------------------------------------------------------------------
# 以前は全件のPDFを記録と一緒に1つの値へ入れていたため、1件の確定でも数MBを読み書きしていた。
# ・行の名前はPDFの中身の指紋。一度書いた行は上書きも削除もしない
#   （古い控えを持ったままの画面が記録を書き戻しても、PDFが消えることはない）。
# ・PDFを書き終えて読み返してから、記録を保存する（PDFの無い記録はできない）。
_SPLIT_PDF_KEYS = frozenset({"billing_pending", "billing_receipts"})
_DOC_PREFIX = "docpdf:"
_DOCS: dict = {}            # 行の名前 -> PDF(base64)。中身は変わらないので使い回す
_DOCS_MAX = 300


def doc_ref(b64: str) -> str:
    return _DOC_PREFIX + hashlib.sha256(b64.encode("ascii")).hexdigest()


def _remember_doc(ref: str, b64: str) -> None:
    with _CLOCK:
        while len(_DOCS) >= _DOCS_MAX:
            _DOCS.pop(next(iter(_DOCS)))
        _DOCS[ref] = b64


def _read_docs(refs: list) -> dict:
    with _reading() as c:
        rows = c.execute(select(settings.c.key, settings.c.value).where(settings.c.key.in_(refs))).all()
    return {r[0]: json.loads(r[1]) for r in rows}


def put_docs(b64s) -> None:
    """PDF(base64)をまとめて保存する。同じ中身が保存済みなら何もしない。"""
    docs = {doc_ref(b): b for b in b64s}
    if not docs:
        return
    with _reading() as c:
        have = {r[0] for r in c.execute(select(settings.c.key).where(settings.c.key.in_(list(docs)))).all()}
    new = [ref for ref in docs if ref not in have]
    if not new:
        return
    try:
        with get_engine().begin() as c:
            for ref in new:
                c.execute(insert(settings).values(key=ref, value=json.dumps(docs[ref])))
    except Exception:  # noqa: BLE001  同じPDFを別の場所が同時に書いた場合は、下の読み返しで確かめる
        pass
    back = _read_docs(new)
    if any(back.get(ref) != docs[ref] for ref in new):
        raise RuntimeError("PDFを保存できませんでした。記録は変更していません。もう一度お試しください。")
    for ref in new:
        _remember_doc(ref, docs[ref])


def get_docs(refs) -> dict:
    """保存したPDFをまとめて読む（画面に何件も出すときに、1回の問い合わせで済ませる）。"""
    out, missing = {}, []
    with _CLOCK:
        for ref in dict.fromkeys(refs):
            if ref in _DOCS:
                out[ref] = _DOCS[ref]
            else:
                missing.append(ref)
    if missing:
        for ref, b64 in _read_docs(missing).items():
            _remember_doc(ref, b64)
            out[ref] = b64
    return out


def get_doc(ref: str) -> str:
    got = get_docs([ref])
    if ref not in got:
        raise KeyError(f"保存されているはずのPDFが見つかりません: {ref}")
    return got[ref]


def _split_docs(records: dict) -> dict:
    """記録の中のPDFを別の行へ移した写しを返す（渡された辞書は変えない）。"""
    inline = [r["pdf_b64"] for r in records.values() if isinstance(r, dict) and r.get("pdf_b64")]
    if not inline:
        return records
    put_docs(inline)
    out = {}
    for k, r in records.items():
        if isinstance(r, dict) and r.get("pdf_b64"):
            slim = {x: y for x, y in r.items() if x != "pdf_b64"}
            slim["pdf_ref"] = doc_ref(r["pdf_b64"])
            out[k] = slim
        else:
            out[k] = r
    return out


def set_setting(key: str, value) -> None:
    if key in _SPLIT_PDF_KEYS and isinstance(value, dict):
        value = _split_docs(value)
    payload = json.dumps(value, ensure_ascii=False)
    with get_engine().begin() as c:
        exists = c.execute(select(settings.c.key).where(settings.c.key == key)).first()
        if exists:
            c.execute(update(settings).where(settings.c.key == key).values(value=payload))
        else:
            c.execute(insert(settings).values(key=key, value=payload))
    if key in _BIG_SETTING_KEYS:
        _prime_cache("_get_setting_raw_big", (key,), "setting:" + key, payload, 60)
    else:
        _prime_cache("_get_setting_raw", (key,), "setting:" + key, payload, 120)


def set_settings(values: dict) -> None:
    """小さな設定をまとめて1回で保存する（全部保存されるか、全部されないか）。"""
    if _BIG_SETTING_KEYS & set(values):
        raise ValueError("大きな設定は set_setting で1件ずつ保存してください")
    payload = {k: json.dumps(v, ensure_ascii=False) for k, v in values.items()}
    with get_engine().begin() as c:
        have = {r[0] for r in c.execute(select(settings.c.key).where(settings.c.key.in_(list(payload))))}
        for k, v in payload.items():
            if k in have:
                c.execute(update(settings).where(settings.c.key == k).values(value=v))
            else:
                c.execute(insert(settings).values(key=k, value=v))
    for k, v in payload.items():
        _prime_cache("_get_setting_raw", (k,), "setting:" + k, v, 120)


# ---------------------------------------------------------------------------
# 顧客 (customers)
# ---------------------------------------------------------------------------
_CUST_FIELDS = ("name", "kana", "tel", "zip", "address", "address2",
                "company", "honorific", "note", "addr_updated_at")


@_cacheable(ttl=120, tag="customers")
def list_customers():
    with _reading() as c:
        rows = c.execute(select(customers).order_by(customers.c.name)).mappings().all()
    return [dict(r) for r in rows]


def get_customer(cid: int):
    with _reading() as c:
        row = c.execute(select(customers).where(customers.c.id == cid)).mappings().first()
    return dict(row) if row else None


def find_customer(name: str, address: str):
    with _reading() as c:
        row = c.execute(
            select(customers).where(customers.c.name == name,
                                    customers.c.address == address)
        ).mappings().first()
    return dict(row) if row else None


def _match_key(s) -> str:
    """照合用に正規化（全角→半角・空白除去・小文字化）。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    return s.replace(" ", "").replace("　", "").lower()


def _tel_digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def _match_customer_id(conn, name: str, tel: str, address: str):
    """同一人物の既存顧客IDを探す。

    氏名一致を前提に、電話番号の一致を最優先、無ければ住所一致で判定する。
    こうすることで引っ越し（住所変更）でも電話が同じなら同一人物として
    更新でき、別人を取り違えにくい。見つからなければ None。
    """
    name_n = _match_key(name)
    if not name_n:
        return None
    tel_d = _tel_digits(tel)
    addr_n = _match_key(address)
    rows = conn.execute(
        select(customers.c.id, customers.c.name, customers.c.tel, customers.c.address)
    ).mappings().all()
    by_addr = None
    for r in rows:
        if _match_key(r["name"]) != name_n:
            continue
        if tel_d and _tel_digits(r["tel"]) == tel_d:
            return r["id"]                 # 氏名＋電話一致＝最も確実
        if addr_n and _match_key(r["address"]) == addr_n:
            by_addr = r["id"]              # 氏名＋住所一致（電話一致が無いときに採用）
    return by_addr


def upsert_customer(data: dict) -> int:
    """顧客を登録または更新する。

    同一人物（氏名＋電話／氏名＋住所）が居れば、その既存レコードを最新情報で
    更新する。住所変更でも重複を作らない。なお、空の新値で既存の値（フリガナ・
    会社名など、取込元が持たない項目）を消さないよう、空欄は既存値を保持する。
    """
    with get_engine().begin() as c:
        cid = _match_customer_id(c, data.get("name", ""),
                                 data.get("tel", ""), data.get("address", ""))
        if cid:
            existing = c.execute(
                select(customers).where(customers.c.id == cid)
            ).mappings().first()
            vals = {f: (data.get(f) or existing[f]) for f in _CUST_FIELDS}
            c.execute(update(customers).where(customers.c.id == cid).values(**vals))
            clear_cache("customers", "orders")
            return cid
        vals = {f: data.get(f, "") for f in _CUST_FIELDS}
        vals["created_at"] = datetime.now().isoformat()
        res = c.execute(insert(customers).values(**vals))
        clear_cache("customers", "orders")
        return res.inserted_primary_key[0]


def update_customer(cid: int, data: dict) -> None:
    """idを指定して顧客情報を直接更新（住所変更でも別人扱いにならない）。"""
    vals = {f: data[f] for f in _CUST_FIELDS if f in data}
    if not vals:
        return
    with get_engine().begin() as c:
        c.execute(update(customers).where(customers.c.id == cid).values(**vals))
    clear_cache("customers", "orders")


def delete_customer(cid: int) -> None:
    with get_engine().begin() as c:
        c.execute(delete(customers).where(customers.c.id == cid))
        c.execute(update(contacts).where(contacts.c.customer_id == cid).values(customer_id=None))
    clear_cache("customers", "orders", "contacts")


# ---------------------------------------------------------------------------
# 商品 (products)
# ---------------------------------------------------------------------------
_PROD_FIELDS = ("name", "category", "weight_kg", "needs_milling",
                "yamato_name", "sort_order", "active", "price", "ship_type")


@_cacheable(ttl=120, tag="products")
def list_products(active_only: bool = True):
    q = select(products)
    if active_only:
        q = q.where(products.c.active == 1)
    q = q.order_by(products.c.sort_order, products.c.id)
    with _reading() as c:
        rows = c.execute(q).mappings().all()
    return [dict(r) for r in rows]


def get_product(pid: int):
    with _reading() as c:
        row = c.execute(select(products).where(products.c.id == pid)).mappings().first()
    return dict(row) if row else None


def upsert_product(data: dict) -> int:
    with get_engine().begin() as c:
        existing = c.execute(
            select(products.c.id).where(products.c.name == data["name"])
        ).first()
        vals = {f: data.get(f) for f in _PROD_FIELDS}
        if vals["ship_type"] is None:
            vals["ship_type"] = ""
        if existing:
            if "ship_type" not in data:      # 呼び出し側が指定しないとき、既存の発送方法を消さない
                vals.pop("ship_type")
            c.execute(update(products).where(products.c.id == existing[0]).values(**vals))
            clear_cache("products", "orders")
            return existing[0]
        res = c.execute(insert(products).values(**vals))
        clear_cache("products", "orders")
        return res.inserted_primary_key[0]


# ---------------------------------------------------------------------------
# 注文 (orders)
# ---------------------------------------------------------------------------
_ORDER_FIELDS = ("customer_id", "product_id", "qty", "channel", "order_date",
                 "ship_date", "delivery_date", "delivery_time",
                 "milling_kg_override", "note", "status", "external_id",
                 "dispatch_ref", "tracking_no", "handover", "ship_type")


def add_order(data: dict) -> int:
    vals = {f: data.get(f) for f in _ORDER_FIELDS}
    vals["created_at"] = datetime.now().isoformat()
    with get_engine().begin() as c:
        res = c.execute(insert(orders).values(**vals))
        clear_cache("orders")
        return res.inserted_primary_key[0]


def order_exists(external_id: str) -> bool:
    if not external_id:
        return False
    if any(o.get("external_id") == external_id for o in list_cancelled_orders()):
        return True          # 取り消した注文は、BASE等から取り直さない
    with _reading() as c:
        row = c.execute(
            select(orders.c.id).where(orders.c.external_id == external_id)
        ).first()
    return row is not None


def order_exists_prefix(prefix: str) -> bool:
    """external_id が prefix で始まる注文があるか（BASEの注文単位の取込済み判定）。"""
    if not prefix:
        return False
    if any((o.get("external_id") or "").startswith(prefix) for o in list_cancelled_orders()):
        return True
    with _reading() as c:
        row = c.execute(
            select(orders.c.id).where(orders.c.external_id.like(f"{prefix}%"))
        ).first()
    return row is not None


_ORDER_JOIN_SQL = """
    SELECT o.*, c.name AS customer_name, c.tel, c.zip, c.address,
           c.address2, c.company, c.honorific, c.kana,
           p.name AS product_name, p.category, p.weight_kg,
           p.needs_milling, p.yamato_name, p.price,
           p.ship_type AS product_ship_type
    FROM orders o
    JOIN customers c ON c.id = o.customer_id
    JOIN products  p ON p.id = o.product_id
    {where}
    ORDER BY o.created_at DESC
"""


@_cacheable(ttl=45, tag="orders")
def list_orders(status: str | None = None):
    where = "WHERE o.status = :status" if status else ""
    sql = text(_ORDER_JOIN_SQL.format(where=where))
    params = {"status": status} if status else {}
    with _reading() as c:
        rows = c.execute(sql, params).mappings().all()
    return [dict(r) for r in rows]


def update_order_status(order_ids: list[int], status: str) -> None:
    if not order_ids:
        return
    with get_engine().begin() as c:
        c.execute(update(orders).where(orders.c.id.in_(order_ids)).values(status=status))
    clear_cache("orders")


def update_order(order_id: int, data: dict) -> None:
    allowed = ("qty", "ship_date", "delivery_date", "delivery_time",
               "milling_kg_override", "note", "status", "tracking_no", "handover",
               "ship_type")
    vals = {f: data[f] for f in data if f in allowed}
    if not vals:
        return
    with get_engine().begin() as c:
        c.execute(update(orders).where(orders.c.id == order_id).values(**vals))
    clear_cache("orders")


# 取り消した注文は orders から外し、控えを settings に残す。
# 一覧・集計（売上・在庫・精米量）には出ず、「戻す」で元に戻せる。
CANCELLED_KEY = "cancelled_orders"


def list_cancelled_orders() -> list[dict]:
    """取り消した注文の控え（新しい順）。取込の判定にも使うので、キャッシュは使わない。"""
    return get_setting_live(CANCELLED_KEY) or []


def _cancelled_locked(c) -> tuple[bool, list[dict]]:
    row = c.execute(select(settings.c.value).where(settings.c.key == CANCELLED_KEY)
                    .with_for_update()).first()
    return row is not None, (json.loads(row[0]) if row else [])


def _write_cancelled(c, exists: bool, items: list[dict]) -> None:
    payload = json.dumps(items, ensure_ascii=False)
    if exists:
        c.execute(update(settings).where(settings.c.key == CANCELLED_KEY).values(value=payload))
    else:
        c.execute(insert(settings).values(key=CANCELLED_KEY, value=payload))


def cancel_order(order_id: int) -> None:
    """注文を取り消す。控えの保存と削除は同じトランザクション（片方だけにならない）。"""
    sql = text(_ORDER_JOIN_SQL.format(where="WHERE o.id = :id"))
    with get_engine().begin() as c:
        joined = c.execute(sql, {"id": order_id}).mappings().first()
        row = c.execute(select(orders).where(orders.c.id == order_id)).mappings().first()
        if row is None:
            return
        entry = dict(row)
        entry["customer_name"] = joined["customer_name"] if joined else ""
        entry["product_name"] = joined["product_name"] if joined else ""
        entry["cancelled_at"] = datetime.now(ZoneInfo("Asia/Tokyo")).isoformat(timespec="microseconds")
        exists, items = _cancelled_locked(c)
        _write_cancelled(c, exists, [entry] + items)
        c.execute(delete(orders).where(orders.c.id == order_id))
    clear_cache("orders", "setting:" + CANCELLED_KEY)


def restore_order(cancelled_at: str) -> str:
    """取り消した注文を元に戻す。戻せないときは理由を返す（戻せたら空文字）。"""
    with get_engine().begin() as c:
        exists, items = _cancelled_locked(c)
        entry = next((x for x in items if x.get("cancelled_at") == cancelled_at), None)
        if entry is None:
            return "この注文は、すでに戻されています。"
        if not c.execute(select(customers.c.id).where(customers.c.id == entry["customer_id"])).first():
            return "お客様の登録が削除されているため、戻せません。"
        if not c.execute(select(products.c.id).where(products.c.id == entry["product_id"])).first():
            return "商品の登録が削除されているため、戻せません。"
        vals = {col.name: entry.get(col.name) for col in orders.columns if col.name != "id"}
        c.execute(insert(orders).values(**vals))
        _write_cancelled(c, exists, [x for x in items if x is not entry])
    clear_cache("orders", "setting:" + CANCELLED_KEY)
    return ""


# ---------------------------------------------------------------------------
# 帳簿の手入力 (ledger_entries)
# ---------------------------------------------------------------------------
_LEDGER_FIELDS = ("entry_date", "kind", "rice_type", "form",
                  "qty_kg", "qty_out_kg", "counterparty", "note",
                  "location", "variety", "to_location")


@_cacheable(ttl=45, tag="ledger")
def list_ledger_entries():
    with _reading() as c:
        rows = c.execute(
            select(ledger_entries).order_by(ledger_entries.c.entry_date,
                                            ledger_entries.c.id)
        ).mappings().all()
    return [dict(r) for r in rows]


def add_ledger_entry(data: dict) -> int:
    vals = {f: data.get(f) for f in _LEDGER_FIELDS}
    for f in ("location", "variety", "to_location"):
        vals[f] = vals[f] or ""
    vals["created_at"] = datetime.now().isoformat()
    with get_engine().begin() as c:
        res = c.execute(insert(ledger_entries).values(**vals))
    clear_cache("ledger")
    return res.inserted_primary_key[0]


def update_ledger_entry(entry_id: int, data: dict) -> None:
    vals = {f: data[f] for f in _LEDGER_FIELDS if f in data}
    if not vals:
        return
    with get_engine().begin() as c:
        c.execute(update(ledger_entries)
                  .where(ledger_entries.c.id == entry_id).values(**vals))
    clear_cache("ledger")


def delete_ledger_entry(entry_id: int) -> None:
    with get_engine().begin() as c:
        c.execute(delete(ledger_entries).where(ledger_entries.c.id == entry_id))
    clear_cache("ledger")


# ---------------------------------------------------------------------------
# CSV出力ジョブ (export_jobs)
# ---------------------------------------------------------------------------
def enqueue_export(filename: str, content_b64: str) -> int:
    with get_engine().begin() as c:
        res = c.execute(insert(export_jobs).values(
            filename=filename, content_b64=content_b64,
            status="pending", created_at=datetime.now().isoformat(),
        ))
        return res.inserted_primary_key[0]


def list_export_jobs(status: str | None = None):
    q = select(export_jobs)
    if status:
        q = q.where(export_jobs.c.status == status)
    q = q.order_by(export_jobs.c.id.desc())
    with _reading() as c:
        return c.execute(q).mappings().all()


def mark_export_done(job_id: int, path: str) -> None:
    with get_engine().begin() as c:
        c.execute(update(export_jobs).where(export_jobs.c.id == job_id).values(
            status="done", written_at=datetime.now().isoformat(), written_path=path,
        ))


# ---------------------------------------------------------------------------
# 全データ初期化
# ---------------------------------------------------------------------------
def reset_all() -> None:
    """注文・顧客・商品・設定を消去する。

    ledger_entries（食糧法第48条の帳簿）は**意図的に残す**。帳簿は3年間の
    保存義務があり、消すと過料の対象になり得るため、初期化では触らない。
    """
    with get_engine().begin() as c:
        for t in (orders, customers, products, settings, export_jobs):
            c.execute(delete(t))
        c.execute(update(contacts).values(customer_id=None))      # 名刺は残し、消えた顧客との結びつきだけ外す
    clear_cache()
