/* 乐谱：把一条轨的音符源（或音频解析出的旋律）排成五线谱，点音符/小节直接定位到时间。 */
import { req } from './api.js';

let host = null;
let trackId = '';
let meta = null;
let svgText = '';
let zoom = 1;
let busy = false;
let opts = { grid: '16', clef: 'auto', chords: true, sections: true };
let lastErr = '';
let curKind = '';
let autofit = true;

const LABEL = { flute: '长笛', sax: '萨克斯', erhu: '二胡', marimba: '马林巴',
  steeldrum: '钢鼓', piano: '钢琴', epiano: '电钢', rhodes: 'Rhodes',
  organ: '管风琴', cello: '大提琴', guitar: '吉他', ganjo: '班卓', cithara: '里拉',
  squidpipes: '风笛', tuba: '大号', bass: '电贝斯', drums: '鼓组' };

function build() {
  let el = document.getElementById('scoreDrawer');
  if (el) return el;
  el = document.createElement('section');
  el.id = 'scoreDrawer';
  el.className = 'score-drawer';
  el.innerHTML = `
    <div class="score-head">
      <div class="score-title"><b id="scoreName">乐谱</b>
        <span class="score-sub" id="scoreSub"></span></div>
      <div class="score-tools" id="scoreTools">
        <label class="sc-field">谱号
          <select id="scoreClef">
            <option value="auto">自动</option>
            <option value="treble">高音谱号</option>
            <option value="bass">低音谱号</option>
          </select>
        </label>
        <label class="sc-field">网格
          <select id="scoreGrid">
            <option value="8">1/8</option>
            <option value="16" selected>1/16</option>
            <option value="32">1/32</option>
          </select>
        </label>
        <button class="mbtn" id="scChords" data-on="1" title="在每个小节上方标和弦（来自该曲分析）">和弦</button>
        <button class="mbtn" id="scSections" data-on="1" title="标出主歌/副歌等段落">段落</button>
        <span class="midi-sep"></span>
        <button class="mbtn" data-op="zoomOut" title="缩小">−</button>
        <span class="sc-zoom" id="scoreZoom">100%</span>
        <button class="mbtn" data-op="zoomIn" title="放大">＋</button>
        <span class="midi-sep"></span>
        <button class="mbtn" data-op="print" title="打印或存成 PDF">打印</button>
        <button class="mbtn" data-op="svg" title="另存这份乐谱为 SVG（可放进 Word / PPT）">导出 SVG</button>
        <button class="mbtn" data-op="xml" title="导出 MusicXML：能导入 MuseScore / Dorico / Sibelius 继续排版">导出 MusicXML</button>
        <button class="mbtn" data-op="midi" title="导出标准 MIDI 文件">导出 MIDI</button>
      </div>
      <button class="icon" id="scoreClose" title="关闭">✕</button>
    </div>
    <div class="score-scroll" id="scoreScroll"><div class="score-paper" id="scorePaper"></div></div>
    <div class="score-foot">
      <span id="scoreHint">点音符 → 定位到那个音；点小节 → 定位到小节头；双击音符 → 打开音符编辑改这个音</span>
      <span class="score-status" id="scoreStatus"></span>
    </div>`;
  document.body.appendChild(el);

  el.querySelector('#scoreClose').addEventListener('click', close);
  el.querySelector('#scoreTools').addEventListener('click', (e) => {
    const b = e.target.closest('.mbtn');
    if (!b) return;
    const op = b.dataset.op;
    if (op === 'zoomIn' || op === 'zoomOut') return setZoom(zoom + (op === 'zoomIn' ? 0.1 : -0.1));
    if (op === 'print') return printScore();
    if (op === 'svg') return saveSvg();
    if (op === 'xml') return openXml();
    if (op === 'midi') return openMidiFile();
  });
  el.querySelector('#scChords').addEventListener('click', (e) => {
    opts.chords = !opts.chords;
    e.currentTarget.dataset.on = opts.chords ? '1' : '0';
    e.currentTarget.classList.toggle('on', opts.chords);
    load();
  });
  el.querySelector('#scSections').addEventListener('click', (e) => {
    opts.sections = !opts.sections;
    e.currentTarget.dataset.on = opts.sections ? '1' : '0';
    e.currentTarget.classList.toggle('on', opts.sections);
    load();
  });
  el.querySelector('#scoreClef').addEventListener('change', (e) => {
    opts.clef = e.target.value; load();
  });
  el.querySelector('#scoreGrid').addEventListener('change', (e) => {
    opts.grid = e.target.value; load();
  });
  const scroll = el.querySelector('#scoreScroll');
  scroll.addEventListener('wheel', (e) => {
    if (!e.ctrlKey) return;
    e.preventDefault();
    setZoom(zoom + (e.deltaY > 0 ? -0.1 : 0.1));
  }, { passive: false });
  const paper = el.querySelector('#scorePaper');
  paper.addEventListener('click', onPaperClick);
  paper.addEventListener('dblclick', onPaperDbl);
  window.addEventListener('keydown', onKey);
  return el;
}

