/* 智能混音面板：先预演（只分析、不动工程），看清每轨会给多少增益/声像/EQ/混响/压缩，
   勾选后一键写回混音台；写回前记一份快照，随时能「还原上一次」。 */
import { req } from './api.js';

const ROLE = {
  melody: '主旋律', counter: '对位', bass: '低音', drums: '鼓',
  pad: '和弦垫', comp: '伴奏', audio: '原曲', other: '其它',
};

let host = null;
let plan = null;          // 最近一次预演结果
let snap = null;          // 上一次应用前的快照（还原用）
let appliedCount = 0;
let opts = { rev: 1, comp: true };
let picked = new Set();
let busy = false;
let pending = false;

const $ = (s) => host.dom.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const dbTxt = (v) => (v > 0 ? '+' : '') + Number(v).toFixed(1) + ' dB';

function el() {
  let d = document.getElementById('mixDlg');
  if (d) return d;
  d = document.createElement('div');
  d.id = 'mixDlg';
  d.className = 'mixdlg-mask';
  d.innerHTML = `
    <div class="mixdlg" role="dialog" aria-label="智能混音">
      <div class="mixdlg-head">
        <div>
          <b>智能混音</b>
          <span class="mixdlg-sub" id="mixDlgSub">正在分析每条轨的电平与频段…</span>
        </div>
        <button class="icon" id="mixDlgClose" title="关闭（Esc）">✕</button>
      </div>
      <div class="mixdlg-tools">
        <label class="sc-field">混响量
          <select id="mixDlgRev">
            <option value="0.5">×0.5（干一些）</option>
            <option value="1" selected>×1（默认）</option>
            <option value="1.5">×1.5（湿一些）</option>
          </select>
        </label>
        <label class="mixdlg-chk"><input type="checkbox" id="mixDlgComp" checked> 给铺底/伴奏/对位加压缩</label>
        <span class="midi-sep"></span>
        <button class="mbtn" id="mixDlgAll">全选</button>
        <button class="mbtn" id="mixDlgNone">全不选</button>
        <button class="mbtn" id="mixDlgReload" title="按当前设置重新分析一遍">重新分析</button>
        <span class="mixdlg-count" id="mixDlgCount"></span>
      </div>
      <div class="mixdlg-body" id="mixDlgBody"><div class="mixdlg-empty">分析中…</div></div>
      <div class="mixdlg-foot">
        <span class="mixdlg-hint" id="mixDlgHint">预演不会改工程；点「应用」才会把每轨的 增益 / 声像 / EQ / 混响 / 压缩 写回混音台，之后还能手动再改。</span>
        <div class="mixdlg-acts">
          <button class="btn ghost small" id="mixDlgUndo" disabled title="把每轨的增益/声像/效果还原到上一次应用之前">还原上一次</button>
          <button class="btn small" id="mixDlgApply" disabled>应用</button>
        </div>
      </div>
    </div>`;
  host.dom.body.appendChild(d);
  d.addEventListener('click', (e) => { if (e.target === d) close(); });
  d.querySelector('#mixDlgClose').addEventListener('click', close);
  d.querySelector('#mixDlgRev').addEventListener('change', (e) => { opts.rev = parseFloat(e.target.value); load(); });
  d.querySelector('#mixDlgComp').addEventListener('change', (e) => { opts.comp = e.target.checked; load(); });
  d.querySelector('#mixDlgReload').addEventListener('click', () => load());
  d.querySelector('#mixDlgAll').addEventListener('click', () => { (plan?.tracks || []).forEach((r) => picked.add(r.id)); draw(); });
  d.querySelector('#mixDlgNone').addEventListener('click', () => { picked.clear(); draw(); });
  d.querySelector('#mixDlgApply').addEventListener('click', apply);
  d.querySelector('#mixDlgUndo').addEventListener('click', undo);
  d.querySelector('#mixDlgBody').addEventListener('change', (e) => {
    const cb = e.target.closest('input[data-id]');
    if (!cb) return;
    if (cb.checked) picked.add(cb.dataset.id); else picked.delete(cb.dataset.id);
    // 只更新这一行与页脚，避免整张表重画（会丢滚动位置与焦点）
    const tr = cb.closest('tr');
    if (tr) tr.classList.toggle('off', !cb.checked);
    const allBox = $('#mixDlgAllBox');
    const total = (plan?.tracks || []).length;
    if (allBox) {
      allBox.checked = picked.size === total;
      allBox.indeterminate = picked.size > 0 && picked.size < total;
    }
    updateFoot();
  });
  host.dom.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && document.getElementById('mixDlg')?.classList.contains('open')) close();
  });
  return d;
}

