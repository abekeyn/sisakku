# -*- coding: utf-8 -*-
"""阿部農園 精米・発送管理システム（単一アプリ・タブナビ型）。

画面構成（受注管理システムの定石にならったワークキュー型）：
- 📋 注文 : 注文の取込・検索・編集と、精米 → 発送 → 集荷 まで一画面で完結
- 👤 顧客   : 顧客マスタの検索・追加・編集・削除
- 💰 収支   : 価格くらべ・生産原価・年間収支
- ⚙ 設定   : 送り主・商品・CSV取込・BASE連携・データ管理
追加・編集はすべてモーダル（ダイアログ）で行い、画面遷移しない。
"""
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import altair as alt
import pandas as pd
import streamlit as st

# 日本時間（クラウドのサーバーは米国時間のため、日付は必ずJSTで扱う）
JST = timezone(timedelta(hours=9))


def today() -> date:
    return datetime.now(JST).date()


def now_iso() -> str:
    return datetime.now(JST).isoformat()

from lib import (analytics, base_api, billing, bg, bootstrap, config, costing, db, sales,
                 exporter, invoice_pdf, komeful, ledger, logic, meishi_ui, payslip, paysheet, postal, print_tray,
                 quick_quote, quote, receipt, seed, shipping, shopify_api, square_pay,
                 stock as stock_mod, stock_ui, ui, yamato)

ui.setup_page()
bootstrap.ensure_initialized()

# ShopifyのOAuth連携（アプリのURL＝このアプリ自身）。設定タブの「Shopifyと連携する」
# から来た場合と、そこから戻ってきた場合の両方をここで受け止める。
# ログイン後に動くので、実際にログインできる人（自分）が手動でひと通りやる想定。
_APP_BASE_URL = config.app_url()


def _shopify_oauth_gate() -> None:
    params = dict(st.query_params)
    shop = (params.get("shop") or "").strip()
    if not shop.endswith(".myshopify.com"):
        return
    if not shopify_api.verify_hmac(params):
        st.error("Shopifyからのリクエストを検証できませんでした（hmacが一致しません）。")
        st.stop()
    code = params.get("code", "")
    if code:
        ok, msg = shopify_api.exchange_code(shop, code)
        st.query_params.clear()
        (st.success if ok else st.error)(f"{msg}（{shop}）")
        if ok:
            st.caption("このタブは閉じて、上のURLからアプリを開き直してください。")
        st.stop()
    url = shopify_api.authorize_url(shop, _APP_BASE_URL, "shopify_install")
    st.markdown(f'<meta http-equiv="refresh" content="0;url={url}">', unsafe_allow_html=True)
    st.write("Shopifyの許可画面へ移動します…")
    st.stop()


_shopify_oauth_gate()

TIME_CODES = {
    "指定なし": "0000", "午前中": "0812", "14-16時": "1416",
    "16-18時": "1618", "18-20時": "1820", "19-21時": "1921",
}
CODE_TO_LABEL = {v: k for k, v in TIME_CODES.items()}
CHANNEL_OPTS = {"LINE": "line", "コメフル": "komeful", "BASE": "base",
                "Shopify": "shopify", "手入力": "manual"}
# 集荷の時間帯（ヤマト集荷依頼ページの実オプションに一致させる）
PICKUP_TIMES = ["指定なし", "13時まで", "14時から16時まで",
                "16時から18時まで", "17時から18時30分まで"]

# BASE発送通知の既定文面（○○ はお客様名に自動置換）
DEFAULT_DISPATCH_MESSAGE = (
    "○○様\n\n"
    "このたびは、ご購入いただきありがとうございます。\n"
    "発送手配が完了いたしました。\n"
    "※本通知後24時間以内の出荷となるため\n"
    "　追跡ができるまでお時間をいただく場合がございます。\n\n"
    "送り状番号は記載のものをご確認ください。\n\n"
    "到着まで今しばらくお待ちくださいませ！"
)


def _parse_date(s: str) -> date:
    try:
        return datetime.strptime(str(s), "%Y/%m/%d").date()
    except (ValueError, TypeError):
        return today()


def _unshipped(orders):
    return [o for o in orders if o["status"] in ("pending", "milled")]


def _zip_search(zip_key: str, addr_key: str, err_key: str):
    """郵便番号から住所を検索し、住所欄へ自動入力する（ボタンのon_click用）。"""
    addr = postal.lookup_address(st.session_state.get(zip_key, ""))
    if addr:
        st.session_state[addr_key] = addr
        st.session_state.pop(err_key, None)
    else:
        st.session_state[err_key] = "住所が見つかりませんでした（7桁の数字でご確認ください）"


def _norm_zip(s: str) -> str:
    """郵便番号からハイフン等を除去する（ヤマトはハイフン無し7桁を想定）。"""
    return re.sub(r"\D", "", s or "")


def _addr_len_hint(addr: str) -> None:
    """住所が長すぎる（建物名が混ざっている等）場合に注意書きを出す。

    ヤマトの送り状は住所を都道府県・市区郡町村・町地番に自動分割するが、
    町地番は全角16文字までしか入らない。建物名・部屋番号を住所欄に含めると
    超過してB2の「修正が必要」エラーになるため、事前に気づけるようにする。
    """
    if len(addr or "") > 24:
        st.caption("⚠ 住所が長めです。建物名・部屋番号が混ざっていたら「建物名」欄に分けてください"
                   "（送り状の項目上限を超えるとB2で修正必要エラーになります）。")


def _print_pdf_button(pdf_bytes: bytes, key: str, label: str = "🖨 PCのプリンタで印刷", *,
                      tray_id: str = "", filename: str = "") -> None:
    """PDFをPCの常駐プログラム経由でEP-810Aへ印刷する（PCとプリンタが起動している必要あり）。

    tray_id を渡したA5の書類は「まとめ印刷」にも追加できる（A4横1枚に左右2件）。
    """
    import base64
    batch = bool(tray_id) and print_tray.is_a5(pdf_bytes)
    cols = st.columns(2) if batch else [st.container()]
    if cols[0].button(label, key=f"pp_{key}", use_container_width=True,
                      help="PCの常駐プログラムが、このPDFをプリンタ（EP-810A・白黒）へ送ります。"
                           "続けて何枚でも押せます（順番に印刷されます）。"):
        _queue_agent_job("print_pdf", {"b64": base64.b64encode(pdf_bytes).decode()}, "PDFの印刷")
    if not batch:
        return
    tray = print_tray.items()
    inside = any(x["id"] == tray_id for x in tray)
    cols[1].button("✓ まとめに追加済み（外す）" if inside else "＋ まとめ印刷に追加",
                   key=f"tr_{key}", use_container_width=True,
                   help="2件ずつ、A4横1枚の左右に並べて印刷します",
                   on_click=_tray_toggle, args=(tray_id, filename, pdf_bytes, inside))
    if inside and len(tray) >= 2:
        if st.button(f"🗂 まとめて印刷（{len(tray)}件 → A4 {print_tray.sheets(len(tray))}枚）",
                     key=f"trgo_{key}", type="primary", use_container_width=True):
            _print_tray()


def _tray_toggle(tray_id: str, filename: str, pdf_bytes: bytes, inside: bool) -> None:
    if inside:
        print_tray.remove(tray_id)
    else:
        n = print_tray.add(tray_id, filename, pdf_bytes)
        st.toast(f"まとめ印刷に追加しました（{n}件）", icon="🗂")


def _print_tray() -> None:
    """ためた書類を左右2件ずつのPDFにまとめて、印刷へ送る。"""
    import base64
    pdf, count, missing = print_tray.build()
    if missing:
        st.toast("削除されたため印刷しない書類があります：" + "、".join(missing), icon="⚠️")
    if pdf is None:
        st.warning("印刷できる書類がありません。")
        return
    print_tray.mark_sent()
    _queue_agent_job("print_pdf", {"b64": base64.b64encode(pdf).decode()},
                     f"まとめ印刷（{count}件・A4 {print_tray.sheets(count)}枚）")


def _print_tray_box() -> None:
    """まとめ印刷にためた書類の一覧（請求画面の上に出す）。"""
    tray = print_tray.items()
    if not tray:
        last = print_tray.last_sent()
        if last:
            st.button(f"↩ 直前のまとめ印刷（{len(last)}件）をもう一度ためる", key="tray_restore",
                      help="紙詰まりなどで印刷できなかったときに使います", on_click=print_tray.restore_last)
        return
    with st.container(border=True):
        st.markdown(f"**🗂 まとめ印刷：{len(tray)}件 → A4 {print_tray.sheets(len(tray))}枚**")
        for x in tray:
            c1, c2 = st.columns([5, 1.2])
            c1.write(x["title"])
            c2.button("外す", key=f'tray_rm_{x["id"]}', use_container_width=True,
                      on_click=print_tray.remove, args=(x["id"],))
        if len(tray) % 2:
            st.caption("あと1件追加すると、用紙の右半分も使えます。")
        c1, c2 = st.columns([3, 1.2])
        if c1.button("🖨 まとめて印刷", key="tray_print", type="primary", use_container_width=True):
            _print_tray()
        c2.button("空にする", key="tray_clear", use_container_width=True, on_click=print_tray.clear)


def _pdf_preview(b64: str, height: int = 480) -> None:
    """PDFをその場でプレビュー表示する（各ページをPNG画像に変換して表示）。

    以前はiframeにdata: URIやblob: URLを渡してブラウザ内蔵のPDFビューアで
    表示していたが、data: URIはChromeにブロックされ、blob: URLへ切り替えた
    後も、Streamlitのcomponents.html()が常にsandbox化したiframe内に描画する
    ため、その中でさらにネイティブPDFビューアをiframe表示しようとすると
    サンドボックスの制限で何も表示されない（エラーも出ない）ことがあった。
    ブラウザのPDFビューアに頼らず、Python側でページを画像化して st.image()
    で表示すれば、この手の環境差の影響を受けずに確実に表示できる。
    """
    pages = _pdf_pages_png_b64(b64)
    # 画像はページに直接埋め込む（st.image だと、Streamlitのメディア配信が途切れたときに
    # 「壊れた画像」になることがあった）。
    # 画像を入れる前に、ページごとの枠の高さを画面幅だけから決めて確保する。高さが画像の
    # 読み込み次第だと、画面の外枠の計算が追いつかず、スクロールバーは下まで行っているのに
    # プレビューの途中で止まる（下に進めない）ことがあった。幅いっぱいに引き伸ばすと1ページで
    # 画面2枚分になるので、縦長は幅620px（横長は880px）までに抑えて、中央に置く。
    st.html("".join(
        f'<div style="height:calc(min({620 if h >= w else 880}px, 100vw - 64px) * {h / w:.4f});'
        'margin:6px 0;display:flex;justify-content:center;overflow:hidden">'
        f'<img src="data:image/png;base64,{p}" alt="PDFプレビュー {i}ページ目" '
        'style="width:100%;height:100%;object-fit:contain;display:block"/></div>'
        for i, (p, w, h) in enumerate(pages, 1)))


@st.cache_data(show_spinner=False, max_entries=48)
def _pdf_pages_png_b64(b64: str) -> list[tuple[str, int, int]]:
    """PDF(base64)の各ページをPNG(base64)にする。同じPDFは使い回す
    （画面を操作するたびに作り直すと、再描画が遅くなるため）。"""
    import base64 as _b64
    import io

    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(_b64.b64decode(b64))
    out = []
    for i in range(len(pdf)):
        img = pdf[i].render(scale=1.8).to_pil().convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        out.append((_b64.b64encode(buf.getvalue()).decode("ascii"), img.width, img.height))
    return out


# ===========================================================================
# ダイアログ（モーダル）
# ===========================================================================
# 発送方法の選択肢（注文ごと）。""＝商品マスタの初期値に従う
SHIP_OPTS = {"商品の設定どおり": "", "宅急便（発払い）": "takkyubin", "ネコポス": "nekopos"}
SHIP_PROD_OPTS = {"宅急便（発払い）": "", "ネコポス": "nekopos"}


@st.dialog("注文を追加")
def dlg_add_order():
    customers = db.list_customers()
    products = db.list_products()
    prod_labels = {p["name"]: p["id"] for p in products}

    tab_old, tab_new = st.tabs(["既存のお客様", "新規のお客様"])

    with tab_old:
        if not customers:
            st.info("顧客が未登録です。「新規のお客様」から追加してください。")
        else:
            cust_labels = {f'{c["name"]}（{c["address"]}）': c["id"] for c in customers}
            sel = st.selectbox("お客様（名前で検索できます）", list(cust_labels))
            c1, c2 = st.columns(2)
            prod = c1.selectbox("商品", list(prod_labels))
            qty = c2.number_input("数量", min_value=1, value=1)
            ch = st.selectbox("経路", list(CHANNEL_OPTS))
            c3, c4 = st.columns(2)
            ddate = c3.date_input("お届け日（配達指定・任意）", value=None,
                                  min_value=today(), key="add_dd")
            dtime = c4.selectbox("お届け時間帯（任意）", list(TIME_CODES), key="add_dt")
            mill = st.number_input("複合の精米kg（複合商品のみ・1個あたり）", min_value=0.0, value=0.0, step=1.0)
            note = st.text_input("メモ（任意）")
            ship_sel = st.selectbox("発送方法", list(SHIP_OPTS), key="add_ship",
                                    help="「商品の設定どおり」は商品マスタの発送方法を使います（七日御膳＝ネコポス）。")
            handover = st.checkbox("手渡し（送り状・配送なし）", value=False,
                                   help="直接お渡しする注文。送り状の作成・印刷の対象外になります。")
            if st.button("追加する", type="primary", use_container_width=True):
                db.add_order({
                    "customer_id": cust_labels[sel], "product_id": prod_labels[prod],
                    "qty": int(qty), "channel": CHANNEL_OPTS[ch],
                    "order_date": today().strftime("%Y/%m/%d"),
                    "ship_date": today().strftime("%Y/%m/%d"),
                    "delivery_date": ddate.strftime("%Y/%m/%d") if ddate else "",
                    "delivery_time": TIME_CODES[dtime],
                    "milling_kg_override": mill if mill > 0 else None,
                    "note": note, "status": "pending", "external_id": "", "dispatch_ref": "",
                    "handover": 1 if handover else 0,
                    "ship_type": SHIP_OPTS[ship_sel],
                })
                st.rerun()

    with tab_new:
        n1, n2 = st.columns(2)
        name = n1.text_input("お届け先名 *")
        kana = n2.text_input("フリガナ")
        n3, n4 = st.columns([1, 2])
        zipc = n3.text_input("郵便番号 *", placeholder="9630211", key="nadd_zip")
        n3.button("🔍 住所を検索", key="nadd_zip_btn", use_container_width=True,
                  on_click=_zip_search, args=("nadd_zip", "nadd_addr", "nadd_zip_err"))
        if st.session_state.get("nadd_zip_err"):
            n3.caption(f'⚠ {st.session_state["nadd_zip_err"]}')
        addr = n4.text_input("住所 *", key="nadd_addr")
        _addr_len_hint(addr)
        n5, n6 = st.columns(2)
        addr2 = n5.text_input("建物名・部屋番号")
        tel = n6.text_input("電話番号 *")
        o1, o2 = st.columns(2)
        prod_n = o1.selectbox("商品", list(prod_labels), key="np")
        qty_n = o2.number_input("数量", min_value=1, value=1, key="nq")
        ch_n = st.selectbox("経路", list(CHANNEL_OPTS), key="nc")
        o3, o4 = st.columns(2)
        ddate_n = o3.date_input("お届け日（配達指定・任意）", value=None,
                                min_value=today(), key="nadd_dd")
        dtime_n = o4.selectbox("お届け時間帯（任意）", list(TIME_CODES), key="nadd_dt")
        ship_n = st.selectbox("発送方法", list(SHIP_OPTS), key="nship",
                              help="「商品の設定どおり」は商品マスタの発送方法を使います（七日御膳＝ネコポス）。")
        handover_n = st.checkbox("手渡し（送り状・配送なし）", value=False, key="nh",
                                 help="直接お渡しする注文。送り状の作成・印刷の対象外になります。")
        if st.button("お客様＋注文を追加", type="primary", use_container_width=True, key="nbtn"):
            if not (name and zipc and addr and tel):
                st.error("名前・郵便番号・住所・電話番号は必須です。")
            else:
                cid = db.upsert_customer({
                    "name": name, "kana": kana, "tel": tel, "zip": _norm_zip(zipc),
                    "address": addr, "address2": addr2, "honorific": "様",
                })
                db.add_order({
                    "customer_id": cid, "product_id": prod_labels[prod_n],
                    "qty": int(qty_n), "channel": CHANNEL_OPTS[ch_n],
                    "order_date": today().strftime("%Y/%m/%d"),
                    "ship_date": today().strftime("%Y/%m/%d"),
                    "delivery_date": ddate_n.strftime("%Y/%m/%d") if ddate_n else "",
                    "delivery_time": TIME_CODES[dtime_n],
                    "milling_kg_override": None, "note": "",
                    "status": "pending", "external_id": "", "dispatch_ref": "",
                    "handover": 1 if handover_n else 0,
                    "ship_type": SHIP_OPTS[ship_n],
                })
                st.rerun()


_SHOP_NAMES = {"base": "BASE", "shopify": "Shopify", "komeful": "コメフル"}


@st.dialog("注文を取り消す")
def dlg_cancel_order(o):
    st.markdown(f'**{o["customer_name"]} 様**\n\n{o["product_name"]} × {o["qty"] or 1}')
    st.caption(f'注文日 {o["order_date"] or "-"}')
    if o["status"] == "shipped":
        st.warning("**出荷済み**の注文です。取り消すと、売上と在庫の集計からも外れます。")
    shop = _SHOP_NAMES.get(o["channel"])
    if shop:
        st.info(f"{shop}側のキャンセル・返金は、{shop}の画面で行ってください。"
                "ここで取り消した注文は、次の取込で戻ってきません。")
    st.caption("間違えても、「取り消し」の一覧から戻せます。")
    c1, c2 = st.columns(2)
    if c1.button("取り消す", type="primary", use_container_width=True, key="cancel_yes"):
        db.cancel_order(o["id"])
        st.toast(f'{o["customer_name"]}様の注文を取り消しました', icon="✅")
        st.rerun()
    if c2.button("やめる", use_container_width=True, key="cancel_no"):
        st.rerun()


@st.dialog("注文を編集")
def dlg_edit_order(o):
    st.markdown(f'**{o["customer_name"]} 様**　{o["product_name"]}')
    st.caption(f'〒{o["zip"]}　{o["address"]}{o["address2"] or ""}　☎ {o["tel"]}')
    if st.button("📍 お届け先住所・電話番号を修正", use_container_width=True):
        dlg_customer(db.get_customer(o["customer_id"]))
    if o["status"] == "shipped":
        st.warning("出荷済みの注文です。住所などのミスで送り状を作り直す場合は"
                   "「🔁 再送する」を押してください。")
        if st.button("🔁 再送する（未出荷に戻して送り状を作り直す）",
                     use_container_width=True,
                     help="伝票番号をクリアして未出荷に戻します。「注文」の「2 発送」で新しい送り状を発行できます。"):
            db.update_order(o["id"], {"status": "milled", "tracking_no": ""})
            st.rerun()
    c1, c2 = st.columns(2)
    qty = c1.number_input("数量", min_value=1, value=int(o["qty"] or 1))
    ship = c2.date_input("出荷予定日", value=_parse_date(o["ship_date"]))
    c3, c4 = st.columns(2)
    ddate = c3.text_input("お届け日（空欄=指定なし）", o["delivery_date"] or "", placeholder="2026/06/15")
    dtime = c4.selectbox("時間帯", list(TIME_CODES),
                         index=list(TIME_CODES.values()).index(o["delivery_time"])
                         if o["delivery_time"] in TIME_CODES.values() else 0)
    mill = st.number_input(
        "複合の精米kg（1個あたり）", min_value=0.0, step=1.0,
        value=float(o["milling_kg_override"] or 0),
        help="複合商品のとき、1個あたり何kg精米するか。入力すると精米量に反映されます。",
    ) if o["category"] == "複合" else None
    note = st.text_input("メモ", o["note"] or "")
    _cur_ship = o.get("ship_type") or ""
    _ship_keys = list(SHIP_OPTS)
    _ship_idx = list(SHIP_OPTS.values()).index(_cur_ship) if _cur_ship in SHIP_OPTS.values() else 0
    _eff = "ネコポス" if yamato.ship_type_of(o) == "nekopos" else "宅急便（発払い）"
    ship_sel = st.selectbox("発送方法", _ship_keys, index=_ship_idx,
                            help=f"「商品の設定どおり」のときは {_eff} で送り状を作ります。")
    handover = st.checkbox("手渡し（送り状・配送なし）", value=bool(o.get("handover")),
                           help="直接お渡しする注文。送り状の作成・印刷の対象外になります。")
    if st.button("保存", type="primary", use_container_width=True):
        db.update_order(o["id"], {
            "qty": int(qty), "ship_date": ship.strftime("%Y/%m/%d"),
            "delivery_date": ddate.strip(), "delivery_time": TIME_CODES[dtime],
            "milling_kg_override": (mill if (mill and mill > 0) else None) if o["category"] == "複合" else o["milling_kg_override"],
            "note": note, "handover": 1 if handover else 0,
            "ship_type": SHIP_OPTS[ship_sel],
        })
        st.rerun()


@st.dialog("お客様情報")
def dlg_customer(c=None):
    is_new = c is None
    c = c or {}
    n1, n2 = st.columns(2)
    name = n1.text_input("お届け先名 *", c.get("name", ""))
    kana = n2.text_input("フリガナ", c.get("kana", ""))
    zip_key, addr_key, err_key = "c_zip_new", "c_addr_new", "c_zip_err_new"
    if not is_new:
        zip_key, addr_key, err_key = f'c_zip_{c["id"]}', f'c_addr_{c["id"]}', f'c_zip_err_{c["id"]}'
    n3, n4 = st.columns([1, 2])
    zipc = n3.text_input("郵便番号 *", c.get("zip", ""), key=zip_key)
    n3.button("🔍 住所を検索", key=f"{zip_key}_btn", use_container_width=True,
              on_click=_zip_search, args=(zip_key, addr_key, err_key))
    if st.session_state.get(err_key):
        n3.caption(f'⚠ {st.session_state[err_key]}')
    addr = n4.text_input("住所 *", c.get("address", ""), key=addr_key)
    _addr_len_hint(addr)
    n5, n6 = st.columns(2)
    addr2 = n5.text_input("建物名等", c.get("address2", ""))
    tel = n6.text_input("電話番号 *", c.get("tel", ""))
    company = st.text_input("会社・部門名", c.get("company", ""))
    if st.button("保存", type="primary", use_container_width=True):
        if not (name and zipc and addr):
            st.error("名前・郵便番号・住所は必須です。")
        else:
            data = {"name": name, "kana": kana, "tel": tel, "zip": _norm_zip(zipc),
                    "address": addr, "address2": addr2, "company": company,
                    "honorific": "様", "addr_updated_at": now_iso()}
            if is_new:
                db.upsert_customer(data)
            else:
                db.update_customer(c["id"], data)
            st.rerun()


@st.dialog("CSVから取り込む")
def dlg_csv_import():
    tab_b, tab_k = st.tabs(["BASE", "コメフル"])
    with tab_b:
        up = st.file_uploader("BASEの注文CSV", type=["csv"], key="csv_b")
        if up and st.button("取り込む", type="primary", key="btn_b"):
            r = base_api.import_base_csv(up.getvalue())
            if r.get("error"):
                st.error(r["error"])
            else:
                st.success(f"追加 {r['added']} 件／既存 {r['skipped']} 件")
    with tab_k:
        st.link_button("コメフル管理画面を開く", komeful.SELLER_URL, use_container_width=True)
        up2 = st.file_uploader("コメフルの注文CSV", type=["csv"], key="csv_k")
        if up2 and st.button("取り込む", type="primary", key="btn_k"):
            r = komeful.import_komeful_csv(up2.getvalue())
            if r.get("error"):
                st.error(r["error"])
            else:
                st.success(f"追加 {r['added']} 件／既存 {r['skipped']} 件")


@st.dialog("伝票番号を取り込んで出荷完了")
def dlg_confirm_shipment():
    st.caption(
        "ヤマトB2クラウドで送り状を**発行した後**、B2クラウドから「発行済データ」CSVを"
        "ダウンロードしてここに入れると：伝票番号を注文に記録 → 出荷完了 → "
        "**BASEには発送完了＋伝票番号を自動登録**します（お客様への発送メールに追跡番号が載ります）。"
    )

    # 直前の実行結果があれば表示
    if st.session_state.get("ship_result"):
        for m in st.session_state["ship_result"]:
            st.write(m)
        if st.button("閉じる", use_container_width=True):
            st.session_state.pop("ship_result", None)
            st.rerun()
        return

    up = st.file_uploader("B2クラウドの発行済データCSV", type=["csv"], key="trk_csv")
    if up is None:
        return

    rows = yamato.parse_issued_for_tracking(up.getvalue())
    matches, unmatched = shipping.match_tracking(rows, _unshipped(db.list_orders()))

    if matches:
        st.success(f"{len(matches)} 件の注文と照合できました")
        for r, o in matches:
            st.write(f'・{o["customer_name"]} 様（{o["product_name"]} ×{o["qty"]}）→ 伝票番号 **{r["tracking"]}**')
    if unmatched:
        st.warning("照合できなかった行：" +
                   "、".join(f'{r["name"]}（{r["tracking"]}）' for r in unmatched))
    if not matches:
        return

    if st.button(f"✓ {len(matches)}件を出荷完了にする（BASEにも反映）",
                 type="primary", use_container_width=True):
        def _confirm(ms=list(matches)):
            result = shipping.confirm_shipments(ms)
            return True, " / ".join([f"{result['shipped']} 件を出荷完了にしました。"] + list(result["messages"]))
        _run_bg(f"{len(matches)}件の出荷確定", _confirm, lock_name="orders")


# ===========================================================================
# 📋 注文（取込・検索から、精米・発送・集荷まで）
# ===========================================================================
def _run_bg(label: str, fn, *args, lock_name: str = "", kind: str = "") -> str:
    """重い処理を裏で実行し、画面はすぐ次の操作に進める。進み具合と結果は画面右下の通知に出る。

    fn は st.* に触れず、(成功か, メッセージ) を返すこと。同じ lock_name のタスクは順番に、
    違うもの同士は同時に動く。
    """
    tid = bg.submit(label, fn, *args, lock_name=lock_name, kind=kind)
    st.rerun()
    return tid


def _agent_watch(req_key: str, prog_key: str, res_key: str, title: str, tid: str | None = None) -> None:
    w = st.session_state.setdefault("agent_watches", {})
    w[res_key] = {"prog": prog_key, "res": res_key, "title": title, "tid": tid}
    st.session_state.setdefault("agent_last", {}).pop(res_key, None)


def _start_agent(req_key, prog_key, res_key, title, payload_key=None, payload=None):
    """PC常駐エージェントに作業を指示する（B2取得・集荷依頼など、1つずつ動かす処理）。

    DBへの書き込み（数回の往復で遅い）は裏で行い、画面はすぐ戻る。進捗は画面右下の通知に出る。
    """
    def _send():
        db.set_setting(res_key, {"pending": True})
        db.set_setting(prog_key, {"pct": 1, "step": "PCに指示を送信しました"})
        if payload_key is not None:
            db.set_setting(payload_key, payload)
        db.set_setting(req_key, now_iso())
        return True, ""
    tid = bg.submit(f"{title}をPCへ指示", _send, kind="agent_send")
    _agent_watch(req_key, prog_key, res_key, title, tid)
    st.rerun()


def _queue_agent_job(name: str, payload, title: str) -> None:
    """PCの常駐エージェントに「印刷・発行」の仕事を1件、待ち行列へ入れる。

    押した分だけ別々の仕事になり、続けて何件でも依頼できる（PC側で順番に処理する）。
    payload は dict、または裏で dict を作る関数（CSVの作成などの重い準備も裏で行う）。
    """
    import uuid
    jid = uuid.uuid4().hex[:8]
    res_key, prog_key = f"{name}_result_{jid}", f"{name}_progress_{jid}"

    def _send():
        data = payload() if callable(payload) else payload
        db.set_setting(res_key, {"pending": True})
        db.set_setting(prog_key, {"pct": 1, "step": "PCに指示を送信しました"})
        db.set_setting(f"{name}_job_{jid}", dict(data, status="queued", created=now_iso()))
        return True, ""
    tid = bg.submit(f"{title}をPCへ指示", _send, kind="agent_send")
    _agent_watch("", prog_key, res_key, title, tid)
    st.rerun()


def _cloud_issue_and_print(csv_fn, label: str = "") -> None:
    """PC不要ルート：クラウドでB2発行→PDF取得→プリンタへメール送信して印刷（裏で実行）。"""
    from lib import b2_fetch, mailer
    ok, why = mailer.is_configured()
    if not ok:
        st.error(f"メール印刷の設定が未完了です（{why}）。設定 → 印刷 で登録してください。")
        return
    holder: dict = {}

    def _task():
        def cb(p, s):
            bg.set_progress(holder.get("tid", ""), f"{s}（{int(p)}%）")
        csv_bytes = csv_fn()
        r = b2_fetch.issue_and_print(csv_bytes, progress=cb)
        if not r.get("pdf"):
            return False, (r.get("message", "") or "") + " PDFが取得できませんでした。"
        cb(97, "プリンタへPDFを送信中")
        mok, mmsg = mailer.send_pdf_to_printer(r["pdf"], filename="soujou.pdf")
        if mok:
            return True, f"{r.get('message', '')} ／ {mmsg}"
        return False, f"送り状は発行されましたが、プリンタへのメール送信に失敗しました：{mmsg}"

    holder["tid"] = bg.submit(f"クラウドで{label}の送り状を発行・印刷", _task)
    st.rerun()


def _auto_sync_history():
    """ログイン後、1日1回だけヤマト発送履歴の自動取り込みをPCに指示する。

    実際の取得はPC常駐エージェントが行う（PC起動＋ヤマト利用時間が必要）。
    重い処理なので1日1回に制限。結果は顧客タブ等で確認できる。
    """
    if st.session_state.get("_hist_auto_done"):
        return
    st.session_state["_hist_auto_done"] = True
    if db.get_setting("b2_history_auto_date") == today().isoformat():
        return  # 今日はもう自動取得を指示済み
    db.set_settings({
        "b2_history_auto_date": today().isoformat(),
        "b2_history_result": {"pending": True},
        "b2_history_progress": {"pct": 1, "step": "ログイン時の自動取得"},
        "b2_history_request": now_iso(),
    })
    _note_history("発送履歴の自動取得", "ヤマトから取得します（PC起動時・数分で顧客に反映）", "ok")


def _backup_notice() -> None:
    """データの控え（PCが1日1回OneDriveとGoogleドライブへ保存）が止まっていたら、最初の画面で知らせる。"""
    last = db.get_setting("backup_last")
    try:
        days = (datetime.now() - datetime.fromisoformat(last)).days if last else 0
    except (TypeError, ValueError):
        return
    if days >= 4:
        st.warning(f"⚠️ データの控えが{days}日間取れていません。PCの電源が入っているか確認してください。"
                   "PCがついているのに続く場合は、PCのGoogleドライブが動いているか確認してください。")


