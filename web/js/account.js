/* 顶栏账号区：套餐徽标、GPU 额度、菜单（本地社区版 / 云版共用一套） */
import { api } from '/js/api.js';

const $ = (s) => document.querySelector(s);
let me = null;

function planName(p) {
  return { free: '免费版', pro: 'Pro', studio: 'Studio', community: '社区版' }[p] || p;
}

function paint(data) {
  me = data;
  const badge = $('#slPlanBadge');
  const quota = $('#slQuota');
  const who = $('#slAcctWho');
  const btn = $('#slAcctBtn .lbl');
  if (data.mode === 'local') {
    const c = data.community || {};
    if (badge) {
      badge.textContent = c.licensed ? '已授权' : '社区版';
      badge.title = c.licensed ? '已用授权码解锁' : '个人非商业使用；>50 首需授权码';
    }
    if (quota) {
      quota.hidden = false;
      quota.textContent = `免费额度 ${c.used}/${c.limit} 首`;
      quota.className = 'badge' + (c.left <= 0 ? ' empty' : c.left <= 10 ? ' low' : '');
      quota.title = '社区版按「首」计：乐谱导出 / 音符编辑 / Demucs / 高规格导出，每条新轨只算一次';
    }
    if (who) who.textContent = '社区版本机运行 · 无账号';
    if (btn) btn.textContent = c.licensed ? planName(c.plan) : '解锁';
    const logout = $('#slAcctLogout'); if (logout) logout.hidden = true;
    const admin = $('#slAcctAdmin'); if (admin) admin.hidden = true;
  } else {
    if (badge) { badge.textContent = planName(data.plan); badge.title = '当前套餐：' + planName(data.plan); }
    if (quota && data.quota) {
      const total = data.quota.demucs_total || 0;
      quota.hidden = total <= 0;
      if (total > 0) {
        const left = Math.round(data.quota.demucs_left);
        quota.textContent = `GPU 额度 ${left}/${total} 分钟`;
        quota.className = 'badge' + (left <= 0 ? ' empty' : left <= 10 ? ' low' : '');
      }
    }
    if (who) who.textContent = (data.email || '') + ' · ' + planName(data.plan);
    if (btn) btn.textContent = (data.name || data.email || '账号').slice(0, 8);
    const logout = $('#slAcctLogout'); if (logout) logout.hidden = false;
    const admin = $('#slAcctAdmin');
    if (admin) admin.hidden = !['owner', 'admin', 'support'].includes(data.role);
  }
}

async function refresh() {
  try {
    const d = await api.me();
    paint(d);
  } catch (e) {
    // 拿不到 /api/me：社区版本机也算失败时不要打扰用户
  }
}

function init() {
  const btn = $('#slAcctBtn'), menu = $('#slAcctMenu');
  if (!btn || !menu) return;
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    menu.hidden = !menu.hidden;
  });
  document.addEventListener('click', () => { menu.hidden = true; });
  menu.addEventListener('click', (e) => e.stopPropagation());

  const redeem = $('#slAcctRedeem');
  if (redeem) redeem.addEventListener('click', () => {
    menu.hidden = true;
    if (window.SLUpgrade) window.SLUpgrade.show({ error: '输入兑换码或社区版授权码' });
  });
  const logout = $('#slAcctLogout');
  if (logout) logout.addEventListener('click', async () => {
    try { await api.logout(); } catch (e) {}
    location.href = '/login';
  });
  refresh();
  // 任务/导出之后额度会变，30 秒轻量刷新一次
  setInterval(refresh, 30000);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
else init();
