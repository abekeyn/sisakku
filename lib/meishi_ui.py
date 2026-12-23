# -*- coding: utf-8 -*-
"""名刺の画面（Streamlit）。データの読み書きは lib/meishi.py にある。

切り替え
- 一覧 … 検索・タグでの絞り込み。1人を開くと、連絡先・名刺・結びついた顧客の注文
- 取り込み … 撮影、または写真をまとめて選ぶ。選んだ写真は1枚ずつ下書きとして保存する
- 確認 … 写真と読み取り結果を並べて直し、「保存して次へ」
- 管理 … 読み取りの回数と成績、書き出し、ゴミ箱
"""
from __future__ import annotations

import html
import re
import time
from datetime import date, datetime
from urllib.parse import quote

import streamlit as st
import streamlit.components.v1 as components
from streamlit.errors import StreamlitAPIException

from . import billing, db, meishi, meishi_read, meishi_store, ui

TABS = ["一覧", "取り込み", "確認", "管理"]
PAGE = 30
ZIP_PART = 60          # 1つのZIPに入れる画像の数（Cloud Runが1回に送れる大きさに収める）
_e = html.escape

_CSS = """
<style>
[class*="st-key-mkchk_"] input, [class*="st-key-mkchk_"] textarea {
    background:rgba(233,176,60,.24) !important; box-shadow:inset 3px 0 0 #E9B03C; }
[class*="st-key-mkchk_"] [data-testid="stWidgetLabel"] p { color:#F3C766 !important; }
[class*="st-key-mk_files"] [data-testid="stFileUploaderDropzone"] button p { font-size:0; }
[class*="st-key-mk_files"] [data-testid="stFileUploaderDropzone"] button p::after { content:"撮る・写真を選ぶ"; font-size:1rem; }
[class*="st-key-mk_files"] [data-testid="stFileUploaderDropzoneInstructions"] { display:none; }
.mk-act { display:flex; flex-wrap:wrap; gap:8px; margin:.3rem 0 .8rem; }
.mk-act a { flex:1 1 auto; min-width:min(150px, 46%); min-height:2.8rem; display:flex; align-items:center; justify-content:center; gap:.4em;
            border:1px solid rgba(201,162,75,.5); background:rgba(255,255,255,.04); padding:.4rem .7rem;
            font-weight:700; text-decoration:none !important; overflow-wrap:anywhere; }
.mk-act a:hover { background:rgba(201,162,75,.18); }
.mk-tag { display:inline-block; margin:4px 6px 0 0; padding:1px 9px; font-size:.8rem; font-weight:700;
          border:1px solid rgba(201,162,75,.45); color:#E9D18C; }
.mk-dl { display:grid; grid-template-columns:6.5rem 1fr; gap:4px 10px; margin:.2rem 0; }
.mk-dl b { color:rgba(242,237,224,.62); font-weight:600; font-size:.9rem; }
.mk-dl span { overflow-wrap:anywhere; white-space:pre-wrap; }
</style>
"""


@st.cache_data(show_spinner=False, max_entries=40, ttl=900)
def _photo(path: str) -> bytes | None:
    return meishi_store.get(path)


def _show_photo(path: str, caption: str = "") -> None:
    try:
        data = _photo(path)
    except meishi_store.StoreError as e:
        st.warning(str(e))
        return
    if data is None:
        st.warning("写真が見つかりません。")
    else:
        st.image(data, caption=caption or None, width="stretch")


def _again() -> None:
    """この画面だけを描き直す。画面全体を描いている途中だったときは、全体を描き直す。"""
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def _go(tab: str) -> None:
    st.session_state["mk_tab"] = tab
    st.session_state.pop("mk_open", None)


def _open(contact_id: int | None) -> None:
    if contact_id is None:
        st.session_state.pop("mk_open", None)
    else:
        st.session_state["mk_open"] = contact_id


def _who(r: dict) -> str:
    return r["name"] or r["company"] or "（名前なし）"