function $(s) { return host.dom.querySelector(s); }

/* ------------------------------------------------------------------ 取谱 */
async function load() {
  if (!trackId || busy) return;
  busy = true;
  const st = $('#scoreStatus');
  if (st) st.textContent = '排谱中…';
  try {
    const q = new URLSearchParams({ trackId, grid: opts.grid, clef: opts.clef,
      chords: opts.chords ? '1' : '0', sections: opts.sections ? '1' : '0' });
    const d = await req('/api/score?' + q.toString());
    meta = d.meta;
    svgText = d.svg;
    $('#scoreName').textContent = '乐谱 · ' + (d.track?.name || '');
    const inst = meta.inst ? (LABEL[meta.inst] || meta.inst) : '';
    const srcName = meta.source === 'midi' ? '音符源' : '音频解析的旋律';
    $('#scoreSub').textContent = [
      `${meta.key} ${meta.scale === 'minor' ? '小调' : '大调'}`,
      '4/4', `${Math.round(60 / meta.barSeconds * 4)} BPM`,
      `${meta.bars} 小节`, `${meta.notes} 个音`, inst, srcName,
    ].filter(Boolean).join(' · ');
    $('#scorePaper').innerHTML = svgText;
    applyZoom();
    if (autofit) fitWidth();
    if (st) st.textContent = meta.elapsed != null ? `排谱 ${meta.elapsed}s` : '';
    lastErr = '';
  } catch (e) {
    lastErr = e.message;
    const isDrum = curKind === 'drums';
    const canParse = !isDrum && host.onRebuild;
    $('#scorePaper').innerHTML = `<div class="score-empty">
      <b>${isDrum ? '鼓组轨没有音高，排不出五线谱' : '还排不出乐谱'}</b>
      <p>${esc(e.message)}</p>
      <p class="dim">${isDrum
        ? '鼓是打击乐，音符只有"打哪个鼓"，没有高音低音。要看鼓点请打开「♪」音符编辑（鼓组不参与音高编辑）。'
        : (canParse
          ? (curKind === 'audio'
            ? '音频要先读成音符：点下面的按钮，或去「♪ 音符编辑」点一次「解析音符」。'
            : '这条轨是编曲生成的，工程里没存它的音符；点下面的按钮从它的音频反推出音符，再排谱。')
          : '去「♪ 音符编辑」点一次「解析音符」，把这条轨的音频读成音符，乐谱就有内容了。')}</p>
      ${canParse ? '<button class="btn ghost small" id="scoreGoMidi">从这条轨的音频解析音符并排谱</button>' : ''}
    </div>`;
    const go = $('#scoreGoMidi');
    if (go) {
      go.addEventListener('click', async () => {
        go.disabled = true;
        const old = go.textContent;
        go.textContent = '解析中…（要看这条轨的音频，可能要几秒到几十秒）';
        if (st) st.textContent = '解析中…';
        try {
          await host.onRebuild(trackId);
          go.disabled = false;
          go.textContent = old;
          load();
        } catch (err) {
          go.disabled = false;
          go.textContent = old;
          if (host.toast) host.toast('解析失败：' + (err.message || err), 'err');
        }
      });
    }
    if (st) st.textContent = '';
  } finally {
    busy = false;
  }
}

/* ------------------------------------------------------------------ 交互 */
function onPaperClick(ev) {
  const nt = ev.target.closest('.nt-g');
  const bar = ev.target.closest('.bar-g');
  if (nt) {
    const t = parseFloat(nt.dataset.t || '0');
    markActive(nt);
    host.onSeek && host.onSeek(t);
    if (host.toast) host.toast(`定位 ${fmtTime(t)}`, 'ok');
    return;
  }
  if (bar) {
    const t = parseFloat(bar.dataset.t || '0');
    host.onSeek && host.onSeek(t);
  }
}

function onPaperDbl(ev) {
  const nt = ev.target.closest('.nt-g');
  if (!nt || !meta || !meta.editable) return;
  if (host.onEditNote) host.onEditNote(trackId, (nt.dataset.i || '').split(' ')[0]);
}

function markActive(g) {
  const old = document.querySelector('#scorePaper .nt-g.active');
  if (old) old.classList.remove('active');
  g.classList.add('active');
}

