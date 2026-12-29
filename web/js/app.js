import { api, req } from './api.js';
import { AudioEngine } from './audio.js';
import { Timeline, fmt } from './timeline.js';
import { openMidi, initMidi } from './midi.js';
import { openScore, initScore } from './score.js';
import { initMixPanel } from './mixpanel.js';

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const esc = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const engine = new AudioEngine();
let S = { name: '未命名工程', bpm: 96, tracks: [] };
let caps = { genres: {}, parts: {}, demucs: false, ffmpeg: false, root: 'D:\\StemLab' };
let capsReady = false;
let playing = false;
let rafId = 0;
let mixerSig = '';
let sepEngine = 'dsp';
let expFmt = 'wav';
let arrSource = 'sample';
let timeline = null;

/* ------------------------------------------------------------------ 提示 */
function toast(msg, kind = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  $('#toasts').appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .25s, transform .25s';
    el.style.opacity = '0';
    el.style.transform = 'translateY(-4px)';
    setTimeout(() => el.remove(), 260);
  }, 2600);
}

/* 应用内确认弹窗，返回 Promise<boolean> */
function askConfirm(title, desc, okLabel = '确定') {
  return new Promise((resolve) => {
    const m = $('#modal');
    $('#modalTitle').textContent = title;
    $('#modalDesc').textContent = desc;
    const yes = $('#modalYes');
    const no = $('#modalNo');
    yes.textContent = okLabel;
    const done = (v) => {
      m.classList.remove('show');
      document.removeEventListener('keydown', onKey, true);
      yes.onclick = no.onclick = m.onclick = null;
      if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
      resolve(v);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); done(false); }
      else if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); done(true); }
    };
    yes.onclick = () => done(true);
    no.onclick = () => done(false);
    m.onclick = (e) => { if (e.target === m) done(false); };
    document.addEventListener('keydown', onKey, true);
    m.classList.add('show');
    setTimeout(() => yes.focus(), 40);
  });
}

let busyTimer = 0;function busy(on, text = '', sub = '') {
  const el = $('#busy');
  el.classList.toggle('show', on);
  if (on) {
    $('#busyText').textContent = text;
    $('#busySub').textContent = sub;
    const t0 = Date.now();
    clearInterval(busyTimer);
    busyTimer = setInterval(() => {
      $('#busySub').textContent = (sub ? sub + ' · ' : '') + ((Date.now() - t0) / 1000).toFixed(1) + ' s';
    }, 100);
  } else {
    clearInterval(busyTimer);
  }
}

/* ------------------------------------------------------------------ 渲染 */
function totalDuration() {
  return S.tracks.reduce((m, t) => Math.max(m, (t.start || 0) + (t.duration || 0)), 0);
}

function audibleOf(t) {
  const anySolo = S.tracks.some((x) => x.solo);
  return !t.mute && (!anySolo || t.solo);
}

function playList() {
  return S.tracks.map((t) => ({
    id: t.id, file: t.file, gain: t.gain, pan: t.pan,
    start: t.start || 0, audible: audibleOf(t), fx: t.fx,
  }));
}

/* 波形自愈：任何路径只要把 peaks 清了（改音符、换文件、解码失败），下一次 render 就把它补回来，
   否则时间线上会只剩一圈几乎看不见的虚线框，看起来像"音轨不显示了" */
const peaksLoading = new Set();
const peaksFailedAt = new Map();   // file -> 失败时间戳（15 秒内不重试，避免 render 循环里反复解码大文件）
async function ensurePeaks(tracks = S.tracks) {
  const now = Date.now();
  const need = tracks.filter((t) => t.file && !timeline.peaks.has(t.file)
    && !peaksLoading.has(t.file) && now - (peaksFailedAt.get(t.file) || 0) > 15000);
  if (!need.length) return;
  need.forEach((t) => peaksLoading.add(t.file));
  let ok = 0;
  await Promise.all(need.map(async (t) => {
    try {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
      peaksFailedAt.delete(t.file);
      ok++;
    } catch {
      peaksFailedAt.set(t.file, Date.now());
    } finally {
      peaksLoading.delete(t.file);
    }
  }));
  if (ok) timeline.redrawAll();
}

function render(changedTracks = true) {
  $('#projName').value = S.name || '未命名工程';
  $('#trackCount').textContent = `${S.tracks.length} 轨`;
  $('#projLen').textContent = fmt(totalDuration()).slice(0, 5);
  $('#bpmInput').value = S.bpm || 96;
  $('#totalTime').textContent = fmt(totalDuration());

  if (changedTracks) {
    // setTracks 内部已完成 layout + redraw，不要再调 setBpm 触发第二遍全量重绘
    timeline.bpm = S.bpm || 96;
    timeline.setTracks(S.tracks);
    renderMixer();
    renderSepTrackOptions();
    renderAutoTrackOptions();
    renderAutoTimbreOptions();
    // 新出来的轨（分轨/编曲/修音）或波形被清掉的轨，异步补峰值；画完再重绘一次
    ensurePeaks();
  }
}

/* 音符编辑 / 智能混音 的宿主回调：改完音要刷新工程、波形与音频缓存 */
const midiHost = {
  get dom() { return document; },
  toast,
  onSeek: seek,
  onState(st, tid) {
    if (!st) return;
    // 音符编辑改的是同一个 wav 文件：只丢这条轨的解码缓存与峰值，别把其它轨的波形一起清掉
    const tr = (st.tracks || []).find((t) => t.id === tid);
    if (tr) {
      if (engine.resolved) engine.resolved.delete(tr.file);
      timeline.peaks.delete(tr.file);
    }
    S = st;
    render();   // render 里的 ensurePeaks 会把这条轨的新波形补回来
  },
};

/* 乐谱面板的宿主回调：点谱上的音符 = 定位播放头；双击音符 = 去音符编辑改它 */
const scoreHost = {
  get dom() { return document; },
  toast,
  onSeek: seek,
  onEditNote(tid) { openMidi(tid, midiHost); toast('已打开音符编辑：改完乐谱会跟着刷新', 'ok'); },
  /* 没有音符源的轨（编曲生成的、音频轨）一键从它自己的音频反推音符，落成音符源后再排谱 */
  async onRebuild(tid) {
    const d = await req('/api/midi/rebuild', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trackId: tid }),
    });
    if (d && d.track) {
      const i = S.tracks.findIndex((x) => x.id === tid);
      if (i >= 0) Object.assign(S.tracks[i], d.track);
    }
    try { S = await api.state(); render(); } catch { /* 状态刷不到不影响排谱 */ }
    toast(`已解析出 ${((d && d.midi && d.midi.notes) || []).length} 个音符，正在重排乐谱`, 'ok');
    return d;
  },
};

/* 智能混音面板的宿主回调：预演 → 勾选 → 写回混音台（可还原） */
const mixHost = {
  get dom() { return document; },
  toast,
  getState: () => api.state(),
  onState(st) { if (!st) return; S = st; render(); },
};

function renderMixer() {
  const cnt = $('#mixerCount');
  if (cnt) cnt.textContent = `${S.tracks.length} 轨`;
  const sig = S.tracks.map((t) => `${t.id}:${t.name}:${t.color}`).join('|');
  if (sig === mixerSig) {
    S.tracks.forEach((t) => {
      const el = $(`.strip[data-id="${t.id}"]`);
      if (!el) return;
      el.classList.toggle('muted', t.mute);
      el.querySelector('.m')?.classList.toggle('on', !!t.mute);
      el.querySelector('.s')?.classList.toggle('on', !!t.solo);
      const v = el.querySelector('input');
      if (v && document.activeElement !== v) v.value = String(t.gain);
      const db = el.querySelector('.strip-db');
      if (db) db.textContent = (20 * Math.log10(Math.max(0.001, t.gain))).toFixed(1);
    });
    return;
  }
  mixerSig = sig;
  const box = $('#strips');
  box.innerHTML = '';
  S.tracks.forEach((t) => {
    const el = document.createElement('div');
    el.className = 'strip' + (t.mute ? ' muted' : '');
    el.dataset.id = t.id;
    el.style.setProperty('--c', t.color);
    el.innerHTML = `
      <div class="strip-name" title="${esc(t.name)}">${esc(t.name)}</div>
      <div class="strip-body">
        <input type="range" min="0" max="1.4" step="0.01" value="${t.gain}">
        <div class="meter"><i></i></div>
      </div>
      <div class="strip-foot">
        <button class="msbtn m ${t.mute ? 'on' : ''}">M</button>
        <button class="msbtn s ${t.solo ? 'on' : ''}">S</button>
        ${t.kind === 'audio' ? '' : `<button class="msbtn n" title="音符编辑（MIDI）：逐音改音高/时值/力度，改完只重渲染受影响的小节">♪</button>`}
        <button class="msbtn g" title="${t.kind === 'drums' ? '鼓组没有音高，排不了五线谱；鼓点请用 ♪ / 时间线看' : '乐谱：把这条轨的音符排成五线谱（音频轨显示从音频解析出的旋律）'}">谱</button>
        <span class="strip-db">${(20 * Math.log10(Math.max(0.001, t.gain))).toFixed(1)}</span>
      </div>`;
    el.querySelector('input').addEventListener('input', (e) => {
      const v = parseFloat(e.target.value);
      el.querySelector('.strip-db').textContent = (20 * Math.log10(Math.max(0.001, v))).toFixed(1);
      applyTrackPatch(t.id, { gain: v }, true);
    });
    el.querySelector('.m').addEventListener('click', () => applyTrackPatch(t.id, { mute: !t.mute }));
    el.querySelector('.s').addEventListener('click', () => applyTrackPatch(t.id, { solo: !t.solo }));
    el.querySelector('.n')?.addEventListener('click', () => openMidi(t.id, midiHost));
    el.querySelector('.g')?.addEventListener('click', () => openScore(t.id, scoreHost, t.kind));
    box.appendChild(el);
  });
}

function renderSepTrackOptions() {
  const sel = $('#sepTrack');
  const prev = sel.value;
  sel.innerHTML = S.tracks
    .map((t) => `<option value="${t.id}">${esc(t.name)} · ${fmt(t.duration).slice(0, 5)}</option>`)
    .join('');
  if (S.tracks.some((t) => t.id === prev)) sel.value = prev;
}

function renderAutoTrackOptions() {
  const sel = $('#autoTrack');
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = S.tracks
    .map((t) => `<option value="${t.id}">${esc(t.name)} · ${fmt(t.duration).slice(0, 5)}</option>`)
    .join('');
  if (S.tracks.some((t) => t.id === prev)) sel.value = prev;
  const msel = $('#melTrack');
  if (msel) {
    const mprev = msel.value;
    msel.innerHTML = sel.innerHTML;
    if (S.tracks.some((t) => t.id === mprev)) msel.value = mprev;
  }
  renderMelodyInsts();
}

/* ---- 主旋律配器：乐器多选 + 提取旋律 ---- */
const MEL_LABEL = {
  flute: '长笛', sax: '萨克斯', erhu: '二胡', marimba: '马林巴', steeldrum: '钢鼓',
  piano: '钢琴', epiano: 'Wurlitzer 电钢', rhodes: 'Rhodes 电钢', organ: '管风琴',
  cello: '大提琴', guitar: '电吉他', ganjo: '班卓琴', cithara: '里拉琴',
  squidpipes: '风笛', tuba: '大号', bass: '电贝斯',
};
const MEL_ORDER = ['flute', 'erhu', 'sax', 'marimba', 'steeldrum', 'cello',
  'piano', 'epiano', 'rhodes', 'organ', 'guitar', 'ganjo', 'cithara', 'squidpipes'];

function renderMelodyInsts() {
  const box = $('#melInsts');
  if (!box) return;
  const have = new Set((caps.instruments || []).map((i) => i.id));
  const ids = MEL_ORDER.filter((id) => have.has(id));
  if (!ids.length) { box.innerHTML = '<span class="note">还没装采样库</span>'; return; }
  const keep = new Set(Array.from(box.querySelectorAll('input:checked')).map((i) => i.value));
  box.innerHTML = ids.map((id) => {
    const on = keep.size ? keep.has(id) : ['flute', 'erhu'].includes(id);
    return `<label class="${on ? 'on' : ''}"><input type="checkbox" value="${id}"${on ? ' checked' : ''}>` +
      `${esc(MEL_LABEL[id] || id)}</label>`;
  }).join('');
  box.querySelectorAll('label').forEach((lb) => {
    lb.addEventListener('click', () => setTimeout(() => {
      const cb = lb.querySelector('input');
      lb.classList.toggle('on', !!(cb && cb.checked));
    }, 0));
  });
}

async function runMelody() {
  const id = $('#melTrack').value;
  if (!id) { toast('先选一条音轨'); return; }
  const insts = Array.from(document.querySelectorAll('#melInsts input:checked')).map((i) => i.value);
  if (!insts.length) { toast('至少选一件乐器'); return; }
  const info = $('#melInfo');
  busy(true, '正在提取旋律…', (caps.demucs && caps.demucs.available) ? '先分人声（Demucs GPU）再提音高' : '直接在原混音上提音高');
  try {
    const r = await api.melody({
      trackId: id, insts,
      octave: Number($('#melOctave').value || 0),
      simplify: Number($('#melSimplify').value || 0.35),
      levelDb: Number($('#melLevel').value || -9),
      source: $('#melSource').value,
      musical: String($('#melMusical') && $('#melMusical').value) !== '0',
      layout: ($('#melLayout') && $('#melLayout').value) || 'third5',
      comp: ($('#melComp') && $('#melComp').value) || 'groove',
      compInst: ($('#melCompInst') && $('#melCompInst').value) || 'piano',
      bass: String($('#melBass') && $('#melBass').value) !== '0',
      bassInst: ($('#melBassInst') && $('#melBassInst').value) || 'bass',
      pad: String($('#melPad') && $('#melPad').value) !== '0',
      padInst: ($('#melPadInst') && $('#melPadInst').value) || 'organ',
      drums: String($('#melDrums') && $('#melDrums').value) !== '0',
      counter: String($('#melCounter') && $('#melCounter').value) !== '0',
      counterInst: ($('#melCounterInst') && $('#melCounterInst').value) || 'cello',
      writer: ($('#melWriter') && $('#melWriter').value) || 'rule',
    });
    S = r.state;
    for (const t of (r.tracks || [])) {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
    }
    mixerSig = '';
    render(true);
    busy(false);
    const m = r.meta || {};
    const keyTxt = m.key ? ` · ${esc(m.key)} ${esc(m.scale || '')}` : '';
    const layTxt = (m.layout && m.layout !== 'solo')
      ? `织体 ${(m.voices || []).join(' + ')}` : '齐奏（单音）';
    const compTxt = m.comp && m.comp !== 'none' ? `，伴奏 ${m.comp}（${m.compNotes} 音）` : '';
    const lay2 = [m.bass ? '低音线' : '', m.pad ? '和弦垫' : '', m.comp && m.comp !== 'none' ? '节奏型' : '', m.drums ? `鼓组（${m.drumNotes} 击）` : '', m.counter ? `对位（${m.counterNotes} 音）` : '']
      .filter(Boolean).join(' + ');
    info.innerHTML = `已从 <b>${esc(m.source || '')}</b> 提到 <b>${m.notes}</b> 个音${keyTxt}，` +
      `${m.musical ? '按拍网格 + 调内音 + 连奏重奏' : '按原始音高轨迹重奏'}，` +
      `<b>${layTxt}</b>${lay2 ? '，编曲层 ' + lay2 : ''}，覆盖 ${m.noteFirst}–${m.noteLast}s${compTxt}` +
      (m.plan ? `，段落起伏：副歌 ${m.plan.chorusBars} 小节 + ${m.plan.fills} 处过门` : '') +
      `，用时 ${r.elapsed}s`;
    if ($('#melKeyInfo')) {
      $('#melKeyInfo').textContent = m.key ? `${m.key} ${m.scale || ''} · ${m.notes} 音` : '—';
    }
    toast(`主旋律配器完成 · ${(m.insts || []).length} 条轨 · ${r.elapsed}s`, 'ok');
  } catch (e) {
    busy(false);
    info.className = 'note';
    info.textContent = '提取失败：' + e.message;
    toast(`主旋律配器失败：${e.message}`, 'err');
  }
}