@st.fragment
def render() -> None:
    st.markdown(_CSS, unsafe_allow_html=True)
    if st.session_state.get("mk_open"):
        _detail(st.session_state["mk_open"])
        return
    n = len(meishi.drafts())
    if "mk_next_tab" in st.session_state:
        st.session_state["mk_tab"] = st.session_state.pop("mk_next_tab")
    # 毎回入れ直すのは、件数で表示名が変わったり同じボタンをもう一度押したりすると、選択が外れるため（注文の画面と同じ）
    tab = st.session_state["mk_tab"] = st.session_state.get("mk_tab") or st.session_state.get("mk_tab_last") or "一覧"
    st.session_state["mk_tab_last"] = tab
    with st.container(key="stepbar"):
        st.segmented_control("名刺の画面", TABS, key="mk_tab", label_visibility="collapsed",
                             format_func=lambda t: f"確認（{n}）" if t == "確認" and n else t)
    if tab == "取り込み":
        _take()
    elif tab == "確認":
        _review()
    elif tab == "管理":
        _manage()
    else:
        _list(n)


# ---------------------------------------------------------------------------
# 一覧
# ---------------------------------------------------------------------------
def _list(n_drafts: int) -> None:
    rows = meishi.list_contacts()
    c1, c2 = st.columns([3, 1.2])
    q = c1.text_input("検索", placeholder="🔍 会社名・氏名・電話・場所・メモで検索", key="mk_q", label_visibility="collapsed")
    if c2.button("＋ 写真なしで追加", use_container_width=True):
        _dlg_edit(None)
    if n_drafts:
        st.button(f"確認していない名刺が {n_drafts} 枚あります →", key="mk_todo", use_container_width=True,
                  on_click=_go, args=("確認",))
    c3, c4 = st.columns([3, 1.2])
    used = {t for r in rows for t in meishi.tags_of(r["tags"])}
    tags = c3.multiselect("タグ", [t for t in meishi.all_tags(rows) if t in used], key="mk_tags",
                          placeholder="タグで絞り込む", label_visibility="collapsed")
    order = c4.selectbox("並び順", ["新しい順", "交換日が古い順", "会社名の順", "氏名の順"], key="mk_order",
                         label_visibility="collapsed")
    hits = meishi.search(rows, q, tags)
    met = {k["contact_id"]: k for k in meishi.list_cards() if k["is_current"]}
    if order == "新しい順":
        hits = sorted(hits, key=lambda r: r["updated_at"] or "", reverse=True)
    elif order == "交換日が古い順":
        hits = sorted(hits, key=lambda r: (met.get(r["id"]) or {}).get("exchanged_on") or "9999")
    elif order == "会社名の順":
        hits = sorted(hits, key=lambda r: (not r["company"], r["company"] or "", r["kana"] or r["name"] or ""))
    elif order == "氏名の順":
        hits = sorted(hits, key=lambda r: (not (r["kana"] or r["name"]), r["kana"] or r["name"] or ""))
    if not rows:
        st.info("まだ名刺がありません。「取り込み」から写真を選んでください。")
        return
    st.caption(f"{len(hits)} 人")
    sig = f"{q}|{tags}|{order}"
    if st.session_state.get("mk_sig") != sig:
        st.session_state.update(mk_sig=sig, mk_n=PAGE)
    shown = st.session_state.get("mk_n", PAGE)
    for r in hits[:shown]:
        k1, k2 = st.columns([6, 1])
        post = "　".join(x for x in (r["department"], r["title"]) if x)
        tels = "　".join(f'☎ <a href="tel:{_digits(t)}">{_e(t)}</a>' for t in (r["mobile"], r["tel"]) if t)
        k = met.get(r["id"]) or {}
        when = "　".join(x for x in ((k.get("exchanged_on") or "").replace("-", "/"), k.get("place") or "") if x)
        tag_html = "".join(f'<span class="mk-tag">{_e(t)}</span>' for t in meishi.tags_of(r["tags"]))
        k1.markdown(
            f'<div class="o-card"><span class="o-name">{_e(_who(r))}</span>　<span class="o-meta">{_e(post)}</span>'
            + (f'<div class="o-line">{_e(r["company"])}</div>' if r["company"] and r["name"] else "")
            + (f'<div class="o-meta">{tels}</div>' if tels else "")
            + (f'<div class="o-meta">交換 {_e(when)}</div>' if when else "") + tag_html + "</div>",
            unsafe_allow_html=True)
        k2.button("開く", key=f'mk_o{r["id"]}', use_container_width=True, on_click=_open, args=(r["id"],))
    if len(hits) > shown:
        st.button(f"もっと見る（残り {len(hits) - shown} 人）", key="mk_more", use_container_width=True,
                  on_click=lambda: st.session_state.update(mk_n=shown + PAGE))


