/* 音符编辑（MIDI 级）：把一条器乐轨的音符画成钢琴卷帘，改完只重渲染受影响的小节。 */
import { req } from './api.js';
import { openScore, refreshScore } from './score.js';

const NOTE_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
const LABEL = { flute: '长笛', sax: '萨克斯', erhu: '二胡', marimba: '马林巴',
  steeldrum: '钢鼓', piano: '钢琴', epiano: '电钢', rhodes: 'Rhodes',
  organ: '管风琴', cello: '大提琴', guitar: '吉他', ganjo: '班卓', cithara: '里拉',
  squidpipes: '风笛', tuba: '大号', bass: '电贝斯', drums: '鼓组' };

let host = null;          // 由 app.js 传进来的回调
let trackId = '';
let track = null;
let rec = null;           // 服务端返回的音符源
let sel = null;           // 选中的音 id
let viewT0 = 0;
let pxPerSec = 46;
let rowH = 13;
let dragging = null;
let audioEl = null;
let busy = false;
const pending = new Map();   // id -> patch（防抖合并）
let timer = 0;

/* ------------------------------------------------------------------ DOM */
function build() {
  let el = document.getElementById('midiDrawer');
  if (el) return el;
  el = document.createElement('section');
  el.id = 'midiDrawer';
  el.className = 'midi-drawer';
  el.innerHTML = `
    <div class="midi-head">
      <div class="midi-title"><b id="midiName">音符编辑</b>
        <span class="midi-sub" id="midiSub"></span></div>
      <div class="midi-tools" id="midiTools">
        <button class="mbtn" data-op="rebuild" title="从这条轨的音频里解析出音符（示意谱）">解析音符</button>
        <button class="mbtn" data-op="undo" id="midiUndo" disabled title="撤销上一步（Ctrl+Z）">撤销</button>
        <button class="mbtn" data-op="redo" id="midiRedo" disabled title="重做（Ctrl+Shift+Z）">重做</button>
        <span class="midi-sep"></span>
        <button class="mbtn" data-op="performance" title="重音层级 + 乐句弧线 + 摇摆 + 气口">演奏化</button>
        <button class="mbtn" data-op="quantize">量化 1/16</button>
        <button class="mbtn" data-op="humanize">人性化</button>
        <button class="mbtn" data-op="legato">连奏</button>
        <button class="mbtn" data-op="thin">抽稀</button>
        <button class="mbtn" data-op="velcurve" title="拉大或压平力度动态">动态±</button>
        <button class="mbtn" data-op="transposeUp">移调+</button>
        <button class="mbtn" data-op="transposeDown">移调−</button>
        <button class="mbtn" data-op="scalefit">调内吸附</button>
        <span class="midi-sep"></span>
        <button class="mbtn" data-op="play">试听</button>
        <button class="mbtn" data-op="score" title="把这条轨的音符排成五线谱：点音定位、可导出 MusicXML / SVG">看乐谱</button>
        <button class="mbtn" data-op="smf" title="导出标准 MIDI 文件">导出 MIDI</button>
      </div>
      <button class="icon" id="midiClose" title="关闭">✕</button>
    </div>
    <div class="midi-body">
      <div class="midi-keys"><canvas id="midiKeys" width="46" height="260"></canvas></div>
      <div class="midi-roll"><canvas id="midiRoll"></canvas></div>
    </div>
    <div class="midi-foot">
      <span id="midiHint">拖动音符改音高/位置；拖右边缘改时值；选中后 ↑↓ 改音高、←→ 改力度、Del 删除</span>
      <div class="midi-scroll"><input type="range" id="midiPan" min="0" max="100" value="0" step="0.5"></div>
      <span class="midi-status" id="midiStatus"></span>
    </div>`;
  document.body.appendChild(el);
  el.querySelector('#midiClose').addEventListener('click', close);
  el.querySelector('#midiTools').addEventListener('click', (e) => {
    const b = e.target.closest('.mbtn');
    if (b) onTool(b.dataset.op);
  });
  el.querySelector('#midiPan').addEventListener('input', (e) => {
    const dur = (rec && rec.totalSec) || 240;
    viewT0 = (parseFloat(e.target.value) / 100) * Math.max(0, dur - viewSpan());
    draw();
  });
  const roll = el.querySelector('#midiRoll');
  roll.addEventListener('mousedown', onDown);
  window.addEventListener('mousemove', onMove);
  window.addEventListener('mouseup', onUp);
  window.addEventListener('keydown', onKey);
  roll.addEventListener('wheel', (e) => {
    if (e.ctrlKey) return;
    e.preventDefault();
    const dur = (rec && rec.totalSec) || 240;
    viewT0 = Math.max(0, Math.min(dur - viewSpan(), viewT0 + (e.deltaY > 0 ? 1 : -1) * 2.2));
    syncPan();
    draw();
  }, { passive: false });
  return el;
}

