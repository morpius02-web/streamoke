/* Ani Oke -> anivault player autopilot.
   Runs inside anivault.tv's own origin (so same-origin fetch passes Cloudflare).
   window.__AVT = {t:"Title", e:1} is injected by the app before each run. */
(function () {
  var T = window.__AVT || {};
  var S = window.__AVS = window.__AVS || {};
  if (S.busy) return;
  var q = function (s, r) { return (r || document).querySelector(s); };
  /* Cloudflare's interstitial has none of the site chrome. Wait for the real page so the
     fetch chain never runs against the challenge document. */
  if (!document.querySelector('header.topbar') && !document.querySelector('a[href="/anime"]')) return;

  var norm = function (s) {
    return String(s || '').toLowerCase().replace(/[^a-z0-9 ]/g, ' ').replace(/\s+/g, ' ').trim();
  };

  function chrome() {
    if (document.getElementById('__avcss')) return;
    var st = document.createElement('style');
    st.id = '__avcss';
    st.textContent =
      'header.topbar,.topbar,.player-menu,.episode-side,.watch-foot,.site-foot,' +
      '.watch-meta,.info-grid,.kv,.dsc{display:none!important}' +
      'html,body{background:#000!important;margin:0!important;overflow:hidden!important}' +
      '.player-box,.player-wrap,#player-box{position:fixed!important;inset:0!important;' +
      'width:100%!important;height:100%!important;margin:0!important;padding:0!important;' +
      'max-width:none!important;border-radius:0!important;z-index:2147483000!important}' +
      'strmcx-embed,strmcx-embed iframe{width:100%!important;height:100%!important}';
    document.head.appendChild(st);

    var b = document.createElement('button');
    b.id = '__avback';
    b.textContent = '\u2715';
    b.setAttribute('aria-label', 'Close');
    b.style.cssText = 'position:fixed;top:10px;right:10px;z-index:2147483600;width:38px;height:38px;' +
      'border:0;border-radius:50%;background:rgba(0,0,0,.62);color:#fff;font-size:17px;line-height:38px;' +
      'text-align:center;padding:0;cursor:pointer;backdrop-filter:blur(6px)';
    b.onclick = function () {
      try { if (window.Android && window.Android.close) { window.Android.close(); return; } } catch (e) {}
      history.back();
    };
    document.body.appendChild(b);
  }

  function fail(msg) {
    S.busy = 0;
    if (document.getElementById('__averr')) return;
    var d = document.createElement('div');
    d.id = '__averr';
    d.style.cssText = 'position:fixed;inset:0;z-index:2147483600;display:flex;flex-direction:column;' +
      'align-items:center;justify-content:center;gap:14px;background:#0b0b0d;color:#eee;' +
      'font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:28px;text-align:center';
    d.innerHTML = '<div style="font-size:17px;font-weight:600">Walang mahanap na video</div>' +
      '<div style="opacity:.7;max-width:22em">' + msg + '</div>';
    var r = document.createElement('button');
    r.textContent = 'Subukan ulit';
    r.style.cssText = 'border:0;border-radius:999px;padding:11px 22px;background:#3ea6ff;color:#001018;' +
      'font-weight:700;font-size:15px';
    r.onclick = function () { location.reload(); };
    d.appendChild(r);
    document.body.appendChild(d);
  }

  /* ---------- stage B: watch page ---------- */
  if (/^\/watch\//.test(location.pathname)) {
    S.busy = 1;
    chrome();
    var ep = +T.e || 1, picked = false, gate = false, n = 0;
    var iv = setInterval(function () {
      n++;
      chrome();
      var cell = q('.pm-cell[data-dd="episode"]');
      if (cell && !picked) {
        var li = q('li[data-ep="' + ep + '"]', cell);
        if (!li) {
          var btn = q('.pm-btn', cell);
          if (btn && btn.getAttribute('aria-expanded') !== 'true') btn.click();
          li = q('li[data-ep="' + ep + '"]', cell);
        }
        if (li) { li.click(); picked = true; }
      }
      var g = q('button.player-load');
      if (g && g.offsetParent !== null) { g.click(); gate = true; }
      /* Switching episodes rebuilds the embed, so the gate can come back. Keep clicking it
         for a while instead of stopping the moment the first load succeeds. */
      if (n > 90) clearInterval(iv);
    }, 400);
    return;
  }

  /* ---------- stage A: resolve title -> watch token ---------- */
  if (!T.t) { fail('Walang title na ipinasa.'); return; }
  S.busy = 1;
  chrome();
  var want = norm(T.t);

  fetch('/anime?q=' + encodeURIComponent(T.t), { credentials: 'same-origin' })
    .then(function (r) { if (!r.ok) throw new Error('search ' + r.status); return r.text(); })
    .then(function (h) {
      var re = /<a[^>]+href="(\/go\/[A-Za-z0-9_]+)"[^>]*>([\s\S]*?)<\/a>/g, m, cards = [];
      while ((m = re.exec(h))) cards.push({ h: m[1], l: norm(m[2].replace(/<[^>]+>/g, ' ')) });
      if (!cards.length) throw new Error('wala sa anivault');
      var pick = null, i;
      for (i = 0; i < cards.length; i++) {
        if (cards[i].l === want) { pick = cards[i]; break; }
      }
      if (!pick) for (i = 0; i < cards.length; i++) {
        if (cards[i].l.indexOf(want) === 0 || want.indexOf(cards[i].l) === 0) { pick = cards[i]; break; }
      }
      if (!pick) for (i = 0; i < cards.length; i++) {
        var a = want.split(' ')[0];
        if (a && a.length > 3 && cards[i].l.indexOf(a) >= 0) { pick = cards[i]; break; }
      }
      pick = pick || cards[0];

      return fetch(pick.h, { credentials: 'same-origin' })
        .then(function (r) { return r.text(); })
        .then(function (h2) {
          var wh = h2.match(/watchHref:"([^"]+)"/);
          if (!wh) throw new Error('walang watch link');
          return fetch(wh[1], { credentials: 'same-origin' }).then(function (r) {
            var tok = (String(r.url || '').match(/\/watch\/([A-Za-z0-9_]+)/) || [])[1];
            if (tok) { location.replace('/watch/' + tok); return; }
            return r.text().then(function (h3) {
              var t2 = (h3.match(/\/watch\/([A-Za-z0-9_]+)/) || [])[1];
              if (t2) { location.replace('/watch/' + t2); return; }
              throw new Error('walang episode');
            });
          });
        });
    })
    .catch(function (e) { fail(String(e.message || e)); });
})();