def _digits(s: str) -> str:
    return re.sub(r"[^\d+]", "", s or "")


# ---------------------------------------------------------------------------
# 1人の詳細
# ---------------------------------------------------------------------------
def _detail(contact_id: int) -> None:
    r = meishi.get_contact(contact_id)
    st.button("← 一覧へ戻る", key="mk_back", on_click=_open, args=(None,))
    if not r or r["deleted_at"]:
        st.info("この人は一覧にありません。")
        return
    ui.section(_e(_who(r)) + (f'　<span class="o-meta">{_e(r["kana"])}</span>' if r["kana"] else ""),
               _e("　".join(x for x in (r["company"] if r["name"] else "", r["department"], r["title"]) if x)))
    acts = []
    if r["mobile"]:
        acts.append(f'<a href="tel:{_digits(r["mobile"])}">📱 {_e(r["mobile"])}</a>')
    if r["tel"]:
        acts.append(f'<a href="tel:{_digits(r["tel"])}">☎ {_e(r["tel"])}</a>')
    if r["email"]:
        acts.append(f'<a href="mailto:{quote(r["email"], safe="@")}">✉ {_e(r["email"])}</a>')
    if r["address"]:
        acts.append(f'<a href="https://www.google.com/maps/search/?api=1&query={quote(r["address"])}" target="_blank" '
                    'rel="noopener noreferrer">📍 地図</a>')
    if r["url"]:
        url = r["url"] if re.match(r"https?://", r["url"], re.I) else "https://" + r["url"]
        acts.append(f'<a href="{_e(url, quote=True)}" target="_blank" rel="noopener noreferrer">🌐 ホームページ</a>')
    if acts:
        st.markdown(f'<div class="mk-act">{"".join(acts)}</div>', unsafe_allow_html=True)

    customers = {c["id"]: c for c in db.list_customers()}
    cust = customers.get(r["customer_id"])
    items = [("住所", " ".join(x for x in (f'〒{r["zip"]}' if r["zip"] else "", r["address"]) if x)),
             ("タグ", "、".join(meishi.tags_of(r["tags"]))), ("メモ", r["note"]),
             ("顧客", f'{cust["name"]} 様' if cust else "（結びつけていません）")]
    st.markdown('<div class="mk-dl">' + "".join(f"<b>{a}</b><span>{_e(b)}</span>" for a, b in items if b) + "</div>",
                unsafe_allow_html=True)
    b1, b2 = st.columns(2)
    if b1.button("✎ 編集・顧客との結びつけ", key="mk_edit", use_container_width=True):
        _dlg_edit(r)
    if b2.button("🗑 ゴミ箱へ", key="mk_del", use_container_width=True,
                 help=f"{meishi.TRASH_DAYS}日間は「管理」から元に戻せます。そのあと写真も含めて完全に消えます"):
        meishi.to_trash(contact_id)
        _open(None)
        st.toast("ゴミ箱に入れました。「管理」から戻せます", icon="🗑")
        _again()

    for other, why in meishi.duplicates(r, exclude=contact_id):
        with st.container(border=True):
            st.markdown(f'同じ人かもしれません：**{_md(_who(other))}**　{_md(other["company"])}（{why}）')
            if st.checkbox("この人と1つにまとめる（元に戻せません）", key=f'mk_mc{other["id"]}'):
                st.caption("いま開いている人の内容を残し、空いている項目だけを相手の内容で埋めます。名刺は両方とも残ります。")
                if st.button("まとめる", key=f'mk_mg{other["id"]}', type="primary"):
                    _try(lambda: meishi.merge(contact_id, other["id"]), "1人にまとめました")

    if cust:
        ui.section("この顧客の注文")
        orders = [o for o in db.list_orders() if o["customer_id"] == cust["id"]]
        orders.sort(key=lambda o: (o["order_date"] or "", o["id"]), reverse=True)
        if not orders:
            st.caption("注文の記録はありません。")
        else:
            st.caption(f"全部で {len(orders)} 件。新しい {min(len(orders), 10)} 件を出しています。")
            for o in orders[:10]:
                st.markdown(f'<div class="o-card">{ui.status_chip(o)}　{_e(o["product_name"])} × {o["qty"] or 1}'
                            f'<span class="o-meta">　注文日 {_e(o["order_date"] or "-")}</span></div>', unsafe_allow_html=True)

        shop = {c["id"] for c in billing.get_clients() if c.get("customer_id") == cust["id"]}
        bills = sorted((p for p in billing.get_pendings().values() if p.get("client_id") in shop),
                       key=lambda p: (p.get("issue_date") or "", p.get("doc_number") or 0), reverse=True) if shop else []
        if bills:
            ui.section("この顧客への請求書")
            st.caption(f"全部で {len(bills)} 件。新しい {min(len(bills), 5)} 件を出しています。")
            for p in bills[:5]:
                state = "確定済み" if p.get("status") == "sent" else "未確定"
                st.markdown(f'<div class="o-card">{_e((p.get("issue_date") or "").replace("-", "/"))}　'
                            f'¥{int(p.get("amount") or 0):,}<span class="o-meta">　{state}</span></div>', unsafe_allow_html=True)

    cards = meishi.cards_of(contact_id)
    if cards:
        ui.section("名刺")
    for i, k in enumerate(cards):
        head = "いまの名刺" if k["is_current"] else "過去の名刺"
        info = "　".join(x for x in ((k["exchanged_on"] or "").replace("-", "/"), k["place"] or "") if x)
        # 写真は通信量がかかるので、いまの名刺だけ最初から出し、過去の名刺は選んだときに読む
        if i and not st.toggle(f"{head}　{info}", key=f'mk_ph{k["id"]}'):
            continue
        if not i:
            st.caption(f"{head}　{info}")
        p1, p2 = st.columns(2)
        with p1:
            _show_photo(k["front_path"])
        if k["back_path"]:
            with p2:
                _show_photo(k["back_path"], "裏")


