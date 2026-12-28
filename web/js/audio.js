/** 播放引擎
 *  每轨：src → gain → mute → [高通 → 低架 → 中频 → 高架] → 压缩 → 饱和
 *        → 延迟(干/湿合并) → 声像 → 分析器 ┐
 *        延迟后信号 → 混响发送 ─────────────┤→ 总线 → 母带限幅 → 输出
 *  参数与后端 engine/fx.py 一一对应，听感和导出一致。
 */
const EQ_LOW_HZ = 180;
const EQ_HIGH_HZ = 6000;

const dbToGain = (db) => Math.pow(10, (db || 0) / 20);

/** 这一轨有没有任何一项效果器开着；都没有就走完全直通 */
function fxAnyOn(fx) {
  if (!fx) return false;
  return !!(fx.eq?.on || fx.comp?.on || fx.sat?.on || fx.dly?.on || fx.rev?.on);
}

/** 与 engine/fx.py 的 saturate() 同一套曲线：tanh 归一 + 干湿混合 */
function satCurve(drive, mix) {
  const n = 4096;
  const curve = new Float32Array(n);
  const d = 1 + (drive || 0) * 11;
  const comp = 1 + (0.55 * (d - 1)) / d;
  const m = Math.max(0, Math.min(1, mix || 0));
  for (let i = 0; i < n; i++) {
    const x = (i / (n - 1)) * 2 - 1;
    const wet = (Math.tanh(x * d) / d) * comp;
    curve[i] = x * (1 - m) + wet * m;
  }
  return curve;
}

/** 粉噪循环缓冲：磁带底噪 / 房间噪声床的实时近似 */
function pinkNoiseBuffer(ctx, seconds = 4) {
  const n = Math.floor(ctx.sampleRate * seconds);
  const buf = ctx.createBuffer(2, n, ctx.sampleRate);
  for (let ch = 0; ch < 2; ch++) {
    const d = buf.getChannelData(ch);
    let b0 = 0; let b1 = 0; let b2 = 0;
    for (let i = 0; i < n; i++) {
      const w = Math.random() * 2 - 1;
      b0 = 0.99765 * b0 + w * 0.0990460;
      b1 = 0.96300 * b1 + w * 0.2965164;
      b2 = 0.57000 * b2 + w * 1.0526913;
      d[i] = (b0 + b1 + b2 + w * 0.1848) * 0.12;
    }
    // 首尾交叉淡化，避免循环点"咔"
    const fade = Math.floor(ctx.sampleRate * 0.02);
    for (let i = 0; i < fade; i++) {
      const k = i / fade;
      d[i] = d[i] * k + d[n - fade + i] * (1 - k);
    }
  }
  return buf;
}

export class AudioEngine {
  constructor() {
    this.ctx = null;
    this.master = null;
    this.masterVol = 1;
    this.limiter = null;
    this.reverb = null;
    this.revReturn = null;
    this.irBuffer = null;
    this.masterFx = null;
    this.resolved = new Map();
    this.pending = new Map();
    this.nodes = new Map();
    this.playing = false;
    this.t0 = 0;
    this.off = 0;
  }

