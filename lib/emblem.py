# -*- coding: utf-8 -*-
"""ロゴの「織り菱」を図形として描く。背景の紋様・開いたときの動き・待ち時間の表示で同じ形を使う。

寸法は阿部農園ロゴ.png（2000px）の帯12本を測ったもの。ロゴと重ねて99.4%一致（2026-12-19）。
- 帯は 88.7×370.5、丸い角は半径48の円
- 縦の帯は左上と右下、横の帯は右上と左下が丸い（向きで逆になる）
- 全体を 37.5度 回すとロゴの向きになる
streamlit を読み込まないこと（cloud/serve.py が起動前に使う）。
"""
import base64

_W, _L, _R = 88.7, 370.5, 48
_CX, _CY = 376.3, 388.4
# (縦の帯か, [(左上x, 左上y)…], 開くときに寄ってくる向き)
_GROUPS = (
    (True, ((71.2, 0), (171.8, 1.8), (272.4, 3.7)), (0, -1)),            # 上
    (False, ((382, 95.4), (380.2, 196), (378.3, 296.6)), (1, 0)),        # 右
    (False, ((3.6, 391.3), (1.9, 492), (0, 592.7)), (-1, 0)),            # 左
    (True, ((391.5, 402.6), (492.1, 404.2), (592.7, 406.2)), (0, 1)),    # 下
)


def _bar(vertical: bool, x: float, y: float) -> str:
    w, h = (_W, _L) if vertical else (_L, _W)
    r, x2, y2 = _R, x + w, y + h
    arc = f"A{r} {r} 0 0 1 "
    if vertical:       # 左上と右下が丸い
        d = f"M{x:g} {y + r:g}{arc}{x + r:g} {y:g}H{x2:g}V{y2 - r:g}{arc}{x2 - r:g} {y2:g}H{x:g}Z"
    else:              # 右上と左下が丸い
        d = f"M{x:g} {y:g}H{x2 - r:g}{arc}{x2:g} {y + r:g}V{y2:g}H{x + r:g}{arc}{x:g} {y2 - r:g}Z"
    return d


def _paths() -> list[tuple[str, tuple[int, int]]]:
    return [("".join(_bar(v, x, y) for x, y in bars), way) for v, bars, way in _GROUPS]


def _svg(half: float, inner: str) -> str:
    return (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='{_CX - half:g} {_CY - half:g} "
            f"{half * 2:g} {half * 2:g}'>{inner}</svg>")


def _uri(svg: str) -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def weave_uri() -> str:
    """細い金の線だけで描いた大きな紋様（ログイン画面の背景）。"""
    d = "".join(p for p, _ in _paths())
    return _uri(_svg(560, f"<path d='{d}' transform='rotate(37.5 {_CX} {_CY})' fill='none' "
                          "stroke='#C9A24B' stroke-width='1.8'/>"))


def mark_uri(gather: bool = True) -> str:
    """白い織り菱。gather=True は公式サイトと同じ動き（4つの片が外から寄り集まり、回りながら現れる）。

    そのあと（gather=False では最初から）、読み込みが続くあいだはゆっくり明滅する。
    """
    spin = ".s{transform-box:view-box;transform-origin:center;animation:s 2s cubic-bezier(.33,1,.68,1) both}" if gather else ""
    css, body = "", ""
    for i, (d, (dx, dy)) in enumerate(_paths()):
        if gather:
            css += (f".k{i}{{animation:k{i} 1.5s cubic-bezier(.33,1,.68,1) .05s both,f 1s ease-in-out .05s both}}"
                    f"@keyframes k{i}{{from{{transform:translate({dx * 20}px,{dy * 20}px)}}}}")
        body += f"<g class='k{i}'><path d='{d}' transform='rotate(37.5 {_CX} {_CY})'/></g>"
    delay = "2.1s" if gather else "0s"
    css = (spin + css + "@keyframes s{from{transform:rotate(-14deg)}}@keyframes f{from{opacity:0}}"
           f".b{{animation:b 2.4s ease-in-out {delay} infinite}}@keyframes b{{50%{{opacity:.5}}}}"
           "@media(prefers-reduced-motion:reduce){*{animation:none!important}}")
    return _uri(_svg(510, f"<style>{css}</style><g class='b'><g class='s' fill='#f5f1e8'>{body}</g></g>"))


# 開いたときの幕。新しいアプリ（Google側）では、ページの最初の一瞬から出す（cloud/serve.py が入れる）
VEIL_CSS = """
.kome-veil{position:fixed;inset:0;z-index:2147483646;display:flex;align-items:center;justify-content:center;background:#101138;}
.kome-veil img{width:min(34vw,186px);height:auto;display:block;opacity:.8;}
"""
VEIL_FIRST_PAINT = """
<style>html,body{background:#101138}""" + VEIL_CSS + """
#kome-veil{transition:opacity .95s ease,visibility .95s ease}
#kome-veil img{transition:transform 1s cubic-bezier(.16,1,.3,1),opacity .8s ease}
#kome-veil.done{opacity:0;visibility:hidden;pointer-events:none}
#kome-veil.done img{transform:translateY(-14px);opacity:0}
.kome-veil-on .login-rise{animation-play-state:paused!important}
</style>
<div id="kome-veil" class="kome-veil" aria-hidden="true"><img alt="" src="__MARK__"></div>
<script>
(function () {
  var html = document.documentElement, veil = document.getElementById('kome-veil'), t0 = Date.now();
  html.classList.add('kome-veil-on');
  function ready() {      /* ログインの入力欄、またはログイン後の画面名が出たら準備完了 */
    return document.querySelector('[data-testid="stForm"] input, .page-title, [data-testid="stException"]');
  }
  var timer = setInterval(function () {
    var t = Date.now() - t0;
    if ((t < 1700 || !ready()) && t < 25000) return;
    clearInterval(timer);
    veil.classList.add('done');
    html.classList.remove('kome-veil-on');
    setTimeout(function () { veil.remove(); }, 1300);
  }, 80);
})();
</script>
"""


def veil_html() -> str:
    return VEIL_FIRST_PAINT.replace("__MARK__", mark_uri())