function open_() {
  const d = el();
  d.classList.add('open');
  snap = null;
  appliedCount = 0;
  picked = new Set();
  load();
}

async function load() {
  if (busy) { pending = true; return; }   // 分析中又改了混响量/压缩：记下来，这轮结束再补跑
  busy = true;
  pending = false;
  const body = $('#mixDlgBody');
  if (body) body.innerHTML = '<div class="mixdlg-empty">分析中…（要读每条轨的音频算电平与频段，几秒）</div>';
  try {
    plan = await req('/api/mix/auto', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ apply: false, rev: opts.rev, comp: opts.comp }),
    });
    plan.tracks = plan.tracks || [];
    if (!picked.size) plan.tracks.forEach((r) => picked.add(r.id));
    draw();
  } catch (e) {
    if (body) body.innerHTML = `<div class="mixdlg-empty err">分析失败：${esc(e.message)}</div>`;
  } finally {
    busy = false;
    updateFoot();     // busy 刚清掉，必须重算一次按钮可用态，否则「应用」会一直是灰的
    if (pending) { pending = false; load(); }
  }
}

function draw() {
  const rows = plan?.tracks || [];
  const body = $('#mixDlgBody');
  if (!body) return;
  if (!rows.length) {
    body.innerHTML = '<div class="mixdlg-empty">工程里没有可分析的轨道。先导入一首歌，或生成几条配乐轨。</div>';
    updateFoot();
    return;
  }
  const anchor = rows.reduce((a, r) => (r.rms > a.rms ? r : a), rows[0]);
  const capped = rows.filter((r) => r.capped && picked.has(r.id));
  const sub = $('#mixDlgSub');
  if (sub) {
    sub.textContent = `锚点 ${anchor.name} ${anchor.rms} dB · ${rows.length} 轨${capped.length ? ` · ${capped.length} 轨被 +6 dB 上限截断` : ''}`;
  }
  body.innerHTML = `<table class="mixtbl">
    <thead><tr>
      <th class="c"><input type="checkbox" id="mixDlgAllBox"></th>
      <th>轨道</th><th>角色</th><th class="r">有效电平</th><th class="r">增益</th>
      <th class="r">声像</th><th class="r">混响</th><th>EQ</th><th>压缩</th>
    </tr></thead>
    <tbody>${rows.map((r) => `<tr class="${picked.has(r.id) ? '' : 'off'}">
      <td class="c"><input type="checkbox" data-id="${r.id}" ${picked.has(r.id) ? 'checked' : ''}></td>
      <td class="name" title="${esc(r.name)}">${esc(r.name)}${r.capped ? '<i class="cap" title="按角色本该推更多，但单轨增益上限是 +6 dB（gain 2.0）">上限</i>' : ''}</td>
      <td><span class="role">${ROLE[r.role] || esc(r.role)}</span></td>
      <td class="r num">${r.rms} dB</td>
      <td class="r num ${r.gainDb > 0 ? 'up' : r.gainDb < 0 ? 'dn' : ''}">${dbTxt(r.gainDb)}</td>
      <td class="r num">${Math.abs(r.pan) < 0.005 ? '中' : (r.pan > 0 ? 'R' : 'L') + Math.round(Math.abs(r.pan) * 100)}</td>
      <td class="r num">${r.rev > 0.005 ? Math.round(r.rev * 100) + '%' : '—'}</td>
      <td class="eq">${esc(r.eqText || '—')}</td>
      <td class="cp">${esc(r.compText || '—')}</td>
    </tr>`).join('')}</tbody>
  </table>`;
  const allBox = $('#mixDlgAllBox');
  if (allBox) {
    allBox.checked = picked.size === rows.length;
    allBox.indeterminate = picked.size > 0 && picked.size < rows.length;
    allBox.addEventListener('change', () => {
      picked = allBox.checked ? new Set(rows.map((r) => r.id)) : new Set();
      draw();
    });
  }
  updateFoot();
}