function onKey(ev) {
  if (!document.getElementById('scoreDrawer')?.classList.contains('open')) return;
  if (ev.key === 'Escape') close();
  if (ev.key === '+' || ev.key === '=') setZoom(zoom + 0.1);
  if (ev.key === '-') setZoom(zoom - 0.1);
}

/* ------------------------------------------------------------------ 工具 */
function setZoom(z) {
  zoom = Math.max(0.6, Math.min(2.2, Math.round(z * 10) / 10));
  applyZoom();
}

/* 开谱时先按抽屉宽度自动缩放到能整行看完（窄屏不用横向拖） */
function fitWidth() {
  const box = $('#scoreScroll');
  if (!box || !meta || !meta.width) return;
  const avail = box.clientWidth - 26;
  if (avail <= 240) return;
  if (meta.width <= avail) { autofit = false; return; }
  const z = Math.max(0.6, Math.floor((avail / meta.width) * 20) / 20);
  if (z < 0.99) setZoom(z);
  autofit = false;
}

function applyZoom() {  const paper = $('#scorePaper');
  const svg = paper.querySelector('svg');
  if (svg) {
    svg.setAttribute('width', Math.round(meta.width * zoom));
    svg.setAttribute('height', Math.round(meta.height * zoom));
    svg.style.width = Math.round(meta.width * zoom) + 'px';
    svg.style.height = Math.round(meta.height * zoom) + 'px';
  }
  const zz = $('#scoreZoom');
  if (zz) zz.textContent = Math.round(zoom * 100) + '%';
}

function saveSvg() {
  if (!svgText) return host.toast('还没有乐谱', 'err');
  const blob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  const base = (meta?.name || 'score').replace(/[\\/:*?"<>|]+/g, '_');
  a.download = `${base}-乐谱.svg`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  host.toast('已导出 SVG', 'ok');
}

function openXml() {
  if (!trackId) return;
  window.open('/api/score/musicxml?trackId=' + encodeURIComponent(trackId) +
    '&grid=' + opts.grid, '_blank');
}

function openMidiFile() {
  if (!meta || !meta.editable) return host.toast('这条轨还没有可导出的音符源', 'err');
  window.open('/api/midi/smf?trackId=' + encodeURIComponent(trackId), '_blank');
}

function printScore() {
  if (!svgText) return host.toast('还没有乐谱', 'err');
  const w = window.open('', '_blank');
  if (!w) return host.toast('浏览器拦了弹窗，允许后重试', 'err');
  w.document.write(`<!doctype html><html><head><meta charset="utf-8">
    <title>${esc(meta?.name || '乐谱')}</title>
    <style>
      body{margin:0;background:#fff;color:#111;font-family:system-ui,sans-serif}
      .t{font:600 15px/1.6 system-ui;padding:14px 18px 0}
      .s{font:12px/1.6 system-ui;color:#666;padding:0 18px 8px}
      svg{width:100%;height:auto;page-break-inside:avoid}
      svg text{fill:#111}
      svg line{stroke:#222}
      svg ellipse.nh{fill:#111}
      svg path.bm{fill:#111}
      @page{margin:10mm}
    </style></head><body>
    <div class="t">${esc(meta?.name || '')}</div>
    <div class="s">${esc(meta ? `${meta.key} · 4/4 · ${meta.bars} 小节 · ${meta.notes} 个音 · StemLab` : '')}</div>
    ${svgText}</body></html>`);
  w.document.close();
  setTimeout(() => { try { w.print(); } catch (_) {} }, 500);
  host.toast('已打开打印视图（可存成 PDF）', 'ok');
}

function fmtTime(t) {
  const m = Math.floor(t / 60), s = t - m * 60;
  return `${m}:${s.toFixed(2).padStart(5, '0')}`;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

/* ------------------------------------------------------------------ 开合 */
export function openScore(tid, o, kind) {
  host = o;
  trackId = tid;
  curKind = kind || '';
  zoom = 1;
  autofit = true;
  build().classList.add('open');
  load();
}

export function closeScore() {
  const el = document.getElementById('scoreDrawer');
  if (el) el.classList.remove('open');
  trackId = '';
}

function close() { closeScore(); }

export function refreshScore(tid) {
  const el = document.getElementById('scoreDrawer');
  if (!el || !el.classList.contains('open')) return;
  if (tid && tid !== trackId) return;
  load();
}

export function isScoreOpen(tid) {
  const el = document.getElementById('scoreDrawer');
  return !!el && el.classList.contains('open') && (!tid || tid === trackId);
}

export function initScore(o) {
  host = o;
  return true;
}