/* ------------------------------------------------------------------ 轨道改动 */
// 拖动推子时高频触发，先攒在本地并延迟 200ms 发给服务端；导出/分轨前会强制 flush
const pendingPatch = new Map();
const patchTimers = new Map();

function queuePatch(id, patch) {
  pendingPatch.set(id, { ...(pendingPatch.get(id) || {}), ...patch });
  clearTimeout(patchTimers.get(id));
  patchTimers.set(id, setTimeout(() => flushPatch(id), 200));
}

async function flushPatch(id) {
  clearTimeout(patchTimers.get(id));
  patchTimers.delete(id);
  const patch = pendingPatch.get(id);
  if (!patch) return;
  pendingPatch.delete(id);
  try {
    await api.patchTrack(id, patch);
  } catch (e) {
    toast(`保存轨道设置失败：${e.message}`, 'err');
  }
}

async function flushPatches() {
  await Promise.all([...pendingPatch.keys()].map((id) => flushPatch(id)));
}

function applyTrackPatch(id, patch, quiet = false) {
  const tr = S.tracks.find((t) => t.id === id);
  if (!tr) return;
  Object.assign(tr, patch);
  engine.update(id, { ...patch, audible: audibleOf(tr) });

  if (quiet) {
    queuePatch(id, patch); // 本地状态已更新，不再用服务端回包覆盖 S
    if ('start' in patch) timeline.redrawAll();
    return;
  }

  api.patchTrack(id, patch)
    .then((r) => {
      S = r.state;
      render(true);
    })
    .catch((e) => toast(e.message, 'err'));
}

