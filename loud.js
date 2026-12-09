/* ============================================================
   LSO loudness stage — Stream Oke items were much quieter than the
   native player and the home tile videos, because a WebView plays a
   <video> at the plain system media level while the native side is
   mastered hot.

   This puts the element on a WebAudio graph with a soft-knee booster
   (tanh curve, ~+5 dB of loudness, no hard clipping) so the streams
   reach the same level as the rest of the app.

   Safety rule: a MediaElementAudioSourceNode fed with *tainted*
   (cross-origin) media renders SILENCE, which is far worse than being
   quiet. So the stage is attached only when the element's current
   source is provably readable — an MSE blob (hls.js / dash.js) or a
   same-origin file — and only after the AudioContext is actually
   running. Everything else is left exactly as it was.
   ============================================================ */
(function () {
  if (window.LsoLoud) return;

  var K = 2.4;                 /* curve drive: ~+5 dB loudness, smooth ceiling */
  var ctx = null, curve = null;

  function shape() {
    if (curve) return curve;
    var n = 2048, i, x;
    curve = new Float32Array(n);
    var norm = Math.tanh(K);
    for (i = 0; i < n; i++) {
      x = (i / (n - 1)) * 2 - 1;
      curve[i] = Math.tanh(K * x) / norm;
    }
    return curve;
  }

  /* True only when the browser will let us read the samples. */
  function safe(el) {
    var s = '';
    try { s = el.currentSrc || el.src || ''; } catch (e) { return false; }
    if (!s) return false;
    if (/^(blob:|data:)/i.test(s)) return true;          /* MSE: same-origin by construction */
    try {
      var u = new URL(s, location.href);
      if (location.protocol === 'file:' || location.protocol === 'content:')
        return u.protocol === location.protocol;         /* local asset next to the page */
      return u.origin === location.origin;
    } catch (e) { return false; }
  }

  function audio() {
    try {
      if (!ctx) {
        var C = window.AudioContext || window.webkitAudioContext;
        if (!C) return null;
        ctx = new C();
      }
      if (ctx.state === 'suspended') {
        try { var p = ctx.resume(); if (p && p.catch) p.catch(function () {}); } catch (e) {}
      }
      return ctx;
    } catch (e) { return null; }
  }

  function on(el) {
    if (!el) { try { console.log('[LsoLoud] no element'); } catch (e) {} return false; }
    if (el.__lsoLoud) return true;
    if (!safe(el)) {
      var s0 = '';
      try { s0 = el.currentSrc || el.src || ''; } catch (e) {}
      try { console.log('[LsoLoud] unsafe ' + String(s0).slice(0, 40)); } catch (e) {}
      return false;
    }
    var c = audio();
    /* Never route an element into a context that is not running: the element's own
       output is taken over at that moment, and a dead context means silence. */
    if (!c) { try { console.log('[LsoLoud] no context'); } catch (e) {} return false; }
    if (c.state !== 'running') { try { console.log('[LsoLoud] ctx ' + c.state); } catch (e) {} return false; }
    try {
      var src = c.createMediaElementSource(el);
      var w = c.createWaveShaper();
      w.curve = shape();
      w.oversample = '2x';
      src.connect(w);
      w.connect(c.destination);
      el.__lsoLoud = { src: src, shaper: w };
      try { console.log('[LsoLoud] boosted ' + String(el.currentSrc || '').slice(0, 24)); } catch (e) {}
      return true;
    } catch (e) { return false; }
  }

  /* A gesture is the only reliable moment a WebView lets the context start. */
  ['keydown', 'keyup', 'click', 'pointerdown', 'touchstart'].forEach(function (t) {
    addEventListener(t, function () { audio(); }, true);
  });

  /* If the context ever drops back to suspended, the already-routed element goes quiet.
     Nudging it back keeps that window as short as possible. */
  setInterval(function () {
    if (ctx && ctx.state === 'suspended') { try { ctx.resume(); } catch (e) {} }
  }, 1500);

  window.LsoLoud = { on: on, safe: safe, drive: K };
  try { console.log('[LsoLoud] ready'); } catch (e) {}
})();
