// Runs app.js's render functions against a minimal fake DOM, with XSS payloads in every
// client-controlled field. The fake DOM THROWS on innerHTML/outerHTML/insertAdjacentHTML,
// so any HTML parsing path fails loudly. Usage: node ui_dom_check.js <path/to/app.js>
// Prints one JSON object; exits non-zero on any failed check.
'use strict';
const fs = require('fs');
const vm = require('vm');

const created = [];          // every tag name createElement was asked for
function forbid(name) {
  return { get() { throw new Error('forbidden read ' + name); },
           set() { throw new Error('forbidden write ' + name); } };
}
class Node_ {
  constructor(tag) { this.tagName = tag; this.children = []; this._text = ''; this.className = ''; }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = cs; this._text = ''; }
  addEventListener() {}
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
const fails = [];
const check = (ok, what) => { if (!ok) fails.push(what); };
const walk = (n, f) => { f(n); n.children.forEach((c) => walk(c, f)); };

// clients list: payload in display_name and status
const ul = new Node_('ul');
MV.renderClients(doc, ul, [{ client_id: 'a', display_name: P1 + P2, status: P2, created_at: '2026-12-01T10:00:00' }], () => {});
check(ul.textContent.includes(P1 + P2), 'display_name shown verbatim as text');

// timeline: payload in source and an unknown source_type
const ol = new Node_('ol');
MV.renderTimeline(doc, ol, [{ session_id: 's', occurred_at: '2026-12-01T09:00:00', source_type: P1, source: P2, char_count: 3 }], () => {});
check(ol.textContent.includes(P2) && ol.textContent.includes(P1), 'source/source_type as text');

// recall hits: payload in chunk text and source
const box = new Node_('div');
MV.renderHits(doc, box, [{ session_id: 's', text: P2, source: P1, source_type: 'client_conversation', occurred_at: 'x' }], () => {});
check(box.textContent.includes(P2) && box.textContent.includes(P1), 'hit text as text');

// verbatim session with highlight: payload inside the highlighted chunk and around it
const text = 'A ' + P1 + ' 中文😀 ' + P2 + ' tail';
const pre = new Node_('pre');
const chunk = P2;
const cpStart = Array.from(text).length - Array.from(P2 + ' tail').length;
const m = MV.renderText(doc, pre, text, { text: chunk, start_char: cpStart, end_char: cpStart + Array.from(chunk).length });
check(m && m.tagName === 'mark' && m.textContent === P2, 'mark wraps the payload as text');
check(pre.textContent === text, 'full text round-trips verbatim');

// no element other than the renderer's own tags was ever created
const allowed = new Set(['li', 'button', 'span', 'ol', 'p', 'mark']);
const bad = created.filter((t) => !allowed.has(t));
check(bad.length === 0, 'unexpected elements created: ' + bad.join(','));
// no node anywhere is a script/img
[ul, ol, box, pre].forEach((r) => walk(r, (n) => check(n.tagName !== 'script' && n.tagName !== 'img', 'script/img node')));
check(sandbox.__pwned === undefined, 'payload executed');

// locate(): code-point offsets (astral char before the hit), substring fallback, miss
const t2 = '😀😀abc目标def';
const viaOff = MV.locate(t2, { text: '目标', start_char: 5, end_char: 7 });
check(viaOff && viaOff.how === 'offsets' && t2.slice(viaOff.start, viaOff.end) === '目标', 'offsets path (code points)');
const viaSub = MV.locate(t2, { text: '目标', start_char: 0, end_char: 2 });
check(viaSub && viaSub.how === 'substring' && t2.slice(viaSub.start, viaSub.end) === '目标', 'substring fallback on bad offsets');
const noOff = MV.locate(t2, { text: 'def' });
check(noOff && noOff.how === 'substring', 'substring when offsets absent');
check(MV.locate(t2, { text: 'zzz', start_char: 0, end_char: 3 }) === null, 'miss gives null');
const pre2 = new Node_('pre');
check(MV.renderText(doc, pre2, t2, { text: 'zzz' }) === null && pre2.textContent === t2, 'miss renders plain text');

process.stdout.write(JSON.stringify({ fails, created: created.length }) + '\n');
process.exit(fails.length ? 1 : 0);
