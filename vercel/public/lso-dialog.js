/* ============================================================
   LetSingOke — unified dialog system
   One component for every web screen: alerts, confirms, notices
   and the "Support me" popup. Matches the Stream Oke popup card.
   API:  LsoDialog.show(opts) -> Promise<value>
         LsoDialog.alert(text, title, okLabel) -> Promise
         LsoDialog.confirm(text, title, opts) -> Promise<boolean>
         LsoDialog.active() / LsoDialog.close()
   ============================================================ */
(function (w, d) {
  'use strict';
  if (w.LsoDialog) return;

  var root = null, card = null, cur = null, prevFocus = null, api = {};

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function focusNode(n) {
    if (!n) return;
    try { n.focus({ preventScroll: true }); }
    catch (e) { try { n.focus(); } catch (e2) {} }
  }

  function buttons() { return card ? card.querySelectorAll('.lso-dlg-btn') : []; }

  function ensure() {
    if (root) return;
    root = d.createElement('div');
    root.className = 'lso-dlg';
    root.setAttribute('role', 'presentation');
    card = d.createElement('div');
    card.className = 'lso-dlg-card';
    card.setAttribute('role', 'dialog');
    card.setAttribute('aria-modal', 'true');
    card.setAttribute('aria-labelledby', 'lsoDlgTitle');
    root.appendChild(card);
    (d.body || d.documentElement).appendChild(root);

    root.addEventListener('mousedown', function (e) {
      if (e.target === root && cur && cur.dismissible !== false) close(null);
    });
    card.addEventListener('click', function (e) {
      if (!cur) return;
      var t = e.target, b = null;
      while (t && t !== card) {
        if (t.className && String(t.className).indexOf('lso-dlg-btn') >= 0) { b = t; break; }
        t = t.parentNode;
      }
      if (!b) return;
      var defs = cur.defs, def = defs[+b.getAttribute('data-lso-i')];
      var val = def && def.value !== undefined ? def.value : true;
      var cb = def && typeof def.onClick === 'function' ? def.onClick : null;
      close(val);
      if (cb) try { cb(val); } catch (err) {}
    });
    d.addEventListener('keydown', onKey, true);

    /* A D-pad moves focus programmatically, which does not count as keyboard
       interaction for :focus-visible on every WebView. Paint the ring on plain
       :focus so the selected button is obvious the moment the dialog opens. */
    try {
      var st = d.createElement('style');
      st.textContent = '.lso-dlg-btn:focus{outline:3px solid #fff;outline-offset:2px}';
      (d.head || d.documentElement).appendChild(st);
    } catch (e) {}
  }

  function onKey(e) {
    if (!cur || !root || !root.classList.contains('on')) return;
    var k = e.key || e.keyCode, back;
    /* Android TV sends the D-pad as 19..22 and OK as 66; a browser sends arrow
       names and 13. Fold the TV set into the names the rest of this handler uses,
       or a remote could see a dialog but never move inside it. */
    if (e.keyCode === 19) k = 'ArrowUp';
    else if (e.keyCode === 20) k = 'ArrowDown';
    else if (e.keyCode === 21) k = 'ArrowLeft';
    else if (e.keyCode === 22) k = 'ArrowRight';
    back = (k === 'Escape' || k === 'Backspace' || k === 'BrowserBack' ||
            k === 'GoBack' || k === 27 || k === 8 || k === 461 || e.keyCode === 4);
    if (back) {
      e.preventDefault(); e.stopPropagation();
      if (cur.dismissible !== false) close(cur.cancelValue);
      return;
    }
    if (k === 'ArrowLeft' || k === 'ArrowRight' || k === 'ArrowUp' || k === 'ArrowDown' ||
        k === 37 || k === 38 || k === 39 || k === 40) {
      var bs = buttons(), i = -1, j;
      for (j = 0; j < bs.length; j++) if (bs[j] === d.activeElement) { i = j; break; }
      if (i < 0) i = 0;
      else i = (i + (k === 'ArrowRight' || k === 'ArrowDown' || k === 39 || k === 40 ? 1 : -1) + bs.length) % bs.length;
      e.preventDefault(); e.stopPropagation();
      if (bs[i]) focusNode(bs[i]);
      return;
    }
    if (k === 'Tab' || k === 9) {
      var bl = buttons();
      if (!bl.length) return;
      var first = bl[0], last = bl[bl.length - 1];
      if (e.shiftKey && d.activeElement === first) { e.preventDefault(); focusNode(last); }
      else if (!e.shiftKey && d.activeElement === last) { e.preventDefault(); focusNode(first); }
      return;
    }
    /* OK / Enter / Space. The host page cannot be relied on for this: Stream Oke
       calls preventDefault() on every key while a dialog is open, which also kills
       the browser's default "Enter activates the focused button" action, so the
       Close button could be focused but never pressed. Activate it here instead. */
    if (k === 'Enter' || k === ' ' || k === 'Spacebar' || k === 13 || k === 32 || e.keyCode === 66 || e.keyCode === 23) {
      var bs2 = buttons(), hit = null, m;
      for (m = 0; m < bs2.length; m++) if (bs2[m] === d.activeElement) { hit = bs2[m]; break; }
      /* Nothing inside the dialog has focus yet: fall back to the only button, or
         to the primary one when there are several. */
      if (!hit && bs2.length) {
        hit = bs2[0];
        for (m = 0; m < cur.defs.length; m++) if (cur.defs[m] && cur.defs[m].primary) { hit = bs2[m]; break; }
      }
      if (!hit) return;
      e.preventDefault(); e.stopPropagation();
      if (e.repeat) return;
      try { hit.click(); } catch (err) {}
      return;
    }
  }

  function close(val) {
    var c = cur;
    if (!c) return;
    cur = null;
    try { root.classList.remove('on'); } catch (e) {}
    card.innerHTML = '';
    var pf = prevFocus; prevFocus = null;
    if (pf) focusNode(pf);
    if (c.onClose) try { c.onClose(val); } catch (e) {}
    if (c.resolve) c.resolve(val);
  }

  function show(o) {
    o = o || {};
    return new Promise(function (resolve) {
      ensure();
      if (cur) { try { cur.resolve(null); } catch (e) {} cur = null; }
      prevFocus = d.activeElement;

      var defs = o.buttons && o.buttons.length ? o.buttons :
        [{ label: o.okLabel || 'Close', value: true, primary: true }];
      cur = {
        defs: defs,
        resolve: resolve,
        onClose: o.onClose || null,
        dismissible: o.dismissible !== false,
        cancelValue: o.cancelValue !== undefined ? o.cancelValue : null
      };

      var h = '';
      if (o.icon) h += '<div class="lso-dlg-badge">' + esc(o.icon) + '</div>';
      h += '<h2 class="lso-dlg-title" id="lsoDlgTitle">' + esc(o.title || 'LetSingOke') + '</h2>';
      if (o.html) h += '<div class="lso-dlg-body">' + o.html + '</div>';
      else if (o.text) h += '<div class="lso-dlg-body">' + esc(o.text).replace(/\n/g, '<br>') + '</div>';
      if (o.image) h += '<img class="lso-dlg-media" src="' + esc(o.image) + '" alt="">';
      h += '<div class="lso-dlg-actions">';
      defs.forEach(function (b, i) {
        if (!b) return;
        h += '<button type="button" class="lso-dlg-btn' +
             (b.primary ? ' primary' : '') + (b.danger ? ' danger' : '') +
             '" data-lso-i="' + i + '">' + esc(b.label || 'OK') + '</button>';
      });
      h += '</div>';
      card.innerHTML = h;
      root.classList.add('on');
      hookBack();

      setTimeout(function () {
        if (!cur) return;
        var bs = buttons(), idx = -1, i;
        for (i = 0; i < defs.length; i++) if (defs[i] && defs[i].primary) { idx = i; break; }
        focusNode(bs[idx >= 0 ? idx : 0]);
      }, 0);
    });
  }

  function alertBox(text, title, okLabel) {
    return show({
      title: title || 'LetSingOke', text: text, cancelValue: true,
      buttons: [{ label: okLabel || 'OK', value: true, primary: true }]
    });
  }

  function confirmBox(text, title, opts) {
    opts = opts || {};
    return show({
      icon: opts.icon, title: title || 'Please confirm',
      html: opts.html || null, text: opts.html ? null : text,
      cancelValue: false,
      buttons: [
        { label: opts.cancelLabel || 'Cancel', value: false },
        { label: opts.okLabel || 'OK', value: true, primary: !opts.danger, danger: !!opts.danger }
      ]
    }).then(function (v) { return v === true; });
  }

  /* Native Android back is delivered through window.*Back() bridges rather than
     a keydown. Wrap them so an open unified dialog always consumes back first. */
  function hookBack() {
    var names = ['stBack', 'ipBack', 'aniBack', 'goBack', 'onBack', 'shBack', 'moBack',
                 'avBack', 'dlBack', 'plBack', 'mvBack', 'backHandler', 'handleBack'];
    var k;
    try {
      for (k in w) {
        if (!/back/i.test(k) || names.indexOf(k) >= 0) continue;
        try { if (typeof w[k] === 'function') names.push(k); } catch (e) {}
      }
    } catch (e) {}
    names.forEach(function (n) {
      var orig;
      try { orig = w[n]; } catch (e) { return; }
      if (typeof orig !== 'function' || orig.__lsoDlg) return;
      var wrapped = function () {
        if (api.active()) { api.close(); return true; }
        return orig.apply(this, arguments);
      };
      wrapped.__lsoDlg = true;
      try { w[n] = wrapped; } catch (e) {}
    });
  }

  /* Pull the pre-existing .modal > .card dialogs into the same design system. */
  function unify() {
    try {
      var ms = d.querySelectorAll('.modal'), i, j, c;
      for (i = 0; i < ms.length; i++) {
        for (j = 0; j < ms[i].children.length; j++) {
          c = ms[i].children[j];
          if (c.classList && (c.classList.contains('card') || c.classList.contains('sc'))) {
            c.classList.add('lso-unify', 'lso-card');
          }
        }
      }
    } catch (e) {}
  }

  api.show = show;
  api.alert = alertBox;
  api.confirm = confirmBox;
  api.close = close;
  api.active = function () { return !!cur; };
  api.unify = unify;
  api.hookBack = hookBack;
  w.LsoDialog = api;
  w.lsoDialog = api;
  w.LsoConfirm = confirmBox;

  /* alert() has no synchronous return contract, so it is safe to redirect.
     confirm() is deliberately NOT overridden (it must return immediately). */
  var nativeAlert = w.alert;
  w.alert = function (m) {
    try { return api.alert(String(m), 'LetSingOke'); }
    catch (e) { if (nativeAlert) return nativeAlert.call(w, m); }
  };

  function ready(fn) {
    if (d.readyState === 'loading') d.addEventListener('DOMContentLoaded', fn);
    else fn();
  }
  ready(function () { unify(); hookBack(); });
  w.setTimeout(function () { unify(); hookBack(); }, 900);
  w.setTimeout(function () { hookBack(); }, 2500);
})(window, document);