  init() {
    if (this.ctx) return this.ctx;
    const Ctor = window.AudioContext || window.webkitAudioContext;
    this.ctx = new Ctor({ sampleRate: 48000, latencyHint: 'interactive' });
    this.master = this.ctx.createGain();
    this.master.gain.value = this.masterVol;
    // 母带限幅：浏览器只有前馈压缩器，够用来"边听边对电平"，导出走真正的峰值限幅
    this.limiter = this.ctx.createDynamicsCompressor();
    this.limiter.threshold.value = -1;
    this.limiter.knee.value = 0;
    this.limiter.ratio.value = 20;
    this.limiter.attack.value = 0.003;
    this.limiter.release.value = 0.12;
    // 母带人味链（近似）：饱和 → 抖晃(延迟调制) → 漂移(增益 LFO) → 噪声 → 限幅
    this.tapeShaper = this.ctx.createWaveShaper();
    this.tapeShaper.oversample = '2x';
    this.tapeShaper.curve = satCurve(0, 0);
    this.tapeDelay = this.ctx.createDelay(0.06);
    this.tapeDelay.delayTime.value = 0.008;
    this.wowOsc = this.ctx.createOscillator();
    this.wowOsc.frequency.value = 0.7;
    this.wowDepth = this.ctx.createGain();
    this.wowDepth.gain.value = 0;
    this.wowOsc.connect(this.wowDepth).connect(this.tapeDelay.delayTime);
    this.flOsc = this.ctx.createOscillator();
    this.flOsc.frequency.value = 6.3;
    this.flDepth = this.ctx.createGain();
    this.flDepth.gain.value = 0;
    this.flOsc.connect(this.flDepth).connect(this.tapeDelay.delayTime);
    this.driftGain = this.ctx.createGain();
    this.driftGain.gain.value = 1;
    this.driftLfo = this.ctx.createOscillator();
    this.driftLfo.frequency.value = 0.11;
    this.driftDepth = this.ctx.createGain();
    this.driftDepth.gain.value = 0;
    this.driftLfo.connect(this.driftDepth).connect(this.driftGain.gain);
    // 噪声：一段舒缓的粉噪循环，磁带底噪与噪声床共用（不同增益）
    this.noiseSrc = this.ctx.createBufferSource();
    this.noiseSrc.buffer = pinkNoiseBuffer(this.ctx, 4);
    this.noiseSrc.loop = true;
    this.noiseGain = this.ctx.createGain();
    this.noiseGain.gain.value = 0;
    this.noiseSrc.connect(this.noiseGain);
    // 母带链内部串好，但 master 接哪儿由 setMasterFx 决定：
    // 全关 → 直进扬声器；只开限幅 → 只经限幅器；开了磁带/噪声/漂移 → 才走整形与 8ms 延迟
    this.tapeShaper.connect(this.tapeDelay)
      .connect(this.driftGain).connect(this.limiter);
    this.noiseGain.connect(this.driftGain);
    this.limiter.connect(this.ctx.destination);
    this.master.connect(this.ctx.destination);
    this.masterRoute = 'direct';
    [this.wowOsc, this.flOsc, this.driftLfo, this.noiseSrc].forEach((n) => { try { n.start(); } catch {} });
    // 混响总线：所有轨共用一条，IR 由服务端生成（和导出用同一份）
    this.reverb = this.ctx.createConvolver();
    this.revReturn = this.ctx.createGain();
    this.revReturn.gain.value = 0.9;
    this.reverb.connect(this.revReturn).connect(this.master);
    if (this.masterFx) this.setMasterFx(this.masterFx);
    return this.ctx;
  }

  /** 服务端 /api/fx/ir 下发的脉冲响应 */
  async setIr(arrayBuffer) {
    this.init();
    try {
      this.irBuffer = await this.ctx.decodeAudioData(arrayBuffer);
      this.reverb.buffer = this.irBuffer;
    } catch {
      this.irBuffer = null;
    }
  }