def _docs_notice() -> None:
    """発行書類の保存先（Googleドライブ）に1日以上つながらなければ、最初の画面で知らせる。"""
    since = db.get_setting("docs_missing_since")
    try:
        days = (datetime.now() - datetime.fromisoformat(since)).days if since else 0
    except (TypeError, ValueError):
        return
    if days >= 1:
        st.warning("⚠️ 請求書などの保存先（Googleドライブの「発行書類」）にPCからつながっていません。"
                   "PCでGoogleドライブが動いているか、サインインが切れていないか確認してください。"
                   "書類はシステムに残っているので、つながれば自動で保存されます。")


_NOTICE_SEC = 10        # 完了の知らせを出しておく秒数（失敗・要確認は閉じるまで残す）
_NOTICE_HEED = ("⚠", "失敗", "エラー", "できません", "できなかった", "ありませんでした", "未完了", "スキップ", "届きません")


def _notice_state(ok: bool, msg: str) -> str:
    """完了でも、中に確認が必要なことが書いてあれば warn（自動では消さない）。"""
    return "ng" if not ok else ("warn" if any(w in (msg or "") for w in _NOTICE_HEED) else "ok")


def _note_history(title: str, msg: str, state: str) -> None:
    """自動で消えた通知も、メニューの「最近の通知」で読み返せるように残す。"""
    hist: list = st.session_state.setdefault("notice_hist", [])
    hist.insert(0, {"at": datetime.now(JST).strftime("%H:%M"), "title": title, "msg": msg, "state": state})
    del hist[30:]


@st.dialog("最近の通知")
def _dlg_notices() -> None:
    for n in st.session_state.get("notice_hist") or []:
        st.html(ui.notice_html(n["state"], f'{n["at"]}　{n["title"]}', n["msg"]))


def _notice_menu() -> None:
    if st.session_state.get("notice_hist") and st.sidebar.button("最近の通知", use_container_width=True):
        _dlg_notices()


def _agent_progress_body():
    """裏で動いている処理（アプリ内のタスク・PCへの依頼）の進み具合と結果を出す（本体）。

    画面の右下に固定して、1件1行で小さく出す（ページの流れの外）。出たり消えたり伸び縮みしても、
    ページ全体の高さが変わらないので、スクロール位置がずれない。
    """
    with st.container(key="agent_prog"):
        _agent_progress_inner()


def _agent_progress_inner():
    finished = False
    watches: dict = st.session_state.get("agent_watches") or {}
    last: dict = st.session_state.setdefault("agent_last", {})
    running: list[tuple] = []          # (見出し, 今していること, 進み具合%)

    def _agent_done(rk: str, title: str, res: dict) -> None:
        watches.pop(rk, None)
        last[rk] = {"title": title, "res": res, "ts": time.time()}
        msg = res.get("summary") or ("" if res.get("ok") else "理由が記録されていません。")
        _note_history(title, msg, _notice_state(bool(res.get("ok")), msg))

    # ---- PC常駐エージェントへ依頼した仕事 ----
    for rk, w in list(watches.items()):
        tid = w.get("tid")
        mine = next((t for t in bg.snapshot() if t["id"] == tid), None) if tid else None
        if mine and mine["status"] in ("queued", "running"):
            running.append((w["title"], "PCへ送信中", None))
            continue
        if mine and mine["status"] == "error":
            watches.pop(rk, None)      # 指示の送信に失敗（理由は下の結果欄に出る）
            continue
        res = db.get_setting_live(w["res"])
        if res is None and tid and mine is None:
            # 指示を送る処理が、アプリの入れ替え（更新の反映）や再起動で途中で消えた。
            # 記録（PCへの依頼）がまだ無いので、PCには届いていない。気づけるように知らせる。
            _agent_done(rk, w["title"], {
                "ok": False, "summary": "指示がPCに届きませんでした（アプリの更新・再起動で途中で消えました）。"})
            continue
        if res and not res.get("pending"):
            _agent_done(rk, w["title"], res)
            # 印刷の結果はアプリのデータを変えないので、画面全体を再実行しない。全体の再実行は、
            # ちょうどそのとき別のボタンを押していると、そのクリックを取りこぼす原因になる
            # （印刷を続けて押したとき、2回目が届かなかった）。
            if not rk.startswith(("print_pdf_result", "b2_print_result")):
                finished = True
        else:
            prog = db.get_setting_live(w["prog"]) or {}
            running.append((w["title"], prog.get("step", "準備中"), max(1, min(99, int(prog.get("pct", 1))))))
    pc_warn = ""
    if watches:
        # PCの常駐プログラムが止まっている（電源オフ・未起動など）と、依頼は永久に待ち続けるので知らせる
        hb = db.get_setting_live("agent_heartbeat")
        try:
            age = (datetime.now() - datetime.fromisoformat(hb)).total_seconds() if hb else None
        except (TypeError, ValueError):
            age = None
        if age is None or age > 150:
            pc_warn = ((f"最後の応答は{int(age // 60)}分前です。" if age is not None else "")
                       + "PCの電源と常駐プログラムを確認してください。依頼は残っていて、PCが戻ると実行されます。")
    # ---- アプリ内の裏タスク ----
    tasks = bg.snapshot()
    log: list = st.session_state.setdefault("bg_log", [])
    # 画面を開いたとき1回：前に失敗した・途中で終わった記録（サーバの再起動など）を拾って出す
    if not st.session_state.get("bg_recovered"):
        st.session_state["bg_recovered"] = True
        for r in bg.recover([e["id"] for e in log]):
            log.append(r)
    done_new = [t for t in tasks if t["status"] in ("done", "error") and not t["seen"]]
    # PCへの指示の送信が成功しただけの完了は知らせない（進捗はPCの仕事の欄に出る）
    newly = [t for t in done_new if t["kind"] != "agent_send" or not t["ok"]]
    for t in newly:
        log.insert(0, {"id": t["id"], "label": t["label"], "ok": bool(t["ok"]), "msg": t["msg"],
                       "detail": t.get("detail", ""), "ts": time.time()})
        _note_history(t["label"], t["msg"] or ("完了しました" if t["ok"] else "理由が記録されていません。"),
                      _notice_state(bool(t["ok"]), t["msg"]))
    if done_new:
        bg.mark_seen([t["id"] for t in done_new])
        del log[30:]
    if newly:
        finished = True
    for t in tasks:
        if t["status"] in ("queued", "running") and t["kind"] != "agent_send":
            what = t.get("progress") or ("順番待ち" if t["status"] == "queued" else "処理中")
            running.append((t["label"], f"{what}（{int(time.time() - t['t0'])}秒）", None))
    if finished:
        st.rerun()
    # ---- 終わったものの結果。完了は少したったら自動で消す（失敗・要確認は閉じるまで残す） ----
    now_ts = time.time()

    def _keep(state: str, ts) -> bool:
        return state != "ok" or now_ts - (ts or now_ts) < _NOTICE_SEC

    def _agent_state(item: dict) -> str:
        return _notice_state(bool(item["res"].get("ok")), item["res"].get("summary") or "")

    for rk in [k for k, v in last.items() if not _keep(_agent_state(v), v.get("ts"))]:
        last.pop(rk, None)
    log[:] = [e for e in log if _keep(_notice_state(e["ok"], e["msg"]), e.get("ts"))]
    items = [{"key": f"agent_dismiss_{rk}", "rk": rk, "state": _agent_state(v), "title": v["title"],
              "msg": (v["res"].get("summary") or ("完了しました" if v["res"].get("ok") else "理由が記録されていません。"))
                     + ("" if v["res"].get("ok") else "　もう一度お試しください。"), "detail": ""}
             for rk, v in last.items()]
    items += [{"key": f"bg_dismiss_{e['id']}", "e": e, "state": _notice_state(e["ok"], e["msg"]), "title": e["label"],
               "msg": (e["msg"] or ("完了しました" if e["ok"] else "失敗しました（理由が記録されていません）"))
                      + (f'（{e["at"].replace("T", " ")}）' if e.get("at") else ""), "detail": e.get("detail", "")}
              for e in log]
    items.sort(key=lambda x: {"ng": 0, "warn": 1, "ok": 2}[x["state"]])      # 失敗を必ず先に
    heed = [x for x in items if x["state"] != "ok"]
    shown = heed + [x for x in items if x["state"] == "ok"][:3]

    for title, step, pct in running[:3]:
        st.html(ui.notice_html("run", title, step, pct))
    if len(running) > 3:
        st.html(ui.notice_html("run", f"ほか{len(running) - 3}件", "処理中"))
    if pc_warn:
        st.html(ui.notice_html("warn", "PCが応答していません", pc_warn))
    for x in shown:
        c1, c2 = st.columns([8, 1])
        c1.html(ui.notice_html(x["state"], x["title"], x["msg"]))
        if x["detail"]:
            with c1.expander("エラーの詳しい内容"):
                st.code(x["detail"], language="text")
        if c2.button("✕", key=x["key"], help="閉じる"):
            if "rk" in x:
                last.pop(x["rk"], None)
            else:
                log[:] = [e for e in log if e["id"] != x["e"]["id"]]
                if not x["e"]["ok"]:
                    bg.acknowledge(x["e"]["id"])
            st.rerun(scope="fragment")
    # 残る通知が溜まったら、まとめて閉じられるようにする（失敗の記録もDBから消す）
    if len(heed) >= 2 and st.button(f"すべて閉じる（{len(items)}件）", key="notif_clear_all"):
        for e in list(log):
            if not e["ok"]:
                bg.acknowledge(e["id"])
        log.clear()
        last.clear()
        st.rerun(scope="fragment")


@st.fragment(run_every=2)
def _agent_progress_live():
    _agent_progress_body()


@st.fragment
def _agent_progress_idle():
    _agent_progress_body()


def _agent_progress_active() -> bool:
    """進捗・通知の欄を2秒ごとに更新する必要があるか。何も動いていないときは更新しない
    （更新は全部の画面に走るので、要らないときに回し続けない）。"""
    if st.session_state.get("agent_watches"):
        return True
    if any(t["status"] in ("queued", "running") or not t["seen"] for t in bg.snapshot()):
        return True
    return (any(e["ok"] for e in st.session_state.get("bg_log") or [])     # 完了の知らせを自動で消すため
            or any(v["res"].get("ok") for v in (st.session_state.get("agent_last") or {}).values()))


def _agent_progress() -> None:
    (_agent_progress_live if _agent_progress_active() else _agent_progress_idle)()


def _month_end_banner() -> None:
    """月末（25日〜）と月初（〜5日）に、請求書をまとめて作る画面への近道を出す。

    作成そのものは請求タブの「月の請求書をまとめて作成」で行う（確認表で数量・金額を直せる）。
    ここでは、その月に出荷があって、まだ請求書を作っていない請求先の数だけを知らせる。
    """
    t = today()
    if t.day >= 25:
        ym = f"{t.year}-{t.month:02d}"
    elif t.day <= 5:
        y, m = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
        ym = f"{y}-{m:02d}"
    else:
        return
    try:
        rows = billing.month_summary(ym)
    except Exception:
        return
    todo = [r for r in rows if r["count"] and r["total_kg"] > 0
            and not r["existing"] and not r["shared_customer"]]
    if not todo:
        return
    b1, b2 = st.columns([4, 1.6])
    b1.info(f"🧾 {int(ym[5:])}月分の請求書がまだ作られていない請求先が {len(todo)} 件あります"
            "（1か月分をまとめて作れます）")
    if b2.button("請求書を作る", key="home_to_billing", type="primary", use_container_width=True):
        # ナビは画面全体の部品なので、次の実行の冒頭で切り替える（fragmentの中からは直接変えられない）
        st.session_state["nav_goto"] = "請求"
        st.session_state["mb_open"] = True     # この近道から来たときは、まとめて作成を開いておく
        st.rerun(scope="app")


def _recent_shipments(orders_all) -> None:
    """発送済み（伝票番号あり）の履歴から、伝票番号と連絡文面をコピーする。"""
    ui.section("最近の発送（伝票番号をお客様へ）",
               "発送済みの注文を選ぶと、そのままLINE等に貼れる文面をコピーできます")
    shipped = [o for o in orders_all
               if o["status"] == "shipped" and (o.get("tracking_no") or "").strip()]
    if not shipped:
        st.caption("伝票番号つきの発送はまだありません。"
                   "PC・アプリで出荷を確定すると、ここに履歴が出ます。")
        return
    # 出荷予定日（=発送日。CSV作成時に当日が入る）→作成日の新しい順
    shipped.sort(key=lambda o: ((o.get("ship_date") or ""), (o.get("created_at") or "")),
                 reverse=True)
    opts = {}
    for o in shipped[:30]:
        d = (o.get("ship_date") or o.get("order_date") or "").strip()
        label = f'{o["customer_name"]}様　{o["product_name"]}　{o["tracking_no"]}'
        opts[(f"{d}　" if d else "") + label] = o
    pick = st.selectbox("発送した注文を選ぶ", list(opts.keys()), key="ship_history_pick")
    o = opts[pick]
    tnos = [t.strip() for t in (o["tracking_no"] or "").split(",") if t.strip()]
    tno = "\n".join(tnos)
    if len(tnos) > 1:       # 30kgを3個など、複数の荷物に分けた発送
        msg = (f"クロネコヤマト：{len(tnos)}個口に分けて手配いたしました！\n"
               + "\n".join(f"・{t}" for t in tnos)
               + "\n到着まで今しばらくお待ちくださいませ✨")
    else:
        msg = (f"クロネコヤマト：{tno}にて手配いたしました！"
               "到着まで今しばらくお待ちくださいませ✨")
    st.caption("伝票番号（タップでコピー／追跡用）")
    st.code(tno, language=None)
    st.caption("お客様へ送る文面（右上のコピーで全文コピー→そのまま貼り付け）")
    st.code(msg, language=None)


# 一覧は一度に全部描くと、操作のたびに数百個の部品を作り直して重くなるので、少しずつ出す
LIST_PAGE = 30


def _shown_count(key: str, signature: str) -> int:
    """一覧に今出す件数。検索や絞り込みを変えたら最初の件数に戻す。"""
    if st.session_state.get(f"{key}_sig") != signature:
        st.session_state[f"{key}_sig"] = signature
        st.session_state[key] = LIST_PAGE
    return st.session_state.get(key, LIST_PAGE)


def _set_shown(key: str, n: int) -> None:
    st.session_state[key] = n


def _more_buttons(key: str, shown: int, total: int, unit: str) -> None:
    if total <= shown:
        return
    st.caption(f"{shown} / {total} {unit}を表示しています（検索は全件が対象です）")
    c1, c2 = st.columns(2)
    c1.button("もっと見る", key=f"{key}_more", use_container_width=True,
              on_click=_set_shown, args=(key, shown + LIST_PAGE))
    c2.button(f"すべて表示（{total}{unit}）", key=f"{key}_all", use_container_width=True,
              on_click=_set_shown, args=(key, total))


def _cancelled_list(q: str) -> None:
    """取り消した注文の一覧。「戻す」で元の状態に戻る。"""
    items = db.list_cancelled_orders()
    if q.strip():
        key = logic.normalize_text(q)
        items = [x for x in items
                 if key in logic.normalize_text(x.get("customer_name") or "")
                 or key in logic.normalize_text(x.get("product_name") or "")]
    st.caption(f"{len(items)} 件　（精米量・売上・在庫には数えません）")
    shown = _shown_count("cxl_n", q.strip())
    for x in items[:shown]:
        c1, c2 = st.columns([6, 1.1])
        c1.markdown(
            f'<div class="o-card"><span class="o-name">{x.get("customer_name", "")} 様</span>'
            f'<div class="o-line">{x.get("product_name", "")} × {x.get("qty") or 1}</div>'
            f'<div class="o-meta">注文日 {x.get("order_date") or "-"}／'
            f'取り消し {str(x.get("cancelled_at", ""))[:10].replace("-", "/")}</div></div>',
            unsafe_allow_html=True)
        if c2.button("↩ 戻す", key=f'rs{x.get("cancelled_at")}', use_container_width=True):
            err = db.restore_order(x["cancelled_at"])
            if err:
                st.error(err)
            else:
                st.toast("注文を元に戻しました", icon="✅")
                st.rerun(scope="fragment")
    _more_buttons("cxl_n", shown, len(items), "件")


def _order_meta(o) -> str:
    return (f'<div class="o-meta">注文日 {o["order_date"] or "-"}／'
            f'出荷予定 {o["ship_date"] or "-"}</div>')


def _order_row(o) -> None:
    """検索結果・出荷済みの一覧の1件。どの状態の注文でも、ここから直せる。"""
    c1, c2 = st.columns([6, 1.1])
    c1.markdown(ui.order_card(o, _order_meta(o)), unsafe_allow_html=True)
    with c2.popover("操作", use_container_width=True):
        if st.button("✎ 編集", key=f'oe{o["id"]}', use_container_width=True):
            dlg_edit_order(o)
        if o["status"] == "milled":
            if st.button("↩ 精米待ちに戻す", key=f'ou{o["id"]}', use_container_width=True):
                db.update_order_status([o["id"]], "pending")
                st.rerun(scope="fragment")
        if o["status"] != "shipped":
            if st.button("✓ 出荷済みにする", key=f'os{o["id"]}', use_container_width=True,
                         help="この1件だけを、伝票番号もお店への発送連絡もなしで出荷済みにします"):
                db.update_order_status([o["id"]], "shipped")
                st.rerun(scope="fragment")
        else:
            if st.button("🔁 再送する（未出荷に戻す）", key=f'ob{o["id"]}', use_container_width=True,
                         help="伝票番号をクリアして未出荷に戻します。住所などを直したい場合は「✎ 編集」から。"
                              "「発送」で新しい送り状を発行できます。"):
                db.update_order(o["id"], {"status": "milled", "tracking_no": ""})
                st.rerun(scope="fragment")
            # 出荷済みの取り消しは少ないので、押し間違えないように「操作」の中に置く
            if st.button("✕ 注文を取り消し", key=f'od{o["id"]}', use_container_width=True):
                dlg_cancel_order(o)
    if o["status"] != "shipped":
        if c2.button("取り消し", key=f'od{o["id"]}', use_container_width=True):
            dlg_cancel_order(o)


def _order_list(orders: list, key: str, signature: str) -> None:
    shown = _shown_count(key, signature)
    for o in orders[:shown]:
        _order_row(o)
    _more_buttons(key, shown, len(orders), "件")


def _order_search(q: str, orders_all: list) -> None:
    """検索結果。未出荷・出荷済み・取り消しを区別せず、全部の注文から探す。"""
    key = logic.normalize_text(q)
    hits = [o for o in orders_all
            if key in logic.normalize_text(o["customer_name"])
            or key in logic.normalize_text(o["product_name"])]
    hits.sort(key=lambda o: o["status"] == "shipped")      # 未出荷を先に（中の並びはそのまま）
    c1, c2 = st.columns([4, 1.3])
    c1.caption(f"「{q}」の検索結果　{len(hits)} 件（未出荷・出荷済みの全部から）")
    c2.button("✕ 検索をやめる", key="oq_clear", use_container_width=True,
              on_click=lambda: st.session_state.update(oq=""))
    _order_list(hits, "ord_n", q)
    if any(key in logic.normalize_text(x.get("customer_name") or "")
           or key in logic.normalize_text(x.get("product_name") or "")
           for x in db.list_cancelled_orders()):
        ui.section("取り消した注文")
        _cancelled_list(q)


ORDER_TABS = {"mill": "1 精米", "ship": "2 発送", "pickup": "3 集荷",
              "done": "出荷済み", "cancel": "取り消し"}


def _goto_tab(tab: str) -> None:
    st.session_state["ord_tab"] = tab