function $(sel) { return host.dom.querySelector(sel); }

/* ------------------------------------------------------------------ 数据 */
async function load(tid) {
  const d = await req('/api/midi?trackId=' + encodeURIComponent(tid));
  track = d.track;
  rec = d.midi;
  sel = null;
  pending.clear();
  $('#midiName').textContent = '音符编辑 · ' + (track?.name || '');
  const inst = rec ? (LABEL[rec.inst] || rec.inst) : '—';
  $('#midiSub').textContent = rec
    ? `${inst} · ${rec.notes.length} 个音 · ${(rec.barSec || 2).toFixed(2)} s/小节`
    : '这条轨还没有音符源';
  $('#midiHint').textContent = rec
    ? '拖动音符改音高/位置；拖右边缘改时值；选中后 ↑↓ 改音高、←→ 改力度、Del 删除'
    : '点「解析音符」把这条轨的音频读成可编辑的音符（鼓组轨不支持）';
  resize();
  draw();
  syncHistory(d);
}

function syncPan() {
  const el = $('#midiPan');
  if (!el) return;
  const dur = (rec && rec.totalSec) || 240;
  const span = Math.max(1, dur - viewSpan());
  el.value = String(Math.max(0, Math.min(100, (viewT0 / span) * 100)));
}

function viewSpan() {
  const w = document.getElementById('midiRoll')?.clientWidth || 900;
  return Math.max(4, w / pxPerSec);
}

function resize() {
  const roll = document.getElementById('midiRoll');
  const keys = document.getElementById('midiKeys');
  if (!roll || !keys) return;
  const w = roll.clientWidth || 900;
  const h = roll.clientHeight || 260;
  roll.width = w * devicePixelRatio;
  roll.height = h * devicePixelRatio;
  keys.width = 46 * devicePixelRatio;
  keys.height = h * devicePixelRatio;
  const c = keys.getContext('2d');
  c.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
  draw();
}

function pitchRange() {
  if (!rec || !rec.notes.length) return [48, 84];
  let lo = 999, hi = -999;
  rec.notes.forEach((n) => { lo = Math.min(lo, n.midi); hi = Math.max(hi, n.midi); });
  lo = Math.max(0, Math.floor(lo) - 2);
  hi = Math.min(127, Math.ceil(hi) + 2);
  const rows = Math.max(12, Math.floor((document.getElementById('midiRoll')?.clientHeight || 260) / rowH));
  if (hi - lo + 1 < rows) hi = Math.min(127, lo + rows - 1);
  return [lo, hi];
}