async function deleteTrack(id) {
  const tr = S.tracks.find((t) => t.id === id);
  if (!tr) return;
  if (
    !(await askConfirm(
      '删除这条轨道？',
      `「${tr.name}」以及它的音频文件会一起删除，无法恢复。`,
      '删除'
    ))
  )
    return;
  try {
    clearTimeout(patchTimers.get(id));
    patchTimers.delete(id);
    pendingPatch.delete(id);
    const r = await api.deleteTrack(id);
    S = r.state;
    mixerSig = '';
    render(true);
    toast('已删除轨道');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* ------------------------------------------------------------------ 播放 */
async function togglePlay() {
  if (!S.tracks.length) { toast('先导入一首歌'); return; }
  if (playing) { pause(); return; }
  await playFrom(engine.position());
}

async function playFrom(from) {
  await engine.resume();
  busy(true, '准备播放…');
  await engine.preload(S.tracks);
  busy(false);
  engine.start(playList(), from);
  playing = true;
  $('#btnPlay').classList.add('playing');
  $('#icoPlay').innerHTML = '<rect x="6.5" y="5" width="3.6" height="14" rx="1.2" fill="currentColor"/><rect x="13.9" y="5" width="3.6" height="14" rx="1.2" fill="currentColor"/>';
  loop();
}

function pause() {
  engine.pause();
  playing = false;
  $('#btnPlay').classList.remove('playing');
  $('#icoPlay').innerHTML = '<path d="M8 5.5v13l11-6.5z" fill="currentColor"/>';
  $('#curTime').textContent = fmt(engine.position());
}

function stop() {
  engine.stop();
  playing = false;
  $('#btnPlay').classList.remove('playing');
  $('#icoPlay').innerHTML = '<path d="M8 5.5v13l11-6.5z" fill="currentColor"/>';
  $('#curTime').textContent = fmt(0);
  timeline.setPlayhead(0);
  updateMeters(true);
}

function seek(t) {
  const total = totalDuration();
  t = Math.max(0, Math.min(total, t));
  if (playing) {
    engine.stopSources();
    engine.off = t;
    engine.start(playList(), t);
  } else {
    engine.off = t;
  }
  $('#curTime').textContent = fmt(t);
  timeline.setPlayhead(t);
}

function loop() {
  cancelAnimationFrame(rafId);
  // 时间码只在文字真的变了才写 DOM（每帧写会让整条 footer 反复重排）
  let lastText = '';
  const step = () => {
    if (!playing) return;
    const t = engine.position();
    const txt = fmt(t);
    if (txt !== lastText) { lastText = txt; $('#curTime').textContent = txt; }
    timeline.setPlayhead(t);
    updateMeters();
    if (t > totalDuration() + 0.25) { stop(); return; }
    rafId = requestAnimationFrame(step);
  };
  rafId = requestAnimationFrame(step);
}

function updateMeters(idle = false) {
  S.tracks.forEach((t) => {
    const el = $(`.strip[data-id="${t.id}"] .meter i`);
    if (!el) return;
    const lv = idle || !playing ? 0 : engine.level(t.id);
    const h = Math.min(100, Math.pow(lv, 0.65) * 118);
    el.style.height = h + '%';
  });
}

/* ------------------------------------------------------------------ 导入 */
async function importFiles(files) {
  const list = Array.from(files).filter((f) => f.size > 0);
  if (!list.length) return;
  const wasEmpty = !S.tracks.length;
  for (const f of list) {
    try {
      busy(true, `正在导入 ${f.name}`, '解码 → 编码 → 落盘');
      const ab = await f.arrayBuffer();
      const base = f.name.replace(/\.[^.]+$/, '');
      const isWav = /\.wav$/i.test(f.name);
      let buf = null;
      try {
        buf = await engine.init().decodeAudioData(ab.slice(0));
      } catch {
        buf = null; // 浏览器解不了（wma / aiff / ape 等）→ 交给服务端 ffmpeg
      }
      let r;
      if (isWav) {
        // WAV 原样上传可保留原始位深；服务端手写 RIFF 解析（含 float / EXTENSIBLE）
        try {
          // 必须把带后缀的真实文件名传过去：服务端靠后缀判断格式（mp3/m4a 解码）
          r = await api.upload(f.name, f);
        } catch (e) {
          if (!buf) throw e;
          busy(true, `正在转换 ${f.name}`, '重新编码为标准 WAV');
          r = await api.upload(base + '.wav', AudioEngine.encodeWav(buf));
        }
      } else {
        // 非 WAV：把原文件直接交给服务端解码，这样 MP3/FLAC/M4A 里的标题/艺术家/封面
        // 才能跟着进工程（浏览器解码出来的 WAV 是裸音频，标签会全部丢掉）
        let origErr = null;
        if (!capsReady || caps.ffmpeg !== false) {
          try {
            busy(true, `正在导入 ${f.name}`, '服务端解码 · 保留文件资料');
            r = await api.upload(f.name, f);
          } catch (e) {
            origErr = e;
          }
        }
        if (!r) {
          if (!buf) {
            if (origErr) throw origErr;
            throw new Error('这条音频浏览器和 ffmpeg 都解不开');
          }
          busy(true, `正在转换 ${f.name}`, '改用浏览器解码（该文件没有可读取的资料）');
          r = await api.upload(base + '.wav', AudioEngine.encodeWav(buf));
        }
      }
      if (buf) {
        engine.resolved.set(r.track.file, buf);
        timeline.setPeaks(r.track.file, AudioEngine.peaks(buf));
      } else {
        try {
          const loaded = await engine.load(r.track.file);
          timeline.setPeaks(r.track.file, AudioEngine.peaks(loaded));
        } catch {
          /* 波形稍后由 render 再取 */
        }
      }
      S = r.state;
      render(true);
      busy(false);
      toast(`已导入「${r.track.name}」（${fmt(r.track.duration).slice(0, 5)}）`, 'ok');
    } catch (e) {
      busy(false);
      toast(`导入失败：${e.message}`, 'err');
    }
  }
  // 第一次导入（工程原本是空的）自动缩放到"整首都看得见"，长歌也不会只露出开头 1 分钟
  if (wasEmpty && S.tracks.length) timeline.fit();
}

/* 分轨面板底部说明：按引擎与设备给出真实预期 */
function updateSepNote() {
  const el = $('#sepNote');
  const dev = $('#sepDevice');
  const dq = caps.demucs_info || {};
  if (dev) {
    if (!dq.available) {
      dev.innerHTML = 'Demucs：<b>未安装</b>（当前只有 DSP 快速分轨）。装好后会自动切到显卡推理，不用改任何设置。';
    } else if (dq.device === 'cuda') {
      dev.innerHTML = `Demucs：<b>已安装 · 自动检测到 GPU</b> <code>${esc(dq.gpu || 'CUDA')}</code> · torch ${esc(dq.torch || '?')} · 模型 ${esc(dq.model || 'htdemucs')}`;
    } else {
      dev.innerHTML = `Demucs：<b>已安装 · 只识别到 CPU</b> · torch ${esc(dq.torch || '?')}（有显卡但这里是 CPU，通常是 torch 装的是 CPU 版）`;
    }
  }
  if (!el) return;
  if (sepEngine === 'demucs') {
    if (dq.device === 'cuda') {
      el.innerHTML = `Demucs（GPU）：质量接近商业 stem，实测约 <strong>2 倍实时</strong>（一首 5 分钟的歌 3–5 分钟）。当前设备：<code>${esc(dq.gpu || 'CUDA')}</code>`;
    } else {
      el.innerHTML = 'Demucs（CPU）：质量接近商业 stem，但<strong>很慢</strong>——本机实测约慢于实时 30–40 倍，一首 5 分钟的歌要 2–3 小时。想走显卡就双击 <code>tools\\install-torch-cuda.bat</code> 换成 CUDA 版 torch。';
    }
  } else {
    el.innerHTML = 'DSP 分轨是快速预览级：鼓/贝斯分离较干净，人声轨会带少量伴奏串音。需要更高质量可自行 <code>pip install demucs</code> 后选 Demucs。';
  }
}

/* ------------------------------------------------------------------ 分轨 */
async function runSeparate() {
  const id = $('#sepTrack').value;
  if (!id) { toast('没有可分离的轨道'); return; }
  const stems = $$('#sepStems input:checked').map((i) => i.value);
  if (!stems.length) { toast('至少选择一个输出轨'); return; }
  try {
    busy(true, '正在分离音轨…', sepEngine === 'demucs' ? '神经网络推理（较慢）' : '本机 DSP 计算');
    await flushPatches();
    const r = await api.separate({ trackId: id, engine: sepEngine, stems });
    S = r.state;
    for (const t of r.tracks) {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
    }
    mixerSig = '';
    render(true);
    busy(false);
    if (r.warning) toast(r.warning, 'err');
    toast(`分轨完成 · ${r.engine === 'demucs' ? 'Demucs' : 'DSP'} · ${r.elapsed}s`, 'ok');
    closeDrawer();
  } catch (e) {
    busy(false);
    toast(`分轨失败：${e.message}`, 'err');
  }
}

/* ------------------------------------------------------------------ 编曲 */
async function runArrange() {
  const parts = {};
  $$('#arrParts input').forEach((i) => { parts[i.value] = i.checked; });
  if (!Object.values(parts).some(Boolean)) { toast('至少选择一个声部'); return; }
  const align = $('#arrAlign').value;
  const start = align === 'end' ? totalDuration() : parseFloat($('#arrStart').value || '0');
  try {
    busy(true, '正在合成编曲…', '鼓组 / 贝斯 / 和弦 / 琶音 / 弦乐 / 旋律');
    await flushPatches();
    const r = await api.arrange({
      bpm: parseFloat($('#bpmInput').value || S.bpm || 96),
      key: $('#arrKey').value,
      scale: $('#arrScale').value,
      genre: $('#arrGenre').value,
      bars: parseInt($('#arrBars').value || '8', 10),
      progression: $('#arrProg').value,
      parts,
      start,
      useSamples: arrSource === 'sample',
      humanize: parseFloat($('#arrHum').value || '0.35'),
      useInstruments: arrSource === 'sample' && !!(caps.instruments && caps.instruments.length),
      chordsInst: ($('#arrTimbre') && $('#arrTimbre').value) || 'auto',
      leadInst: ($('#arrLeadTimbre') && $('#arrLeadTimbre').value) || 'auto',
      padInst: ($('#arrPadTimbre') && $('#arrPadTimbre').value) || 'auto',
      bassInst: ($('#arrBassTimbre') && $('#arrBassTimbre').value) || 'auto',
    });
    S = r.state;
    for (const t of r.tracks) {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
    }
    mixerSig = '';
    render(true);
    busy(false);
    toast(`已生成 ${r.tracks.length} 条编曲轨 · ${r.elapsed}s`, 'ok');
    closeDrawer();
  } catch (e) {
    busy(false);
    toast(`编曲失败：${e.message}`, 'err');
  }
}

/* ------------------------------------------------------ 一键智能配乐 */
const PICK_LABELS = {
  chords: ['原声钢琴', 'Wurlitzer 电钢', 'Rhodes 电钢', '管风琴', '电吉他', '班卓琴', '马林巴',
    '大提琴', '萨克斯', '二胡', '钢鼓', '长笛', '中世纪里拉琴', '风笛'],
  bass: ['电贝斯', '大号'],
  pad: ['大提琴', '管风琴', 'Rhodes', '钢琴', '萨克斯', '二胡', '长笛'],
  lead: ['长笛', '萨克斯', '二胡', '钢鼓', '里拉琴', '班卓琴', '风笛'],
};
const PICK_ORDER = {
  chords: ['piano', 'epiano', 'rhodes', 'organ', 'guitar', 'ganjo', 'marimba', 'cello', 'sax', 'erhu', 'steeldrum', 'flute', 'cithara', 'squidpipes'],
  bass: ['bass', 'tuba'],
  pad: ['cello', 'organ', 'rhodes', 'piano', 'sax', 'erhu', 'flute'],
  lead: ['flute', 'sax', 'erhu', 'steeldrum', 'cithara', 'ganjo', 'squidpipes'],
};

function renderAutoTimbreOptions() {
  const have = new Set((caps.instruments || []).map((i) => i.id));
  const maps = [['autoChordsInst', 'chords'], ['autoBassInst', 'bass'],
    ['autoPadInst', 'pad'], ['autoLeadInst', 'lead']];
  for (const [sel, slot] of maps) {
    const el = $('#' + sel);
    if (!el) continue;
    const keep = el.value;
    const ids = PICK_ORDER[slot].filter((id) => have.has(id));
    const labels = PICK_LABELS[slot];
    el.innerHTML = '<option value="auto">自动</option>' +
      ids.map((id) => {
        const i = PICK_ORDER[slot].indexOf(id);
        return `<option value="${id}">${esc(labels[i] || id)}</option>`;
      }).join('');
    if (keep) el.value = keep;
  }
}

async function runAutoscore() {
  const id = $('#autoTrack').value;
  if (!id) { toast('先选一条音轨'); return; }
  const parts = {};
  $$('#autoParts input').forEach((i) => { parts[i.value] = i.checked; });
  if (!Object.values(parts).some(Boolean)) { toast('至少选一个声部'); return; }
  const info = $('#autoInfo');
  const levelDb = parseFloat($('#autoLevel').value || '-10');
  const manual = $('#autoPickMode .on') && $('#autoPickMode .on').dataset.v === 'manual';
  const pick = (sel) => (manual && $('#' + sel) ? $('#' + sel).value : 'auto');
  try {
    busy(true, '正在分析原曲…', '速度 / 第一小节 / 调性 / 和弦循环 / 节奏型');
    await flushPatches();
    const a = await api.songAnalysis({ trackId: id });
    const an = a.analysis || {};
    const g = an.groove || {};
    const hot = (arr) => (arr || []).map((v, i) => (v >= 0.6 ? i : -1)).filter((i) => i >= 0);
    info.className = 'note';
    info.innerHTML =
      `原曲分析 · <b>${an.bpm} BPM</b> · ${esc(an.key)} ${an.scale === 'minor' ? '小调' : '大调'} · ` +
      `第一小节 ${Number(an.beatOffset).toFixed(2)} s · 循环 ${an.loopBars} 小节 <b>${esc((an.loop || []).join('-'))}</b> · ` +
      `${an.sections ? an.sections.length : 0} 个段落（${a.elapsed}s）` +
      (g.kick ? `<br>节奏型 · 底鼓落格 ${hot(g.kick).join('/') || '—'} · 军鼓 ${hot(g.snare).join('/') || '—'} · ` +
        `踩镲 ${hot(g.hat).length} 格 · 密度 ${Math.round((g.density || 0) * 100)}%` : '');
    busy(true, '正在生成配乐…', manual ? '按你选的乐器分轨渲染' : '自动挑音色 · 按段落平铺对齐');
    const r = await api.autoscore({
      trackId: id, analysis: an, genre: $('#autoGenre').value, parts,
      levelDb, chorusDb: 1.5, fadeOut: 2.5, humanize: 0.35,
      split: !!($('#autoSplit') && $('#autoSplit').checked),
      align: !!($('#autoAlign') && $('#autoAlign').checked),
      sparse: !!($('#autoMode button.on[data-v="ornament"]')),
      chordsInst: pick('autoChordsInst'), bassInst: pick('autoBassInst'),
      padInst: pick('autoPadInst'), leadInst: pick('autoLeadInst'),
    });
    S = r.state;
    const made = r.tracks || [r.track];
    for (const t of made) {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
    }
    mixerSig = '';
    render(true);
    busy(false);
    const m = r.meta || {};
    info.innerHTML += m.align
      ? ` → 已按原曲 ${m.barCount} 个小节逐小节对齐生成 <b>${made.length} 条分轨</b>` +
        `（${(m.stems || []).join(' / ')}），逐小节换和弦 ${m.chordChanges} 次，铺满 ${m.duration}s（${r.elapsed}s）`
      : m.stems
        ? ` → 已生成 <b>${made.length} 条分轨</b>（${m.stems.join(' / ')}），铺满 ${m.duration}s（${r.elapsed}s）`
        : ` → 已生成配乐轨：${m.loopBars} 小节循环铺满 ${m.duration}s，音量 ${m.levelDb} dB（${r.elapsed}s）`;
    toast(`智能配乐完成 · ${made.length} 条${m.align ? ' · 逐小节对齐' : ''} · ${m.bpm} BPM · ${r.elapsed}s`, 'ok');
  } catch (e) {
    busy(false);
    info.className = 'note';
    info.textContent = '配乐失败：' + e.message;
    toast(`智能配乐失败：${e.message}`, 'err');
  }
}

/* ------------------------------------------------------------------ AI 生成（ACE-Step 外挂） */
let aceTimer = 0;
let aceTask = '';

async function loadAceConfig() {
  try {
    const r = await api.ace();
    $('#aceBase').value = (r.config && r.config.base) || 'http://127.0.0.1:8001';
    $('#aceSteps').value = (r.config && r.config.inference_steps) || 8;
    const box = $('#aceResult');
    if (r.reachable) {
      box.className = 'result show ok';
      box.innerHTML = `服务可用 · ${esc(r.config.base)}${r.models.length ? ' · 模型 ' + esc(r.models.slice(0, 3).join(' / ')) : ''}`;
    } else {
      box.className = 'result show';
      box.innerHTML = `当前连不上 ${esc(r.config.base)}${r.error ? ' · ' + esc(r.error) : ''} —— 可以先点「测试连接」，或改成你自己的服务地址。`;
    }
  } catch (e) {
    toast('读取 AI 设置失败：' + e.message, 'err');
  }
}

async function testAce() {
  const box = $('#aceResult');
  box.className = 'result show';
  box.textContent = '正在连接…';
  try {
    const r = await api.aceTest({ base: $('#aceBase').value.trim() });
    if (r.reachable) {
      box.className = 'result show ok';
      box.innerHTML = `连接成功 · ${esc(r.base)}${r.models.length ? ' · 模型 ' + esc(r.models.slice(0, 3).join(' / ')) : ''}`;
    } else {
      box.className = 'result show';
      box.textContent = `连不上 ${r.base}：${r.error || '服务没启动'}`;
    }
  } catch (e) {
    box.textContent = '连接失败：' + e.message;
  }
}

async function runAce() {
  const prompt = $('#acePrompt').value.trim();
  if (!prompt) { toast('先写一句提示词'); return; }
  const box = $('#aceResult');
  try {
    await api.aceConfig({
      base: $('#aceBase').value.trim(),
      api_key: $('#aceKey').value,
      inference_steps: parseInt($('#aceSteps').value || '8', 10),
    });
    busy(true, '正在提交生成任务…', '交给 ACE-Step 服务排队');
    const job = await api.aceGenerate({
      prompt,
      duration: parseFloat($('#aceDur').value || '30'),
      bpm: parseInt($('#aceBpm').value || '96', 10),
      steps: parseInt($('#aceSteps').value || '8', 10),
      name: $('#aceName').value || 'AI 生成',
    });
    aceTask = job.taskId;
    let polls = 0;
    const tick = async () => {
      aceTimer = 0;
      try {
        const st = await api.aceStatus({ taskId: aceTask, name: $('#aceName').value || 'AI 生成' });
        if (st.done) {
          busy(false);
          S = st.state;
          for (const t of S.tracks) {
            try {
              const buf = await engine.load(t.file);
              timeline.setPeaks(t.file, AudioEngine.peaks(buf));
            } catch { /* 其它轨已缓存，忽略 */ }
          }
          mixerSig = '';
          render(true);
          box.className = 'result show ok';
          box.innerHTML = `生成完成，已加入轨道「${esc(st.track.name)}」（${(st.track.duration || 0).toFixed(1)}s）`;
          toast('AI 生成完成', 'ok');
          closeDrawer();
          return;
        }
        polls += 1;
        busy(true, 'AI 正在生成…', `${st.label || '生成中'}${st.progress ? ' · ' + st.progress : ''}`);
        box.className = 'result show';
        box.textContent = `${st.label || '生成中'}（第 ${polls} 次查询）${st.progress ? ' · ' + st.progress : ''}`;
        if (polls > 240) {
          busy(false);
          box.textContent = '等太久了，先停在这里：可以稍后重新提交，或检查服务端日志。';
          return;
        }
        aceTimer = setTimeout(tick, 2500);
      } catch (e) {
        busy(false);
        box.className = 'result show';
        box.textContent = '查询失败：' + e.message;
      }
    };
    aceTimer = setTimeout(tick, 1200);
  } catch (e) {
    busy(false);
    box.className = 'result show';
    box.textContent = '生成失败：' + e.message;
  }
}

/* ------------------------------------------------------------------ 导出 */
let endCurve = 'cos';
let fixFmt = 'wav';
let batchFmt = 'wav';

const END_LS = 'stemlab.end';
const RELEASE_LS = 'stemlab.release';
let loudPresets = null;

function loudPayload() {
  const preset = $('#loudPreset').value;
  return {
    on: $('#loudOn').checked && preset !== 'off',
    preset,
    lufs: parseFloat($('#loudLufs').value || '-14'),
    ceiling: parseFloat($('#loudCeil').value || '-1'),
  };
}

function trimPayload() {
  return { on: $('#trimOn').checked, head: 1.5, tail: 0.5 };
}

function tagPayloadForExport() {
  if (!$('#expTagOn').checked) return { on: false };
  const fields = {};
  $$('[data-tag]').forEach((el) => {
    const v = (el.value || '').trim();
    if (v) fields[el.dataset.tag] = v;
  });
  const out = { on: true, fields };
  if (tagCoverAction === 'set' && tagCoverData) out.coverB64 = tagCoverData;
  return out;
}

function endPayload() {
  return {
    on: $('#endOn').checked,
    auto: $('#endAuto').checked,
    fadeOut: parseFloat($('#endFade').value || '3'),
    fadeIn: parseFloat($('#endIn').value || '0'),
    tail: parseFloat($('#endTail').value || '0.3'),
    curve: endCurve,
  };
}

function saveEndPrefs() {
  try {
    localStorage.setItem(END_LS, JSON.stringify(endPayload()));
    localStorage.setItem(RELEASE_LS, JSON.stringify({
      loud: loudPayload(), trim: $('#trimOn').checked, tag: $('#expTagOn').checked,
    }));
  } catch (e) { /* 隐私模式忽略 */ }
}

function loadReleasePrefs() {
  let p = null;
  try { p = JSON.parse(localStorage.getItem(RELEASE_LS) || 'null'); } catch (e) { p = null; }
  if (!p) return;
  if (p.loud) {
    if (p.loud.preset) $('#loudPreset').value = p.loud.preset;
    if (isFinite(p.loud.lufs)) $('#loudLufs').value = p.loud.lufs;
    if (isFinite(p.loud.ceiling)) $('#loudCeil').value = p.loud.ceiling;
    $('#loudOn').checked = !!p.loud.on;
  }
  $('#trimOn').checked = !!p.trim;
  $('#expTagOn').checked = !!p.tag;
  syncLoudCustom();
}

function syncLoudCustom() {
  const isCustom = $('#loudPreset').value === 'custom';
  $('#loudCustomWrap').style.display = isCustom ? '' : 'none';
}

function loadEndPrefs() {
  let p = null;
  try { p = JSON.parse(localStorage.getItem(END_LS) || 'null'); } catch (e) { p = null; }
  if (!p) return;
  if (typeof p.on === 'boolean') $('#endOn').checked = p.on;
  if (typeof p.auto === 'boolean') $('#endAuto').checked = p.auto;
  if (isFinite(p.fadeOut)) $('#endFade').value = p.fadeOut;
  if (isFinite(p.fadeIn)) $('#endIn').value = p.fadeIn;
  if (isFinite(p.tail)) $('#endTail').value = p.tail;
  if (p.curve === 'linear' || p.curve === 'cos') {
    endCurve = p.curve;
    $$('#endCurve button').forEach((b) => b.classList.toggle('on', b.dataset.v === endCurve));
  }
  $('#endFade').disabled = $('#endAuto').checked;
}

function exportPayload() {
  return {
    filename: ($('#expName').value || 'mixdown').trim(),
    format: expFmt,
    masterGain: parseFloat($('#masterVol').value || '1'),
    masterFx: S.master_fx,
    end: endPayload(),
    loud: loudPayload(),
    trim: trimPayload(),
    tag: tagPayloadForExport(),
    stamp: $('#expStamp') ? $('#expStamp').checked : true,
    tracks: S.tracks.map((t) => ({
      id: t.id, gain: t.gain, pan: t.pan, mute: t.mute, solo: t.solo, start: t.start, fx: t.fx,
    })),
  };
}

async function runExport() {
  if (!S.tracks.length) { toast('还没有音轨'); return false; }
  try {
    busy(true, '正在导出混音…', '按当前音量 / 声像 / 静音状态合成');
    await flushPatches();
    const r = await api.exportMix(exportPayload());
    busy(false);
    const box = $('#expResult');
    box.classList.add('show');
    const endInfo = (r.result && r.result.end) || {};
    const endTxt = endInfo.applied
      ? `淡出 ${endInfo.fade_out} s · 淡入 ${endInfo.fade_in} s · 尾部静音 ${endInfo.tail} s · ${endInfo.curve === 'linear' ? '直线' : 'S 曲线'}${endInfo.silent_tail_kept ? ' · 淡出收在音乐末尾' : ''}`
      : '结尾未处理';
    const loudInfo = (r.result && r.result.loud) || {};
    const loudTxt = loudInfo.applied
      ? `${loudInfo.before_lufs} → ${loudInfo.after_lufs} LUFS（${loudInfo.gain_db > 0 ? '+' : ''}${loudInfo.gain_db} dB，真峰值 ${loudInfo.after_tp_db} dBTP${loudInfo.limited ? '，已限幅' : ''}）`
      : '未做响度归一';
    const trimInfo = (r.result && r.result.trim) || {};
    const trimTxt = trimInfo.applied
      ? `裁掉头 ${trimInfo.cut_head} s / 尾 ${trimInfo.cut_tail} s`
      : '头尾未裁';
    const tagInfo = r.tag;
    const tagTxt = !tagInfo ? '未写入' : (tagInfo.error && !tagInfo.written.length)
      ? `写入失败：${esc(tagInfo.error)}`
      : `已写入 ${tagInfo.written.join(' / ')}`;
    const prov = (r.result && r.result.provenance) || {};
    const provRow = prov.ok && prov.eid
      ? `<div class="result-item"><span>来源凭证</span><em>单号 ${esc(prov.eid)} · <a href="/api/export/cert?eid=${encodeURIComponent(prov.eid)}" target="_blank">下载凭证 PDF</a></em></div>`
      : (prov.error ? `<div class="result-item"><span>来源凭证</span><em>${esc(prov.error)}</em></div>` : '');
    box.innerHTML = `
      <div class="result-item"><span>WAV 24bit</span><a href="${r.url}" download>下载</a></div>
      ${r.mp3_url ? `<div class="result-item"><span>MP3 320k</span><a href="${r.mp3_url}" download>下载</a></div>` : ''}
      ${r.result && r.result.mp3_error ? `<div class="result-item"><span>MP3</span><em>${esc(r.result.mp3_error)}</em></div>` : ''}
      <div class="result-item"><span>结尾</span><em>${esc(endTxt)}</em></div>
      <div class="result-item"><span>响度</span><em>${esc(loudTxt)}</em></div>
      <div class="result-item"><span>头尾</span><em>${esc(trimTxt)}</em></div>
      <div class="result-item"><span>资料</span><em>${tagTxt}</em></div>
      ${provRow}
      <div class="result-item"><span>保存位置</span><code>${esc(r.dir)}</code></div>
      <div class="tryout">
        <audio id="expAudio" controls preload="none" src="${r.url}"></audio>
        <button class="btn small" id="btnTail">试听最后 8 秒</button>
      </div>
      <button class="btn small" id="btnOpenDir">打开导出文件夹</button>`;
    const tailBtn = $('#btnTail');
    const au = $('#expAudio');
    if (tailBtn && au) {
      tailBtn.addEventListener('click', () => {
        const dur = r.result ? r.result.duration : au.duration;
        try {
          au.currentTime = Math.max(0, (dur || au.duration || 0) - 8);
          au.play().catch(() => toast('浏览器拦了自动播放，点一下播放键', 'err'));
        } catch (e) { toast('这条浏览器播不了，直接打开文件听', 'err'); }
      });
    }
    $('#btnOpenDir').addEventListener('click', () => api.openFolder(r.dir).catch((e) => toast(e.message, 'err')));
    toast(`导出完成 · ${fmt(r.result.duration).slice(0, 5)}`, 'ok');
    if (r.result && r.result.mp3_error) toast(r.result.mp3_error, 'err');
    return true;
  } catch (e) {
    busy(false);
    toast(`导出失败：${e.message}`, 'err');
    return false;
  }
}

async function runExportStems() {
  if (!S.tracks.length) { toast('还没有音轨'); return; }
  try {
    busy(true, '正在导出分轨…', '每条轨道一个独立文件');
    await flushPatches();
    const r = await api.exportStems(exportPayload());
    busy(false);
    const box = $('#expResult');
    box.classList.add('show');
    const sprov = r.provenance || {};
    box.innerHTML = `
      <div class="result-item"><span>已导出 ${r.files.length} 个分轨文件</span><code>${esc(r.dir)}</code></div>
      ${sprov.ok && sprov.eid ? `<div class="result-item"><span>来源凭证</span><em>单号 ${esc(sprov.eid)} · <a href="/api/export/cert?eid=${encodeURIComponent(sprov.eid)}" target="_blank">下载凭证 PDF</a></em></div>` : ''}
      <button class="btn small" id="btnOpenDir">打开导出文件夹</button>`;
    $('#btnOpenDir').addEventListener('click', () => api.openFolder(r.dir).catch((e) => toast(e.message, 'err')));
    toast(`分轨导出完成 · ${r.files.length} 个文件`, 'ok');
  } catch (e) {
    busy(false);
    toast(`导出失败：${e.message}`, 'err');
  }
}

/* ------------------------------------------------------------------ 结尾曲线 */
function drawTailChart(canvas, curve, abrupt) {
  if (!canvas || !curve || !curve.levels || !curve.levels.length) return;
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = canvas.clientHeight || 84;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  const lv = curve.levels;
  const top = 0.0;            // 0 dBFS
  const bottom = -60.0;
  const y = (db) => {
    const v = Math.max(bottom, Math.min(top, db));
    return 4 + (h - 10) * (1 - (v - bottom) / (top - bottom));
  };
  const x = (i) => 2 + (w - 4) * (i / Math.max(1, lv.length - 1));
  // 网格
  ctx.strokeStyle = 'rgba(255,255,255,0.07)';
  ctx.lineWidth = 1;
  [-6, -18, -30, -42].forEach((db) => {
    ctx.beginPath(); ctx.moveTo(0, y(db)); ctx.lineTo(w, y(db)); ctx.stroke();
  });
  // 电平折线 + 填充
  const grad = ctx.createLinearGradient(0, 4, 0, h - 6);
  grad.addColorStop(0, abrupt ? 'rgba(255,138,138,0.55)' : 'rgba(139,240,194,0.5)');
  grad.addColorStop(1, 'rgba(120,120,255,0.02)');
  ctx.beginPath();
  ctx.moveTo(x(0), h - 2);
  lv.forEach((db, i) => ctx.lineTo(x(i), y(db)));
  ctx.lineTo(x(lv.length - 1), h - 2);
  ctx.closePath();
  ctx.fillStyle = grad;
  ctx.fill();
  ctx.beginPath();
  lv.forEach((db, i) => (i ? ctx.lineTo(x(i), y(db)) : ctx.moveTo(x(i), y(db))));
  ctx.strokeStyle = abrupt ? '#ff8a8a' : '#8ef0c2';
  ctx.lineWidth = 1.4;
  ctx.stroke();
  // 刀口位置
  if (abrupt && curve.cut !== null && curve.cut !== undefined && curve.cut_db > 6) {
    const cx = x(curve.cut);
    ctx.strokeStyle = 'rgba(255,138,138,0.9)';
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(cx, 2); ctx.lineTo(cx, h - 2); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#ff8a8a';
    ctx.font = '10px system-ui, sans-serif';
    const label = `-${Math.round(curve.cut_db)} dB`;
    const tx = Math.min(cx + 4, w - 42);
    ctx.fillText(label, tx, 12);
  }
}

/* ------------------------------------------------------------------ 发行前检查 */
function dbCell(v) {
  return v === null || v === undefined || !isFinite(v) ? '—' : `${v} dB`;
}

async function runReleaseCheck() {
  if (!S.tracks.length) { toast('还没有音轨'); return; }
  const box = $('#relReport');
  box.classList.add('show');
  box.innerHTML = '<p class="note">正在渲染并分析整首混音（长的歌要几秒）…</p>';
  try {
    await flushPatches();
    const r = await api.releaseCheck(exportPayload());
    const d = r.report;
    const endOk = !d.end.abrupt;
    const rows = [
      ['时长', `${Math.floor(d.duration / 60)}:${String(Math.round(d.duration % 60)).padStart(2, '0')}`],
      ['结尾', endOk ? '正常收尾' : `截断（最后 20ms ${d.end.rms_db} dBFS）`],
      ['峰值', dbCell(d.peak_db)],
      ['真峰值', dbCell(d.true_peak_db)],
      ['响度', d.lufs === null ? '全程静音' : `${d.lufs} LUFS`],
      ['削顶样本', d.clip],
      ['头部静音', `${d.head_silence} s`],
      ['尾部静音', `${d.tail_silence} s`],
    ];
    box.innerHTML = `
      <div class="rep-hd">${endOk ? '✓ 结尾可以直接发' : '✗ 结尾会被平台拒收'}
        <span class="rep-sub">${d.duration}s · ${d.tracks} 轨</span></div>
      <div class="rep-grid">${rows.map(([k, v]) => `<div><span>${k}</span><b>${esc(String(v))}</b></div>`).join('')}</div>
      ${d.tail_curve ? `<div class="tail-chart-wrap"><span class="tail-chart-lbl">最后 10 秒电平${endOk ? '' : '（红线=刀口位置）'}</span>
        <canvas id="tailChart" class="tail-chart"></canvas></div>` : ''}
      ${d.fade_suggest > 0 ? `<div class="rep-fix">建议淡出 <b>${d.fade_suggest} s</b>
        <button class="btn small" id="btnUseFade">按建议设置</button></div>` : ''}
      ${d.issues.length ? `<ul class="rep-issues">${d.issues.map((i) => `<li class="${i.level}">${esc(i.text)}</li>`).join('')}</ul>` : '<p class="note">没有发现其他问题。</p>'}`;
    if (d.tail_curve) drawTailChart($('#tailChart'), d.tail_curve, !endOk);
    const use = $('#btnUseFade');
    if (use) {
      use.addEventListener('click', () => {
        $('#endAuto').checked = false;
        $('#endFade').disabled = false;
        $('#endFade').value = d.fade_suggest;
        $('#endOn').checked = true;
        saveEndPrefs();
        toast(`已设为淡出 ${d.fade_suggest} s，重新渲染试听确认后导出`, 'ok');
      });
    }
  } catch (e) {
    box.innerHTML = `<p class="note">检查失败：${esc(e.message)}</p>`;
  }
}

/* ------------------------------------------------------------------ 成品处理：先在工程内试听 */
let abSide = 'before';
let abUrls = { before: '', after: '' };
let abBusy = false;

function setAbSide(v) {
  const at = $('#abAudio');
  if (!abUrls[v]) {
    // 设置改过之后旧试听就失效了，别让按钮看起来像坏了
    $$('#abPick button').forEach((b) => b.classList.toggle('on', b.dataset.v === v));
    toast('设置改动过了，先点「① 渲染处理后的成品」重新渲染', 'err');
    return;
  }
  abSide = v;
  $$('#abPick button').forEach((b) => b.classList.toggle('on', b.dataset.v === v));
  if (!at) return;
  const pos = Number.isFinite(at.currentTime) ? at.currentTime : 0;
  const wasPlaying = !at.paused;
  let done = false;
  const restore = () => {
    if (done) return;
    const d = at.duration;
    if (!Number.isFinite(d) || d <= 0) return;   // 元数据还没到，等下一个事件
    done = true;
    try { at.currentTime = Math.max(0, Math.min(pos, d - 0.1)); } catch (e) { /* 忽略 */ }
    if (wasPlaying) at.play().catch(() => {});
  };
  const onMeta = () => restore();
  at.addEventListener('loadedmetadata', onMeta);
  at.addEventListener('canplay', onMeta);
  setTimeout(() => { at.removeEventListener('loadedmetadata', onMeta); at.removeEventListener('canplay', onMeta); }, 15000);
  at.src = abUrls[v];
  try { at.load(); } catch (e) { /* 忽略 */ }
  if (at.readyState >= 1) restore();
}

async function runPreview() {
  if (!S.tracks.length) { toast('还没有音轨'); return; }
  if (abBusy) return;
  const info = $('#abInfo');
  abBusy = true;
  info.innerHTML = '正在按当前设置渲染…（4 分钟的歌约 20–40 秒）';
  try {
    await flushPatches();
    const r = await api.preview(exportPayload());
    const b = r.before || {};
    const a = r.after || {};
    const e = r.end || {};
    const l = r.loud || {};
    const t = r.trim || {};
    abUrls = { before: r.before_url, after: r.after_url };
    const lines = [
      `<div class="ab-kv"><span>时长</span><b>${fmt(b.duration).slice(0, 5)} → ${fmt(a.duration).slice(0, 5)}</b></div>`,
      `<div class="ab-kv"><span>响度</span><b>${l.applied ? `${l.before_lufs} → ${l.after_lufs} LUFS` : '未做归一（' + (b.lufs === null ? '静音' : b.lufs + ' LUFS') + '）'}</b></div>`,
      `<div class="ab-kv"><span>真峰值</span><b>${b.true_peak_db} → ${a.true_peak_db} dBTP</b></div>`,
      `<div class="ab-kv"><span>结尾</span><b>${e.applied ? `淡出 ${e.fade_out} s · 尾部静音 ${e.tail} s${e.silent_tail_kept ? ' · 淡出收在音乐末尾' : ''}` : '未处理'}</b></div>`,
      `<div class="ab-kv"><span>头尾空白</span><b>${t.applied ? `裁掉 头 ${t.cut_head} s / 尾 ${t.cut_tail} s` : '未裁'}</b></div>`,
      `<div class="ab-kv"><span>结尾判定</span><b>${a.abrupt ? '仍有截断感（加大淡出）' : '正常收尾，平台不会挑'}</b></div>`,
    ];
    info.innerHTML = `<div class="ab-grid">${lines.join('')}</div>
      <p class="note">下面用「原声 / 处理后」切换试听，开关就在同一个播放位置，方便直接对比。</p>`;
    const at = $('#abAudio');
    at.hidden = false;
    at.src = abUrls[abSide];
    at.play().catch(() => {});
    if (a.tail_curve) {
      const wrap = $('#abChartWrap');
      wrap.hidden = false;
      drawTailChart($('#abChart'), a.tail_curve, !!a.abrupt);
    }
    toast(`试听已就绪 · ${r.elapsed}s 渲染`, 'ok');
  } catch (err) {
    info.innerHTML = `<span class="bad">渲染失败：${esc(err.message)}</span>`;
  } finally {
    abBusy = false;
  }
}

async function exportFromMaster() {
  const ok = await runExport();
  if (ok) openDrawer('export');
}

/* ------------------------------------------------------------------ 修已导出的成品 */
async function runFadeFile() {
  const p = ($('#fixPath').value || '').trim().replace(/^"|"$/g, '');
  const box = $('#fixReport');
  if (!p) { toast('把成品文件路径贴进来', 'err'); return; }
  box.classList.add('show');
  box.innerHTML = '<p class="note">正在读取并处理…</p>';
  try {
    const r = await api.fadeFile({
      path: p, format: fixFmt, end: endPayload(),
    });
    const b = r.before, a = r.after;
    box.innerHTML = `
      <div class="rep-hd">${b.end.abrupt ? '✓ 已修好截断' : '✓ 已加淡出'}
        <span class="rep-sub">${a.duration}s</span></div>
      <div class="rep-grid">
        <div><span>原结尾</span><b>${b.end.rms_db} dBFS${b.end.abrupt ? '（截断）' : '（自检通过）'}</b></div>
        <div><span>新结尾</span><b>${a.end.rms_db} dBFS</b></div>
        <div><span>淡出</span><b>${r.end.fade_out} s</b></div>
        <div><span>尾部静音</span><b>${r.end.tail} s</b></div>
      </div>
      <p class="note">上传这个新文件再试一次；平台要是还判截断，把上面的「淡出」改成 3–4 秒再跑一遍（有些平台对尾巴要求比听感更严）。</p>
      <div class="result show">
        <div class="result-item"><span>WAV 24bit</span><a href="${r.url}" download>下载</a></div>
        ${r.mp3_url ? `<div class="result-item"><span>MP3 320k</span><a href="${r.mp3_url}" download>下载</a></div>` : ''}
        <div class="result-item"><span>保存位置</span><code>${esc(r.dir)}</code></div>
        <div class="tryout"><audio controls preload="none" src="${r.url}"></audio></div>
      </div>`;
    toast('处理完成，直接上传新文件即可', 'ok');
  } catch (e) {
    box.innerHTML = `<p class="note">处理失败：${esc(e.message)}</p>`;
  }
}

/* ------------------------------------------------------------------ 批量修文件夹 */
let batchTimer = 0;

async function runBatchFade() {
  const dir = ($('#batchDir').value || '').trim().replace(/^"|"$/g, '');
  const box = $('#batchReport');
  if (!dir) { toast('把文件夹路径贴进来', 'err'); return; }
  box.classList.add('show');
  box.innerHTML = '<p class="note">正在排队…</p>';
  try {
    const r = await api.fadeFolder({
      dir, format: batchFmt, end: endPayload(),
      trim: { on: $('#batchTrim').checked, head: 1.5, tail: 0.5 },
    });
    const tick = async () => {
      try {
        const s = await api.job(r.job);
        const j = s.job;
        const pct = Math.round((j.done / Math.max(1, j.total)) * 100);
        box.innerHTML = `
          <div class="rep-hd">${j.state === 'done' ? '✓ 批量处理完成' : '处理中…'}
            <span class="rep-sub">${j.done}/${j.total} · ${pct}%</span></div>
          <div class="bar"><i style="width:${pct}%"></i></div>
          <p class="note">${j.state === 'done' ? esc(j.out_dir) : '正在处理：' + esc(j.current || '')}</p>
          ${j.errors.length ? `<ul class="rep-issues">${j.errors.slice(0, 8).map((e) => `<li class="warn">${esc(e)}</li>`).join('')}</ul>` : ''}
          ${j.state === 'done' ? `<div class="row"><button class="btn small" id="btnOpenBatch">打开输出文件夹</button></div>` : ''}`;
        const open = $('#btnOpenBatch');
        if (open) {
          open.addEventListener('click', () => api.openFolder(j.out_dir, true)
            .catch((e) => toast(e.message, 'err')));
        }
        if (j.state !== 'done') batchTimer = setTimeout(tick, 1500);
        else toast(`批量完成：${j.files.length} 个文件`, 'ok');
      } catch (e) {
        box.innerHTML = `<p class="note">查进度失败：${esc(e.message)}</p>`;
      }
    };
    batchTimer = setTimeout(tick, 800);
  } catch (e) {
    box.innerHTML = `<p class="note">启动失败：${esc(e.message)}</p>`;
  }
}

/* ------------------------------------------------------------------ 效果器面板 */
let fxTrackId = '';
let irUrlCache = '';
let irTimer = 0;
let masterFxTimer = 0;

const FX_GROUPS = [
  {
    key: 'eq', name: '四段 EQ',
    fields: [
      ['hp', '低切', 16, 400, 1, 'Hz'],
      ['low', '低频', -18, 18, 0.5, 'dB'],
      ['mid', '中频', -18, 18, 0.5, 'dB'],
      ['midF', '中心', 200, 8000, 10, 'Hz'],
      ['midQ', 'Q', 0.3, 6, 0.1, ''],
      ['high', '高频', -18, 18, 0.5, 'dB'],
    ],
  },
  {
    key: 'comp', name: '压缩',
    fields: [
      ['thr', '阈值', -48, 0, 0.5, 'dB'],
      ['ratio', '比率', 1, 20, 0.1, ''],
      ['att', '启动', 0.5, 200, 0.5, 'ms'],
      ['rel', '释放', 20, 1000, 5, 'ms'],
      ['makeup', '补偿', 0, 18, 0.5, 'dB'],
    ],
  },
  {
    key: 'sat', name: '饱和 / 染色',
    fields: [
      ['drive', '驱动', 0, 1, 0.01, ''],
      ['mix', '混合', 0, 1, 0.01, ''],
    ],
  },
  {
    key: 'dly', name: '延迟',
    fields: [
      ['time', '时间', 20, 1200, 5, 'ms'],
      ['fb', '反馈', 0, 0.85, 0.01, ''],
      ['mix', '混合', 0, 1, 0.01, ''],
    ],
  },
  {
    key: 'rev', name: '混响发送',
    fields: [
      ['send', '发送量', 0, 1, 0.01, ''],
    ],
  },
];

const MASTER_GROUPS = [
  {
    key: 'limiter', name: '母带限幅',
    fields: [
      ['ceiling', '限幅上限', -12, 0, 0.5, 'dB'],
      ['release', '释放', 20, 800, 5, 'ms'],
    ],
  },
  {
    key: 'rev', name: '混响总线',
    fields: [
      ['size', '混响长度', 0.4, 6, 0.1, 's'],
      ['damp', '阻尼', 0, 1, 0.01, ''],
      ['return', '返回', 0, 1.5, 0.01, ''],
    ],
  },
  {
    key: 'tape', name: '磁带 TAPE',
    fields: [
      ['drive', '饱和', 0, 1, 0.01, ''],
      ['wow', '抖晃', 0, 1, 0.01, ''],
      ['flutter', '颤动', 0, 1, 0.01, ''],
      ['hiss', '底噪', -90, -30, 1, 'dB'],
      ['mix', '混合', 0, 1, 0.01, ''],
    ],
  },
  {
    key: 'noise', name: '噪声床 ROOM',
    fields: [
      ['level', '电平', -72, -24, 1, 'dB'],
    ],
  },
  {
    key: 'drift', name: '漂移 DRIFT',
    fields: [
      ['amount', '幅度', 0, 1, 0.01, ''],
    ],
  },
];

// 扁平化的 path 表，用于滑块数值格式化
const FX_MASTER = MASTER_GROUPS.flatMap((g) =>
  g.fields.map(([k, label, min, max, step, unit]) => [`${g.key}.${k}`, label, min, max, step, unit]));

const FX_PRESETS = {
  vocal: {
    label: '主唱人声',
    fx: {
      eq: { on: true, hp: 90, low: -2, mid: 1.5, midF: 2600, midQ: 1.1, high: 2 },
      comp: { on: true, thr: -22, ratio: 3.5, att: 6, rel: 140, makeup: 3 },
      sat: { on: false, drive: 0.2, mix: 0.15 },
      dly: { on: false, time: 230, fb: 0.22, mix: 0.12 },
      rev: { on: true, send: 0.18 },
    },
  },
  drum: {
    label: '鼓组',
    fx: {
      eq: { on: true, hp: 35, low: 3, mid: -1.5, midF: 400, midQ: 0.9, high: 2.5 },
      comp: { on: true, thr: -18, ratio: 4, att: 3, rel: 80, makeup: 2 },
      sat: { on: true, drive: 0.35, mix: 0.3 },
      dly: { on: false, time: 180, fb: 0.2, mix: 0.1 },
      rev: { on: true, send: 0.12 },
    },
  },
  bass: {
    label: '贝斯',
    fx: {
      eq: { on: true, hp: 30, low: 3.5, mid: -1, midF: 700, midQ: 1, high: -3 },
      comp: { on: true, thr: -20, ratio: 5, att: 5, rel: 120, makeup: 2.5 },
      sat: { on: true, drive: 0.28, mix: 0.35 },
      dly: { on: false, time: 200, fb: 0.15, mix: 0.08 },
      rev: { on: false, send: 0.05 },
    },
  },
  pad: {
    label: '铺底 / 和弦',
    fx: {
      eq: { on: true, hp: 160, low: -3, mid: 1, midF: 900, midQ: 0.8, high: 1.5 },
      comp: { on: true, thr: -26, ratio: 2.5, att: 20, rel: 300, makeup: 2 },
      sat: { on: false, drive: 0.15, mix: 0.12 },
      dly: { on: true, time: 380, fb: 0.3, mix: 0.18 },
      rev: { on: true, send: 0.4 },
    },
  },
  clean: {
    label: '全部关掉',
    fx: {
      eq: { on: false },
      comp: { on: false },
      sat: { on: false },
      dly: { on: false },
      rev: { on: false },
    },
  },
};

const fxFmt = (v, unit) => {
  const n = Number(v);
  const s = Math.abs(n) >= 100 ? n.toFixed(0) : Math.abs(n) >= 10 ? n.toFixed(1) : n.toFixed(2);
  return unit ? `${s}${unit === 'dB' ? ' dB' : ' ' + unit}` : s.replace(/\.?0+$/, '') || '0';
};

function currentFxTrack() {
  return S.tracks.find((t) => t.id === fxTrackId) || null;
}

function renderFxPanel() {
  const sel = $('#fxTrack');
  sel.innerHTML = S.tracks.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join('');
  if (!S.tracks.some((t) => t.id === fxTrackId)) fxTrackId = (S.tracks[0] || {}).id || '';
  sel.value = fxTrackId;
  $('#fxPreset').innerHTML = '<option value="">选择预设…</option>' + Object.entries(FX_PRESETS)
    .map(([k, v]) => `<option value="${k}">${esc(v.label)}</option>`).join('');
  $('#fxPreset').value = '';
  buildFxFields();
}

function buildFxFields() {
  const tr = currentFxTrack();
  const host = $('#fxTrackFields');
  if (!tr) {
    host.innerHTML = '<p class="note">还没有音轨：先导入一首歌，或者在「AI 编曲」里生成几条。</p>';
  } else {
    const fx = tr.fx || {};
    host.innerHTML = FX_GROUPS.map((g) => {
      const grp = fx[g.key] || {};
      return `<section class="fxsec${grp.on ? '' : ' off'}">
        <label class="fxon"><input type="checkbox" data-fxon="${g.key}" ${grp.on ? 'checked' : ''}><span>${g.name}</span></label>
        <div class="fxgrid">
          ${g.fields.map(([k, label, min, max, step, unit]) => {
            const v = grp[k] != null ? grp[k] : min;
            return `<div class="fxfield"><span>${label}</span>
              <input type="range" data-fx="${g.key}.${k}" min="${min}" max="${max}" step="${step}" value="${v}">
              <em>${fxFmt(v, unit)}</em></div>`;
          }).join('')}
        </div>
      </section>`;
    }).join('');
  }
  // 母带 / 总线
  const mf = S.master_fx || {};
  const mhost = $('#fxMasterFields');
  mhost.innerHTML = MASTER_GROUPS.map((g) => {
    const grp = mf[g.key] || {};
    return `<section class="fxsec${grp.on ? '' : ' off'}">
      <label class="fxon"><input type="checkbox" data-mfron="${g.key}" ${grp.on ? 'checked' : ''}><span>${g.name}</span></label>
      <div class="fxgrid">
        ${g.fields.map(([k, label, min, max, step, unit]) => {
          const v = grp[k] != null ? grp[k] : min;
          return `<div class="fxfield"><span>${label}</span>
            <input type="range" data-mfx="${g.key}.${k}" min="${min}" max="${max}" step="${step}" value="${v}">
            <em>${fxFmt(v, unit)}</em></div>`;
        }).join('')}
      </div>
    </section>`;
  }).join('');
}

function saveTrackFx() {
  const tr = currentFxTrack();
  if (!tr) return;
  engine.applyFx(tr.id, tr.fx);
  queuePatch(tr.id, { fx: tr.fx });
  const row = timeline.rows.get(tr.id);
  if (row) timeline.syncRow(row, tr);
}

function onFxInput(e) {
  const tr = currentFxTrack();
  if (!tr) return;
  const el = e.target;
  const onKey = el.dataset?.fxon;
  if (onKey) {
    tr.fx = tr.fx || {};
    tr.fx[onKey] = { ...(tr.fx[onKey] || {}), on: el.checked };
    saveTrackFx();
    // 只改这一组的视觉状态，不重建整个面板：重建会把正在拖的滑块/刚点的开关打断
    const sec = el.closest('.fxsec');
    if (sec) sec.classList.toggle('off', !el.checked);
    return;
  }
  const path = el.dataset?.fx;
  if (!path) return;
  const [g, k] = path.split('.');
  tr.fx = tr.fx || {};
  tr.fx[g] = { ...(tr.fx[g] || {}), [k]: parseFloat(el.value) };
  const em = el.parentElement.querySelector('em');
  const def = FX_GROUPS.find((x) => x.key === g).fields.find((f) => f[0] === k);
  if (em && def) em.textContent = fxFmt(el.value, def[5]);
  saveTrackFx();
}

function applyPreset(name) {
  const tr = currentFxTrack();
  const p = FX_PRESETS[name];
  if (!tr || !p) return;
  const base = JSON.parse(JSON.stringify(tr.fx || {}));
  for (const [g, patch] of Object.entries(p.fx)) {
    base[g] = { ...(base[g] || {}), ...patch };
  }
  tr.fx = base;
  saveTrackFx();
  buildFxFields();
  $('#fxPreset').value = '';
  toast(`已套用预设：${p.label}`, 'ok');
}

function saveMasterFx(patch) {
  S.master_fx = S.master_fx || {};
  for (const [g, sub] of Object.entries(patch)) {
    S.master_fx[g] = { ...(S.master_fx[g] || {}), ...sub };
  }
  engine.setMasterFx(S.master_fx);
  clearTimeout(masterFxTimer);
  masterFxTimer = setTimeout(() => {
    api.patchProject({ masterFx: S.master_fx }).catch((e) => toast(e.message, 'err'));
  }, 300);
}

function onMasterFxInput(e) {
  const el = e.target;
  const onKey = el.dataset?.mfron;
  if (onKey) {
    saveMasterFx({ [onKey]: { on: el.checked } });
    buildFxFields();
    return;
  }
  const path = el.dataset?.mfx;
  if (!path) return;
  const [g, k] = path.split('.');
  const def = FX_MASTER.find((f) => f[0] === path);
  const em = el.parentElement.querySelector('em');
  if (em && def) em.textContent = fxFmt(el.value, def[5]);
  saveMasterFx({ [g]: { [k]: parseFloat(el.value) } });
  if (k === 'size' || k === 'damp') scheduleIr();
}

/** 混响 IR 由服务端生成（和导出同一份），参数变了才重新取 */
function scheduleIr() {
  clearTimeout(irTimer);
  irTimer = setTimeout(refreshIr, 350);
}

async function refreshIr() {
  const rev = (S.master_fx || {}).rev || {};
  const size = Number(rev.size ?? 2.2).toFixed(2);
  const damp = Number(rev.damp ?? 0.45).toFixed(2);
  const url = `/api/fx/ir?size=${size}&damp=${damp}`;
  if (url === irUrlCache) return;
  try {
    const res = await fetch(url);
    if (!res.ok) return;
    const ab = await res.arrayBuffer();
    await engine.setIr(ab);
    irUrlCache = url;
  } catch {
    /* 拿不到就先干声，不影响播放 */
  }
}

function openFx(trackId) {
  fxTrackId = trackId || fxTrackId;
  openDrawer('fx');
  renderFxPanel();
}

/* ------------------------------------------------------------------ 修音 / 和声 */
let tuneTrackId = '';
let tuneAn = null;

const KEY_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
const SCALE_STEPS = {
  major: [0, 2, 4, 5, 7, 9, 11],
  minor: [0, 2, 3, 5, 7, 8, 10],
  harmonic_minor: [0, 2, 3, 5, 7, 8, 11],
  dorian: [0, 2, 3, 5, 7, 9, 10],
  mixolydian: [0, 2, 4, 5, 7, 9, 10],
  pentatonic: [0, 2, 4, 7, 9],
  minor_pentatonic: [0, 3, 5, 7, 10],
};
const HARM_PAN = { up3: -0.45, down3: 0.45, up5: 0.7, down8: 0 };

/** 与后端 snap_to_scale 完全一致：吸附到调式内最近音级 */
function snapMidi(m, root, steps) {
  const rel = ((m - root) % 12 + 12) % 12;
  let best = steps[0], bd = 99;
  for (const s of steps) {
    const d = Math.abs(((rel - s + 6) % 12 + 12) % 12 - 6);
    if (d < bd) { bd = d; best = s; }
  }
  return m - (((rel - best + 6) % 12 + 12) % 12 - 6);
}

function currentTuneTrack() {
  return S.tracks.find((t) => t.id === tuneTrackId) || null;
}

function renderTunePanel() {
  const sel = $('#tuneTrack');
  sel.innerHTML = S.tracks
    .map((t) => `<option value="${t.id}">${esc(t.name)} · ${fmt(t.duration).slice(0, 5)}</option>`)
    .join('');
  if (!S.tracks.some((t) => t.id === tuneTrackId)) {
    const prefer =
      S.tracks.find((t) => t.kind === 'tuned') ||
      S.tracks.find((t) => t.kind === 'stem:vocals') ||
      S.tracks[0];
    tuneTrackId = prefer ? prefer.id : '';
  }
  sel.value = tuneTrackId;
  drawPitch();
}

/** 音高曲线：真实曲线 + 目标音级横条 */
function drawPitch() {
  const cv = $('#tuneCanvas');
  if (!cv) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const W = cv.clientWidth || 520;
  const H = cv.clientHeight || 132;
  cv.width = Math.round(W * dpr);
  cv.height = Math.round(H * dpr);
  const g = cv.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  g.fillStyle = 'rgba(255,255,255,.028)';
  g.fillRect(0, 0, W, H);
  const a = tuneAn;
  if (!a) return;

  const dur = Math.max(0.4, a.duration || 0.4);
  const notes = a.notes || [];
  const vals = [];
  for (const n of notes) vals.push(n.midi);
  for (const v of a.curve) if (v != null) vals.push(v);
  if (!vals.length) return;
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 7) { const c = (hi + lo) / 2; lo = c - 3.5; hi = c + 3.5; }
  lo = Math.floor(lo) - 1;
  hi = Math.ceil(hi) + 1;

  const padL = 8, padR = 8, padT = 8, padB = 8;
  const X = (t) => padL + (t / dur) * (W - padL - padR);
  const Y = (m) => H - padB - ((m - lo) / (hi - lo)) * (H - padT - padB);

  const rootName = $('#tuneKey').value;
  const root = rootName === 'auto' ? KEY_NAMES.indexOf(a.key || 'C') : KEY_NAMES.indexOf(rootName);
  const steps = SCALE_STEPS[$('#tuneScale').value] || SCALE_STEPS.major;

  // 调内音级淡横线
  g.strokeStyle = 'rgba(124,92,255,.18)';
  g.lineWidth = 1;
  for (let m = Math.ceil(lo); m <= hi; m++) {
    const rel = ((m - root) % 12 + 12) % 12;
    if (!steps.includes(rel)) continue;
    g.beginPath();
    g.moveTo(0, Y(m) + 0.5);
    g.lineTo(W, Y(m) + 0.5);
    g.stroke();
  }
  // C 线 + 标注
  g.font = '10px ui-monospace, monospace';
  for (let m = Math.ceil(lo); m <= hi; m++) {
    if (((m % 12) + 12) % 12 !== 0) continue;
    g.strokeStyle = 'rgba(255,255,255,.10)';
    g.beginPath();
    g.moveTo(0, Y(m) + 0.5);
    g.lineTo(W, Y(m) + 0.5);
    g.stroke();
    g.fillStyle = 'rgba(255,255,255,.34)';
    g.fillText('C' + (Math.floor(m / 12) - 1), 3, Y(m) - 3);
  }

  // 目标音级（音符块）
  for (const n of notes) {
    const tgt = snapMidi(n.midi, root, steps);
    const x0 = X(n.t0);
    const x1 = Math.max(x0 + 1.2, X(n.t1));
    const y = Y(tgt);
    g.fillStyle = 'rgba(251,191,36,.30)';
    g.fillRect(x0, y - 2.5, x1 - x0, 5);
  }

  // 真实音高曲线
  g.strokeStyle = '#22D3EE';
  g.lineWidth = 1.4;
  g.beginPath();
  let pen = false;
  const step = a.step || 0.02;
  for (let i = 0; i < a.curve.length; i++) {
    const v = a.curve[i];
    if (v == null) { pen = false; continue; }
    const x = X(i * step), y = Y(v);
    if (!pen) { g.moveTo(x, y); pen = true; } else g.lineTo(x, y);
  }
  g.stroke();

  // 时间刻度
  g.fillStyle = 'rgba(255,255,255,.3)';
  for (let t = 0; t <= dur; t += Math.max(5, Math.round(dur / 6 / 5) * 5)) {
    g.fillText(fmt(t).slice(0, 5), Math.min(W - 34, X(t) + 2), H - 2);
  }
}

async function analyzeTune() {
  const tr = currentTuneTrack();
  if (!tr) { toast('先导入并选一条人声轨'); return; }
  try {
    busy(true, '正在分析音高…', 'YIN 基频检测 + 音符切分');
    await flushPatches();
    const r = await api.analyze(tr.id);
    busy(false);
    tuneAn = r.analysis;
    $('#tuneTip').textContent =
      `${r.analysis.notes.length} 个音符 · 有声帧 ${r.analysis.voiced}% · 建议 ${r.analysis.key} ${r.analysis.scale} · ${r.elapsed}s`;
    drawPitch();
    toast('音高分析完成', 'ok');
  } catch (e) {
    busy(false);
    toast('分析失败：' + e.message, 'err');
  }
}

async function runTune() {
  const tr = currentTuneTrack();
  if (!tr) { toast('先选一条轨道'); return; }
  try {
    busy(true, '正在修音…', '音符级吸附 → 滑音过渡 → PSOLA 重合成');
    await flushPatches();
    const r = await api.tune({
      trackId: tr.id,
      key: $('#tuneKey').value,
      scale: $('#tuneScale').value,
      strength: parseFloat($('#tuneStr').value),
      speed: parseFloat($('#tuneSpd').value),
      maxCents: parseFloat($('#tuneMax').value),
    });
    const buf = await engine.load(r.track.file);
    timeline.setPeaks(r.track.file, AudioEngine.peaks(buf));
    S = r.state;
    mixerSig = '';
    tuneTrackId = r.track.id;
    render(true);
    busy(false);
    const box = $('#tuneResult');
    box.className = 'result show ok';
    box.innerHTML = `已生成「${esc(r.track.name)}」<br>检出 ${r.info.notes} 个音符 · 修正 ${r.info.corrected} 个 · 平均 ${r.info.avg_cents} 音分${r.info.drift_notes ? ` · 拉平长音漂移 ${r.info.drift_notes} 处` : ''} · 用时 ${r.elapsed}s`;
    toast('修音完成', 'ok');
  } catch (e) {
    busy(false);
    toast('修音失败：' + e.message, 'err');
  }
}

async function runHarmony() {
  const tr = currentTuneTrack();
  if (!tr) { toast('先选一条轨道'); return; }
  const ids = $$('#harmVoices input:checked').map((i) => i.value);
  if (!ids.length) { toast('至少选一个和声声部'); return; }
  const gain = parseFloat($('#harmGain').value);
  const spread = parseFloat($('#harmSpread').value);
  try {
    busy(true, '正在生成和声…', `${ids.length} 个声部 · 逐声部移调`);
    await flushPatches();
    const r = await api.harmony({
      trackId: tr.id,
      key: $('#tuneKey').value,
      scale: $('#tuneScale').value,
      voices: ids.map((id) => ({ id, gain, pan: (HARM_PAN[id] || 0) * spread })),
      detuneCents: parseFloat($('#harmDetune').value || '0'),
      delayMs: parseFloat($('#harmDelay').value || '0'),
    });
    for (const t of r.tracks) {
      const buf = await engine.load(t.file);
      timeline.setPeaks(t.file, AudioEngine.peaks(buf));
    }
    S = r.state;
    mixerSig = '';
    render(true);
    busy(false);
    const box = $('#tuneResult');
    box.className = 'result show ok';
    box.innerHTML = `已生成 ${r.tracks.length} 条和声轨：${r.tracks.map((t) => esc(t.name.split(' · ').pop())).join(' / ')} · ${r.elapsed}s`;
    toast(`和声完成 · ${r.tracks.length} 轨`, 'ok');
  } catch (e) {
    busy(false);
    toast('和声失败：' + e.message, 'err');
  }
}

/* --------------------------------------------------- 文件资料（标签 / 封面） */
const TAG_FIELDS = ['title', 'artist', 'album', 'albumartist', 'composer', 'year', 'track', 'disc', 'genre', 'comment'];
const TAG_LABEL = {
  title: '标题', artist: '艺术家', album: '专辑', albumartist: '专辑艺术家', composer: '作曲家',
  year: '年份', track: '音轨号', disc: 'CD 号', genre: '流派', comment: '注释',
};
let tagFiles = [];
let tagSel = new Set();
let tagAnchor = -1;
let tagSource = 'project';
let tagDirPath = '';
let tagDirty = new Set();
let tagCoverAction = 'keep';
let tagCoverData = '';
let tagCoverPreview = '';
let tagReq = 0;

const tagByPath = (p) => tagFiles.find((f) => f.path === p);
const tagSelList = () => tagFiles.filter((f) => tagSel.has(f.path));
const tagDur = (s) => {
  const n = Math.max(0, Math.round(s || 0));
  return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
};
const tagBr = (v) => (!v ? '' : v >= 1000000 ? `${(v / 1000000).toFixed(1)} Mbps` : `${Math.round(v / 1000)} kbps`);

function renderTagTable() {
  const tb = $('#tagRows');
  if (!tb) return;
  if (!tagFiles.length) {
    const msg = tagSource === 'project'
      ? '工程里还没有音轨：先导入，或用「快速分轨 / AI 编曲」生成几条'
      : '输入文件夹路径后点「扫描」';
    tb.innerHTML = `<tr><td colspan="8"><div class="tag-empty">${msg}</div></td></tr>`;
    return;
  }
  tb.innerHTML = tagFiles.map((f, i) => {
    const t = f.tags || {};
    const tech = f.tech || {};
    const cell = (v, extra = '') => (v ? `<td title="${esc(v)}">${esc(v)}</td>`
      : `<td class="dim"${extra}>—</td>`);
    const title = f.trackName || f.name;
    const sub = f.trackName ? f.name : f.path;
    const bad = f.ok ? '' : `<span class="sub" style="color:#ff8f8f">${esc(f.error || '读取失败')}</span>`;
    return `<tr data-i="${i}" class="${tagSel.has(f.path) ? 'sel' : ''}">
      <td><span class="tn" title="${esc(f.path)}">${esc(title)}</span><span class="sub" title="${esc(f.path)}">${esc(sub)}</span>${bad}</td>
      <td><span class="tagfmt">${esc(tech.format || '—')}</span><span class="sub">${esc(tagBr(tech.bitrate))}</span></td>
      ${cell(t.title)}${cell(t.artist)}${cell(t.album)}${cell(t.year)}${cell(t.genre)}
      <td class="dim">${tech.length ? tagDur(tech.length) : '—'}</td>
    </tr>`;
  }).join('');
}

function renderTagCover() {
  const box = $('#tagCoverBox');
  const meta = $('#tagCoverMeta');
  if (!box) return;
  if (tagCoverAction === 'remove') {
    box.className = 'cover-box';
    box.innerHTML = '<span>无封面</span>';
    meta.textContent = '保存后会删除封面';
    return;
  }
  if (tagCoverAction === 'set' && tagCoverPreview) {
    box.className = 'cover-box has';
    box.innerHTML = `<img src="${tagCoverPreview}" alt="新封面">`;
    meta.textContent = '新封面 · 保存后写入';
    return;
  }
  const list = tagSelList();
  const withCover = list.filter((f) => f.cover);
  if (!withCover.length) {
    box.className = 'cover-box';
    box.innerHTML = '<span>无封面</span>';
    meta.textContent = list.length > 1 ? `${list.length} 个文件都没有封面` : '支持 JPG / PNG';
    return;
  }
  const c = withCover[0].cover;
  box.className = 'cover-box has';
  box.innerHTML = `<img src="${api.tagCoverUrl({ path: withCover[0].path })}" alt="封面">`;
  meta.textContent = `${String(c.mime || '').replace('image/', '').toUpperCase()} ${c.width}×${c.height} · ${Math.round(c.size / 1024)} KB` +
    (withCover.length > 1 ? `（${withCover.length} 个有封面）` : '');
}

function tagSetEnabled(on) {
  $$('.tag-form [data-tag]').forEach((el) => { el.disabled = !on; });
  ['#tagSave', '#tagCoverPick', '#tagCoverDel'].forEach((id) => {
    const b = $(id);
    if (b) b.disabled = !on;
  });
  if (!on) {
    $$('.tag-form [data-tag]').forEach((el) => { el.value = ''; el.classList.remove('multi'); });
  }
}

function fillTagForm() {
  const head = $('#tagSelInfo');
  const readLine = $('#tagRead');
  const list = tagSelList();
  tagDirty.clear();
  if (!list.length) {
    head.textContent = tagFiles.length ? '未选择文件（点右侧一行）' : '未选择文件';
    if (readLine) readLine.textContent = '—';
    // 清掉上一次留下的字段，否则打开面板会看到别人的旧值（容易误存）
    for (const f of TAG_FIELDS) {
      const el = document.getElementById('tg_' + f);
      if (!el) continue;
      el.value = '';
      el.classList.remove('multi');
      if (el.dataset.ph !== undefined) el.placeholder = el.dataset.ph;
    }
    tagSetEnabled(false);
    renderTagCover();
    return;
  }
  tagSetEnabled(true);
  head.textContent = list.length === 1
    ? (list[0].trackName ? `${list[0].trackName} · ${list[0].name}` : list[0].name)
    : `已选 ${list.length} 个文件（只写你改动的字段）`;
  if (readLine) {
    if (list.length === 1) {
      const f = list[0];
      const got = TAG_FIELDS.filter((k) => (f.tags || {})[k]);
      const fmtName = (f.tech && f.tech.format) || '';
      const src = f.tech && f.tech.info_chunk ? 'RIFF INFO'
        : (/MP3|WAV|AIFF/.test(fmtName) ? 'ID3'
          : (/FLAC|OGG/.test(fmtName) ? 'Vorbis' : (/M4A|MP4/.test(fmtName) ? 'MP4' : '标签')));
      readLine.textContent = got.length
        ? `已从文件读到 ${got.length} 项（${src}）：${got.map((k) => TAG_LABEL[k]).join(' · ')}` +
          (f.cover ? ` · 封面 ${f.cover.width}×${f.cover.height}` : '')
        : (f.ok ? '这个文件里原本没有标签（旧版本导入的轨、分轨 / 编曲 / 修音生成的轨都是空的）：可以把原文件路径贴到上面「从源文件补资料」读进来，或直接填好点「保存到选中文件」'
          : `读取失败：${f.error || '未知原因'}`);
    } else {
      const withTags = list.filter((f) => TAG_FIELDS.some((k) => (f.tags || {})[k])).length;
      const noTags = list.filter((f) => !TAG_FIELDS.some((k) => (f.tags || {})[k])).length;
      readLine.textContent = `${list.length} 个文件：${withTags} 个已有标签` +
        (noTags ? `，${noTags} 个没有标签（需自己填）` : '');
    }
  }
  for (const f of TAG_FIELDS) {
    const el = document.getElementById('tg_' + f);
    if (!el) continue;
    if (el.dataset.ph === undefined) el.dataset.ph = el.placeholder;
    const vals = list.map((x) => (x.tags || {})[f] || '');
    const same = vals.every((v) => v === vals[0]);
    el.value = same ? vals[0] : '';
    el.classList.toggle('multi', !same);
    el.placeholder = same ? el.dataset.ph : '（多个值）';
  }
  renderTagCover();
}

function selectTagRow(i, ev) {
  const f = tagFiles[i];
  if (!f) return;
  const ctrl = ev && (ev.ctrlKey || ev.metaKey);
  const shift = ev && ev.shiftKey;
  if (shift && tagAnchor >= 0) {
    const [a, b] = [Math.min(tagAnchor, i), Math.max(tagAnchor, i)];
    if (!ctrl) tagSel.clear();
    for (let k = a; k <= b; k += 1) tagSel.add(tagFiles[k].path);
  } else if (ctrl) {
    if (tagSel.has(f.path)) tagSel.delete(f.path);
    else tagSel.add(f.path);
    tagAnchor = i;
  } else {
    tagSel = new Set([f.path]);
    tagAnchor = i;
  }
  tagCoverAction = 'keep';
  tagCoverData = '';
  tagCoverPreview = '';
  renderTagTable();
  fillTagForm();
}

async function loadTagList() {
  if (tagSource === 'dir' && !tagDirPath) {
    tagFiles = [];
    tagSel.clear();
    tagAnchor = -1;
    renderTagTable();
    fillTagForm();
    const foot0 = $('#tagFoot');
    if (foot0) foot0.textContent = '输入文件夹路径后点「扫描」';
    return;
  }
  // 并发保护：连点「扫描」/切来源时以最后一次请求为准，旧结果直接丢弃
  const my = (tagReq += 1);
  const foot = $('#tagFoot');
  if (foot) foot.textContent = '读取中…';
  const resBox = $('#tagResult');
  if (resBox) { resBox.className = 'result'; resBox.textContent = ''; }
  try {
    const q = { source: tagSource };
    if (tagSource === 'dir') {
      q.dir = tagDirPath;
      q.recursive = 1;
    }
    const r = await api.tagList(q);
    if (my !== tagReq) return;
    tagFiles = r.files || [];
    tagSel.clear();
    tagAnchor = -1;
    tagCoverAction = 'keep';
    tagCoverData = '';
    tagCoverPreview = '';
    if (r.dir) tagDirPath = r.dir;
    const flags = [];
    if (r.truncated) flags.push('文件太多，已截断');
    if (r.mutagen === false) flags.push('未安装 mutagen，只能读取');
    if (foot) foot.textContent = `${tagFiles.length} 个文件` + (flags.length ? ` · ${flags.join(' · ')}` : '');
    renderTagTable();
    fillTagForm();
  } catch (e) {
    if (my !== tagReq) return;
    tagFiles = [];
    tagSel.clear();
    renderTagTable();
    fillTagForm();
    if (foot) foot.textContent = '读取失败：' + e.message;
    toast('读取文件资料失败：' + e.message, 'err');
  }
}

async function saveTag() {
  const list = tagSelList();
  if (!list.length) {
    toast('先选一个文件', 'err');
    return;
  }
  const tags = {};
  for (const f of TAG_FIELDS) {
    if (tagDirty.has(f)) tags[f] = (document.getElementById('tg_' + f).value || '').trim();
  }
  if (!Object.keys(tags).length && tagCoverAction === 'keep') {
    toast('资料没有改动', 'err');
    return;
  }
  const payload = { paths: list.map((f) => f.path), tags, coverAction: tagCoverAction };
  if (tagCoverAction === 'set') {
    if (!tagCoverData) {
      toast('还没有选封面图片', 'err');
      return;
    }
    payload.cover = tagCoverData;
  }
  const btn = $('#tagSave');
  const box = $('#tagResult');
  btn.disabled = true;
  btn.textContent = '写入中…';
  try {
    const r = await api.tagWrite(payload);
    for (const res of r.results || []) {
      const f = tagByPath(res.path);
      if (!f) continue;
      if (res.ok && res.info) {
        f.tags = res.info.tags;
        f.cover = res.info.cover;
        f.tech = res.info.tech;
        f.ok = true;
        f.error = null;
      } else {
        f.ok = false;
        f.error = res.error || '写入失败';
      }
    }
    const newTitle = tags.title;
    if (newTitle && list.length === 1 && tagSource === 'project' && $('#tagSyncName').checked) {
      const f = list[0];
      if (f.trackId) {
        try {
          await api.patchTrack(f.trackId, { name: newTitle });
          f.trackName = newTitle;
          S = await api.state();
          render(true);
        } catch (e) {
          toast('资料已写入，但轨道名同步失败：' + e.message, 'err');
        }
      }
    }
    tagDirty.clear();
    tagCoverAction = 'keep';
    tagCoverData = '';
    tagCoverPreview = '';
    renderTagTable();
    fillTagForm();
    box.className = 'result show ok';
    box.textContent = `已写入 ${r.written} 个文件` + (r.failed ? `，失败 ${r.failed} 个` : '');
    toast(`文件资料已保存 · ${r.written} 个`, 'ok');
  } catch (e) {
    box.className = 'result show';
    box.textContent = '保存失败：' + e.message;
    toast('保存失败：' + e.message, 'err');
    await loadTagList();
  } finally {
    btn.disabled = false;
    btn.textContent = '保存到选中文件';
  }
}

/* ------------------------------------------------------------------ 抽屉 */
const PANEL_TITLE = { separate: '快速分轨', arrange: 'AI 编曲', tune: '智能修音 / 和声', ai: 'AI 生成（ACE-Step）', mastering: '成品处理 · 试听后再导出', export: '导出', fx: '效果器 FX', tags: '文件资料 · 标签与封面', sponsor: '赞助支持' };

function openDrawer(name) {
  $$('.panel').forEach((p) => p.classList.toggle('active', p.dataset.panel === name));
  $('#drawerTitle').textContent = PANEL_TITLE[name] || '工具';
  $('#drawer').classList.toggle('wide', name === 'tags');
  $('#drawer').classList.add('open');
  $('#scrim').classList.add('show');
  if (name === 'export') {
    $('#expName').value = 'mixdown_' + new Date().toISOString().slice(5, 16).replace(/[-:T]/g, '');
    $('#expDir').textContent = caps.root + '\\data\\exports';
  }
  if (name === 'separate') updateSepNote();
  if (name === 'ai') loadAceConfig();
  if (name === 'fx') renderFxPanel();
  if (name === 'tags') loadTagList();
  if (name === 'tune') { renderTunePanel(); setTimeout(drawPitch, 30); }
}

function closeDrawer() {
  $('#drawer').classList.remove('open');
  $('#drawer').classList.remove('wide');
  $('#scrim').classList.remove('show');
  const ab = $('#abAudio');
  if (ab && !ab.paused) { try { ab.pause(); } catch (e) { /* 忽略 */ } }
}

/* ------------------------------------------------------------------ 初始化 */
function buildSelects() {
  const genreSel = $('#arrGenre');
  const entries = Object.entries(caps.genres || {});
  genreSel.innerHTML = (entries.length ? entries : [['pop', '流行 Pop']])
    .map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join('');
  const autoGenre = $('#autoGenre');
  if (autoGenre) autoGenre.innerHTML = genreSel.innerHTML;

  const keys = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
  $('#arrKey').innerHTML = keys.map((k) => `<option value="${k}">${k}</option>`).join('');

  const tkeys = (caps.tune && caps.tune.keys) || keys;
  $('#tuneKey').innerHTML = '<option value="auto">自动检测</option>' +
    tkeys.map((k) => `<option value="${k}">${k}</option>`).join('');
  const tscales = (caps.tune && caps.tune.scales) ||
    Object.keys(SCALE_STEPS).map((id) => ({ id, label: id }));
  $('#tuneScale').innerHTML = tscales
    .map((s) => `<option value="${s.id}">${esc(s.label)}</option>`).join('');

  const dq = caps.demucs_info || {};
  if (!caps.demucs) {
    const btn = $('#sepEngine button[data-v="demucs"]');
    btn.disabled = true;
    btn.title = '未安装 demucs：双击 tools\\install-demucs.bat 装到独立环境后重启';
  } else {
    const btn = $('#sepEngine button[data-v="demucs"]');
    btn.disabled = false;
    btn.title = dq.device === 'cuda'
      ? `Demucs 已就绪（GPU：${dq.gpu || 'CUDA'}）`
      : 'Demucs 已就绪（CPU 模式，比 DSP 慢很多，但干净得多）';
  }
  const mp3Btn = $('#expFmt button[data-v="mp3"]');
  if (!caps.mp3) {
    mp3Btn.disabled = true;
    mp3Btn.title = '没有可用的 MP3 编码器（缺 lameenc 与 ffmpeg），仅能导出 WAV';
  } else {
    mp3Btn.title = caps.mp3 === 'lameenc' ? '内置 LAME 编码，不依赖 ffmpeg' : '使用本机 ffmpeg 编码';
  }
  // 解码器状态：到底是工程自带的、pip 包里的，还是从别的软件目录里找的
  const ffLine = $('#ffLine');
  if (ffLine) {
    const srcLabel = {
      bundled: '工程自带', pip: 'pip 包自带', path: '系统 PATH', system: '本机其他软件目录',
    };
    if (caps.ffmpeg) {
      ffLine.innerHTML = `解码器：<code>${esc(caps.ffmpeg_path || 'ffmpeg')}</code>`
        + `（${srcLabel[caps.ffmpeg_source] || '未知来源'}）`;
      ffLine.title = 'FLAC / M4A / OGG / WMA / AIFF 等浏览器解不了的格式由它解码';
    } else {
      ffLine.innerHTML = '解码器：<strong>没有 ffmpeg</strong> —— 只能导入 WAV/MP3。'
        + '跑 <code>python tools\\fetch_ffmpeg.py</code> 装进工程 bin\\';
      ffLine.title = '';
    }
  }
  updateSepNote();
  const sl = $('#arrSampleLine');
  if (sl) {
    sl.textContent = '兜底 one-shot：' + (caps.samples_line || '采样库为空');
    sl.title = caps.samples && caps.samples.root
      ? `目录：${caps.samples.root}\\<kit>\\<kick|snare|hat|...>\\  —— 丢 wav 进去刷新即生效`
      : '';
  }
  if (!caps.samples || !caps.samples.total) {
    const sb = $('#arrSource button[data-v="sample"]');
    if (sb) { sb.disabled = true; sb.title = '采样库为空：跑 tools\\fetch_samples.py 或自己放 wav 进去'; }
    arrSource = 'synth';
    $$('#arrSource button').forEach((x) => x.classList.toggle('on', x.dataset.v === 'synth'));
  }

  const il = $('#arrInstLine');
  if (il) {
    const list = caps.instruments || [];
    if (!list.length) {
      il.innerHTML = '真实乐器：未安装（跑 <code>python tools\\fetch_instruments.py --all</code>，'
        + '约 650 MB，装完会自动启用多层力度采样）';
    } else {
      il.innerHTML = '真实乐器：' + list.map((i) =>
        `<strong>${esc(i.id)}</strong> ${i.samples} 个采样 / ${i.vel_layers || '?'} 层力度`
        + ` · 音域 ${i.keys[0]}–${i.keys[1]}`).join(' · ');
      il.title = '多层力度 + round-robin 轮换采样；和弦/贝斯/琶音/铺底/旋律都优先用它们，四组音色下拉可指定具体乐器';
    }
  }
}

function bindUI() {
  $('#btnImport').addEventListener('click', () => $('#fileInput').click());
  $('#btnImport2').addEventListener('click', () => $('#fileInput').click());
  $('#fileInput').addEventListener('change', (e) => {
    importFiles(e.target.files);
    e.target.value = '';
  });

  $('#btnSeparate').addEventListener('click', () => openDrawer('separate'));
  $('#btnArrange').addEventListener('click', () => openDrawer('arrange'));
  $('#btnExport').addEventListener('click', () => openDrawer('export'));
  $('#drawerClose').addEventListener('click', closeDrawer);
  $('#scrim').addEventListener('click', closeDrawer);

  $('#btnPlay').addEventListener('click', togglePlay);
  $('#btnStop').addEventListener('click', stop);

  $('#btnNew').addEventListener('click', async () => {
    if (!S.tracks.length) return;
    if (
      !(await askConfirm(
        '新建空工程？',
        `当前 ${S.tracks.length} 条轨道和它们的音频文件都会被删除，无法恢复。`,
        '新建'
      ))
    )
      return;
    try {
      pendingPatch.clear();
      patchTimers.forEach((t) => clearTimeout(t));
      patchTimers.clear();
      const r = await api.reset();
      S = r.state;
      engine.stop();
      engine.resolved.clear();
      timeline.peaks.clear();
      mixerSig = '';
      render(true);
      stop();
      toast('已新建空工程');
    } catch (e) { toast(e.message, 'err'); }
  });

  $('#projName').addEventListener('change', async (e) => {
    try {
      const r = await api.patchProject({ name: e.target.value.trim() || '未命名工程' });
      S = r.state;
      toast('工程名已保存');
    } catch (err) { toast(err.message, 'err'); }
  });

  $('#bpmInput').addEventListener('change', async (e) => {
    const v = Math.max(40, Math.min(220, parseFloat(e.target.value) || 96));
    e.target.value = v;
    try {
      const r = await api.patchProject({ bpm: v });
      S = r.state;
      timeline.setBpm(v);
    } catch (err) { toast(err.message, 'err'); }
  });

  $('#masterVol').addEventListener('input', (e) => {
    const v = parseFloat(e.target.value);
    engine.setMaster(v);
    $('#masterDb').textContent = (20 * Math.log10(Math.max(0.001, v))).toFixed(1) + ' dB';
  });

  $('#zoom').addEventListener('input', (e) => {
    timeline.setZoom(parseFloat(e.target.value));
  });
  $('#zoomFit').addEventListener('click', () => timeline.fit());

  $('#btnMixer').addEventListener('click', () => {
    $('#mixer').classList.toggle('open');
  });
  $('#mixerClose').addEventListener('click', () => $('#mixer').classList.remove('open'));

  $('#sepEngine').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.disabled) return;
    sepEngine = b.dataset.v;
    $$('#sepEngine button').forEach((x) => x.classList.toggle('on', x === b));
    updateSepNote();
  });
  $('#sepRun').addEventListener('click', runSeparate);
  $('#arrRun').addEventListener('click', runArrange);
  $('#autoRun').addEventListener('click', runAutoscore);
  if ($('#melRun')) {
    $('#melRun').addEventListener('click', runMelody);
    $('#melLevel').addEventListener('input', (e) => {
      $('#melLevelV').textContent = `${e.target.value} dB`;
    });
    $('#melSimplify').addEventListener('input', (e) => {
      $('#melSimpV').textContent = e.target.value;
    });
  }
  $('#autoLevel').addEventListener('input', (e) => {
    $('#autoLevelV').textContent = `${e.target.value} dB`;
  });
  // 乐器选择模式：自动智能选 / 我来选
  $$('#autoMode button').forEach((b) => b.addEventListener('click', () => {
    $$('#autoMode button').forEach((x) => x.classList.toggle('on', x === b));
  }));
  $$('#autoPickMode button').forEach((b) => b.addEventListener('click', () => {
    $$('#autoPickMode button').forEach((x) => x.classList.toggle('on', x === b));
    const manual = b.dataset.v === 'manual';
    const box = $('#autoTimbres');
    if (box) box.hidden = !manual;
    renderAutoTimbreOptions();
  }));
  renderAutoTimbreOptions();

  $('#btnAI').addEventListener('click', () => openDrawer('ai'));
  $('#btnTune').addEventListener('click', () => openDrawer('tune'));
  $('#btnTags').addEventListener('click', () => openDrawer('tags'));

  // 赞助面板：点二维码放大，Esc / 点空白关闭
  $('#btnSponsor').addEventListener('click', () => openDrawer('sponsor'));
  const qrModal = $('#qrModal');
  const closeQr = () => qrModal.classList.remove('show');
  $('#spQrCard').addEventListener('click', () => qrModal.classList.add('show'));
  qrModal.addEventListener('click', closeQr);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && qrModal.classList.contains('show')) closeQr();
  });

  // 文件资料面板
  $('#tagRows').addEventListener('click', (e) => {
    const tr = e.target.closest('tr[data-i]');
    if (tr) selectTagRow(Number(tr.dataset.i), e);
  });
  $$('.tag-form [data-tag]').forEach((el) => {
    el.addEventListener('input', () => {
      tagDirty.add(el.dataset.tag);
      el.classList.remove('multi');
    });
  });
  $('#tagSource').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.dataset.v === tagSource) return;
    tagSource = b.dataset.v;
    $$('#tagSource button').forEach((x) => x.classList.toggle('on', x === b));
    const isDir = tagSource === 'dir';
    $('#tagDir').style.display = isDir ? '' : 'none';
    $('#tagScan').style.display = isDir ? '' : 'none';
    if (isDir) {
      if (!$('#tagDir').value) $('#tagDir').value = tagDirPath || '';
      $('#tagDir').focus();
    }
    loadTagList();
  });
  $('#tagScan').addEventListener('click', () => {
    tagDirPath = ($('#tagDir').value || '').trim();
    if (tagDirPath) {
      try { localStorage.setItem('stemlab.tagDir', tagDirPath); } catch { /* 忽略 */ }
    }
    loadTagList();
  });
  $('#tagDir').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      $('#tagScan').click();
    }
  });
  $('#tagSave').addEventListener('click', saveTag);
  $('#tagReload').addEventListener('click', () => loadTagList());

  // 从源文件补资料：读另一个音频文件的标签+封面，填进表单（随后点保存写进选中的轨）
  const fromRun = async () => {
    const list = tagSelList();
    if (!list.length) { toast('先在右边选一条要补资料的轨/文件', 'err'); return; }
    const src = ($('#tagFromPath').value || '').trim();
    if (!src) { $('#tagFromPath').focus(); toast('填上原文件路径', 'err'); return; }
    const btn = $('#tagFromRead');
    btn.disabled = true;
    btn.textContent = '读入中…';
    try {
      const r = await api.tagRead({ path: src });
      const info = r.info || {};
      if (!info.ok) throw new Error(info.error || '读不出来');
      const got = TAG_FIELDS.filter((k) => (info.tags || {})[k]);
      if (!got.length && !info.cover) throw new Error('这个文件里也没有标签和封面');
      let n = 0;
      for (const k of TAG_FIELDS) {
        const el = document.getElementById('tg_' + k);
        if (!el) continue;
        const v = (info.tags || {})[k] || '';
        if (!v) continue;
        el.value = v;
        el.classList.remove('multi');
        tagDirty.add(k);
        n += 1;
      }
      if (info.cover) {
        const url = api.tagCoverUrl({ path: src });
        tagCoverPreview = url;
        tagCoverAction = 'set';
        try {
          const resp = await fetch(url);
          const blob = await resp.blob();
          tagCoverData = await new Promise((res, rej) => {
            const fr = new FileReader();
            fr.onload = () => res(String(fr.result).split(',')[1] || '');
            fr.onerror = rej;
            fr.readAsDataURL(blob);
          });
        } catch {
          tagCoverData = '';
        }
      }
      renderTagCover();
      const box = $('#tagResult');
      box.className = 'result show ok';
      box.textContent = `已从「${info.name}」读入 ${n} 项` +
        (info.cover ? ` + 封面 ${info.cover.width}×${info.cover.height}` : '') +
        `，点「保存到选中文件」写进 ${list.length} 个文件`;
      toast(`已读入 ${n} 项${info.cover ? ' + 封面' : ''}`, 'ok');
    } catch (e) {
      toast('读入失败：' + e.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '读入';
    }
  };
  $('#tagFromRead').addEventListener('click', fromRun);
  $('#tagFromPath').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); fromRun(); }
  });
  $('#tagCoverPick').addEventListener('click', () => $('#tagCoverFile').click());
  $('#tagCoverFile').addEventListener('change', (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (!/^image\//.test(file.type)) {
      toast('请选择图片文件（JPG / PNG）', 'err');
      return;
    }
    if (file.size > 8 * 1024 * 1024) {
      toast('封面太大，建议 8 MB 以内', 'err');
      return;
    }
    const fr = new FileReader();
    fr.onload = () => {
      const url = String(fr.result || '');
      tagCoverPreview = url;
      tagCoverData = url.split(',')[1] || '';
      tagCoverAction = 'set';
      renderTagCover();
      toast('封面已选，记得点「保存到选中文件」', 'ok');
    };
    fr.readAsDataURL(file);
  });
  $('#tagCoverDel').addEventListener('click', () => {
    tagCoverAction = 'remove';
    tagCoverData = '';
    tagCoverPreview = '';
    renderTagCover();
    toast('保存后会删除封面', 'ok');
  });
  try {
    tagDirPath = localStorage.getItem('stemlab.tagDir') || '';
  } catch { /* 忽略 */ }
  if (tagDirPath) $('#tagDir').value = tagDirPath;
  $('#tagDir').style.display = 'none';
  $('#tagScan').style.display = 'none';
  tagSetEnabled(false);

  // 修音 / 和声面板
  $('#tuneTrack').addEventListener('change', (e) => {
    tuneTrackId = e.target.value;
    tuneAn = null;
    $('#tuneResult').className = 'result';
    $('#tuneTip').textContent = '点「分析音高」，这里会画出真实音高曲线与目标音级';
    drawPitch();
  });
  $('#tuneKey').addEventListener('change', drawPitch);
  $('#tuneScale').addEventListener('change', drawPitch);
  const bindRangeLabel = (id, out, fmtFn) => {
    const el = $(id);
    const o = $(out);
    if (!el || !o) return;
    const upd = () => { o.textContent = fmtFn(parseFloat(el.value)); };
    el.addEventListener('input', upd);
    upd();
  };
  bindRangeLabel('#tuneStr', '#tuneStrV', (v) => `${Math.round(v * 100)}%`);
  bindRangeLabel('#tuneSpd', '#tuneSpdV', (v) => `${Math.round(v)} ms`);
  bindRangeLabel('#tuneMax', '#tuneMaxV', (v) => `±${Math.round(v)} 音分`);
  bindRangeLabel('#harmGain', '#harmGainV', (v) => `${Math.round(v * 100)}%`);
  bindRangeLabel('#harmSpread', '#harmSpreadV', (v) => `${Math.round(v * 100)}%`);
  $('#tuneAnalyze').addEventListener('click', analyzeTune);
  $('#tuneRun').addEventListener('click', runTune);
  $('#harmRun').addEventListener('click', runHarmony);
  let pitchTimer = 0;
  window.addEventListener('resize', () => {
    clearTimeout(pitchTimer);
    pitchTimer = setTimeout(() => {
      if ($('#drawer').classList.contains('open') && $('.panel[data-panel="tune"]').classList.contains('active')) drawPitch();
    }, 120);
  });

  // 效果器面板：range 用 input（边拖边生效），checkbox 只认 change（避免重复重建）
  $('#fxTrack').addEventListener('change', (e) => {
    fxTrackId = e.target.value;
    buildFxFields();
  });
  $('#fxPreset').addEventListener('change', (e) => applyPreset(e.target.value));
  const fxEvt = (fn) => (e) => {
    const isCheck = e.target && e.target.type === 'checkbox';
    if (isCheck ? e.type !== 'change' : e.type !== 'input') return;
    fn(e);
  };
  $('#fxTrackFields').addEventListener('input', fxEvt(onFxInput));
  $('#fxTrackFields').addEventListener('change', fxEvt(onFxInput));
  $('#fxMasterFields').addEventListener('input', fxEvt(onMasterFxInput));
  $('#fxMasterFields').addEventListener('change', fxEvt(onMasterFxInput));
  $('#aceTest').addEventListener('click', testAce);
  $('#aceRun').addEventListener('click', runAce);
  $('#arrSource').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.disabled) return;
    arrSource = b.dataset.v;
    $$('#arrSource button').forEach((x) => x.classList.toggle('on', x === b));
  });

  $('#expFmt').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.disabled) return;
    expFmt = b.dataset.v;
    $$('#expFmt button').forEach((x) => x.classList.toggle('on', x === b));
  });
  $('#expRun').addEventListener('click', runExport);
  $('#expStems').addEventListener('click', runExportStems);
  $('#btnMaster').addEventListener('click', () => openDrawer('mastering'));
  $('#goMaster').addEventListener('click', () => openDrawer('mastering'));
  $('#masterExport').addEventListener('click', exportFromMaster);
  $('#abRender').addEventListener('click', runPreview);
  $('#abPick').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    setAbSide(b.dataset.v);
  });
  ['#endOn', '#endAuto', '#endFade', '#endIn', '#endTail',
    '#loudPreset', '#loudLufs', '#loudCeil', '#loudOn', '#trimOn', '#expTagOn'].forEach((sel) => {
    const el = $(sel);
    if (el) el.addEventListener('change', () => { abUrls = { before: '', after: '' }; });
  });
  $('#relCheck').addEventListener('click', runReleaseCheck);
  $('#fixRun').addEventListener('click', runFadeFile);
  $('#batchRun').addEventListener('click', runBatchFade);
  $('#batchFmt').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    batchFmt = b.dataset.v;
    $$('#batchFmt button').forEach((x) => x.classList.toggle('on', x === b));
  });
  $('#loudPreset').addEventListener('change', () => {
    const v = $('#loudPreset').value;
    if (v !== 'off') $('#loudOn').checked = true;
    syncLoudCustom();
    saveEndPrefs();
  });
  ['#loudOn', '#loudLufs', '#loudCeil', '#trimOn', '#expTagOn'].forEach((sel) => {
    $(sel).addEventListener('change', saveEndPrefs);
  });
  loadReleasePrefs();
  $('#fixFmt').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    fixFmt = b.dataset.v;
    $$('#fixFmt button').forEach((x) => x.classList.toggle('on', x === b));
  });
  $('#endCurve').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    endCurve = b.dataset.v;
    $$('#endCurve button').forEach((x) => x.classList.toggle('on', x === b));
    saveEndPrefs();
  });
  $('#endAuto').addEventListener('change', () => {
    $('#endFade').disabled = $('#endAuto').checked;
    saveEndPrefs();
  });
  ['#endOn', '#endFade', '#endIn', '#endTail'].forEach((sel) => {
    $(sel).addEventListener('change', saveEndPrefs);
  });
  loadEndPrefs();

  $('#arrAlign').addEventListener('change', (e) => {
    $('#arrStart').disabled = e.target.value === 'end';
  });

  // 拖拽导入
  let dragDepth = 0;
  window.addEventListener('dragenter', (e) => {
    e.preventDefault();
    dragDepth++;
    $('#drop').classList.add('show');
  });
  window.addEventListener('dragover', (e) => e.preventDefault());
  window.addEventListener('dragleave', (e) => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) $('#drop').classList.remove('show');
  });
  window.addEventListener('drop', (e) => {
    e.preventDefault();
    dragDepth = 0;
    $('#drop').classList.remove('show');
    if (e.dataTransfer?.files?.length) importFiles(e.dataTransfer.files);
  });

  // 快捷键
  window.addEventListener('keydown', (e) => {
    if ($('#modal').classList.contains('show')) return;
    const tag = (e.target.tagName || '').toLowerCase();
    const editing = tag === 'input' || tag === 'textarea' || tag === 'select' || e.target.isContentEditable;
    if (e.code === 'Space' && !editing) {
      e.preventDefault();
      togglePlay();
    }
    if (e.key === 'Escape') closeDrawer();
    if (e.code === 'Home') { e.preventDefault(); seek(0); }
  });
}