@st.fragment
def view_orders():
    """注文が入ってから発送するまでを、この1画面で行う（以前の「ホーム」と「注文」をまとめたもの）。"""
    orders_all = db.list_orders()
    unshipped = _unshipped(orders_all)
    pending = [o for o in unshipped if o["status"] == "pending"]
    summary = logic.milling_summary(pending)

    # ---- いまの量 ----
    genmai = [o for o in pending if o["category"] == "玄米"]
    genmai_kg = sum((o["weight_kg"] or 0) * (o["qty"] or 1) for o in genmai)
    with st.container(key="ordsum"):
        m1, m2, m3 = st.columns(3)
        m1.metric("精米する量", f"{summary['total_kg']:g} kg")
        m2.metric("玄米", f"{genmai_kg:g} kg", help="精米不要。そのまま用意してください")
        m3.metric("未出荷", f"{len(unshipped)} 件")
    _month_end_banner()

    # ---- 注文をさがす・集める（どの段階を見ていても使える） ----
    with st.container(key="ordbar"):
        a1, a2, a3, a4, a5 = st.columns([2.5, 1.25, 1.2, 1.35, 1])
        q = a1.text_input("検索", placeholder="🔍 お客様名・商品名で検索",
                          key="oq", label_visibility="collapsed").strip()
        if a2.button("＋ 注文追加", use_container_width=True, type="primary"):
            dlg_add_order()
        if a3.button("⟳ BASE取込", use_container_width=True):
            cfg = db.get_setting("base_config") or {}
            if not cfg.get("refresh_token"):
                st.warning("設定タブでBASE連携を登録してください。")
            else:
                def _imp_base():
                    r = base_api.fetch_orders_via_api()
                    if r.get("error"):
                        return False, r["error"]
                    return True, f"未発送{r.get('target', 0)}件中、新規 {r['added']} 件を取込みました"
                _run_bg("BASEの注文取込", _imp_base, lock_name="orders")
        if a4.button("⟳ Shopify取込", use_container_width=True):
            if not shopify_api.is_configured():
                st.warning("設定タブでShopify連携を登録してください。")
            else:
                def _imp_shop():
                    r = shopify_api.fetch_orders_via_api()
                    if r.get("error"):
                        return False, r["error"]
                    return True, f"{r.get('read', 0)}件を読み込み、新規 {r['added']} 件を取込みました"
                _run_bg("Shopifyの注文取込", _imp_shop, lock_name="orders")
        if a5.button("CSV取込", use_container_width=True):
            dlg_csv_import()

    # ---- 段階の切り替え。数字は、その段階で待っている注文の件数 ----
    n_mill = sum(1 for o in pending if o["needs_milling"] or o["category"] == "複合")
    counts = {"mill": n_mill, "ship": len(unshipped)}
    # 開いたときは、待っている作業がある段階から始める。一度選んだあとは変えない。
    # 毎回入れ直すのは、件数で表示名が変わったり同じボタンをもう一度押したりすると、選択が外れるため
    last = st.session_state.get("ord_tab_last") or ("mill" if n_mill or not unshipped else "ship")
    tab = st.session_state["ord_tab"] = st.session_state.get("ord_tab") or last
    st.session_state["ord_tab_last"] = tab
    with st.container(key="stepbar"):
        st.segmented_control(
            "段階", list(ORDER_TABS), key="ord_tab", label_visibility="collapsed",
            format_func=lambda t: ORDER_TABS[t] + (f" ({counts[t]})" if counts.get(t) else ""))

    # 精米・発送・集荷は、見ていない間も裏で描いておく（発送のチェックや集荷の入力が消えないように）
    hide = [f"ostep_{t}" for t in ("mill", "ship", "pickup") if q or t != tab] + (["stepbar"] if q else [])
    st.markdown("<style>" + "".join(f".st-key-{k}{{display:none !important}}" for k in hide) + "</style>",
                unsafe_allow_html=True)
    if q:
        _order_search(q, orders_all)

    # ======= 1 精米 =======
    groups: dict[str, dict] = {}
    for o in pending:
        qty = o["qty"] or 1
        if o["category"] == "複合" and o["milling_kg_override"]:
            key = f'{o["product_name"]}（精米{o["milling_kg_override"]:g}kg/個）'
            kg = o["milling_kg_override"] * qty
        elif o["needs_milling"]:
            key = o["product_name"]
            kg = (o["weight_kg"] or 0) * qty
        else:
            continue
        g = groups.setdefault(key, {"ids": [], "qty": 0, "kg": 0.0})
        g["ids"].append(o["id"])
        g["qty"] += qty
        g["kg"] += kg

    # 精米不要（玄米・やさい等）の用意リスト
    prep_groups: dict[str, dict] = {}
    for o in pending:
        if o["needs_milling"] or o["category"] == "複合":
            continue
        qty = o["qty"] or 1
        g = prep_groups.setdefault(o["product_name"], {"qty": 0, "kg": 0.0, "cat": o["category"]})
        g["qty"] += qty
        g["kg"] += (o["weight_kg"] or 0) * qty

    checks = [o for o in pending
              if o["category"] == "複合" and not o["milling_kg_override"]]
    with st.container(key="ostep_mill"):
        ui.step(1, "精米する",
                "精米が終わったら「精米完了」を押します。玄米・やさいは精米不要なので、そのまま用意してください",
                done=bool(unshipped) and not groups and not checks)

        if not groups and not checks:
            if unshipped:
                d1, d2 = st.columns([3, 1])
                d1.success("精米は終わっています。次は発送です")
                d2.button("発送へ", key="mill_to_ship", use_container_width=True,
                          on_click=_goto_tab, args=("ship",))
            elif not prep_groups:
                st.caption("注文を取り込むと、ここに精米する量が表示されます。")
        for key, g in sorted(groups.items(), key=lambda x: -x[1]["kg"]):
            c1, c2 = st.columns([3, 1])
            c1.markdown(
                f'<div class="mill-row"><span class="mill-big">{key}</span>'
                f'<span><b>{g["kg"]:g}kg</b>（×{g["qty"]}）</span></div>',
                unsafe_allow_html=True,
            )
            if c2.button("精米完了", key=f'mill{key}', use_container_width=True):
                db.update_order_status(g["ids"], "milled")
                st.toast(f"{key} を精米済みにしました", icon="✅")
                st.rerun(scope="fragment")
        for key, g in sorted(prep_groups.items(), key=lambda x: -x[1]["kg"]):
            kg_txt = f'<b>{g["kg"]:g}kg</b>（×{g["qty"]}）' if g["kg"] else f'×{g["qty"]}'
            st.markdown(
                f'<div class="mill-row"><span class="mill-big">{key}</span>'
                f'<span>{kg_txt}　'
                f'<span class="chip" style="color:#475569;background:#E2E8F0">精米不要</span></span></div>',
                unsafe_allow_html=True,
            )

        # 複合で精米量未入力のもの
        for o in checks:
            c1, c2 = st.columns([3, 1])
            c1.warning(f'⚠️ {o["customer_name"]}様の「{o["product_name"]}」は精米kgが未入力です')
            if c2.button("入力する", key=f'fix{o["id"]}', use_container_width=True):
                dlg_edit_order(o)

    # ======= 2 発送（選ぶ → 送り状 → 確定） =======
    with st.container(key="ostep_ship"):
        ui.step(2, "発送する", "注文を選ぶ → 送り状を印刷する → 出荷を確定する、の順に進めます")

        ship_orders = [o for o in unshipped if not o.get("handover")]
        hand_orders = [o for o in unshipped if o.get("handover")]
        sel_ids = []
        if not unshipped:
            st.caption("未出荷の注文はありません。")
        elif not ship_orders:
            st.caption("送り状が必要な注文はありません（手渡しのみ）。")
        else:
            ui.section("① 出荷する注文を選ぶ",
                       "チェックを入れた注文だけが、送り状と出荷確定の対象になります。精米待ちは最初は外れています")

            # チェックの初期値は「精米済みだけ入れる」。精米待ちは外した状態から始まる
            # （状態が変わったらキーも変わり、初期値に戻る）。
            def _sel_key(o):
                return f'sel{o["id"]}_{o["status"]}'

            def _set_checks(mode: str, orders=ship_orders):
                for o in orders:
                    st.session_state[_sel_key(o)] = (
                        True if mode == "all" else
                        False if mode == "none" else o["status"] == "milled")

            _k1, _k2, _k3 = st.columns(3)
            _k1.button("☑ 一括チェック", key="sel_all", use_container_width=True,
                       on_click=_set_checks, args=("all",))
            _k2.button("☐ 一括チェック解除", key="sel_none", use_container_width=True,
                       on_click=_set_checks, args=("none",))
            _k3.button("精米済みだけチェック", key="sel_milled", use_container_width=True,
                       on_click=_set_checks, args=("milled",))
            for o in ship_orders:
                c1, c2, c3 = st.columns([0.5, 4.7, 1.1])
                st.session_state.setdefault(_sel_key(o), o["status"] == "milled")
                checked = c1.checkbox(" ", key=_sel_key(o), label_visibility="collapsed")
                if checked:
                    sel_ids.append(o["id"])
                c2.markdown(ui.order_card(o, _order_meta(o)), unsafe_allow_html=True)
                with c3.popover("操作", use_container_width=True):
                    if st.button("✎ 編集", key=f'e{o["id"]}', use_container_width=True):
                        dlg_edit_order(o)
                    if o["status"] == "milled":
                        if st.button("↩ 精米待ちに戻す", key=f'um{o["id"]}', use_container_width=True):
                            db.update_order_status([o["id"]], "pending")
                            st.rerun(scope="fragment")
                    if st.button("✓ 出荷済みにする", key=f's1_{o["id"]}', use_container_width=True,
                                 help="この1件だけを、伝票番号もお店への発送連絡もなしで出荷済みにします"):
                        db.update_order_status([o["id"]], "shipped")
                        st.rerun(scope="fragment")
                if c3.button("取り消し", key=f'x{o["id"]}', use_container_width=True):
                    dlg_cancel_order(o)

            ui.section("② 送り状を印刷する（ヤマト）")
            sender = db.get_setting("sender") or {}
            if not sender.get("name"):
                st.warning("送り主が未設定です（設定タブで登録してください）")
            st.caption("お届け日・時間帯は各注文の「操作 → ✎編集」でお客様ごとに指定できます"
                       "（BASEの注文は自動で反映）。指定があれば送り状に印字されます。出荷予定日は自動で今日。")

            # 選択中の注文を発送方法で分ける（宅急便とネコポスは別々に発行・印刷する）
            _kind_of = {o["id"]: yamato.ship_type_of(o) for o in ship_orders}
            n_taku = sum(1 for i in sel_ids if _kind_of.get(i) != "nekopos")
            n_neko = sum(1 for i in sel_ids if _kind_of.get(i) == "nekopos")

            def _build_csv_for_selected(kind: str | None = None):
                """kind: "takkyubin"=宅急便のみ / "nekopos"=ネコポスのみ / None=選択すべて"""
                def _want(o):
                    if o["id"] not in set(sel_ids):
                        return False
                    if kind is None:
                        return True
                    return (yamato.ship_type_of(o) == "nekopos") == (kind == "nekopos")
                for o in [o for o in unshipped if _want(o)]:
                    # 出荷予定日は今日。お届け日/時間帯は各注文の設定をそのまま使う
                    db.update_order(o["id"], {"ship_date": today().strftime("%Y/%m/%d")})
                targets = [o for o in _unshipped(db.list_orders()) if _want(o)]
                return yamato.export_csv(targets, sender)

            # B2で発行して自動印刷（PCの常駐エージェントが実行）
            # 宅急便とネコポスは送り状の様式・用紙が違うので、ボタンを分けて別々に発行・印刷する
            _b1, _b2 = st.columns(2)
            _help = ("PCの常駐プログラムがB2クラウドに送り状を発行し、PDFを既定プリンタへ自動印刷します"
                     "（PCとプリンタが起動している必要があります）")
            _run_kind = None
            if _b1.button(f"📦 宅急便を発行して自動印刷（{n_taku}件）", type="primary",
                          use_container_width=True, disabled=not n_taku, help=_help):
                _run_kind = "takkyubin"
            if _b2.button(f"✉ ネコポスを発行して自動印刷（{n_neko}件）", type="primary",
                          use_container_width=True, disabled=not n_neko, help=_help):
                _run_kind = "nekopos"
            if _run_kind:
                import base64

                def _payload(kind=_run_kind):
                    return {"csv_b64": base64.b64encode(_build_csv_for_selected(kind)).decode()}
                _queue_agent_job("b2_print", _payload,
                                 "ネコポスの発行・自動印刷" if _run_kind == "nekopos" else "宅急便の発行・自動印刷")

            pr = db.get_setting("b2_print_result")
            if pr and not pr.get("pending"):
                st.caption(("✓ " if pr.get("ok") else "⚠ ") + f'前回の発行・印刷（{pr.get("at","")}）：{pr.get("summary","")}')

            # ☁ クラウドで発行して印刷（PC不要）：メール印刷の設定が済んでいる時だけ表示
            from lib import mailer as _mailer
            if _mailer.is_configured()[0]:
                _c1, _c2 = st.columns(2)
                _chelp = "このアプリ（クラウド）がB2で送り状を発行し、PDFをプリンタへメール送信して印刷します。PCは不要。"
                if _c1.button(f"☁ 宅急便をクラウドで印刷（{n_taku}件）",
                              use_container_width=True, disabled=not n_taku, help=_chelp):
                    _cloud_issue_and_print(lambda: _build_csv_for_selected("takkyubin"), "宅急便")
                if _c2.button(f"☁ ネコポスをクラウドで印刷（{n_neko}件）",
                              use_container_width=True, disabled=not n_neko, help=_chelp):
                    _cloud_issue_and_print(lambda: _build_csv_for_selected("nekopos"), "ネコポス")

            with st.expander("CSVだけ作る（手動でB2に取り込む／控え）"):
                if st.button(f"ヤマトCSVを作成（{len(sel_ids)}件）", use_container_width=True,
                             disabled=not sel_ids):
                    csv_bytes = _build_csv_for_selected()
                    st.session_state["csv_data"] = csv_bytes
                    res = exporter.save_or_reserve(csv_bytes)
                    if res["mode"] == "saved":
                        st.success(f"デスクトップの『ヤマト出荷CSV』に保存しました\n\n{res['path']}")
                    else:
                        st.success("CSVを作成しました。下のボタンで保存できます。")
                if st.session_state.get("csv_data"):
                    st.download_button(
                        "↓ 送り状CSVをダウンロード", data=st.session_state["csv_data"],
                        file_name=exporter.make_filename(), mime="text/csv",
                        use_container_width=True,
                    )

            ui.section("③ 出荷を確定する",
                       "送り状を印刷できたら押します。伝票番号を取り込んで出荷済みにし、BASE・Shopifyにも反映します")
            # 出荷確定するのは、①でチェックが入っている注文だけ（外した人・精米前の人は確定しない）
            _sel_set = set(sel_ids)
            _n_wait = sum(1 for o in unshipped if o["id"] in _sel_set and o["status"] == "pending")
            if _n_wait:
                st.warning(f"精米待ちのままの注文が{_n_wait}件、選択に入っています。"
                           "精米がまだの人は、①のチェックを外してください（外した人は出荷確定しません）。")
            if st.button(f"B2から伝票番号を取得して出荷完了（選んだ{len(sel_ids)}件だけ）", type="primary",
                         use_container_width=True, disabled=not sel_ids,
                         help="①でチェックを入れた注文だけを対象に、PCの常駐プログラムがB2クラウドから発行済データを取得し、照合→伝票番号記録→出荷完了→BASE反映まで自動処理します。チェックを外した人は出荷確定されません（PCが起動している必要があります）"):
                _start_agent("b2_fetch_request", "b2_fetch_progress", "b2_fetch_result",
                             "伝票番号の取得・出荷確定",
                             payload_key="b2_fetch_payload", payload={"order_ids": list(sel_ids)})

            with st.expander("その他の確定方法（自動取得が使えないとき）"):
                if st.button("発行済データCSVを手動で取り込む", use_container_width=True):
                    dlg_confirm_shipment()
                if st.button(f"✓ 選択中の{len(sel_ids)}件を伝票番号なしで出荷完了",
                             use_container_width=True, disabled=not sel_ids,
                             help="伝票番号は記録されませんが、出荷済みにしてBASEへ発送完了を送ります"):
                    targets = [o for o in unshipped if o["id"] in set(sel_ids)]
                    msgs, komeful_flag = [], False
                    for o in targets:
                        res = shipping.dispatch_to_channel(o)
                        if res is not None:
                            ok, msg = res
                            msgs.append(("✓ " if ok else "⚠ ") + f' {o["customer_name"]}様：{msg}')
                        elif o["channel"] == "komeful":
                            komeful_flag = True
                    db.update_order_status(sel_ids, "shipped")
                    st.success(f"{len(sel_ids)} 件を出荷済みにしました。")
                    for m in msgs:
                        st.write(m)
                    if komeful_flag:
                        st.link_button("コメフルの出荷処理を開く", komeful.SELLER_URL, use_container_width=True)
                    st.rerun(scope="fragment")

        b2res = db.get_setting("b2_fetch_result")
        if b2res and not b2res.get("pending"):
            icon = "✓" if b2res.get("ok") else "⚠"
            st.caption(f'{icon} 前回の自動取得（{b2res.get("at","")}）：{b2res.get("summary","")}')
            for m in b2res.get("messages", []):
                st.caption(m)
            st.caption("伝票番号は「出荷済み」から、お客様へ送る文面ごとコピーできます。")

        # ===== 手渡しの注文（送り状なし）=====
        if hand_orders:
            ui.section("手渡しの注文（送り状なし）",
                       "直接お渡しする注文です。送り状の作成・印刷・配送はありません")
            for o in hand_orders:
                h1, h2 = st.columns([6, 1.1])
                h1.markdown(ui.order_card(o, _order_meta(o)), unsafe_allow_html=True)
                with h2.popover("操作", use_container_width=True):
                    if st.button("✎ 編集", key=f'he{o["id"]}', use_container_width=True):
                        dlg_edit_order(o)
                    if o["status"] == "milled":
                        if st.button("↩ 精米待ちに戻す", key=f'hum{o["id"]}',
                                     use_container_width=True):
                            db.update_order_status([o["id"]], "pending")
                            st.rerun(scope="fragment")
                    if st.button("✓ 出荷済みにする", key=f's2_{o["id"]}', use_container_width=True,
                                 help="この1件だけを、伝票番号もお店への発送連絡もなしで出荷済みにします"):
                        db.update_order_status([o["id"]], "shipped")
                        st.rerun(scope="fragment")
                if h2.button("取り消し", key=f'hx{o["id"]}', use_container_width=True):
                    dlg_cancel_order(o)
            if st.button(f"🤝 手渡しで完了にする（{len(hand_orders)}件）",
                         use_container_width=True,
                         help="送り状なしで出荷済みにします。BASEの注文は発送完了も送ります。"):
                def _hand_done(orders=[dict(o) for o in hand_orders]):
                    msgs, komeful_flag = [], False
                    for o in orders:
                        res = shipping.dispatch_to_channel(o)
                        if res is not None:
                            ok, msg = res
                            msgs.append(("✓ " if ok else "⚠ ") + f'{o["customer_name"]}様：{msg}')
                        elif o["channel"] == "komeful":
                            komeful_flag = True
                    db.update_order_status([o["id"] for o in orders], "shipped")
                    text = f"{len(orders)} 件を手渡し完了（出荷済み）にしました。" + " ".join(msgs)
                    if komeful_flag:
                        text += "（コメフルの注文は、コメフル側で出荷処理をしてください）"
                    return True, text
                _run_bg(f"手渡し{len(hand_orders)}件を完了", _hand_done, lock_name="orders")

    # ======= 3 集荷 =======
    with st.container(key="ostep_pickup"):
        ui.step(3, "集荷を依頼する",
                "送り状を貼ったら、ヤマトに集荷を依頼します。日時を選ぶだけ。個数は自動で入ります")

        p1, p2, p3 = st.columns([2, 2, 1])
        # 当日も選べる。実際に当日が可能かは時間帯の締切しだい（ヤマト側で判定）
        pdate = p1.date_input("集荷希望日", value=today(), min_value=today(),
                              max_value=today() + timedelta(days=7), key="pickup_date")
        # 当日は受付締切で時間帯が減る（例：昼すぎには「13時まで」が消える）。ヤマトの画面で
        # 実際に選べた時間帯を確認済みなら、当日はそれだけを選択肢にする。
        _opts = db.get_setting("b2_pickup_options") or {}
        _opts_at = _opts.get("at", "")
        _opts_fresh = bool(_opts.get("ok") and _opts.get("today") and _opts_at[:10] == today().isoformat())
        _times = list(PICKUP_TIMES)
        if pdate == today() and _opts_fresh:
            _times = list(_opts["today"])
        ptime = p2.selectbox("集荷時間帯", _times, key="pickup_time")
        default_cnt = int(db.get_setting("last_shipped_count") or 1)
        pcnt = p3.number_input("個数", min_value=1, value=max(1, default_cnt), step=1,
                               key="pickup_count")
        if pdate == today():
            if _opts_fresh:
                st.caption(f'ヤマトの画面で確認済み（{_opts_at[11:16]}時点）：本日いま選べる時間帯は '
                           f'{"、".join(t for t in _opts["today"] if t != "指定なし") or "なし"}。'
                           "時刻が進むと減るので、迷ったら下で確認し直してください。")
            elif _opts.get("ok") is False and _opts_at[:10] == today().isoformat():
                st.caption(f'⚠ 選べる時間帯を確認できませんでした：{_opts.get("error", "")}')
            else:
                st.caption("※当日の集荷は地域ごとの受付締切時刻まで。締切を過ぎた時間帯は選べません。"
                           "いま選べる時間帯は「いま選べる時間帯を確認」で調べられます。")
            if st.button("🔎 いま選べる時間帯を確認（依頼は送りません）", key="pickup_check",
                         help="PCの常駐プログラムがヤマトにログインし、本日いま選べる時間帯だけを読み取ります"):
                _start_agent("b2_pickup_request", "b2_pickup_progress", "b2_pickup_result",
                             "集荷の時間帯確認", payload_key="b2_pickup_payload",
                             payload={"options_only": True})
        pnote = st.text_input("集荷依頼に関するご要望（任意）", key="pickup_note",
                              placeholder="例：インターホンで2階を呼んでください",
                              help="ヤマトの集荷依頼フォームの『ご要望』欄にそのまま入力されます")

        if st.button("集荷を依頼する", type="primary", use_container_width=True,
                     help="PCの常駐プログラムがヤマトに自動ログインして集荷依頼を送ります（PCが起動している必要があります）"):
            _start_agent("b2_pickup_request", "b2_pickup_progress", "b2_pickup_result",
                         "集荷依頼", payload_key="b2_pickup_payload", payload={
                             "date": pdate.strftime("%Y/%m/%d"), "time": ptime,
                             "count": int(pcnt), "note": pnote.strip(),
                             "dry_run": False, "explore": False,
                         })

        pres = db.get_setting("b2_pickup_result")
        if pres and not pres.get("pending"):
            icon = "✓" if pres.get("ok") else "⚠"
            st.caption(f'{icon} 前回の集荷依頼（{pres.get("at","")}）：{pres.get("summary","")}')

    # ======= 出荷済み・取り消し（件数が多いので、選んだときだけ描く） =======
    if not q and tab == "done":
        shipped = [o for o in orders_all if o["status"] == "shipped"]
        _recent_shipments(orders_all)
        ui.section("出荷済みの注文", f"{len(shipped)} 件")
        _order_list(shipped, "ord_done_n", "done")
    elif not q and tab == "cancel":
        _cancelled_list("")


# ===========================================================================
# 👤 顧客（一覧・追加・編集）
# ===========================================================================
@st.fragment
def view_customers():
    c1, c2 = st.columns([3, 1.2])
    q = c1.text_input("検索", placeholder="🔍 名前・住所で検索",
                      key="cq", label_visibility="collapsed")
    if c2.button("＋ 新規追加", use_container_width=True):
        dlg_customer(None)

    with st.expander("ヤマトから過去の発送を取り込む（顧客マスタを自動更新）"):
        st.caption("B2クラウドの発行済データを取得して、お届け先を顧客マスタに登録し、過去注文として記録します。"
                   "同じ伝票番号は重複しません。売上・分析の元データになります。")
        if st.button("過去の発送をまとめて取り込む", type="primary", use_container_width=True,
                     help="PCの常駐プログラムがB2クラウドに自動ログインして発行済データを取得します（PC起動が必要・ヤマト利用時間 7:00〜25:00）"):
            _start_agent("b2_history_request", "b2_history_progress", "b2_history_result",
                         "過去の発送の取り込み")
        hres = db.get_setting("b2_history_result")
        if hres and not hres.get("pending"):
            icon = "✓" if hres.get("ok") else "⚠"
            st.caption(f'{icon} 前回（{hres.get("at","")}）：{hres.get("summary","")}')

    customers = db.list_customers()
    if q.strip():
        key = logic.normalize_text(q)
        customers = [c for c in customers
                     if key in logic.normalize_text(c["name"])
                     or key in logic.normalize_text(c["address"])]

    all_orders = db.list_orders()
    order_counts: dict[int, int] = {}
    for o in logic.countable_orders(all_orders):
        order_counts[o["customer_id"]] = order_counts.get(o["customer_id"], 0) + 1
    has_rows = {o["customer_id"] for o in all_orders}     # 削除できるのは記録が1件も無いお客様だけ
    has_rows |= {o.get("customer_id") for o in db.list_cancelled_orders()}

    st.caption(f"{len(customers)} 名")
    shown = _shown_count("cust_n", q.strip())
    for c in customers[:shown]:
        n = order_counts.get(c["id"], 0)
        if st.session_state.get("del_cust") == c["id"]:
            st.markdown(
                f'<div class="o-card" style="border-color:#E07A7A66">'
                f'<span class="o-name">{c["name"]} 様</span> を削除しますか？</div>',
                unsafe_allow_html=True)
            d1, d2 = st.columns(2)
            if d1.button("🗑 削除する", key=f'cdy{c["id"]}', type="primary",
                         use_container_width=True):
                db.delete_customer(c["id"])
                st.session_state.pop("del_cust", None)
                st.rerun(scope="fragment")
            if d2.button("やめる", key=f'cdn{c["id"]}', use_container_width=True):
                st.session_state.pop("del_cust", None)
                st.rerun(scope="fragment")
            continue
        k1, k2 = st.columns([6, 1])
        k1.markdown(
            f'<div class="o-card"><span class="o-name">{c["name"]} 様</span>　'
            f'<span class="o-meta">注文 {n} 回</span>'
            f'<div class="o-meta">〒{c["zip"]}　{c["address"]}{c["address2"] or ""}　☎ {c["tel"]}</div></div>',
            unsafe_allow_html=True,
        )
        with k2.popover("操作", use_container_width=True):
            if st.button("✎ 編集", key=f'ce{c["id"]}', use_container_width=True):
                dlg_customer(c)
            if c["id"] not in has_rows:
                if st.button("🗑 削除", key=f'cd{c["id"]}', use_container_width=True):
                    st.session_state["del_cust"] = c["id"]
                    st.rerun(scope="fragment")
            else:
                st.caption("注文履歴があるため削除不可")
    _more_buttons("cust_n", shown, len(customers), "名")


# ===========================================================================
# ⚙ 設定
# ===========================================================================
def view_settings():
    tab_sender, tab_prod, tab_base, tab_shopify, tab_print, tab_data = st.tabs(
        ["送り主", "商品", "BASE連携", "Shopify連携", "印刷", "データ"]
    )

    with tab_sender:
        s = db.get_setting("sender") or {}
        with st.form("sender_form"):
            c1, c2 = st.columns(2)
            name = c1.text_input("ご依頼主名", s.get("name", ""))
            kana = c2.text_input("フリガナ", s.get("kana", ""))
            c3, c4 = st.columns([1, 2])
            zipc = c3.text_input("郵便番号", s.get("zip", ""))
            addr = c4.text_input("住所", s.get("address", ""))
            c5, c6 = st.columns(2)
            addr2 = c5.text_input("建物名等", s.get("address2", ""))
            tel = c6.text_input("電話番号", s.get("tel", ""))
            st.markdown("**請求先（ヤマト発払いの運賃請求先）**")
            st.caption("送り状の発行に必須です。ヤマトの『お客さまコード』と『運賃管理番号』を入れます。")
            c7, c8 = st.columns(2)
            ccode = c7.text_input("ご請求先顧客コード", s.get("customer_code", ""),
                                  help="ヤマトのお客さまコード（例：08060303705）")
            sno = c8.text_input("運賃管理番号", s.get("shipping_no", ""),
                                help="通常は 01")
            if st.form_submit_button("保存", type="primary"):
                db.set_setting("sender", {
                    "name": name, "kana": kana, "tel": tel,
                    "zip": zipc, "address": addr, "address2": addr2,
                    "customer_code": ccode.strip(), "shipping_no": sno.strip(),
                })
                st.success("保存しました。")

    with tab_prod:
        st.caption("「精米が必要」の商品だけが精米量に加算されます。『品名(送り状用)』が送り状に印字されます。"
                   "『発送方法』はその商品の送り状の初期値です（注文ごとに変更もできます）。"
                   "『単価』は売上ダッシュボード・顧客分析に使います（売上＝単価×個数）。")
        products = db.list_products(active_only=False)
        pdf = pd.DataFrame([{
            "商品名": p["name"], "区分": p["category"], "重量kg": p["weight_kg"],
            "単価(円)": int(p.get("price") or 0),
            "精米が必要": bool(p["needs_milling"]), "品名(送り状用)": p["yamato_name"],
            "発送方法": "ネコポス" if p.get("ship_type") == "nekopos" else "宅急便（発払い）",
            "並び順": p["sort_order"], "有効": bool(p["active"]),
        } for p in products])
        edited = st.data_editor(
            pdf, use_container_width=True, hide_index=True, num_rows="dynamic",
            column_config={
                "区分": st.column_config.SelectboxColumn("区分", options=["精米", "玄米", "複合", "その他"]),
                "単価(円)": st.column_config.NumberColumn("単価(円)", min_value=0, step=100, format="%d"),
                "精米が必要": st.column_config.CheckboxColumn("精米が必要"),
                "発送方法": st.column_config.SelectboxColumn("発送方法", options=list(SHIP_PROD_OPTS)),
                "有効": st.column_config.CheckboxColumn("有効"),
            },
            key="prod_editor",
        )
        if st.button("商品を保存", type="primary"):
            for _, r in edited.iterrows():
                if not str(r["商品名"]).strip():
                    continue
                db.upsert_product({
                    "name": r["商品名"], "category": r["区分"] or "その他",
                    "weight_kg": float(r["重量kg"] or 0),
                    "price": float(r["単価(円)"] or 0),
                    "needs_milling": 1 if r["精米が必要"] else 0,
                    "yamato_name": r["品名(送り状用)"] or r["商品名"],
                    "sort_order": int(r["並び順"] or 0),
                    "active": 1 if r["有効"] else 0,
                    "ship_type": SHIP_PROD_OPTS.get(r["発送方法"], ""),
                })
            st.success("保存しました。")
            st.rerun()

    with tab_base:
        cfg = db.get_setting("base_config") or {}
        if cfg.get("refresh_token"):
            st.success("BASE連携は設定済みです（自動取込・自動出荷が使えます）")
        with st.form("base_form"):
            client_id = st.text_input("Client ID", cfg.get("client_id", ""))
            client_secret = st.text_input("Client Secret", cfg.get("client_secret", ""), type="password")
            redirect_uri = st.text_input("Redirect URI", cfg.get("redirect_uri", ""))
            refresh_token = st.text_input("リフレッシュトークン", cfg.get("refresh_token", ""), type="password")
            if st.form_submit_button("保存", type="primary"):
                db.set_setting("base_config", {
                    "client_id": client_id, "client_secret": client_secret,
                    "redirect_uri": redirect_uri, "refresh_token": refresh_token,
                })
                st.success("保存しました。")

        st.divider()
        ui.section("発送通知メッセージ", "出荷確定でBASEからお客様へ送る発送メールに添える文面です")
        st.caption("文中の ○○ は自動でお客様のお名前に置き換わります。")
        with st.form("dispatch_msg_form"):
            msg = st.text_area(
                "発送通知の文面", db.get_setting("dispatch_message") or DEFAULT_DISPATCH_MESSAGE,
                height=240,
            )
            if st.form_submit_button("保存", type="primary"):
                db.set_setting("dispatch_message", msg)
                st.success("保存しました。")

    with tab_shopify:
        scfg = db.get_setting("shopify_config") or {}
        if shopify_api.is_configured():
            st.success("Shopify連携は設定済みです（自動取込・自動出荷が使えます）")
        st.caption("Shopify Dev Dashboard（dev.shopify.com）でアプリを作成し、"
                   "アプリのURLをこのアプリ自身（" + _APP_BASE_URL + "）にして、"
                   "許可されたリダイレクトURLにも同じアドレスを登録してください。"
                   "APIアクセスのスコープは " + shopify_api.AUTH_SCOPES.replace(",", "・") + "。"
                   "下にショップドメインとクライアントID・"
                   "シークレット（アプリ設定の「資格情報」）を保存し、"
                   "「Shopifyと連携する」を押すと許可画面へ進みます。")
        with st.form("shopify_form"):
            shop_domain = st.text_input("ショップドメイン", scfg.get("shop_domain", ""),
                                        placeholder="example.myshopify.com")
            client_id = st.text_input("クライアントID", scfg.get("client_id", ""))
            client_secret = st.text_input("クライアントシークレット",
                                          scfg.get("client_secret", ""), type="password")
            access_token = st.text_input(
                "Admin APIアクセストークン（連携すると自動で入ります。直接貼り付けも可）",
                scfg.get("access_token", ""), type="password", placeholder="shpat_...")
            if st.form_submit_button("保存", type="primary"):
                db.set_setting("shopify_config", {
                    "shop_domain": shop_domain.strip(), "client_id": client_id.strip(),
                    "client_secret": client_secret.strip(), "access_token": access_token.strip(),
                })
                st.success("保存しました。")
                st.rerun()
        if shopify_api.oauth_ready():
            shop = shopify_api.shop_domain()
            url = shopify_api.authorize_url(shop, _APP_BASE_URL, "shopify_install")
            st.link_button("🔗 Shopifyと連携する（許可画面を開く）", url, use_container_width=True)
        else:
            st.caption("ショップドメイン・クライアントID・シークレットを保存すると、"
                       "連携ボタンが出ます。")

    with tab_print:
        from lib import mailer
        ui.section("クラウド印刷（PC不要）",
                   "送り状をクラウドで発行し、PDFをプリンタへメール送信して印刷します")
        st.caption("EP-810A など Epson Connect『メールプリント』対応機が必要です。"
                   "下の項目を入れて保存するだけ（Streamlit Cloudの設定は不要）。")

        mc = db.get_setting("mail_config") or {}
        with st.form("mail_form"):
            pe = st.text_input("① プリンタのメールプリント宛先",
                               value=db.get_setting("print_email") or "",
                               placeholder="xxxxxxxx@print.epsonconnect.com")
            muser = st.text_input("② 送信元メールアドレス（Gmail）",
                                  value=mc.get("user", ""), placeholder="abekeyn@gmail.com")
            mpass = st.text_input("③ アプリパスワード（Gmailで発行した16桁）",
                                  value=mc.get("password", ""), type="password",
                                  help="Googleアカウント→セキュリティ→アプリパスワードで作成")
            with st.expander("詳細（通常は変更不要）"):
                mhost = st.text_input("SMTPサーバー", value=mc.get("host", "smtp.gmail.com"))
                mport = st.text_input("ポート", value=str(mc.get("port", "587")))
                mfrom = st.text_input("差出人（空なら送信元と同じ）", value=mc.get("from", ""))
            if st.form_submit_button("保存", type="primary"):
                db.set_setting("print_email", pe.strip())
                db.set_setting("mail_config", {
                    "host": (mhost or "smtp.gmail.com").strip(),
                    "port": (mport or "587").strip(),
                    "user": muser.strip(), "password": mpass.strip(),
                    "from": (mfrom or muser).strip(),
                })
                st.success("保存しました。")

        ok, why = mailer.is_configured()
        if ok:
            st.success("✅ メール印刷の設定はそろっています。")
        else:
            st.warning(f"あと少し：{why}")

        if st.button("メール設定をテスト（自分宛に送信）"):
            tok, tmsg = mailer.send_test()
            (st.success if tok else st.error)(tmsg)

        with st.expander("Gmailアプリパスワードの作り方"):
            st.markdown(
                "1. **2段階認証プロセスをオン**にする（Googleアカウント→セキュリティ）\n"
                "2. **https://myaccount.google.com/apppasswords** を開く\n"
                "3. 名前（例：kome-print）を入れて**作成** → 表示された**16桁**をコピー\n"
                "4. 上の③に貼り付けて保存\n\n"
                "※プリンタ側（Epson Connect）の『受信を許可するアドレス』に、"
                "この②のGmailを必ず追加してください。"
            )

    with tab_data:
        ui.section("ホーム画面に追加（アプリのように使う）",
                   "スマホのホーム画面に置くと、専用アイコンから全画面で起動できます")
        with st.expander("追加のしかた（iPhone / Android）"):
            st.markdown(
                "**iPhone（Safari）**\n"
                "1. このページを **Safari** で開く（Chrome等では不可）\n"
                "2. 下の **共有ボタン（□に↑）** をタップ\n"
                "3. **「ホーム画面に追加」** を選ぶ → 右上の **追加**\n\n"
                "**Android（Chrome）**\n"
                "1. このページを **Chrome** で開く\n"
                "2. 右上の **︙（メニュー）** をタップ\n"
                "3. **「ホーム画面に追加」／「アプリをインストール」** を選ぶ\n\n"
                "追加後はアイコンから起動すると、アドレスバーのない全画面（濃紺）で開きます。"
            )

        st.divider()
        ui.section("顧客データの取込", "ヤマトB2クラウドの発行済データCSVから顧客を登録します")
        up = st.file_uploader("発行済データCSV", type=["csv"], key="reimport")
        hist = st.checkbox("過去の注文も記録する（出荷済み扱い）", value=False)
        if up is not None and st.button("取り込む（顧客データ）"):
            r = seed.import_issued_csv(up.getvalue(), import_history=hist)
            db.clear_cache()
            st.success(f"顧客 +{r['customers']} 名／注文 +{r['orders']} 件")

        st.divider()
        ui.section("ログアウト")
        if st.button("ログアウト"):
            st.session_state.pop("authed", None)
            st.rerun()

        st.divider()
        ui.section("全データの初期化",
                   "注文・顧客・設定をすべて消去します（元に戻せません）。帳簿（食糧法第48条）の手入力記録は3年間の保存義務があるため消しません")
        confirm = st.text_input('「リセット」と入力すると実行できます', "")
        if st.button("全データをリセット", disabled=(confirm != "リセット")):
            db.reset_all()
            st.success("初期化しました。再読み込みすると初期状態になります。")


# ===========================================================================
# 📊 分析（売上ダッシュボード・顧客分析）
# ===========================================================================
def _man(v: float) -> str:
    """金額を万単位の短い表記に（1万円以上は『16.8万』、未満はカンマ区切り）。"""
    return f"{v / 10000:.1f}万" if v >= 10000 else f"{v:,.0f}"


def _gold_gradient(horizontal: bool = False):
    """金色の線形グラデーション（縦棒は上明→下暗、横棒は左明→右暗）。"""
    coords = dict(x1=0, x2=1, y1=0, y2=0) if horizontal else dict(x1=0, x2=0, y1=0, y2=1)
    return alt.Gradient(
        gradient="linear",
        stops=[alt.GradientStop(color="#EBCC72", offset=0.0),
               alt.GradientStop(color="#B5862B", offset=1.0)],
        **coords,
    )


_AX_LBL = "#CFCBDD"
_AX_LINE = "#3A3D63"


def _sales_bar_chart(mrows):
    """月別売上の縦棒グラフ（金グラデ・角丸・値ラベル付き）。"""
    df = pd.DataFrame([{"年月": m["年月"], "売上": float(m["売上"]),
                        "件数": m["件数"], "表示": _man(m["売上"])} for m in mrows])
    maxv = max([1.0, *df["売上"]])
    base = alt.Chart(df)
    bars = base.mark_bar(cornerRadiusTopLeft=7, cornerRadiusTopRight=7,
                         color=_gold_gradient()).encode(
        x=alt.X("年月:N", sort=None,
                scale=alt.Scale(paddingInner=0.45, paddingOuter=0.25),
                axis=alt.Axis(title=None, labelAngle=0, labelColor=_AX_LBL,
                              domainColor=_AX_LINE, tickColor=_AX_LINE,
                              labelFontSize=12, labelPadding=8)),
        y=alt.Y("売上:Q", axis=None, scale=alt.Scale(domain=[0, maxv * 1.18])),
        tooltip=[alt.Tooltip("年月:N", title="年月"),
                 alt.Tooltip("売上:Q", title="売上", format=",.0f"),
                 alt.Tooltip("件数:Q", title="件数")],
    )
    labels = base.mark_text(dy=-9, color="#F2EDE0", fontSize=12,
                            fontWeight="bold").encode(
        x=alt.X("年月:N", sort=None), y="売上:Q", text="表示:N")
    return ((bars + labels).properties(height=300)
            .configure_view(stroke=None)
            .configure(background="rgba(0,0,0,0)")
            .configure_axis(grid=False))


def _product_bar_chart(psales):
    """商品別売上の横棒グラフ（売上の多い順・値ラベル付き）。"""
    df = pd.DataFrame([{"商品": p["商品"], "売上": float(p["売上"]),
                        "個数": p["個数"], "表示": _man(p["売上"])} for p in psales])
    maxv = max([1.0, *df["売上"]])
    base = alt.Chart(df)
    bars = base.mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6,
                         color=_gold_gradient(horizontal=True)).encode(
        y=alt.Y("商品:N", sort="-x",
                axis=alt.Axis(title=None, labelColor="#EAE5D6", labelFontSize=12,
                              domainColor=_AX_LINE, tickColor=_AX_LINE, labelLimit=180)),
        x=alt.X("売上:Q", axis=None, scale=alt.Scale(domain=[0, maxv * 1.18])),
        tooltip=[alt.Tooltip("商品:N", title="商品"),
                 alt.Tooltip("売上:Q", title="売上", format=",.0f"),
                 alt.Tooltip("個数:Q", title="個数")],
    )
    labels = base.mark_text(align="left", dx=6, color="#F2EDE0", fontSize=12,
                            fontWeight="bold").encode(
        y=alt.Y("商品:N", sort="-x"), x="売上:Q", text="表示:N")
    return ((bars + labels).properties(height=max(130, len(df) * 44))
            .configure_view(stroke=None)
            .configure(background="rgba(0,0,0,0)")
            .configure_axis(grid=False))