  setMasterFx(mf) {
    this.masterFx = mf;
    if (!this.ctx) return;
    const lim = mf?.limiter || {};
    const now = this.ctx.currentTime;
    // 三档路由：全关=直通；只开限幅=只经限幅器；开了人味链=才进整形/延迟/漂移
    const shaping = !!(mf?.tape?.on || mf?.noise?.on || mf?.drift?.on);
    const route = shaping ? 'fx' : (lim.on ? 'limiter' : 'direct');
    if (route !== this.masterRoute) {
      try { this.master.disconnect(); } catch { /* 未连接 */ }
      if (route === 'fx') this.master.connect(this.tapeShaper);
      else if (route === 'limiter') this.master.connect(this.limiter);
      else this.master.connect(this.ctx.destination);
      this.masterRoute = route;
    }
    if (lim.on) {
      this.limiter.threshold.setTargetAtTime(Math.max(-60, lim.ceiling ?? -1), now, 0.02);
      this.limiter.ratio.setTargetAtTime(20, now, 0.02);
    } else {
      this.limiter.threshold.setTargetAtTime(0, now, 0.02);
      this.limiter.ratio.setTargetAtTime(1, now, 0.02);
    }
    this.limiter.release.setTargetAtTime(Math.max(0.02, (lim.release ?? 120) / 1000), now, 0.02);
    const rev = mf?.rev || {};
    this.revReturn.gain.setTargetAtTime(rev.return ?? 0.9, now, 0.05);

    // ---- 人味链：磁带 / 噪声床 / 漂移（与 engine/fx.py 的 master_chain 对应）
    const tp = mf?.tape || {};
    const tpOn = !!tp.on;
    this.tapeShaper.curve = tpOn ? satCurve(tp.drive ?? 0.25, 1) : satCurve(0, 0);
    // 抖晃深度换算：音高偏移 a → 读指针偏移 a/(2π·f) 秒
    const a1 = tpOn ? 0.0004 + 0.0026 * Math.max(0, Math.min(1, tp.wow ?? 0.15)) : 0;
    const a2 = tpOn ? 0.00008 + 0.0006 * Math.max(0, Math.min(1, tp.flutter ?? 0.12)) : 0;
    this.wowDepth.gain.setTargetAtTime(a1 / (2 * Math.PI * 0.7), now, 0.05);
    this.flDepth.gain.setTargetAtTime(a2 / (2 * Math.PI * 6.3), now, 0.05);

    const nz = mf?.noise || {};
    const hiss = tpOn ? dbToGain(tp.hiss ?? -66) : 0;
    const bed = nz.on ? dbToGain(nz.level ?? -60) : 0;
    this.noiseGain.gain.setTargetAtTime(Math.min(0.5, hiss + bed), now, 0.08);

    const dr = mf?.drift || {};
    const amt = dr.on ? Math.max(0, Math.min(1, dr.amount ?? 0.25)) : 0;
    // 关掉时必须是 0：以前固定加 0.01，等于永远有 ±1% 的慢速音量摆动
    this.driftDepth.gain.setTargetAtTime(dr.on ? 0.010 + 0.030 * amt : 0, now, 0.05);
  }

  /** 切换单轨的"直通 / 过效果器链"两条路径：两条只能有一条接声像，否则会叠成双份 */
  routeTrack(n, on) {
    if (!n || n.fxOn === on) return;
    try { n.m.disconnect(); } catch { /* 未连接 */ }
    try { n.dsum.disconnect(n.p); } catch { /* 未连接 */ }
    if (on) { n.m.connect(n.hp); n.dsum.connect(n.p); }
    else { n.m.connect(n.p); }
    n.fxOn = on;
  }

