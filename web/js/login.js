/* 登录页脚本：邮箱验证码登录 */
(function () {
  const $ = (s) => document.querySelector(s);
  const msg = (t, cls) => { const e = $('#msg'); e.textContent = t || ''; e.className = 'msg ' + (cls || ''); };
  const email = $('#email'), code = $('#code'), sendBtn = $('#sendBtn');

  const q = new URLSearchParams(location.search);
  if (q.get('err')) msg('登录失败：' + q.get('err'), 'err');

  // 国内邮箱常见：记住上次用的邮箱
  try { const last = localStorage.getItem('sl_email'); if (last) email.value = last; } catch (e) {}

  let timer = 0;
  function countdown(sec) {
    clearInterval(timer);
    let left = sec;
    sendBtn.disabled = true;
    sendBtn.textContent = left + 's 后重发';
    timer = setInterval(() => {
      left -= 1;
      if (left <= 0) { clearInterval(timer); sendBtn.disabled = false; sendBtn.textContent = '获取验证码'; }
      else sendBtn.textContent = left + 's 后重发';
    }, 1000);
  }

  sendBtn.addEventListener('click', async () => {
    const em = (email.value || '').trim();
    if (!em || em.indexOf('@') < 0) { msg('先填一个能收信的邮箱', 'err'); email.focus(); return; }
    sendBtn.disabled = true;
    msg('正在发送…');
    try {
      const r = await fetch('/auth/email/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: em }),
      });
      const d = await r.json();
      if (!d.ok) { msg(d.msg || d.error || '发送失败', 'err'); sendBtn.disabled = false; return; }
      msg(d.devCode ? ('已发送（本地调试验证码：' + d.devCode + '）') : '验证码已发送，请查收邮件（可能在垃圾箱）', 'ok');
      if (d.devCode) code.value = d.devCode;
      countdown(60);
    } catch (e) {
      msg('连不上服务，确认服务窗口还在', 'err');
      sendBtn.disabled = false;
    }
  });

  $('#emailForm').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const em = (email.value || '').trim();
    const c = (code.value || '').trim();
    if (!em || !c) { msg('邮箱和验证码都要填', 'err'); return; }
    const btn = $('#loginBtn');
    btn.disabled = true; msg('登录中…');
    try {
      const r = await fetch('/auth/email/verify', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: em, code: c }),
      });
      const d = await r.json();
      if (!d.ok) { msg(d.msg || d.error || '登录失败', 'err'); btn.disabled = false; return; }
      try { localStorage.setItem('sl_email', em); } catch (e) {}
      msg('登录成功，正在进入工作台…', 'ok');
      location.href = '/';
    } catch (e) {
      msg('连不上服务，确认服务窗口还在', 'err');
      btn.disabled = false;
    }
  });

  // 回车直接提交
  code.addEventListener('keydown', (e) => { if (e.key === 'Enter') $('#emailForm').requestSubmit(); });
})();