def _md(s: str) -> str:
    """太字などの記号として読まれないようにする。"""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~$:])", r"\\\1", s or "")


def _try(fn, ok: str) -> None:
    try:
        fn()
    except (ValueError, meishi_store.StoreError, meishi_read.ReadError) as e:
        st.error(str(e))
        return
    st.toast(ok, icon="✅")
    _again()


# ---------------------------------------------------------------------------
# 項目の入力欄（確認と編集で共通）
# ---------------------------------------------------------------------------
def _fields(values: dict, checks, key: str) -> dict:
    out = {}

    def box(col, f):
        warn = f in checks
        with col.container(key=f"{'mkchk' if warn else 'mkf'}_{f}_{key}"):
            out[f] = st.text_input(meishi.LABELS[f] + ("　⚠ 確認してください" if warn else ""), values.get(f) or "",
                                   key=f"mk_{f}_{key}")

    for pair in (("name", "kana"), ("company", "department"), ("title", "mobile"), ("tel", "email"), ("zip", "url")):
        for col, f in zip(st.columns(2), pair):
            box(col, f)
    box(st.container(), "address")
    return out


def _customer_box(values: dict, current: int | None, key: str) -> int | None:
    customers = db.list_customers()
    by_id = {c["id"]: c for c in customers}
    found = meishi.customer_matches(values, customers)
    why = {c["id"]: w for c, w in found}
    ids = [0] + list(why) + [c["id"] for c in customers if c["id"] not in why]
    if current in by_id:
        start = current
    else:
        start = next((c["id"] for c, w in found if w in ("電話番号が同じ", "会社名が同じ")), 0)

    def label(i):
        if not i:
            return "（結びつけない）"
        c = by_id[i]
        return f'{c["name"]} 様　{(c["address"] or "")[:14]}' + (f"　← {why[i]}" if i in why else "")

    # 会社名や電話を直すと候補も変わるので、最初の選択が変わるときは選択欄を作り直す
    got = st.selectbox("結びつける顧客", ids, index=ids.index(start), format_func=label, key=f"mk_cust_{key}_{start}",
                       help="結びつけると、この名刺からお客様の注文を見られます。顧客の住所や電話は書き換えません。")
    return got or None