async function boot() {
  timeline = new Timeline($('#scroll'), {
    onSeek: seek,
    onPatch: applyTrackPatch,
    onDelete: deleteTrack,
    onCommit: () => { timeline.setTracks(S.tracks); },
    onFx: (id) => openFx(id),
    // 滚轮/按钮缩放后同步底部滑块，避免两处状态打架
    onZoom: (px) => {
      const el = $('#zoom');
      const v = Math.round(px * 10) / 10;
      // 正在拖滑块时不回写 value，避免抖动；滚轮缩放时同步给滑块
      if (document.activeElement !== el && Math.abs(parseFloat(el.value) - v) > 0.05) {
        el.value = String(v);
      }
      const hint = $('#zoomHint');
      if (hint) hint.textContent = v >= 10 ? `${v.toFixed(0)} px/s` : `${v.toFixed(1)} px/s`;
    },
  });
  bindUI();
  initMidi(midiHost);
  initScore(scoreHost);
  initMixPanel(mixHost);

  // 先拿工程把轨道画出来：caps 首次要探 Demucs / torch，慢的时候界面不该空着等
  try {
    S = await api.state();
  } catch {
    S = { name: '未命名工程', bpm: 96, tracks: [] };
  }
  engine.setMasterFx(S.master_fx || {});
  render(true);

  try {
    caps = await api.caps();
    capsReady = true;
  } catch {
    toast('无法连接本地服务，请用 start.bat 启动', 'err');
  }
  buildSelects();
  $('#srLabel').textContent = `${((caps.sample_rate || 48000) / 1000).toFixed(0)} kHz`;
  // 混响 IR（和导出同一份）
  refreshIr();
  // caps 到位后再刷一次，补齐分轨引擎 / MP3 编码器 / 解码器来源这些选项态
  render(true);

  // 预载波形
  const need = S.tracks.filter((t) => !timeline.peaks.has(t.file));
  if (need.length) {
    busy(true, '正在载入波形…');
    let failed = 0;
    let lastErr = '';
    for (const t of need) {
      try {
        const buf = await engine.load(t.file);
        timeline.setPeaks(t.file, AudioEngine.peaks(buf));
      } catch (e) {
        failed++;
        lastErr = e.message || String(e);
      }
    }
    busy(false);
    timeline.redrawAll();
    // 全军覆没基本就一个原因：服务已经不在了（波形全空，看起来像工程坏了）
    if (failed === need.length && need.length > 0) {
      toast(`波形全部载入失败：${lastErr}`, 'err');
    } else if (failed) {
      toast(`有 ${failed} 条轨的波形没载上来（其它正常）`, 'err');
    }
  }
  // 打开已存在的工程时同样先给个"整首"视野，长歌不会只露开头
  if (S.tracks.length) timeline.fit();
  timeline.setPlayhead(0);
}

boot();



