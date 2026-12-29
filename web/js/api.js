export async function req(url, opts) {
  let res;
  try {
    res = await fetch(url, opts);
  } catch (e) {
    // 服务没在跑 / 端口被占 / 中途被关：浏览器只会抛 "Failed to fetch"，对用户没有信息量
    throw new Error('连不上服务（不是工程坏了）：确认服务还在跑；云版请确认域名可访问后刷新页面');
  }
  if (res.status === 401) {
    // 会话过期/没登录：云版直接去登录页；社区版本机不会被拦
    location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
    throw new Error('请先登录（正在跳转登录页）');
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    throw new Error(`服务无响应 (${res.status})`);
  }
  if (res.status === 402 || data.code === 'upgrade_required'
      || data.code === 'license_required' || data.code === 'quota_exceeded') {
    // 付费墙/额度：交给统一升级卡，不抛普通错误
    if (window.SLUpgrade) window.SLUpgrade.show(data);
    const e = new Error(data.error || data.msg || '需要升级套餐');
    e.upgrade = data;
    throw e;
  }
  if (!res.ok || data.ok === false) throw new Error(data.error || `请求失败 ${res.status}`);
  return data;
}

const json = (obj) => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(obj),
});

export const api = {
  state: () => req('/api/state').then((d) => d.state),
  caps: () => req('/api/caps'),
  me: () => req('/api/me'),
  upgradePlans: () => req('/api/billing/plans'),
  redeem: (code) => req('/api/redeem', json({ code })),
  license: (code) => req('/api/license', json({ code })),
  logout: () => req('/auth/logout', { method: 'POST' }),
  submitJob: (payload) => req('/api/jobs', json(payload)),
  getJob: (id) => req('/api/jobs/' + encodeURIComponent(id)),
  listJobs: () => req('/api/jobs'),
  cancelJob: (id) => req('/api/jobs/' + encodeURIComponent(id) + '/cancel', { method: 'POST' }),
  upload: (name, blob) =>
    req('/api/tracks?name=' + encodeURIComponent(name), {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: blob,
    }),
  patchTrack: (id, patch) =>
    req('/api/tracks/' + id, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  deleteTrack: (id) => req('/api/tracks/' + id, { method: 'DELETE' }),
  patchProject: (patch) =>
    req('/api/project', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  separate: (payload) => req('/api/separate', json(payload)),
  arrange: (payload) => req('/api/arrange', json(payload)),
  songAnalysis: (payload) => req('/api/song_analysis', json(payload)),
  autoscore: (payload) => req('/api/autoscore', json(payload)),
  melody: (payload) => req('/api/melody', json(payload)),
  analyze: (trackId) => req('/api/analyze?trackId=' + encodeURIComponent(trackId)),
  tune: (payload) => req('/api/tune', json(payload)),
  harmony: (payload) => req('/api/harmony', json(payload)),
  exportMix: (payload) => req('/api/export', json(payload)),
  exportStems: (payload) => req('/api/export_stems', json(payload)),
  releaseCheck: (payload) => req('/api/release_check', json(payload)),
  preview: (payload) => req('/api/preview', json(payload)),
  fadeFile: (payload) => req('/api/fade_file', json(payload)),
  fadeFolder: (payload) => req('/api/fade_folder', json(payload)),
  job: (id) => req('/api/job?id=' + encodeURIComponent(id)),
  openFolder: (path, external) => req('/api/open', json({ path, external: !!external })),
  reset: () => req('/api/reset', { method: 'POST' }),
  samples: () => req('/api/samples'),
  ace: () => req('/api/ace'),
  aceConfig: (payload) => req('/api/ace/config', json(payload)),
  aceTest: (payload) => req('/api/ace/test', json(payload)),
  aceGenerate: (payload) => req('/api/ace/generate', json(payload)),
  aceStatus: (payload) => req('/api/ace/status', json(payload)),
  tagList: (params) => req('/api/tag/list?' + new URLSearchParams(params)),
  tagRead: (params) => req('/api/tag?' + new URLSearchParams(params)),
  tagWrite: (payload) => req('/api/tag', json(payload)),
  tagCoverUrl: (params) =>
    '/api/tag/cover?' + new URLSearchParams({ ...params, t: String(Date.now()) }),
};