def _tags_box(options_from: list, default: list, key: str):
    opts = list(dict.fromkeys(meishi.all_tags(options_from) + default))
    return st.multiselect("タグ", opts, default=default, key=key, accept_new_options=True,
                          placeholder="選ぶか、新しいタグを入力")


@st.dialog("名刺の内容", width="large")
def _dlg_edit(r: dict | None) -> None:
    key = f'e{r["id"]}' if r else "new"
    v = _fields(r or {}, (), key)
    tags = _tags_box(meishi.list_contacts(), meishi.tags_of(r["tags"]) if r else [], f"mk_etag_{key}")
    note = st.text_area("メモ", (r or {}).get("note") or "", key=f"mk_enote_{key}", height=90)
    if r and not r["customer_id"]:
        st.caption("候補があるときは、最初から選んであります。違うときは「結びつけない」にしてください。")
    cust = _customer_box(v, (r or {}).get("customer_id"), key)
    if not r:
        for other, why in meishi.duplicates(v)[:3]:
            st.warning(f"もう登録されているかもしれません：{_who(other)}　{other['company']}（{why}）")
    if st.button("保存", type="primary", use_container_width=True, key=f"mk_esave_{key}"):
        try:
            meishi.save_contact(r["id"] if r else None, v, customer_id=cust, tags=tags, note=note)
        except ValueError as e:
            st.error(str(e))
            return
        st.rerun()


# ---------------------------------------------------------------------------
# 取り込み
# ---------------------------------------------------------------------------
def _read_many(ids: list[int]) -> None:
    """下書きを順番に読み取る。上限や設定の問題なら、残りは送らずに止める。"""
    bar = st.progress(0.0, "文字を読み取っています…")
    bad, last = 0, ""
    for i, cid in enumerate(ids):
        bar.progress(i / len(ids), f"文字を読み取っています…（{i + 1} / {len(ids)}枚）")
        err = meishi.read_card(cid)
        if err:
            bad, last = bad + 1, err
            if "上限" in err or "使えな" in err:
                bad += len(ids) - i - 1
                break
    bar.empty()
    if bad:
        st.session_state["mk_msg"] = ("warning", f"{bad}枚は読み取れませんでした。写真は保存してあります。{last}")


def _message() -> None:
    kind, text = st.session_state.pop("mk_msg", (None, ""))
    if kind:
        getattr(st, kind)(text)


def _take() -> None:
    if not meishi_store.configured():
        st.info("ここでは名刺の写真を保存できません（画像の置き場がまだ設定されていません）。")
        return
    ver = st.session_state.setdefault("mk_up", 0)
    ui.section("写真を選ぶ", "スマホでは「カメラ」で撮るか、撮っておいた写真をまとめて選べます")
    two = st.radio("写真の並び", ["表だけ", "表・裏の順に撮った"], horizontal=True, key="mk_two",
                   help="混ざっているときは「表だけ」で取り込み、確認の画面で「1つ前の名刺の裏にする」を押してください") != "表だけ"
    files = st.file_uploader("名刺の写真", type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True, max_upload_size=25,
                             key=f"mk_files{ver}", label_visibility="collapsed")
    c1, c2 = st.columns(2)
    when = c1.selectbox("交換した日", ["今日", "日付を選ぶ", "分からない"], key=f"mk_when{ver}")
    day = datetime.now(meishi.JST).date() if when == "今日" else None
    if when == "日付を選ぶ":
        day = c1.date_input("日付", value=None, format="YYYY/MM/DD", key=f"mk_day{ver}", label_visibility="collapsed")
    place = c2.text_input("会った場所", key=f"mk_place{ver}", placeholder="例：○○商談会")
    tags = _tags_box(meishi.list_contacts(), [], f"mk_ttag{ver}")
    note = st.text_input("メモ", key=f"mk_note{ver}", placeholder="例：新米の見積もりを希望")
    st.caption("ここで入れた内容は、選んだ写真の全部に付きます。1枚ずつ、あとから直せます。")
    if files and two and len(files) % 2:
        st.warning(f"写真が {len(files)} 枚で、表と裏の組になりません。1枚足りないか、多くなっています。")
    pairs = [(files[i], files[i + 1]) for i in range(0, len(files) - 1, 2)] if two else [(f, None) for f in files or []]
    ready = bool(files) and not (two and len(files) % 2)
    left = meishi_read.MONTHLY_LIMIT - meishi_read.used_this_month()
    if st.button(f"取り込む（名刺 {len(pairs)} 枚）" if ready else "取り込む", type="primary", use_container_width=True,
                 disabled=not ready, key="mk_go"):
        bar = st.progress(0.0, "写真を保存しています…")
        ids, same, errs = [], 0, []
        for i, (a, b) in enumerate(pairs):
            bar.progress(i / len(pairs), f"写真を保存しています…（{i + 1} / {len(pairs)}枚）")
            try:
                cid = meishi.add_draft(a.getvalue(), b.getvalue() if b else None, day.isoformat() if day else "",
                                       place, tags, note)
            except meishi_store.StoreError as e:
                errs.append(f"{a.name}：{e}")
                continue
            if cid:
                ids.append(cid)
            else:
                same += 1
        bar.empty()
        if ids and meishi_read.available():
            _read_many(ids)
        done = f"{len(ids)}枚を取り込みました。" + (f"{same}枚は前に取り込んだ写真と同じなので、とばしました。" if same else "")
        kind, text = st.session_state.pop("mk_msg", ("success", ""))
        if errs:
            kind, text = "error", text + "保存できなかった写真：" + "、".join(errs)
        elif not ids:
            kind = "info"
        st.session_state.update(mk_up=ver + 1, mk_msg=(kind, done + text))
        if ids:
            st.session_state.update(mk_next_tab="確認", mk_first=ids)      # いま撮ったものから確認する
        _again()
    st.caption(f"自動読み取りは、今月あと {max(left, 0)} 画像です（表と裏で2画像）。" if meishi_read.available()
               else "ここでは自動読み取りを使えないので、写真を見ながら手で入力します。")
    _message()


