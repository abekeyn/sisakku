# -*- coding: utf-8 -*-
"""ブランド統一のUI基盤（阿部農園／琥珀米）。

世界観：公式サイトのヒーローと同じ「濃紺の夜に、金の光」。
- 背景は濃紺のグラデーション、カードはガラス調、アクセントは琥珀ゴールド
- 見出しは明朝（Shippori Mincho）、絵文字は使わず静かな記号のみ
- ナビは上部タブ、追加・編集はモーダル
"""
from __future__ import annotations

import base64
import html
import json
import os
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from . import config, db, emblem

ROOT = Path(__file__).resolve().parent.parent
# 新しいアプリ（Google側）では、開いたときの幕を cloud/serve.py がページの最初から出している
_VEIL_IN_PAGE = os.environ.get("KOME_VEIL_IN_PAGE") == "1"
# 通知の下の余白。Streamlit側は右下に公式のアイコンが出るので、重ならないように上げる
_NOTICE_BOTTOM = 16 if os.environ.get("K_SERVICE") or _VEIL_IN_PAGE else 56


def _table_rows(data):
    """表の行数。数えられない形（列ごとの辞書など）は None。"""
    data = getattr(data, "data", data)          # Styler は中の DataFrame を数える
    if isinstance(data, list) or hasattr(data, "iloc"):
        return len(data)
    return None


def _fit_tables() -> None:
    """表（st.dataframe / st.data_editor）を、内側でスクロールさせず内容の高さに広げる。

    表は既定で10行ほどの高さになり、中が自分でスクロールする。マウスが表の上にあると、
    ホイールが表に取られて、ページが下へ進まなくなる（表の端まで回して、やっとページに
    引き継がれる）。スマホでは、画面いっぱいの表の上でページをドラッグしても表が動き、
    「下までスクロールできない」状態になる。高さを内容に合わせれば、表の中に隠れる行も
    なく、スクロールは必ずページに届く。高さを指定している呼び出しも、行数が少なければ
    （80行まで）同じように広げる。

    行数が分かる表は、高さをpxの数字で渡して**表示の前に場所を確保する**。"content" だと、表の
    部品が読み込まれるまで高さ0で、あとから数百px伸びる。そのときページの長さの計算が追いつかず、
    スクロールバーは下まで行っているのに、下が切れて進めないことがあった。
    行を足せる表（num_rows="dynamic" など）は、足した行の分だけ伸びる必要があるので "content" のまま。
    """
    for name in ("dataframe", "data_editor"):
        cur = getattr(st, name)
        # すでに包んであれば中身を取り出して包み直す（クラウドは更新後もプロセスが生き続けるので、
        # 「包み済みなら何もしない」だと、直した内容が再起動まで効かない）
        orig = (getattr(cur, "__kwdefaults__", None) or {}).get("__orig", cur)

        def wrapper(*args, __orig=orig, **kw):
            h = kw.get("height")
            data = args[0] if args else kw.get("data")
            rows = _table_rows(data)
            if h is None or h == "content" or (isinstance(h, (int, float)) and (rows or 0) <= 80):
                if rows and kw.get("num_rows", "fixed") == "fixed" and not kw.get("row_height"):
                    kw["height"] = (rows + 1) * 35 + 3     # 見出し＋行（1行35px）＋枠線
                else:
                    kw["height"] = "content"
            return __orig(*args, **kw)

        setattr(st, name, wrapper)


_fit_tables()

# ブランドカラー
NAVY = "#17184B"        # 鉄紺（日本の伝統色・背景）
NAVY_DEEP = "#101138"
GOLD = "#C9A24B"        # 琥珀ゴールド
GOLD_DARK = "#A9842F"
GOLD_LIGHT = "#E9D18C"
TXT = "#F2EDE0"         # 生成り（本文）
TXT_SOFT = "rgba(242,237,224,.80)"
GLASS = "rgba(255,255,255,.07)"
LINE = "rgba(201,162,75,.32)"

# チャネル表示
CHANNELS = {
    "base":    {"label": "BASE",    "color": "#1f7a5a"},
    "line":    {"label": "LINE",    "color": "#06985f"},
    "komeful": {"label": "コメフル", "color": GOLD_DARK},
    "manual":  {"label": "手入力",   "color": "#5a5e7a"},
    "import":  {"label": "取込",     "color": "#5a5e7a"},
}

# 注文ステータス（ダーク背景向けの配色）
STATUS_LABELS = {
    "pending_mill": ("精米待ち", "#F5D08C", "rgba(201,162,75,.22)"),
    "pending_ship": ("発送待ち", "#9DC4FF", "rgba(80,130,230,.22)"),
    "milled":       ("精米済み", "#8FE3C0", "rgba(30,160,110,.22)"),
    "shipped":      ("出荷済み", "#C5C9D6", "rgba(255,255,255,.12)"),
}


@lru_cache(maxsize=4)
def _logo_b64(filename: str) -> str:
    """画像をbase64で返す。画面は操作のたびに描き直され、そのたびに画像も送られるので、
    表示に必要な大きさまで縮めてから使う（元のファイルは変えない）。"""
    p = ROOT / filename
    if not p.exists():
        return ""
    data = p.read_bytes()
    try:
        from PIL import Image
        im = Image.open(BytesIO(data))
        if im.height > 320 and filename != "app_icon.png" and filename != "icon.png":
            im.thumbnail((10000, 320), Image.LANCZOS)       # 表示は最大104px（3倍の画面まで鮮明）
        elif im.mode == "RGB":
            im = im.quantize(colors=128, dither=Image.Dither.NONE)   # 単色のアイコンは色数を絞る
        else:
            return base64.b64encode(data).decode()
        buf = BytesIO()
        im.save(buf, "PNG", optimize=True)
        if buf.tell() < len(data):
            data = buf.getvalue()
    except Exception:  # noqa: BLE001  縮められなければ元のまま送る
        pass
    return base64.b64encode(data).decode()


@lru_cache(maxsize=1)
def _page_icon():
    p = ROOT / "icon.png"
    if not p.exists():
        return "🌾"
    try:
        from PIL import Image
        return Image.open(p)
    except Exception:  # noqa: BLE001
        return "🌾"