  /** 单轨效果器参数落盘后的实时应用（不需要重建节点） */
  applyFx(id, fx) {
    const n = this.nodes.get(id);
    if (!n || !this.ctx || !fx) return;
    const now = this.ctx.currentTime;
    const eq = fx.eq || {};
    const eqOn = !!eq.on;
    n.hp.frequency.setTargetAtTime(eqOn ? Math.min(400, eq.hp ?? 30) : 8, now, 0.02);
    n.low.gain.setTargetAtTime(eqOn ? (eq.low ?? 0) : 0, now, 0.02);
    n.mid.frequency.setTargetAtTime(eqOn ? (eq.midF ?? 1200) : 1200, now, 0.02);
    n.mid.gain.setTargetAtTime(eqOn ? (eq.mid ?? 0) : 0, now, 0.02);
    n.mid.Q.setTargetAtTime(eqOn ? (eq.midQ ?? 1) : 1, now, 0.02);
    n.high.gain.setTargetAtTime(eqOn ? (eq.high ?? 0) : 0, now, 0.02);

    const c = fx.comp || {};
    const compOn = !!c.on;
    n.comp.threshold.setTargetAtTime(compOn ? (c.thr ?? -18) : 0, now, 0.02);
    n.comp.ratio.setTargetAtTime(compOn ? (c.ratio ?? 3) : 1, now, 0.02);
    n.comp.knee.setTargetAtTime(6, now, 0.02);
    n.comp.attack.setTargetAtTime(Math.max(0.001, (c.att ?? 8) / 1000), now, 0.02);
    n.comp.release.setTargetAtTime(Math.max(0.02, (c.rel ?? 120) / 1000), now, 0.02);
    n.compMakeup.gain.setTargetAtTime(compOn ? dbToGain(c.makeup ?? 0) : 1, now, 0.02);

    const s = fx.sat || {};
    const key = `${s.on ? 1 : 0}:${(s.drive ?? 0).toFixed(3)}:${(s.mix ?? 0).toFixed(3)}`;
    if (key !== n.satKey) {
      n.satKey = key;
      n.shaper.curve = satCurve(s.on ? (s.drive ?? 0.3) : 0, s.on ? (s.mix ?? 0.3) : 0);
    }

    const d = fx.dly || {};
    const dOn = !!d.on;
    n.dly.delayTime.setTargetAtTime(Math.max(0.001, (d.time ?? 250) / 1000), now, 0.05);
    n.dlyFb.gain.setTargetAtTime(dOn ? (d.fb ?? 0.25) : 0, now, 0.02);
    n.dlyWet.gain.setTargetAtTime(dOn ? (d.mix ?? 0.15) : 0, now, 0.02);
    n.dlyDry.gain.setTargetAtTime(dOn ? 1 - (d.mix ?? 0.15) : 1, now, 0.02);

    const r = fx.rev || {};
    n.send.gain.setTargetAtTime(r.on ? (r.send ?? 0.25) : 0, now, 0.05);

    // 开关变化时同步切换直通 / 链路过
    this.routeTrack(n, fxAnyOn(fx));
  }

  resume() {
    this.init();
    if (this.ctx.state === 'suspended') return this.ctx.resume();
    return Promise.resolve();
  }

  async load(file) {
    if (this.resolved.has(file)) return this.resolved.get(file);
    if (this.pending.has(file)) return this.pending.get(file);
    const p = (async () => {
      let res;
      try {
        res = await fetch('/audio?f=' + encodeURIComponent(file));
      } catch {
        throw new Error('拿不到音频：本地服务没在跑（双击 start.bat 重启后刷新）');
      }
      if (!res.ok) throw new Error('音频加载失败：' + file);
      const ab = await res.arrayBuffer();
      this.init();
      const buf = await this.ctx.decodeAudioData(ab);
      this.resolved.set(file, buf);
      this.pending.delete(file);
      return buf;
    })();
    this.pending.set(file, p);
    return p;
  }

  async preload(tracks) {
    await Promise.all(tracks.map((t) => this.load(t.file).catch(() => null)));
  }

  has(file) {
    return this.resolved.has(file);
  }