# ---------------------------------------------------------------------------
# 確認
# ---------------------------------------------------------------------------
def _review() -> None:
    _message()
    _to_top()
    rows = meishi.drafts()
    if not rows:
        st.info("確認する名刺はありません。")
        c1, c2 = st.columns(2)
        c1.button("一覧を見る", use_container_width=True, on_click=_go, args=("一覧",))
        c2.button("続けて取り込む", use_container_width=True, on_click=_go, args=("取り込み",))
        return
    unread = [r["id"] for r in rows if not r["was_read"] and not r["read_error"]]
    if unread and meishi_read.available():
        if st.button(f"まだ読み取っていない写真を読み取る（{len(unread)}枚）", use_container_width=True, key="mk_readall"):
            _read_many(unread)
            _again()
    later = [i for i in st.session_state.get("mk_later", []) if any(r["id"] == i for r in rows)]
    first = st.session_state.get("mk_first", [])
    todo = sorted((r for r in rows if r["id"] not in later), key=lambda r: r["id"] not in first)
    if not todo:
        later, todo = [], rows
    st.session_state["mk_later"] = later
    card = meishi.get_card(todo[0]["id"])
    if not card or card["status"] != "draft":           # 別の端末で先に保存された
        db.clear_cache("cards")
        _again()
    cid = card["id"]
    values, checks = meishi.read_result(card)
    key = f'{cid}_{st.session_state.get(f"mk_ver{cid}", 0)}'
    t0 = st.session_state.setdefault(f"mk_t0_{cid}", time.time())
    ui.section(f"残り {len(rows)} 枚", "色の付いた項目は、読み取りに自信がありません。写真と見くらべてください" if card["read_json"]
               else "写真を見ながら入力してください")
    if card["read_error"]:
        st.warning(card["read_error"])

    left, right = st.columns([1, 1.15], gap="large")
    with left:
        _show_photo(card["front_path"])
        if card["back_path"]:
            _show_photo(card["back_path"], "裏")
        with st.popover("写真の操作", use_container_width=True):
            _photo_menu(card, rows, key)
        if card["raw_text"]:
            with st.expander("読み取った全文"):
                st.text(card["raw_text"])
    with right:
        v = _fields(values, checks, key)
        c1, c2 = st.columns(2)
        day = c1.date_input("交換した日", value=_day(card["exchanged_on"]), format="YYYY/MM/DD", key=f"mk_rday_{key}")
        place = c2.text_input("会った場所", card["place"] or "", key=f"mk_rplace_{key}")
        tags = _tags_box(meishi.list_contacts(), meishi.tags_of(card["tags"]), f"mk_rtag_{key}")
        note = st.text_area("メモ", card["note"] or "", key=f"mk_rnote_{key}", height=80)

        same = meishi.duplicates(v)
        target = None
        if same:
            by_id = {r["id"]: (r, why) for r, why in same}

            def label(i):
                if not i:
                    return "別の人として、新しく登録する"
                r, why = by_id[i]
                return f'{_who(r)}（{r["company"] or "会社名なし"}）の新しい名刺にする　← {why}'
            target = st.radio("同じ人が、もう登録されているかもしれません", [*by_id, 0], index=None,
                              format_func=label, key=f'mk_same_{key}_{"-".join(map(str, by_id))}')
        old_cust = by_id[target][0]["customer_id"] if target else None
        cust = _customer_box(v, old_cust, f"{key}_{target or 0}")

        b1, b2 = st.columns([2, 1])
        if b1.button("保存して次へ", type="primary", use_container_width=True, key=f"mk_ok_{cid}"):
            if same and target is None:
                st.error("上の「同じ人かもしれない」の選択をしてください。")
            else:
                try:
                    meishi.confirm(cid, v, contact_id=target or None, customer_id=cust,
                                   exchanged_on=day.isoformat() if day else "", place=place, tags=tags, note=note,
                                   review_sec=min(int(time.time() - t0), 3600))
                except ValueError as e:
                    st.error(str(e))
                else:
                    st.toast(f'{v["name"] or v["company"]} さんを保存しました', icon="✅")
                    _forget(cid)
                    _again()
        if b2.button("あとで", use_container_width=True, key=f"mk_skip_{cid}", disabled=len(rows) < 2,
                     help="写真は残ります。ここで直した文字は残りません"):
            st.session_state.update(mk_later=later + [cid], mk_top=time.time())
            st.session_state.pop(f"mk_t0_{cid}", None)
            _again()