function updateFoot() {
  const n = picked.size;
  const apply = $('#mixDlgApply');
  if (apply) {
    apply.disabled = n === 0 || busy;
    apply.textContent = `应用到选中 ${n} 轨`;
  }
  const cnt = $('#mixDlgCount');
  if (cnt) cnt.textContent = `已选 ${n} / ${(plan?.tracks || []).length}`;
  const undoBtn = $('#mixDlgUndo');
  if (undoBtn) {
    undoBtn.disabled = !snap;
    undoBtn.textContent = snap ? `还原上一次（${appliedCount} 轨）` : '还原上一次';
  }
}

async function apply() {
  if (!picked.size || busy) return;
  busy = true;
  const btn = $('#mixDlgApply');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '写回中…';
  try {
    // 先记快照：可以随时还原到"应用前"
    const st = await host.getState();
    snap = (st.tracks || []).map((t) => ({ id: t.id, gain: t.gain, pan: t.pan, fx: t.fx }));
    const d = await req('/api/mix/auto', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ apply: true, only: [...picked], rev: opts.rev, comp: opts.comp }),
    });
    appliedCount = (d.applied || []).length;
    if (d.state && host.onState) host.onState(d.state);
    const rows = (d.tracks || []).filter((r) => picked.has(r.id));
    const caps = rows.filter((r) => r.capped).length;
    if (host.toast) {
      host.toast(`已写回 ${appliedCount} 轨${caps ? `（其中 ${caps} 轨被 +6 dB 上限截断，整体还是偏小）` : ''}，混音台可继续手改`, 'ok');
    }
    if (caps && $('#mixDlgHint')) {
      $('#mixDlgHint').innerHTML = '提示：被「上限」截断的轨本身录得偏小，想更响得先在「AI 编曲」里把那条轨的电平推上去重新生成，或者手动再拉推子。';
    }
  } catch (e) {
    if (host.toast) host.toast('写回失败：' + e.message, 'err');
  } finally {
    busy = false;
    btn.disabled = false;
    btn.textContent = old;
    updateFoot();
  }
}
async function undo() {
  if (!snap || busy) return;
  busy = true;
  const btn = $('#mixDlgUndo');
  btn.disabled = true;
  try {
    for (const s of snap) {
      await req('/api/tracks/' + s.id, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ gain: s.gain, pan: s.pan, fx: s.fx }),
      });
    }
    const st = await host.getState();
    if (host.onState) host.onState(st);
    if (host.toast) host.toast(`已还原到应用前的 ${snap.length} 轨设置`, 'ok');
    snap = null;
    appliedCount = 0;
  } catch (e) {
    if (host.toast) host.toast('还原失败：' + e.message, 'err');
  } finally {
    busy = false;
    updateFoot();
  }
}

function close() {
  const d = document.getElementById('mixDlg');
  if (d) d.classList.remove('open');
}

export function openMixPanel(o) {
  host = o;
  open_();
}

export function initMixPanel(o) {
  host = o;
  ['mixAuto', 'btnMixAuto'].forEach((id) => {
    const b = document.getElementById(id);
    if (b) b.addEventListener('click', () => open_());
  });
  return true;
}
