// 社区版额度提示：只做「输入授权码 → 解锁」，不展示任何价格信息。
(() => {
  const CSS = `
  .up-back{position:fixed;inset:0;background:rgba(8,10,14,.62);backdrop-filter:blur(3px);z-index:120;display:none;align-items:center;justify-content:center}
  .up-back.on{display:flex}
  .up-card{width:440px;max-width:92vw;background:#161a21;border:1px solid #2a3038;border-radius:14px;box-shadow:0 24px 60px rgba(0,0,0,.55);padding:22px 22px 18px;color:#e8ecf2}
  .up-card h3{margin:0 0 6px;font-size:16px}
  .up-card p{margin:0 0 14px;font-size:12.5px;line-height:1.7;color:#9aa4b2}
  .up-card input{width:100%;box-sizing:border-box;background:#0f1217;border:1px solid #2a3038;border-radius:9px;color:#e8ecf2;padding:10px 12px;font:13px/1.4 ui-monospace,Menlo,Consolas,monospace}
  .up-card input:focus{outline:none;border-color:#6f5bd6}
  .up-row{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:12px}
  .up-msg{font-size:12px;color:#e8a33d;min-height:16px}
  .up-btn{background:#6f5bd6;border:0;color:#fff;border-radius:9px;padding:9px 16px;font-size:13px;cursor:pointer}
  .up-btn:hover{filter:brightness(1.1)}
  .up-close{background:transparent;border:1px solid #2a3038;color:#9aa4b2;border-radius:9px;padding:9px 14px;font-size:13px;cursor:pointer}`;

  let dlg = null;

  function ensure() {
    if (dlg) return dlg;
    const st = document.createElement('style');
    st.textContent = CSS;
    document.head.appendChild(st);
    dlg = document.createElement('div');
    dlg.className = 'up-back';
    dlg.innerHTML = `<div class="up-card">
      <h3>社区版免费额度已用完</h3>
      <p id="upSub">免费额度按「解锁过的新歌首数」计算，同一首歌重复操作不会重复计数。
      已完成工程仍可打开、试听和导出。继续编辑新歌需要向作者索取授权码。</p>
      <input id="upCode" placeholder="输入授权码（SL2.xxxx.yyyy）" spellcheck="false">
      <div class="up-row"><span class="up-msg" id="upMsg"></span>
        <span><button class="up-close" id="upClose">关闭</button>
        <button class="up-btn" id="upOk">解锁</button></span></div>
    </div>`;
    document.body.appendChild(dlg);
    dlg.querySelector('#upClose').onclick = () => dlg.classList.remove('on');
    dlg.addEventListener('mousedown', (e) => { if (e.target === dlg) dlg.classList.remove('on'); });
    dlg.querySelector('#upOk').onclick = submit;
    dlg.querySelector('#upCode').addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    return dlg;
  }

  async function submit() {
    const d = ensure();
    const code = d.querySelector('#upCode').value.trim();
    const msg = d.querySelector('#upMsg');
    if (!code) { msg.textContent = '请先粘贴授权码'; return; }
    msg.textContent = '校验中…';
    try {
      const r = await fetch('/api/license', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      });
      const j = await r.json().catch(() => ({}));
      if (r.ok && j.ok) {
        msg.style.color = '#4ec97a';
        msg.textContent = j.msg || '已解锁';
        setTimeout(() => { d.classList.remove('on'); location.reload(); }, 900);
      } else {
        msg.style.color = '#e05a5a';
        msg.textContent = j.msg || j.error || '授权码无效';
      }
    } catch (e) {
      msg.style.color = '#e05a5a';
      msg.textContent = '服务连不上：确认 StemLab 还在运行';
    }
  }

  window.SLUpgrade = {
    show(err) {
      const d = ensure();
      d.classList.add('on');
      d.querySelector('#upMsg').textContent = '';
      if (err && (err.error || err.msg)) d.querySelector('#upSub').textContent = err.error || err.msg;
      d.querySelector('#upCode').focus();
    },
    close() { if (dlg) dlg.classList.remove('on'); },
  };
})();