def _segment_bar_chart(summary):
    """属性別の人数を、属性ごとの色で横棒表示する。"""
    df = pd.DataFrame([{"属性": s["属性"], "人数": s["人数"]} for s in summary])
    domain = [s["属性"] for s in summary]
    rng = [s["色"] for s in summary]
    maxv = max([1, *df["人数"]])
    base = alt.Chart(df)
    bars = base.mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6).encode(
        y=alt.Y("属性:N", sort=domain, scale=alt.Scale(paddingInner=0.4),
                axis=alt.Axis(title=None, labelColor="#EAE5D6", labelFontSize=13,
                              domainColor=_AX_LINE, tickColor=_AX_LINE)),
        x=alt.X("人数:Q", axis=None, scale=alt.Scale(domain=[0, maxv * 1.2])),
        color=alt.Color("属性:N", scale=alt.Scale(domain=domain, range=rng), legend=None),
        tooltip=[alt.Tooltip("属性:N", title="属性"), alt.Tooltip("人数:Q", title="人数")],
    )
    labels = base.mark_text(align="left", dx=6, color="#F2EDE0", fontSize=12,
                            fontWeight="bold").encode(
        y=alt.Y("属性:N", sort=domain), x="人数:Q", text=alt.Text("人数:Q", format="d"))
    return ((bars + labels).properties(height=max(150, len(df) * 48))
            .configure_view(stroke=None)
            .configure(background="rgba(0,0,0,0)")
            .configure_axis(grid=False))


def _top_customers_chart(stats, n: int = 8):
    """累計購入額の多い顧客 上位nを横棒で表示する。"""
    rows = sorted(stats, key=lambda x: x["累計金額"], reverse=True)[:n]
    df = pd.DataFrame([{"顧客": r["顧客"], "累計金額": float(r["累計金額"]),
                        "回数": r["回数"], "表示": _man(r["累計金額"])} for r in rows])
    maxv = max([1.0, *df["累計金額"]])
    base = alt.Chart(df)
    bars = base.mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6,
                         color=_gold_gradient(horizontal=True)).encode(
        y=alt.Y("顧客:N", sort="-x", scale=alt.Scale(paddingInner=0.35),
                axis=alt.Axis(title=None, labelColor="#EAE5D6", labelFontSize=12,
                              domainColor=_AX_LINE, tickColor=_AX_LINE, labelLimit=160)),
        x=alt.X("累計金額:Q", axis=None, scale=alt.Scale(domain=[0, maxv * 1.18])),
        tooltip=[alt.Tooltip("顧客:N", title="顧客"),
                 alt.Tooltip("累計金額:Q", title="累計金額", format=",.0f"),
                 alt.Tooltip("回数:Q", title="回数")],
    )
    labels = base.mark_text(align="left", dx=6, color="#F2EDE0", fontSize=12,
                            fontWeight="bold").encode(
        y=alt.Y("顧客:N", sort="-x"), x="累計金額:Q", text="表示:N")
    return ((bars + labels).properties(height=max(130, len(df) * 40))
            .configure_view(stroke=None)
            .configure(background="rgba(0,0,0,0)")
            .configure_axis(grid=False))


def view_analytics():
    tab_sales, tab_cust = st.tabs(["売上", "顧客"])
    orders = logic.countable_orders(db.list_orders())     # 取込と注文の二重は数えない

    with tab_sales:
        if not any(p.get("price") for p in db.list_products(active_only=False)):
            st.info("売上金額を出すには、設定 → 商品 で各商品の『単価(円)』を入力してください。")
        sales_orders = sales.as_order_rows(sales.records())
        st.caption("売上＝消費者向けの出荷（商品の単価×個数）＋店舗・請求先への納品"
                   "（発行済みの領収書、領収書の無いものは確定済みの請求書の金額）。"
                   "在庫・帳簿・収支と同じ数え方で、同じ納品を二重には数えません。")
        months = analytics.monthly_sales(sales_orders)
        years = analytics.yearly_sales(sales_orders)
        if not months:
            st.caption("まだ集計できる注文がありません。")
        else:
            this_year = today().year
            ty = next((y["売上"] for y in years if y["年"] == this_year), 0)
            ly = next((y["売上"] for y in years if y["年"] == this_year - 1), 0)
            total = sum(m["売上"] for m in months)
            ocount = sum(m["件数"] for m in months)
            avg = total / ocount if ocount else 0

            # 前年比
            if ly:
                rate = (ty - ly) / ly * 100
                cls = "up" if rate >= 0 else "down"
                yoy = f'前年比 <span class="{cls}">{rate:+.0f}%</span>'
            else:
                yoy = "前年データなし"

            k1, k2, k3 = st.columns(3)
            k1.markdown(ui.kpi(f"{this_year}年の売上", f"{ty:,.0f}", yoy, yen=True),
                        unsafe_allow_html=True)
            k2.markdown(ui.kpi("全期間の売上", f"{total:,.0f}", f"累計 {ocount:,} 件", yen=True),
                        unsafe_allow_html=True)
            k3.markdown(ui.kpi("平均購入額", f"{avg:,.0f}", "1件あたり", yen=True),
                        unsafe_allow_html=True)

            st.write("")
            # 年の絞り込み
            yopts = ["すべて"] + [str(y["年"]) for y in years]
            ysel = st.selectbox("対象期間", yopts, key="an_year")
            mrows = sorted(
                months if ysel == "すべて" else [m for m in months if m["年月"].startswith(ysel)],
                key=lambda x: x["年月"],
            )

            ui.section("月別の売上")
            st.altair_chart(_sales_bar_chart(mrows), use_container_width=True)

            with st.expander("月別の明細を表で見る"):
                tbl = pd.DataFrame(mrows)
                tbl["売上"] = tbl["売上"].map(lambda v: f"¥{v:,.0f}")
                tbl["精米kg"] = tbl["精米kg"].map(lambda v: f"{v:g}")
                st.dataframe(tbl, use_container_width=True, hide_index=True)

            ui.section("商品別の売上")
            psales = analytics.product_sales(sales_orders if ysel == "すべて"
                                              else [o for o in sales_orders
                                                    if (d := analytics.order_date(o)) and d.year == int(ysel)])
            if psales:
                st.altair_chart(_product_bar_chart(psales), use_container_width=True)

    with tab_cust:
        st.caption("過去の購入実績から顧客の属性を判定し、それぞれに打つべき『次の一手』を提案します。")
        stats = analytics.customer_stats(orders)
        if not stats:
            st.caption("まだ分析できる注文がありません。")
        else:
            summary = analytics.segment_summary(stats)
            total = len(stats)
            repeat = sum(1 for s in stats if s["回数"] >= 2)
            followup = sum(1 for s in stats if s["属性"] in ("離脱注意", "休眠客"))

            k1, k2, k3 = st.columns(3)
            k1.markdown(ui.kpi("顧客数", f"{total:,}", "登録のべ人数"),
                        unsafe_allow_html=True)
            k2.markdown(ui.kpi("リピーター率", f"{repeat / total * 100:.0f}%",
                               f"2回以上 {repeat:,} 名"), unsafe_allow_html=True)
            k3.markdown(ui.kpi("要フォロー", f"{followup:,}", "離脱注意＋休眠"),
                        unsafe_allow_html=True)

            st.write("")
            ui.section("顧客の構成", "属性ごとの人数")
            st.altair_chart(_segment_bar_chart(summary), use_container_width=True)

            ui.section("属性ごとの『次の一手』")
            for s in summary:
                st.markdown(
                    f'<div class="o-card" style="border-left:4px solid {s["色"]}">'
                    f'<span class="o-name" style="color:{s["色"]}">{s["属性"]}</span>'
                    f'　<span class="o-meta">{s["人数"]} 名</span>'
                    f'<div class="o-line">{s["次の一手"]}</div></div>',
                    unsafe_allow_html=True,
                )

            if any(s["累計金額"] for s in stats):
                ui.section("お得意様 上位", "累計購入額の多い順")
                st.altair_chart(_top_customers_chart(stats), use_container_width=True)

            ui.section("顧客一覧")
            segs = ["すべて"] + [s["属性"] for s in summary]
            seg_sel = st.segmented_control("属性で絞り込み", segs, default="すべて",
                                           key="an_seg") or "すべて"
            rows = stats if seg_sel == "すべて" else [s for s in stats if s["属性"] == seg_sel]
            df = pd.DataFrame(rows)
            df["累計金額"] = df["累計金額"].map(lambda v: f"¥{v:,.0f}")
            st.dataframe(df, use_container_width=True, hide_index=True)


# ===========================================================================
# ルーティング
# ===========================================================================
# ===========================================================================
# 📨 請求（請求書の発行・承認送信 ／ 請求先マスタ）
# ===========================================================================
_PAYMENT_OPTS = {"振込": "bank", "現金": "cash", "その他（自由記述）": "other"}


def _flash(msg: str, level: str = "success") -> None:
    """再描画（st.rerun）のあとにも残るメッセージを予約する。"""
    st.session_state["bill_flash"] = (level, msg)


def _show_flash() -> None:
    item = st.session_state.pop("bill_flash", None)
    if item:
        getattr(st, item[0])(item[1])


_PM_LABEL = {v: k for k, v in _PAYMENT_OPTS.items()}


def _saved_note(client: dict, path: str) -> str:
    if path:
        return f"{path} に保存済みです。"
    if billing.folder_configured(client):
        return "次回PC起動時に「発行書類」フォルダへ保存されます。"
    return "この請求先は保存先フォルダが未設定のため、PCには保存されません（システム上には残ります）。"


def _delivery_note_button(key: str, p: dict) -> None:
    """請求書と同じ内容・同じ様式（A5）で納品書を作る。保存や番号の消費はしない。"""
    import base64

    c1, c2 = st.columns(2)
    nd = c1.date_input("納品日", value=date.fromisoformat(p["issue_date"]), key=f"dnd_{key}")
    hon = c2.selectbox("敬称", ["御中", "様"], key=f"dnh_{key}")
    pdf, fname = billing.build_delivery_note(p, nd, hon)
    st.caption(f"請求書と同じ書類番号 {p['doc_number']} で作ります。金額は載せず、"
               + ("品名と数量だけ記載します（複数の品目はすべて載ります）。" if p.get("items")
                  else "品名と数量(kg)だけ記載します。"))
    st.download_button("↓ 納品書PDFをダウンロード / 印刷", pdf, file_name=fname,
                       mime="application/pdf", key=f"dndl_{key}", use_container_width=True)
    _print_pdf_button(pdf, f"dn_{key}", tray_id=f"dn:{key}", filename=fname)
    if st.toggle("プレビューを表示", key=f"dnpv_{key}"):
        _pdf_preview(base64.b64encode(pdf).decode())


def _receipt_button(key: str, p: dict) -> None:
    """領収書の発行・再発行と、発行済みの領収書の呼び出し（ダウンロード・プレビュー）。"""
    import base64

    client = billing.get_client(p["client_id"]) or {}
    issued = billing.receipts_for(key, p)
    billing.preload_pdfs(r for _, r in issued)
    for rid, r in issued:
        with st.container(border=True):
            st.markdown(f"**発行済みの領収書**　番号 {r['doc_number']}　¥{int(r['amount']):,}　"
                        f"{_PM_LABEL.get(r.get('payment_method'), '')}　（{r.get('created_at', '')[:10]} 発行）")
            st.caption("保存先：" + (r.get("synced_path") or "まだ保存されていません"))
            r_pdf = billing.pdf_of(r)
            st.download_button("↓ 領収書PDFをダウンロード / 印刷", base64.b64decode(r_pdf),
                               file_name=r.get("filename") or "receipt.pdf", mime="application/pdf",
                               key=f"rdl_{key}_{rid}", use_container_width=True)
            _print_pdf_button(base64.b64decode(r_pdf), f"r_{key}_{rid}", tray_id=f"rcpt:{rid}",
                              filename=r.get("filename") or "receipt.pdf")
            if st.toggle("プレビューを表示", key=f"rpv_{key}_{rid}"):
                _pdf_preview(r_pdf)

    st.markdown("**領収書を再発行**（金額・入金方法を直す）" if issued else "**領収書を発行**")
    r_amount = st.number_input(
        "領収書の金額（税込・端数調整したい場合はここで直接変更）", min_value=0,
        value=int(issued[0][1]["amount"]) if issued else int(p["amount"]), step=1, key=f"ramt_{key}",
        help="請求書の金額と異なる金額（実際にご入金いただいた端数調整後の金額など）"
             "で領収書を発行したい場合に変更してください。")
    if r_amount != p["amount"]:
        st.caption(f"請求金額は ¥{p['amount']:,} ですが、¥{r_amount:,} で発行します。")
    hc1, hc2 = st.columns([3, 1])
    pm_label = hc1.selectbox("入金方法", list(_PAYMENT_OPTS), key=f"pm_{key}",
                             index=list(_PAYMENT_OPTS.values()).index(issued[0][1].get("payment_method"))
                             if issued and issued[0][1].get("payment_method") in _PAYMENT_OPTS.values() else 0)
    payment_method = _PAYMENT_OPTS[pm_label]
    honorifics = ["御中", "様"]
    honorific = hc2.selectbox(
        "敬称", honorifics, key=f"hon_{key}",
        index=honorifics.index(issued[0][1]["honorific"])
        if issued and issued[0][1].get("honorific") in honorifics else 0,
        help="会社・屋号宛は「御中」、個人宛は「様」。")
    payment_note = ""
    if payment_method == "other":
        payment_note = st.text_input(
            "領収書に記載する注記", key=f"pmnote_{key}",
            placeholder="例：クレジットカード決済にて受領いたしました。")
    elif payment_method == "cash":
        tax_excl = round(r_amount / (1 + billing.TAX_RATE))
        if tax_excl >= receipt.STAMP_DUTY_THRESHOLD:
            st.caption("⚠ 税抜5万円以上の現金領収のため、印刷後に収入印紙の貼付が必要です"
                       "（領収書に貼付欄を印字します）。")
    if issued:
        st.caption("再発行すると、書類番号はそのまま・システム上の記録とPCのファイルも同じものを更新します"
                   "（重複して増えません）。")

    if _amount_gate(f"recbtn_{key}", "📄 領収書を再発行" if issued else "📄 領収書を発行",
                    [_diff_text("請求書の金額は", int(p["amount"]), int(r_amount))]
                    if int(r_amount) != int(p["amount"]) else [],
                    head="領収書の金額が、請求書と違います。", primary=False):
        def _issue_receipt(p=dict(p), key=key, client=dict(client), r_amount=int(r_amount),
                           payment_method=payment_method, payment_note=payment_note,
                           honorific=honorific, reissue=bool(issued)):
            issue_d = date.fromisoformat(p["issue_date"])
            # 書類番号は請求書とは別の領収書専用の通し番号。同じ請求書の再発行なら前回と同じ番号。
            receipt_no = billing.receipt_doc_no(p["client_id"], issue_d, key)
            multi = bool(p.get("items"))
            pdf = receipt.build_receipt_pdf(
                invoice_to=client.get("invoice_to", p["client_name"]),
                amount=r_amount,
                item_desc=invoice_pdf.items_summary(p["items"]) if multi else client.get("item_desc", ""),
                issue_date=issue_d,
                doc_no=str(receipt_no),
                payment_method=payment_method, payment_note=payment_note,
                qty=1 if multi else p.get("qty", 1),
                total_kg=None if multi else p.get("total_kg"), honorific=honorific,
                # 複数商品で、請求額どおりの領収なら、税率ごとの内訳を載せる
                tax_rows=([(rate, g["excl"], g["tax"])
                           for rate, g in invoice_pdf.item_calc(p["items"])["by_rate"].items()]
                          if multi and r_amount == int(p["amount"]) else None),
                # 同じ条件のときは、品目を1行ずつ載せる
                item_rows=([{"name": r["name"], "qty": invoice_pdf._qty_text(r), "rate": r["rate"],
                             "amount": r["line_incl"]}
                            for r in invoice_pdf.item_calc(p["items"])["rows"]]
                           if multi and r_amount == int(p["amount"]) else None),
            )
            # 発行した時点で記録＋フォルダ保存まで済ませる（ダウンロードし忘れても控えが残る）。
            fname = receipt.receipt_filename(p["issue_date"], p["client_name"])
            rid = billing.save_receipt(p["client_id"], issue_d, receipt_no, pdf, fname,
                                       payment_method, r_amount, invoice_key=key, honorific=honorific)
            saved = billing.sync_receipts()   # PCならこの場で発行書類フォルダへ書き出す
            path = next((s["path"] for s in saved if s.get("id") == rid), "")
            return True, ("再発行しました。" if reissue else "発行しました。") + _saved_note(client, path)
        _run_bg(f"{p['client_name']}の領収書を{'再発行' if issued else '発行'}", _issue_receipt,
                lock_name="billing")


_P_EXCL, _P_INCL = "税抜単価", "税込単価"


def _to_incl(excl: float, rate: int) -> int:
    return round(excl * (100 + rate) / 100)


def _to_excl(incl: float, rate: int) -> int:
    return round(incl * 100 / (100 + rate))


def _row_rate(v) -> int:
    return 8 if v is None or pd.isna(v) else int(str(v).split("%")[0])


def _sync_item_row(row: dict, changed: dict) -> None:
    """明細の1行で、入力された側の単価から、もう片方を計算し直す。"""
    if _P_EXCL in changed:
        row["_excl"] = True
    elif _P_INCL in changed:
        row["_excl"] = False
    rate = _row_rate(row.get("税率"))
    src, dst, fn = ((_P_EXCL, _P_INCL, _to_incl) if row.get("_excl") == True  # noqa: E712
                    else (_P_INCL, _P_EXCL, _to_excl))
    v = row.get(src)
    row[dst] = None if v is None or pd.isna(v) else fn(float(v), rate)