  /** list: [{id,file,gain,pan,start,audible,fx}] */
  start(list, from) {
    const ctx = this.init();
    this.stopSources();
    const t0 = ctx.currentTime + 0.09;
    this.playing = true;
    this.t0 = t0;
    this.off = Math.max(0, from);

    for (const t of list) {
      const buf = this.resolved.get(t.file);
      if (!buf || !t.audible) continue;
      const s = t.start || 0;
      const inside = this.off - s;
      if (inside >= buf.duration) continue;
      const when = t0 + Math.max(0, -inside);
      const offset = Math.max(0, inside);

      const src = ctx.createBufferSource();
      src.buffer = buf;
      const g = ctx.createGain();
      g.gain.value = t.gain;
      const m = ctx.createGain();
      m.gain.value = t.audible ? 1 : 0;

      // ---- 插入式效果器链（关掉时都是中性参数，等于旁通）
      const hp = ctx.createBiquadFilter();
      hp.type = 'highpass';
      hp.frequency.value = 8;
      const low = ctx.createBiquadFilter();
      low.type = 'lowshelf';
      low.frequency.value = EQ_LOW_HZ;
      const mid = ctx.createBiquadFilter();
      mid.type = 'peaking';
      mid.frequency.value = 1200;
      const high = ctx.createBiquadFilter();
      high.type = 'highshelf';
      high.frequency.value = EQ_HIGH_HZ;
      const comp = ctx.createDynamicsCompressor();
      comp.threshold.value = 0;
      comp.ratio.value = 1;
      comp.knee.value = 6;
      comp.attack.value = 0.008;
      comp.release.value = 0.12;
      const compMakeup = ctx.createGain();
      const shaper = ctx.createWaveShaper();
      shaper.oversample = '2x';
      shaper.curve = satCurve(0, 0);

      // 延迟：post → 干 / 湿 → 合并
      const dly = ctx.createDelay(2.0);
      dly.delayTime.value = 0.25;
      const dlyFb = ctx.createGain();
      dlyFb.gain.value = 0;
      const dlyWet = ctx.createGain();
      dlyWet.gain.value = 0;
      const dlyDry = ctx.createGain();
      dlyDry.gain.value = 1;
      const post = ctx.createGain();
      const dsum = ctx.createGain();

      const p = ctx.createStereoPanner();
      p.pan.value = t.pan;
      const an = ctx.createAnalyser();
      an.fftSize = 512;
      an.smoothingTimeConstant = 0.4;
      const send = ctx.createGain();
      send.gain.value = 0;

      // 效果器链的输入（m → hp）由 routeTrack 决定接不接，这里先连到 post 段
      src.connect(g).connect(m);
      m.connect(hp).connect(low).connect(mid).connect(high)
        .connect(comp).connect(compMakeup).connect(shaper).connect(post);
      post.connect(dlyDry).connect(dsum);
      post.connect(dly);
      dly.connect(dlyFb).connect(dly);
      dly.connect(dlyWet).connect(dsum);
      dsum.connect(send).connect(this.reverb);
      p.connect(an).connect(this.master);

      try {
        src.start(when, offset);
      } catch {
        continue;
      }
      const entry = { src, g, m, p, an, hp, low, mid, high, comp, compMakeup, shaper, dly, dlyFb, dlyWet, dlyDry, post, dsum, send, satKey: '', fxOn: null };
      this.nodes.set(t.id, entry);
      // 效果器全关时让 m 直接接声像：不经过 EQ / 压缩 / 2x 波形整形 / 延迟，
      // 播放的就是文件本身（实测整条链会掉 0.2 dB 并引入 -35 dB 级 HF 染色）
      this.routeTrack(entry, fxAnyOn(t.fx));
      if (t.fx) this.applyFx(t.id, t.fx);
    }
  }

  stopSources() {
    this.nodes.forEach((n) => {
      try { n.src.stop(); } catch { /* 已停止 */ }
      try { n.src.disconnect(); } catch { /* ignore */ }
    });
    this.nodes.clear();
  }

  stop() {
    this.stopSources();
    this.playing = false;
    this.off = 0;
  }

  pause() {
    if (this.playing) this.off = this.position();
    this.stopSources();
    this.playing = false;
  }

  position() {
    if (!this.playing || !this.ctx) return this.off;
    return Math.max(0, this.ctx.currentTime - this.t0 + this.off);
  }

  setMaster(v) {
    this.masterVol = v;
    if (this.master) this.master.gain.setTargetAtTime(v, this.ctx.currentTime, 0.01);
  }

  update(id, patch) {
    const n = this.nodes.get(id);
    if ('fx' in patch) this.applyFx(id, patch.fx);
    if (!n) return;
    const now = this.ctx.currentTime;
    if ('gain' in patch) n.g.gain.setTargetAtTime(patch.gain, now, 0.01);
    if ('pan' in patch) n.p.pan.setTargetAtTime(patch.pan, now, 0.01);
    if ('audible' in patch) n.m.gain.setTargetAtTime(patch.audible ? 1 : 0, now, 0.008);
  }

