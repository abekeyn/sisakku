/* 使っていない間はサーバーとの接続を切る（Google Cloud Run は、つながっている間ずっと料金がかかるため）。
   - 画面を隠して HIDDEN 秒、または表示したまま操作なしで IDLE 秒たったら切る
   - 処理の実行中（保存・印刷など）は切らない。ただし FORCE 秒を超えたら切る（PCの応答待ちなどで切れなくなるのを防ぐ）
   - 切ったことは Streamlit に伝えず、戻ったときに初めて伝える。すると自分でつなぎ直し、同じ画面の続きから使える
   - 1回の接続は最長60分でGoogleに切られるので、その前の手が空いたときにつなぎ直す */
(function () {
  var HIDDEN = __HIDDEN__, IDLE = __IDLE__, FORCE = __FORCE__, RENEW = __RENEW__, TICK = __TICK__;
  var Real = window.WebSocket;
  var ws = null, openedAt = 0, lastInput = Date.now(), hiddenAt = document.hidden ? Date.now() : 0;
  var asleep = false, held = false, cover = null;

  function Patched(url, protocols) {
    var s = protocols === undefined ? new Real(url) : new Real(url, protocols);
    if (String(url).indexOf('/_stcore/stream') < 0) return s;
    ws = s;
    s.addEventListener('open', function () { if (s === ws) { openedAt = Date.now(); hideCover(); } });
    s.addEventListener('close', function (e) {
      if (s === ws && asleep) { held = true; e.stopImmediatePropagation(); }
    });
    return s;
  }
  Patched.prototype = Real.prototype;
  ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) { Patched[k] = Real[k]; });
  window.WebSocket = Patched;

  function busy() {
    var app = document.querySelector('[data-test-script-state]');
    var st = app ? app.getAttribute('data-test-script-state') : '';
    return (st !== '' && st !== 'notRunning') || !!document.querySelector('.prog-title');
  }
  function showCover(text) {
    if (!cover) {
      cover = document.createElement('div');
      cover.id = 'kome-sleep';
      cover.style.cssText = 'position:fixed;inset:0;z-index:2147483647;display:flex;align-items:center;' +
        'justify-content:center;text-align:center;padding:24px;cursor:pointer;' +
        'background:rgba(16,17,56,.88);color:#F2EDE0;font:600 17px/2 "Noto Sans JP","Yu Gothic UI",sans-serif';
      cover.addEventListener('click', function (e) { e.preventDefault(); e.stopPropagation(); wake(); });
      document.body.appendChild(cover);
    }
    cover.innerText = text;
  }
  function hideCover() { if (cover) { cover.remove(); cover = null; } }
  function sleep() {
    asleep = true; held = false;
    showCover('お休み中です\n画面を押すと、続きから使えます');
    ws.close();
  }
  function wake() {
    if (!asleep) return;
    asleep = false; lastInput = Date.now();
    showCover('つないでいます…');
    setTimeout(function () { if (!asleep) hideCover(); }, 30000);   // つながらないときに、画面を覆ったままにしない
    if (held) ws.dispatchEvent(new CloseEvent('close', { code: 1001 }));
  }
  function tick() {
    if (asleep || !ws || ws.readyState !== Real.OPEN) return;
    var now = Date.now(), away = hiddenAt ? now - hiddenAt : 0, idle = now - lastInput;
    if (away > HIDDEN * 1000 || idle > IDLE * 1000) {
      if (!busy() || Math.max(away, idle) > FORCE * 1000) sleep();
    } else if (now - openedAt > RENEW * 1000 && idle > 5000 && !busy()) {
      ws.close();                        // 眠らせない。Streamlit がすぐつなぎ直す
    }
  }
  ['pointerdown', 'keydown', 'wheel', 'touchstart', 'scroll'].forEach(function (n) {
    window.addEventListener(n, function () { if (!asleep) lastInput = Date.now(); }, { capture: true, passive: true });
  });
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { hiddenAt = Date.now(); return; }
    hiddenAt = 0; lastInput = Date.now();
    if (asleep) wake();
  });
  setInterval(tick, TICK * 1000);
})();
