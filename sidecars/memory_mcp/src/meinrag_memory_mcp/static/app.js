/* Client-memory viewer (read-only).
 *
 * SECURITY: every piece of client data is untrusted. It reaches the page ONLY through
 * textContent / createTextNode. Nothing here assigns innerHTML or outerHTML, calls
 * insertAdjacentHTML or document.write, or evaluates strings; the tests enforce this.
 * The token lives in sessionStorage only and is sent only as an Authorization header
 * to same-origin /ui/api.
 */
(function (root) {
  'use strict';

  var TOKEN_KEY = 'cmv_token';
  var LABELS = {
    client_conversation: ['客户', 'l-client'],
    lawyer_message: ['律师', 'l-lawyer'],
    assistant_reply: ['助手', 'l-assist'],
    manual_note: ['备注', 'l-note']
  };

  function el(doc, tag, cls, text) {
    var e = doc.createElement(tag);
    if (cls) { e.className = cls; }
    if (text !== undefined && text !== null) { e.textContent = String(text); }
    return e;
  }

  function fmtTime(s) {
    return typeof s === 'string' ? s.replace('T', ' ').slice(0, 16) : '';
  }

  function label(doc, sourceType) {
    var l = LABELS[sourceType] || [String(sourceType || '未知'), 'l-other'];
    return el(doc, 'span', 'label ' + l[1], l[0]);
  }

  function renderClients(doc, ul, clients, onPick) {
    ul.replaceChildren();
    if (!clients.length) { ul.appendChild(el(doc, 'li', 'empty', '没有可查看的客户')); return; }
    clients.forEach(function (c) {
      var li = el(doc, 'li', 'card');
      var b = el(doc, 'button', 'card-btn');
      b.type = 'button';
      b.appendChild(el(doc, 'span', 'name', c.display_name));
      b.appendChild(el(doc, 'span', 'sub', fmtTime(c.created_at) + (c.status && c.status !== 'active' ? ' · ' + c.status : '')));
      b.addEventListener('click', function () { onPick(c); });
      li.appendChild(b);
      ul.appendChild(li);
    });
  }

  function renderTimeline(doc, ol, sessions, onPick) {
    ol.replaceChildren();
    var sorted = sessions.slice().sort(function (a, b) {
      return String(a.occurred_at) < String(b.occurred_at) ? -1 : 1;
    });
    if (!sorted.length) { ol.appendChild(el(doc, 'li', 'empty', '还没有会谈记录')); return; }
    sorted.forEach(function (s) {
      var li = el(doc, 'li', 'tl-item');
      var b = el(doc, 'button', 'tl-btn');
      b.type = 'button';
      b.appendChild(el(doc, 'span', 'when', fmtTime(s.occurred_at)));
      b.appendChild(label(doc, s.source_type));
      b.appendChild(el(doc, 'span', 'source', s.source || '—'));
      b.appendChild(el(doc, 'span', 'chars', String(s.char_count) + ' 字'));
      b.addEventListener('click', function () { onPick(s, null); });
      li.appendChild(b);
      ol.appendChild(li);
    });
  }

  function renderHits(doc, box, hits, onPick) {
    box.replaceChildren();
    if (!hits.length) {
      box.appendChild(el(doc, 'p', 'hint', '没有检索结果（没有结果不代表记录里没有）'));
      return;
    }
    box.appendChild(el(doc, 'p', 'hint', '检索结果按相关度排序；结果多少不代表相关与否，请读原文。'));
    var list = el(doc, 'ol', 'hits');
    hits.forEach(function (h) {
      var li = el(doc, 'li', 'hit');
      var b = el(doc, 'button', 'hit-btn');
      b.type = 'button';
      var head = el(doc, 'span', 'hit-head');
      head.appendChild(el(doc, 'span', 'when', fmtTime(h.occurred_at)));
      head.appendChild(label(doc, h.source_type));
      head.appendChild(el(doc, 'span', 'source', h.source || '—'));
      b.appendChild(head);
      var t = String(h.text || '');
      b.appendChild(el(doc, 'span', 'snippet', t.length > 160 ? t.slice(0, 160) + '…' : t));
      b.addEventListener('click', function () { onPick({ session_id: h.session_id }, h); });
      li.appendChild(b);
      list.appendChild(li);
    });
    box.appendChild(list);
  }

  /* Where is the hit inside the session text? The backend offsets count Unicode code
   * points (Python); JS strings count UTF-16 units, so convert, then verify. If that does
   * not match, fall back to a substring search. Returns UTF-16 [start, end) or null. */
  function locate(text, hit) {
    var chunk = String((hit && hit.text) || '');
    if (!chunk) { return null; }
    var s = hit.start_char, e = hit.end_char;
    if (typeof s === 'number' && typeof e === 'number' && s >= 0 && e > s) {
      var cps = Array.from(text);
      if (e <= cps.length && cps.slice(s, e).join('') === chunk) {
        var start = cps.slice(0, s).join('').length;
        return { start: start, end: start + chunk.length, how: 'offsets' };
      }
    }
    var i = text.indexOf(chunk);
    return i >= 0 ? { start: i, end: i + chunk.length, how: 'substring' } : null;
  }

  /* Fill `pre` with the verbatim text; wrap the hit in <mark>. Returns the mark or null. */
  function renderText(doc, pre, text, hit) {
    pre.replaceChildren();
    var loc = hit ? locate(text, hit) : null;
    if (!loc) { pre.appendChild(doc.createTextNode(text)); return null; }
    pre.appendChild(doc.createTextNode(text.slice(0, loc.start)));
    var m = el(doc, 'mark', 'hit-mark', text.slice(loc.start, loc.end));
    pre.appendChild(m);
    pre.appendChild(doc.createTextNode(text.slice(loc.end)));
    return m;
  }

  var api = {
    LABELS: LABELS, el: el, fmtTime: fmtTime, renderClients: renderClients,
    renderTimeline: renderTimeline, renderHits: renderHits, locate: locate,
    renderText: renderText
  };
  root.MemoryViewer = api;

  // ─── page wiring (browser only) ───────────────────────────────────────────
  function init(doc, win) {
    var $ = function (id) { return doc.getElementById(id); };
    var store = win.sessionStorage;
    var current = { client: null };

    function show(id) {
      ['login', 'clients', 'client', 'session'].forEach(function (s) { $(s).hidden = s !== id; });
      $('logout').hidden = id === 'login';
    }
    function status(msg) { $('status').textContent = msg || ''; }
    function token() { return store.getItem(TOKEN_KEY) || ''; }

    function call(path, body) {
      var opts = {
        method: body ? 'POST' : 'GET',
        headers: { 'Authorization': 'Bearer ' + token(), 'Accept': 'application/json' },
        credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer'
      };
      if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
      return win.fetch(path, opts).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (r.status === 401) { store.removeItem(TOKEN_KEY); show('login'); }
          if (!r.ok) { throw new Error(d.error || ('HTTP ' + r.status)); }
          return d;
        });
      });
    }
    function fail(e) { status('出错：' + (e && e.message ? e.message : String(e))); }

    function loadClients() {
      status('加载中…');
      return call('/ui/api/clients').then(function (d) {
        status('');
        show('clients');
        renderClients(doc, $('client-list'), d.clients || [], openClient);
      }).catch(fail);
    }

    function openClient(c) {
      status('加载中…');
      return call('/ui/api/clients/' + encodeURIComponent(c.client_id) + '/sessions').then(function (d) {
        status('');
        current.client = d.client || c;
        $('client-name').textContent = current.client.display_name || '';
        $('hits').replaceChildren();
        $('q').value = '';
        show('client');
        renderTimeline(doc, $('timeline'), d.sessions || [], openSession);
      }).catch(fail);
    }

    function openSession(s, hit) {
      status('加载中…');
      var cid = encodeURIComponent(current.client.client_id);
      return call('/ui/api/clients/' + cid + '/sessions/' + encodeURIComponent(s.session_id)).then(function (d) {
        status('');
        var meta = $('session-meta');
        meta.replaceChildren();
        meta.appendChild(el(doc, 'span', 'when', fmtTime(d.occurred_at)));
        meta.appendChild(label(doc, d.source_type));
        meta.appendChild(el(doc, 'span', 'source', d.source || '—'));
        meta.appendChild(el(doc, 'span', 'chars', String(d.char_count) + ' 字'));
        show('session');
        var m = renderText(doc, $('session-text'), String(d.text || ''), hit);
        $('session-note').textContent = hit ? (m ? '高亮处为检索命中的片段。' : '未能在原文中定位该片段。') : '';
        if (m && m.scrollIntoView) { m.scrollIntoView({ block: 'center' }); }
      }).catch(fail);
    }

    $('login-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var t = $('token').value.trim();
      $('token').value = '';
      if (!t) { return; }
      store.setItem(TOKEN_KEY, t);
      loadClients();
    });
    $('logout').addEventListener('click', function () {
      store.removeItem(TOKEN_KEY);
      status('已清除令牌');
      show('login');
    });
    $('back-clients').addEventListener('click', loadClients);
    $('back-client').addEventListener('click', function () { show('client'); });
    $('search-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var q = $('q').value.trim();
      if (!q) { return; }
      status('检索中…');
      var cid = encodeURIComponent(current.client.client_id);
      call('/ui/api/clients/' + cid + '/recall', { query: q, k: parseInt($('k').value, 10) }).then(function (d) {
        status('');
        renderHits(doc, $('hits'), d.results || [], openSession);
      }).catch(fail);
    });

    if (token()) { loadClients(); } else { show('login'); }
  }

  if (root.document && root.document.getElementById && root.document.getElementById('app-root')) {
    init(root.document, root);
  }
})(typeof window !== 'undefined' ? window : globalThis);