/* ------------------------------------------------------------------ 画布 */
function draw() {
  const roll = document.getElementById('midiRoll');
  if (!roll) return;
  const ctx = roll.getContext('2d');
  const W = roll.width / devicePixelRatio;
  const H = roll.height / devicePixelRatio;
  ctx.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = '#0d1117';
  ctx.fillRect(0, 0, W, H);
  if (!rec) return drawEmpty(ctx, W, H);
  const [lo, hi] = pitchRange();
  const nRows = hi - lo + 1;
  const rh = H / nRows;
  // 行：黑键底色 + 每 12 半音（八度 C）分隔
  for (let m = lo; m <= hi; m++) {
    const y = (hi - m) * rh;
    const black = [1, 3, 6, 8, 10].includes(m % 12);
    ctx.fillStyle = black ? '#12161d' : '#171d26';
    ctx.fillRect(0, y, W, rh);
    if (m % 12 === 0) {
      ctx.fillStyle = 'rgba(124,92,255,0.22)';
      ctx.fillRect(0, y + rh - 1, W, 1);
    }
  }
  // 竖向：小节点亮 + 拍线
  const bar = rec.barSec || 2;
  const t0 = viewT0;
  const t1 = viewT0 + viewSpan();
  for (let nb = Math.floor(t0 / bar); nb * bar < t1 + bar; nb++) {
    const x = (nb * bar - t0) * pxPerSec;
    if (x > -2 && x < W + 2) {
      ctx.fillStyle = 'rgba(255,255,255,0.16)';
      ctx.fillRect(x, 0, 1, H);
      for (let k = 1; k < 4; k++) {
        const xx = x + k * (bar / 4) * pxPerSec;
        ctx.fillStyle = 'rgba(255,255,255,0.06)';
        ctx.fillRect(xx, 0, 1, H);
      }
      ctx.fillStyle = 'rgba(255,255,255,0.35)';
      ctx.font = '10px ui-monospace, monospace';
      ctx.fillText(String(nb + 1), x + 3, 11);
    }
  }
  // 音符
  const color = (track && track.color) || '#7c5cff';
  rec.notes.forEach((n) => {
    const x = (n.t0 - t0) * pxPerSec;
    const w = Math.max(3, (n.t1 - n.t0) * pxPerSec);
    if (x + w < -4 || x > W + 4) return;
    const y = (hi - n.midi) * rh;
    const a = 0.35 + 0.65 * Math.max(0.15, Math.min(1, (n.vel || 90) / 120));
    ctx.fillStyle = n.id === sel ? '#ffffff' : color;
    ctx.globalAlpha = n.id === sel ? 1 : a;
    ctx.fillRect(x, y + 1, w, Math.max(2, rh - 2));
    ctx.globalAlpha = 1;
    if (n.id === sel) {
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1;
      ctx.strokeRect(x - 0.5, y + 0.5, Math.max(3, w) + 1, Math.max(2, rh - 2) + 1);
    }
  });
  drawKeys(lo, hi, rh, H);
}

function drawEmpty(ctx, W, H) {
  ctx.fillStyle = 'rgba(255,255,255,0.35)';
  ctx.font = '13px system-ui, sans-serif';
  ctx.fillText('还没有音符源 —— 点右上「解析音符」', 24, 40);
}

function drawKeys(lo, hi, rh, H) {
  const keys = document.getElementById('midiKeys');
  const c = keys.getContext('2d');
  const W = keys.width / devicePixelRatio;
  c.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
  c.clearRect(0, 0, W, H);
  c.fillStyle = '#0b0e13';
  c.fillRect(0, 0, W, H);
  for (let m = lo; m <= hi; m++) {
    const y = (hi - m) * rh;
    const black = [1, 3, 6, 8, 10].includes(m % 12);
    c.fillStyle = black ? '#1b2029' : '#2a313d';
    c.fillRect(0, y, m % 12 === 0 ? W : W - 10, Math.max(1, rh - 1));
    if (m % 12 === 0) {
      c.fillStyle = 'rgba(255,255,255,0.6)';
      c.font = '9px ui-monospace, monospace';
      c.fillText(NOTE_NAMES[0] + (Math.floor(m / 12) - 1), 3, y + rh - 2);
    }
  }
}

/* ------------------------------------------------------------------ 命中与交互 */
function pickAt(ev) {
  if (!rec) return null;
  const roll = document.getElementById('midiRoll');
  const r = roll.getBoundingClientRect();
  const px = ev.clientX - r.left;
  const py = ev.clientY - r.top;
  const [lo, hi] = pitchRange();
  const H = roll.clientHeight;
  const rh = H / (hi - lo + 1);
  const midi = Math.round(hi - py / rh);
  const t = viewT0 + px / pxPerSec;
  let best = null;
  rec.notes.forEach((n) => {
    if (Math.round(n.midi) !== midi) return;
    const x0 = (n.t0 - viewT0) * pxPerSec;
    const x1 = (n.t1 - viewT0) * pxPerSec;
    if (px >= x0 - 3 && px <= Math.max(x1, x0 + 4) + 3) {
      if (!best || Math.abs(px - x1) < Math.abs(px - ((best.t1 - viewT0) * pxPerSec))) best = n;
    }
  });
  return best ? { note: best, px, py, t } : { note: null, px, py, t };
}

function onDown(ev) {
  if (!rec) return;
  const hit = pickAt(ev);
  if (!hit) return;
  if (!hit.note) { sel = null; draw(); return; }
  sel = hit.note.id;
  const x1 = (hit.note.t1 - viewT0) * pxPerSec;
  const mode = Math.abs(hit.px - x1) <= 6 ? 'resize' : 'move';
  dragging = { mode, id: hit.note.id, t0: hit.note.t0, t1: hit.note.t1,
               midi: hit.note.midi, px: hit.px, y0: ev.clientY };
  ev.preventDefault();
  draw();
}

