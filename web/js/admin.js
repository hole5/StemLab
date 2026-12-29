/* 后台管理：只依赖 /api/admin/*，角色与权限由后端判定 */
(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"]/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  let toastTimer = 0;
  function toast(t) {
    const el = $('#toast');
    el.textContent = t; el.classList.add('on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('on'), 2600);
  }

  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {}));
    if (r.status === 401) { location.href = '/login'; throw new Error('未登录'); }
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.ok === false) throw new Error(d.error || d.msg || ('HTTP ' + r.status));
    return d;
  }

  const fmtTime = (t) => t ? new Date(t * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';

  // ---------------------------------------------------------------- 概览
  async function loadOverview() {
    const d = await api('/api/admin/overview');
    const o = d.overview;
    $('#statCards').innerHTML = [
      ['用户总数', o.users, '人'],
      ['7 日活跃', o.active7, '人'],
      ['付费用户', o.paying, '人'],
      ['MRR', (o.mrr_cents / 100).toFixed(0), '元/月'],
      ['任务总数', o.jobs, `失败 ${o.jobs_failed}`],
      ['GPU 消耗', o.gpu_minutes.toFixed(1), '分钟'],
    ].map(([k, v, s]) => `<div class="card"><div class="k">${k}</div>
      <div class="v">${esc(v)} <small>${esc(s)}</small></div></div>`).join('');
  }

  // ---------------------------------------------------------------- 用户
  async function loadUsers() {
    const q = $('#userQ').value.trim();
    const d = await api('/api/admin/users' + (q ? ('?q=' + encodeURIComponent(q)) : ''));
    const rows = d.users || [];
    $('#userHint').textContent = `共 ${rows.length} 个账号（最多显示 200）`;
    $('#userTable').innerHTML = `<thead><tr>
        <th>邮箱</th><th>角色</th><th>套餐</th><th>状态</th>
        <th>Demucs 剩余</th><th>最近登录</th><th>操作</th></tr></thead><tbody>` +
      rows.map((u) => {
        const plan = u.plan || 'free';
        return `<tr data-id="${esc(u.id)}">
          <td>${esc(u.email)}<div class="hint" style="margin:0">${esc(u.id)}</div></td>
          <td>${esc(u.role)}</td>
          <td><span class="pill ${esc(plan)}">${esc(plan)}</span></td>
          <td>${u.status === 'active' ? '<span class="pill ok">正常</span>'
            : '<span class="pill bad">' + esc(u.status) + '</span>'}</td>
          <td>${Number(u.demucs_left || 0).toFixed(0)} 分钟</td>
          <td>${fmtTime(u.last_login_at)}</td>
          <td>
            <button class="btn" data-act="pro" data-plan="pro">给 Pro</button>
            <button class="btn" data-act="pro" data-plan="studio">给 Studio</button>
            <button class="btn" data-act="quota">+30 分钟</button>
            <button class="btn" data-act="free">降级</button>
            <button class="btn ghost" data-act="sessions">踢下线</button>
            <button class="btn danger" data-act="ban">${u.status === 'active' ? '封禁' : '解封'}</button>
          </td></tr>`;
      }).join('') + '</tbody>';
    $$('#userTable button').forEach((b) => b.addEventListener('click', onUserAction));
  }

  async function onUserAction(ev) {
    const btn = ev.currentTarget, tr = btn.closest('tr'), uid = tr.dataset.id;
    const act = btn.dataset.act;
    const body = {};
    if (act === 'pro') body.plan = btn.dataset.plan;
    if (act === 'free') body.plan = 'free';
    if (act === 'quota') body.quotaAdd = { kind: 'demucs_min', qty: 30 };
    if (act === 'sessions') body.resetSessions = true;
    if (act === 'ban') body.ban = tr.querySelector('.pill.bad') ? false : true;
    if (act === 'ban') body.ban = !tr.querySelector('.pill.bad');
    btn.disabled = true;
    try {
      await api('/api/admin/users/' + encodeURIComponent(uid), { method: 'PATCH', body: JSON.stringify(body) });
      toast('已生效：' + act);
      await loadUsers();
    } catch (e) { toast('失败：' + e.message); btn.disabled = false; }
  }

  // ---------------------------------------------------------------- 任务
  async function loadJobs() {
    const d = await api('/api/admin/jobs');
    $('#jobTable').innerHTML = `<thead><tr><th>任务</th><th>类型</th><th>状态</th>
      <th>进度</th><th>阶段</th><th>用户</th><th>排队</th><th>操作</th></tr></thead><tbody>` +
      (d.jobs || []).map((j) => `<tr data-id="${esc(j.id)}">
        <td class="mono">${esc(j.id)}</td><td>${esc(j.kind)}</td>
        <td><span class="pill ${j.status === 'done' ? 'ok' : j.status === 'failed' ? 'bad' : 'run'}">${esc(j.status)}</span></td>
        <td>${Math.round((j.progress || 0) * 100)}%</td><td>${esc(j.stage || '')}</td>
        <td class="mono">${esc((j.user_id || '').slice(0, 12))}</td><td>${fmtTime(j.queued_at)}</td>
        <td>${['queued', 'running'].includes(j.status)
          ? '<button class="btn danger" data-act="cancel">取消</button>' : '—'}</td></tr>`).join('') +
      '</tbody>';
    $$('#jobTable button[data-act="cancel"]').forEach((b) => b.addEventListener('click', async () => {
      const jid = b.closest('tr').dataset.id;
      try { await api('/api/admin/jobs/' + jid + '/cancel', { method: 'POST', body: '{}' }); toast('已取消'); loadJobs(); }
      catch (e) { toast('失败：' + e.message); }
    }));
  }

  // ---------------------------------------------------------------- 兑换码
  async function loadCodes() {
    const d = await api('/api/admin/redeem-codes');
    $('#codeTable').innerHTML = `<thead><tr><th>码</th><th>套餐</th><th>天数</th>
      <th>已用/上限</th><th>过期</th><th>批次</th></tr></thead><tbody>` +
      (d.codes || []).map((c) => `<tr><td class="mono">${esc(c.code)}</td>
        <td><span class="pill ${esc(c.plan)}">${esc(c.plan)}</span></td><td>${c.days}</td>
        <td>${c.used}/${c.max_uses}</td><td>${c.expires_at ? fmtTime(c.expires_at) : '长期'}</td>
        <td class="mono">${esc(c.batch || '')}</td></tr>`).join('') + '</tbody>';
  }

  $('#codeGen').addEventListener('click', async () => {
    const body = {
      plan: $('#codePlan').value, days: Number($('#codeDays').value) || 30,
      count: Number($('#codeCount').value) || 1, maxUses: Number($('#codeUses').value) || 1,
      expiresDays: Number($('#codeExp').value) || 0,
    };
    try {
      const d = await api('/api/admin/redeem-codes', { method: 'POST', body: JSON.stringify(body) });
      $('#codeOut').textContent = d.codes.map((c) => c.code).join('\n');
      toast('已生成 ' + d.codes.length + ' 个码，可直接复制');
      loadCodes();
    } catch (e) { toast('失败：' + e.message); }
  });

  // ---------------------------------------------------------------- 开关
  async function loadFlags() {
    const d = await api('/api/admin/flags');
    $('#flagTable').innerHTML = `<thead><tr><th>功能</th><th>状态</th><th>作用域</th><th>操作</th></tr></thead><tbody>` +
      (d.flags || []).map((f) => `<tr data-key="${esc(f.key)}"><td class="mono">${esc(f.key)}</td>
        <td>${f.enabled ? '<span class="pill ok">开</span>' : '<span class="pill bad">关</span>'}</td>
        <td>${esc(f.scope || 'all')}</td>
        <td><button class="btn" data-act="toggle">${f.enabled ? '关掉' : '打开'}</button></td></tr>`).join('') +
      '</tbody>';
    $$('#flagTable button').forEach((b) => b.addEventListener('click', async () => {
      const tr = b.closest('tr'), key = tr.dataset.key;
      const on = !tr.querySelector('.pill.ok');
      try {
        await api('/api/admin/flags/' + encodeURIComponent(key), {
          method: 'PATCH', body: JSON.stringify({ enabled: on }),
        });
        toast('已' + (on ? '打开' : '关掉') + ' ' + key);
        loadFlags();
      } catch (e) { toast('失败：' + e.message); }
    }));
  }

  // ---------------------------------------------------------------- 审计
  async function loadAudit() {
    const d = await api('/api/admin/audit');
    $('#auditTable').innerHTML = `<thead><tr><th>时间</th><th>操作</th><th>操作者</th>
      <th>对象</th><th>详情</th><th>IP</th></tr></thead><tbody>` +
      (d.logs || []).map((l) => `<tr><td>${fmtTime(l.created_at)}</td>
        <td class="mono">${esc(l.action)}</td>
        <td class="mono">${esc((l.actor_id || 'system').slice(0, 14))}</td>
        <td class="mono">${esc((l.target || '').slice(0, 20))}</td>
        <td class="mono">${esc((l.meta || '').slice(0, 90))}</td><td class="mono">${esc(l.ip || '')}</td></tr>`).join('') +
      '</tbody>';
  }

  // ---------------------------------------------------------------- 切换
  const loaders = { overview: loadOverview, users: loadUsers, jobs: loadJobs,
                    codes: loadCodes, flags: loadFlags, audit: loadAudit };
  function show(tab) {
    $$('.tabs button').forEach((b) => b.classList.toggle('on', b.dataset.tab === tab));
    $$('.pane').forEach((p) => p.classList.toggle('on', p.id === 'tab-' + tab));
    (loaders[tab] || (() => {}))().catch((e) => toast('加载失败：' + e.message));
  }
  $$('.tabs button').forEach((b) => b.addEventListener('click', () => show(b.dataset.tab)));
  $('#userSearch').addEventListener('click', loadUsers);
  $('#userQ').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadUsers(); });
  $('#jobReload').addEventListener('click', loadJobs);
  $('#auditReload').addEventListener('click', loadAudit);

  (async () => {
    try {
      const r = await fetch('/api/me');
      const d = await r.json();
      if (d.ok && d.email) $('#who').textContent = d.email + ' · ' + d.role;
      else location.href = '/login';
    } catch (e) { location.href = '/login'; }
  })();

  show('overview');
  setInterval(() => { if ($('#tab-overview').classList.contains('on')) loadOverview().catch(() => {}); }, 30000);
})();