def _items_frame(rows: list[dict], columns=None) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=columns)
    for c in ("数量", _P_EXCL, _P_INCL, "1単位のkg"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _items_price_changed(base_key: str, ekey: str, ver_key: str) -> None:
    """明細表で単価か税率が変わったら、片方の単価を計算して表を作り直す（data_editorの変更時）。"""
    state = st.session_state.get(ekey) or {}
    edited = {int(i): v for i, v in (state.get("edited_rows") or {}).items()}
    added = state.get("added_rows") or []
    watch = {_P_EXCL, _P_INCL, "税率"}
    if not any(watch & set(c) for c in list(edited.values()) + list(added)):
        return      # 内容・数量だけの変更では作り直さない（入力中の位置がずれないように）
    rows = st.session_state[base_key].to_dict("records")
    for i, changed in edited.items():
        rows[i].update(changed)
        if watch & set(changed):
            _sync_item_row(rows[i], changed)
    gone = {int(i) for i in state.get("deleted_rows") or []}
    rows = [r for i, r in enumerate(rows) if i not in gone]
    for changed in added:
        row = {"内容": None, "数量": None, "単位": None, _P_EXCL: None, _P_INCL: None,
               "税率": _QUOTE_RATES[0], "1単位のkg": None, "_excl": False}
        row.update({k: v for k, v in changed.items() if k in row})
        _sync_item_row(row, changed)
        rows.append(row)
    st.session_state[base_key] = _items_frame(rows, list(st.session_state[base_key].columns))
    st.session_state[ver_key] = st.session_state.get(ver_key, 0) + 1


def _invoice_items_editor(key: str, init: list[dict]) -> list[dict]:
    """請求書・納品書の複数商品の明細表。入力した行を明細リストにして返し、合計も見せる。

    単価は税抜・税込のどちらに入れてもよく、もう片方は自動で入る。税率は8%（お米）／
    10%（送料・資材など）を行ごとに選べる。
    「1単位のkg」は在庫の出庫量と納品書の合計kgに使う。単位がkgの行では「単価が何kgあたりか」
    （30と入れると、金額＝単価×数量÷30）。
    """
    base_key, sig_key, ver_key = f"inv_base_{key}", f"inv_sig_{key}", f"inv_ver_{key}"
    sig = repr(init)
    if st.session_state.get(sig_key) != sig or base_key not in st.session_state:
        rows = []
        for i in init:
            rate = 8 if int(i.get("rate") or 8) == 8 else 10
            by_excl = bool(i.get("price_excl"))
            incl = int(i.get("price") or 0)
            excl = int(i["price_excl"]) if by_excl else _to_excl(incl, rate)
            rows.append({"内容": i.get("name", ""), "数量": i.get("qty"), "単位": i.get("unit", ""),
                         _P_EXCL: excl, _P_INCL: _to_incl(excl, rate) if by_excl else incl,
                         "税率": _QUOTE_RATES[0 if rate == 8 else 1],
                         "1単位のkg": (i.get("kg") or None), "_excl": by_excl})
        st.session_state[base_key] = _items_frame(rows)
        st.session_state[sig_key] = sig
        st.session_state[ver_key] = st.session_state.get(ver_key, 0) + 1
    ekey = f"inv_items_{key}_{st.session_state[ver_key]}"
    ed = st.data_editor(
        st.session_state[base_key], num_rows="dynamic", use_container_width=True, hide_index=True,
        key=ekey, on_change=_items_price_changed, args=(base_key, ekey, ver_key),
        column_config={
            "内容": st.column_config.TextColumn(width="medium"),
            "数量": st.column_config.NumberColumn(width="small", step=1.0, min_value=0.0),
            "単位": st.column_config.TextColumn(width="small", help="例：kg／個／袋／式"),
            _P_EXCL: st.column_config.NumberColumn(width="small", format="%d", step=1, min_value=0,
                                                   help="ここに入れると税込が自動で入ります"),
            _P_INCL: st.column_config.NumberColumn(width="small", format="%d", step=1, min_value=0,
                                                   help="ここに入れると税抜が自動で入ります"),
            "税率": st.column_config.SelectboxColumn(options=_QUOTE_RATES, width="small"),
            "1単位のkg": st.column_config.NumberColumn(
                step=1.0, min_value=0.0,
                help="袋などの行：1個の重さ（5kg袋なら5）。単位がkgの行：単価が何kgあたりか"
                     "（30なら30kgあたりの単価。空欄は1kgあたり）"),
            "_excl": None,
        })
    items = []
    for _, r in ed.iterrows():
        name = "" if pd.isna(r["内容"]) else str(r["内容"]).strip()
        if not name:
            continue
        item = {
            "name": name,
            "qty": 0.0 if pd.isna(r["数量"]) else float(r["数量"]),
            "unit": "" if pd.isna(r["単位"]) else str(r["単位"]).strip(),
            "price": 0.0 if pd.isna(r[_P_INCL]) else float(r[_P_INCL]),
            "rate": _row_rate(r["税率"]),
            "kg": 0.0 if pd.isna(r["1単位のkg"]) else float(r["1単位のkg"]),
        }
        if r["_excl"] == True and not pd.isna(r[_P_EXCL]):  # noqa: E712
            item["price_excl"] = float(r[_P_EXCL])
        items.append(item)
    calc = invoice_pdf.item_calc(items)
    if calc["rows"]:
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("品目", f"{len(calc['rows'])} 行")
        k2.metric("税抜合計", f"¥{calc['excl']:,}")
        k3.metric("消費税等", f"¥{calc['tax']:,}")
        k4.metric("ご請求額（税込）", f"¥{calc['total']:,}")
        for r in calc["rows"]:
            if r["per"] > 1:     # kg単位で数量を入れ、単価が30kgなどあたりの行は、計算の中身を見せる
                st.caption(f"{r['name']}：{r['qty']:g}kg ÷ {r['per']:g}kg × ¥{r['unit_excl']:,}"
                           f"（{r['per']:g}kgあたり・税抜） ＝ 税抜 ¥{r['line_excl']:,}")
        if calc["kg"] > 0:
            st.caption(f"お米の合計 {calc['kg']:g}kg（在庫の出庫量と納品書の合計に使います）。")
    else:
        st.caption("品目を入力してください（内容と、0より大きい数量が必要です）。")
    return items


def _price_pair(box_excl, box_incl, key: str, unit_kg: float, incl0: int,
                excl0: int | None = None) -> tuple[int, int | None]:
    """単価の入力欄（税抜・税込）。どちらに入れても、もう片方が自動で入る。

    returns (税込単価, 税抜で入力した場合の税抜単価／税込で入力した場合は None)
    """
    ek, ik, mk, sk = f"{key}_excl", f"{key}_incl", f"{key}_mode", f"{key}_sig"
    rate = round(billing.TAX_RATE * 100)
    sig = (incl0, excl0)
    if st.session_state.get(sk) != sig or ek not in st.session_state or ik not in st.session_state:
        st.session_state[ek] = int(excl0) if excl0 else _to_excl(incl0, rate)
        st.session_state[ik] = _to_incl(int(excl0), rate) if excl0 else int(incl0)
        st.session_state[mk] = "excl" if excl0 else "incl"
        st.session_state[sk] = sig

    def _from_excl():
        st.session_state[ik] = _to_incl(st.session_state[ek], rate)
        st.session_state[mk] = "excl"

    def _from_incl():
        st.session_state[ek] = _to_excl(st.session_state[ik], rate)
        st.session_state[mk] = "incl"

    box_excl.number_input(f"単価（{unit_kg:g}kgあたり・税抜）", min_value=0, step=100, key=ek,
                          on_change=_from_excl)
    box_incl.number_input(f"単価（{unit_kg:g}kgあたり・税込／送料込）", min_value=0, step=100, key=ik,
                          on_change=_from_incl)
    excl = int(st.session_state[ek]) if st.session_state[mk] == "excl" else None
    return int(st.session_state[ik]), excl


def _line_total(count: float, incl: int, excl: int | None) -> int:
    """1品目の請求額（税込）。税抜で入力した場合は、税抜金額に消費税を掛けて出す。"""
    if excl:
        return _to_incl(round(excl * count), round(billing.TAX_RATE * 100))
    return round(count * incl)


def _record_calc(p: dict) -> int:
    """請求書の記録から、数量×単価の金額（複数品目は明細の合計）を計算し直す。"""
    if p.get("items"):
        return invoice_pdf.item_calc(p["items"])["total"]
    return _line_total(float(p.get("qty") or 0), p.get("unit_price") or 0, p.get("unit_price_excl"))


def _diff_text(what: str, calc: int, amount: int) -> str:
    return f"{what} ¥{calc:,} → この金額 ¥{amount:,}（差 {amount - calc:+,}円）"


def _amount_gate(key: str, label: str, diffs: list[str], *, head: str = "金額が、数量×単価の計算と違います。",
                 primary: bool = True, disabled: bool = False) -> bool:
    """金額が計算と違うときは、確認画面を出して「この金額で進める」を押すまで実行しない。
    diffs が空なら、ふつうのボタン。戻り値が True のときに実行する。"""
    ck = f"amtgate_{key}"
    sig = tuple(diffs)
    if not diffs or st.session_state.get(ck) != sig:      # 金額を直したら、確認はやり直し
        if st.button(label, key=key, type="primary" if primary else "secondary",
                     use_container_width=True, disabled=disabled):
            if not diffs:
                return True
            st.session_state[ck] = sig
            st.rerun()
        return False
    with st.container(border=True):
        st.error(f"**{head}** よいか確かめてください。\n\n" + "\n".join(f"- {d}" for d in diffs))
        c1, c2 = st.columns(2)
        yes = c1.button("この金額で進める", key=f"{key}_amt_yes", use_container_width=True)
        if c2.button("やめて直す", key=f"{key}_amt_no", type="primary", use_container_width=True):
            st.session_state.pop(ck, None)
            st.rerun()
    if yes:
        st.session_state.pop(ck, None)
    return yes


def _tax_split_caption(amount: int, count: float, incl: int, excl: int | None) -> None:
    rate = round(billing.TAX_RATE * 100)
    base = round((excl if excl else _to_excl(incl, rate)) * count)
    st.caption(f"内訳：税抜 ¥{base:,} ＋ 消費税({rate}%) ¥{amount - base:,} ＝ 税込 ¥{amount:,}")


def _regen_form(key: str, p: dict, allow_sent: bool = False) -> None:
    """発行日・数量・単価を直して作り直す（allow_sent=確定済みの再発行）。

    複数商品の請求書は明細表で直す。1行の請求書も、スイッチで複数品目に切り替えられる。
    """
    edate = st.date_input("発行日", value=date.fromisoformat(p["issue_date"]), key=f"edate_{key}")
    multi = st.toggle("複数の品目（精米・玄米・送料など）で作り直す", value=bool(p.get("items")),
                      key=f"emulti_{key}")
    if multi:
        if p.get("items"):
            init = p["items"]
        else:     # 1行の請求書から切り替えたとき：いまの内容を1行目にして、続きを足せるようにする
            client = billing.get_client(p["client_id"]) or {}
            ukg = float(p.get("unit_kg") or billing.UNIT_KG)
            init = [{"name": client.get("item_desc", ""), "qty": float(p.get("qty") or 0), "unit": "個",
                     "price": float(p.get("unit_price") or 0), "price_excl": p.get("unit_price_excl"),
                     "rate": 8, "kg": ukg}]
        items = _invoice_items_editor(f"regen_{key}", init)
        if allow_sent:
            st.caption("書類番号はそのまま。システム上の記録もPCのファイルも同じものを更新します"
                       "（すでにお客様へお渡し・送付済みの場合は、直したものをお渡しし直してください）。")
        ok_items = bool(invoice_pdf.clean_items(items))
        if st.button("この内容で再発行する" if allow_sent else "この内容で作り直す",
                     key=f"regenm_{key}", use_container_width=True, disabled=not ok_items):
            def _regen_m(key=key, p=dict(p), items=items, edate=edate, allow_sent=allow_sent):
                r = billing.regenerate_pending(key, 0, 0, issue_date=edate, allow_sent=allow_sent,
                                               items=items)
                if not r.get("ok"):
                    return False, r.get("msg", "作り直せませんでした。")
                client = billing.get_client(p["client_id"]) or {}
                msg = f"{'再発行' if allow_sent else '作り直'}しました（¥{r['amount']:,}）。"
                if allow_sent:
                    saved = billing.sync_invoices()
                    msg += _saved_note(client, next((x["path"] for x in saved if x.get("key") == key), ""))
                return True, msg
            _run_bg(f"{p['client_name']}の請求書を{'再発行' if allow_sent else '作り直し'}", _regen_m,
                    lock_name="billing")
        return
    e0, e1 = st.columns(2)
    e_unit_kg = e0.number_input("単位（kg）", min_value=0.1, step=1.0,
                                value=float(p.get("unit_kg") or billing.UNIT_KG),
                                key=f"eunitkg_{key}",
                                help="大口向けに30kg・60kgなど5kg以外の単位でも計算できます")
    ekg = e1.number_input("数量（kg）", min_value=0.0, step=e_unit_kg,
                          value=float(p["total_kg"]), key=f"ekg_{key}")
    e2, e3 = st.columns(2)
    prev_incl = int(p.get("unit_price") or 4000)
    prev_excl = p.get("unit_price_excl")
    eprice, eprice_excl = _price_pair(e2, e3, f"eprice_{key}", e_unit_kg, prev_incl, prev_excl)
    ecalc = _line_total(ekg / e_unit_kg, eprice, eprice_excl) if ekg > 0 else 0
    # 数量・単価をまだ変えていなければ、前回の請求額（端数調整済みならその金額）を初期値にする
    same = ecalc == _line_total(float(p["total_kg"]) / float(p.get("unit_kg") or billing.UNIT_KG),
                                prev_incl, prev_excl)
    eamount = st.number_input(
        "ご請求額（税込・端数調整したい場合はここで直接変更）", min_value=0,
        value=int(p["amount"]) if same else ecalc,
        step=1, key=f"eamount_{key}_{ecalc}",
        help="通常は数量×単価の自動計算のままで構いません。")
    if ekg > 0:
        _tax_split_caption(int(eamount), ekg / e_unit_kg, eprice, eprice_excl)
    if ekg > 0 and eamount != ecalc:
        st.caption(f"自動計算では ¥{ecalc:,} ですが、¥{eamount:,} で作り直します。")
    if allow_sent:
        st.caption("書類番号はそのまま。システム上の記録もPCのファイルも同じものを更新します"
                   "（発行日を変えて名前が変わるときは、旧ファイルを消します）。"
                   "すでにお客様へお渡し・送付済みの場合は、直したものをお渡しし直してください。"
                   "領収書も直すときは「領収書」から再発行します。")
    if _amount_gate(f"regen_{key}", "この内容で再発行する" if allow_sent else "この内容で作り直す",
                    [_diff_text("数量×単価は", ecalc, int(eamount))] if ekg > 0 and int(eamount) != ecalc else [],
                    primary=False, disabled=ekg <= 0):
        def _regen(key=key, p=dict(p), qty=ekg / e_unit_kg, price=eprice, edate=edate,
                   unit_kg=e_unit_kg, amount=eamount, allow_sent=allow_sent, excl=eprice_excl):
            r = billing.regenerate_pending(key, qty, price, issue_date=edate,
                                           unit_kg=unit_kg, amount_override=amount,
                                           allow_sent=allow_sent, unit_price_excl=excl)
            if not r.get("ok"):
                return False, r.get("msg", "作り直せませんでした。")
            client = billing.get_client(p["client_id"]) or {}
            msg = f"{'再発行' if allow_sent else '作り直'}しました（¥{r['amount']:,}）。"
            if allow_sent:
                saved = billing.sync_invoices()
                msg += _saved_note(client, next((x["path"] for x in saved if x.get("key") == key), ""))
            return True, msg
        _run_bg(f"{p['client_name']}の請求書を{'再発行' if allow_sent else '作り直し'}", _regen,
                lock_name="billing")


def _render_pending_card(key: str, p: dict) -> None:
    """承認待ち請求書1件のカード（明細・PDF・修正・送信/破棄）を描画する。"""
    import base64

    with st.container(border=True):
        issue_d = date.fromisoformat(p["issue_date"])
        st.markdown(f"### {p['client_name']}　{issue_d.month}月{issue_d.day}日発行分")
        c1, c2, c3 = st.columns(3)
        c1.metric("ご請求額（税込）", f"¥{p['amount']:,}")
        if p.get("items"):
            c2.metric("品目", f"{len(p['items'])} 行")
        else:
            c2.metric("数量", f"{p['qty']:g} 個")
        c3.metric("対象出荷", f"{len(p['rows'])}件 / {p['total_kg']:g}kg")
        st.caption(f"宛先 {p['email']} ／ 発行日 {p['issue_date']} ／ "
                   f"書類番号 {p['doc_number']}")
        if p.get("warning"):
            st.warning(p["warning"])
        with st.expander("出荷明細を確認"):
            st.dataframe([{"出荷日": r["date"], "品名": r["product"],
                           "kg": r["kg"], "伝票番号": r["denpyo"]}
                          for r in p["rows"]],
                         use_container_width=True, hide_index=True)
        p_pdf = billing.pdf_of(p)
        pdf = base64.b64decode(p_pdf)
        st.download_button("📄 請求書PDFを開く / 保存", pdf, file_name=p["pdf_name"],
                           mime="application/pdf", key=f"dl_{key}",
                           use_container_width=True)
        _print_pdf_button(pdf, f"i_{key}", tray_id=f"inv:{key}", filename=p["pdf_name"])
        _pdf_preview(p_pdf)

        with st.expander("📦 納品書を作る（請求書と同じ内容）"):
            _delivery_note_button(key, p)

        _receipt_button(key, p)

        with st.expander("🖊 発行日・数量・単価を修正して作り直す"):
            _regen_form(key, p)

        has_email = "@" in (p.get("email") or "")
        ck = f"confirm_{key}"
        calc = _record_calc(p)
        if abs(int(p["amount"]) - calc) > 1:
            st.error("**金額が、数量×単価の計算と違います。** "
                     + _diff_text("計算は", calc, int(p["amount"])) + "。確定する前に確かめてください。")
        if st.session_state.get(ck):
            if has_email:
                st.markdown(f"**{p['email']} へ送信します。よろしいですか？**")
            else:
                st.markdown("**メール送信はせず、この内容で最終確定します。よろしいですか？**"
                             "（手渡し・郵送等の請求先のため）")
            cc1, cc2 = st.columns(2)
            if cc1.button("✅ はい、確定する", type="primary",
                          key=f"yes_{key}", use_container_width=True):
                st.session_state.pop(ck, None)

                def _confirm_one(key=key, p=dict(p), has_email=has_email):
                    r = billing.send_pending(key) if has_email else billing.confirm_pending(key)
                    if not r.get("ok"):
                        return False, f"確定できませんでした：{r.get('msg')}"
                    saved = billing.sync_invoices()  # PCならこの場で発行書類フォルダへ保存
                    path = next((x["path"] for x in saved if x.get("key") == key), "")
                    client = billing.get_client(p["client_id"]) or {}
                    return True, (("送信しました。" if has_email else "確定しました。")
                                  + "確定済みは「確定済み（履歴）」から開けます。" + _saved_note(client, path))
                _run_bg(f"{p['client_name']}の請求書を確定", _confirm_one, lock_name="billing")
            if cc2.button("やめる", key=f"no_{key}", use_container_width=True):
                st.session_state.pop(ck, None)
                st.rerun()
        else:
            b1, b2 = st.columns([3, 1])
            label = (f"この内容で {p['email']} へ送信する" if has_email
                     else "この内容で最終確定する（発行書類フォルダへ保存）")
            if b1.button(label, type="primary",
                         key=f"send_{key}", use_container_width=True):
                st.session_state[ck] = True
                st.rerun()
            if b2.button("破棄", key=f"disc_{key}", use_container_width=True):
                billing.discard_pending(key)
                st.rerun()


def _monthly_bulk_panel() -> None:
    """その月の確定済みの出荷から、全請求先の請求書をまとめて作る（1ボタン）。作成は裏で行う。

    件数・数量・単価は、納品ごとに確定した請求書から出す。無い請求先は、出荷確定した数量×請求先マスタの単価。
    数量と金額は、表で手修正できる。
    """
    import calendar
    import pandas as pd

    t = today()
    yms = []
    y, m = t.year, t.month
    for _ in range(7):
        yms.append(f"{y}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    default_ym = yms[1] if t.day <= 10 else yms[0]      # 月初は先月分を作ることが多い
    c1, c2 = st.columns([1, 1])
    ym = c1.selectbox("対象の月", yms, index=yms.index(default_ym), key="mb_ym",
                      format_func=lambda v: f"{int(v[:4])}年{int(v[5:])}月分")
    yy, mm = int(ym[:4]), int(ym[5:])
    month_end = date(yy, mm, calendar.monthrange(yy, mm)[1])
    issue = c2.date_input("発行日", value=month_end, key=f"mb_date_{ym}", help="通常は月末日です。")

    # 単価の決め方：既定は請求先ごと。全員一律は、選んだときだけ（一律を既定にしていて、いっぽん様に多く請求した）
    mode = st.radio("単価", ["請求先ごとの単価", "一括指定"], horizontal=True, key="mb_mode",
                    help="請求先ごと：納品ごとの請求書の単価、無ければ請求先マスタの単価を使います。"
                         "一括指定：全員に同じ「単位kgあたり◯円」を使います。")
    bulk_unit, bulk_price = 30.0, 14000
    if mode == "一括指定":
        p2, p3 = st.columns(2)
        bulk_unit = p2.number_input("単位（kg）", min_value=0.1, value=30.0, step=1.0, key="mb_unit")
        bulk_price = p3.number_input("単位あたりの金額（税込・円）", min_value=0, value=14000, step=100,
                                     key="mb_price")

    rows = billing.month_summary(ym)
    if not rows:
        st.caption("請求先が登録されていません。")
        return
    ex_label = {"sent": "確定済み", "pending": "未確定"}

    def _auto(kg: float, r) -> int:
        if kg <= 0:
            return 0
        if mode == "一括指定":
            return billing.line_total(kg, bulk_unit, float(bulk_price))
        if abs(kg - r["total_kg"]) < 0.011:
            return r["amount"]
        return billing.line_total(kg, r["unit_kg"], r["price"], r["price_excl"])

    def _price_label(r) -> str:
        if mode == "一括指定":
            return billing.price_text(bulk_unit, bulk_price)
        if r["lines"]:
            return " / ".join(dict.fromkeys(billing.price_text(x["kg"] or 1, x["price"]) for x in r["lines"]))
        return billing.price_text(r["unit_kg"], r["price"])

    def _state(r):
        if r["monthly"]:
            return "月分は作成済み（" + "・".join(f'{ex_label.get(e["status"], e["status"])}¥{int(e["amount"] or 0):,}'
                                           for e in r["monthly"]) + "）"
        if r["existing"]:
            return "作成済み（" + "・".join(f'{ex_label.get(e["status"], e["status"])}¥{int(e["amount"] or 0):,}'
                                          for e in r["existing"]) + "）"
        return "出荷なし" if r["count"] == 0 else "作成できます"

    def _note(r):
        notes = []
        if r["shared_customer"]:
            notes.append("同じ顧客に複数の請求先が紐づいています（出荷が重なる可能性）")
        if r["warning"] and r["count"]:
            notes.append("ヤマト取込が未同期の可能性")
        if r.get("from_invoices"):
            notes.append(f"納品ごとの請求書{r['inv_count']}通の合計")
        elif r["inv_count"]:
            notes.append("納品ごとの請求書より出荷が多い（請求書を出していない納品がないか確認）")
        return " / ".join(notes)

    orig = {r["client_id"]: r for r in rows}
    df = pd.DataFrame([{
        "作成": bool(r["count"] and r["total_kg"] > 0 and not r["existing"] and not r["shared_customer"]),
        "請求先": r["name"], "出荷件数": r["count"], "数量kg": round(r["total_kg"], 2),
        "単価": _price_label(r), "金額": _auto(r["total_kg"], r), "状態": _state(r), "注意": _note(r), "id": r["client_id"],
        "_kg0": round(r["total_kg"], 2), "_auto0": _auto(r["total_kg"], r),
    } for r in rows])
    df = df.sort_values(["作成", "出荷件数"], ascending=[False, False]).reset_index(drop=True)
    # 請求書が増減したら表とチェックを作り直す（前に付けたチェックが残って、もう一度作らないように）
    made_sig = sum(len(r["existing"]) for r in rows)
    ed = st.data_editor(
        df, hide_index=True, use_container_width=True,
        key=f"mb_tbl_{ym}_{mode}_{bulk_unit}_{bulk_price}_{made_sig}",
        disabled=["請求先", "出荷件数", "単価", "状態", "注意"],
        column_config={
            "id": None, "_kg0": None, "_auto0": None,
            "作成": st.column_config.CheckboxColumn("作成"),
            "出荷件数": st.column_config.NumberColumn("出荷件数", format="%d"),
            "数量kg": st.column_config.NumberColumn("数量(kg)　←直せます", min_value=0.0, step=1.0, format="%.1f"),
            "金額": st.column_config.NumberColumn("請求額(税込)　←直せます", min_value=0, step=100, format="¥%d"),
        })

    # 手修正の反映：数量を直したら金額を自動で再計算、金額を直接直したらその金額で作る
    picked, blocked = [], []
    for _, r in ed.iterrows():
        if not r["作成"]:
            continue
        kg = float(r["数量kg"] or 0)
        amt = int(r["金額"] or 0)
        base = orig[r["id"]]
        if base["monthly"]:      # 同じ月の分は1通だけ（2回作ると請求も合計も倍になる）
            blocked.append(r["請求先"])
            continue
        if abs(kg - float(r["_kg0"])) > 1e-9 and amt == int(r["_auto0"]):
            amt = _auto(kg, base)
        picked.append({"id": r["id"], "name": r["請求先"], "kg": kg, "amount": amt, "calc": _auto(kg, base),
                       "inv": base["inv_total"], "inv_n": base["inv_count"]})
    amount_total = sum(x["amount"] for x in picked)
    u0, p0 = (bulk_unit, bulk_price) if mode == "一括指定" else (None, None)
    st.caption(
        "納品ごとに確定した請求書がある請求先は、その数量と単価の合計です。無い請求先は、**出荷確定した**数量から"
        + (f"出しています。金額は全員 {bulk_unit:g}kgあたり¥{int(bulk_price):,} で計算しています。" if mode == "一括指定" else
           "、請求先マスタの単価で計算します。")
        + "金額を直接書き換えると、その金額で作成します。作成済み・出荷のない請求先は、チェックを外してあります。"
          "作った請求書は「未確定」に入るので、内容を確認してから確定できます。")
    if blocked:
        st.warning(f"{'、'.join(blocked)}は{int(ym[5:])}月分を作成済みのため、チェックしても作りません"
                   "（二重作成の防止）。直すときは、下の一覧でその請求書を開いて作り直してください。")
    confirm_now = st.checkbox("作成したら、そのまま確定する（メール宛先のある請求先には、その場で送信されます）",
                              key=f"mb_confirm_{ym}_{made_sig}")
    if confirm_now and picked:
        by_id = {c["id"]: c for c in billing.get_clients()}
        n_mail = sum(1 for x in picked if "@" in (by_id.get(x["id"], {}).get("email") or ""))
        if n_mail:
            st.warning(f"{n_mail}か所の請求先には、請求書をメールで送信します（取り消せません）。")
    label = (f"✅ {int(ym[5:])}月分の請求書を{len(picked)}件まとめて作成"
             + ("して確定" if confirm_now else "") + (f"（合計 ¥{amount_total:,}）" if picked else ""))
    if _amount_gate(f"mb_go_{ym}", label,
                    [_diff_text(f"{x['name']}：{x['kg']:g}kgの計算は", x["calc"], x["amount"])
                     for x in picked if x["amount"] != x["calc"]]
                    + [_diff_text(f"{x['name']}：納品ごとの請求書{x['inv_n']}通の合計は", x["inv"], x["amount"])
                       for x in picked if x["inv_n"] and abs(x["amount"] - x["inv"]) > x["inv_n"]],
                    head="金額が、納品ごとの請求書や数量×単価の計算と違う請求先があります。", disabled=not picked):
        def _make_all(items=list(picked), ym=ym, issue=issue, confirm=confirm_now, u0=u0, p0=p0):
            made, fails, confirmed = [], [], 0
            for x in items:
                r = billing.prepare_month(x["id"], ym, issue, total_kg=x["kg"], unit_kg=u0,
                                          unit_price=p0, amount=x["amount"])
                nm = x["name"]
                if not r.get("ok"):
                    fails.append(f"{nm}：{r.get('msg')}")
                    continue
                made.append((nm, r))
                if confirm:
                    p = billing.get_pendings().get(r["key"]) or {}
                    has_email = "@" in (p.get("email") or "")
                    cr = billing.send_pending(r["key"]) if has_email else billing.confirm_pending(r["key"])
                    if cr.get("ok"):
                        confirmed += 1
                    else:
                        fails.append(f"{nm}：作成しましたが確定できませんでした（{cr.get('msg')}）")
            if confirmed:
                billing.sync_invoices()
            msg = f"{len(made)}件の請求書を作成" + (f"し、{confirmed}件を確定" if confirm else "") + "しました。"
            if made and not confirm:
                msg += "「未確定」から内容を確認して確定してください。"
            if fails:
                msg += " うまくいかなかった分：" + " / ".join(fails)
            return (len(made) > 0, msg)
        _run_bg(f"{int(ym[5:])}月分の請求書を{len(picked)}件作成", _make_all, lock_name="billing")


def _set_bill_focus(client_id: str) -> None:
    """請求書の作成を始めた時点で、「この請求先の新しい請求書ができたら、そこへ移る」を予約する。"""
    st.session_state["bill_focus"] = (client_id, set(billing.get_pendings()), time.time())


def _billing_issue() -> None:
    _show_flash()
    # 普段は折りたたむ。key と on_change で開閉を覚えさせないと、中の項目を触るたびに閉じてしまう
    with st.expander("📅 月の請求書をまとめて作成（1ボタン）", key="mb_open", on_change="rerun"):
        _monthly_bulk_panel()
    with st.expander("＋ 手入力で請求書を新規作成（自動集計を使わない）"):
        # 「有効（月末に自動作成する）」は自動集計フローだけの設定。手入力作成は
        # それとは独立の操作なので、無効な請求先も選べるようにする。
        clients = billing.get_clients()
        if not clients:
            st.caption("先に「請求先マスタ」で請求先を登録してください。")
        else:
            copts = {c["id"]: c["name"] for c in clients}
            m1, m2 = st.columns([2, 1])
            mcid = m1.selectbox("請求先", list(copts), format_func=lambda i: copts[i],
                                key="man_cid")
            mcli = billing.get_client(mcid) or {}
            mdate = m2.date_input("発行日", value=today(), key="man_date")
            # 前回の請求書があれば、品目・単価・数量をそのまま引き継ぐ（数量などだけ直せばよい）
            prev = billing.last_invoice_of(mcid)
            prev_multi = bool(prev and prev.get("items"))
            if prev:
                pd_ = date.fromisoformat(prev["issue_date"])
                st.info(f"前回（{pd_.year}/{pd_.month}/{pd_.day}発行・¥{int(prev['amount']):,}）の内容を引き継いでいます。"
                        "数量などを直して作成してください。")
            _modes = ["1品目（kg単位で計算）", "複数の品目（精米・玄米・送料など）"]
            man_mode = st.radio("品目", _modes, index=1 if prev_multi else 0,
                                horizontal=True, key=f"man_mode_{mcid}")
            if man_mode.startswith("複数"):
                ukg0 = float(mcli.get("unit_kg", billing.UNIT_KG))
                # この請求先に請求したことのある品目は、直近の単価で並べておく（数量を入れるだけ）
                init = [dict(i) for i in prev["items"]] if prev_multi else []
                have = {(billing._base_name(i["name"]), i.get("kg")) for i in init}
                init += [{**{k: v for k, v in x.items() if k != "date"}, "qty": None}
                         for x in billing.known_prices(mcid) if (billing._base_name(x["name"]), x["kg"]) not in have]
                if not init:
                    init = [{"name": billing.item_with_unit(mcli.get("item_desc", ""), ukg0), "qty": None, "unit": "個",
                             "price": int(mcli.get("price_per_5kg", 4000)), "rate": 8, "kg": ukg0},
                            {"name": "", "qty": None, "unit": "", "price": 0, "rate": 8, "kg": None}]
                man_items = _invoice_items_editor(f"man_{mcid}", init)
                st.caption("数量を入れた行だけが請求書に載ります。行は下の「＋」で足せます。"
                           "30kgあたりの単価でkg数を入れるときは、単位を「kg」、1単位のkgを「30」にします。"
                           "送料などは税率を10%にしてください。")
                if st.button("作成する", type="primary", use_container_width=True,
                             disabled=not invoice_pdf.clean_items(man_items), key="man_create_m"):
                    def _create_m(mcid=mcid, mdate=mdate, items=man_items):
                        r = billing.prepare_manual(mcid, mdate, 0, 0, items=items)
                        if not r.get("ok"):
                            return False, r.get("msg", "作成できませんでした。")
                        return True, f"請求書を作成しました（¥{r['amount']:,}）。「未確定」から内容を確認して確定してください。"
                    _set_bill_focus(mcid)
                    _run_bg("請求書の作成", _create_m, lock_name="billing")
            else:
                m3, m4 = st.columns(2)
                # 前回が1品目なら、単位・数量・単価をそのまま初期値にする
                p_single = prev if (prev and not prev_multi) else None
                # 単価は請求先マスタ（確定のたびに更新）。前回の請求書のほうが新しければ、そちら
                by_master = not p_single or (mcli.get("price_at") or "") >= (p_single.get("prepared_at") or "")
                p_ukg = float(mcli.get("unit_kg") or billing.UNIT_KG) if by_master else \
                    float(p_single.get("unit_kg") or billing.UNIT_KG)
                p_kg = round(float(p_single.get("total_kg") or 0), 2) if p_single else 0.0
                p_price = int(mcli.get("price_per_5kg", 4000)) if by_master else int(p_single.get("unit_price") or 0)
                p_excl = mcli.get("price_excl") if by_master else p_single.get("unit_price_excl")
                man_unit_kg = m3.number_input("単位（kg）", min_value=0.1, step=1.0,
                                              value=p_ukg,
                                              key=f"man_unit_kg_{mcid}_{p_ukg:g}",
                                              help="大口向けに30kg・60kgなど5kg以外の単位でも計算できます")
                mkg = m4.number_input("数量（kg）", min_value=0.0, step=man_unit_kg, value=p_kg,
                                      key=f"man_kg_{mcid}", help="上の単位あたりの単価で請求額を計算します")
                m5, m6 = st.columns(2)
                mprice, mprice_excl = _price_pair(
                    m5, m6, f"man_price_{mcid}", man_unit_kg, p_price, p_excl)
                man_calc = _line_total(mkg / man_unit_kg, mprice, mprice_excl) if mkg > 0 else 0
                man_amount = st.number_input(
                    "ご請求額（税込・端数調整したい場合はここで直接変更）", min_value=0,
                    value=man_calc, step=1, key=f"man_amount_{mcid}_{man_calc}",
                    help="通常は数量×単価の自動計算のままで構いません。")
                if mkg > 0:
                    _tax_split_caption(int(man_amount), mkg / man_unit_kg, mprice, mprice_excl)
                if mkg > 0 and man_amount != man_calc:
                    st.caption(f"自動計算では ¥{man_calc:,} ですが、¥{man_amount:,} で作成します。")
                if _amount_gate("man_create", "作成する",
                                [_diff_text("数量×単価は", man_calc, int(man_amount))]
                                if mkg > 0 and int(man_amount) != man_calc else [], disabled=mkg <= 0):
                    def _create(mcid=mcid, mdate=mdate, qty=mkg / man_unit_kg, price=mprice,
                                unit_kg=man_unit_kg, amount=man_amount, excl=mprice_excl):
                        r = billing.prepare_manual(mcid, mdate, qty, price, unit_kg=unit_kg,
                                                   amount_override=amount, unit_price_excl=excl)
                        if not r.get("ok"):
                            return False, r.get("msg", "作成できませんでした。")
                        return True, f"請求書を作成しました（¥{r['amount']:,}）。「未確定」から内容を確認して確定してください。"
                    _set_bill_focus(mcid)
                    _run_bg("請求書の作成", _create, lock_name="billing")


    _billing_browser()


def _render_history_item(key: str, p: dict) -> None:
    """確定済み請求書1件。請求書・領収書をいつでも開き直せる（PCへ保存済みでも）。"""
    import base64

    sd = date.fromisoformat(p["issue_date"])
    n_rec = len(billing.receipts_for(key, p))
    saved = "ドライブ保存済み" if p.get("synced_path") else ("台帳連携" if p.get("synced_to_xlsx") else "システム保管")
    kg = float(p.get("total_kg") or 0)
    kg_text = f"　{round(kg, 1):g}kg" if kg > 0 else ""
    month_all = f"　{int(p['target_ym'][5:])}月まとめ" if p.get("monthly") and p.get("target_ym") else ""
    title = (f"{sd.year}/{sd.month}/{sd.day}発行{kg_text}　¥{p['amount']:,}　書類番号 {p['doc_number']}"
             f"{month_all}　{'領収書あり' if n_rec else ''}")
    # 閉じている件の中身は作らない（件数ぶんのPDFを毎回読み込まないように）
    exp = st.expander(title, key=f"hist_{key}", on_change="rerun")
    if not exp.open:
        return
    with exp:
        st.caption(f"確定 {p.get('sent_at', '')}　／　宛先 {p.get('email', '-')}　／　{saved}"
                   + (f"　／　{p['synced_path']}" if p.get("synced_path") else ""))
        modes = ["請求書", "納品書", "領収書"] + (["修正して再発行"] if p.get("source") == "manual" else [])
        mode = st.segmented_control("操作", modes, default="請求書", key=f"hv_{key}",
                                    label_visibility="collapsed") or "請求書"
        if mode == "請求書":
            h_pdf = billing.pdf_of(p)
            st.download_button("↓ 請求書PDFをダウンロード / 印刷", base64.b64decode(h_pdf),
                               file_name=p["pdf_name"], mime="application/pdf", key=f"hdl_{key}",
                               use_container_width=True)
            _print_pdf_button(base64.b64decode(h_pdf), f"h_{key}", tray_id=f"inv:{key}",
                              filename=p["pdf_name"])
            if st.toggle("プレビューを表示", key=f"hpv_{key}"):
                _pdf_preview(h_pdf)
        elif mode == "納品書":
            _delivery_note_button(key, p)
        elif mode == "領収書":
            _receipt_button(key, p)
        else:
            _regen_form(key, p, allow_sent=True)


def _billing_browser() -> None:
    """請求先ごとに、未確定の請求書と確定済みの履歴を見る。

    請求先・表示・月はセッションに保持する（st.tabsだと、登録などの再描画のたびに
    先頭の請求先へ戻ってしまっていた）。
    """
    pendings = billing.get_pendings()
    by_client: dict[str, dict] = {}
    for k, p in pendings.items():
        d = by_client.setdefault(p["client_id"], {"name": p["client_name"], "open": [], "sent": []})
        d["sent" if p.get("status") == "sent" else "open"].append((k, p))
    if not by_client:
        st.info("請求書はまだありません。毎月末日にクラウドが自動作成するほか、"
                "上の「手入力で請求書を新規作成」から作れます。")
        return
    for d in by_client.values():
        d["open"].sort(key=lambda t: (t[1]["issue_date"], t[0]), reverse=True)
        d["sent"].sort(key=lambda t: (t[1]["issue_date"], t[0]), reverse=True)
    masters = {c["id"]: c for c in billing.get_clients()}
    ids = sorted(by_client, key=lambda c: billing.client_sort_key(masters.get(c), by_client[c]["name"]))

    # 作成の直後に、その請求先・表示・月へ移る（ウィジェット生成の前に値を入れる）。
    # 請求書は裏で作るので、できるまで予約を残す（作成前に使い切ると、まだ請求書のない請求先は
    # 一覧に無く、先頭の別の請求先へ切り替わってしまっていた）
    focus = st.session_state.get("bill_focus")
    if focus:
        fcid, known, t0 = focus
        newk = [k for k, p in pendings.items() if p["client_id"] == fcid and k not in known]
        if fcid in ids:
            st.session_state["bill_client"] = fcid
        if newk:
            p0 = pendings[newk[0]]
            st.session_state["bill_view"] = "未確定"
            st.session_state[f"bill_ym_{fcid}"] = p0.get("target_ym") or p0["issue_date"][:7]
            st.session_state.pop("bill_focus", None)
        elif time.time() - t0 > 90:   # 作成に失敗した場合などは、あきらめる
            st.session_state.pop("bill_focus", None)
    if st.session_state.get("bill_client") not in ids:
        st.session_state["bill_client"] = ids[0]

    def _cl_label(c: str) -> str:
        n = len(by_client[c]["open"])
        name = billing.short_name((masters.get(c) or {}).get("name") or by_client[c]["name"])
        return name + (f"（未確定{n}）" if n else "")

    all_open = [t for c in ids for t in by_client[c]["open"]]
    all_total = sum(int(p["amount"]) for _, p in all_open)
    _bulk_confirm_bar("all", f"✅ 全請求先の未確定{len(all_open)}件をすべて確定（¥{all_total:,}）",
                      "全請求先の未確定の請求書", all_open)

    cid = st.segmented_control("請求先", ids, format_func=_cl_label, key="bill_client",
                               selection_mode="single") or ids[0]
    d = by_client[cid]
    views = ["未確定", "確定済み（履歴）"]
    if st.session_state.get("bill_view") not in views:
        st.session_state["bill_view"] = "未確定" if d["open"] else "確定済み（履歴）"
    view = st.segmented_control(
        "表示", views, key="bill_view",
        format_func=lambda v: f"{v}（{len(d['open'] if v == '未確定' else d['sent'])}）") or views[0]

    def _month_filter(items, key, with_all=False):
        if not items:
            return items
        yms = sorted({(p.get("target_ym") or p["issue_date"][:7]) for _, p in items}, reverse=True)
        if len(yms) <= 1 and not with_all:
            return items
        opts = (["すべて"] if with_all else []) + yms
        if st.session_state.get(key) not in opts:
            st.session_state[key] = yms[0]
        cnt = lambda ym: len([1 for _, p in items if (p.get("target_ym") or p["issue_date"][:7]) == ym])
        sel = st.segmented_control(
            "月", opts, key=key,
            format_func=lambda ym: "すべて" if ym == "すべて" else f"{int(ym[5:7])}月分（{cnt(ym)}）") or opts[0]
        return items if sel == "すべて" else [(k, p) for k, p in items
                                             if (p.get("target_ym") or p["issue_date"][:7]) == sel]

    if view == "未確定":
        if not d["open"]:
            st.info("この請求先の未確定の請求書はありません。")
        shown_open = _month_filter(d["open"], f"bill_ym_{cid}")
        if shown_open:
            _bulk_confirm_bar(cid, f"✅ {d['name']}の未確定{len(shown_open)}件をまとめて確定"
                                   f"（¥{sum(int(p['amount']) for _, p in shown_open):,}）",
                              f"{d['name']}の未確定の請求書", shown_open)
        billing.preload_pdfs(p for _, p in shown_open)
        for k, p in shown_open:
            _render_pending_card(k, p)
    else:
        if not d["sent"]:
            st.info("この請求先の確定済みの請求書はまだありません。")
        shown = _month_filter(d["sent"], f"bill_hym_{cid}", with_all=True)
        st.caption(f"{len(shown)}件。開くと請求書・領収書のダウンロード／印刷、プレビュー、"
                   "修正しての再発行ができます。")
        for k, p in shown:
            _render_history_item(k, p)


def _bulk_confirm_bar(scope: str, button_label: str, heading: str, items: list) -> None:
    """未確定の請求書をまとめて最終確定する（scope＝請求先ID、全請求先は "all"）。

    メール宛先のある請求書はそのまま送信されるので、確認の段階で1件ずつ一覧にし、外せるようにする。
    宛先の無い請求先（手渡し・郵送）はメールなしで確定し、発行書類フォルダへ保存する。
    """
    ck = f"bulk_confirm_{scope}"
    if not items:
        st.session_state.pop(ck, None)
        return

    def _sig(p: dict) -> tuple:
        return (int(p["amount"]), p["doc_number"], p.get("email") or "")

    snap = st.session_state.get(ck)
    if not snap:
        if st.button(button_label, key=f"bulk_{scope}", use_container_width=True,
                     help="下の請求書を1件ずつ開かずに、いっぺんに最終確定します（確認画面が出ます）。"):
            st.session_state[ck] = {k: _sig(p) for k, p in items}
            st.rerun()
        return
    # 確認画面を開いた時点の請求書だけを対象にする（開いた後に増えた・変わった分を、見ないまま送らない）
    targets = [(k, p) for k, p in items if snap.get(k) == _sig(p)]
    with st.container(border=True):
        st.markdown(f"**{heading}を最終確定します。内容を確かめてください。**")
        if len(items) > len(targets):
            st.info(f"この確認画面を開いた後に増えた・内容が変わった請求書 {len(items) - len(targets)}件は"
                    "含めていません（「やめる」を押して開き直すと含まれます）。")
        ed = st.data_editor(
            pd.DataFrame([{"確定する": True, "請求先": billing.short_name(p["client_name"]), "発行日": p["issue_date"],
                           "書類番号": p["doc_number"], "金額": f"¥{int(p['amount']):,}",
                           "計算との差": (f"{int(p['amount']) - _record_calc(p):+,}円"
                                     if abs(int(p["amount"]) - _record_calc(p)) > 1 else "なし"),
                           "送信": ("メール送信 " + p["email"]) if "@" in (p.get("email") or "") else "メールなし（確定のみ）"}
                          for k, p in targets]),
            use_container_width=True, hide_index=True,
            disabled=["請求先", "発行日", "書類番号", "金額", "計算との差", "送信"],
            key=f"bulk_ed_{scope}_{abs(hash(tuple(sorted(snap))))}")
        picked = [t for t, on in zip(targets, list(ed["確定する"])) if on]
        odd = [f"{billing.short_name(p['client_name'])} {p['doc_number']}："
               + _diff_text("計算は", _record_calc(p), int(p["amount"]))
               for _, p in picked if abs(int(p["amount"]) - _record_calc(p)) > 1]
        if odd:
            st.error("**金額が計算と違う請求書があります。** 確定しないものはチェックを外してください。\n\n"
                     + "\n".join(f"- {t}" for t in odd))
        total = sum(int(p["amount"]) for _, p in picked)
        n_mail = sum(1 for _, p in picked if "@" in (p.get("email") or ""))
        st.markdown(f"確定する請求書 **{len(picked)}件**　合計 **¥{total:,}**")
        if n_mail:
            st.warning(f"{n_mail}件は宛先のメールアドレスへ請求書を送信します（送信後は取り消せません）。"
                       "送らないものはチェックを外してください。")
        b1, b2 = st.columns(2)
        if b1.button(f"✅ はい、{len(picked)}件を確定する", type="primary", key=f"bulk_yes_{scope}",
                     use_container_width=True, disabled=not picked):
            st.session_state.pop(ck, None)

            def _bulk(items=[(k, dict(p)) for k, p in picked]):
                done, fails = 0, []
                for k, p in items:
                    try:
                        has_email = "@" in (p.get("email") or "")
                        r = billing.send_pending(k) if has_email else billing.confirm_pending(k)
                    except Exception as e:  # noqa: BLE001  1件の失敗で残りを止めない
                        r = {"ok": False, "msg": f"{type(e).__name__}: {e}"}
                    if r.get("ok"):
                        done += 1
                    else:
                        fails.append(f"{p['client_name']}（書類番号{p['doc_number']}）：{r.get('msg')}")
                if done:
                    billing.sync_invoices()   # PCならこの場で発行書類フォルダへ保存
                msg = f"{done}件を確定しました。確定済みは「確定済み（履歴）」から開けます。"
                if fails:
                    msg += " 確定できなかった分：" + " / ".join(fails)
                return not fails, msg
            _run_bg(f"請求書{len(picked)}件をまとめて確定", _bulk, lock_name="billing")
        if b2.button("やめる", key=f"bulk_no_{scope}", use_container_width=True):
            st.session_state.pop(ck, None)
            st.rerun()


def _client_form(c: dict, cust_opts: dict, is_new: bool) -> None:
    fid = c.get("id", "new")
    with st.form(f"client_{fid}", border=False):
        cid = st.text_input("ID（英数字・重複不可）", c.get("id", ""),
                            disabled=not is_new, key=f"cid_{fid}")
        name = st.text_input("表示名", c.get("name", ""), key=f"nm_{fid}")
        yomi = st.text_input("並び順の読み（ローマ字かかな）", c.get("yomi", ""), key=f"ym_{fid}",
                             placeholder="例：yoshizawa／よしざわ",
                             help="請求先の一覧は、この読みのアルファベット順に並びます。"
                                  "「株式会社」などは入れずに書きます。")
        invoice_to = st.text_input("請求書の宛名（「御中」の前）",
                                   c.get("invoice_to", ""), key=f"it_{fid}")
        email = st.text_input("送付先メールアドレス", c.get("email", ""), key=f"em_{fid}")
        opts = list(cust_opts.keys())
        cur = c.get("customer_id")
        idx = opts.index(cur) if cur in opts else 0
        customer_id = st.selectbox("集計対象の顧客（この宛先の出荷を集計）",
                                   opts, index=idx if opts else None,
                                   format_func=lambda i: cust_opts.get(i, str(i)),
                                   key=f"cu_{fid}")
        pu1, pu2 = st.columns(2)
        unit_kg = pu1.number_input("単位（kg）", min_value=0.1,
                                   value=float(c.get("unit_kg", 5.0)), step=1.0,
                                   key=f"uk_{fid}",
                                   help="5kg以外に大口向けの30kg・60kgなども設定できます。"
                                        "手入力での請求書作成・作り直し時の既定値です。")
        price = pu2.number_input(f"単価（{unit_kg:g}kgあたり・税込／送料込）",
                                 value=int(c.get("price_per_5kg", 4000)), step=100,
                                 key=f"pr_{fid}")
        kp = billing.known_prices(c["id"]) if not is_new else []
        st.caption("この請求先の単価です。請求書を確定するたびに、その単価へ自動で更新されます。"
                   + ("　品目ごとの直近の単価：" + "／".join(
                       f"{billing._base_name(x['name'])} {billing.price_text(x['kg'] or 1, x['price'])}（{x['date'][5:].replace('-', '/')}）"
                       for x in kp) if len(kp) > 1 else ""))
        item = st.text_input("品名（請求書の明細行）",
                             c.get("item_desc", "令和8年度　福島県産 コシヒカリ (精米) 5㎏"),
                             key=f"im_{fid}")
        subject = st.text_input("メール件名（{month}＝月）",
                                c.get("subject_tmpl", "阿部農園　{month}月分請求につきまして"),
                                key=f"sj_{fid}")
        body = st.text_area("メール本文（{year}＝年・{month}＝月 を差し込み）",
                            c.get("body_tmpl", ""), height=200, key=f"bd_{fid}")
        doc_no = st.number_input("最後に発番した書類番号（次回はこの+1）",
                                 value=int(c.get("last_doc_no", 260000)), step=1,
                                 key=f"dn_{fid}")
        folder = st.text_input(
            "領収書の保存先フォルダ名", c.get("folder", ""), key=f"fd_{fid}",
            placeholder="例：k_京香様",
            help="「発行書類」の下にこの名前でフォルダを自動で作ります。頭文字を"
                 "付けておくと一覧の並びが揃います（こ→k・す→s・て→t）。"
                 "空欄だと領収書はPCに保存されません。")
        local_xlsx = st.text_input("ローカルExcel台帳のファイルパス（任意・PC起動時に追記）",
                                   c.get("local_xlsx", ""), key=f"lx_{fid}",
                                   help="請求書をExcel台帳へ追記している請求先だけ設定します。"
                                        "通常は空欄で構いません。")
        _sv_opts = ["（品名から判断）"] + list(stock_mod.load_config().get("varieties") or [])
        _sv_cur = c.get("stock_variety") or "（品名から判断）"
        if _sv_cur not in _sv_opts:
            _sv_opts.append(_sv_cur)
        sv = st.selectbox(
            "在庫の品種（固定）", _sv_opts, index=_sv_opts.index(_sv_cur), key=f"sv_{fid}",
            help="この請求先の出荷・請求書・領収書を、在庫のどの品種から引くかを固定します。"
                 "品名に品種名が入っていなくても、コシヒカリ在庫から引かれません"
                 "（例：天のつぶ専用の取引先は「天のつぶ」）。")
        active = st.checkbox("有効（月末に自動作成する）", value=c.get("active", True),
                             key=f"ac_{fid}")
        if st.form_submit_button("保存", type="primary"):
            if not cid or not email:
                st.error("ID と メールアドレスは必須です。")
                return
            moved = (int(price), float(unit_kg)) != (int(c.get("price_per_5kg") or 0), float(c.get("unit_kg") or 0))
            billing.upsert_client({
                **c, **({"price_excl": None, "price_at": datetime.now().isoformat(timespec="seconds")} if moved else {}),
                "id": cid.strip(), "name": name.strip(), "yomi": yomi.strip(),
                "invoice_to": invoice_to.strip(), "email": email.strip(),
                "customer_id": customer_id, "price_per_5kg": int(price),
                "unit_kg": float(unit_kg),
                "item_desc": item, "subject_tmpl": subject, "body_tmpl": body,
                "last_doc_no": int(doc_no), "folder": folder.strip(),
                "local_xlsx": local_xlsx.strip(), "active": bool(active),
                "stock_variety": "" if sv.startswith("（") else sv})
            # 設定したフォルダはこの場で作る（PCで操作しているとき）
            made = billing.receipts_folder(billing.get_client(cid.strip()) or {})
            st.success(f"保存しました。保存先：{made}" if made else "保存しました。")
            st.rerun()
    if not is_new:
        if st.button("この請求先を削除", key=f"del_{fid}"):
            billing.delete_client(c["id"])
            st.rerun()


def _billing_master() -> None:
    st.caption("月末に自動で請求書を作成・送信する取引先の一覧。ここで追加・編集できます。")
    # 保存先フォルダの設定漏れは、領収書が黙ってPCに残らない事故になるため目立たせる
    unset = [c["name"] for c in billing.get_clients() if not billing.folder_configured(c)]
    if unset:
        st.warning("保存先フォルダが未設定です。この請求先の領収書はPCに保存されません："
                   + "／".join(unset))
    custs = db.list_customers()
    cust_opts = {c["id"]: f"{c['name']}（{c.get('company') or '—'}）" for c in custs}
    # 閉じている請求先の入力欄は作らない（全件ぶん約300個を毎回作り、請求の画面が重かった）
    for c in billing.get_clients():
        mark = "🟢" if c.get("active", True) else "⚪"
        exp = st.expander(f"{mark} {c['name']} ／ **{billing.price_text(float(c.get('unit_kg') or billing.UNIT_KG), c.get('price_per_5kg', 4000))}**"
                          + (f" ／ {c['email']}" if "@" in (c.get("email") or "") else ""),
                          key=f"cl_exp_{c['id']}", on_change="rerun")
        if exp.open:
            with exp:
                _client_form(c, cust_opts, is_new=False)
    st.divider()
    exp = st.expander("＋ 新しい請求先を追加", key="cl_exp_new", on_change="rerun")
    if exp.open:
        with exp:
            _client_form({}, cust_opts, is_new=True)


def view_billing() -> None:
    tab_issue, tab_pay, tab_master = st.tabs(
        ["請求書の発行・送信", "支払い用QR", "請求先マスタ"])
    with tab_issue:
        _billing_issue()
    with tab_pay:
        _paysheet_issue()
    with tab_master:
        _billing_master()


def _paysheet_issue() -> None:
    """Squareの決済QRを載せた「お支払いのご案内」を1枚作る。

    入力した品名・金額がそのままSquareの決済画面に出る。請求書とは切り離した
    独立の紙にしているのは、システムに載っていない単発の卸や直売でも同じ手順で
    使えるようにするため。
    """
    st.caption("QRを読み取ればその場でカード決済できる紙を作ります。"
               "領収書はお支払いを確認してから発行してください。")
    if not square_pay.is_configured():
        st.warning("SquareのアクセストークンがSecretsに未設定のため、新しい紙は作れません"
                   "（SQUARE_ACCESS_TOKEN）。設定するとこのタブが動きます。")
        _paysheet_history()   # 履歴はDBの記録なので、トークンが無くても見られるようにする
        return

    # 請求先マスタから宛名・品名を引き継げるようにする（毎回打ち直さないため）
    clients = [c for c in billing.get_clients() if c.get("active", True)]
    opts = ["（手入力）"] + [c["name"] for c in clients]
    picked = st.selectbox("請求先から取り込む", opts, key="ps_client")
    src = next((c for c in clients if c["name"] == picked), None)

    c1, c2 = st.columns([3, 2])
    invoice_to = c1.text_input("宛名", value=(src or {}).get("invoice_to", ""),
                               key=f"ps_to_{picked}", placeholder="例：株式会社グラナダ")
    issue_dt = c2.date_input("発行日", value=today(), key="ps_date")
    c3, c4 = st.columns([3, 2])
    item_name = c3.text_input("品名（Squareの決済画面にも出ます）",
                              value=(src or {}).get("item_desc", ""),
                              key=f"ps_item_{picked}", placeholder="例：精米30kg（卸）")
    amount = c4.number_input("金額（円・税込）", min_value=1, step=100, value=14500,
                             key="ps_amount")
    show_bank = st.checkbox("振込先も載せる", value=True, key="ps_bank")
    note = st.text_input("注記（任意）", key="ps_note",
                         value="本状は領収書ではありません。")

    pk = "paysheet_pdf"
    got = bg.take_result("paysheet")       # 裏で作り終えた分を受け取る
    if got:
        st.session_state[pk] = got
    if st.button("🧾 お支払いのご案内を作成", key="ps_make", use_container_width=True):
        if not item_name.strip():
            st.error("品名を入力してください。")
        else:
            def _make(inv_to=invoice_to.strip(), item=item_name.strip(), amt=int(amount),
                      dt=issue_dt, nt=note.strip(), bank=show_bank):
                try:
                    # 決済リンクは1回しか払えないので、紙1枚ごとに必ず新しく作る
                    link = square_pay.create_payment_link(item, amt)
                except Exception as e:  # noqa: BLE001  通信/設定エラーは文面をそのまま出す
                    return False, f"Squareの決済リンクを作れませんでした：{e}"
                pdf = paysheet.build_pay_sheet_pdf(
                    invoice_to=inv_to, item_name=item, amount=amt, pay_url=link["url"],
                    issue_date=dt, note=nt, show_bank=bank)
                paysheet.add_history(inv_to, item, amt, dt, link, note=nt, show_bank=bank)
                return True, "お支払いのご案内を作成しました（下の欄からPDFを開けます）。", {
                    "pdf": pdf, "url": link["url"],
                    "filename": paysheet.pay_sheet_filename(dt.isoformat(), inv_to)}
            _run_bg("お支払いのご案内を作成", _make, kind="paysheet")

    if st.session_state.get(pk):
        d = st.session_state[pk]
        st.success("作成しました（下の発行履歴にも記録済み）。"
                   "印刷して手渡すか、PDFのまま送ってください。")
        st.caption(f"決済リンク： {d['url']}")
        st.download_button("↓ PDFをダウンロード", d["pdf"], file_name=d["filename"],
                           mime="application/pdf", key="ps_dl",
                           use_container_width=True)
        _print_pdf_button(d["pdf"], "ps_new", tray_id=f'ps:{d["filename"]}', filename=d["filename"])

    _paysheet_history()


def _fmt_paid_at(iso: str) -> str:
    """SquareのUTC時刻（例 2026-09-10T03:12:45.123Z）を日本時間の表示にする。"""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


def _paysheet_history() -> None:
    """発行した「お支払いのご案内」の一覧・入金状況・PDF再ダウンロード。

    入金状況は自動では問い合わせない。タブはこの画面を開くたびに全部描画される
    ため、ここでSquareを呼ぶと請求画面の操作のたびに通信が発生してしまう。
    """
    st.divider()
    st.markdown("#### 発行履歴")
    hist = paysheet.get_history()
    if not hist:
        st.caption("まだ発行した紙はありません。")
        return

    unpaid = sum(1 for r in hist if not r.get("paid"))
    c1, c2 = st.columns([3, 2])
    c1.caption(f"全{len(hist)}件／未入金 {unpaid}件。入金状況は右のボタンで"
               "Squareに確認します（カード決済分のみ。振込の入金はここには出ません）。")
    if c2.button("🔄 入金状況を確認", key="ps_refresh", use_container_width=True,
                 disabled=not square_pay.is_configured()):
        try:
            n = paysheet.refresh_payments()
            st.success(f"確認しました。新たに入金を確認：{n}件")
            hist = paysheet.get_history()
        except Exception as e:  # noqa: BLE001  通信/権限エラーは文面をそのまま出す
            st.error(f"Squareに確認できませんでした：{e}")

    st.dataframe(
        pd.DataFrame([{
            "発行日": r["issue_date"],
            "宛名": r["invoice_to"] or "（宛名なし）",
            "品名": r["item_name"],
            "金額": r["amount"],
            "入金": "✅ 入金済み" if r.get("paid") else "未入金",
            "入金日時": _fmt_paid_at(r.get("paid_at", "")),
            "決済リンク": r["url"],
        } for r in hist]),
        hide_index=True, use_container_width=True,
        column_config={
            "金額": st.column_config.NumberColumn(format="¥%d"),
            "決済リンク": st.column_config.LinkColumn(),
        })

    by_label = {f"{r['issue_date']}　{r['invoice_to'] or '（宛名なし）'}　"
                f"{r['item_name']}　¥{r['amount']:,}": r for r in hist}
    pick = st.selectbox("PDFを再ダウンロード", list(by_label), key="ps_hist_pick")
    pdf, fname = paysheet.rebuild_pdf(by_label[pick])
    st.download_button("↓ 選んだ紙のPDFをダウンロード", pdf, file_name=fname,
                       mime="application/pdf", key="ps_hist_dl",
                       use_container_width=True)
    _print_pdf_button(pdf, "ps_hist", tray_id=f"ps:{fname}", filename=fname)


def _month_end(y: int, mo: int) -> date:
    import calendar
    return date(y, mo, calendar.monthrange(y, mo)[1])


def _recent_months(n: int = 13) -> list[str]:
    """当月から過去n-1か月分の 'YYYY-MM' リスト（新しい順）。"""
    out, d = [], today().replace(day=1)
    for _ in range(n):
        out.append(d.strftime("%Y-%m"))
        d = (d - timedelta(days=1)).replace(day=1)
    return out


def _editor_rows(df, taxfree: bool) -> list[dict]:
    """data_editorの表を明細の行リストへ戻す（空行・NaNは捨てる）。"""
    rows = []
    for _, r in df.iterrows():
        name = str(r["項目"] or "").strip()
        if not name or name.lower() == "nan":
            continue
        amt = r["金額"]
        amt = 0 if pd.isna(amt) else int(amt)
        row = {"name": name, "amount": amt}
        if taxfree:
            row["taxfree"] = bool(r["非課税"]) and not pd.isna(r["非課税"])
        rows.append(row)
    return rows


def _payroll_issue() -> None:
    emps = payslip.get_employees()
    if not emps:
        st.info("まず「従業員・支払者」タブで従業員を登録してください。")
        return

    opts = {e["id"]: e["name"] for e in emps}
    c1, c2, c3 = st.columns([2, 1.4, 1.4])
    with c1:
        emp_id = st.selectbox("従業員", list(opts), format_func=lambda k: opts[k],
                              key="pay_emp")
    with c2:
        ym = st.selectbox("対象月", _recent_months(), key="pay_ym")
    y, mo = int(ym[:4]), int(ym[5:7])
    with c3:
        # keyに対象月を含める。固定のkeyだと、対象月を変えても支給日・計算期間が前の月のまま残る
        pay_date = st.date_input("支給日", value=_month_end(y, mo), key=f"pay_date_{ym}",
                                 format="YYYY/MM/DD")
    emp = payslip.get_employee(emp_id) or {}

    c4, c5 = st.columns(2)
    with c4:
        period = st.date_input(
            "計算期間", value=(date(y, mo, 1), _month_end(y, mo)),
            key=f"pay_period_{ym}", format="YYYY/MM/DD")
    with c5:
        show_attend = st.checkbox("勤怠（就業日数・労働時間）を記載する", key="pay_attend")
    p_from, p_to = (period if isinstance(period, tuple) and len(period) == 2
                    else (date(y, mo, 1), _month_end(y, mo)))

    work_days = work_hours = None
    if show_attend:
        c6, c7 = st.columns(2)
        with c6:
            work_days = st.number_input("就業日数", min_value=0.0, max_value=31.0,
                                        value=0.0, step=0.5, key="pay_days")
        with c7:
            work_hours = st.number_input("労働時間", min_value=0.0, value=0.0,
                                         step=1.0, key="pay_hours")

    earn0, ded0 = payslip.prefill(emp)
    if payslip.latest_slip(emp_id):
        st.caption("金額は前回発行した明細の内容を初期表示しています。変更があれば直してください。")

    c8, c9 = st.columns(2)
    with c8:
        st.markdown("**支給**")
        e_ed = st.data_editor(
            pd.DataFrame([{"項目": e["name"], "金額": int(e["amount"]),
                           "非課税": bool(e.get("taxfree"))} for e in earn0]),
            num_rows="dynamic", use_container_width=True, hide_index=True,
            key=f"pay_earn_{emp_id}_{ym}",
            column_config={"金額": st.column_config.NumberColumn(format="%d", step=1000,
                                                                min_value=0),
                           "非課税": st.column_config.CheckboxColumn(
                               help="通勤手当など、所得税の課税対象にしない支給")})
    with c9:
        st.markdown("**控除**")
        d_ed = st.data_editor(
            pd.DataFrame([{"項目": d["name"], "金額": int(d["amount"])} for d in ded0]),
            num_rows="dynamic", use_container_width=True, hide_index=True,
            key=f"pay_ded_{emp_id}_{ym}",
            column_config={"金額": st.column_config.NumberColumn(format="%d", step=100,
                                                                min_value=0)})

    earnings = _editor_rows(e_ed, taxfree=True)
    deductions = _editor_rows(d_ed, taxfree=False)
    t = payslip.totals(earnings, deductions)

    m1, m2, m3 = st.columns(3)
    m1.metric("支給合計", f"¥{t['gross']:,}")
    m2.metric("控除合計", f"¥{t['deduction']:,}")
    m3.metric("差引支給額", f"¥{t['net']:,}")

    # 源泉所得税は手入力。金額の目安だけ添える（税額表・月額表の甲欄が前提）。
    tax_row = next((d for d in deductions if "源泉" in d["name"]), None)
    if t["taxable"] < payslip.KOU_ZERO_LIMIT and tax_row and tax_row["amount"] > 0:
        st.caption(f"ℹ 課税対象支給額が¥{payslip.KOU_ZERO_LIMIT:,}未満です。扶養控除等申告書の"
                   "提出があれば、源泉徴収税額表（月額表・甲欄）では0円になります。")
    elif t["taxable"] >= payslip.KOU_ZERO_LIMIT and (not tax_row or tax_row["amount"] == 0):
        st.caption(f"ℹ 課税対象支給額が¥{payslip.KOU_ZERO_LIMIT:,}以上のため、通常は源泉所得税の"
                   "天引きが必要です（源泉徴収税額表・月額表で確認してください）。")

    note = st.text_input("備考（明細に印字する注記）", value="お振込みにて支給いたします。",
                         key="pay_note")

    pk = f"payslip_pdf_{emp_id}_{ym}"
    if st.button("📄 給与明細を発行", key="pay_issue", use_container_width=True,
                 type="primary", disabled=t["gross"] <= 0,
                 help=None if t["gross"] > 0 else "支給額を入力すると発行できます"):
        pdf = payslip.build_payslip_pdf(
            employee_name=emp["name"], pay_date=pay_date,
            period_from=p_from, period_to=p_to,
            earnings=earnings, deductions=deductions,
            work_days=work_days if show_attend else None,
            work_hours=work_hours if show_attend else None,
            note=note)
        fname = payslip.payslip_filename(pay_date, emp["name"])
        payslip.save_slip(emp_id, emp["name"], ym, pay_date, t,
                          earnings, deductions, pdf, fname)
        saved = payslip.sync_payslips()   # PCなら「発行書類/給与明細/」へ即保存
        st.session_state[pk] = {"pdf": pdf, "filename": fname,
                                "path": saved[0]["path"] if saved else ""}

    data = st.session_state.get(pk)
    if data:
        if data["path"]:
            st.success(f"発行しました。{data['path']} に保存済みです。")
        else:
            st.success("発行しました。次回PC起動時に「発行書類／給与明細」へ保存されます。")
        st.download_button("↓ 給与明細PDFをダウンロード", data["pdf"],
                           file_name=data["filename"], mime="application/pdf",
                           key="pay_dl", use_container_width=True)
        if st.button("🖨 この明細を印刷", key="pay_print", use_container_width=True,
                     help="何か月分かをまとめて印刷するときは「発行履歴・印刷」から"):
            _print_payslips([f"{emp_id}:{ym}"])


def _print_payslips(keys: list[str]) -> None:
    """給与明細を、A4横1枚に左右2件ずつ並べてPCのプリンタへ送る。"""
    import base64
    pdf, count = payslip.build_print(keys)
    if pdf is None:
        st.warning("印刷できる明細がありません。")
        return
    payslip.mark_printed(keys)
    _queue_agent_job("print_pdf", {"b64": base64.b64encode(pdf).decode()},
                     f"給与明細の印刷（{count}件・A4 {print_tray.sheets(count)}枚）")


def _payroll_print_box(slips: dict) -> None:
    """発行済みの明細を選んで、まとめて印刷する。まだ印刷していない分を最初から選んでおく。"""
    keys = [k for k, _ in sorted(slips.items(), reverse=True,
                                 key=lambda kv: (kv[1]["pay_date"], kv[1]["employee_name"]))]
    printed = {k for k in keys if payslip.is_printed(k, slips[k])}
    many = len({s["employee_id"] for s in slips.values()}) > 1

    def _label(k: str) -> str:
        s = slips[k]
        return (f"{s['ym'][:4]}年{int(s['ym'][5:7])}月分" + (f" {s['employee_name']}" if many else "")
                + ("（印刷指示済み）" if k in printed else ""))

    # 印刷・発行・削除で中身が変わったら、選択を「未印刷だけ」に戻す（keyを変える）
    pk = "payprint_" + "|".join(f"{k}{slips[k]['created_at']}{k in printed}" for k in keys)
    with st.container(border=True):
        st.markdown("**🖨 まとめて印刷**")
        st.caption("A4横1枚に、A5の明細を左右2件ずつ並べます。印刷する分を選んでください。")
        sel = st.pills("印刷する明細", keys, selection_mode="multi", format_func=_label, key=pk,
                       default=[k for k in keys if k not in printed], label_visibility="collapsed")
        n = len(sel)
        if st.button(f"🖨 {n}件をまとめて印刷（A4 {print_tray.sheets(n)}枚）" if n
                     else "🖨 まとめて印刷", key="payprint_go", type="primary",
                     use_container_width=True, disabled=not n):
            _print_payslips(sel)


def _payroll_history() -> None:
    import base64

    slips = payslip.get_slips()
    if not slips:
        st.caption("まだ発行した明細はありません。")
        return
    _payroll_print_box(slips)
    emps = {e["id"]: e["name"] for e in payslip.get_employees()}
    year = today().year
    for eid, name in emps.items():
        yt = payslip.year_total(eid, year)
        if yt["gross"]:
            st.caption(f"{name}：{year}年の支給累計 ¥{yt['gross']:,}／"
                       f"控除累計 ¥{yt['deduction']:,}（源泉徴収票・年末調整の確認用）")
    st.divider()
    for key, s in sorted(slips.items(), key=lambda kv: kv[1]["pay_date"], reverse=True):
        mark = "📁" if s.get("synced_to_folder") else "☁"
        with st.expander(f"{mark} {s['pay_date']}　{s['employee_name']}　"
                         f"差引 ¥{s['net']:,}（支給 ¥{s['gross']:,}／控除 ¥{s['deduction']:,}）"):
            c1, c2, c3 = st.columns(3)
            with c1:
                if st.button("🖨 印刷", key=f"payprt_{key}", use_container_width=True):
                    _print_payslips([key])
            with c2:
                st.download_button("↓ PDF", base64.b64decode(s["pdf_b64"]),
                                   file_name=s["filename"], mime="application/pdf",
                                   key=f"payhdl_{key}", use_container_width=True)
            with c3:
                if st.button("🗑 削除", key=f"paydel_{key}", use_container_width=True):
                    payslip.delete_slip(key)
                    st.rerun()


def _payroll_master() -> None:
    st.markdown("**従業員**")
    for e in payslip.get_employees():
        with st.expander(f"👤 {e['name']}"):
            with st.form(f"payemp_{e['id']}"):
                nm = st.text_input("氏名", value=e["name"])
                memo = st.text_input("備考", value=e.get("note", ""))
                c1, c2 = st.columns(2)
                if c1.form_submit_button("保存", use_container_width=True):
                    payslip.upsert_employee({**e, "name": nm.strip(), "note": memo})
                    st.rerun()
                if c2.form_submit_button("削除", use_container_width=True):
                    payslip.delete_employee(e["id"])
                    st.rerun()
    with st.expander("＋ 従業員を追加"):
        with st.form("payemp_new"):
            nm = st.text_input("氏名", placeholder="例：阿部　太郎")
            memo = st.text_input("備考", placeholder="例：2026年8月〜")
            if st.form_submit_button("追加", use_container_width=True) and nm.strip():
                ids = {x["id"] for x in payslip.get_employees()}
                new_id = next(f"emp{i}" for i in range(1, 100) if f"emp{i}" not in ids)
                payslip.upsert_employee({"id": new_id, "name": nm.strip(), "note": memo})
                st.rerun()

    st.divider()
    st.markdown("**支払者（事業主）** — 明細の右下に印字されます")
    er = payslip.get_employer()
    with st.form("pay_employer"):
        name = st.text_input("事業所名", value=er.get("name", ""))
        rep = st.text_input("代表者名", value=er.get("rep", ""))
        addr = st.text_input("住所", value=er.get("address", ""))
        tel = st.text_input("電話番号", value=er.get("tel", ""))
        folder = st.text_input("PDFの保存先フォルダ",
                               value=db.get_setting(payslip.FOLDER_KEY)
                               or payslip.DEFAULT_FOLDER)
        if st.form_submit_button("保存", use_container_width=True):
            payslip.save_employer({"name": name, "rep": rep, "address": addr, "tel": tel})
            db.set_setting(payslip.FOLDER_KEY, folder)
            st.success("保存しました")


def view_payroll() -> None:
    tab_issue, tab_hist, tab_master = st.tabs(
        ["給与明細の発行", "発行履歴・印刷", "従業員・支払者"])
    with tab_issue:
        _payroll_issue()
    with tab_hist:
        _payroll_history()
    with tab_master:
        _payroll_master()


# ===========================================================================
# 🧾 見積（見積書の作成・送信 ／ 発行履歴 ／ メール文面）
# ===========================================================================
_QUOTE_TAX_OPTS = {"税込で入力・表示する": True, "税抜で入力・表示する": False}
_QUOTE_RATES = ["8%（お米などの軽減税率）", "10%（送料・資材など）"]


def _quote_editor_rows(df) -> list[dict]:
    """data_editorの表を見積明細の行リストへ戻す（空行・NaNは捨てる）。"""
    def _txt(r, col) -> str:
        v = r[col]
        return "" if pd.isna(v) else str(v).strip()

    rows = []
    for _, r in df.iterrows():
        name = _txt(r, "内容")
        if not name:
            continue
        rows.append({
            "name": name, "cond": _txt(r, "適用条件"),
            "qty": 0.0 if pd.isna(r["数量"]) else float(r["数量"]),
            "unit": _txt(r, "単位"),
            "price": 0.0 if pd.isna(r["単価"]) else float(r["単価"]),
            "rate": 8 if pd.isna(r["税率"]) else int(str(r["税率"]).split("%")[0]),
        })
    return rows


def _quote_field_rows(df) -> list[dict]:
    """記載項目（納期・お支払条件など）の表を [{label, value}] へ戻す。"""
    rows = []
    for _, r in df.iterrows():
        label = "" if pd.isna(r["項目"]) else str(r["項目"]).strip()
        value = "" if pd.isna(r["内容"]) else str(r["内容"]).strip()
        if label and value:
            rows.append({"label": label, "value": value})
    return rows


def _quote_mail_form(q: dict, prefix: str) -> None:
    """見積書PDFを添付してGmailで送る（文面をその場で直してから送信する）。

    prefix は画面上の置き場所（作成画面／発行履歴）。同じ見積書のフォームが
    両方に出てもウィジェットのキーが衝突しないよう分けている。
    """
    qid = f"{prefix}_{q['id']}"
    sub0, body0 = quote.render_mail(q)
    st.markdown("**✉ メールで送る**")
    if q.get("status") == "sent":
        st.caption(f"送信済み：{q.get('sent_at', '')} ／ {q.get('email', '')}")
    to = st.text_input("送付先メールアドレス", value=q.get("email", ""), key=f"qto_{qid}")
    subject = st.text_input("件名", value=sub0, key=f"qsub_{qid}")
    body = st.text_area("本文", value=body0, height=340, key=f"qbody_{qid}",
                        help="ここで直した文面がそのまま送られます。よく使う言い回しは"
                             "「メール文面」タブで既定として保存できます。")

    ck = f"qconf_{qid}"
    if st.session_state.get(ck):
        st.markdown(f"**{to} へ見積書PDFを添付して送信します。よろしいですか？**")
        cc1, cc2 = st.columns(2)
        if cc1.button("✅ はい、送信する", type="primary", key=f"qyes_{qid}",
                      use_container_width=True):
            with st.spinner("送信中…"):
                r = quote.send_quote(q["id"], subject, body, to_addr=to)
            if r.get("ok"):
                st.session_state.pop(ck, None)
                st.success(f"{to} へ送信しました。")
                st.balloons()
                st.rerun()
            else:
                st.error(f"送信できませんでした：{r.get('msg')}")
        if cc2.button("やめる", key=f"qno_{qid}", use_container_width=True):
            st.session_state.pop(ck, None)
            st.rerun()
    else:
        label = "✉ もう一度送信する" if q.get("status") == "sent" else "✉ この内容で送信する"
        if st.button(label, type="primary", key=f"qsend_{qid}",
                     use_container_width=True, disabled=not to.strip()):
            st.session_state[ck] = True
            st.rerun()


def _quote_issue() -> None:
    import base64

    clients = billing.get_clients()
    copts = {**{c["id"]: c["name"] for c in clients},
             "": "その他（宛名を直接入力する）"}
    cid = st.selectbox("宛先", list(copts), format_func=lambda k: copts[k], key="q_cid")
    cli = (billing.get_client(cid) or {}) if cid else {}

    c1, ch, c2 = st.columns([2, .8, 2])
    to_name = c1.text_input("宛名（敬称の前）", value=cli.get("invoice_to", ""),
                            key=f"q_to_{cid}",
                            placeholder="例：株式会社グラナダ 鉄板焼きかいか")
    honorific = ch.selectbox("敬称", ["御中", "様"], key=f"q_hon_{cid}")
    email = c2.text_input("送付先メールアドレス", value=cli.get("email", ""),
                          key=f"q_mail_{cid}")

    c3, c4, c5 = st.columns([2, 1, 1])
    title = c3.text_input("件名", value="お米代", key="q_title")
    issue_date = c4.date_input("発行日", value=today(), key="q_date", format="YYYY/MM/DD")
    # 見積番号・有効期限はキーを付けない（発行するたび／発行日を直すたびに
    # 既定値が入り直るようにするため。手で直した値はそのまま残る）
    doc_no = c5.number_input("見積番号", value=quote.next_doc_no(), step=1)

    c6, c7 = st.columns([1, 2])
    valid_until = c6.date_input("有効期限", value=quote.default_valid_until(issue_date),
                                format="YYYY/MM/DD")
    tax_label = c7.radio("単価の入力・表示", list(_QUOTE_TAX_OPTS), horizontal=True,
                         key="q_taxmode",
                         help="お客様に伝えている金額をそのまま載せられるよう、既定は"
                              "税込です。どちらでも合計欄には税抜・消費税・税込を"
                              "並べて印字します。")
    tax_included = _QUOTE_TAX_OPTS[tax_label]
    # 合計欄の内訳（税抜・消費税・税込）は要らないことも多いので、出す／出さないを
    # 選べるようにして、選んだ状態を次回以降も覚えておく
    show_tax = st.checkbox(
        "明細の下に合計欄（税抜金額合計・消費税等・税込合計）を印字する",
        value=bool(db.get_setting(quote.SHOW_TAX_KEY, True)), key="q_showtax",
        on_change=lambda: db.set_setting(quote.SHOW_TAX_KEY,
                                         st.session_state["q_showtax"]),
        help="外すと、金額は上の「お見積金額」欄だけになります。")

    with st.expander("記載項目（納期・お支払条件など）を追加・変更する"):
        st.caption("件名の下に「項目：内容」の形で並びます。行を足せばいくつでも書けます"
                   "（例：お届け方法／切り替え時期／数量の考え方）。")
        f_ed = st.data_editor(
            pd.DataFrame([{"項目": f["label"], "内容": f["value"]}
                          for f in quote.DEFAULT_FIELDS]),
            num_rows="dynamic", use_container_width=True, hide_index=True,
            key="q_fields",
            column_config={"項目": st.column_config.TextColumn(width="small"),
                           "内容": st.column_config.TextColumn(width="large")})
    fields = _quote_field_rows(f_ed)

    st.markdown("**明細**")
    st.caption("単価は「単位」あたりの金額です（例：単位＝30kg、単価＝15,000 なら"
               "「30kgあたり15,000円」）。数量を空欄にすると、その行は"
               "“単価のご提示”になり合計に入りません。条件ごとの単価を並べたいとき"
               "（例：一部お切り替え＝月40kgまでは15,000円／全量お切り替え＝年間1t以上は"
               "14,000円）に使えます。")
    st.caption("💡 単価は" + ("**税込**で入力してください。" if tax_included else
               "**税別（税抜）**で入力してください。見積金額も税別で印字し、消費税は別掲します。"))
    init = [{"内容": billing.item_with_unit(cli["item_desc"], cli.get("unit_kg")) if cli.get("item_desc")
             else quote.DEFAULT_ITEM["name"], "適用条件": "",
             "数量": 1.0, "単位": "個",
             "単価": int(cli.get("price_per_5kg") or quote.DEFAULT_ITEM["price"]),
             "税率": _QUOTE_RATES[0]}]
    pre = st.session_state.get("q_prefill")      # 「かんたん見積」から取り込んだ明細
    if pre:
        init = [{"内容": it["name"], "適用条件": "", "数量": it["qty"], "単位": it["unit"],
                 "単価": it["price"], "税率": _QUOTE_RATES[0 if it["rate"] == 8 else 1]}
                for it in pre["items"]]
        st.info("「かんたん見積」の内容を明細に入れました（単価は税込）。"
                "上の「単価の入力・表示」は税込のまま、宛名を確かめて発行してください。")
    edited = st.data_editor(
        pd.DataFrame(init), num_rows="dynamic", use_container_width=True,
        hide_index=True, key=f"q_items_{cid}_{pre['ver'] if pre else 0}",
        column_config={
            "内容": st.column_config.TextColumn(width="large"),
            "適用条件": st.column_config.TextColumn(
                width="medium", help="例：月40kgまで／年間1,000kg以上（空欄なら列ごと出ません）"),
            "数量": st.column_config.NumberColumn(
                step=1.0, min_value=0.0, help="空欄にすると単価のご提示だけの行になります"),
            "単位": st.column_config.TextColumn(width="small", help="例：個／袋／30kg／口／式"),
            "単価": st.column_config.NumberColumn(format="%d", step=100, min_value=0),
            "税率": st.column_config.SelectboxColumn(options=_QUOTE_RATES, width="medium"),
        })
    items = _quote_editor_rows(edited)
    t = quote.totals(items, tax_included)

    if t["has_total"]:
        m1, m2, m3 = st.columns(3)
        if tax_included:
            m1.metric("税抜合計", f"¥{t['excl']:,}")
            m2.metric("消費税等", f"¥{t['tax']:,}")
            m3.metric("お見積金額（税込）", f"¥{t['total']:,}")
        else:
            m1.metric("お見積金額（税別）", f"¥{t['excl']:,}")
            m2.metric("消費税等", f"¥{t['tax']:,}")
            m3.metric("参考：税込合計", f"¥{t['total']:,}")
    elif items:
        st.info(f"数量のある行が無いので、合計は出さずに単価のご提示として"
                f"「{quote.price_range(items, tax_included)}」と印字します。")

    headline = st.text_input(
        "見積金額欄に出す文言（空欄なら自動）", key="q_headline",
        placeholder=quote.price_summary(items, tax_included) if items else "",
        help="自動の文言を使わず、自分で書きたいときに入れてください"
             "（例：ご採用のプランにより決定）。")
    note = st.text_area("備考（見積書に印字する注記）", height=80, key="q_note",
                        value="本見積には精米・袋詰め・送料を含みます。")

    ready = bool(items) and bool(to_name.strip())
    if st.button("📄 見積書を発行", type="primary", use_container_width=True,
                 disabled=not ready, key="q_issue",
                 help=None if ready else "宛名と明細を入力すると発行できます"):
        pdf = quote.build_quote_pdf(
            to_name=to_name.strip(), items=items, tax_included=tax_included,
            issue_date=issue_date, doc_no=int(doc_no), valid_until=valid_until,
            title=title, fields=fields, headline=headline, note=note,
            show_tax=show_tax, honorific=honorific)
        fname = quote.quote_filename(issue_date, to_name.strip())
        qid = quote.save_quote({
            "doc_no": int(doc_no), "client_id": cid, "to_name": to_name.strip(),
            "honorific": honorific, "email": email.strip(), "title": title,
            "issue_date": issue_date.isoformat(),
            "valid_until": valid_until.isoformat() if valid_until else "",
            "fields": fields, "headline": headline, "note": note,
            "show_tax": show_tax,
            "items": items, "tax_included": tax_included, "amount": t["total"],
            "price_text": quote.price_summary(items, tax_included, headline),
        }, pdf, fname)
        saved = quote.sync_quotes()   # PCならこの場で発行書類フォルダへ書き出す
        st.session_state["q_issued"] = qid
        st.session_state["q_saved_path"] = next(
            (s["path"] for s in saved if s.get("id") == qid), "")
        st.rerun()

    qid = st.session_state.get("q_issued")
    q = quote.get_quote(qid) if qid else None
    if not q:
        return

    st.divider()
    path = st.session_state.get("q_saved_path", "")
    if path:
        st.success(f"発行しました（見積番号 {q['doc_no']}）。{path} に保存済みです。")
    else:
        st.success(f"発行しました（見積番号 {q['doc_no']}）。"
                   "次回PC起動時に「発行書類」フォルダへ保存されます。")
    st.download_button("📄 見積書PDFを開く / 保存", base64.b64decode(q["pdf_b64"]),
                       file_name=q["filename"], mime="application/pdf",
                       key=f"qdl_{qid}", use_container_width=True)
    _pdf_preview(q["pdf_b64"])
    _quote_mail_form(q, "issue")


def _quote_history() -> None:
    import base64

    quotes = quote.get_quotes()
    if not quotes:
        st.caption("まだ発行した見積書はありません。")
        return
    for qid, q in sorted(quotes.items(), key=lambda kv: kv[1]["created_at"],
                         reverse=True):
        mark = ("✅" if q.get("status") == "sent"
                else "📁" if q.get("synced_to_folder") else "☁")
        amount = q.get("price_text") or f"¥{q['amount']:,}（税込）"
        with st.expander(f"{mark} {q['issue_date']}　{q['to_name']}　"
                         f"{amount}　／ 見積番号 {q['doc_no']}"):
            st.caption(f"件名 {q.get('title') or '—'} ／ "
                       f"有効期限 {q.get('valid_until') or '—'}")
            st.dataframe([{"内容": i["name"], "適用条件": i.get("cond", ""),
                           "数量": i["qty"] or "", "単位": i["unit"],
                           "単価": f"¥{int(i['price']):,}", "税率": f"{i['rate']}%"}
                          for i in q.get("items", [])],
                         use_container_width=True, hide_index=True)
            c1, c2 = st.columns(2)
            c1.download_button("↓ PDF", base64.b64decode(q["pdf_b64"]),
                               file_name=q["filename"], mime="application/pdf",
                               key=f"qhdl_{qid}", use_container_width=True)
            if c2.button("🗑 削除", key=f"qhdel_{qid}", use_container_width=True):
                quote.delete_quote(qid)
                st.rerun()
            st.divider()
            _quote_mail_form(q, "hist")


def _quote_mail_master() -> None:
    st.caption("見積書を送るときの既定の文面です。差し込み記号：{to_name}＝宛名（御中付き）"
               "／{title}＝件名／{price}＝金額の文言（合計、または"
               "「¥14,000〜¥15,000（税込・30kgあたり）」のような単価のご提示）"
               "／{amount}＝税込合計（数字だけ）／{valid_until}＝有効期限"
               "／{issue_date}＝発行日／{doc_no}＝見積番号")
    t = quote.get_mail_tmpl()
    with st.form("quote_mail_tmpl"):
        subject = st.text_input("件名", value=t["subject"])
        body = st.text_area("本文", value=t["body"], height=340)
        folder = st.text_input(
            "PDFの保存先フォルダ（請求先が紐づかない見積書）",
            value=db.get_setting(quote.FOLDER_KEY) or quote.DEFAULT_FOLDER,
            help="請求先マスタから宛先を選んだ見積書は、その取引先のフォルダへ保存します。")
        if st.form_submit_button("保存", type="primary"):
            quote.save_mail_tmpl(subject, body)
            db.set_setting(quote.FOLDER_KEY, folder.strip())
            st.success("保存しました。次に発行する見積書からこの文面になります。")


def _qs_pick_customer() -> None:
    """かんたん見積で送る相手を選んだら、その住所の都道府県を届け先に入れる。"""
    cid = st.session_state.get("qs_cust")
    cust = db.get_customer(cid) if cid else None
    pref = quick_quote.pref_of(cust.get("address"), cust.get("zip")) if cust else ""
    if pref:
        st.session_state["qs_pref"] = pref
    st.session_state["qs_cust_pref"] = pref


def _qs_to_issue(cust: dict | None, items: list[dict]) -> None:
    """かんたん見積の明細と宛名を「見積書の作成・送信」へ渡す。"""
    ver = int(st.session_state.get("q_prefill", {}).get("ver", 0)) + 1
    st.session_state["q_prefill"] = {"ver": ver, "items": items}
    if not cust:
        return
    cli = next((c for c in billing.get_clients() if c.get("customer_id") == cust["id"]), None)
    if cli:                                   # 請求先マスタにある相手は、その宛名を使う
        st.session_state["q_cid"] = cli["id"]
        return
    st.session_state["q_cid"] = ""
    st.session_state["q_to_"] = cust["name"]
    st.session_state["q_hon_"] = quick_quote.honorific_of(cust["name"])
    st.session_state["q_mail_"] = ""          # 前の相手のメールアドレスを残さない


def _quote_simple() -> None:
    """送る相手（または都道府県）と精米・玄米の数量から、米代＋送料の総額をその場で出す。"""
    st.caption("送る相手と数量を入れると、米代と送料（ヤマト契約運賃・福島発）を足した総額が出ます。"
               "精米と玄米は同じ箱に入れて、送料がいちばん安くなる箱の分け方で計算します。")
    pr = quick_quote.get_prices()

    def _save_prices() -> None:
        quick_quote.save_prices(st.session_state["qs_p_seimai"], st.session_state["qs_p_genmai"])

    custs = {c["id"]: c for c in db.list_customers()}

    def _real(v) -> str:                      # 仮に「0」や「-」で登録された住所は、無いものとして扱う
        return "" if not str(v or "").strip("0-ー－ 　") else str(v).strip()

    def _cust_label(i) -> str:
        c = custs[i]
        area = _real(c.get("address"))[:12]
        return c["name"] + (f"（{c['company']}）" if c.get("company") else "") + (f"　{area}" if area else "")

    cid = st.selectbox("送る相手（顧客から選ぶ）", list(custs), index=None, format_func=_cust_label,
                       key="qs_cust", on_change=_qs_pick_customer,
                       placeholder="名前を入れて検索（顧客にいない相手は、空のまま都道府県を選ぶ）")
    cust = custs.get(cid)
    st.session_state.setdefault("qs_pref", "東京都")
    c1, c2, c3 = st.columns([1, 1, 1.3])
    seimai = c1.number_input("精米（kg）", min_value=0.0, step=5.0, value=0.0, key="qs_seimai")
    genmai = c2.number_input("玄米（kg）", min_value=0.0, step=5.0, value=0.0, key="qs_genmai")
    pref = c3.selectbox("届け先の都道府県", quick_quote.PREFECTURES, key="qs_pref")
    if cust:
        home = st.session_state.get("qs_cust_pref", "")
        where = " ".join(x for x in (_real(cust.get("zip")) and f"〒{cust['zip']}", _real(cust.get("address")),
                                     _real(cust.get("address2"))) if x)
        if not home:
            st.warning(f"{cust['name']} 様の住所から都道府県が読み取れませんでした。"
                       f"届け先の都道府県を選んでください。（登録の住所：{where or 'なし'}）")
        elif home != pref:
            st.warning(f"{cust['name']} 様の登録住所は{home}ですが、{pref}の送料で計算しています。")
        else:
            st.caption(f"届け先：{where}")
    with st.expander("米の単価（税込・送料別）を変える"):
        p1, p2 = st.columns(2)
        p1.number_input("精米 5kgあたり（円）", min_value=0, step=100, value=int(pr["seimai"]),
                        key="qs_p_seimai", on_change=_save_prices)
        p2.number_input("玄米 5kgあたり（円）", min_value=0, step=100, value=int(pr["genmai"]),
                        key="qs_p_genmai", on_change=_save_prices)
        st.caption("変えた単価は次回以降も使います。")
    pr = {"seimai": float(st.session_state.get("qs_p_seimai", pr["seimai"])),
          "genmai": float(st.session_state.get("qs_p_genmai", pr["genmai"]))}

    if seimai + genmai <= 0:
        st.info("精米か玄米の数量を入れてください。")
        return
    e = quick_quote.estimate(seimai, genmai, pref, pr)
    m1, m2, m3 = st.columns(3)
    m1.metric("米代（税込）", f"¥{e['rice']:,}")
    m2.metric("送料（税込）", f"¥{e['ship']:,}")
    m3.metric("総額（税込）", f"¥{e['total']:,}")
    kg = seimai + genmai
    st.caption(f"{pref}（{e['area']}）／ 合計 {kg:g}kg ／ 1kgあたり ¥{e['total'] / kg:,.0f}（送料込み）")
    st.caption(f"送料は税込です：ヤマト運賃 ¥{e['ship_excl']:,}（税抜）＋ 消費税10% "
               f"¥{e['ship'] - e['ship_excl']:,} ＝ ¥{e['ship']:,}")
    st.markdown("**箱の分け方**")
    st.dataframe([{"箱": f"{i}箱目", "重さ": f"{b['kg']}kg", "サイズ": f"{b['size']}",
                   "運賃（税抜）": f"¥{b['fare']:,}",
                   "運賃（税込）": f"¥{round(b['fare'] * 1.1):,}"} for i, b in enumerate(e["boxes"], 1)],
                 hide_index=True, use_container_width=True)

    with st.expander("都道府県（エリア）ごとの総額をくらべる"):
        rows = []
        for area in quick_quote.AREAS:
            rep = next(p for p, a in quick_quote.PREF_AREA.items() if a == area)
            x = quick_quote.estimate(seimai, genmai, rep, pr)
            rows.append({"エリア": area, "送料（税込）": f"¥{x['ship']:,}", "総額（税込）": f"¥{x['total']:,}"})
        st.dataframe(rows, hide_index=True, use_container_width=True)

    if st.button("この内容で見積書を作る", key="qs_to_issue", use_container_width=True):
        _qs_to_issue(cust, quick_quote.to_quote_items(e, seimai, genmai, pr))
        st.success("明細" + ("と宛名" if cust else "") + "を取り込みました。「見積書の作成・送信」タブを開いて、"
                   + ("宛名を確かめて" if cust else "宛名を入れて") + "発行してください。")


def _bank_box() -> None:
    """振込先（請求書と同じ情報）。見積をLINEやメールで送るときに、ワンクリックでコピーできる。"""
    from lib import pdf_common
    parts = pdf_common.BANK_INFO.split("　")
    full = f"{pdf_common.BANK_INFO}\n口座名義　{pdf_common.BANK_HOLDER}"
    with st.container(border=True):
        st.markdown("**阿部農園の振込先**　<span style='opacity:.7;font-size:.85rem'>"
                    "右上のコピーボタンでコピーできます</span>", unsafe_allow_html=True)
        c1, c2 = st.columns([2.2, 1])
        c1.code(full, language=None)
        if len(parts) >= 3:
            c2.code(parts[-1], language=None)      # 口座番号だけ
            c2.caption("↑ 口座番号だけ")


def view_quote() -> None:
    _bank_box()
    tab_simple, tab_issue, tab_hist, tab_mail = st.tabs(
        ["かんたん見積", "見積書の作成・送信", "発行履歴", "メール文面"])
    with tab_simple:
        _quote_simple()
    with tab_issue:
        _quote_issue()
    with tab_hist:
        _quote_history()
    with tab_mail:
        _quote_mail_master()



# ===========================================================================
# 📒 帳簿（食糧法第48条：うるち/もち × 玄米/精米 の買受・販売・在庫）
# ===========================================================================
_LEDGER_KIND_LABELS = list(ledger.ENTRY_KINDS.values())
_LEDGER_LABEL_TO_KIND = {v: k for k, v in ledger.ENTRY_KINDS.items()}


def _ledger_fy_picker() -> tuple[int, date, date]:
    """年度（4/1〜翌3/31）を選ぶ。必要なら任意の期間も指定できる。"""
    cur = ledger.fy_of(today())
    years = list(range(cur + 1, cur - 6, -1))
    c1, c2 = st.columns([2, 3])
    fy = c1.selectbox("年度", years, index=years.index(cur),
                      format_func=ledger.fy_label, key="ledger_fy")
    start, end = ledger.fy_range(fy)
    custom = c2.checkbox("期間を自分で指定する", key="ledger_custom",
                         help="通常は年度（4月1日〜翌年3月31日）のままで構いません。")
    if custom:
        c3, c4 = st.columns(2)
        start = c3.date_input("開始日", start, key="ledger_start")
        end = c4.date_input("終了日", end, key="ledger_end")
    return fy, start, end


def _ledger_summary(fy: int, start: date, end: date) -> None:
    flags = ledger.load_flags()
    orders_all = db.list_orders()
    entries = db.list_ledger_entries()
    s = ledger.summarize(orders_all, entries, start, end, flags)
    j = s["judge"]

    ui.section("20精米トンの判定（法第47条）",
               "玄米は「玄米量×0.91」で精米換算。無償譲渡と、自家生産米を"
               "届出事業者へ出荷・販売した分は判定から除いています。")
    k1, k2, k3 = st.columns(3)
    k1.markdown(ui.kpi("判定対象", f'{j["対象_精米トン"]:.3f}', "精米トン"),
                unsafe_allow_html=True)
    k2.markdown(ui.kpi("出荷・販売の合計", f'{j["全体_精米換算kg"]:,.0f}', "精米換算kg"),
                unsafe_allow_html=True)
    k3.markdown(ui.kpi("判定から除外",
                       f'{j["除外_無償譲渡kg"] + j["除外_届出事業者kg"]:,.0f}',
                       f'無償譲渡 {j["除外_無償譲渡kg"]:,.0f} ／ '
                       f'届出事業者向け {j["除外_届出事業者kg"]:,.0f}（精米換算kg）'),
                unsafe_allow_html=True)
    if j["超過"]:
        st.warning(f'**{j["届出要否"]}** — 年間20精米トン以上のため、事業開始前の届出が必要です。')
    else:
        st.info(f'**{j["届出要否"]}** — 20精米トンに満たない場合の届出は任意です。')

    st.divider()
    ui.section("種類別の数量（kg）",
               "「種類」＝うるち／もち、玄米／精米（農水省Q&A A12）。"
               "最低限の記載事項は ①買受数量 ②販売数量 ③在庫数量 です。")
    # 実地棚卸をしていない区分は値が無い。数値列のままだと "None" と表示されるので、
    # その2列だけ文字列（未実施は「—」）にする。
    nullable = ("期末在庫kg(実地)", "差異kg")
    rows = [{c: (ledger.fmt(r[c]) if c in nullable else r[c])
             for c in ledger.SUMMARY_COLS} for r in s["rows"]]
    cfg = {c: st.column_config.NumberColumn(c, format="%.1f")
           for c in ledger.SUMMARY_COLS[1:] if c not in nullable}
    cfg.update({c: st.column_config.TextColumn(c) for c in nullable})
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True,
                 column_config=cfg)
    st.caption("販売数量は注文データから自動集計しています。"
               "期首在庫・買受数量・自家生産入庫・とう精・実地棚卸は"
               "「買受・在庫の入力」タブで記録してください。"
               "在庫数量は実地棚卸があればその値、無ければ帳簿計算値です。")
    for w in s["warnings"]:
        st.warning(w)

    st.divider()
    ui.section("年度単位で保存する",
               "帳簿は3年間の保存義務があります（不備・虚偽・未保存は20万円以下の過料）。")
    c1, c2 = st.columns(2)
    c1.download_button(
        "📄 帳簿CSVをダウンロード",
        ledger.build_csv(fy, s, entries, flags),
        file_name=ledger.csv_filename(fy), mime="text/csv",
        use_container_width=True,
    )
    if c2.button("📕 帳簿PDFを作成", use_container_width=True, type="primary"):
        st.session_state["ledger_pdf"] = (fy, ledger.build_pdf(fy, s, entries, flags))
    saved = st.session_state.get("ledger_pdf")
    if saved and saved[0] == fy:
        c2.download_button("↓ 帳簿PDFを開く / 保存", saved[1],
                           file_name=ledger.pdf_filename(fy),
                           mime="application/pdf", use_container_width=True)

    with st.expander(f'販売明細（{len(s["details"])}件）'):
        if s["details"]:
            st.dataframe(pd.DataFrame([{
                "日付": r["日付"], "顧客": r["顧客"], "商品": r["商品"], "個数": r["個数"],
                "うるち/もち": r["うるち/もち"], "玄米kg": r["玄米kg"], "精米kg": r["精米kg"],
                "精米換算kg": r["精米換算kg"], "20トン判定": r["20トン判定"],
                "除外理由": r["除外理由"],
            } for r in s["details"]]), use_container_width=True, hide_index=True)
        else:
            st.caption("この期間の販売はありません。")


def _ledger_entry_form(start: date, end: date) -> None:
    ui.section("記録を追加する",
               "注文データから分からない分（仕入・収穫の入庫・とう精・棚卸）を入れます。"
               "注文データは書き換えません。")
    with st.form("ledger_add", clear_on_submit=True):
        c1, c2, c3 = st.columns([2, 3, 2])
        d = c1.date_input("日付", min(max(today(), start), end))
        kind_label = c2.selectbox("区分", _LEDGER_KIND_LABELS)
        rice = c3.selectbox("うるち／もち", list(ledger.RICE_TYPES))
        c4, c5, c6 = st.columns(3)
        form = c4.selectbox("玄米／精米", list(ledger.FORMS),
                            help="「とう精」は玄米を投入して精米を得る記録なので、この欄は使いません。")
        qty = c5.number_input("数量kg", min_value=0.0, step=10.0, format="%.1f")
        qty_out = c6.number_input("とう精の産出kg（精米）", min_value=0.0, step=10.0,
                                  format="%.1f",
                                  help="区分が「とう精」のときだけ使います（玄米◯kgを搗いて精米◯kg）。")
        c7, c8 = st.columns([2, 3])
        party = c7.text_input("相手方（仕入先など）", "")
        note = c8.text_input("備考", "")
        minus = st.checkbox("マイナス（在庫を減らす）として記録する",
                            help="「その他増減」でロス・自家消費などを差し引くときに使います。")
        if st.form_submit_button("記録する", type="primary"):
            kind = _LEDGER_LABEL_TO_KIND[kind_label]
            if qty <= 0 and not (kind == "mill" and qty_out > 0):
                st.error("数量kgを入れてください。")
            else:
                db.add_ledger_entry({
                    "entry_date": d.isoformat(), "kind": kind,
                    "rice_type": rice, "form": "玄米" if kind == "mill" else form,
                    "qty_kg": -qty if (minus and kind == "adjust") else qty,
                    "qty_out_kg": qty_out if kind == "mill" else 0.0,
                    "counterparty": party.strip(), "note": note.strip(),
                })
                st.success("記録しました。")
                st.rerun()

    st.divider()
    ui.section("この期間の記録", f"{start:%Y/%m/%d}〜{end:%Y/%m/%d}")
    st.caption("期首在庫は、期間開始日より前の直近の「在庫（実地棚卸）」から自動で引きます"
               "（期間外なのでこの一覧には出ません）。")
    entries = [e for e in db.list_ledger_entries()
               if start <= (ledger.parse_date(e.get("entry_date")) or date(1, 1, 1)) <= end]
    if not entries:
        st.caption("まだ記録がありません。")
        return

    df = pd.DataFrame([{
        "ID": e["id"], "日付": ledger.parse_date(e["entry_date"]),
        "区分": ledger.kind_label(e["kind"]),
        "うるち/もち": e.get("rice_type") or "うるち",
        "玄米/精米": e.get("form") or "玄米",
        "数量kg": float(e.get("qty_kg") or 0),
        "とう精産出kg": float(e.get("qty_out_kg") or 0),
        "相手方": e.get("counterparty") or "", "備考": e.get("note") or "",
        "削除": False,
    } for e in entries])
    edited = st.data_editor(
        df, use_container_width=True, hide_index=True, num_rows="fixed",
        column_config={
            "ID": st.column_config.NumberColumn("ID", disabled=True),
            "日付": st.column_config.DateColumn("日付", format="YYYY/MM/DD"),
            "区分": st.column_config.SelectboxColumn("区分", options=_LEDGER_KIND_LABELS),
            "うるち/もち": st.column_config.SelectboxColumn(
                "うるち/もち", options=list(ledger.RICE_TYPES)),
            "玄米/精米": st.column_config.SelectboxColumn(
                "玄米/精米", options=list(ledger.FORMS)),
            "数量kg": st.column_config.NumberColumn("数量kg", step=1.0, format="%.1f"),
            "とう精産出kg": st.column_config.NumberColumn("とう精産出kg", step=1.0,
                                                    format="%.1f"),
            "削除": st.column_config.CheckboxColumn("削除"),
        },
        key="ledger_editor",
    )
    if st.button("記録を保存", type="primary"):
        n_upd = n_del = 0
        for _, r in edited.iterrows():
            eid = int(r["ID"])
            if r["削除"]:
                db.delete_ledger_entry(eid)
                n_del += 1
                continue
            kind = _LEDGER_LABEL_TO_KIND.get(r["区分"], "buy")
            db.update_ledger_entry(eid, {
                "entry_date": pd.to_datetime(r["日付"]).date().isoformat(),
                "kind": kind, "rice_type": r["うるち/もち"],
                "form": "玄米" if kind == "mill" else r["玄米/精米"],
                "qty_kg": float(r["数量kg"] or 0),
                "qty_out_kg": float(r["とう精産出kg"] or 0) if kind == "mill" else 0.0,
                "counterparty": r["相手方"] or "", "note": r["備考"] or "",
            })
            n_upd += 1
        st.success(f"{n_upd}件を保存、{n_del}件を削除しました。")
        st.rerun()


def _ledger_classify(start: date, end: date) -> None:
    flags = ledger.load_flags()

    ui.section("事業者", "帳簿の表題に印字されます。")
    c1, c2 = st.columns([2, 3])
    name = c1.text_input("事業者名", flags.get("business_name", ""), key="ledger_biz")
    own = c2.checkbox("販売する米はすべて自家生産米", value=bool(flags.get("own_production")),
                      key="ledger_own",
                      help="Q&A A8の「届出事業者へ出荷・販売した分の除外」は自家生産米が前提です。"
                           "仕入れた米を転売している場合はオフにしてください。")
    if st.button("保存", key="ledger_save_biz"):
        flags["business_name"] = name.strip()
        flags["own_production"] = bool(own)
        ledger.save_flags(flags)
        st.success("保存しました。")
        st.rerun()

    st.divider()
    ui.section("商品の うるち／もち",
               "帳簿の「種類」に使います。未設定は商品名から自動判定（既定はうるち）。")
    prods = db.list_products(active_only=False)
    prow = pd.DataFrame([{
        "商品名": p["name"], "区分": p["category"],
        "うるち/もち": ledger.product_rice_type(p["name"], flags),
    } for p in prods])
    edited = st.data_editor(
        prow, use_container_width=True, hide_index=True, num_rows="fixed",
        column_config={
            "商品名": st.column_config.TextColumn("商品名", disabled=True),
            "区分": st.column_config.TextColumn("区分", disabled=True),
            "うるち/もち": st.column_config.SelectboxColumn(
                "うるち/もち", options=list(ledger.RICE_TYPES)),
        },
        key="ledger_rice_editor",
    )
    if st.button("うるち／もちを保存", type="primary", key="ledger_save_rice"):
        keep = dict(flags.get("rice_type_by_product") or {})
        keep.update({str(r["商品名"]): r["うるち/もち"] for _, r in edited.iterrows()})
        flags["rice_type_by_product"] = keep
        ledger.save_flags(flags)
        st.success("保存しました。")
        st.rerun()

    st.divider()
    ui.section("届出事業者の取引先",
               "JA・米卸・米穀店など、第47条の届出をしている相手。自家生産米をここへ"
               "出荷・販売した分は20精米トンの判定から外れます（Q&A A8）。")
    custs = db.list_customers()
    by_id = {c["id"]: c["name"] for c in custs}
    picked = st.multiselect(
        "届出事業者にあたる取引先", list(by_id), key="ledger_todokede",
        default=[cid for cid in (flags.get("todokede_customers") or []) if cid in by_id],
        format_func=lambda cid: by_id.get(cid, str(cid)),
    )
    if st.button("届出事業者を保存", type="primary", key="ledger_save_td"):
        flags["todokede_customers"] = sorted(int(x) for x in picked)
        ledger.save_flags(flags)
        st.success("保存しました。")
        st.rerun()

    st.divider()
    ui.section("無償譲渡の注文",
               "贈答・サンプルなど代金を受け取っていない分。20精米トンの判定に含めません（Q&A A4）。")
    details = [r for r in ledger.sales_detail(db.list_orders(), start, end, flags) if r["注文ID"]]
    if not details:
        st.caption("この期間の注文はありません。")
        return
    free = set(flags.get("free_orders") or [])
    fdf = pd.DataFrame([{
        "ID": r["注文ID"], "日付": r["日付"], "顧客": r["顧客"], "商品": r["商品"],
        "個数": r["個数"], "精米換算kg": r["精米換算kg"],
        "無償譲渡": r["注文ID"] in free,
    } for r in details])
    fedit = st.data_editor(
        fdf, use_container_width=True, hide_index=True, num_rows="fixed",
        column_config={
            "ID": st.column_config.NumberColumn("ID", disabled=True),
            "日付": st.column_config.DateColumn("日付", format="YYYY/MM/DD", disabled=True),
            "顧客": st.column_config.TextColumn("顧客", disabled=True),
            "商品": st.column_config.TextColumn("商品", disabled=True),
            "個数": st.column_config.NumberColumn("個数", disabled=True),
            "精米換算kg": st.column_config.NumberColumn("精米換算kg", format="%.1f",
                                                   disabled=True),
            "無償譲渡": st.column_config.CheckboxColumn("無償譲渡"),
        },
        key="ledger_free_editor",
    )
    if st.button("無償譲渡の指定を保存", type="primary", key="ledger_save_free"):
        shown = {int(r["ID"]) for _, r in fedit.iterrows()}
        checked = {int(r["ID"]) for _, r in fedit.iterrows() if r["無償譲渡"]}
        # 画面に出ていない期間の指定は消さない（差分で持つ）
        flags["free_orders"] = sorted((free - shown) | checked)
        ledger.save_flags(flags)
        st.success("保存しました。")
        st.rerun()


LEDGER_HELP = """
#### この画面は何をするところ？

お米を年間20精米トン以上売る事業者には、**帳簿を付けて3年間とっておく義務**が
あります（食糧法第48条。付けていない・嘘を書いた・捨てたは20万円以下の過料）。
その帳簿をこの画面で作ります。

**販売した分は入力不要です。** 消費者向けは「注文」の出荷、店舗・請求先への納品は
発行済みの領収書（無ければ確定済みの請求書）から自動で集計されます（在庫画面と同じ数え方）。
入力が要るのは、注文データでは分からない **仕入・収穫・精米・棚卸** の4つだけです。

---

#### ① 最初に1回だけ

**「区分の設定」タブ**
1. 事業者名を確認（ふつうは阿部農園のまま）
2. もち米を売っているなら、その商品を「もち」に変える
3. 卸先が届出事業者（JA・米卸・米穀店など）なら「届出事業者の取引先」に追加

**「買受・在庫の入力」タブ**

4. 年度が始まる前の日付（例：**2026/3/31**）で区分「**在庫（実地棚卸）**」を1件入れる
   → これが**期首在庫**になります。倉庫にあった玄米のkgを入れてください

---

#### ② ふだん、こういうことがあったら記録する

すべて「**買受・在庫の入力**」タブの上のフォームです。

| こういうとき | 区分に選ぶもの | 入れる数量 |
|---|---|---|
| よそから米を**仕入れた** | 買受（仕入） | 仕入れたkg（相手方も書く） |
| 自分の田んぼの米を**倉庫に入れた**（収穫） | 自家生産入庫 | 玄米のkg |
| 玄米を**精米した** | とう精（玄米→精米） | 投入した玄米kg＋できた精米kg |
| **棚卸し**して実際の在庫を数えた | 在庫（実地棚卸） | 数えたkg |
| ロス・自家消費などで**減った** | その他増減 | 減った分＋「マイナス」に✓ |

> **とう精は忘れずに。** 売るのは精米、倉庫にあるのは玄米なので、
> これを入れないと精米の在庫がマイナスになっていきます。

---

#### ③ 年度末（3月31日ごろ）にやること

1. 3/31付で「**在庫（実地棚卸）**」を入れる（うるち玄米・うるち精米…と、
   在庫がある区分ごとに1件ずつ）
2. 「**年度の帳簿**」タブで **帳簿CSV** と **帳簿PDF** の両方を保存
3. **3年間**とっておく（PDFは印刷してファイルに綴じてもOK）

---

#### 表の見かた

- **在庫数量** … 棚卸しをしていればその実数、していなければ計算値が出ます
- **差異** … 実際に数えた数と計算が合わない分。ロスや記録漏れの目安
- **判定対象（精米トン）** … これが**20トン以上なら届出が必要**。
  玄米は0.91倍して精米に換算しています

#### 黄色い注意が出たら

| 出るもの | 意味・直しかた |
|---|---|
| 在庫数量がマイナス | とう精の記録が足りない。玄米→精米の記録を足す |
| 複合商品で精米kgが未入力 | 「注文」画面でその注文の精米kgを入れる |
| 期首在庫が未登録 | ①の手順4をやる |

#### 20トン判定から外せるもの

- **無償譲渡**（贈答・サンプル）… 「区分の設定」タブでその注文に✓
- **自家生産米を届出事業者へ出した分**… 卸先を「届出事業者の取引先」に登録

どちらも判定から自動で除かれます。売上や帳簿の販売数量からは消えません。
"""


def _yamato_invoice_box() -> None:
    """ヤマトのWeb請求書：PCの常駐プログラムが毎月自動で保存する。手で取りに行くこともできる。"""
    state = db.get_setting("yamato_invoice_state") or {}
    saved = sorted((state.get("saved") or {}).values(), key=lambda x: x["date"], reverse=True)
    latest = f'　最新 {saved[0]["date"]}締め ¥{saved[0]["amount"]:,}' if saved else ""
    with st.expander(f"🚚 ヤマトの請求書{latest}"):
        st.caption("毎月2日以降に、PCの常駐プログラムが新しい請求書を取りに行き、"
                   "Googleドライブの「（年）_請求書・領収書」フォルダに保存します（PCが起動しているとき）。")
        if state.get("at"):
            (st.caption if state.get("ok") else st.error)(
                f'前回（{state["at"][:16].replace("T", " ")}）：{state.get("summary", "")}')
        if st.button("今すぐ取りに行く", key="yamato_invoice_now", use_container_width=True):
            _start_agent("yamato_invoice_request", "yamato_invoice_progress", "yamato_invoice_result",
                         "ヤマト請求書の取得")
        if saved:
            st.dataframe([{"締め日": x["date"], "金額（税込）": f'¥{x["amount"]:,}',
                           "ファイル": x.get("file", "")} for x in saved],
                         use_container_width=True, hide_index=True)


def view_ledger() -> None:
    st.caption("食糧法第48条の帳簿です。届出事業者は帳簿を備え、種類別に①買受数量②販売数量③在庫数量を記載して"
               "3年間保存する義務があります。")
    with st.expander("📖 使い方（はじめての方はこちら）"):
        st.markdown(LEDGER_HELP)
    fy, start, end = _ledger_fy_picker()
    tab_sum, tab_entry, tab_class = st.tabs(
        ["年度の帳簿", "買受・在庫の入力", "区分の設定"])
    with tab_sum:
        _ledger_summary(fy, start, end)
    with tab_entry:
        _ledger_entry_form(start, end)
    with tab_class:
        _ledger_classify(start, end)

# ===========================================================================
# 💰 収支（価格くらべ ／ 生産原価 ／ 年間収支 ／ 既定値）
# ===========================================================================
_COSTING_KEYS = ("cst_form", "cst_price", "cst_qty", "cst_yield", "cst_mill",
                 "cst_mat", "cst_ja", "cst_area", "cst_per10a", "cst_genmai")


def _cost_reseed() -> None:
    """既定値を保存したら、入力欄を新しい既定値で引き直す。"""
    for k in _COSTING_KEYS:
        st.session_state.pop(k, None)


def _cost_kpi_row(items) -> None:
    cols = st.columns(len(items))
    for col, (label, value, sub, yen) in zip(cols, items):
        col.markdown(ui.kpi(label, value, sub, yen=yen), unsafe_allow_html=True)


def _costing_price(s: dict) -> None:
    st.caption("30kg いくらで出すか。農協の概算金と同じ土俵（玄米ベース）で"
               "比べます。白米で売るなら精米で目減りするぶんを戻して計算します。")

    c1, c2, c3 = st.columns([2, 3, 2])
    form = c1.segmented_control("納品のかたち", ["白米", "玄米"],
                                default=s["form"], key="cst_form") or s["form"]
    haku = form == "白米"
    price = c2.number_input("提示した価格（30kgあたり・円）", min_value=0.0,
                            value=float(s["price_30kg"]), step=500.0,
                            format="%.0f", key="cst_price")
    qty_t = c3.number_input(f"数量（t・{'白米' if haku else '玄米'}）", min_value=0.0,
                            value=float(s["qty_t"]), step=1.0, format="%.2f",
                            key="cst_qty",
                            help="実際に売り渡す量。必要な玄米は歩留まりから逆算します。")

    with st.expander("歩留まり・コスト・農協の概算金", expanded=False):
        d1, d2 = st.columns(2)
        yld = d1.number_input("精米歩留まり（%）", min_value=50.0, max_value=100.0,
                              value=float(s["yield_pct"]), step=0.5, format="%.1f",
                              key="cst_yield",
                              help="玄米100kgから取れる白米の量。90〜92%が目安。")
        ja = d2.number_input("農協の概算金（玄米60kgあたり・円）", min_value=0.0,
                             value=float(s["ja_per_60kg"]), step=500.0,
                             format="%.0f", key="cst_ja",
                             help="概算金は玄米での価格です。")
        d3, d4 = st.columns(2)
        mill = d3.number_input("精米コスト（円/kg）", min_value=0.0,
                               value=float(s["milling_per_kg"]), step=5.0,
                               format="%.0f", key="cst_mill",
                               help="精米機の電気代・手間賃など。玄米納品なら使いません。")
        mat = d4.number_input("資材・送料（円/30kg 1口）", min_value=0.0,
                              value=float(s["material_per_30kg"]), step=100.0,
                              format="%.0f", key="cst_mat",
                              help="米袋・段ボール・送料・検査料など、30kg 1口ごとの分。")
        st.caption("ここを毎回入れ直すのが面倒なら、『既定値』タブで保存できます。")

    cur = dict(s, form=form, price_30kg=price, qty_t=qty_t, yield_pct=yld,
               ja_per_60kg=ja, milling_per_kg=mill, material_per_30kg=mat)
    r = costing.quote(price, cur)

    st.write("")
    _cost_kpi_row([
        ("農協との差額", f"{r['差額']:+,.0f}", f"{r['差率']:+.1f}%", True),
        ("玄米換算の手取り", f"{r['玄米換算単価']:,.1f}",
         f"農協 {r['農協単価']:,.1f} 円/kg との差 {r['kg差']:+,.1f}", True),
        ("5kgあたり", f"{r['5kg']:,.0f}", f"{form}5kg・提示額 ÷ 6", True),
        ("この取引の単価", f"{r['単価']:,.1f}", f"円/kg（{form}）", True),
    ])

    st.write("")
    ui.section("内訳", f"{form} {r['納品量kg']:,.0f}kg を納品した場合")
    rows = [(f"この取引の売上（{form} {r['納品量kg']:,.0f}kg）", r["売上"])]
    if r["精米コスト"] > 0:
        rows.append((f"精米コスト（{mill:,.0f}円/kg）", -r["精米コスト"]))
    if r["資材送料"] > 0:
        rows.append((f"資材・送料（{mat:,.0f}円 × {r['口数']:,.0f}口）", -r["資材送料"]))
    label = "必要な玄米" if haku else "玄米"
    rows.append((f"農協の概算金（{label} {r['必要玄米kg']:,.0f}kg）", -r["農協収入"]))
    rows.append(("差額", r["差額"]))
    st.dataframe(
        pd.DataFrame([{"項目": n, "金額": f"¥{v:+,.0f}"} for n, v in rows]),
        use_container_width=True, hide_index=True)
    if haku:
        st.caption(f"白米 {r['納品量kg']:,.0f}kg を作るには玄米 {r['必要玄米kg']:,.0f}kg が要ります。"
                   "農協側はその玄米量で比べています。")

    ui.section("早見表", "30kgの提示額ごとに、いまの条件で比べたもの")
    near = round(price / 500) * 500
    tbl = pd.DataFrame([{
        "": "▶" if int(x["30kg提示額"]) == int(near) else "",
        "30kg提示額": f"¥{x['30kg提示額']:,.0f}",
        "5kg換算": f"¥{x['5kg換算']:,.0f}",
        "単価": f"{x['単価']:,.1f}",
        "玄米換算": f"{x['玄米換算']:,.1f}",
        "農協比": f"{x['農協比']:+.0f}%",
        "差/kg": f"{x['差/kg']:+,.1f}",
        f"{qty_t:g}t の差額": f"¥{x['差額']:+,.0f}",
    } for x in costing.quote_table(cur)])
    st.dataframe(tbl, use_container_width=True, hide_index=True, height=560)
    st.caption("単価は納品物1kgあたり、玄米換算はコストを引いた後の玄米1kgあたりの手取りです。")


def _costing_cost(s: dict) -> None:
    st.caption("年間にかかる生産費を入れると、玄米1kgあたりの原価が出ます。"
               "この原価が『年間収支』タブの売上原価になります。")

    ui.section("生産量")
    c1, c2, c3 = st.columns(3)
    area = c1.number_input("作付面積（a）", min_value=0.0, value=float(s["area_a"]),
                           step=10.0, format="%.1f", key="cst_area",
                           help="1反＝10a、1ha＝100a。")
    per10a = c2.number_input("単収（玄米kg / 10a）", min_value=0.0,
                             value=float(s["yield_per_10a"]), step=10.0,
                             format="%.0f", key="cst_per10a",
                             help="1俵＝60kgなので、9俵/反なら540kgです。")
    genmai = c3.number_input("玄米生産量を直接入れる（kg）", min_value=0.0,
                             value=float(s["genmai_kg"]), step=100.0,
                             format="%.0f", key="cst_genmai",
                             help="0 のままなら 面積 × 単収 で計算します。")

    ui.section("年間の生産費", "使わない費目は 0 のままで構いません。行の追加・削除もできます。")
    edited = st.data_editor(
        pd.DataFrame(s["cost_items"]),
        num_rows="dynamic", use_container_width=True, hide_index=True,
        column_config={
            "費目": st.column_config.TextColumn("費目", width="medium"),
            "年額": st.column_config.NumberColumn("年額（円）", format="%d", min_value=0),
        },
        key="cst_items",
    )
    items = []
    for _, r in edited.iterrows():
        name = "" if pd.isna(r["費目"]) else str(r["費目"]).strip()
        if not name:
            continue
        amount = 0.0 if pd.isna(r["年額"]) else float(r["年額"])
        items.append({"費目": name, "年額": amount})

    cur = dict(s, area_a=area, yield_per_10a=per10a, genmai_kg=genmai,
               cost_items=items)
    p = costing.production(cur)

    st.write("")
    src = f"{p['反数']:,.1f}反 × {p['単収']:,.0f}kg" if p["面積由来"] else "直接入力"
    _cost_kpi_row([
        ("年間の生産原価", f"{p['年間原価']:,.0f}", f"{len(items)} 費目", True),
        ("玄米生産量", f"{p['玄米生産量kg']:,.0f} kg", src, False),
        ("玄米1kgあたり原価", f"{p['原価kg']:,.1f}", "この単価で売上原価を出します", True),
        ("60kgあたり原価", f"{p['原価kg'] * 60:,.0f}", "農協の概算金と同じ単位", True),
    ])

    if p["玄米生産量kg"] <= 0:
        st.warning("作付面積と単収（または玄米生産量）を入れると、1kgあたりの原価が出ます。")
    elif p["年間原価"] <= 0:
        st.info("生産費を入れると、1kgあたりの原価が出ます。")
    else:
        ja60 = float(s["ja_per_60kg"])
        gap = ja60 - p["原価kg"] * 60
        st.caption(f"農協の概算金 ¥{ja60:,.0f}/60kg なら、60kgあたり {gap:+,.0f}円 "
                   f"（{'原価を上回る' if gap >= 0 else '原価割れ'}）。")
        paid = [i for i in items if i["年額"] > 0]
        if paid:
            ui.section("費目の内訳")
            df = pd.DataFrame(sorted(paid, key=lambda x: -x["年額"]))
            df["割合"] = df["年額"] / p["年間原価"] * 100
            chart = alt.Chart(df).mark_bar(
                cornerRadiusTopRight=6, cornerRadiusBottomRight=6,
                color=_gold_gradient(horizontal=True)).encode(
                y=alt.Y("費目:N", sort=None,
                        axis=alt.Axis(title=None, labelColor=_AX_LBL,
                                      domainColor=_AX_LINE, tickColor=_AX_LINE)),
                x=alt.X("年額:Q", axis=None),
                tooltip=[alt.Tooltip("費目:N"),
                         alt.Tooltip("年額:Q", format=",.0f"),
                         alt.Tooltip("割合:Q", format=".1f", title="割合%")],
            ).properties(height=max(180, 26 * len(df))).configure_view(stroke=None)
            st.altair_chart(chart, use_container_width=True)

    if st.button("この内容を保存", type="primary", key="cst_save_cost"):
        costing.save(cur)
        _cost_reseed()
        st.success("保存しました。")
        st.rerun()


def _costing_annual(s: dict) -> None:
    cur_fy = ledger.fy_of(today())
    years = list(range(cur_fy + 1, cur_fy - 6, -1))
    fy = st.selectbox("年度", years, index=years.index(cur_fy),
                      format_func=ledger.fy_label, key="cst_fy")
    start, end = ledger.fy_range(fy)
    st.caption(f"{start:%Y/%m/%d} 〜 {end:%Y/%m/%d}　"
               "売上・販売量は在庫・帳簿と同じ数え方の実績（店舗・請求先は領収書・請求書）、"
               "原価は『生産原価』タブの単価から按分した概算です。")

    orders = db.list_orders()
    flags = ledger.load_flags()
    recs = sales.records(orders=orders, flags=flags)
    a = costing.annual(orders, start, end, flags, s, recs)
    p = a["生産"]

    if p["原価kg"] <= 0:
        st.warning("『生産原価』タブで生産量と生産費を入れると、利益まで出ます。"
                   "いまは売上だけ表示しています。")

    _cost_kpi_row([
        ("年度の売上", f"{a['売上']:,.0f}", f"{a['件数']:,} 件", True),
        ("差引利益", f"{a['差引利益']:+,.0f}",
         f"売上の {a['差引利益'] / a['売上'] * 100:+.0f}%" if a["売上"] else "—", True),
        ("玄米1kgあたり原価", f"{p['原価kg']:,.1f}", "生産原価タブより", True),
        ("玄米1kgあたり手取り", f"{a['手取り単価']:,.1f}",
         f"原価との差 {a['手取り単価'] - p['原価kg']:+,.1f}", True),
    ])

    st.write("")
    ui.section("損益（概算）")
    v = a["販売量"]
    rows = [
        (f"売上（{a['件数']:,}件）", a["売上"]),
        (f"売上原価（玄米換算 {v['玄米換算kg']:,.0f}kg × ¥{p['原価kg']:,.1f}）", -a["売上原価"]),
    ]
    if a["精米コスト"] > 0:
        rows.append((f"精米コスト（精米 {v['精米kg']:,.0f}kg）", -a["精米コスト"]))
    if a["資材送料"] > 0:
        rows.append((f"資材・送料（{v['口数']:,.0f}口）", -a["資材送料"]))
    rows.append(("差引利益", a["差引利益"]))
    st.dataframe(
        pd.DataFrame([{"項目": n, "金額": f"¥{x:+,.0f}"} for n, x in rows]),
        use_container_width=True, hide_index=True)

    ui.section("農協に出した場合とのくらべ")
    st.dataframe(pd.DataFrame([
        {"項目": f"売った量（玄米換算 {v['玄米換算kg']:,.0f}kg）を農協に出したら",
         "金額": f"¥{a['農協収入']:,.0f}"},
        {"項目": "直販で得た手取り（売上 − 精米・資材送料）",
         "金額": f"¥{a['売上'] - a['精米コスト'] - a['資材送料']:,.0f}"},
        {"項目": "直販による上乗せ", "金額": f"¥{a['直販上乗せ']:+,.0f}"},
        {"項目": f"参考：年間生産量 {p['玄米生産量kg']:,.0f}kg を全量農協に出したら",
         "金額": f"¥{a['農協全量']:,.0f}"},
    ]), use_container_width=True, hide_index=True)

    if p["玄米生産量kg"] > 0:
        ui.section("生産量と販売量")
        sold = v["玄米換算kg"]
        _cost_kpi_row([
            ("年間の生産量", f"{p['玄米生産量kg']:,.0f} kg", "玄米ベース", False),
            ("売った量", f"{sold:,.0f} kg",
             f"生産量の {sold / p['玄米生産量kg'] * 100:.0f}%", False),
            ("残り（在庫・自家消費など）", f"{a['在庫kg']:,.0f} kg", "玄米ベース", False),
            ("原価をまかなう販売量",
             f"{a['損益分岐kg']:,.0f} kg" if a["損益分岐kg"] else "—",
             "いまの手取り単価で", False),
        ])
        if a["損益分岐kg"] > 0:
            done = min(1.0, sold / a["損益分岐kg"])
            st.progress(done, text=f"損益分岐まで {done * 100:.0f}%")

    mrows = costing.monthly(orders, start, end, recs)
    if mrows:
        ui.section("月別の売上")
        st.altair_chart(_sales_bar_chart(mrows), use_container_width=True)


def _costing_defaults(s: dict) -> None:
    st.caption("よく使う条件をここに保存しておくと、『価格くらべ』タブが"
               "毎回この値で開きます。")
    with st.form("cst_defaults"):
        c1, c2 = st.columns(2)
        form = c1.selectbox("納品のかたち", ["白米", "玄米"],
                            index=0 if s["form"] == "白米" else 1)
        price = c2.number_input("提示した価格（30kgあたり・円）", min_value=0.0,
                                value=float(s["price_30kg"]), step=500.0, format="%.0f")
        c3, c4 = st.columns(2)
        qty = c3.number_input("数量（t）", min_value=0.0, value=float(s["qty_t"]),
                              step=1.0, format="%.2f")
        yld = c4.number_input("精米歩留まり（%）", min_value=50.0, max_value=100.0,
                              value=float(s["yield_pct"]), step=0.5, format="%.1f")
        c5, c6 = st.columns(2)
        mill = c5.number_input("精米コスト（円/kg）", min_value=0.0,
                               value=float(s["milling_per_kg"]), step=5.0, format="%.0f")
        mat = c6.number_input("資材・送料（円/30kg 1口）", min_value=0.0,
                              value=float(s["material_per_30kg"]), step=100.0,
                              format="%.0f")
        ja = st.number_input("農協の概算金（玄米60kgあたり・円）", min_value=0.0,
                             value=float(s["ja_per_60kg"]), step=500.0, format="%.0f",
                             help="概算金は玄米での価格です。60kgあたりで入れてください。")
        if st.form_submit_button("既定値として保存", type="primary"):
            costing.save(dict(s, form=form, price_30kg=price, qty_t=qty,
                              yield_pct=yld, milling_per_kg=mill,
                              material_per_30kg=mat, ja_per_60kg=ja))
            _cost_reseed()
            st.success("保存しました。")
            st.rerun()

    st.divider()
    st.caption("生産量と生産費の既定値は『生産原価』タブで保存します。")
    p = costing.production(s)
    st.dataframe(pd.DataFrame([
        {"項目": "作付面積", "値": f"{s['area_a']:,.1f} a（{s['area_a'] / 10:,.1f}反）"},
        {"項目": "単収", "値": f"{s['yield_per_10a']:,.0f} kg / 10a"},
        {"項目": "年間玄米生産量", "値": f"{p['玄米生産量kg']:,.0f} kg"},
        {"項目": "年間の生産原価", "値": f"¥{p['年間原価']:,.0f}"},
        {"項目": "玄米1kgあたり原価", "値": f"¥{p['原価kg']:,.1f}"},
    ]), use_container_width=True, hide_index=True)


def view_costing() -> None:
    s = costing.load()
    tab_price, tab_cost, tab_year, tab_def = st.tabs(
        ["価格くらべ", "生産原価", "年間収支", "既定値"])
    with tab_price:
        _costing_price(s)
    with tab_cost:
        _costing_cost(s)
    with tab_year:
        _costing_annual(s)
    with tab_def:
        _costing_defaults(s)


# 通知リンク（?tab=billing）から開かれたら請求タブを初期選択
if "nav" not in st.session_state and st.query_params.get("tab") == "billing":
    st.session_state["nav"] = "請求"

if "nav_goto" in st.session_state:
    st.session_state["nav"] = st.session_state.pop("nav_goto")
view = ui.render_nav()
_auto_sync_history()
_agent_progress()
_notice_menu()
ui.page_title(view)          # 画面名はメニューと同じ名前で、全画面そろえて出す
if view == "注文":
    _backup_notice()
    _docs_notice()
    view_orders()
elif view == "顧客":
    view_customers()
elif view == "名刺":
    meishi_ui.render()
elif view == "在庫":
    stock_ui.render()
elif view == "分析":
    view_analytics()
elif view == "見積":
    view_quote()
elif view == "請求":
    tray_area = st.container()      # 表示は一番上、処理は請求画面の後（押しても請求先の選択が消えない）
    view_billing()
    with tray_area:
        _print_tray_box()
elif view == "給与":
    view_payroll()
elif view == "帳簿":
    _yamato_invoice_box()
    view_ledger()
elif view == "収支":
    view_costing()
else:
    view_settings()