  level(id) {
    const n = this.nodes.get(id);
    if (!n) return 0;
    const buf = new Uint8Array(n.an.fftSize);
    n.an.getByteTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i++) {
      const v = (buf[i] - 128) / 128;
      sum += v * v;
    }
    return Math.sqrt(sum / buf.length);
  }

  /** 把浏览器解码出的音频编码成 24bit PCM WAV，供后端统一处理
   *  用 24bit 而不是 16bit：导入 MP3/FLAC 时不再额外丢掉 48 dB 动态余量，
   *  与工程内部的 24bit 落盘规格一致。
   */
  static encodeWav(buffer) {
    const chs = Math.min(2, buffer.numberOfChannels);
    const len = buffer.length;
    const sr = buffer.sampleRate;
    const bps = 3;                        // bytes per sample
    const bytes = 44 + len * chs * bps;
    const ab = new ArrayBuffer(bytes);
    const view = new DataView(ab);
    const str = (o, s) => { for (let i = 0; i < s.length; i++) view.setUint8(o + i, s.charCodeAt(i)); };
    str(0, 'RIFF');
    view.setUint32(4, bytes - 8, true);
    str(8, 'WAVE');
    str(12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, chs, true);
    view.setUint32(24, sr, true);
    view.setUint32(28, sr * chs * bps, true);
    view.setUint16(32, chs * bps, true);
    view.setUint16(34, bps * 8, true);
    str(36, 'data');
    view.setUint32(40, len * chs * bps, true);

    const chans = [];
    for (let c = 0; c < chs; c++) chans.push(buffer.getChannelData(c));
    const u8 = new Uint8Array(ab);
    let o = 44;
    for (let i = 0; i < len; i++) {
      for (let c = 0; c < chs; c++) {
        const x = Math.max(-1, Math.min(1, chans[c][i]));
        const v = Math.round(x < 0 ? x * 0x800000 : x * 0x7fffff);
        u8[o] = v & 0xff;
        u8[o + 1] = (v >> 8) & 0xff;
        u8[o + 2] = (v >> 16) & 0xff;
        o += 3;
      }
    }
    return new Blob([ab], { type: 'audio/wav' });
  }

  static peaks(buffer, perSec = 160) {
    const ch = buffer.numberOfChannels;
    const sr = buffer.sampleRate;
    const cols = Math.max(1, Math.ceil(buffer.duration * perSec));
    const step = buffer.length / cols;
    const max = new Float32Array(cols);
    const min = new Float32Array(cols);
    const data = [];
    for (let c = 0; c < ch; c++) data.push(buffer.getChannelData(c));
    for (let i = 0; i < cols; i++) {
      const s0 = Math.floor(i * step);
      const s1 = Math.min(buffer.length, Math.floor((i + 1) * step));
      let hi = 0;
      let lo = 0;
      for (let s = s0; s < s1; s += 1) {
        let v = 0;
        for (let c = 0; c < ch; c++) v += data[c][s];
        v /= ch;
        if (v > hi) hi = v;
        if (v < lo) lo = v;
      }
      max[i] = hi;
      min[i] = lo;
    }

    // 显示增益：极轻的素材（< -14 dBFS 峰值）在时间线上会扁成一条线，
    // 这里只放大画面、不改音频本身，最多 5 倍
    let peak = 0;
    for (let i = 0; i < cols; i++) peak = Math.max(peak, Math.abs(max[i]), Math.abs(min[i]));
    const gain = peak > 1e-4 && peak < 0.2 ? Math.min(5, 0.72 / peak) : 1;
    if (gain > 1) {
      for (let i = 0; i < cols; i++) {
        max[i] = Math.min(1, max[i] * gain);
        min[i] = Math.max(-1, min[i] * gain);
      }
    }
    return { max, min, perSec, duration: buffer.duration, gain };
  }
}
