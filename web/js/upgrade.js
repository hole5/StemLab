/* 统一升级卡：后端回 402 时，任何页面都能弹同一张卡，不各写文案。 */
(function () {
  const FEATURE_ZH = {
    demucs: '高质量分轨（Demucs）', score_export: '乐谱导出（MusicXML / SVG / PDF）',
    midi_edit: '音符编辑保存', export_hq: '24bit WAV / 320k MP3 导出',
    mix_auto: '智能混音写回', arrange_full: '全声部编曲', ace: 'AI 生成 loop',
    batch: '批量处理',
  };

  let dlg = null;
  let lastErr = null;

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"]/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  }

  function build() {
    if (dlg) return dlg;
    dlg = document.createElement('div');
    dlg.className = 'up-back';
    dlg.innerHTML = `
      <div class="up-card" role="dialog" aria-modal="true">
        <button class="up-x" aria-label="关闭">×</button>
        <h3 id="upTitle">需要升级套餐</h3>
        <p class="up-sub" id="upSub"></p>
        <div class="up-plans" id="upPlans"></div>
        <div class="up-rows">
          <div class="up-row">
            <input id="upCode" placeholder="兑换码（SL-XXXX-XXXX-XXXX）或社区授权码（SL1.xxx.yyy）">
            <button class="up-btn" id="upRedeem">兑换</button>
          </div>
          <div class="up-msg" id="upMsg"></div>
        </div>
        <p class="up-fine">付款/兑换码由作者人工发放，通常 24 小时内。已完成的工程不会因为额度用完而受影响。</p>
      </div>`;
    document.body.appendChild(dlg);

    const close = () => dlg.classList.remove('on');
    dlg.querySelector('.up-x').addEventListener('click', close);
    dlg.addEventListener('click', (e) => { if (e.target === dlg) close(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') close(); });

    dlg.querySelector('#upRedeem').addEventListener('click', async () => {
      const code = (dlg.querySelector('#upCode').value || '').trim();
      const msg = dlg.querySelector('#upMsg');
      if (!code) { msg.textContent = '先填兑换码'; msg.className = 'up-msg bad'; return; }
      const isCommunity = code.indexOf('SL1.') === 0;
      try {
        const r = await fetch(isCommunity ? '/api/license' : '/api/redeem', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code }),
        });
        const d = await r.json();
        if (!d.ok) { msg.textContent = d.msg || d.error || '兑换失败'; msg.className = 'up-msg bad'; return; }
        msg.textContent = d.msg || '已开通，刷新页面即可使用';
        msg.className = 'up-msg ok';
        setTimeout(() => location.reload(), 900);
      } catch (e) {
        msg.textContent = '连不上服务，稍后再试';
        msg.className = 'up-msg bad';
      }
    });
    return dlg;
  }

  async function loadPlans() {
    const box = dlg.querySelector('#upPlans');
    if (box.dataset.done) return;
    try {
      const r = await fetch('/api/billing/plans');
      const d = await r.json();
      const plans = (d.plans || []).filter((p) => p.code !== 'free');
      box.innerHTML = plans.map((p) => {
        const l = p.limits || {};
        return `<div class="up-plan${p.code === 'pro' ? ' hot' : ''}">
          <div class="n">${esc(p.name)}</div>
          <div class="p">¥${(p.price_cents / 100).toFixed(0)}<span>/月</span></div>
          <ul>
            <li>高质量分轨 ${l.demucs_min || 0} 分钟/月</li>
            <li>乐谱导出 · 音符编辑 · 智能混音</li>
            <li>${l.export_hq ? '24bit WAV / 320k 导出' : '128k 导出'}</li>
            <li>存储 ${Math.round((l.storage_mb || 0) / 1024)} GB</li>
          </ul>
        </div>`;
      }).join('');
      box.dataset.done = '1';
    } catch (e) {
      box.innerHTML = '<div class="up-plan"><div class="n">套餐信息暂时取不到</div></div>';
    }
  }

  window.SLUpgrade = {
    show(err) {
      lastErr = err || {};
      const d = build();
      const f = lastErr.feature;
      const community = lastErr.code === 'license_required';
      d.querySelector('#upTitle').textContent = community
        ? '社区版免费额度已用完'
        : (lastErr.code === 'quota_exceeded' ? '本周期 GPU 额度已用完' : '需要升级套餐');
      d.querySelector('#upSub').textContent = lastErr.error || lastErr.msg
        || (f ? (FEATURE_ZH[f] || f) + ' 需要付费套餐' : '这个功能需要付费套餐');
      d.querySelector('#upCode').placeholder = community
        ? '输入授权码（SL1.xxxx.yyyy）解锁'
        : '输入兑换码（SL-XXXX-XXXX-XXXX）';
      d.querySelector('#upMsg').textContent = '';
      d.classList.add('on');
      loadPlans();
    },
    close() { if (dlg) dlg.classList.remove('on'); },
  };
})();
