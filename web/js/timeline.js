const HEADER_W = 236;
const LANE_H = 92;
const RULER_H = 34;
const PAD_SEC = 4;
// 缩放范围：px / 秒。下限 1.2 让 6 分钟的整首歌也能塞进一屏
const MIN_PX = 1.2;
const MAX_PX = 200;

const fmt = (t) => {
  t = Math.max(0, t || 0);
  const m = Math.floor(t / 60);
  const s = Math.floor(t % 60);
  const c = Math.floor((t % 1) * 100);
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}.${String(c).padStart(2, '0')}`;
};

export class Timeline {
  constructor(root, handlers) {
    this.root = root;
    this.h = handlers;
    this.inner = root.querySelector('#tlInner');
    this.lanes = root.querySelector('#lanes');
    this.ruler = root.querySelector('#ruler');
    this.playhead = root.querySelector('#playhead');
    this.empty = root.querySelector('#empty');
    this.px = 26;
    this.bpm = 96;
    this.tracks = [];
    this.peaks = new Map();
    this.rows = new Map();
    this.contentW = 1200;
    this.vw = 800;
    this.dpr = Math.min(2, window.devicePixelRatio || 1);
    this.bindGlobal();
  }

  bindGlobal() {
    this.ruler.addEventListener('pointerdown', (e) => this.scrub(e));
    this.ruler.addEventListener('pointermove', (e) => {
      if (e.buttons === 1) this.scrub(e);
    });
    // 画布只绘制视口内的部分：滚动时重绘可见切片（长歌 + 高缩放下也不会超出 canvas 尺寸上限）
    let ticking = false;
    this.root.addEventListener('scroll', () => {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(() => {
        ticking = false;
        this.redrawRuler();
        this.redrawAll();
      });
    }, { passive: true });
    window.addEventListener('resize', () => {
      this.layout();
      this.redrawAll();
    });
    // 滚轮缩放：指针停在刻度尺上直接滚，或以指针为锚点滚；轨道区默认保留原生滚动，
    // 按住 Ctrl / Meta / Alt 时在轨道区也能缩放。
    this.root.addEventListener('wheel', (e) => {
      const onRuler = !!e.target.closest?.('.ruler-row');
      const modifier = e.ctrlKey || e.metaKey || e.altKey;
      if (!onRuler && !modifier) return;
      e.preventDefault();
      const factor = Math.exp(-e.deltaY * 0.0016); // 一格滚轮 ≈ ±16%
      this.zoomAt(this.px * factor, e.clientX);
    }, { passive: false });
  }

  get scrollX() {
    return this.root.scrollLeft || 0;
  }

  /** 鼠标 X → 时间（秒），与画布定位解耦，始终按滚动偏移换算 */
  timeAt(clientX) {
    const r = this.root.getBoundingClientRect();
    const x = clientX - r.left - HEADER_W + this.scrollX;
    return Math.max(0, x / this.px);
  }

  scrub(e) {
    this.h.onSeek(this.timeAt(e.clientX));
  }

  setBpm(bpm) {
    this.bpm = bpm || 96;
    this.redrawRuler();
    this.redrawAll();
  }

  setPeaks(file, peaks) {
    this.peaks.set(file, peaks);
  }

  setTracks(tracks) {
    this.tracks = tracks;
    const ids = new Set(tracks.map((t) => t.id));
    for (const [id, row] of this.rows) {
      if (!ids.has(id)) {
        row.el.remove();
        this.rows.delete(id);
      }
    }
    tracks.forEach((track, index) => {
      let row = this.rows.get(track.id);
      if (!row) {
        row = this.createRow(track);
        this.rows.set(track.id, row);
      }
      this.lanes.appendChild(row.el);
      row.el.style.order = String(index);
      this.syncRow(row, track);
    });
    this.empty.style.display = tracks.length ? 'none' : 'flex';
    this.layout();
    this.redrawAll();
  }

  syncRow(row, track) {
    row.track = track;
    row.el.style.setProperty('--c', track.color || '#7C5CFF');
    const f = track.fx;
    row.el.querySelector('.th-fx')?.classList.toggle(
      'on',
      !!f && ['eq', 'comp', 'sat', 'dly', 'rev'].some((k) => f[k] && f[k].on),
    );
    row.name.textContent = track.name;
    row.name.title = track.name;
    row.vol.value = String(track.gain);
    row.pan.value = String(track.pan);
    row.db.textContent = (20 * Math.log10(Math.max(0.001, track.gain))).toFixed(1);
    row.panv.textContent =
      Math.abs(track.pan) < 0.03 ? 'C' : (track.pan < 0 ? 'L' : 'R') + Math.round(Math.abs(track.pan) * 100);
    row.mute.classList.toggle('on', !!track.mute);
    row.solo.classList.toggle('on', !!track.solo);
    row.el.classList.toggle('muted', !!track.mute);
  }

  createRow(track) {
    const el = document.createElement('div');
    el.className = 'lane';
    el.dataset.id = track.id;
    el.innerHTML = `
      <div class="thead">
        <div class="th-top">
          <span class="dot"></span>
          <span class="tname" spellcheck="false"></span>
          <button class="th-fx" title="这条轨的效果器">FX</button>
          <button class="th-x" title="删除轨道">✕</button>
        </div>
        <div class="th-mid">
          <button class="msbtn m" title="静音">M</button>
          <button class="msbtn s" title="独奏">S</button>
          <input class="mini vol" type="range" min="0" max="1.4" step="0.01" title="音量">
          <span class="db">0.0</span>
        </div>
        <div class="th-bot">
          <span class="panl">PAN</span>
          <input class="mini pan" type="range" min="-1" max="1" step="0.02" title="声像">
          <span class="panv">C</span>
        </div>
      </div>
      <div class="lbody"><canvas></canvas></div>
    `;
    const row = {
      el,
      track,
      name: el.querySelector('.tname'),
      vol: el.querySelector('.vol'),
      pan: el.querySelector('.pan'),
      db: el.querySelector('.db'),
      panv: el.querySelector('.panv'),
      mute: el.querySelector('.msbtn.m'),
      solo: el.querySelector('.msbtn.s'),
      canvas: el.querySelector('canvas'),
      body: el.querySelector('.lbody'),
    };

    row.mute.addEventListener('click', () => this.h.onPatch(row.track.id, { mute: !row.track.mute }));
    row.solo.addEventListener('click', () => this.h.onPatch(row.track.id, { solo: !row.track.solo }));
    row.vol.addEventListener('input', () => {
      const v = parseFloat(row.vol.value);
      row.db.textContent = (20 * Math.log10(Math.max(0.001, v))).toFixed(1);
      this.h.onPatch(row.track.id, { gain: v }, true);
    });
    row.pan.addEventListener('input', () => {
      const v = parseFloat(row.pan.value);
      row.panv.textContent = Math.abs(v) < 0.03 ? 'C' : (v < 0 ? 'L' : 'R') + Math.round(Math.abs(v) * 100);
      this.h.onPatch(row.track.id, { pan: v }, true);
    });
    el.querySelector('.th-x').addEventListener('click', () => this.h.onDelete(row.track.id));
    el.querySelector('.th-fx').addEventListener('click', (e) => {
      e.stopPropagation();
      this.h.onFx?.(row.track.id);
    });
    // 有任何一个效果器开着，轨头亮一下，一眼能看出哪条轨处理过
    const fxOn = (tr) => {
      const f = tr?.fx;
      if (!f) return false;
      return ['eq', 'comp', 'sat', 'dly', 'rev'].some((k) => f[k] && f[k].on);
    };
    row.el.querySelector('.th-fx')?.classList.toggle('on', fxOn(track));

    row.name.addEventListener('dblclick', () => {
      row.name.contentEditable = 'true';
      row.name.focus();
      document.execCommand('selectAll', false, null);
    });
    row.name.addEventListener('blur', () => {
      if (row.name.contentEditable !== 'true') return;
      row.name.contentEditable = 'false';
      const v = (row.name.textContent || '').trim().slice(0, 40);
      if (v && v !== row.track.name) this.h.onPatch(row.track.id, { name: v });
      else row.name.textContent = row.track.name;
    });
    row.name.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        row.name.blur();
      }
    });

    // 波形区：单击定位播放头，拖动可横向移动该轨起点
    row.body.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      const x0 = e.clientX;
      const startTime = row.track.start || 0;
      let moved = false;
      const onMove = (ev) => {
        const dx = ev.clientX - x0;
        if (!moved && Math.abs(dx) < 4) return;
        moved = true;
        row.el.classList.add('dragging');
        const ns = Math.max(0, Math.round((startTime + dx / this.px) * 100) / 100);
        this.h.onPatch(row.track.id, { start: ns }, true);
      };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        row.el.classList.remove('dragging');
        if (moved) this.h.onCommit?.();
        else this.h.onSeek(this.timeAt(e.clientX));
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    });
    return row;
  }

  layout() {
    const maxEnd = this.tracks.reduce((m, t) => Math.max(m, (t.start || 0) + (t.duration || 0)), 0);
    this.vw = Math.max(160, this.root.clientWidth - HEADER_W);
    // 空工程或内容比视口窄时，画布宽度跟随视口，避免出现无意义的下滚动条
    const need = maxEnd > 0 ? Math.ceil((maxEnd + PAD_SEC) * this.px) : 0;
    this.contentW = Math.max(this.vw, need);
    this.lanes.querySelectorAll('.lane').forEach((el) => {
      const body = el.querySelector('.lbody');
      if (body) body.style.width = this.contentW + 'px';
    });
    this.ruler.style.width = this.vw + 'px';
    this.inner.style.width = HEADER_W + this.contentW + 'px';
    this.playhead.style.height = '100%';
    this.redrawRuler();
  }

  redrawRuler() {
    const cv = this.ruler;
    const vw = this.vw;
    const sx = this.scrollX;
    cv.style.width = vw + 'px';
    cv.style.height = RULER_H + 'px';
    cv.width = Math.ceil(vw * this.dpr);
    cv.height = Math.ceil(RULER_H * this.dpr);
    cv.style.transform = `translateX(${HEADER_W + sx}px)`;
    const ctx = cv.getContext('2d');
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, vw, RULER_H);
    ctx.fillStyle = '#0b0b10';
    ctx.fillRect(0, 0, vw, RULER_H);
    ctx.translate(-sx, 0);

    const x0 = sx;
    const x1 = sx + vw;
    const barDur = (60 / this.bpm) * 4;
    const barPx = barDur * this.px;
    if (barPx > 6) {
      ctx.strokeStyle = 'rgba(255,255,255,0.06)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let x = Math.floor(x0 / barPx) * barPx; x < x1; x += barPx) {
        const px = Math.round(x) + 0.5;
        ctx.moveTo(px, RULER_H * 0.45);
        ctx.lineTo(px, RULER_H);
      }
      ctx.stroke();
    }

    const steps = [0.25, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300];
    const step = steps.find((s) => s * this.px >= 76) || 600;
    // 小于 1 秒的刻度带一位小数，避免放大后出现重复的 “00:17 / 00:17”
    const fine = step < 1;
    const label = (t) => {
      const m = Math.floor(t / 60 + 1e-9);
      const sec = t - m * 60;
      const ss = fine ? sec.toFixed(1) : String(Math.round(sec));
      return String(m).padStart(2, '0') + ':' + (ss.length < 2 ? '0' + ss : ss);
    };
    ctx.fillStyle = 'rgba(226,228,240,0.62)';
    ctx.font = '500 10.5px "Inter","Segoe UI",system-ui,sans-serif';
    ctx.textBaseline = 'middle';
    const first = Math.max(0, Math.floor(x0 / (step * this.px)) * step);
    for (let t = first; t * this.px < x1; t = +(t + step).toFixed(4)) {
      const x = t * this.px;
      const txt = label(t);
      const w = ctx.measureText(txt).width;
      // 贴右边界的刻度标签改成左推，避免"03:"被视口裁掉半截
      let tx = x + 5;
      if (tx + w > x1 - 4) tx = Math.max(x0 - 2, x1 - 4 - w);
      ctx.fillText(txt, tx, RULER_H * 0.42);
      ctx.strokeStyle = 'rgba(255,255,255,0.14)';
      ctx.beginPath();
      ctx.moveTo(Math.round(x) + 0.5, RULER_H * 0.62);
      ctx.lineTo(Math.round(x) + 0.5, RULER_H * 0.82);
      ctx.stroke();
    }
  }

  drawLane(row) {
    const track = row.track;
    const cv = row.canvas;
    const vw = this.vw;
    const sx = this.scrollX;
    cv.width = Math.ceil(vw * this.dpr);
    cv.height = Math.ceil(LANE_H * this.dpr);
    cv.style.width = vw + 'px';
    cv.style.height = LANE_H + 'px';
    cv.style.transform = `translateX(${sx}px)`;
    const ctx = cv.getContext('2d');
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, vw, LANE_H);
    ctx.translate(-sx, 0);

    const x0v = sx;
    const x1v = sx + vw;
    const w = this.contentW;

    // 底色
    const g0 = ctx.createLinearGradient(0, 0, 0, LANE_H);
    g0.addColorStop(0, 'rgba(255,255,255,0.022)');
    g0.addColorStop(1, 'rgba(255,255,255,0.008)');
    ctx.fillStyle = g0;
    ctx.fillRect(x0v, 0, vw, LANE_H);

    // 小节网格
    const barPx = (60 / this.bpm) * 4 * this.px;
    if (barPx > 7) {
      ctx.strokeStyle = 'rgba(255,255,255,0.045)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      for (let x = Math.floor(x0v / barPx) * barPx; x < x1v; x += barPx) {
        ctx.moveTo(Math.round(x) + 0.5, 0);
        ctx.lineTo(Math.round(x) + 0.5, LANE_H);
      }
      ctx.stroke();
    }

    const peaks = this.peaks.get(track.file);
    const x0 = (track.start || 0) * this.px;
    const dur = track.duration || 0;
    const wpx = Math.max(2, dur * this.px);

    if (!peaks) {
      ctx.strokeStyle = 'rgba(255,255,255,0.12)';
      ctx.setLineDash([4, 5]);
      ctx.strokeRect(x0 + 0.5, 12.5, wpx - 1, LANE_H - 25);
      ctx.setLineDash([]);
    } else {
      const clip = (y) => Math.max(0, Math.min(LANE_H, y));
      const mid = LANE_H / 2;
      const amp = LANE_H * 0.42;

      const grad = ctx.createLinearGradient(x0, 0, x0 + wpx, 0);
      const c = track.color || '#7C5CFF';
      grad.addColorStop(0, c + 'cc');
      grad.addColorStop(0.5, c + 'f2');
      grad.addColorStop(1, c + '99');

      ctx.beginPath();
      const xa = Math.max(Math.floor(x0), Math.floor(x0v));
      const xb = Math.min(Math.ceil(x0 + wpx), Math.ceil(x1v));
      const per = peaks.perSec;
      const cols = peaks.max.length;
      let started = false;
      for (let x = xa; x <= xb; x++) {
        const t = (x - x0) / this.px;
        const idx = Math.min(cols - 1, Math.max(0, Math.floor(t * per)));
        const y = clip(mid - peaks.max[idx] * amp);
        if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
      }
      for (let x = xb; x >= xa; x--) {
        const t = (x - x0) / this.px;
        const idx = Math.min(cols - 1, Math.max(0, Math.floor(t * per)));
        ctx.lineTo(x, clip(mid - peaks.min[idx] * amp));
      }
      if (started) {
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }

      ctx.strokeStyle = 'rgba(255,255,255,0.10)';
      ctx.beginPath();
      ctx.moveTo(Math.max(x0, x0v), mid + 0.5);
      ctx.lineTo(Math.min(x0 + wpx, x1v), mid + 0.5);
      ctx.stroke();
    }

    // 起点左侧压暗，表示音频尚未开始
    if (x0 > x0v) {
      ctx.fillStyle = 'rgba(10,10,14,0.35)';
      ctx.fillRect(x0v, 0, Math.min(x0, x1v) - x0v, LANE_H);
    }
  }

  redrawAll() {
    this.rows.forEach((row) => this.drawLane(row));
  }

  setZoom(px) {
    this.zoomAt(px, null);
  }

  /**
   * 缩放到 px（px/秒），并保持 clientX 处的时间点不动（滚轮缩放的手感）。
   * clientX 为 null 时用播放头做锚点。
   */
  zoomAt(px, clientX) {
    const next = Math.max(MIN_PX, Math.min(MAX_PX, px));
    const first = !this._zoomed;
    if (!first && Math.abs(next - this.px) < 0.01) return;
    this._zoomed = true;
    const rect = this.root.getBoundingClientRect();
    const hasX = typeof clientX === 'number' && isFinite(clientX);
    const anchorT = hasX ? this.timeAt(clientX) : (this.playheadTime || 0);
    const offset = hasX
      ? Math.max(0, clientX - rect.left - HEADER_W)
      : this.vw * 0.35;
    this.px = next;
    this.layout();
    this.root.scrollLeft = Math.max(0, Math.min(
      Math.max(0, this.contentW - this.vw),
      Math.round(anchorT * next - offset),
    ));
    this.redrawRuler();
    this.redrawAll();
    this.h.onZoom?.(next);
  }

  /** 缩放到刚好放下整首（含尾部留白 PAD_SEC），并把视口挪回开头 */
  fit(tries = 0) {
    this.layout();
    const end = this.totalDuration();
    if (end <= 0.2) {
      this.px = 26;
      this.layout();
      this.root.scrollLeft = 0;
      this.redrawRuler();
      this.redrawAll();
      this.h.onZoom?.(this.px);
      return;
    }
    // 用实时量到的视口宽度算，并且把内容尾部留白一起算进去，
    // 否则算出来会比视口宽一点点、又冒出横向滚动条
    const vw = Math.max(160, this.root.clientWidth - HEADER_W);
    const usable = Math.max(120, vw - 10);
    const px = Math.max(MIN_PX, Math.min(MAX_PX, usable / (end + PAD_SEC)));
    this.px = px;
    this.layout();
    this.root.scrollLeft = 0;
    this.redrawRuler();
    this.redrawAll();
    this.h.onZoom?.(px);
    // 刚加完轨道/滚动条出现时视口宽度还会再变一次，下一帧按新宽度重算，最多 3 次
    if (tries < 3) {
      requestAnimationFrame(() => {
        const vw2 = Math.max(160, this.root.clientWidth - HEADER_W);
        if (Math.abs(vw2 - vw) > 2) this.fit(tries + 1);
      });
    }
  }

  scrollTo(t) {
    const x = t * this.px;
    const view = this.vw;
    if (x < this.root.scrollLeft + 40 || x > this.root.scrollLeft + view - 120) {
      this.root.scrollLeft = Math.max(0, x - view * 0.35);
    }
  }

  setPlayhead(t) {
    this.playheadTime = t;
    this.playhead.style.transform = `translateX(${HEADER_W + t * this.px}px)`;
    this.scrollTo(t);
  }

  totalDuration() {
    return this.tracks.reduce((m, t) => Math.max(m, (t.start || 0) + (t.duration || 0)), 0);
  }
}

export { fmt };