def _photo_menu(card: dict, rows: list[dict], key: str) -> None:
    cid = card["id"]

    def fresh():
        st.session_state[f"mk_ver{cid}"] = st.session_state.get(f"mk_ver{cid}", 0) + 1

    for which, label in (("front_path", "表"), ("back_path", "裏")):
        if card[which] and st.button(f"↻ {label}の写真を右へ回す", key=f"mk_rot_{which}_{key}", use_container_width=True):
            _try(lambda: meishi.rotate_photo(cid, which), "回しました")
    if meishi_read.available() and st.button("もう一度読み取る", key=f"mk_again_{key}", use_container_width=True,
                                             help="直した内容は、読み取った内容で置きかわります"):
        with st.spinner("読み取っています…"):
            err = meishi.read_card(cid)
        fresh()
        if err:
            st.session_state["mk_msg"] = ("warning", err)
        _again()
    before = [r for r in rows if r["id"] < cid and not r["back_path"]]
    if before and not card["back_path"]:
        if st.button("1つ前の名刺の裏にする", key=f"mk_join_{key}", use_container_width=True,
                     help="1つ前に取り込んだ、まだ確認していない名刺の裏の写真にします"):
            def join():
                front = before[-1]["id"]
                meishi.join_as_back(cid, front)
                st.session_state["mk_later"] = [i for i in st.session_state.get("mk_later", []) if i != front]
                st.session_state[f"mk_ver{front}"] = st.session_state.get(f"mk_ver{front}", 0) + 1
                if meishi_read.available():
                    meishi.read_card(front)
            _try(join, "表と裏をまとめました")
    if st.checkbox("この写真を捨てる", key=f"mk_dc_{key}"):
        if st.button("捨てる（元に戻せません）", key=f"mk_drop_{key}", type="primary", use_container_width=True):
            _try(lambda: (meishi.discard_draft(cid), _forget(cid)), "捨てました")


def _to_top() -> None:
    """次の名刺に進んだら、画面を一番上（写真）に戻す。番号を入れるのは、同じ中身だと2回目から動かないため。"""
    seq = st.session_state.pop("mk_top", None)
    if seq:
        components.html("<script>/* %f */ try { window.parent.document.querySelector('[data-testid=\"stMain\"]')"
                        ".scrollTo(0, 0); } catch (e) {}</script>" % seq, height=0)


