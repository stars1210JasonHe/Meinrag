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
      if (h.via === 'fact') { head.appendChild(el(doc, 'span', 'badge s-via', '经事实加入')); }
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

  // ─── P2: facts, fact timeline, open items, relationship graph ──────────────
  var FACT_TYPES = {
    client_statement: '客户陈述', lawyer_opinion: '律师意见',
    deadline_todo: '期限/待办', document: '文件'
  };
  var STATUSES = {
    active: ['有效', 's-active'], superseded: ['已被取代', 's-superseded'],
    open: ['待办', 's-open'], done: ['已完成', 's-done']
  };
  var ROLES = { client: '客户', lawyer: '律师', assistant: '助手', unknown: '未知' };
  var NO_FACTS = '尚未抽取事实';

  function lookup(map, key) {
    return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
  }
  function str(v) { return v === undefined || v === null ? '' : String(v); }
  function clip(s, n) { s = str(s); return s.length > n ? s.slice(0, n) + '…' : s; }

  function statusBadge(doc, st) {
    var s = lookup(STATUSES, st) || [str(st) || '未知', 's-other'];
    return el(doc, 'span', 'badge ' + s[1], s[0]);
  }

  /* The hit object renderText()/locate() expect, for a fact's (or graph node's) quote.
   * quote_start/quote_end are code-point offsets into the session text, like a recall
   * chunk's start_char/end_char, so the same conversion and fallback apply. */
  function factHit(f) {
    return { text: str(f && f.quote), start_char: f && f.quote_start, end_char: f && f.quote_end };
  }

  /* One fact as a clickable card: type, status, speaker role, dates, text, quote. */
  function factBody(doc, b, f) {
    var head = el(doc, 'span', 'fact-head');
    head.appendChild(el(doc, 'span', 'ftype', lookup(FACT_TYPES, f.fact_type) || str(f.fact_type) || '未知类型'));
    head.appendChild(statusBadge(doc, f.status));
    head.appendChild(el(doc, 'span', 'role', '说话人：' + (lookup(ROLES, f.speaker_role) || str(f.speaker_role) || '未知')));
    head.appendChild(el(doc, 'span', 'when', '陈述于 ' + fmtTime(f.stated_at)));
    if (f.event_date) { head.appendChild(el(doc, 'span', 'when', '事件日期 ' + str(f.event_date))); }
    if (f.due_date) { head.appendChild(el(doc, 'span', 'when', '期限 ' + str(f.due_date))); }
    b.appendChild(head);
    b.appendChild(el(doc, 'span', 'fact-text', f.text));
    b.appendChild(el(doc, 'span', 'quote', '原文：' + clip(f.quote, 200)));
  }

  function factCard(doc, f, onPick, cls, prefix) {
    var li = el(doc, 'li', 'fact' + (cls ? ' ' + cls : ''));
    if (prefix) { li.appendChild(prefix); }
    var b = el(doc, 'button', 'fact-btn');
    b.type = 'button';
    factBody(doc, b, f);
    b.addEventListener('click', function () { onPick(f); });
    li.appendChild(b);
    return li;
  }

  function emptyFacts(doc, box, extra) {
    box.replaceChildren();
    box.appendChild(el(doc, 'p', 'empty', NO_FACTS));
    box.appendChild(el(doc, 'p', 'hint', extra || '可能是尚未运行抽取，或后端未开启事实抽取。'));
  }

  function droppedNote(doc, box, n) {
    if (typeof n === 'number' && n > 0) {
      box.appendChild(el(doc, 'p', 'hint', n + ' 条事实的原文引语核对未通过，已隐藏。'));
    }
  }

  /* reasons: { 'newerId|olderId': reason } from the graph's supersedes edges. */
  function supersedeReasons(graph) {
    var out = Object.create(null);
    ((graph && graph.edges) || []).forEach(function (e) {
      if (e && e.kind === 'supersedes') {
        out[str(e.source).replace(/^fact:/, '') + '|' + str(e.target).replace(/^fact:/, '')] = e.reason;
      }
    });
    return out;
  }

  /* Group facts into supersession chains, newest first. A chain starts at a fact that
   * supersedes something and is superseded by nothing; each step goes to an older fact.
   * Returns { chains: [[{fact, depth, reason}]], rest: [fact] }; every fact appears once. */
  function buildChains(facts, reasons) {
    var byId = Object.create(null);
    facts.forEach(function (f) { byId[str(f.fact_id)] = f; });
    var used = Object.create(null);
    var chains = [];
    function walk(f, depth, reason, out) {
      var id = str(f.fact_id);
      if (used[id]) { return; }
      used[id] = true;
      out.push({ fact: f, depth: depth, reason: reason });
      (f.supersedes || []).forEach(function (oid) {
        var o = byId[str(oid)];
        if (o) {
          var r = reasons ? reasons[id + '|' + str(oid)] : undefined;
          walk(o, depth + 1, r === undefined ? null : r, out);
        }
      });
    }
    facts.forEach(function (f) {
      var newer = (f.superseded_by || []).filter(function (x) { return byId[str(x)]; });
      var older = (f.supersedes || []).filter(function (x) { return byId[str(x)]; });
      if (!newer.length && older.length) {
        var out = [];
        walk(f, 0, null, out);
        if (out.length > 1) { chains.push(out); }
      }
    });
    var rest = facts.filter(function (f) { return !used[str(f.fact_id)]; });
    return { chains: chains, rest: rest };
  }

  function renderFacts(doc, box, data, reasons, onPick) {
    var facts = (data && data.facts) || [];
    if (!facts.length) { emptyFacts(doc, box); droppedNote(doc, box, data && data.dropped_at_read); return; }
    box.replaceChildren();
    droppedNote(doc, box, data.dropped_at_read);
    var g = buildChains(facts, reasons);
    if (g.chains.length) {
      box.appendChild(el(doc, 'h4', 'sub-h', '更替链（新的在上，取代下面较旧的）'));
      g.chains.forEach(function (chain) {
        var ol = el(doc, 'ol', 'chain');
        chain.forEach(function (step) {
          if (step.depth > 0) {
            var arrow = el(doc, 'li', 'chain-step');
            arrow.appendChild(el(doc, 'span', 'arrow', '↑ 取代了下面这条'));
            arrow.appendChild(el(doc, 'span', 'reason', '原因：' + (step.reason === null ? '（未取得）' : str(step.reason))));
            ol.appendChild(arrow);
          }
          ol.appendChild(factCard(doc, step.fact, onPick, step.depth > 0 ? 'older' : 'newest'));
        });
        box.appendChild(ol);
      });
      box.appendChild(el(doc, 'h4', 'sub-h', '其他事实'));
    }
    var ul = el(doc, 'ol', 'facts');
    if (!g.rest.length) { ul.appendChild(el(doc, 'li', 'empty', '（无）')); }
    g.rest.forEach(function (f) { ul.appendChild(factCard(doc, f, onPick)); });
    box.appendChild(ul);
  }

  function renderFactTimeline(doc, box, data, onPick) {
    var items = (data && data.items) || [];
    if (!items.length) { emptyFacts(doc, box); droppedNote(doc, box, data && data.dropped_at_read); return; }
    box.replaceChildren();
    droppedNote(doc, box, data.dropped_at_read);
    box.appendChild(el(doc, 'p', 'hint', '按事件日期排序；没有事件日期的按陈述日期。事件日期由抽取模型给出，未经核实。'));
    var ol = el(doc, 'ol', 'facts');
    items.forEach(function (it) {
      var basis = it.time_basis === 'event_date' ? '依据：事件日期'
        : it.time_basis === 'stated_at' ? '依据：陈述日期' : '依据：' + (str(it.time_basis) || '未知');
      var when = el(doc, 'span', 'tl-when');
      when.appendChild(el(doc, 'span', 'tl-date', str(it.time)));
      when.appendChild(el(doc, 'span', 'basis', basis));
      ol.appendChild(factCard(doc, it, onPick, 'tl', when));
    });
    box.appendChild(ol);
  }

  function renderOpenItems(doc, box, data, onPick) {
    var items = (data && data.items) || [];
    box.replaceChildren();
    droppedNote(doc, box, data && data.dropped_at_read);
    if (!items.length) {
      box.appendChild(el(doc, 'p', 'empty', '没有未完成的待办'));
      box.appendChild(el(doc, 'p', 'hint', '如果' + NO_FACTS + '，这里也是空的。'));
      return;
    }
    var ol = el(doc, 'ol', 'facts');
    items.forEach(function (f) {
      var due = el(doc, 'span', 'due', f.due_date ? '期限：' + str(f.due_date) : '无期限');
      ol.appendChild(factCard(doc, f, onPick, 'todo', due));
    });
    box.appendChild(ol);
  }

  /* Deterministic two-ring layout, no iteration (so it always terminates): facts on an
   * inner ring, entities on an outer ring with radial labels running outward from it. Facts are ordered
   * by the mean angle of the entities they mention, so most edges are short. Returns
   * { size, pos: {id: {x, y, angle}}, facts: [node], entities: [node] }; every position
   * lies inside [0, size] including the label run. */
  var G = { FACT_R: 6, ENT_R: 9, FACT_GAP: 16, ENT_GAP: 26, LABEL: 130, MARGIN: 12, LABEL_CHARS: 9 };

  function layoutGraph(nodes, edges) {
    var facts = [], ents = [], seen = Object.create(null);
    (nodes || []).forEach(function (n) {
      if (!n || typeof n.id !== 'string' || seen[n.id]) { return; }
      seen[n.id] = true;
      (n.kind === 'entity' ? ents : facts).push(n);
    });
    var TAU = 2 * Math.PI, nF = facts.length, nE = ents.length;
    var rF = Math.max(50, nF * G.FACT_GAP / TAU);
    var rE = nE ? Math.max(rF + 70, nE * G.ENT_GAP / TAU) : rF;
    var half = (nE ? rE + G.ENT_R + 6 + G.LABEL : rF + G.FACT_R) + G.MARGIN;
    var size = Math.ceil(2 * half);
    var pos = Object.create(null);
    var start = -Math.PI / 2;
    ents.forEach(function (e, i) {
      var a = start + TAU * i / nE;
      pos[e.id] = { x: half + rE * Math.cos(a), y: half + rE * Math.sin(a), angle: a };
    });
    var sx = Object.create(null), sy = Object.create(null);
    (edges || []).forEach(function (e) {
      if (!e || e.kind !== 'mentions') { return; }
      var p = pos[e.target];
      if (!p || !seen[e.source]) { return; }
      sx[e.source] = (sx[e.source] || 0) + Math.cos(p.angle);
      sy[e.source] = (sy[e.source] || 0) + Math.sin(p.angle);
    });
    var keyed = facts.map(function (f, i) {
      var k = (f.id in sx) ? Math.atan2(sy[f.id], sx[f.id]) : Infinity;
      if (k !== Infinity && k < start) { k += TAU; }
      return { f: f, k: k, i: i };
    });
    keyed.sort(function (a, b) { return a.k === b.k ? a.i - b.i : (a.k < b.k ? -1 : 1); });
    keyed.forEach(function (o, j) {
      var a = nF === 1 && !nE ? start : start + TAU * j / Math.max(nF, 1);
      var r = nF === 1 && !nE ? 0 : rF;
      pos[o.f.id] = { x: half + r * Math.cos(a), y: half + r * Math.sin(a), angle: a };
    });
    return { size: size, pos: pos, facts: keyed.map(function (o) { return o.f; }), entities: ents };
  }

  function svgEl(doc, ns, tag, attrs) {
    var e = doc.createElementNS(ns, tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, String(attrs[k])); });
    return e;
  }

  /* Draw the graph into an existing <svg> (its namespaceURI gives the SVG namespace, so
   * no namespace URL appears in this file). Labels and tooltips are text nodes only. */
  function renderGraph(doc, svg, data, onNode) {
    var ns = svg.namespaceURI;
    svg.replaceChildren();
    var nodes = (data && data.nodes) || [], edges = (data && data.edges) || [];
    var L = layoutGraph(nodes, edges);
    svg.setAttribute('viewBox', '0 0 ' + L.size + ' ' + L.size);
    var gE = svgEl(doc, ns, 'g', { 'class': 'g-edges' });
    edges.forEach(function (e) {
      var a = e && L.pos[e.source], b = e && L.pos[e.target];
      if (!a || !b) { return; }
      var line = svgEl(doc, ns, 'line', {
        x1: a.x.toFixed(1), y1: a.y.toFixed(1), x2: b.x.toFixed(1), y2: b.y.toFixed(1),
        'class': e.kind === 'supersedes' ? 'edge-super' : 'edge-mention'
      });
      if (e.kind === 'supersedes') {
        var t = svgEl(doc, ns, 'title');
        t.textContent = '取代' + (e.reason ? '：' + str(e.reason) : '');
        line.appendChild(t);
      }
      gE.appendChild(line);
    });
    svg.appendChild(gE);
    var gN = svgEl(doc, ns, 'g', { 'class': 'g-nodes' });
    var all = L.entities.concat(L.facts);
    all.forEach(function (n) {
      var p = L.pos[n.id];
      var isEnt = n.kind === 'entity';
      var g = svgEl(doc, ns, 'g', { 'class': 'node ' + (isEnt ? 'n-entity' : 'n-fact s-' + str(n.status)), tabindex: 0 });
      g.appendChild(svgEl(doc, ns, 'circle', { cx: p.x.toFixed(1), cy: p.y.toFixed(1), r: isEnt ? G.ENT_R : G.FACT_R }));
      var title = svgEl(doc, ns, 'title');
      title.textContent = str(n.label);
      g.appendChild(title);
      if (isEnt) {
        // Radial label running outward from the node; flipped on the left half so it is
        // never upside down. Neighbours are >= ENT_GAP apart on the ring, so labels
        // (12px high) cannot overlap.
        var right = Math.cos(p.angle) >= 0;
        var off = G.ENT_R + 4;
        var deg = p.angle * 180 / Math.PI + (right ? 0 : 180);
        var t = svgEl(doc, ns, 'text', {
          x: (p.x + off * Math.cos(p.angle)).toFixed(1), y: (p.y + off * Math.sin(p.angle)).toFixed(1),
          'text-anchor': right ? 'start' : 'end', 'dominant-baseline': 'central', 'class': 'n-label',
          transform: 'rotate(' + deg.toFixed(1) + ' ' + (p.x + off * Math.cos(p.angle)).toFixed(1) + ' ' +
            (p.y + off * Math.sin(p.angle)).toFixed(1) + ')'
        });
        t.textContent = clip(n.label, G.LABEL_CHARS);
        g.appendChild(t);
      }
      g.addEventListener('click', function () { onNode(n); });
      g.addEventListener('keydown', function (ev) { if (ev && (ev.key === 'Enter' || ev.key === ' ')) { onNode(n); } });
      gN.appendChild(g);
    });
    svg.appendChild(gN);
    return L;
  }

  /* A graph node -> the fact fields factCard() shows. */
  function nodeAsFact(n) {
    return {
      fact_id: str(n.id).replace(/^fact:/, ''), session_id: n.session_id, fact_type: n.fact_type,
      status: n.status, speaker_role: n.speaker_role, stated_at: n.stated_at, text: n.label,
      quote: n.quote, quote_start: n.quote_start, quote_end: n.quote_end
    };
  }

  /* Detail panel for a clicked node: a fact shows itself; an entity shows its facts. */
  function renderNodeDetail(doc, box, node, data, onPick) {
    box.replaceChildren();
    if (!node) { return; }
    var byId = Object.create(null);
    ((data && data.nodes) || []).forEach(function (n) { if (n && typeof n.id === 'string') { byId[n.id] = n; } });
    var ol = el(doc, 'ol', 'facts');
    if (node.kind === 'entity') {
      box.appendChild(el(doc, 'h4', 'sub-h', '实体：' + str(node.label)));
      if (node.aliases && node.aliases.length) {
        box.appendChild(el(doc, 'p', 'hint', '别名：' + node.aliases.map(str).join('、')));
      }
      var n = 0;
      ((data && data.edges) || []).forEach(function (e) {
        if (e && e.kind === 'mentions' && e.target === node.id && byId[e.source]) {
          ol.appendChild(factCard(doc, nodeAsFact(byId[e.source]), onPick));
          n += 1;
        }
      });
      if (!n) { ol.appendChild(el(doc, 'li', 'empty', '（没有关联事实）')); }
    } else {
      box.appendChild(el(doc, 'h4', 'sub-h', '事实'));
      ol.appendChild(factCard(doc, nodeAsFact(node), onPick));
    }
    box.appendChild(ol);
  }

  var api = {
    LABELS: LABELS, el: el, fmtTime: fmtTime, renderClients: renderClients,
    renderTimeline: renderTimeline, renderHits: renderHits, locate: locate,
    renderText: renderText,
    FACT_TYPES: FACT_TYPES, STATUSES: STATUSES, ROLES: ROLES, NO_FACTS: NO_FACTS, G: G,
    factHit: factHit, supersedeReasons: supersedeReasons, buildChains: buildChains,
    renderFacts: renderFacts, renderFactTimeline: renderFactTimeline,
    renderOpenItems: renderOpenItems, layoutGraph: layoutGraph, renderGraph: renderGraph,
    renderNodeDetail: renderNodeDetail, emptyFacts: emptyFacts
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
          if (!r.ok) { var err = new Error(d.error || ('HTTP ' + r.status)); err.status = r.status; throw err; }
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
        current.p2 = {};
        show('client');
        pickTab('sessions');
        renderTimeline(doc, $('timeline'), d.sessions || [], openSession);
      }).catch(fail);
    }

    function openSession(s, hit, what) {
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
        var found = what === 'fact' ? '高亮处为该事实的原文引语。' : '高亮处为检索命中的片段。';
        $('session-note').textContent = hit ? (m ? found : '未能在原文中定位该片段。') : '';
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
      var body = { query: q, k: parseInt($('k').value, 10) };
      var req = $('mode').value === 'recall-c'
        ? call('/ui/api/clients/' + cid + '/recall-c', body)
        : call('/ui/api/clients/' + cid + '/recall', body);
      req.then(function (d) {
        status('');
        renderHits(doc, $('hits'), d.results || [], openSession);
      }).catch(function (e) {
        if (e && e.status === 404 && $('mode').value === 'recall-c') {
          status('');
          $('hits').replaceChildren(el(doc, 'p', 'hint', '检索 C 不可用（后端未开启 P2 或' + NO_FACTS + '）。'));
          return;
        }
        fail(e);
      });
    });

    // ─── P2 tabs ──────────────────────────────────────────────────────────────
    var TABS = ['sessions', 'facts', 'ftimeline', 'open', 'graph'];
    function pickTab(name) {
      TABS.forEach(function (t) {
        $('tab-' + t).hidden = t !== name;
        $('tabbtn-' + t).setAttribute('aria-selected', t === name ? 'true' : 'false');
      });
      if (name !== 'sessions') { loadTab(name); }
    }
    function openFact(f) { return openSession({ session_id: f.session_id }, factHit(f), 'fact'); }
    function p2fail(box, name) {
      return function (e) {
        status('');
        if (e && e.status === 404) { emptyFacts(doc, box, '后端未开启事实功能，或' + NO_FACTS + '。'); return; }
        current.p2[name] = false;         // a real error may be retried by clicking the tab again
        fail(e);
      };
    }
    function loadTab(name) {
      if (!current.client || current.p2[name]) { return; }
      current.p2[name] = true;            // load once per client; reopening the client reloads
      var cid = encodeURIComponent(current.client.client_id);
      status('加载中…');
      if (name === 'facts') {
        var box = $('facts-box');
        var graph = call('/ui/api/clients/' + cid + '/graph').catch(function () { return null; });
        return call('/ui/api/clients/' + cid + '/facts').then(function (d) {
          return graph.then(function (g) {
            status('');
            renderFacts(doc, box, d, g ? supersedeReasons(g) : null, openFact);
          });
        }).catch(p2fail(box, name));
      }
      if (name === 'ftimeline') {
        return call('/ui/api/clients/' + cid + '/timeline').then(function (d) {
          status('');
          renderFactTimeline(doc, $('ftimeline-box'), d, openFact);
        }).catch(p2fail($('ftimeline-box'), name));
      }
      if (name === 'open') {
        return call('/ui/api/clients/' + cid + '/open-items').then(function (d) {
          status('');
          renderOpenItems(doc, $('open-box'), d, openFact);
        }).catch(p2fail($('open-box'), name));
      }
      if (name === 'graph') {
        var gbox = $('graph-empty');
        $('node-detail').replaceChildren();
        return call('/ui/api/clients/' + cid + '/graph').then(function (d) {
          status('');
          var has = d && d.nodes && d.nodes.length;
          $('graph-wrap').hidden = !has;
          if (!has) { emptyFacts(doc, gbox); return; }
          gbox.replaceChildren();
          renderGraph(doc, $('graph-svg'), d, function (n) {
            renderNodeDetail(doc, $('node-detail'), n, d, openFact);
          });
        }).catch(function (e) {
          $('graph-wrap').hidden = true;
          p2fail(gbox, name)(e);
        });
      }
    }
    TABS.forEach(function (t) {
      $('tabbtn-' + t).addEventListener('click', function () { pickTab(t); });
    });

    if (token()) { loadClients(); } else { show('login'); }
  }

  if (root.document && root.document.getElementById && root.document.getElementById('app-root')) {
    init(root.document, root);
  }
})(typeof window !== 'undefined' ? window : globalThis);