function onMove(ev) {
  if (!dragging || !rec) return;
  const roll = document.getElementById('midiRoll');
  const r = roll.getBoundingClientRect();
  const px = ev.clientX - r.left;
  const [lo, hi] = pitchRange();
  const rh = roll.clientHeight / (hi - lo + 1);
  const n = rec.notes.find((x) => x.id === dragging.id);
  if (!n) return;
  const dt = (px - dragging.px) / pxPerSec;
  if (dragging.mode === 'resize') {
    n.t1 = round3(Math.max(n.t0 + 0.06, dragging.t1 + dt));
  } else {
    n.t0 = round3(Math.max(0, dragging.t0 + dt));
    n.t1 = round3(Math.max(n.t0 + 0.06, dragging.t1 + dt));
    // 音高：按鼠标相对按下位置的纵向位移折算半音（向上 = 升）
    const dRow = Math.round((dragging.y0 - ev.clientY) / rh);
    n.midi = Math.max(0, Math.min(127, Math.round(dragging.midi + dRow)));
  }
  queue(n);
  draw();
}

function onUp() {
  if (!dragging) return;
  dragging = null;
  flush();
}

function onKey(ev) {
  if (!rec || !sel) return;
  if (document.activeElement && ['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
  const n = rec.notes.find((x) => x.id === sel);
  if (!n) return;
  if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown') {
    n.midi = Math.max(0, Math.min(127, Math.round(n.midi) + (ev.key === 'ArrowUp' ? 1 : -1)));
  } else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') {
    n.vel = Math.max(30, Math.min(124, (n.vel || 90) + (ev.key === 'ArrowRight' ? 4 : -4)));
  } else if (ev.key === 'Delete' || ev.key === 'Backspace') {
    rec.notes = rec.notes.filter((x) => x.id !== sel);
    const old = sel;
    sel = null;
    draw();
    req('/api/midi/edit', post({ trackId, delete: [old] })).then(afterWrite).catch(err);
    ev.preventDefault();
    return;
  } else {
    return;
  }
  ev.preventDefault();
  queue(n);
  draw();
  flush();
}

function round3(v) { return Math.round(v * 1000) / 1000; }
function post(obj) {
  return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(obj) };
}

function queue(n) {
  pending.set(n.id, { id: n.id, t0: n.t0, t1: n.t1, midi: n.midi, vel: n.vel });
  clearTimeout(timer);
  timer = setTimeout(flush, 320);
}

async function flush() {
  if (!pending.size || busy) return;
  const notes = Array.from(pending.values());
  pending.clear();
  if (!notes.length) return;
  busy = true;
  setStatus('重渲染…');
  try {
    const d = await req('/api/midi/edit', post({ trackId, notes }));
    await afterWrite(d);
  } catch (e) {
    host.toast(e.message, 'err');
  } finally {
    busy = false;
    setStatus('');
  }
}

async function afterWrite(d) {
  if (d && d.midi) {
    rec = d.midi;
    $('#midiSub').textContent = `${LABEL[rec.inst] || rec.inst} · ${rec.notes.length} 个音`;
  }
  if (d && d.state && host.onState) host.onState(d.state, trackId);
  if (d && d.render) setStatus(`重渲染 ${d.render.blocks} 小节 · ${d.render.elapsed}s`);
  syncHistory(d);
  draw();
  refreshScore(trackId);
}

function setStatus(t) {
  const el = $('#midiStatus');
  if (el) el.textContent = t || '';
}

/* ------------------------------------------------------------------ 工具条 */
async function onTool(op) {
  if (op === 'rebuild') return rebuild();
  if (op === 'undo' || op === 'redo') return historyStep(op);
  if (op === 'score') {
    if (!trackId) return;
    openScore(trackId, { dom: host.dom, toast: host.toast, onSeek: host.onSeek,
      onEditNote: host.onEditNote });
    return;
  }
  if (op === 'smf') {
    if (!rec) return host.toast('先解析音符', 'err');
    window.open('/api/midi/smf?trackId=' + encodeURIComponent(trackId), '_blank');
    return;
  }
  if (op === 'play') return togglePlay();
  if (!rec) return host.toast('先解析音符', 'err');
  const map = {
    performance: { op: 'performance', strength: 1.0, swing: 0.12 },
    quantize: { op: 'quantize', grid: 16, strength: 0.85 },
    humanize: { op: 'humanize', ms: 6 },
    legato: { op: 'legato' },
    thin: { op: 'thin', rate: 0.25 },
    velcurve: { op: 'velcurve', amount: 0.4 },
    transposeUp: { op: 'transpose', semis: 2 },
    transposeDown: { op: 'transpose', semis: -2 },
    scalefit: { op: 'scalefit' },
  };
  const spec = map[op];
  if (!spec) return;
  setStatus('处理中…');
  try {

    const d = await req('/api/midi/ops', post({ trackId, ...spec }));
    host.toast(d.msg || '已应用', 'ok');
    await afterWrite(d);
  } catch (e) {
    host.toast(e.message, 'err');
    setStatus('');
  }
}