def _forget(cid: int) -> None:
    st.session_state["mk_top"] = time.time()
    st.session_state.pop(f"mk_t0_{cid}", None)
    st.session_state.pop(f"mk_ver{cid}", None)


def _day(s: str) -> date | None:
    try:
        return date.fromisoformat(s or "")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 管理
# ---------------------------------------------------------------------------
def _manage() -> None:
    ui.section("自動読み取り")
    used, cap = meishi_read.used_this_month(), meishi_read.MONTHLY_LIMIT
    st.progress(min(used / cap, 1.0), f"今月 {used} / {cap} 画像（{cap}画像で自動的に止まるので、料金はかかりません）")
    rep = meishi.report()
    if rep:
        n = rep["n"]
        sec = f"、確認は1枚平均 {rep['sec']:.0f} 秒" if rep["sec"] else ""
        st.caption(f"これまでの {n} 枚のうち、電話とメールを直さずに済んだのは {rep['contact_ok']} 枚{sec}でした。")
        with st.expander("項目ごとの、直さずに済んだ枚数"):
            st.markdown("　".join(f"{meishi.LABELS[k]} {v}/{n}" for k, v in rep["by_field"].items()))

    ui.section("書き出し", "全部の名刺を、いつでも手元に出せます")
    people = meishi.list_contacts()
    st.download_button(f"↓ 全員分のCSV（{len(people)}人）", meishi.export_csv(db.list_customers()) if people else b"",
                       f"名刺_{datetime.now(meishi.JST):%Y%m%d}.csv", "text/csv", use_container_width=True, disabled=not people)
    paths = meishi.photo_paths()
    if paths and meishi_store.configured():
        parts = [paths[i:i + ZIP_PART] for i in range(0, len(paths), ZIP_PART)]
        c1, c2 = st.columns([1.4, 1])
        no = c1.selectbox("写真", range(len(parts)), key="mk_part", label_visibility="collapsed",
                          format_func=lambda i: f"写真 {i + 1} / {len(parts)}（{len(parts[i])}枚）") if len(parts) > 1 else 0
        if (c2 if len(parts) > 1 else st).button("写真のZIPを作る", use_container_width=True, key="mk_zip"):
            try:
                with st.spinner("写真を集めています…"):
                    st.session_state["mk_zipped"] = (no, *meishi.export_photos(parts[no]))
            except meishi_store.StoreError as e:
                st.error(str(e))
        got = st.session_state.get("mk_zipped")
        if got and got[0] == no:
            if got[2]:
                st.warning(f"{got[2]}枚の写真が見つかりませんでした。")
            st.download_button("↓ ZIPを保存", got[1], f"名刺の写真_{no + 1}.zip", "application/zip", use_container_width=True)

    ui.section("ゴミ箱", f"{meishi.TRASH_DAYS}日たつと、写真も含めて完全に消えます。毎日の控えからは、さらに約30日で消えます")
    if not st.session_state.get("mk_purged"):              # 期限切れの片づけは、開いたときに1回だけ
        st.session_state["mk_purged"] = True
        try:
            meishi.purge_old()
        except meishi_store.StoreError as e:
            st.warning(str(e))
    trash = meishi.list_trash()
    if not trash:
        st.caption("空です。")
    for r in trash:
        c1, c2, c3 = st.columns([4, 1, 1.3])
        c1.markdown(f'<div class="o-card"><span class="o-name">{_e(_who(r))}</span>　<span class="o-meta">{_e(r["company"])}'
                    f'　{_e(r["deleted_at"][:10].replace("-", "/"))} に入れました</span></div>', unsafe_allow_html=True)
        if c2.button("↩ 戻す", key=f'mk_rs{r["id"]}', use_container_width=True):
            _try(lambda: meishi.restore(r["id"]), "元に戻しました")
        with c3.popover("完全に消す", use_container_width=True):
            st.caption("写真も含めて消します。元に戻せません。")
            if st.button("いま完全に消す", key=f'mk_pg{r["id"]}', type="primary", use_container_width=True):
                _try(lambda: (meishi.purge(r["id"]), _photo.clear()), "完全に消しました")
