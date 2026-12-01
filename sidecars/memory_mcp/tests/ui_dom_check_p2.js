// P2 views (facts, fact timeline, open items, graph, node detail, recall-c hits) run in a
// minimal fake DOM with XSS payloads in every client-controlled field: fact text, quotes,
// entity names and aliases, supersession reasons, dates, enum fields. The fake DOM THROWS
// on innerHTML/outerHTML/insertAdjacentHTML/document.write, and records every attribute
// set on an SVG node. Also checks the fact -> session highlight (code-point offsets with a
// duplicate quote) and the graph layout bounds for 0, 1, 100 and 60+30 nodes.
// Usage: node ui_dom_check_p2.js <path/to/app.js>   Prints one JSON object; exits non-zero
// on any failed check.
'use strict';
const fs = require('fs');
const vm = require('vm');

const SVG_NS = 'urn:test:svg-namespace';   // whatever the <svg> element reports
const created = [];                         // "tag" or "ns:tag" for every element made
const attrsSet = [];                        // [name, value] for every setAttribute
function forbid(name) {
  return { get() { throw new Error('forbidden read ' + name); },
           set() { throw new Error('forbidden write ' + name); } };
}
class Node_ {
  constructor(tag, ns) {
    this.tagName = tag; this.namespaceURI = ns || null; this.children = []; this._text = '';
    this.className = ''; this.attrs = {}; this.listeners = {};
  }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...cs) {
    cs.forEach((c) => { if (!(c instanceof Node_)) throw new Error('replaceChildren non-node: ' + String(c)); });
    this.children = cs; this._text = '';
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  fire(type, ev) { (this.listeners[type] || []).forEach((f) => f(ev || {})); }
  setAttribute(k, v) { attrsSet.push([String(k), String(v)]); this.attrs[String(k)] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() {
    return this.tagName === '#text' ? this._text
      : this._text + this.children.map((c) => c.textContent).join('');
  }
}
for (const p of ['innerHTML', 'outerHTML']) Object.defineProperty(Node_.prototype, p, forbid(p));
Node_.prototype.insertAdjacentHTML = () => { throw new Error('forbidden insertAdjacentHTML'); };
const doc = {
  createElement(tag) { created.push(String(tag).toLowerCase()); return new Node_(String(tag).toLowerCase()); },
  createElementNS(ns, tag) {
    if (ns !== SVG_NS) throw new Error('createElementNS with a namespace other than the svg element\'s: ' + ns);
    created.push('svg:' + tag); return new Node_(String(tag), ns);
  },
  createTextNode(t) { const n = new Node_('#text'); n._text = String(t); return n; },
  write() { throw new Error('forbidden document.write'); },
};

const sandbox = { globalThis: null, console };
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
const MV = sandbox.MemoryViewer;

const P1 = '<script>window.__pwned=1</script>';
const P2 = '<img src=x onerror="window.__pwned=2">';
const PX = P1 + P2;
const fails = [];
const check = (ok, what) => { if (!ok) fails.push(what); };
const walk = (n, f) => { f(n); n.children.forEach((c) => walk(c, f)); };
const find = (root, pred) => { const out = []; walk(root, (n) => { if (pred(n)) out.push(n); }); return out; };
const roots = [];

// ── facts: payloads everywhere, plus a 3-step supersession chain C -> B -> A ──────────
const mk = (id, extra) => Object.assign({
  fact_id: id, session_id: 'S1', fact_type: 'client_statement', text: 'T' + id + PX,
  speaker: PX, speaker_role: 'client', source_type: 'client_conversation',
  stated_at: '2026-12-01T09:00:00' + PX, event_date: 'E' + PX, due_date: 'D' + PX,
  status: 'active', subject: PX, exclusive: true, quote: 'Q' + id + PX, quote_start: 0,
  quote_end: 3, supersedes: [], superseded_by: [], entities: [PX], extractor: {},
}, extra || {});
const A = mk('A', { status: 'superseded', superseded_by: ['B'] });
const B = mk('B', { status: 'superseded', supersedes: ['A'], superseded_by: ['C'] });
const C = mk('C', { supersedes: ['B'] });
const H = mk('H', { fact_type: PX, status: PX, speaker_role: PX });   // hostile enums
const facts = { client_id: 'c', dropped_at_read: 2, facts: [A, B, C, H] };
const graphForReasons = { edges: [
  { source: 'fact:C', target: 'fact:B', kind: 'supersedes', reason: 'RC' + PX },
  { source: 'fact:B', target: 'fact:A', kind: 'supersedes', reason: 'RB' + P2 },
  { source: 'fact:C', target: 'entity:e', kind: 'mentions', reason: null }] };
const reasons = MV.supersedeReasons(graphForReasons);
check(reasons['C|B'] === 'RC' + PX && reasons['B|A'] === 'RB' + P2, 'reasons keyed newer|older');
const picked = [];
const fbox = new Node_('div'); roots.push(fbox);
MV.renderFacts(doc, fbox, facts, reasons, (f) => picked.push(f));
const ftxt = fbox.textContent;
for (const s of ['TA' + PX, 'QC' + PX, 'RC' + PX, 'RB' + P2, 'E' + PX, 'D' + PX, PX]) {
  check(ftxt.includes(s), 'facts view shows as text: ' + s.slice(0, 8));
}
check(ftxt.includes('2026-12-01 09:00'), 'stated_at shown (fmtTime)');
check(ftxt.includes('2 条'), 'dropped_at_read shown');
for (const zh of ['客户陈述', '已被取代', '有效', '说话人：客户']) check(ftxt.includes(zh), 'label ' + zh);
const chains = find(fbox, (n) => n.className === 'chain');
check(chains.length === 1, 'one chain block');
if (chains.length) {
  const t = chains[0].textContent;
  const iC = t.indexOf('TC'), iRC = t.indexOf('RC'), iB = t.indexOf('TB'), iRB = t.indexOf('RB'), iA = t.indexOf('TA');
  check(iC >= 0 && iC < iRC && iRC < iB && iB < iRB && iRB < iA, 'chain order newest -> reason -> older');
  check(!t.includes('TH'), 'unrelated fact not in the chain');
}
check(find(fbox, (n) => n.tagName === 'button').length === 4, 'each fact rendered once');
const btnC = find(fbox, (n) => n.tagName === 'button' && n.textContent.startsWith('客户陈述') && n.textContent.includes('TC'));
if (btnC.length) { btnC[0].fire('click'); }
check(picked.length === 1 && picked[0] === C, 'clicking a fact passes that fact');
// reasons missing (graph call failed) -> chain still shown, reason marked unavailable
const fbox2 = new Node_('div'); roots.push(fbox2);
MV.renderFacts(doc, fbox2, facts, null, () => {});
check(fbox2.textContent.includes('（未取得）'), 'missing reason marked');
// a supersession cycle must not loop forever, and every fact still appears once
const X = mk('X', { supersedes: ['Y'], superseded_by: ['Y'] }), Y = mk('Y', { supersedes: ['X'], superseded_by: ['X'] });
const fbox3 = new Node_('div'); roots.push(fbox3);
MV.renderFacts(doc, fbox3, { facts: [X, Y] }, {}, () => {});
check(find(fbox3, (n) => n.tagName === 'button').length === 2, 'cycle: each fact once');

// ── empty states ─────────────────────────────────────────────────────────────────
for (const [fn, data] of [['renderFacts', { facts: [] }], ['renderFactTimeline', { items: [] }],
                          ['renderFacts', {}], ['renderFactTimeline', null]]) {
  const b = new Node_('div');
  if (fn === 'renderFacts') MV.renderFacts(doc, b, data, null, () => {}); else MV.renderFactTimeline(doc, b, data, () => {});
  check(b.textContent.includes(MV.NO_FACTS) && !b.textContent.includes('出错'), 'empty state: ' + fn);
}
const eo = new Node_('div'); MV.renderOpenItems(doc, eo, { items: [] }, () => {});
check(eo.textContent.includes('没有未完成的待办'), 'empty open items');

// ── fact timeline: date basis shown, payloads as text ────────────────────────────
const tl = new Node_('div'); roots.push(tl);
MV.renderFactTimeline(doc, tl, { dropped_at_read: 0, items: [
  Object.assign(mk('T1'), { time: '2026-01-02', time_basis: 'event_date' }),
  Object.assign(mk('T2'), { time: 'W' + PX, time_basis: 'stated_at' }),
  Object.assign(mk('T3'), { time: '2026-03-04', time_basis: PX })] }, () => {});
check(tl.textContent.includes('依据：事件日期') && tl.textContent.includes('依据：陈述日期'), 'time basis labels');
check(tl.textContent.includes('W' + PX) && tl.textContent.includes('依据：' + PX), 'timeline payloads as text');
const tlItems = find(tl, (n) => n.tagName === 'li');
check(tlItems.length === 3 && tlItems[0].textContent.indexOf('2026-01-02') === 0, 'date leads each item, in given order');

// ── open items: due date ─────────────────────────────────────────────────────────
const oi = new Node_('div'); roots.push(oi);
MV.renderOpenItems(doc, oi, { dropped_at_read: 0, items: [
  mk('O1', { fact_type: 'deadline_todo', status: 'open', due_date: '2026-12-24' + PX }),
  mk('O2', { fact_type: 'deadline_todo', status: 'open', due_date: null })] }, () => {});
check(oi.textContent.includes('期限：2026-12-24' + PX) && oi.textContent.includes('无期限'), 'due dates');

// ── recall-c hits: a passage added via facts is labelled ─────────────────────────
const hb = new Node_('div'); roots.push(hb);
MV.renderHits(doc, hb, [{ session_id: 's', text: PX, source: PX, source_type: 'client_conversation', occurred_at: 'x', via: 'fact', fact_ids: [PX] }], () => {});
check(hb.textContent.includes('经事实加入') && hb.textContent.includes(PX), 'recall-c via=fact badge');

// ── graph: hostile labels/aliases/reasons, SVG built with createElementNS ────────
const gdata = { client_id: 'c', nodes: [
  { id: 'fact:F1', kind: 'fact', label: 'GF1' + PX, session_id: 'S1', quote: 'q1', quote_start: 0, quote_end: 2, fact_type: 'client_statement', status: 'active', speaker_role: 'client', stated_at: '2026-12-01T09:00:00' },
  { id: 'fact:F2', kind: 'fact', label: 'GF2' + PX, session_id: 'S1', quote: 'q2', quote_start: 2, quote_end: 4, fact_type: 'lawyer_opinion', status: 'superseded', speaker_role: PX, stated_at: PX },
  { id: 'entity:E1', kind: 'entity', label: PX, aliases: ['AL' + PX], session_id: 'S1', quote: 'e', quote_start: 0, quote_end: 1 },
  { id: 'entity:E2', kind: 'entity', label: 'E2', aliases: [], session_id: 'S1', quote: 'e', quote_start: 0, quote_end: 1 }],
  edges: [{ source: 'fact:F1', target: 'fact:F2', kind: 'supersedes', reason: 'GR' + PX },
          { source: 'fact:F1', target: 'entity:E1', kind: 'mentions', reason: null },
          { source: 'fact:F2', target: 'entity:E1', kind: 'mentions', reason: null },
          { source: 'fact:F9', target: 'entity:E1', kind: 'mentions', reason: null }] };
const svg = new Node_('svg', SVG_NS); roots.push(svg);
const clicked = [];
const L = MV.renderGraph(doc, svg, gdata, (n) => clicked.push(n));
check(/^0 0 \d+ \d+$/.test(svg.getAttribute('viewBox') || ''), 'viewBox set');
const gtxt = svg.textContent;
check(gtxt.includes('GF1' + PX) && gtxt.includes('GR' + PX), 'graph titles as text');
check(find(svg, (n) => n.tagName === 'text').length === 2, 'one label per entity');
check(find(svg, (n) => n.tagName === 'circle').length === 4, 'one circle per node');
check(find(svg, (n) => n.tagName === 'line').length === 3, 'edges to unknown nodes skipped');
check(attrsSet.every(([k, v]) => !/^on/i.test(k) && !/href|style/i.test(k) && !/[<>"]/.test(v)), 'no handler/href/style attribute, no markup in attribute values');
check(attrsSet.filter(([k]) => k === 'transform').every(([, v]) => /^rotate\(-?[\d.]+ -?[\d.]+ -?[\d.]+\)$/.test(v)), 'label transforms are numeric rotations');
const entG = find(svg, (n) => n.tagName === 'g' && /n-entity/.test(n.getAttribute('class') || ''));
check(entG.length === 2, 'entity groups');
const e1 = entG.find((g) => g.textContent.includes('AL') || g.textContent.startsWith(PX));
if (e1) { e1.fire('click'); }
check(clicked.length === 1 && clicked[0].id === 'entity:E1', 'clicking a node passes the node');
const det = new Node_('div'); roots.push(det);
const detPicked = [];
MV.renderNodeDetail(doc, det, gdata.nodes[2], gdata, (f) => detPicked.push(f));
check(det.textContent.includes('实体：' + PX) && det.textContent.includes('AL' + PX), 'entity detail as text');
const detBtns = find(det, (n) => n.tagName === 'button');
check(detBtns.length === 2 && det.textContent.includes('GF1') && det.textContent.includes('GF2'), 'entity shows its facts');
if (detBtns.length) { detBtns[0].fire('click'); }
check(detPicked.length === 1 && detPicked[0].session_id === 'S1' && detPicked[0].quote === 'q1'
      && detPicked[0].quote_start === 0 && detPicked[0].quote_end === 2, 'node fact carries its quote offsets');
const det2 = new Node_('div'); roots.push(det2);
MV.renderNodeDetail(doc, det2, gdata.nodes[1], gdata, () => {});
check(det2.textContent.includes('GF2' + PX) && find(det2, (n) => n.tagName === 'button').length === 1, 'fact node detail');

// ── fact click -> session highlight: code-point offsets, quote also earlier in text ──
const Q = '目标' + P2;
const text = '😀' + Q + ' 中间 😀😀 ' + Q + ' tail';
const cps = Array.from(text);
const qcp = Array.from(Q).length;
const second = cps.length - Array.from(' tail').length - qcp;           // code-point start of the 2nd copy
const f2 = mk('Z', { quote: Q, quote_start: second, quote_end: second + qcp });
const pre = new Node_('pre'); roots.push(pre);
const m = MV.renderText(doc, pre, text, MV.factHit(f2));
const utf16Second = text.lastIndexOf(Q);
check(m && m.tagName === 'mark' && m.textContent === Q, 'quote highlighted as text');
check(pre.children.length === 3 && pre.children[0].textContent.length === utf16Second, 'the SECOND copy is highlighted (offsets used, converted from code points)');
check(pre.textContent === text, 'session text round-trips');
const loc = MV.locate(text, MV.factHit(f2));
check(loc && loc.how === 'offsets', 'offset path taken');
const bad = MV.locate(text, MV.factHit(mk('W', { quote: Q, quote_start: 0, quote_end: qcp })));
check(bad && bad.how === 'substring' && bad.start === text.indexOf(Q), 'bad offsets -> substring fallback (first copy)');
check(MV.locate(text, MV.factHit(mk('V', { quote: 'nope', quote_start: 0, quote_end: 4 }))) === null, 'missing quote -> null');

// ── layout: terminates, all nodes (and labels) inside the viewBox ───────────────
function nodesOf(nf, ne) {
  const n = [];
  for (let i = 0; i < nf; i++) n.push({ id: 'fact:' + i, kind: 'fact', label: 'f' + i });
  for (let i = 0; i < ne; i++) n.push({ id: 'entity:' + i, kind: 'entity', label: '很长的实体名称' + i + PX });
  return n;
}
function edgesOf(nf, ne) {
  const e = [];
  if (!ne) return e;
  for (let i = 0; i < nf; i++) {
    e.push({ source: 'fact:' + i, target: 'entity:' + (i % ne), kind: 'mentions' });
    e.push({ source: 'fact:' + i, target: 'entity:' + ((i * 7 + 3) % ne), kind: 'mentions' });
    if (i) e.push({ source: 'fact:' + i, target: 'fact:' + (i - 1), kind: 'supersedes', reason: 'r' });
  }
  return e;
}
const layouts = {};
for (const [nf, ne] of [[0, 0], [1, 0], [0, 1], [100, 0], [0, 100], [70, 30], [60, 30]]) {
  const nodes = nodesOf(nf, ne);
  const t0 = Date.now();
  const lay = MV.layoutGraph(nodes, edgesOf(nf, ne));
  const ms = Date.now() - t0;
  const G = MV.G;
  const ids = Object.keys(lay.pos);
  check(ids.length === nf + ne, `layout ${nf}+${ne}: every node placed`);
  check(Number.isFinite(lay.size) && lay.size > 0, `layout ${nf}+${ne}: finite size`);
  let inside = true, minD = Infinity;
  const pts = [];
  for (const n of nodes) {
    const p = lay.pos[n.id];
    if (!p || !Number.isFinite(p.x) || !Number.isFinite(p.y)) { inside = false; continue; }
    const r = n.kind === 'entity' ? G.ENT_R : G.FACT_R;
    if (p.x - r < 0 || p.y - r < 0 || p.x + r > lay.size || p.y + r > lay.size) inside = false;
    if (n.kind === 'entity') {          // the radial label runs LABEL px further outward
      const run = G.ENT_R + 4 + G.LABEL;
      const ex = p.x + run * Math.cos(p.angle), ey = p.y + run * Math.sin(p.angle);
      if (ex < 0 || ey < 0 || ex > lay.size || ey > lay.size) inside = false;
    }
    pts.push([p.x, p.y, r]);
  }
  for (let i = 0; i < pts.length; i++) for (let j = i + 1; j < pts.length; j++) {
    const d = Math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) - pts[i][2] - pts[j][2];
    if (d < minD) minD = d;
  }
  check(inside, `layout ${nf}+${ne}: all nodes and labels inside the viewBox`);
  if (pts.length > 1) check(minD >= 2, `layout ${nf}+${ne}: no two nodes overlap (min gap ${minD.toFixed(1)})`);
  check(ms < 2000, `layout ${nf}+${ne}: fast (${ms} ms)`);
  layouts[`${nf}+${ne}`] = { size: lay.size, minGap: pts.length > 1 ? Number(minD.toFixed(1)) : null };
}
const big = new Node_('svg', SVG_NS);
MV.renderGraph(doc, big, { nodes: nodesOf(60, 30), edges: edgesOf(60, 30) }, () => {});
check(find(big, (n) => n.tagName === 'circle').length === 90, 'renderGraph draws 90 nodes');
const empty = new Node_('svg', SVG_NS);
MV.renderGraph(doc, empty, { nodes: [], edges: [] }, () => {});
check(find(empty, (n) => n.tagName === 'circle').length === 0, 'renderGraph with 0 nodes');

// ── global checks ────────────────────────────────────────────────────────────────
const allowed = new Set(['li', 'button', 'span', 'ol', 'p', 'mark', 'h4',
                         'svg:g', 'svg:line', 'svg:circle', 'svg:text', 'svg:title']);
const badTags = created.filter((t) => !allowed.has(t));
check(badTags.length === 0, 'unexpected elements created: ' + [...new Set(badTags)].join(','));
roots.forEach((r) => walk(r, (n) => check(!/^(script|img|iframe|object|a|foreignObject)$/i.test(n.tagName), 'dangerous node ' + n.tagName)));
check(sandbox.__pwned === undefined, 'payload executed');

process.stdout.write(JSON.stringify({ fails, created: created.length, layouts }) + '\n');
process.exit(fails.length ? 1 : 0);