def inject_css() -> None:
    st.markdown(
        f"""
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Shippori+Mincho:wght@500;700&family=Noto+Sans+JP:wght@400;500;700&display=swap');

        :root {{
            --navy:{NAVY}; --gold:{GOLD}; --gold-l:{GOLD_LIGHT}; --gold-d:{GOLD_DARK};
            --txt:{TXT}; --glass:{GLASS}; --line:{LINE};
        }}

        /* ===== 夜の背景（上部にほのかな金のかがやき） ===== */
        .stApp {{
            background:
              radial-gradient(900px 420px at 50% 0%, rgba(201,162,75,.10), transparent 70%),
              radial-gradient(1100px 760px at 50% -10%, #20215E 0%, {NAVY} 52%, {NAVY_DEEP} 100%) !important;
            background-attachment: fixed !important;
        }}
        header[data-testid="stHeader"] {{ background: transparent !important; }}
        /* Streamlitの操作系チップ（Running/Stop・Deploy・上部の虹バー・メニュー）は
           利用者には不要なので隠す。stStatusWidgetはDOMに残すので :has() 判定は効く。 */
        [data-testid="stToolbarActions"], [data-testid="stMainMenu"],
        [data-testid="stStatusWidget"], [data-testid="stStatusWidgetContainer"],
        [data-testid="stDecoration"], [data-testid="stAppDeployButton"],
        #MainMenu {{ visibility: hidden !important; opacity: 0 !important;
                     pointer-events: none !important; }}
        /* 読み込み中に出るスケルトン（薄い箱）は世界観に合わないので隠す。
           再実行時に中身がうっすら箱状に見えるのを防ぐ。 */
        [data-testid="stSkeleton"] {{ display: none !important; }}
        html, body, [class*="css"] {{
            font-family: 'Noto Sans JP', sans-serif;
            color: var(--txt);
        }}

        /* ===== 左の縦メニュー（折りたたみ可） ===== */
        section[data-testid="stSidebar"] {{
            background: {NAVY_DEEP} !important;
            border-right: 1px solid rgba(201,162,75,.25);
        }}
        section[data-testid="stSidebar"][aria-expanded="true"] {{
            width:200px !important; min-width:200px !important; max-width:200px !important;
        }}
        /* 開く・閉じるボタンはいつでも見えるようにする */
        [data-testid="stSidebarCollapseButton"] {{ visibility:visible !important; }}
        [data-testid="stSidebarCollapseButton"] button, [data-testid="stExpandSidebarButton"] {{
            border:1px solid rgba(201,162,75,.5) !important; border-radius:0 !important;
            color: var(--gold-l) !important;
        }}
        [data-testid="stSidebarCollapseButton"] button *, [data-testid="stExpandSidebarButton"] * {{
            color: var(--gold-l) !important;
        }}

        .block-container, [data-testid="stMainBlockContainer"] {{
            padding-top: 2.6rem !important;
            /* 一番下に余白を確保する。左下の通知欄や右下のクラウドのボタンに隠れる分、
               画面の下端が少し切れる分があっても、最後の部品まで上へ送れるようにする */
            padding-bottom: 14rem !important;
            max-width: 1400px;
        }}

        h1, h2, h3, h4 {{
            font-family: 'Noto Sans JP', sans-serif !important;
            font-weight: 700 !important;
            color: var(--txt) !important;
            letter-spacing: .01em;
        }}
        p, li, label, .stMarkdown {{ color: var(--txt); }}
        [data-testid="stCaptionContainer"], .stCaption, small {{
            color: {TXT_SOFT} !important;
        }}
        [data-testid="stCaptionContainer"] p, .stCaption p {{ font-size: .9rem !important; line-height: 1.55; }}
        /* 入力欄の見出し（ラベル）をはっきり */
        [data-testid="stWidgetLabel"] p, label p {{ font-size: .95rem !important; font-weight: 600; }}

        /* 漂う金の光（控えめ） */
        .app-motes {{
            position: fixed; inset: 0; z-index: 0; overflow: hidden; pointer-events: none;
            display: none;
        }}
        .app-motes .mote {{
            position: absolute; border-radius: 50%;
            background: radial-gradient(circle, rgba(233,209,140,.8) 0%, rgba(201,162,75,.35) 40%, rgba(201,162,75,0) 70%);
            box-shadow: 0 0 6px 1px rgba(201,162,75,.25);
            opacity: 0;
            animation-name: moteDrift; animation-iteration-count: infinite;
            animation-timing-function: ease-in-out;
        }}
        @keyframes moteDrift {{
            0%   {{ transform: translate(0,0) scale(.7);      opacity: 0; }}
            20%  {{ opacity: .55; }}
            50%  {{ transform: translate(12px,-24px) scale(1.05); opacity: .4; }}
            80%  {{ opacity: .5; }}
            100% {{ transform: translate(-8px,-48px) scale(.7);  opacity: 0; }}
        }}
        .block-container > div {{ position: relative; z-index: 2; }}

        /* ===== ブランドヘッダー ===== */
        .brand-bar {{
            display:flex; align-items:center; justify-content:center; gap:1rem;
            padding: 0 0 .3rem;
        }}
        .brand-bar img {{
            height: clamp(52px, 12vw, 80px);
            filter: brightness(0) invert(1) drop-shadow(0 0 10px rgba(201,162,75,.35));
            opacity:.95;
        }}
        .brand-bar .t {{
            font-family:'Shippori Mincho',serif; color:var(--txt);
            font-weight:700; font-size: clamp(1.05rem, 4.8vw, 2rem); letter-spacing:.08em;
            white-space:nowrap; text-shadow: 0 1px 14px rgba(0,0,0,.4);
        }}

        /* ===== 画面名（各画面の一番上） ===== */
        .page-title {{
            position:relative; margin:.5rem 0 .9rem; padding:0 0 .45rem;
            font-family:'Shippori Mincho',serif; font-weight:700; color:var(--txt);
            font-size: clamp(1.55rem, 6vw, 2.2rem); letter-spacing:.18em; line-height:1.25;
            border-bottom:1px solid rgba(201,162,75,.35);
        }}
        .page-title::after {{
            content:""; position:absolute; left:0; bottom:-2px; width:3.4rem; height:3px;
            background:var(--gold);
        }}

        /* ===== ナビ（上部タブ） ===== */
        [data-testid="stButtonGroup"] {{ display:flex; justify-content:center; gap:6px; }}
        [data-testid="stButtonGroup"] button {{
            font-weight:700; border-radius:0 !important; padding:.42rem 1.15rem;
            background: rgba(255,255,255,.04) !important;
            border: 1px solid rgba(201,162,75,.35) !important;
            color: var(--txt) !important;
            letter-spacing:.08em;
        }}
        [data-testid="stButtonGroup"] button[kind="segmented_controlActive"],
        [data-testid="stButtonGroup"] button[kind="pillsActive"],
        [data-testid="stButtonGroup"] button[aria-checked="true"],
        [data-testid="stButtonGroup"] button[aria-pressed="true"] {{
            background: linear-gradient(180deg, var(--gold), var(--gold-d)) !important;
            color: {NAVY} !important; border-color: transparent !important;
            box-shadow: 0 4px 16px rgba(201,162,75,.3);
        }}

        /* ===== 請求先の選択：同じ幅のマス目にそろえ、並び順（A→Z）を目で追えるようにする ===== */
        [data-testid="stButtonGroup"] label {{ white-space:nowrap; }}
        .st-key-bill_client [data-testid="stElementContainer"],
        .st-key-bill_client[data-testid="stElementContainer"],
        .st-key-bill_client [data-testid="stButtonGroup"] {{ width:100% !important; }}
        .st-key-bill_client [data-testid="stButtonGroup"] {{ display:block; }}
        .st-key-bill_client [data-testid="stButtonGroup"] [role="radiogroup"],
        .st-key-bill_client [data-testid="stButtonGroup"] [role="group"] {{
            display:grid !important; width:100% !important; max-width:100% !important;
            grid-template-columns:repeat(auto-fill, minmax(min(13rem, 46%), 1fr)); gap:6px;
        }}
        .st-key-bill_client [data-testid="stButtonGroup"] button {{
            width:100%; justify-content:flex-start; min-height:2.7rem; margin:0; padding:.35rem .8rem;
            letter-spacing:.02em; text-align:left;
        }}
        .st-key-bill_client [data-testid="stButtonGroup"] button p {{ white-space:normal; line-height:1.35; }}

        /* ===== 注文：いまの量と、検索・取込のボタン ===== */
        @media (max-width: 640px) {{
            .st-key-ordsum [data-testid="stHorizontalBlock"] {{ flex-wrap:nowrap; gap:.5rem; }}
            .st-key-ordsum [data-testid="stColumn"] {{ min-width:0 !important; flex:1 1 0 !important; }}
            .st-key-ordsum [data-testid="stMetric"] {{ padding:.6rem .6rem; }}
            .st-key-ordbar [data-testid="stHorizontalBlock"] {{ flex-wrap:wrap; gap:.5rem; }}
            .st-key-ordbar [data-testid="stColumn"] {{ min-width:calc(50% - .25rem) !important; flex:1 1 calc(50% - .25rem) !important; }}
            .st-key-ordbar [data-testid="stColumn"]:first-child {{ flex-basis:100% !important; }}
        }}

        /* ===== 段階の切り替え（注文） ===== */
        .st-key-stepbar [data-testid="stElementContainer"],
        .st-key-stepbar [data-testid="stButtonGroup"],
        .st-key-stepbar [data-testid="stButtonGroup"] > div {{ width: 100% !important; }}
        .st-key-stepbar [data-testid="stButtonGroup"] {{ justify-content: stretch; gap: 8px; }}
        .st-key-stepbar [data-testid="stButtonGroup"] > div {{ display: flex; gap: 8px; max-width: 100% !important; }}
        .st-key-stepbar [data-testid="stButtonGroup"] button {{
            flex: 1 1 0; border-radius:0 !important; min-height: 3.1rem;
            font-size: 1.02rem; letter-spacing: .02em; padding: .5rem .4rem;
            white-space: nowrap; overflow: visible; text-overflow: clip;
        }}
        .st-key-stepbar [data-testid="stButtonGroup"] button p {{ white-space: nowrap; overflow: visible; }}
        @media (max-width: 640px) {{
            .st-key-stepbar [data-testid="stButtonGroup"] button {{ font-size: .8rem; padding: .4rem .1rem; }}
            .st-key-stepbar [data-testid="stButtonGroup"],
            .st-key-stepbar [data-testid="stButtonGroup"] > div {{ gap: 5px; }}
        }}

        /* ===== ボタン ===== */
        .stButton > button, .stDownloadButton > button, .stLinkButton > a {{
            border-radius:0;
            border: 1px solid rgba(201,162,75,.5);
            background: rgba(255,255,255,.04);
            color: var(--txt);
            font-weight: 700; padding: .55rem 1rem; transition: all .15s ease;
            min-height: 2.8rem; font-size: 1rem;
        }}
        .stButton > button:hover, .stDownloadButton > button:hover, .stLinkButton > a:hover {{
            background: rgba(201,162,75,.18); border-color: var(--gold-l); color:#fff;
        }}
        .stButton > button[kind="primary"], .stDownloadButton > button[kind="primary"] {{
            background: linear-gradient(180deg, var(--gold), var(--gold-d)) !important;
            color: {NAVY} !important; border:none !important;
            box-shadow: 0 6px 20px rgba(201,162,75,.25);
        }}
        .stButton > button[kind="primary"]:hover {{ filter: brightness(1.07); }}
        .stButton > button:disabled, .stDownloadButton > button:disabled {{
            opacity:.35;
        }}

        /* ===== メトリクス（ガラスカード） ===== */
        [data-testid="stMetric"] {{
            background: var(--glass);
            border: 1px solid rgba(201,162,75,.25);
            border-left: 4px solid var(--gold);
            border-radius:0;
            padding: 12px 14px;
            box-shadow: 0 2px 12px rgba(0,0,0,.25);
        }}
        [data-testid="stMetricValue"] {{
            color:#F8F3E6 !important; font-weight:700;
            font-family:'Noto Sans JP',sans-serif; font-size:1.9rem !important;
        }}
        [data-testid="stMetricLabel"] p {{ color: {TXT_SOFT} !important; font-size:.95rem !important; }}

        /* ===== ステップ見出し ===== */
        .step-head {{ display:flex; align-items:center; gap:.65rem; margin: 1.0rem 0 .1rem; }}
        .step-no {{
            flex:0 0 auto; width:30px; height:30px; border-radius:50%;
            border:1px solid var(--gold); color: var(--gold-l);
            background: rgba(201,162,75,.1);
            display:flex; align-items:center; justify-content:center;
            font-weight:700; font-family:'Noto Sans JP',sans-serif; font-size:1.05rem;
        }}
        .step-done .step-no {{
            background: linear-gradient(180deg, var(--gold), var(--gold-d));
            color: {NAVY}; border-color: transparent;
            box-shadow: 0 2px 10px rgba(201,162,75,.35);
        }}
        .step-title {{
            font-family:'Noto Sans JP',sans-serif; font-weight:700;
            color:var(--txt); font-size:1.3rem; word-break:keep-all;
            letter-spacing:.02em;
        }}
        .step-sub {{ color:{TXT_SOFT}; font-size:.92rem; margin:.1rem 0 .7rem 2.5rem; }}
        hr.step-rule {{
            border:0; border-top:1px dashed rgba(201,162,75,.28); margin:1.3rem 0 .1rem;
        }}

        /* ===== セクション見出し（金のひし形） ===== */
        .sec-title {{
            display:flex; align-items:center; gap:.55rem;
            font-family:'Noto Sans JP',sans-serif; font-weight:700;
            color:var(--txt); font-size:1.25rem; margin:.7rem 0 .2rem;
            word-break:keep-all; line-height:1.3;
        }}
        .sec-title::before {{
            content:""; width:10px; height:10px; flex:0 0 auto;
            background:linear-gradient(135deg,var(--gold),var(--gold-l));
            transform:rotate(45deg); border-radius:2px;
            box-shadow: 0 0 8px rgba(201,162,75,.4);
        }}
        .sec-sub {{ color:{TXT_SOFT}; font-size:.92rem; margin:-.05rem 0 .6rem 1.55rem; }}

        /* ===== カード ===== */
        .o-card {{
            background: var(--glass);
            border: 1px solid rgba(201,162,75,.22);
            border-radius:0; padding: 10px 14px; margin-bottom: 8px;
            box-shadow: 0 2px 10px rgba(0,0,0,.22);
        }}
        .o-name {{ font-weight:700; color:#F8F3E6; font-size:1.12rem; }}
        .o-line {{ color: var(--txt); font-size:1rem; margin-top:2px; }}
        .o-meta {{ color: {TXT_SOFT}; font-size:.9rem; margin-top:2px; }}
        .o-when {{
            display:inline-block; margin-top:4px;
            color:#17184B; background: var(--gold);
            font-weight:700; font-size:.88rem;
            padding:2px 10px; border-radius:0;
        }}

        /* ===== KPIカード（ダッシュボード） ===== */
        .kpi {{
            background: linear-gradient(160deg, rgba(201,162,75,.10), rgba(34,35,92,.55));
            border: 1px solid rgba(201,162,75,.28);
            border-radius:0; padding: 14px 18px; height: 100%;
            box-shadow: 0 4px 18px rgba(0,0,0,.25);
        }}
        .kpi-lbl {{ color: {TXT_SOFT}; font-size:.9rem; letter-spacing:.02em; }}
        .kpi-val {{
            color:#F8F3E6; font-weight:800; font-size:1.7rem;
            line-height:1.2; margin-top:4px;
            font-variant-numeric: tabular-nums;
        }}
        .kpi-val .yen {{ color: var(--gold); font-size:1.05rem; font-weight:700;
                         margin-right:2px; }}
        .kpi-sub {{ color: {TXT_SOFT}; font-size:.86rem; margin-top:4px; }}
        .kpi-sub .up {{ color:#5BC08A; font-weight:700; }}
        .kpi-sub .down {{ color:#E07A7A; font-weight:700; }}
        /* ===== 操作の通知：画面の右下に、1件1行で小さく出す（ページの流れの外なので本文は動かない） =====
           keyを付けたコンテナ自身（stVerticalBlock）に .st-key-agent_prog が付く */
        .st-key-agent_prog {{
            position:fixed !important; right:16px; bottom:{_NOTICE_BOTTOM}px; z-index:1000;
            width:min(340px, calc(100vw - 24px)) !important; max-height:38vh; overflow-y:auto;
            background:#101138; border:1px solid rgba(201,162,75,.35);
            border-radius:0; padding:4px 0; box-shadow:0 6px 22px rgba(0,0,0,.4);
            gap:0 !important;
        }}
        .st-key-agent_prog:not(:has([data-testid="stElementContainer"])) {{
            display:none !important;
        }}
        .notice {{
            position:relative; padding:7px 12px 7px 34px; font-size:.86rem; line-height:1.45;
            color:{TXT_SOFT}; overflow-wrap:anywhere;
        }}
        .notice b {{ color:#F8F3E6; font-weight:700; margin-right:.5em; }}
        .notice.ok .m {{      /* 完了の知らせは長くても2行まで（全文は「最近の通知」で読める） */
            display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden;
        }}
        .notice .i {{ position:absolute; left:11px; top:7px; font-weight:800; }}
        .notice.ok .i {{ color:#5BC08A; }}
        .notice.ng, .notice.warn {{ color:#F2EDE0; }}
        .notice.ng .i {{ color:#FF9A8F; }}
        .notice.warn .i {{ color:#E9D18C; }}
        .notice.ng {{ box-shadow:inset 3px 0 0 #E5675A; }}
        .notice.warn {{ box-shadow:inset 3px 0 0 #C9A24B; }}
        .notice.run .i {{
            width:13px; height:13px; top:11px; border-radius:50%; box-sizing:border-box;
            border:2px solid rgba(201,162,75,.3); border-top-color:#E9D18C;
            animation:noticeTurn .9s linear infinite;
        }}
        @keyframes noticeTurn {{ to {{ transform:rotate(360deg); }} }}
        .notice .bar {{ display:block; height:2px; margin-top:6px; background:rgba(201,162,75,.2); }}
        .notice .bar > span {{ display:block; height:100%; background:#E9D18C; transition:width .5s ease; }}
        /* ✕ は通知の右端に小さく。スマホでも次の行へ落とさない */
        .st-key-agent_prog [data-testid="stHorizontalBlock"] {{ flex-wrap:nowrap !important; gap:0 !important; align-items:flex-start; }}
        .st-key-agent_prog [data-testid="stColumn"]:first-child {{ flex:1 1 auto !important; width:auto !important; min-width:0 !important; }}
        .st-key-agent_prog [data-testid="stColumn"]:last-child {{ flex:0 0 40px !important; width:40px !important; min-width:40px !important; }}
        .stApp .st-key-agent_prog .stButton button[kind] {{
            min-height:0 !important; height:34px; width:40px; padding:0 !important; border:none !important;
            background:transparent !important; box-shadow:none !important; color:{TXT_SOFT} !important;
        }}
        .stApp .st-key-agent_prog .stButton button[kind]:hover {{ color:#F8F3E6 !important; }}
        .stApp .st-key-agent_prog .st-key-notif_clear_all button[kind] {{ width:100%; font-size:.82rem; }}
        .st-key-agent_prog [data-testid="stExpander"], .st-key-agent_prog [data-testid="stExpander"] details {{
            border:none !important; background:transparent !important; box-shadow:none !important;
        }}
        .st-key-agent_prog [data-testid="stExpander"] summary {{
            padding:0 0 6px 34px !important; min-height:0 !important; font-size:.78rem !important; color:{TXT_SOFT} !important;
        }}
        .st-key-agent_prog [data-testid="stExpander"] summary p {{ font-size:.78rem !important; }}
        @media (max-width: 768px) {{
            .st-key-agent_prog {{ right:12px; bottom:calc(12px + env(safe-area-inset-bottom)); max-height:30vh; }}
        }}

        /* ===== チップ・バッジ ===== */
        .chip {{
            display:inline-block; font-size:.8rem; font-weight:700;
            padding:2px 10px; border-radius:0; vertical-align:middle;
            white-space:nowrap;
        }}
        .ch-badge {{
            display:inline-block; color:#fff; font-size:.78rem; font-weight:700;
            padding:2px 9px; border-radius:0; vertical-align:middle;
            opacity:.92;
        }}

        /* ===== 精米キュー行 ===== */
        .mill-row {{
            display:flex; align-items:center; justify-content:space-between;
            background: var(--glass);
            border:1px solid rgba(201,162,75,.22); border-radius:0;
            padding:8px 12px; margin-bottom:6px;
            color: var(--txt);
        }}
        .mill-big {{
            font-family:'Noto Sans JP',sans-serif; font-weight:700;
            color:#F8F3E6; font-size:1.12rem;
        }}

        hr.brand-rule {{
            height:1px; width:74px; margin:14px auto 6px; border:0;
            background:linear-gradient(90deg, transparent, var(--gold-l), transparent);
        }}

        /* ===== 入力・フォーム類の細部 ===== */
        [data-testid="stForm"] {{ border:1px solid rgba(201,162,75,.2); border-radius:0; }}
        [data-testid="stExpander"] details {{
            border:1px solid rgba(201,162,75,.25) !important; border-radius:0;
            background: rgba(255,255,255,.03);
        }}
        a {{ color: var(--gold-l) !important; }}

        /* 入力中の英語ヒント(Press Enter to apply等)は世界観に合わないため非表示 */
        [data-testid="InputInstructions"] {{ display:none !important; }}

        /* ダイアログ */
        [data-testid="stDialog"] h2 {{ font-size:1.15rem; }}

        /* スマホ最適化 */
        @media (max-width: 640px) {{
            /* スマホは通知欄が画面の下半分近くを覆うことがあるので、下の余白を大きめに取る */
            .block-container {{ padding: 2.7rem .6rem 45vh !important; }}
            .stButton > button, .stDownloadButton > button {{ width:100%; padding:.68rem; font-size:.95rem; }}
            [data-testid="stMetricValue"] {{ font-size:1.45rem; }}
            [data-testid="stMetricLabel"] p {{ font-size:.76rem; }}
            .step-title {{ font-size:1.06rem; }}
            .sec-title {{ font-size:1.02rem; }}
            [data-testid="stButtonGroup"] button {{ padding:.38rem .8rem; font-size:.86rem; }}
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


# ===========================================================================
# PWA（ホーム画面に追加でアプリのように使う）
# ---------------------------------------------------------------------------
# Streamlit Community Cloud は配信HTMLの <head> を差し替えられず、ルート直下に
# manifest.json / service-worker.js も置けない。そこで「同一オリジンの極小
# コンポーネントiframe」からJSで window.parent.document.head に必要なタグ
# （manifest〔data URI〕・apple-touch-icon・各metaカラー）を流し込む。
# st.markdown / st.html の本文HTMLはサニタイズで <link rel=manifest> や
# onerror が落ちることがあるため、確実に実行できるコンポーネント経由にした。
# Service Worker（オフライン/プッシュ）は現ホスティングでは不可（DEPLOY.md参照）。
# ===========================================================================
PWA_NAME = "阿部農園基幹システム"
PWA_SHORT = "阿部農園"


@lru_cache(maxsize=1)
def _pwa_config() -> str:
    """注入用の設定（アイコン・manifest雛形・metaタグ）をJSON文字列で返す。

    start_url / scope は配信先URLが起動時まで不明なので、ここでは入れず
    クライアント側JSで実ページの絶対URLから補う（Android Chromeの
    インストール要件＝同一オリジンのstart_urlを満たすため）。
    """
    # 濃紺背景に白ロゴの専用アイコン（app_icon.png）。無ければicon.pngに退避。
    icon = _logo_b64("app_icon.png") or _logo_b64("icon.png")
    if not icon:
        return ""
    icon_uri = f"data:image/png;base64,{icon}"
    cfg = {
        "icon": icon_uri,
        "manifest": {
            "name": PWA_NAME,
            "short_name": PWA_SHORT,
            "display": "standalone",
            "orientation": "portrait",
            # 起動時スプラッシュの背景色。アイコン画像の紺(#17184B)と完全に
            # 揃え、ロゴ周りの四角い色ムラを消して「紺に白ロゴが浮かぶ」絵にする。
            "background_color": NAVY,
            "theme_color": NAVY,
            # 横長ロゴ（郡山/福島の文字が端にある）が円形マスクで切れないよう
            # maskableは付けず "any" のみにする。
            "icons": [
                # src はブラウザ側で cfg.icon を入れる（同じ画像を何度も送らない）
                {"src": "", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            ],
        },
        "meta": [
            ["apple-mobile-web-app-capable", "yes"],
            ["mobile-web-app-capable", "yes"],
            ["apple-mobile-web-app-status-bar-style", "black-translucent"],
            ["apple-mobile-web-app-title", PWA_SHORT],
            ["application-name", PWA_SHORT],
            ["theme-color", NAVY],
        ],
    }
    return json.dumps(cfg, ensure_ascii=False)


def _inject_pwa() -> None:
    """ホーム画面追加用のmeta/manifest/アイコンを親ドキュメントの<head>へ注入。"""
    cfg = _pwa_config()
    if not cfg:
        return
    components.html(
        """
        <script>
        (function () {
          try {
            // Streamlit Community Cloud では本体アプリ自体が入れ子iframe
            // （title="streamlitApp"）の中で動く。Chromeがmanifestを読むのは
            // 最上位のページなので、同一オリジンで辿れる限り上位へ登る。
            var win = window;
            while (win.parent && win.parent !== win) {
              try { void win.parent.document; win = win.parent; }
              catch (e) { break; }  // クロスオリジンで上がれなくなったら止める
            }
            var doc = win.document || document;
            var loc = win.location || window.location;
            var head = doc.head || doc.getElementsByTagName('head')[0];
            if (!head || head.querySelector('[data-pwa="1"]')) return;
            var cfg = __CFG__;
            // Streamlit が標準で持つ manifest / アイコン / テーマ色を撤去する。
            // manifest は仕様上「最初の1枚」だけが採用されるため、Streamlit製を
            // 残すとアプリ名が "streamlit"・アイコンも純正のままになる。
            var kill = 'link[rel="manifest"],link[rel~="icon"],' +
                       'link[rel="apple-touch-icon"],' +
                       'link[rel="apple-touch-icon-precomposed"],' +
                       'link[rel="shortcut icon"],meta[name="theme-color"],' +
                       'meta[name="apple-mobile-web-app-title"],' +
                       'meta[name="apple-mobile-web-app-capable"],' +
                       'meta[name="mobile-web-app-capable"],' +
                       'meta[name="application-name"]';
            var old = doc.querySelectorAll(kill);
            for (var i = 0; i < old.length; i++) {
              if (!old[i].hasAttribute('data-pwa')) {
                old[i].parentNode.removeChild(old[i]);
              }
            }
            function add(tag, attrs) {
              var el = doc.createElement(tag);
              for (var k in attrs) {
                if (attrs.hasOwnProperty(k)) el.setAttribute(k, attrs[k]);
              }
              el.setAttribute('data-pwa', '1');
              head.appendChild(el);
            }
            // manifestは親オリジンのblobとして配信し、start_url/scopeは
            // 実ページの絶対URLにする（data:URIだと相対解決が壊れるため）。
            var m = cfg.manifest;
            m.icons.forEach(function (i) { i.src = cfg.icon; });
            var base = loc.origin + loc.pathname;
            // 埋め込み表示（右下のStreamlitのアイコンが出ない表示）で追加したら、次もその表示で開く
            m.start_url = base + (/[?&]embed=true(&|$)/.test(loc.search || '') ? '?embed=true' : '');
            m.scope = base;
            var href;
            try {
              var BlobC = win.Blob || Blob;
              var URLC = win.URL || URL;
              var blob = new BlobC([JSON.stringify(m)],
                                   {type: 'application/manifest+json'});
              href = URLC.createObjectURL(blob);
            } catch (e2) {
              // blob不可の環境ではdata:URIにフォールバック
              href = 'data:application/manifest+json;charset=utf-8,' +
                     encodeURIComponent(JSON.stringify(m));
            }
            add('link', {rel: 'manifest', href: href});
            add('link', {rel: 'apple-touch-icon', href: cfg.icon});
            add('link', {rel: 'icon', type: 'image/png', href: cfg.icon});
            cfg.meta.forEach(function (p) {
              add('meta', {name: p[0], content: p[1]});
            });
          } catch (e) { /* クロスオリジン等で失敗しても本体には影響させない */ }
        })();
        </script>
        """.replace("__CFG__", cfg),
        height=0,
        width=0,
    )


def render_header() -> None:
    """ブランドヘッダー＋背景の光（控えめな粒）。"""
    motes = []
    # (left%, top%, サイズpx, 漂う周期s, 開始ずらしs)。周期を短くすると速く動く。
    spots = [
        (10, 22, 4, 20, 0), (24, 70, 3, 24, 5), (40, 14, 5, 21, 2),
        (58, 80, 4, 25, 7), (74, 30, 3, 23, 3), (88, 64, 5, 26, 1),
        (6, 56, 3, 23, 8), (93, 12, 4, 22, 4),
    ]
    for left, top, size, dur, delay in spots:
        motes.append(
            f'<span class="mote" style="left:{left}%;top:{top}%;'
            f'width:{size}px;height:{size}px;'
            f'animation-duration:{dur}s;animation-delay:-{delay}s"></span>'
        )
    logo = _logo_b64("阿部農園ロゴ.png")
    img = f'<img src="data:image/png;base64,{logo}" alt=""/>' if logo else ""
    st.markdown(
        f'<div class="app-motes">{"".join(motes)}</div>'
        f'<div class="brand-bar">{img}<span class="t">阿部農園基幹システム</span></div>',
        unsafe_allow_html=True,
    )


def _login_motes() -> str:
    """ログイン画面の左に漂う、蛍のような光の粒。"""
    motes = []
    # (left%, top%, サイズpx, 漂う周期s, 開始ずらしs)。小さめ・多めで蛍らしく散らす（下で大きさは1.5倍、周期とずらしは0.6倍にする）
    spots = [
        (6, 16, 5, 16, 0), (13, 64, 4, 20, 4), (19, 36, 6, 18, 2),
        (26, 84, 5, 22, 7), (33, 12, 4, 17, 1), (39, 52, 6, 21, 5),
        (45, 28, 5, 19, 3), (52, 72, 4, 23, 8), (58, 10, 5, 18, 2),
        (63, 44, 6, 20, 6), (69, 80, 4, 22, 1), (74, 22, 5, 17, 9),
        (80, 58, 6, 21, 3), (85, 14, 4, 19, 5), (90, 40, 5, 23, 0),
        (94, 70, 4, 18, 7), (10, 88, 5, 22, 2), (30, 68, 4, 20, 9),
        (48, 90, 5, 19, 4), (66, 64, 4, 21, 6), (78, 86, 5, 18, 8),
        (88, 90, 4, 20, 3), (16, 46, 4, 19, 10), (56, 50, 4, 22, 5),
    ]
    for left, top, size, dur, delay in spots:
        motes.append(
            f'<span class="mote" style="left:{left}%;top:{top}%;'
            f'width:{size * 1.5:g}px;height:{size * 1.5:g}px;'
            f'animation-duration:{dur * .6:.1f}s;animation-delay:-{delay * .6:.1f}s"></span>'
        )
    return '<div class="login-motes">' + "".join(motes) + "</div>"


def _login_css(rise: str) -> str:
    """ログイン画面専用。左にロゴと織り菱の紋様、右に入力欄だけを置く。
    背景は画面全体で1枚につなげ、境目を作らない。鉄紺の地に、蛍のような光の粒がゆっくり漂う。"""
    return (
        """
        <style>
        :root { --kome-ver: "2026-12-25-payslip"; }   /* 公開版がどの版かを、ログイン前に確かめるための印 */
        .stApp { background: #101138 !important; }
        header[data-testid="stHeader"] { background: transparent !important; }

        /* ===== 入力側（右）。PCは右44%、スマホは下に置く ===== */
        .block-container, [data-testid="stMainBlockContainer"] {
            box-sizing: border-box; min-height: 100vh; min-height: 100dvh;
            width: 44vw !important; max-width: none !important;
            margin: 0 0 0 auto !important;
            padding: 0 clamp(40px, 7vw, 136px) !important;
            display: flex; flex-direction: column; justify-content: center;
        }
        .block-container > div { flex: 0 0 auto !important; height: auto !important; }
        /* ===== ロゴと紋様（左） ===== */
        .login-stage {       /* 画面全体に敷く1枚の背景（入力欄より後ろ） */
            position: fixed; inset: 0; overflow: hidden; z-index: -1; pointer-events: none;
        }
        .login-weave {
            position: absolute; left: 31vw; top: 50%; transform: translate(-50%, -50%);
            width: min(68vw, 124vh); aspect-ratio: 1; opacity: .55;
            background: url("__WEAVE__") center / contain no-repeat;
            /* 入力欄に近づくほど、紋様をとけ込ませる */
            -webkit-mask-image: linear-gradient(90deg, #000 55%, transparent 92%);
            mask-image: linear-gradient(90deg, #000 55%, transparent 92%);
        }
        /* 開いたとき、幕がとけるのに合わせて、ふわっと浮かび上がる（開いたときの1回だけ入る） */
        @keyframes riseUp { from { opacity: 0; transform: translateY(18px); } }
        @keyframes riseIn { from { opacity: 0; } }
        __RISE__
        .login-logo {
            position: absolute; left: clamp(28px, 3.4vw, 60px); top: clamp(28px, 3.4vw, 60px);
            height: clamp(76px, 7vw, 168px); width: auto; filter: brightness(0) invert(1);
        }
        .login-en {
            position: absolute; left: clamp(28px, 3.4vw, 60px); bottom: clamp(24px, 3vw, 48px);
            color: rgba(244,238,223,.72); font-size: clamp(.86rem, .85vw, 1.3rem); letter-spacing: .04em;
        }
        /* 蛍のように、ふわっと点滅しながら漂う無数の光の粒 */
        .login-motes {
            position: absolute; inset: 0; overflow: hidden; pointer-events: none;
        }
        .login-motes .mote {
            position: absolute; border-radius: 50%;
            background: radial-gradient(circle, rgba(233,209,140,.95) 0%,
                rgba(201,162,75,.5) 45%, rgba(201,162,75,0) 72%);
            box-shadow: 0 0 7px 2px rgba(201,162,75,.3);
            opacity: 0;
            animation-name: moteDrift; animation-iteration-count: infinite;
            animation-timing-function: ease-in-out;
        }
        @keyframes moteDrift {
            0%   { transform: translate(0,0) scale(.6);      opacity: 0; }
            20%  { opacity: .9; }
            50%  { transform: translate(12px,-22px) scale(1.1); opacity: .55; }
            80%  { opacity: .85; }
            100% { transform: translate(-8px,-44px) scale(.6);  opacity: 0; }
        }
        .login-title {
            font-family: 'Noto Sans JP', sans-serif; font-weight: 700;
            color: #F4EEDF !important; font-size: clamp(1.4rem, 1.9vw, 2.9rem);
            line-height: 1.4; letter-spacing: .03em; white-space: nowrap;
            margin: 0 0 clamp(28px, 5vh, 52px);
        }

        [data-testid="stForm"] { border: none !important; padding: 0 !important; }
        [data-testid="stTextInput"] label p {
            color: rgba(244,238,223,.82) !important; font-size: clamp(.9rem, .85vw, 1.3rem) !important;
        }
        /* 入力欄は下線だけ（内側の枠は全て消す） */
        [data-testid="stTextInput"] [data-baseweb="input"] {
            background: transparent !important; border: none !important;
            border-bottom: 1px solid rgba(244,238,223,.5) !important;
            border-radius: 0 !important; box-shadow: none !important;
            transition: border-color .2s ease;
        }
        [data-testid="stTextInput"] [data-baseweb="input"]:focus-within {
            border-bottom-color: #C9A24B !important; box-shadow: 0 1px 0 #C9A24B !important;
        }
        [data-testid="stTextInput"] [data-baseweb="input"] > div,
        [data-testid="stTextInput"] [data-baseweb="base-input"],
        [data-testid="stTextInput"] [data-baseweb="input"] button {
            background: transparent !important; border: none !important; box-shadow: none !important;
        }
        [data-testid="stTextInput"] input {
            background: transparent !important; color: #F4EEDF !important;
            -webkit-text-fill-color: #F4EEDF !important;
            padding: .7rem 0 !important; font-size: clamp(1.25rem, 1.2vw, 1.8rem); letter-spacing: .12em; text-align: left;
        }
        /* ブラウザが覚えたパスワードを入れたときの白い塗りを消す */
        [data-testid="stTextInput"] input:-webkit-autofill {
            -webkit-box-shadow: 0 0 0 1000px #101138 inset !important; caret-color: #F4EEDF;
        }
        [data-testid="stTextInput"] svg { color: rgba(244,238,223,.75) !important; }
        /* 入力中の英語ヒント(Press Enter to submit form)を消す */
        [data-testid="InputInstructions"] { display:none !important; }

        [data-testid="stFormSubmitButton"] { margin-top: 20px; }
        [data-testid="stForm"] button[kind="primaryFormSubmit"] {
            background: #C9A24B !important; color: #17184B !important;
            border: none !important; border-radius: 0; box-shadow: none !important;
            min-height: clamp(56px, 3.4vw, 84px); transition: background .2s ease;
        }
        [data-testid="stForm"] button[kind="primaryFormSubmit"] p {
            color: #17184B !important; font-weight: 700; font-size: clamp(1.05rem, 1vw, 1.5rem); letter-spacing: .1em;
        }
        [data-testid="stForm"] button[kind="primaryFormSubmit"]:hover { background: #E0BE6C !important; }
        [data-testid="stForm"] button[kind="primaryFormSubmit"]:focus-visible {
            outline: 2px solid #F4EEDF !important; outline-offset: 3px;
        }

        /* ===== スマホ・縦長の画面：同じ背景の上に、ロゴを上、入力を下に置く ===== */
        @media (max-width: 640px), (max-width: 1024px) and (orientation: portrait) {
            .login-weave {
                left: 58%; top: 40%; width: max(150vw, 78svh);
                -webkit-mask-image: linear-gradient(180deg, #000 42%, rgba(0,0,0,.22) 66%);
                mask-image: linear-gradient(180deg, #000 42%, rgba(0,0,0,.22) 66%);
            }
            .login-logo { left: 24px; top: 24px; height: 76px; }
            .login-en { left: 24px; bottom: 18px; font-size: .8rem; }
            .block-container, [data-testid="stMainBlockContainer"] {
                width: 100% !important; justify-content: flex-start;
                padding: calc(46vh + 28px) 24px 32px !important;
                padding-top: calc(46svh + 28px) !important;
            }
            .login-title { font-size: 1.25rem; margin-bottom: 18px; }
            [data-testid="stFormSubmitButton"] { margin-top: 8px; }
        }
        @media (max-width: 640px) and (max-height: 700px) { .login-en { display: none; } }
        @media (prefers-reduced-motion: reduce) { .login-motes { display: none; } }
        </style>
        """.replace("__WEAVE__", emblem.weave_uri()).replace("__RISE__", rise)
    )


def require_login() -> None:
    pw = config.app_password()
    if not pw:
        return
    if st.session_state.get("authed"):
        return

    # ふわっと出すのは開いたときの1回だけ（パスワードを間違えたときなどに繰り返さない）
    rise = ""
    if not st.session_state.get("_login_shown"):
        st.session_state["_login_shown"] = True
        wait = .1 if _VEIL_IN_PAGE else 1.15
        rise = ("@media (prefers-reduced-motion: no-preference) {"
                f".login-logo, .login-en, .login-title, [data-testid='stForm'] "
                f"{{ animation: riseUp 1.1s cubic-bezier(.16,1,.3,1) {wait}s both; }}"
                f".login-weave {{ animation: riseIn 1.8s ease {wait}s both; }}"
                ".kome-veil-on .login-logo, .kome-veil-on .login-en, .kome-veil-on .login-title,"
                ".kome-veil-on [data-testid='stForm'], .kome-veil-on .login-weave { animation-play-state: paused; }}")
    st.markdown(_login_css(rise), unsafe_allow_html=True)

    logo = _logo_b64("阿部農園ロゴ.png")
    img = f'<img src="data:image/png;base64,{logo}" alt="阿部農園" class="login-logo"/>' if logo else ""
    st.markdown(
        f'<div class="login-stage"><div class="login-weave"></div>{_login_motes()}{img}'
        f'<div class="login-en">Rice, and the time it makes.</div></div>'
        f'<div class="login-title">阿部農園基幹システム</div>',
        unsafe_allow_html=True,
    )

    with st.form("login_form"):
        entered = st.text_input("パスワード", type="password")
        if st.form_submit_button("ログイン", type="primary", use_container_width=True):
            if entered == str(pw):
                st.session_state["authed"] = True
                st.rerun()
            else:
                st.error("パスワードが違います。")
    _login_transition()
    from . import bootstrap
    bootstrap.warm_up(_PREFETCH_KEYS)     # パスワードを入れている間に、最初の画面のデータを読んでおく
    st.stop()


def _login_transition() -> None:
    """ログイン押下〜画面切替の間（Streamlitが前のフレーム＝固まったログイン画面を
    表示し続ける時間）をローディング画面で覆う。

    実行中だけ現れる stStatusWidget を CSS の :has() で検知してオーバーレイを表示する。
    iframe・JS不要なのでクラウドのサンドボックスにも左右されず確実に動く。
    """
    st.html(
        """
        <style>
        #login-ov {
            position: fixed; inset: 0; z-index: 2147483647;
            display: flex; align-items: center; justify-content: center; background: #101138;
            opacity: 0; visibility: hidden;
            /* 消えるときだけゆっくり（ホームがふわっと出る）。出るときは即時で
               全面を覆い、ログイン画面が背後に透けないようにする。 */
            transition: opacity .7s ease, visibility 0s linear .7s;
        }
        /* Streamlitが実行中（再実行の計算中）だけオーバーレイを出す。即・不透明で覆う */
        body:has([data-testid="stStatusWidget"]) #login-ov {
            opacity: 1; visibility: visible; transition: none;
        }
        #login-ov img { width: min(34vw, 186px); height: auto; opacity: .8; }
        </style>
        <div id="login-ov"><img alt="" src="__MARK__"></div>
        """.replace("__MARK__", emblem.mark_uri(gather=False))
    )


def notice_html(state: str, title: str, msg: str = "", pct: int | None = None) -> str:
    """操作の通知1件ぶん。state は run（処理中）/ ok（完了）/ warn（要確認）/ ng（失敗）。"""
    icon = {"run": "", "ok": "✓", "warn": "!", "ng": "✕"}[state]
    # prog-title は「処理中なので接続を切らない」目印（cloud/sleep.js が見る）
    cls = "notice run prog-title" if state == "run" else f"notice {state}"
    bar = f'<span class="bar"><span style="width:{pct}%"></span></span>' if pct is not None else ""
    text = html.escape(msg).replace("\n", "<br>")
    return (f'<div class="{cls}" role="{"alert" if state == "ng" else "status"}"><span class="i">{icon}</span>'
            f'<div class="m"><b>{html.escape(title)}</b>{text}</div>{bar}</div>')


def page_title(name: str) -> None:
    """画面の一番上に、今どの画面かを出す。"""
    st.markdown(f'<div class="page-title">{name}</div>', unsafe_allow_html=True)


def section(title: str, sub: str = "") -> None:
    st.markdown(f'<div class="sec-title">{title}</div>', unsafe_allow_html=True)
    if sub:
        st.markdown(f'<div class="sec-sub">{sub}</div>', unsafe_allow_html=True)


def step(n: int, title: str, sub: str = "", done: bool = False, first: bool = False) -> None:
    """作業手順のステップ見出し（番号丸＋タイトル＋説明）。"""
    # ステップは上のステップバーで1つずつ表示するので、区切り線は出さない
    cls = "step-head step-done" if done else "step-head"
    no = "✓" if done else str(n)
    st.markdown(
        f'<div class="{cls}"><span class="step-no">{no}</span>'
        f'<span class="step-title">{title}</span></div>',
        unsafe_allow_html=True,
    )
    if sub:
        st.markdown(f'<div class="step-sub">{sub}</div>', unsafe_allow_html=True)


def channel_badge(channel: str) -> str:
    c = CHANNELS.get(channel, {"label": channel, "color": "#5a5e7a"})
    return f'<span class="ch-badge" style="background:{c["color"]}">{c["label"]}</span>'


def status_chip(order) -> str:
    """注文の状態チップHTML。"""
    if order["status"] == "shipped":
        key = "shipped"
    elif order["status"] == "milled":
        key = "milled"
    elif order["needs_milling"] or (order["category"] == "複合" and not order["milling_kg_override"]):
        key = "pending_mill"
    else:
        key = "pending_ship"
    label, fg, bg = STATUS_LABELS[key]
    return f'<span class="chip" style="color:{fg};background:{bg}">{label}</span>'


# ヤマトの時間帯コード→表示ラベル（"0000"=指定なしは表示しない）
TIME_LABELS = {
    "0812": "午前中", "1416": "14-16時", "1618": "16-18時",
    "1820": "18-20時", "1921": "19-21時",
}


def order_card(order, extra_html: str = "") -> str:
    """注文カードのHTML（チェックボックス等は呼び出し側で添える）。"""
    qty = order["qty"] or 1
    kg = (order["weight_kg"] or 0) * qty
    kg_txt = f"（{kg:g}kg）" if order["needs_milling"] and kg else ""
    note = f'<div class="o-meta">備考：{order["note"]}</div>' if order.get("note") else ""
    if order.get("tracking_no"):
        note += f'<div class="o-meta">伝票番号　{order["tracking_no"]}</div>'
    # 配達日時の指定があれば目立つ形で表示
    ddate = (order.get("delivery_date") or "").strip()
    tlabel = TIME_LABELS.get((order.get("delivery_time") or "").strip(), "")
    if ddate or tlabel:
        when = "　".join(x for x in (ddate, tlabel) if x)
        note += f'<div class="o-when">配達希望　{when}</div>'
    hand = ('<span class="ch-badge" style="background:#7A5BBE">手渡し</span>'
            if order.get("handover") else "")
    if (order.get("ship_type") or order.get("product_ship_type")) == "nekopos" and not order.get("handover"):
        hand += ' <span class="ch-badge" style="background:#2E8B6E">ネコポス</span>'
    return (
        f'<div class="o-card">'
        f'<span class="o-name">{order["customer_name"]} 様</span>　'
        f'{status_chip(order)} {channel_badge(order["channel"])} {hand}'
        f'<div class="o-line">{order["product_name"]} × {qty} {kg_txt}</div>'
        f'<div class="o-meta">〒{order["zip"]}　{order["address"]}{order["address2"] or ""}</div>'
        f'{note}{extra_html}'
        f'</div>'
    )


def kpi(label: str, value: str, sub: str = "", yen: bool = False) -> str:
    """ダッシュボード用KPIカードのHTML。yen=Trueで先頭に金色の¥を付ける。"""
    head = '<span class="yen">¥</span>' if yen else ""
    sub_html = f'<div class="kpi-sub">{sub}</div>' if sub else ""
    return (f'<div class="kpi"><div class="kpi-lbl">{label}</div>'
            f'<div class="kpi-val">{head}{value}</div>{sub_html}</div>')


VIEWS = ["注文", "顧客", "名刺", "在庫", "分析", "収支", "見積", "請求", "給与", "帳簿",
         "設定"]


def _set_nav(view: str) -> None:
    st.session_state["nav"] = view
    st.session_state["_nav_close"] = st.session_state.get("_nav_seq", 0) + 1
    st.session_state["_nav_seq"] = st.session_state["_nav_close"]


def _close_menu_on_phone(seq: int) -> None:
    """スマホはメニューが画面の上に重なるので、項目を選んだら閉じる。
    seq を埋め込むのは、同じ中身だと部品が作り直されず2回目から動かないため。"""
    components.html(
        """<script>/* %d */
        (function () {
          try {
            var P = window.parent;
            if (P.innerWidth > 768) return;
            var b = P.document.querySelector('[data-testid="stSidebarCollapseButton"] button');
            if (b) b.click();
          } catch (e) { /* 閉じられなくても本体には影響させない */ }
        })();
        </script>""" % seq,
        height=0,
    )


_NAV_ORDER_KEY = "nav_order"     # 並べ替えたメニューの順番（PC・スマホで共通）

_NAV_CSS = """
.nav { position:relative; display:flex; flex-direction:column; gap:2px; }
.item {
    position:relative; display:flex; align-items:center; justify-content:space-between;
    width:100%; text-align:left; cursor:pointer; min-height:2.5rem; padding:.35rem .4rem .35rem .9rem;
    font:inherit; font-weight:500; font-size:1rem; letter-spacing:.12em; color:var(--txt);
    background:transparent; border:0; border-left:3px solid transparent; border-radius:0;
    user-select:none; -webkit-user-select:none; -webkit-touch-callout:none; touch-action:pan-y;
    transition:background .15s ease;
}
.item:hover { background:rgba(201,162,75,.12); }
.item.on { background:rgba(201,162,75,.2); color:var(--gold-l); border-left-color:var(--gold); }
/* つまみ。スマホはここなら長押しなしですぐ動かせる */
.grip { flex:none; width:2.2rem; height:2rem; display:grid; place-items:center; cursor:grab;
        touch-action:none; opacity:.35; transition:opacity .15s ease; }
.grip::before { content:""; width:8px; height:14px;
    background:radial-gradient(circle, currentColor 1.3px, transparent 1.7px) 0 0 / 4px 5px; }
.item:hover .grip { opacity:.8; }
/* 長押し中：少し沈んで、左から金色が満ちる。満ちたら動かせる */
.item.hold { transform:scale(.975); transition:transform .3s ease; }
.item.hold::after { content:""; position:absolute; inset:0; background:rgba(201,162,75,.28);
    transform-origin:left; animation:fill .3s linear .05s both; pointer-events:none; }
@keyframes fill { from { transform:scaleX(0); } to { transform:scaleX(1); } }
/* 並べ替え中：掴んだ項目は浮いて指についてくる。ほかの項目はすべって場所を空ける */
.nav.sorting { cursor:grabbing; }
.nav.sorting .item { transition:transform .22s cubic-bezier(.2,.8,.2,1), opacity .2s ease; pointer-events:none; }
.nav.sorting .item:not(.drag) { opacity:.6; }
.nav.sorting .item.drag {
    z-index:3; opacity:1; color:var(--gold-l); background:#26456A; border-left-color:var(--gold-l);
    box-shadow:0 0 0 1px rgba(228,200,130,.75), 0 12px 28px rgba(0,0,0,.5);
    transition:box-shadow .18s ease, background .18s ease;
}
.nav.sorting .item.drag .grip { opacity:1; }
.nav.sorting .item.drag.settle { transition:transform .2s cubic-bezier(.2,.8,.2,1), box-shadow .2s ease; }
.slot { position:absolute; left:0; right:0; top:0; z-index:0; pointer-events:none; opacity:0;
        border:1px dashed rgba(228,200,130,.75); background:rgba(201,162,75,.1); }
.nav.sorting .slot { opacity:1; transition:transform .16s ease; }
/* 置いた場所が一目でわかるように、少しのあいだ光らせる */
.item.placed { animation:placed .9s ease; }
@keyframes placed { from { background:rgba(228,200,130,.55); } }
@media (prefers-reduced-motion: reduce) {
    .nav .item, .nav .slot { transition:none !important; animation:none !important; }
}
.hint { margin-top:.9rem; padding:0 .9rem; font-size:.74rem; line-height:1.5; opacity:.55; color:var(--txt); }
"""

# マウスはそのままドラッグ、スマホは長押ししてから動かす（すぐ動かすと画面のスクロールと区別できない）。
# 動かしている間は並びそのものは変えず、見た目の位置だけを動かす。離したときに1回だけ並べ替える。
_NAV_JS = """
export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  const root = parentElement.querySelector('.nav');
  root.innerHTML = '';
  root.classList.remove('sorting');
  const slot = document.createElement('div');
  slot.className = 'slot';
  let press = null, suppressClick = false;

  const items = () => Array.from(root.querySelectorAll('.item'));

  function begin() {
    if (!press || press.dragging) return;
    clearTimeout(press.timer);
    const list = items(), p = press;
    p.dragging = true;
    p.list = list;
    p.from = p.to = list.indexOf(p.el);
    p.tops = list.map(x => x.offsetTop);
    p.heights = list.map(x => x.offsetHeight);
    p.step = list.length > 1 ? p.tops[1] - p.tops[0] : p.heights[0];
    p.grab = p.y - root.getBoundingClientRect().top;
    p.el.classList.remove('hold');
    p.el.classList.add('drag');
    slot.style.height = p.heights[p.from] + 'px';
    slot.style.transform = 'translateY(' + p.tops[p.from] + 'px)';
    root.appendChild(slot);
    root.classList.add('sorting');
    place();
    if (p.touch && navigator.vibrate) { try { navigator.vibrate(15); } catch (err) { /* 振動なしでよい */ } }
  }
  function place() {
    const p = press, last = p.list.length - 1;
    // 画面のスクロールがあってもずれないように、メニューの上端からの距離で測る
    let dy = p.lastY - root.getBoundingClientRect().top - p.grab;
    dy = Math.max(p.tops[0] - p.tops[p.from] - 8, Math.min(p.tops[last] - p.tops[p.from] + 8, dy));
    p.el.style.transform = 'translateY(' + dy + 'px) scale(1.03)';
    const to = Math.max(0, Math.min(last, p.from + Math.round(dy / p.step)));
    if (to === p.to) return;
    p.to = to;
    p.list.forEach((x, i) => {
      if (i === p.from) return;
      const s = (i > p.from && i <= to) ? -p.step : (i < p.from && i >= to) ? p.step : 0;
      x.style.transform = s ? 'translateY(' + s + 'px)' : '';
    });
    slot.style.transform = 'translateY(' + p.tops[to] + 'px)';
  }
  function move(e) {
    if (!press || e.pointerId !== press.id) return;
    press.lastY = e.clientY;
    if (!press.dragging) {
      const far = Math.hypot(e.clientX - press.x, e.clientY - press.y);
      if (press.touch && !press.grip) { if (far > 10) cancel(); return; }
      if (far < 5) return;
      begin();
    }
    place();
  }
  function stopListening() {
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', up);
    window.removeEventListener('pointercancel', cancel);
    window.removeEventListener('touchmove', holdScroll);
  }
  function holdScroll(e) { if (press && press.dragging) e.preventDefault(); }
  function finish(p, to) {
    // 空いた場所へすべり込ませてから、並びを確定する
    root.classList.add('sorting');
    p.el.classList.add('settle');
    p.el.style.transform = 'translateY(' + (p.tops[to] - p.tops[p.from]) + 'px)';
    let done = false;
    const end = () => {
      if (done) return;
      done = true;
      root.classList.remove('sorting');
      slot.remove();
      p.list.forEach(x => { x.style.transform = ''; });
      p.el.classList.remove('drag', 'settle');
      if (to === p.from) return;
      const rest = p.list.filter(x => x !== p.el);
      root.insertBefore(p.el, rest[to] || null);
      p.el.classList.add('placed');
      setTriggerValue('order', items().map(x => x.dataset.name));
    };
    p.settle = end;
    settling = p;
    setTimeout(() => { if (settling === p) settling = null; end(); }, 200);
  }
  let settling = null;
  function cancel() {
    if (!press) return;
    const p = press;
    clearTimeout(p.timer);
    p.el.classList.remove('hold');
    press = null;
    stopListening();
    if (p.dragging) {
      p.list.forEach((x, i) => { if (i !== p.from) x.style.transform = ''; });
      slot.style.transform = 'translateY(' + p.tops[p.from] + 'px)';
      finish(p, p.from);
    }
  }
  function up(e) {
    if (!press || e.pointerId !== press.id) return;
    const p = press;
    if (!p.dragging) { cancel(); return; }
    press = null;
    stopListening();
    suppressClick = true;                       // 並べ替えの指を離したのは「選択」にしない
    setTimeout(() => { suppressClick = false; }, 50);
    finish(p, p.to);
  }

  for (const name of data.items) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'item' + (name === data.current ? ' on' : '');
    b.dataset.name = name;
    const label = document.createElement('span');
    label.textContent = name;
    const grip = document.createElement('span');
    grip.className = 'grip';
    grip.setAttribute('aria-hidden', 'true');
    b.append(label, grip);
    b.addEventListener('pointerdown', e => {
      if (e.button !== 0 || !e.isPrimary) return;
      cancel();
      if (settling) { const p = settling; settling = null; p.settle(); }
      press = { el: b, id: e.pointerId, x: e.clientX, y: e.clientY, lastY: e.clientY, dragging: false,
                touch: e.pointerType === 'touch', grip: grip.contains(e.target) };
      if (press.touch && !press.grip) {
        b.classList.add('hold');
        press.timer = setTimeout(begin, 350);
      }
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', up);
      window.addEventListener('pointercancel', cancel);
      window.addEventListener('touchmove', holdScroll, { passive: false });
    });
    b.addEventListener('contextmenu', e => e.preventDefault());
    b.addEventListener('click', () => { if (!suppressClick) setTriggerValue('go', name); });
    root.appendChild(b);
  }
  return () => cancel();
}
"""

def _nav_component():
    """部品の登録は画面を描くたびに行う（読み込み時の1回だけだと、Streamlit側の登録が作り直されたときに
    「登録されていない」エラーでメニューが出なくなる。同じ内容の再登録は何も起きない）。"""
    return st.components.v2.component(
        "abe_side_menu",
        html='<div class="nav"></div><div class="hint">ドラッグで並べ替え<br>（スマホは長押しか、右の点々をつまむ）</div>',
        css=_NAV_CSS, js=_NAV_JS,
    )


def nav_order() -> list[str]:
    """メニューの表示順。保存した順に並べ、あとから増えた項目は末尾に足す。"""
    saved = db.get_setting(_NAV_ORDER_KEY)
    saved = saved if isinstance(saved, list) else []
    order = list(dict.fromkeys(v for v in saved if v in VIEWS))
    return order + [v for v in VIEWS if v not in order]


def _on_nav_go() -> None:
    v = st.session_state["navmenu"].go
    if v in VIEWS:
        _set_nav(v)


def _on_nav_order() -> None:
    order = st.session_state["navmenu"].order
    if order and sorted(order) == sorted(VIEWS):
        db.set_setting(_NAV_ORDER_KEY, list(order))


def render_nav() -> str:
    """左の縦メニュー（折りたたみ可・ドラッグで並べ替え）。選択中のビュー名を返す。"""
    cur = st.session_state.get("nav")
    if cur not in VIEWS:
        cur = st.session_state["nav"] = VIEWS[0]
    with st.sidebar:
        _nav_component()(key="navmenu", data={"items": nav_order(), "current": cur},
                       on_go_change=_on_nav_go, on_order_change=_on_nav_order)
    seq = st.session_state.pop("_nav_close", None)
    if seq:
        with st.sidebar:
            _close_menu_on_phone(seq)
    return cur


def loading_gate() -> None:
    """開いたときの幕。公式サイトと同じく、織り菱が寄り集まってから、とけて画面が現れる。

    新しいアプリ（Google側）では、cloud/serve.py がページの最初の一瞬から同じ幕を出しているので、
    ここでは出さない（二重に待たせない）。
    """
    if st.session_state.get("_booted"):
        return
    st.session_state["_booted"] = True
    if _VEIL_IN_PAGE:
        return
    st.html("<style>" + emblem.VEIL_CSS + """
        .kome-veil { animation: veilOff .9s ease 1.05s forwards; pointer-events: none; }
        .kome-veil img { animation: veilUp .9s ease 1.05s forwards; }
        @keyframes veilOff { to { opacity: 0; visibility: hidden; } }
        @keyframes veilUp { to { transform: translateY(-14px); opacity: 0; } }
        </style>
        <div class="kome-veil"><img alt="" src="__MARK__"></div>
        """.replace("__MARK__", emblem.mark_uri()))


_SCROLL_DIAG_JS = r"""
<script>
(function () {
  // この小さなiframeは画面の再描画で作り直され、中の処理が止まる。診断は親の文書に
  // <script> として置き、iframeが消えても動き続けるようにする。
  try {
    var PD = window.parent.document;
    if (PD.getElementById('abe-diag-js')) return;
    var s = PD.createElement('script');
    s.id = 'abe-diag-js';
    s.textContent = '(' + DIAG.toString() + ')();';
    PD.head.appendChild(s);
  } catch (err) { /* 失敗しても本体には影響させない */ }
})();
function DIAG() {
  try {
    var P = window, D = document;
    if (D.getElementById('abe-diag')) return;
    var box = D.createElement('div');
    box.id = 'abe-diag';
    box.style.cssText = 'position:fixed;left:6px;bottom:6px;z-index:2147483647;max-width:760px;' +
      'background:rgba(0,0,0,.88);color:#9fe;font:13px/1.5 monospace;padding:6px 8px;' +
      'border-radius:6px;pointer-events:none;white-space:pre-wrap;';
    D.body.appendChild(box);
    var last = {wheel: '(まだ回していません)', scrolls: [], top: null};
    var events = [];
    function main() { return D.querySelector('[data-testid="stMain"]'); }
    function ov(e) { return e ? getComputedStyle(e).overflowY : '-'; }
    function chain(el) {
      var out = [], n = 0;
      while (el && n < 6) {
        var t = el.tagName ? el.tagName.toLowerCase() : '?';
        var id = el.getAttribute && el.getAttribute('data-testid');
        out.push(t + (id ? '[' + id + ']' : '') + (el.id ? '#' + el.id : ''));
        el = el.parentElement; n++;
      }
      return out.join(' < ');
    }
    function draw() {
      var m = main(), top = '?', fh = '?';
      try { top = P.top.innerHeight; } catch (e) {}
      try { fh = Math.round(P.frameElement.getBoundingClientRect().height); } catch (e) {}
      var view = D.querySelector('[data-testid="stAppViewContainer"]');
      if (last.top === null && m) last.top = m.scrollTop;   // ホイール前の位置を覚えておく
      box.textContent =
        '[診断] 窓=' + P.innerWidth + 'x' + P.innerHeight + ' 最上位窓高=' + top + ' iframe高=' + fh +
        ' zoom=' + (P.devicePixelRatio || '?') + '\n' +
        'stMain: client=' + (m ? m.clientHeight : '-') + ' scrollH=' + (m ? m.scrollHeight : '-') +
        ' scrollTop=' + (m ? Math.round(m.scrollTop) : '-') + ' overflowY=' + ov(m) +
        ' / view=' + ov(view) + ' / app=' + ov(D.querySelector('.stApp')) +
        ' / html=' + ov(D.documentElement) + ' body=' + ov(D.body) + '\n' +
        '実行中=' + !!D.querySelector('[data-testid="stStatusWidget"]') +
        ' stale要素=' + D.querySelectorAll('[data-stale="true"]').length +
        ' 画面中央の最前面=' + chain(D.elementFromPoint(P.innerWidth / 2, P.innerHeight / 2)) + '\n' +
        '直近のホイール: ' + last.wheel + '\n' +
        '直近のスクロール位置: ' + last.scrolls.join(' → ') + '\n' +
        '高さが変わった原因: ' + (events.length ? '\n  ' + events.join('\n  ') : '（変化なし）');
    }
    D.addEventListener('wheel', function (e) {
      // ホイールの処理が走る時点で、スクロールは始まっていることがある。直前に記録した位置と比べる。
      var m = main(), before = (last.top !== null ? last.top : (m ? m.scrollTop : null)),
          x = e.clientX, y = e.clientY;
      var under = D.elementFromPoint(x, y);
      setTimeout(function () {
        var after = m ? m.scrollTop : null;
        last.top = after;
        last.wheel = 'dy=' + Math.round(e.deltaY) + ' 止められた=' + e.defaultPrevented +
          ' ページ位置 ' + Math.round(before) + '→' + Math.round(after) + (before === after ? '（動かず）' : '（動いた）') +
          '\n    マウス下: ' + chain(under) + ' 座標(' + Math.round(x) + ',' + Math.round(y) + ')';
        draw();
      }, 250);
    }, {capture: true, passive: true});
    D.addEventListener('scroll', function (e) {
      var m = main();
      if (m && (e.target === m)) {
        last.top = m.scrollTop;
        last.scrolls.push(Math.round(m.scrollTop));
        if (last.scrolls.length > 8) last.scrolls.shift();
      }
    }, true);
    function label(e) {
      var t = (e.innerText || '').replace(/\s+/g, ' ').slice(0, 28);
      var k = (e.className && String(e.className).match(/st-key-[\w-]+/) || [''])[0];
      return (e.getAttribute('data-testid') || e.tagName) + (k ? '.' + k : '') + ' "' + t + '"';
    }
    function snapshot() {
      var mp = new Map();
      D.querySelectorAll('[data-testid="stMain"] [data-testid="stElementContainer"],' +
        '[data-testid="stMain"] [data-testid="stExpander"],[data-testid="stMain"] [data-testid="stAlert"]')
        .forEach(function (e) { mp.set(e, e.getBoundingClientRect().height); });
      return mp;
    }
    var snap = null, prevSH = null;
    setInterval(function () {
      var m = main();
      if (!m) return;
      var sh = m.scrollHeight, cur = snapshot();
      if (prevSH !== null && sh !== prevSH && snap) {
        var diffs = [];
        cur.forEach(function (h, e) {
          var ph = snap.get(e);
          if (ph === undefined) diffs.push({d: h, e: e, n: '新規'});
          else if (Math.abs(h - ph) > 1) diffs.push({d: h - ph, e: e, n: ''});
        });
        snap.forEach(function (h, e) { if (!cur.has(e)) diffs.push({d: -h, e: e, n: '消えた'}); });
        diffs.sort(function (a, b) { return Math.abs(b.d) - Math.abs(a.d); });
        events.push(new Date().toLocaleTimeString() + ' 高さ ' + prevSH + '→' + sh + ' : ' +
          diffs.slice(0, 2).map(function (x) { return x.n + Math.round(x.d) + 'px ' + label(x.e); }).join(' / '));
        if (events.length > 3) events.shift();
      }
      prevSH = sh; snap = cur;
    }, 400);
    P.addEventListener('resize', draw);
    setInterval(draw, 1500);
    draw();
  } catch (err) { /* 診断が失敗しても本体には影響させない */ }
}
</script>
"""


def _scroll_diag() -> None:
    """スクロールの診断パネル。通常は出さない（URLに ?diag=1 を付けたときだけ画面左下に出す）。

    「ページが下へ進まない」原因を、開発者が実際の画面で測るためのもの（読み取り専用）。
    """
    if st.query_params.get("diag") != "1":
        return
    components.html(_SCROLL_DIAG_JS, height=0, width=0)


# 画面を開くと読む小さな設定。1件ずつ読むと、クラウド(米国)とDB(ソウル)の往復が件数ぶんかかる。
_PREFETCH_KEYS = (
    "nav_order", "backup_last", "docs_missing_since", "billing_clients", "stock_config", "ledger_flags", "sender", "seeded",
    "b2_fetch_result", "b2_history_result", "b2_history_auto_date", "b2_print_result", "b2_pickup_result", "b2_pickup_options", "last_shipped_count",
    "costing", "quick_quote_prices", "quote_last_doc_no", "quote_show_tax", "quote_mail_tmpl", "quote_folder",
    "paysheet_history", "billing_sent_history", "payroll_employees", "payroll_employer", "payroll_folder", "payroll_printed",
    "base_config", "shopify_config", "mail_config", "print_email", "dispatch_message", "yamato_config",
)


def setup_page() -> None:
    st.set_page_config(
        page_title="阿部農園基幹システム",
        page_icon=_page_icon(), layout="wide",
        initial_sidebar_state="auto",
    )
    inject_css()
    _inject_pwa()
    loading_gate()
    require_login()
    try:
        db.prefetch_settings(_PREFETCH_KEYS)
    except Exception:  # noqa: BLE001  先読みできなくても、必要なときに1件ずつ読めば動く
        pass
    render_header()
    _scroll_diag()