async function historyStep(kind) {
  if (!rec) return host.toast('先解析音符', 'err');
  setStatus(kind === 'undo' ? '撤销中…' : '重做中…');
  try {
    const d = await req('/api/midi/' + kind, post({ trackId }));
    host.toast(d.msg || (kind === 'undo' ? '已撤销' : '已重做'), 'ok');
    await afterWrite(d);
  } catch (e) {
    host.toast(e.message, 'err');
    setStatus('');
  }
}

function syncHistory(d) {
  const u = document.getElementById('midiUndo');
  const r = document.getElementById('midiRedo');
  if (u) u.disabled = !(d && d.undo);
  if (r) r.disabled = !(d && d.redo);
}

async function rebuild() {
  setStatus('解析音频中…');
  try {
    const d = await req('/api/midi/rebuild', post({ trackId }));
    rec = d.midi;
    sel = null;
    $('#midiSub').textContent = `${LABEL[rec.inst] || rec.inst} · ${rec.notes.length} 个音（示意谱）`;
    host.toast(`解析出 ${d.meta.notes} 个音（${d.elapsed}s），改哪个音就重渲染哪一小节`, 'ok');
    setStatus('示意谱：还没改动音频，第一次编辑后接管渲染');
    draw();
  } catch (e) {
    host.toast(e.message, 'err');
    setStatus('');
  }
}

function togglePlay() {
  if (!track) return;
  if (!audioEl) {
    audioEl = new Audio();
    audioEl.preload = 'auto';
  }
  if (audioEl.paused) {
    if (!audioEl.src.includes(encodeURIComponent(track.file))) {
      audioEl.src = '/audio?f=' + encodeURIComponent(track.file) + '&t=' + Date.now();
    }
    audioEl.currentTime = viewT0;
    audioEl.play().catch(() => {});
    host.toast('试听这条轨（从头开始）', 'ok');
  } else {
    audioEl.pause();
  }
}

/* ------------------------------------------------------------------ 开合 */
export function openMidi(tid, opts) {
  host = opts;
  trackId = tid;
  const el = build();
  el.classList.add('open');
  load(tid);
}

function close() {
  const el = document.getElementById('midiDrawer');
  if (el) el.classList.remove('open');
  if (audioEl) { audioEl.pause(); }
  trackId = '';
  rec = null;
}

/* ------------------------------------------------------------------ 一键智能混音 */
export async function autoMix(opts) {
  const d = await req('/api/mix/auto', post({ apply: true }));
  if (opts && opts.onState && d.state) opts.onState(d.state);
  return d;
}

async function runAutoMix(btn, opts) {
  const label = btn.querySelector('.lbl');
  const old = label ? label.textContent : btn.textContent;
  btn.disabled = true;
  if (label) label.textContent = '混音中…'; else btn.textContent = '混音中…';
    try {
      const d = await autoMix(opts);
      const ROLE = { melody: '旋律', counter: '对位', bass: '低音', drums: '鼓',
        pad: '垫底', comp: '伴奏', audio: '原曲', other: '其它' };
      const rows = (d.tracks || []).slice(0, 5)
        .map((r) => `${ROLE[r.role] || r.role} ${r.gainDb > 0 ? '+' : ''}${r.gainDb}dB`)
        .join(' · ');
      opts.toast(`已配平 ${d.applied.length} 轨：${rows}`, 'ok');
  } catch (e) {
    opts.toast(e.message, 'err');
  } finally {
    btn.disabled = false;
    if (label) label.textContent = old; else btn.textContent = '智能混音';
  }
}

export function initMidi(opts) {
  host = opts;
  ['mixAuto', 'btnMixAuto'].forEach((id) => {
    const btn = document.getElementById(id);
    if (btn) btn.addEventListener('click', () => runAutoMix(btn, opts));
  });
  window.addEventListener('resize', () => { if (trackId) resize(); });
}
