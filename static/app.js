'use strict';

/* ============================================================
   YOLO 多人协作标注站
   账号 / 公共资源池 / 个人未标注池 / 已标定池
   ============================================================ */

const $ = s => document.querySelector(s);
const COLORS = ['#ff4d4f', '#1677ff', '#52c41a', '#fa8c16', '#eb2f96', '#13c2c2', '#722ed1', '#a0d911', '#fadb14', '#fa541c'];
const REMOTE_POLL_MS = 5000;

const S = {
  user: null,
  csrf: '',
  classes: [],
  images: [],
  stats: { pool: 0, my_unlabeled: 0, my_labeled: 0, my_trashed: 0 },
  filter: 'all',
  curId: null,
  boxes: [],
  sel: -1,
  version: 0,
  curStatus: 'unlabeled',
  activeClass: 0,
  dirty: false,
  drag: null,
  loadToken: 0,
  saveTimer: null,
  savingPromise: null,
  lastTabAt: 0,
  pendingSwitch: false,
  claiming: false,
  deleting: false,
  polling: false,
  view: 'workbench',
  authMode: 'login',
  admin: null,
  adminImageFilter: 'all',
  adminImagePage: 1,
  adminImagePageSize: 50,
  adminRequestSeq: 0,
  adminTrash: [],
  trashRequestSeq: 0,
  uploading: false,
  clearingPool: false,
  clearingTrash: false,
  trashPreviewId: null,
  trashPreviewRequest: 0,
  monitorStatus: null,
  monitorStatusAt: 0,
  monitorStatusSeq: 0,
  monitorStatusLoading: false,
  monitorStatusError: '',
  monitorHistory: null,
  monitorHistoryRange: '',
  monitorHistorySeq: 0,
  monitorHistoryLoading: false,
  monitorHistoryError: '',
  monitorLastHistoryAt: 0,
  monitorRange: '24h',
  monitorPolling: false,
  releaseJob: null,
  releaseConfig: null,
  releasePolling: false,
  releaseSubmitting: false,
  releaseRequestSeq: 0,
  releaseNoticeJob: '',
  releaseDownloadStarted: '',
  remote: null,
  remoteSeq: 0,
  remotePolling: false,
  remotePairCode: '',
  remoteJobId: '',
  remoteJobDetail: null,
  remoteJobSeq: 0,
  remoteSubmitting: false,
  remoteJobSubmitting: false
};

let IMG = new Image();
let imgReady = false;
let toastTimer = null;

const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const GH_PROXY_BASE = 'https://gh.dpik.top/';

/* 把 GitHub Release 的资产地址转换为 gh.dpik.top 代理直链。
   该代理的用法是 https://gh.dpik.top/<完整的 GitHub 文件链接>。 */
function ghProxyReleaseDownloadUrl(repo, tag, asset) {
  const r = String(repo || '').trim();
  const t = String(tag || '').trim();
  const a = String(asset || '').trim();
  const safeRepo = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(r);
  const safeTag = /^(?!\.{1,2}$)[A-Za-z0-9_.-]+$/.test(t);
  const safeAsset = /^(?!\.{1,2}$)[A-Za-z0-9_.-]+$/.test(a);
  if (!safeRepo || !safeTag || !safeAsset) return '';
  return GH_PROXY_BASE + 'https://github.com/' + r + '/releases/download/' +
    encodeURIComponent(t) + '/' + encodeURIComponent(a);
}

/* ---------- toast ---------- */
function toast(msg, ms) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), ms || 2600);
}

/* ---------- API ---------- */
async function request(url, { method = 'GET', body = undefined } = {}) {
  const headers = {};
  const opts = { method, headers, credentials: 'same-origin' };
  if (!['GET', 'HEAD'].includes(method)) headers['X-CSRF-Token'] = S.csrf;
  if (body instanceof FormData) {
    opts.body = body;
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(url, opts);
  } catch (err) {
    return { ok: false, status: 0, data: { error: '网络连接失败，请检查网络后重试' } };
  }
  let data = null;
  const text = await resp.text();
  if (text) {
    try { data = JSON.parse(text); } catch (err) { data = null; }
  }
  if (data === null) data = { error: resp.ok ? '' : '请求失败（' + resp.status + '）' };
  if (resp.status === 401 && S.user && !url.endsWith('api/login') && !url.endsWith('api/register')) {
    handleSessionExpired();
  }
  return { ok: resp.ok, status: resp.status, data };
}

/* ---------- auth ---------- */
function setAuthMode(mode) {
  S.authMode = mode === 'register' ? 'register' : 'login';
  const reg = S.authMode === 'register';
  $('#loginTab').classList.toggle('active', !reg);
  $('#registerTab').classList.toggle('active', reg);
  $('#confirmWrap').classList.toggle('hidden', !reg);
  $('#authConfirm').required = reg;
  $('#authSubmit').textContent = reg ? '注册并登录' : '登录';
  $('#authPassword').setAttribute('autocomplete', reg ? 'new-password' : 'current-password');
  $('#authError').classList.add('hidden');
}

function showAuth(mode) {
  clearTimeout(toastTimer);
  $('#toast').classList.remove('show');
  $('#appView').classList.add('hidden');
  $('#authView').classList.remove('hidden');
  $('#authPassword').value = '';
  $('#authConfirm').value = '';
  $('#authError').classList.add('hidden');
  setAuthMode(mode || 'login');
  setTimeout(() => { try { $('#authUsername').focus(); } catch (err) {} }, 30);
}

async function handleAuthSubmit(ev) {
  ev.preventDefault();
  const reg = S.authMode === 'register';
  const username = $('#authUsername').value.trim();
  const password = $('#authPassword').value;
  const confirm = $('#authConfirm').value;
  const errEl = $('#authError');
  const showErr = msg => { errEl.textContent = msg; errEl.classList.remove('hidden'); };
  if (!username) return showErr('请输入用户名');
  if (password.length < 6) return showErr('密码长度需为 6–128 位');
  if (reg && password !== confirm) return showErr('两次输入的密码不一致');
  const btn = $('#authSubmit');
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = reg ? '正在注册…' : '正在登录…';
  const res = await request(reg ? 'api/register' : 'api/login', { method: 'POST', body: { username, password } });
  btn.disabled = false;
  btn.textContent = oldText;
  if (!res.ok) return showErr(res.data.error || '操作失败，请重试');
  S.csrf = res.data.csrf;
  S.user = res.data.user;
  $('#authPassword').value = '';
  $('#authConfirm').value = '';
  await enterApp();
}

function resetSessionState() {
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  S.loadToken++;
  S.user = null;
  S.csrf = '';
  S.images = [];
  S.curId = null;
  S.boxes = [];
  S.sel = -1;
  S.dirty = false;
  S.savingPromise = null;
  S.drag = null;
  S.pendingSwitch = false;
  S.claiming = false;
  S.admin = null;
  S.adminImageFilter = 'all';
  S.adminImagePage = 1;
  S.adminImagePageSize = 50;
  S.adminRequestSeq++;
  S.adminTrash = [];
  S.trashRequestSeq++;
  S.uploading = false;
  S.releaseJob = null;
  S.releaseConfig = null;
  S.releasePolling = false;
  S.releaseSubmitting = false;
  S.releaseRequestSeq++;
  S.releaseNoticeJob = '';
  S.clearingPool = false;
  S.clearingTrash = false;
  S.trashPreviewId = null;
  S.trashPreviewRequest++;
  S.trashPreviewTrigger = null;
  S.monitorStatus = null;
  S.monitorStatusAt = 0;
  S.monitorStatusSeq++;
  S.monitorStatusLoading = false;
  S.monitorStatusError = '';
  S.monitorHistory = null;
  S.monitorHistoryRange = '';
  S.monitorHistorySeq++;
  S.monitorHistoryLoading = false;
  S.monitorHistoryError = '';
  S.monitorLastHistoryAt = 0;
  S.monitorRange = '24h';
  S.monitorPolling = false;
  S.remote = null;
  S.remoteSeq++;
  S.remotePolling = false;
  S.remotePairCode = '';
  S.remoteJobId = '';
  S.remoteJobDetail = null;
  S.remoteJobSeq++;
  S.remoteSubmitting = false;
  $('#trashPreviewModal').classList.add('hidden');
  document.body.classList.remove('modal-open');
  imgReady = false;
}

function handleSessionExpired() {
  resetSessionState();
  toast('登录已过期，请重新登录', 3200);
  showAuth('login');
}

async function logout() {
  if (!S.user) return;
  await flushSave();
  await request('api/logout', { method: 'POST' });
  resetSessionState();
  showAuth('login');
}

async function enterApp() {
  const isAdmin = S.user.role === 'admin';
  $('#userName').textContent = S.user.username;
  const chip = $('#userRole');
  chip.textContent = isAdmin ? '管理员' : '标注员';
  chip.className = 'role-chip' + (isAdmin ? ' admin' : '');
  $('#adminTab').classList.toggle('hidden', !isAdmin);
  $('#trashTab').classList.toggle('hidden', !isAdmin);
  $('#remoteTab').classList.toggle('hidden', !isAdmin);
  $('#authView').classList.add('hidden');
  $('#appView').classList.remove('hidden');
  S.curId = null;
  S.boxes = [];
  S.dirty = false;
  imgReady = false;
  S.view = 'workbench';
  await showView('workbench');
}

/* ---------- top navigation ---------- */
async function showView(view) {
  if ((view === 'admin' || view === 'trash' || view === 'remote') && (!S.user || S.user.role !== 'admin')) return;
  S.view = ['admin', 'trash', 'monitor', 'remote'].includes(view) ? view : 'workbench';
  $('#workbenchView').classList.toggle('hidden', S.view !== 'workbench');
  $('#adminView').classList.toggle('hidden', S.view !== 'admin');
  $('#trashView').classList.toggle('hidden', S.view !== 'trash');
  $('#monitorView').classList.toggle('hidden', S.view !== 'monitor');
  $('#remoteView').classList.toggle('hidden', S.view !== 'remote');
  $('#workbenchTab').classList.toggle('active', S.view === 'workbench');
  $('#adminTab').classList.toggle('active', S.view === 'admin');
  $('#trashTab').classList.toggle('active', S.view === 'trash');
  $('#monitorTab').classList.toggle('active', S.view === 'monitor');
  $('#remoteTab').classList.toggle('active', S.view === 'remote');
  if (S.view === 'admin') {
    await Promise.all([loadAdmin(), loadReleaseState()]);
  } else if (S.view === 'trash') {
    await Promise.all([loadAdmin(), loadTrash()]);
  } else if (S.view === 'monitor') {
    await refreshMonitor(false);
  } else if (S.view === 'remote') {
    await loadRemote(false);
  } else {
    await loadAnnotationState({ selectFirst: !S.curId });
  }
}

/* ---------- workbench state ---------- */
function updateStats(stats) {
  if (!stats) return;
  S.stats = { pool: stats.pool || 0, my_unlabeled: stats.my_unlabeled || 0, my_labeled: stats.my_labeled || 0, my_trashed: stats.my_trashed || 0 };
  $('#statPool').textContent = S.stats.pool;
  $('#statUnlabeled').textContent = S.stats.my_unlabeled;
  $('#statLabeled').textContent = S.stats.my_labeled;
}

function updateImageMeta(img) {
  if (!img) return;
  const idx = S.images.findIndex(x => x.id === img.id);
  if (idx >= 0) S.images[idx] = Object.assign({}, S.images[idx], img);
}

async function loadAnnotationState({ selectFirst = false } = {}) {
  const res = await request('api/state');
  if (!res.ok) {
    if (res.status !== 401) toast(res.data.error || '加载数据失败');
    return false;
  }
  const data = res.data;
  S.classes = data.classes || [];
  S.images = data.images || [];
  updateStats(data.stats);
  if (S.activeClass >= S.classes.length) S.activeClass = 0;
  renderClassBar();
  renderImageList();
  if (S.curId && !S.images.some(x => x.id === S.curId)) clearCurrent();
  if (!S.curId && selectFirst && S.images.length) {
    await selectImage(S.images[0].id, { skipFlush: true });
  } else {
    updateEditorHeader();
    renderBoxList();
    render();
  }
  return true;
}

/* ---------- classes ---------- */
function renderClassBar() {
  if (S.activeClass >= S.classes.length) S.activeClass = 0;
  const bar = $('#classBar');
  bar.innerHTML = '';
  S.classes.forEach((name, i) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'cls-btn' + (i === S.activeClass ? ' active' : '');
    b.innerHTML = '<i style="background:' + COLORS[i % COLORS.length] + '"></i><span class="num">' + (i + 1) + '</span><span>' + esc(name) + '</span>';
    b.onclick = () => { S.activeClass = i; renderClassBar(); };
    bar.appendChild(b);
  });
  if (!S.classes.length) bar.innerHTML = '<div class="box-empty">请管理员先配置标注类别</div>';
}

/* ---------- image list ---------- */
function effectiveBoxCount(im) {
  if (im.id === S.curId && S.dirty) return S.boxes.length;
  return im.box_count || 0;
}

function effectiveLabeled(im) {
  if (im.id === S.curId && S.dirty) return S.boxes.length > 0;
  return !!im.labeled;
}

function renderImageList() {
  const list = $('#imgList');
  list.innerHTML = '';
  const arr = S.images.filter(im => {
    if (S.filter === 'all') return true;
    return S.filter === 'labeled' ? effectiveLabeled(im) : !effectiveLabeled(im);
  });
  for (const im of arr) {
    const n = effectiveBoxCount(im);
    const labeled = effectiveLabeled(im);
    const el = document.createElement('div');
    el.className = 'img-item' + (im.id === S.curId ? ' active' : '');
    el.innerHTML = '<img src="image/' + encodeURIComponent(im.name) + '" loading="lazy" alt="">' +
      '<div class="meta"><div class="nm" title="' + esc(im.name) + '">' + esc(im.name) + '</div>' +
      '<div class="st ' + (labeled ? 'ok' : 'bad') + '">' + (labeled ? '已标定 · ' + n + ' 框' : '未标注') + '</div></div>';
    el.onclick = () => { selectImage(im.id); };
    list.appendChild(el);
  }
  if (!arr.length) {
    const msg = S.images.length
      ? '当前筛选条件下没有图片'
      : '你的图片池还是空的。<br>点击上方「随机获取」领取照片。';
    list.innerHTML = '<div class="empty-list">' + msg + '</div>';
  }
  $('#listTotal').textContent = S.images.length ? '共 ' + S.images.length + ' 张' : '';
}

/* ---------- editor header ---------- */
function updateEditorHeader() {
  const im = S.images.find(x => x.id === S.curId);
  const nameEl = $('#curName');
  const badge = $('#curStatus');
  if (!im) {
    nameEl.textContent = '尚未选择图片';
    badge.classList.add('hidden');
    return;
  }
  nameEl.textContent = im.name;
  nameEl.title = im.name;
  const n = S.boxes.length;
  badge.classList.remove('hidden');
  badge.className = 'st ' + (n > 0 ? 'ok' : 'bad');
  badge.textContent = n > 0 ? '已标定 · ' + n + ' 框' : '未标注';
}

function setSaveState(text, cls) {
  const el = $('#saveState');
  el.textContent = text;
  el.className = 'save-state' + (cls ? ' ' + cls : '');
}

/* ---------- canvas ---------- */
const canvas = $('#canvas');
const ctx = canvas.getContext('2d');

function layoutCanvas() {
  const wrap = $('#canvasWrap');
  const maxW = Math.max(200, wrap.clientWidth - 20);
  const maxH = Math.max(220, wrap.clientHeight - 20);
  const nw = IMG.naturalWidth || 640, nh = IMG.naturalHeight || 480;
  const scale = Math.min(maxW / nw, maxH / nh);
  canvas.width = Math.max(50, Math.round(nw * scale));
  canvas.height = Math.max(50, Math.round(nh * scale));
}

function render() {
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const hint = $('#emptyHint');
  if (!S.curId || !imgReady) {
    hint.style.display = 'flex';
    const strong = hint.querySelector('strong');
    const span = hint.querySelector('span');
    if (S.curId) {
      strong.textContent = '图片加载中…';
      span.textContent = '正在读取照片，请稍候';
    } else {
      strong.textContent = '还没有可标注的图片';
      span.textContent = '点击上方「随机获取」从公共资源池领取照片';
    }
    return;
  }
  hint.style.display = 'none';
  ctx.drawImage(IMG, 0, 0, W, H);

  for (let i = 0; i < S.boxes.length; i++) {
    const b = S.boxes[i];
    const x = (b.cx - b.w / 2) * W, y = (b.cy - b.h / 2) * H, w = b.w * W, h = b.h * H;
    const col = COLORS[b.cls % COLORS.length];
    ctx.lineWidth = i === S.sel ? 3 : 2;
    ctx.strokeStyle = col;
    ctx.strokeRect(x, y, w, h);
    const name = S.classes[b.cls] !== undefined ? S.classes[b.cls] : 'class ' + b.cls;
    ctx.font = '13px sans-serif';
    const tw = ctx.measureText(name).width + 8;
    ctx.fillStyle = col;
    ctx.fillRect(x, Math.max(0, y - 18), tw, 18);
    ctx.fillStyle = '#fff';
    ctx.fillText(name, x + 4, Math.max(13, y - 5));
    if (i === S.sel) {
      ctx.fillStyle = '#fff';
      ctx.strokeStyle = col;
      ctx.lineWidth = 2;
      ctx.fillRect(x + w - 7, y + h - 7, 14, 14);
      ctx.strokeRect(x + w - 7, y + h - 7, 14, 14);
    }
  }
  if (S.drag && S.drag.mode === 'new') {
    const d = S.drag;
    ctx.strokeStyle = '#fff';
    ctx.lineWidth = 2;
    ctx.setLineDash([5, 4]);
    ctx.strokeRect(Math.min(d.x0, d.x1), Math.min(d.y0, d.y1), Math.abs(d.x1 - d.x0), Math.abs(d.y1 - d.y0));
    ctx.setLineDash([]);
  }
}

function ptr(e) {
  const r = canvas.getBoundingClientRect();
  return {
    x: (e.clientX - r.left) * canvas.width / r.width,
    y: (e.clientY - r.top) * canvas.height / r.height
  };
}

function hitBox(x, y) {
  const W = canvas.width, H = canvas.height;
  for (let i = S.boxes.length - 1; i >= 0; i--) {
    const b = S.boxes[i];
    const x1 = (b.cx - b.w / 2) * W, y1 = (b.cy - b.h / 2) * H;
    const x2 = (b.cx + b.w / 2) * W, y2 = (b.cy + b.h / 2) * H;
    if (x >= x1 && x <= x2 && y >= y1 && y <= y2) return i;
  }
  return -1;
}

canvas.addEventListener('pointerdown', e => {
  if (S.view !== 'workbench' || !S.curId || !imgReady || S.pendingSwitch || e.button !== 0) return;
  canvas.setPointerCapture(e.pointerId);
  const p = ptr(e), W = canvas.width, H = canvas.height;
  if (S.sel >= 0 && S.sel < S.boxes.length) {
    const b = S.boxes[S.sel];
    const hx = (b.cx + b.w / 2) * W, hy = (b.cy + b.h / 2) * H;
    if (Math.abs(p.x - hx) < 11 && Math.abs(p.y - hy) < 11) {
      S.drag = { mode: 'resize', i: S.sel, b: Object.assign({}, b) };
      return;
    }
  }
  const i = hitBox(p.x, p.y);
  if (i >= 0) {
    S.sel = i;
    S.drag = { mode: 'move', i, ox: p.x, oy: p.y, b: Object.assign({}, S.boxes[i]) };
    renderBoxList();
    render();
    return;
  }
  S.sel = -1;
  S.drag = { mode: 'new', x0: p.x, y0: p.y, x1: p.x, y1: p.y };
  renderBoxList();
  render();
});

canvas.addEventListener('pointermove', e => {
  if (!S.drag) return;
  const p = ptr(e), W = canvas.width, H = canvas.height, d = S.drag;
  if (d.mode === 'new') {
    d.x1 = p.x; d.y1 = p.y;
    render();
    return;
  }
  if (d.mode === 'move') {
    const dx = (p.x - d.ox) / W, dy = (p.y - d.oy) / H;
    let left = d.b.cx - d.b.w / 2 + dx, top = d.b.cy - d.b.h / 2 + dy;
    left = clamp(left, 0, 1 - d.b.w);
    top = clamp(top, 0, 1 - d.b.h);
    S.boxes[d.i] = { cls: d.b.cls, cx: left + d.b.w / 2, cy: top + d.b.h / 2, w: d.b.w, h: d.b.h };
    render();
    return;
  }
  if (d.mode === 'resize') {
    const left = d.b.cx - d.b.w / 2, top = d.b.cy - d.b.h / 2;
    const right = clamp(p.x / W, left + 0.005, 1), bottom = clamp(p.y / H, top + 0.005, 1);
    S.boxes[d.i] = { cls: d.b.cls, cx: (left + right) / 2, cy: (top + bottom) / 2, w: right - left, h: bottom - top };
    render();
  }
});

canvas.addEventListener('pointerup', () => {
  if (!S.drag) return;
  const d = S.drag;
  S.drag = null;
  if (d.mode === 'new') {
    const W = canvas.width, H = canvas.height;
    const x1 = Math.min(d.x0, d.x1), x2 = Math.max(d.x0, d.x1), y1 = Math.min(d.y0, d.y1), y2 = Math.max(d.y0, d.y1);
    if (x2 - x1 >= 6 && y2 - y1 >= 6) {
      S.boxes.push({
        cls: S.activeClass,
        cx: (x1 + x2) / 2 / W,
        cy: (y1 + y2) / 2 / H,
        w: (x2 - x1) / W,
        h: (y2 - y1) / H
      });
      S.sel = S.boxes.length - 1;
      markDirty();
      renderBoxList();
    }
  } else {
    markDirty();
  }
  render();
});

canvas.addEventListener('pointercancel', () => {
  if (S.drag && S.drag.mode !== 'new') markDirty();
  S.drag = null;
  render();
});

/* ---------- box list ---------- */
function renderBoxList() {
  const list = $('#boxList');
  list.innerHTML = '';
  $('#boxCount').textContent = S.curId ? '(' + S.boxes.length + ')' : '';
  if (!S.curId) return;
  S.boxes.forEach((b, i) => {
    const row = document.createElement('div');
    row.className = 'box-row' + (i === S.sel ? ' sel' : '');
    const opts = S.classes.map((c, ci) => '<option value="' + ci + '"' + (ci === b.cls ? ' selected' : '') + '>' + ci + ' · ' + esc(c) + '</option>').join('');
    row.innerHTML = '<span class="dot" style="background:' + COLORS[b.cls % COLORS.length] + '"></span>' +
      '<select aria-label="框类别">' + opts + '</select>' +
      '<span class="dims">' + (b.w * 100).toFixed(1) + '×' + (b.h * 100).toFixed(1) + '%</span>' +
      '<button class="del" type="button" title="删除">✕</button>';
    row.querySelector('select').onchange = ev => {
      S.boxes[i].cls = parseInt(ev.target.value, 10);
      markDirty();
      render();
      renderBoxList();
    };
    row.querySelector('.del').onclick = ev => {
      ev.stopPropagation();
      S.boxes.splice(i, 1);
      if (S.sel === i) S.sel = -1;
      else if (S.sel > i) S.sel--;
      markDirty();
      render();
      renderBoxList();
    };
    row.onclick = ev => {
      if (ev.target.tagName === 'SELECT' || ev.target.tagName === 'BUTTON') return;
      S.sel = i;
      render();
      renderBoxList();
    };
    list.appendChild(row);
  });
  if (!S.boxes.length) {
    list.innerHTML = '<div class="box-empty">还没有框。在图片上拖拽即可画框；标记完成前框数为 0，会显示红色「未标注」。</div>';
  }
}

/* ---------- save loop ---------- */
function canonical(boxes) {
  return JSON.stringify(boxes.map(b => ({ cls: Number(b.cls), cx: Number(b.cx), cy: Number(b.cy), w: Number(b.w), h: Number(b.h) })));
}

function scheduleSave(delay) {
  clearTimeout(S.saveTimer);
  S.saveTimer = setTimeout(() => {
    S.saveTimer = null;
    performSave();
  }, delay === undefined ? 650 : delay);
}

function markDirty() {
  if (!S.curId) return;
  S.dirty = true;
  setSaveState('未保存…');
  updateEditorHeader();
  renderImageList();
  scheduleSave();
}

function performSave() {
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  if (S.savingPromise) return S.savingPromise;
  if (!S.curId || !S.dirty) return Promise.resolve(true);
  S.savingPromise = (async () => {
    let ok = true;
    try {
      while (S.dirty && S.curId) {
        const id = S.curId;
        const version = S.version;
        const sent = canonical(S.boxes);
        const boxes = JSON.parse(sent);
        setSaveState('保存中…');
        const res = await request('api/images/' + id + '/boxes', { method: 'POST', body: { boxes, version } });
        if (S.curId !== id) { ok = false; break; }
        if (res.status === 409) {
          const img = res.data.image;
          if (img) {
            S.boxes = img.boxes || [];
            S.version = img.version;
            S.curStatus = img.status;
            S.dirty = false;
            S.sel = -1;
            updateImageMeta(img);
            setSaveState('已载入最新版本');
            updateEditorHeader();
            renderBoxList();
            renderImageList();
            render();
            toast(res.data.error || '这张图片已在其他窗口被更新，已载入最新版本', 4500);
          }
          ok = false;
          break;
        }
        if (!res.ok) {
          if (res.status === 403 || res.status === 404) {
            S.dirty = false;
            setSaveState('图片归属已变化', 'error');
            toast('这张图片已不属于你的图片池，正在刷新…', 3500);
            loadAnnotationState({ selectFirst: true });
          } else {
            setSaveState('保存失败，将自动重试', 'error');
            toast(res.data.error || '保存失败，请检查网络', 3000);
            if (S.curId === id) {
              clearTimeout(S.saveTimer);
              S.saveTimer = setTimeout(() => { S.saveTimer = null; performSave(); }, 3000);
            }
          }
          ok = false;
          break;
        }
        const img = res.data.image;
        const stillSame = S.curId === id && canonical(S.boxes) === sent;
        const before = S.images.find(x => x.id === id);
        const wasLabeled = !!(before && before.labeled);
        updateImageMeta(img);
        if (wasLabeled !== !!img.labeled) {
          const delta = img.labeled ? 1 : -1;
          updateStats({
            pool: S.stats.pool,
            my_unlabeled: S.stats.my_unlabeled - delta,
            my_labeled: S.stats.my_labeled + delta
          });
        }
        if (stillSame) {
          S.boxes = img.boxes || [];
          S.version = img.version;
          S.curStatus = img.status;
          S.dirty = false;
          if (S.sel >= S.boxes.length) S.sel = -1;
          setSaveState('已保存 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false }), 'ok');
        } else {
          S.version = img.version;
          S.dirty = true;
        }
        updateEditorHeader();
        renderBoxList();
        renderImageList();
        render();
        ok = true;
        if (stillSame) break;
      }
    } finally {
      S.savingPromise = null;
      if (S.dirty && S.curId && !S.saveTimer) scheduleSave(90);
    }
    return ok;
  })();
  return S.savingPromise;
}

async function flushSave() {
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  if (S.savingPromise) {
    const ok = await S.savingPromise;
    if (!ok) return false;
  }
  if (!S.dirty) return true;
  return await performSave();
}

/* ---------- select / load image ---------- */
async function loadCurrentImage(id, name, token) {
  return new Promise(resolve => {
    const im = new Image();
    im.onload = () => {
      if (token !== S.loadToken || S.curId !== id) { resolve(); return; }
      IMG = im;
      imgReady = true;
      layoutCanvas();
      updateEditorHeader();
      render();
      resolve();
    };
    im.onerror = () => {
      if (token === S.loadToken && S.curId === id) {
        imgReady = false;
        setSaveState('图片加载失败', 'error');
        render();
      }
      resolve();
    };
    im.src = 'image/' + encodeURIComponent(name) + '?t=' + Date.now();
  });
}

async function selectImage(id, { skipFlush = false, force = false } = {}) {
  if (!S.user) return false;
  if (!id) { clearCurrent(); return true; }
  if (!force && S.curId === id) return true;
  if (!skipFlush) {
    const ok = await flushSave();
    if (!ok) return false;
  }
  const im = S.images.find(x => x.id === id);
  if (!im) return false;
  const token = ++S.loadToken;
  S.curId = id;
  S.sel = -1;
  S.dirty = false;
  S.drag = null;
  S.boxes = [];
  S.version = im.version || 0;
  S.curStatus = im.status;
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  imgReady = false;
  setSaveState('加载中…');
  updateEditorHeader();
  renderBoxList();
  renderImageList();
  render();
  const res = await request('api/images/' + id);
  if (token !== S.loadToken || S.curId !== id) return false;
  if (!res.ok) {
    setSaveState('加载失败', 'error');
    toast(res.data.error || '加载图片信息失败');
    if (res.status === 403 || res.status === 404) await loadAnnotationState({ selectFirst: true });
    return false;
  }
  const img = res.data.image;
  if (!img || img.owner_id !== S.user.id) {
    toast('这张图片已不在你的图片池中');
    await loadAnnotationState({ selectFirst: true });
    return false;
  }
  S.boxes = img.boxes || [];
  S.version = img.version;
  S.curStatus = img.status;
  S.sel = -1;
  if (img.status === 'trashed') {
    S.dirty = false;
    setSaveState('已移至回收池');
    updateEditorHeader();
    renderBoxList();
    render();
    if (S.view === 'workbench') {
      const st = await request('api/state');
      if (st.ok && token === S.loadToken && S.curId === id) {
        S.images = st.data.images || [];
        updateStats(st.data.stats);
        clearCurrent();
        renderImageList();
        if (S.images.length) await selectImage(S.images[0].id, { skipFlush: true });
      }
    }
    return;
  }
  S.dirty = false;
  updateImageMeta(img);
  updateEditorHeader();
  renderBoxList();
  renderImageList();
  render();
  await loadCurrentImage(id, img.name, token);
  if (token !== S.loadToken || S.curId !== id) return false;
  S.dirty = false;
  setSaveState('已加载', '');
  return true;
}

function clearCurrent() {
  S.loadToken++;
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  S.curId = null;
  S.boxes = [];
  S.sel = -1;
  S.dirty = false;
  S.version = 0;
  S.curStatus = '';
  S.drag = null;
  imgReady = false;
  updateEditorHeader();
  renderBoxList();
  renderImageList();
  render();
}

/* ---------- claim / release ---------- */
async function claimImages() {
  if (S.claiming || !S.user) return;
  const raw = $('#claimCount').value.trim();
  const count = Number(raw);
  if (!Number.isInteger(count) || count < 1 || count > 500) {
    toast('请输入 1–500 的整数');
    return;
  }
  S.claiming = true;
  const btn = $('#claimBtn');
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '领取中…';
  try {
    const ok = await flushSave();
    if (!ok) return;
    const res = await request('api/claim', { method: 'POST', body: { count } });
    if (!res.ok) { toast(res.data.error || '领取失败'); return; }
    const d = res.data;
    updateStats(d.stats);
    const incoming = d.images || [];
    for (let i = incoming.length - 1; i >= 0; i--) {
      const im = incoming[i];
      if (!S.images.some(x => x.id === im.id)) S.images.unshift(im);
    }
    renderImageList();
    if (!d.claimed) { toast('公共资源池暂时没有可领取的图片'); return; }
    toast(d.claimed < count ? ('资源池只剩 ' + d.claimed + ' 张，已全部领取') : ('成功领取 ' + d.claimed + ' 张图片，开始标注吧'), 2800);
    if (incoming.length) await selectImage(incoming[0].id, { skipFlush: true });
  } finally {
    S.claiming = false;
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

async function releaseCurrent() {
  if (!S.curId || !S.user) return;
  const id = S.curId;
  const im = S.images.find(x => x.id === id);
  if (!confirm('把「' + (im ? im.name : '当前图片') + '」放回公共资源池？\n未完成的标注会被清空，其他人之后可以领取这张图。')) return;
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  if (S.savingPromise) await S.savingPromise;
  if (S.curId !== id) return;
  clearTimeout(S.saveTimer);
  S.saveTimer = null;
  S.dirty = false;
  const res = await request('api/images/' + id + '/release', { method: 'POST' });
  if (!res.ok) {
    toast(res.data.error || '放回失败，请重试');
    if (res.status === 403 || res.status === 404) await loadAnnotationState({ selectFirst: true });
    return;
  }
  S.images = S.images.filter(x => x.id !== id);
  updateStats(res.data.stats);
  clearCurrent();
  toast('已放回公共资源池');
  if (S.images.length) {
    const first = S.images.find(x => x.status === 'unlabeled') || S.images[0];
    await selectImage(first.id, { skipFlush: true });
  }
}

async function moveCurrentToTrash() {
  if (!S.curId || !S.user || S.deleting || S.pendingSwitch) return;
  const id = S.curId;
  const im = S.images.find(x => x.id === id);
  if (!im || !confirm('将「' + im.name + '」移入回收池？\n原图、标注框和归属记录都会保留。管理员可在管理后台恢复到你的图片池；若已标定也会重新计入导出。')) return;
  S.deleting = true;
  const btn = $('#trashBtn');
  btn.disabled = true;
  try {
    const ok = await flushSave();
    if (!ok || S.curId !== id) return;
    S.dirty = false;
    clearTimeout(S.saveTimer);
    S.saveTimer = null;
    const res = await request('api/images/' + id + '/trash', { method: 'POST', body: { version: S.version } });
    if (res.status === 409) {
      toast(res.data.error || '图片状态已变化，请重试');
      await loadAnnotationState({ selectFirst: true });
      return;
    }
    if (!res.ok) { toast(res.data.error || '移入回收池失败，请重试'); return; }
    updateStats(res.data.stats);
    S.images = S.images.filter(x => x.id !== id);
    if (S.curId === id) clearCurrent();
    toast('已移入回收池，可由管理员恢复');
    if (S.images.length) {
      const first = S.images.find(x => x.status === 'unlabeled') || S.images[0];
      await selectImage(first.id, { skipFlush: true });
    }
  } finally {
    S.deleting = false;
    btn.disabled = false;
  }
}

/* ---------- Tab Tab ---------- */
function isEditableTarget(el) {
  if (!el) return false;
  return el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable;
}

async function advanceByTab() {
  if (S.pendingSwitch || !S.curId) return;
  S.pendingSwitch = true;
  try {
    const idx = S.images.findIndex(x => x.id === S.curId);
    const next = idx >= 0 && S.images.length > 1 ? S.images[(idx + 1) % S.images.length] : null;
    const ok = await flushSave();
    if (!ok) return;
    if (!next) {
      toast(S.images.length === 0 ? '没有可切换的图片' : '只有这一张图片，已为你保存');
      return;
    }
    const moved = await selectImage(next.id, { skipFlush: true });
    if (!moved) toast('切换失败，请重试');
  } finally {
    S.pendingSwitch = false;
  }
}

/* ---------- admin ---------- */
async function loadAdmin() {
  const seq = ++S.adminRequestSeq;
  const params = new URLSearchParams({
    page: String(S.adminImagePage),
    page_size: String(S.adminImagePageSize)
  });
  if (S.adminImageFilter !== 'all') params.set('status', S.adminImageFilter);
  const res = await request('api/admin/overview?' + params.toString());
  if (seq !== S.adminRequestSeq) return false;
  if (!res.ok) {
    if (res.status === 403) { toast('需要管理员权限'); return false; }
    if (res.status !== 401) toast(res.data.error || '加载管理数据失败');
    return false;
  }
  S.admin = res.data;
  S.adminImagePage = res.data.pagination.page;
  renderAdmin();
  return true;
}

function renderAdmin() {
  const d = S.admin;
  if (!d) return;
  $('#admPool').textContent = d.stats.pool;
  $('#admUnlabeled').textContent = d.stats.unlabeled;
  $('#admLabeled').textContent = d.stats.labeled;
  $('#admTrashed').textContent = d.stats.trashed;
  $('#admTotal').textContent = d.stats.total;
  $('#admAnnotators').textContent = d.stats.annotators;
  $('#admUsers').textContent = d.stats.users;
  const classInput = $('#classInput');
  if (document.activeElement !== classInput) classInput.value = (d.classes || []).join(', ');
  $('#dropHint').textContent = '单次最多 ' + (d.max_upload_files || 300) + ' 张 · 单批不超过 ' + d.max_upload_mb + ' MB · 超出自动分批，上传后全部进入公共资源池';
  const clearBtn = $('#clearPoolBtn');
  clearBtn.disabled = S.clearingPool || !d.stats.pool;
  clearBtn.title = d.stats.pool ? '永久删除资源池中尚未领取的照片' : '资源池目前没有待领取的照片';
  $('#trashNavCount').textContent = d.stats.trashed;
  renderClassStats(d);
  renderReleasePanel();
  renderUsersTable();
  renderAdminImages();
}

function renderClassStats(d) {
  const host = $('#classStats');
  const stats = Array.isArray(d.class_stats) ? d.class_stats : [];
  if (!stats.length) {
    host.innerHTML = '<span class="muted small">暂无类别统计</span>';
    return;
  }
  const labeled = Number(d.stats.labeled) || 0;
  host.innerHTML = stats.map(c => {
    const images = Number(c.image_count) || 0;
    const boxes = Number(c.box_count) || 0;
    const percent = labeled && images ? (images * 100 / labeled).toFixed(1) + '%' : '0%';
    const color = COLORS[(Number(c.class_index) || 0) % COLORS.length];
    return '<div class="class-stat" style="--class-color:' + color + '">' +
      '<div class="class-stat-name"><i></i><span title="' + esc(c.class_name) + '">' + esc(c.class_name) + '</span></div>' +
      '<div class="class-stat-value"><strong>' + images + '</strong><span>张有效标注图片</span></div>' +
      '<div class="class-stat-meta">' + boxes + ' 个框 · 占已标定 ' + percent + '</div>' +
      '</div>';
  }).join('');
}

function renderUsersTable() {
  const tbody = $('#usersTable');
  const users = (S.admin && S.admin.users) || [];
  if (!users.length) { tbody.innerHTML = '<tr class="empty-row"><td colspan="8">暂无账号</td></tr>'; return; }
  tbody.innerHTML = users.map(u => {
    const role = u.role === 'admin' ? '管理员' : '标注员';
    const status = '<span class="st ' + (u.is_active ? 'ok' : 'idle') + '">' + (u.is_active ? '启用' : '已停用') + '</span>';
    const isSelf = u.id === S.user.id;
    const toggleLabel = u.is_active ? '停用' : '启用';
    const toggle = isSelf && u.is_active
      ? '<button class="btn ghost small" type="button" disabled title="不能停用当前登录账号">当前账号</button>'
      : '<button class="btn ' + (u.is_active ? 'danger' : 'ghost') + ' small" type="button" data-user-action="toggle" data-id="' + u.id + '" data-active="' + (u.is_active ? '0' : '1') + '">' + toggleLabel + '</button>';
    return '<tr>' +
      '<td>' + u.id + '</td>' +
      '<td><strong>' + esc(u.username) + '</strong></td>' +
      '<td>' + role + '</td>' +
      '<td>' + status + '</td>' +
      '<td>' + u.unlabeled + '</td>' +
      '<td>' + u.labeled + '</td>' +
      '<td class="muted">' + esc(formatTime(u.created_at)) + '</td>' +
      '<td><div class="row-actions">' + toggle +
      '<button class="btn ghost small" type="button" data-user-action="password" data-id="' + u.id + '">改密码</button>' +
      '</div></td></tr>';
  }).join('');
}

function formatTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  return d.toLocaleString('zh-CN', { hour12: false, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function statusBadgeHtml(status, count) {
  if (status === 'pool') return '<span class="st idle">资源池 · 未标注</span>';
  if (status === 'unlabeled') return '<span class="st bad">个人未标注 · 0 框</span>';
  return '<span class="st ok">已标定 · ' + count + ' 框</span>';
}

function renderAdminImages() {
  const tbody = $('#adminImagesTable');
  if (!S.admin) return;
  const rows = S.admin.images || [];
  if (!rows.length) {
    const message = S.admin.stats.total === 0 ? '还没有上传任何照片' : '当前筛选条件下没有照片';
    tbody.innerHTML = '<tr class="empty-row"><td colspan="7">' + message + '</td></tr>';
  } else tbody.innerHTML = rows.map(im => {
    const inTrash = im.status === 'trashed';
    const status = inTrash
      ? '<span class="st saving" title="原图和标注仍保留">回收池 · 待处理</span>'
      : statusBadgeHtml(im.status, im.box_count);
    const account = inTrash
      ? '<div>' + esc(im.trashed_owner_username || '未知账号') + ' <span class="muted small">（原领取者）</span></div>'
      : (im.owner_username ? esc(im.owner_username) : '<span class="muted">—</span>');
    const details = inTrash
      ? '<div class="muted small">移入：' + esc(formatTime(im.trashed_at)) + ' · ' + esc(im.trashed_by_username || '管理员') + '</div>'
      : '';
    const actions = inTrash
      ? '<div class="row-actions"><button class="btn ghost small" type="button" data-image-action="restore" data-id="' + im.id + '">恢复</button>' +
        '<button class="btn danger small" type="button" data-image-action="purge" data-id="' + im.id + '">永久删除</button></div>'
      : ['unlabeled', 'labeled'].includes(im.status)
        ? '<button class="btn ghost small" type="button" data-image-action="trash" data-id="' + im.id + '">移至回收池</button>'
        : '<span class="muted">—</span>';
    return '<tr>' +
    '<td>' + im.id + '</td>' +
    '<td class="filename">' + esc(im.name) + '</td>' +
    '<td class="status-cell">' + status + '</td>' +
    '<td>' + im.box_count + '</td>' +
    '<td>' + account + '</td>' +
    '<td>' + details + '<span class="muted">' + esc(formatTime(inTrash ? im.trashed_at : im.updated_at)) + '</span></td>' +
    '<td class="actions-cell">' + actions + '</td>' +
    '</tr>';
  }).join('');
  renderAdminPagination();
}

function renderAdminPagination() {
  const p = (S.admin && S.admin.pagination) || { page: 1, page_size: 50, total: 0, total_pages: 1 };
  const first = p.total ? (p.page - 1) * p.page_size + 1 : 0;
  const last = p.total ? first + (S.admin.images || []).length - 1 : 0;
  $('#adminImagesSummary').textContent = p.total
    ? '当前显示第 ' + first + '–' + last + ' 条，共 ' + p.total + ' 条'
    : '当前筛选结果共 0 条';
  $('#adminImagesPage').textContent = '第 ' + p.page + ' / ' + p.total_pages + ' 页';
  const atFirst = p.page <= 1, atLast = p.page >= p.total_pages;
  ['#adminImagesFirst', '#adminImagesPrev'].forEach(sel => { $(sel).disabled = atFirst; });
  ['#adminImagesNext', '#adminImagesLast'].forEach(sel => { $(sel).disabled = atLast; });
  const size = $('#adminImagePageSize');
  if (document.activeElement !== size) size.value = String(p.page_size);
}

async function goAdminImagePage(target) {
  if (!S.admin) return;
  const p = S.admin.pagination;
  const page = clamp(target, 1, p.total_pages);
  if (page === p.page) return;
  S.adminImagePage = page;
  if (await loadAdmin()) {
    const scroller = $('#adminImagesTable').closest('.table-scroll');
    if (scroller) scroller.scrollTop = 0;
  }
}

async function loadTrash() {
  const seq = ++S.trashRequestSeq;
  const res = await request('api/admin/trash');
  if (seq !== S.trashRequestSeq) return false;
  if (!res.ok) {
    if (res.status === 403) toast('需要管理员权限');
    else if (res.status !== 401) toast(res.data.error || '加载回收池失败');
    return false;
  }
  S.adminTrash = res.data.images || [];
  renderTrashPage();
  return true;
}

/* ---------- dedicated recycle bin ---------- */
function renderTrashPage() {
  const items = S.adminTrash || [];
  $('#trashNavCount').textContent = items.length;
  $('#trashPageTotal').textContent = items.length;
  const clearBtn = $('#clearTrashBtn');
  clearBtn.disabled = S.clearingTrash || !items.length;
  clearBtn.title = items.length ? '永久删除回收池中的全部照片和记录' : '回收池目前为空';
  const grid = $('#trashGrid');
  if (!items.length) {
    grid.innerHTML = '<div class="trash-empty"><div class="trash-empty-mark">空</div>' +
      '<h2>回收池为空</h2><p>标注员或管理员将照片移入回收池后，会显示在这里供预览和清理。</p></div>';
    return;
  }
  grid.innerHTML = items.map(im => {
    const count = Number(im.box_count) || 0;
    const owner = esc(im.trashed_owner_username || '未知账号');
    const by = esc(im.trashed_by_username || '管理员');
    const src = esc('image/' + encodeURIComponent(im.name));
    const name = esc(im.name);
    return '<article class="trash-card" data-trash-id="' + im.id + '">' +
      '<button class="trash-thumb" type="button" data-image-action="preview" data-id="' + im.id + '" aria-label="预览 ' + name + '">' +
        '<img src="' + src + '" alt="" loading="lazy">' +
        '<span class="trash-box-count' + (count ? '' : ' none') + '">' + (count ? count + ' 个标注框' : '0 个框 · 未标注') + '</span>' +
      '</button>' +
      '<div class="trash-card-body">' +
        '<h3 title="' + name + '">' + name + '</h3>' +
        '<div class="trash-meta">' +
          '<div><span>原领取者</span><strong>' + owner + '</strong></div>' +
          '<div><span>移入账号</span><strong>' + by + '</strong></div>' +
          '<div><span>移入时间</span><strong>' + esc(formatTime(im.trashed_at)) + '</strong></div>' +
        '</div>' +
        '<div class="trash-card-actions">' +
          '<button class="btn ghost small" type="button" data-image-action="preview" data-id="' + im.id + '">预览</button>' +
          '<button class="btn ghost small" type="button" data-image-action="restore" data-id="' + im.id + '">恢复</button>' +
          '<button class="btn danger small" type="button" data-image-action="purge" data-id="' + im.id + '">永久删除</button>' +
        '</div>' +
      '</div>' +
    '</article>';
  }).join('');
}

function closeTrashPreview() {
  const trigger = S.trashPreviewTrigger;
  S.trashPreviewRequest++;
  S.trashPreviewId = null;
  S.trashPreviewTrigger = null;
  $('#trashPreviewModal').classList.add('hidden');
  document.body.classList.remove('modal-open');
  const loading = document.createElement('span');
  loading.className = 'preview-loading';
  loading.textContent = '正在加载…';
  $('#trashPreviewStage').replaceChildren(loading);
  $('#trashPreviewMeta').textContent = '';
  $('#trashPreviewDelete').disabled = false;
  if (trigger && trigger.isConnected) {
    try { trigger.focus({ preventScroll: true }); } catch (err) {}
  }
}

async function openTrashPreview(id, trigger) {
  const im = S.adminTrash.find(x => x.id === id);
  if (!im) return;
  const seq = ++S.trashPreviewRequest;
  S.trashPreviewId = id;
  S.trashPreviewTrigger = trigger || null;
  const modal = $('#trashPreviewModal');
  const stage = $('#trashPreviewStage');
  const meta = $('#trashPreviewMeta');
  const del = $('#trashPreviewDelete');
  $('#trashPreviewTitle').textContent = im.name;
  meta.textContent = '原领取者：' + (im.trashed_owner_username || '未知账号') +
    ' · ' + (im.box_count ? im.box_count + ' 个标注框' : '没有标注框') +
    ' · 移入：' + (im.trashed_by_username || '管理员') + ' ' + formatTime(im.trashed_at);
  const loading = document.createElement('span');
  loading.className = 'preview-loading';
  loading.textContent = '正在加载原图与标注…';
  stage.replaceChildren(loading);
  del.disabled = false;
  modal.classList.remove('hidden');
  document.body.classList.add('modal-open');
  $('#trashPreviewClose').focus();
  const res = await request('api/images/' + id);
  if (seq !== S.trashPreviewRequest || S.trashPreviewId !== id) return;
  const detail = res.data && res.data.image;
  if (!res.ok || !detail || detail.status !== 'trashed') {
    const failure = document.createElement('span');
    failure.className = 'preview-loading';
    failure.textContent = res.status === 404 ? '这条回收池记录已不存在，请关闭预览并刷新列表。' : (res.data.error || '加载照片详情失败，请稍后重试。');
    stage.replaceChildren(failure);
    del.disabled = true;
    if (res.status === 404) toast('这条回收池记录已不存在', 3200);
    return;
  }
  const frame = document.createElement('div');
  frame.className = 'preview-frame';
  const img = document.createElement('img');
  img.alt = detail.name;
  img.addEventListener('error', () => {
    if (seq !== S.trashPreviewRequest) return;
    const failure = document.createElement('span');
    failure.className = 'preview-loading';
    failure.textContent = '原图文件缺失或加载失败，仍可永久删除这条记录。';
    stage.replaceChildren(failure);
  }, { once: true });
  img.src = 'image/' + encodeURIComponent(detail.name);
  const overlay = document.createElement('div');
  overlay.className = 'preview-boxes';
  for (const b of detail.boxes || []) {
    const cls = Number(b.cls) || 0;
    const box = document.createElement('div');
    box.className = 'preview-box';
    box.style.setProperty('--box-color', COLORS[cls % COLORS.length]);
    box.style.left = ((Number(b.cx) - Number(b.w) / 2) * 100).toFixed(3) + '%';
    box.style.top = ((Number(b.cy) - Number(b.h) / 2) * 100).toFixed(3) + '%';
    box.style.width = (Number(b.w) * 100).toFixed(3) + '%';
    box.style.height = (Number(b.h) * 100).toFixed(3) + '%';
    const label = document.createElement('span');
    label.className = 'preview-box-label';
    label.textContent = (cls + 1) + ' ' + ((S.classes && S.classes[cls]) || ('类别 ' + cls));
    box.appendChild(label);
    overlay.appendChild(box);
  }
  frame.append(img, overlay);
  stage.replaceChildren(frame);
}

async function purgeTrashedImage(im, btn) {
  if (!confirm('永久删除「' + im.name + '」？\n' + (im.box_count > 0
    ? '照片、' + im.box_count + ' 个标注框和回收池记录会一并删除，退出导出。'
    : '照片、标注记录和回收池记录会一并删除。') + '\n此操作无法撤销。')) return false;
  if (!confirm('请再确认一次：永久删除后，无法从本站回收池恢复「' + im.name + '」。')) return false;
  if (btn) btn.disabled = true;
  try {
    const res = await request('api/admin/images/' + im.id, { method: 'DELETE', body: { version: im.version } });
    if (!res.ok) {
      toast(res.data.error || '永久删除失败，请刷新后重试', 4500);
      if (res.status === 409) await loadAdmin();
      return false;
    }
    toast('已永久删除，不再包含在公开导出中', 3800);
    if (S.trashPreviewId === im.id) closeTrashPreview();
    await loadAdmin();
    if (S.view === 'trash') await loadTrash();
    return true;
  } finally {
    if (btn && btn.isConnected) btn.disabled = false;
  }
}

async function onImageAction(ev) {
  const btn = ev.target.closest('button[data-image-action]');
  if (!btn || !S.user || S.user.role !== 'admin' || !S.admin || btn.disabled) return;
  const id = Number(btn.dataset.id);
  const fromTrash = btn.closest('#trashGrid') !== null;
  const im = fromTrash
    ? S.adminTrash.find(x => x.id === id)
    : S.admin.images.find(x => x.id === id);
  if (!im) return;
  const action = btn.dataset.imageAction;
  if (action === 'preview') { await openTrashPreview(id, btn); return; }
  if (action === 'purge') { await purgeTrashedImage(im, btn); return; }
  if (action === 'trash') {
    if (!confirm('将「' + im.name + '」移入回收池？\n' + (im.owner_id === S.user.id
      ? '原图、标注和归属都保留，可从回收池恢复。'
      : '原图、标注和归属都保留；恢复后会回到' + (im.owner_username ? '「' + im.owner_username + '」' : '原领取者') + '的图片池。'))) return;
    if (!await flushSave()) return;
    if (S.curId === id) {
      S.dirty = false;
      clearTimeout(S.saveTimer);
      S.saveTimer = null;
    }
  } else if (action === 'restore') {
    const owner = S.admin.users.find(x => x.id === im.trashed_owner_id);
    const target = owner && owner.is_active ? '恢复到「' + owner.username + '」的图片池' : '原领取者账号已停用或不存在，当前无法恢复';
    if (!confirm('恢复「' + im.name + '」？\n' + target + '，' + (im.box_count > 0
      ? '原有 ' + im.box_count + ' 个框会保留，并重新计入已标定和导出 ZIP。'
      : '不会自动分配给其他人。'))) return;
  } else return;
  btn.disabled = true;
  try {
    const base = 'api/admin/images/' + id;
    const res = action === 'trash'
      ? await request('api/images/' + id + '/trash', { method: 'POST', body: { version: im.version } })
      : await request(base + '/restore', { method: 'POST', body: { version: im.version } });
    if (!res.ok) {
      toast(res.data.error || (action === 'restore' ? '恢复失败，请重试' : '移入回收池失败，请重试'), 4500);
    } else {
      toast(action === 'trash' ? '已移至回收池，可由管理员恢复' : '已恢复到原领取者的图片池，原有标注保留', 3800);
    }
    if (action === 'trash') await loadAnnotationState();
    await loadAdmin();
    if (S.view === 'trash') await loadTrash();
  } finally {
    if (btn.isConnected) btn.disabled = false;
  }
}

async function createUser(ev) {
  ev.preventDefault();
  const username = $('#newUsername').value.trim();
  const password = $('#newPassword').value;
  const role = $('#newRole').value;
  if (username.length < 2) { toast('用户名至少 2 位'); return; }
  if (password.length < 6 || password.length > 128) { toast('密码长度需为 6–128 位'); return; }
  const btn = ev.target.querySelector('button[type="submit"]');
  btn.disabled = true;
  const res = await request('api/admin/users', { method: 'POST', body: { username, password, role } });
  btn.disabled = false;
  if (!res.ok) { toast(res.data.error || '创建账号失败'); return; }
  ev.target.reset();
  toast('账号「' + res.data.user.username + '」已创建');
  await loadAdmin();
}

async function onUserAction(ev) {
  const btn = ev.target.closest('button[data-user-action]');
  if (!btn || !S.admin) return;
  const id = Number(btn.dataset.id);
  const user = S.admin.users.find(u => u.id === id);
  if (!user) return;
  const action = btn.dataset.userAction;
  if (action === 'toggle') {
    const active = btn.dataset.active === '1';
    if (!active && !confirm('停用账号「' + user.username + '」？\nTA 名下未标注的图片会放回公共资源池，已标定的图片会保留。')) return;
    btn.disabled = true;
    const res = await request('api/admin/users/' + id + '/active', { method: 'POST', body: { active } });
    btn.disabled = false;
    if (!res.ok) { toast(res.data.error || '操作失败'); return; }
    toast(active ? '账号已启用' : '账号已停用，未标注图片已放回资源池');
    await loadAdmin();
  } else if (action === 'password') {
    const pw = prompt('为账号「' + user.username + '」设置新密码（6–128 位）：');
    if (pw === null) return;
    if (pw.length < 6 || pw.length > 128) { toast('密码长度需为 6–128 位'); return; }
    const res = await request('api/admin/users/' + id + '/password', { method: 'POST', body: { password: pw } });
    if (!res.ok) { toast(res.data.error || '修改密码失败'); return; }
    toast('已更新「' + user.username + '」的密码');
  }
}

async function saveClasses() {
  const raw = $('#classInput').value;
  const list = raw.split(/[,，\n]+/).map(s => s.trim()).filter(Boolean);
  const classes = [];
  for (const c of list) if (!classes.includes(c)) classes.push(c);
  if (!classes.length || classes.length > 50) { toast('请填写 1–50 个类别'); return; }
  if (classes.some(c => c.length > 50)) { toast('单个类别名最多 50 个字符'); return; }
  const btn = $('#saveClassesBtn');
  btn.disabled = true;
  const res = await request('api/admin/classes', { method: 'POST', body: { classes } });
  btn.disabled = false;
  if (!res.ok) { toast(res.data.error || '保存类别失败'); return; }
  S.classes = res.data.classes;
  if (S.activeClass >= S.classes.length) S.activeClass = 0;
  renderClassBar();
  toast('标注类别已保存');
  await loadAdmin();
}

async function resetPool() {
  if (!confirm('确定把全部照片放回公共资源池吗？\n所有已完成标注都会被清空，每个人都必须重新领取，此操作无法撤销。')) return;
  const btn = $('#resetPoolBtn');
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '正在重置…';
  try {
    clearTimeout(S.saveTimer);
    S.saveTimer = null;
    if (S.savingPromise) await S.savingPromise;
    const res = await request('api/admin/reset_pool', { method: 'POST' });
    if (!res.ok) { toast(res.data.error || '重置失败'); return; }
    toast('已把 ' + res.data.reset + ' 张照片全部放回公共资源池');
    S.loadToken++;
    S.curId = null;
    S.boxes = [];
    S.sel = -1;
    S.dirty = false;
    imgReady = false;
    updateEditorHeader();
    renderBoxList();
    render();
    await loadAdmin();
    if (S.view === 'workbench') await loadAnnotationState({ selectFirst: true });
    else {
      const state = await request('api/state');
      if (state.ok) {
        S.images = state.data.images || [];
        updateStats(state.data.stats);
        renderImageList();
      }
    }
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

async function clearResourcePool() {
  if (S.clearingPool) return;
  const count = Number((S.admin && S.admin.stats && S.admin.stats.pool) || 0);
  if (!count) { toast('资源池目前没有待领取的照片'); return; }
  if (!confirm('确定永久清除资源池中的 ' + count + ' 张待领取照片吗？\n仅删除尚未被领取的原图及记录；已领取、已标定和回收池中的照片不受影响。\n清除后不可恢复。')) return;
  const btn = $('#clearPoolBtn');
  const old = btn.textContent;
  S.clearingPool = true;
  btn.disabled = true;
  btn.textContent = '正在清除…';
  try {
    const res = await request('api/admin/pool/clear', { method: 'POST' });
    if (!res.ok) { toast(res.data.error || '清除资源池失败，请刷新后重试', 3800); return; }
    toast(res.data.cleared
      ? '已永久清除资源池中的 ' + res.data.cleared + ' 张照片'
      : '资源池中没有可清除的照片，可能有照片刚被领取', 3800);
    await loadAdmin();
    const state = await request('api/state');
    if (state.ok) {
      S.images = state.data.images || [];
      updateStats(state.data.stats);
      renderImageList();
    }
  } finally {
    S.clearingPool = false;
    btn.textContent = old;
    btn.disabled = !(S.admin && S.admin.stats.pool);
  }
}

async function clearTrash() {
  if (S.clearingTrash) return;
  const count = (S.adminTrash || []).length;
  if (!count) { toast('回收池目前没有照片'); return; }
  if (!confirm('确定一键清空回收池吗？\n将永久删除回收池中的全部 ' + count + ' 张照片、其中所有标注框及回收记录。\n已领取、未领取和已标定的照片不受影响；清空后不可恢复。')) return;
  const btn = $('#clearTrashBtn');
  const old = btn.textContent;
  S.clearingTrash = true;
  btn.disabled = true;
  btn.textContent = '正在清空…';
  try {
    const res = await request('api/admin/trash/clear', { method: 'POST' });
    if (!res.ok) { toast(res.data.error || '清空回收池失败，请刷新后重试', 4200); return; }
    if (S.trashPreviewId) closeTrashPreview();
    toast(res.data.cleared
      ? '已永久清空回收池中的 ' + res.data.cleared + ' 张照片'
      : '回收池中没有可清空的照片，可能刚刚已被恢复或删除', 3800);
  } finally {
    S.clearingTrash = false;
    btn.textContent = old;
    if (S.user && S.user.role === 'admin' && S.view === 'trash') await Promise.all([loadAdmin(), loadTrash()]);
  }
}

/* ---------- upload ---------- */
async function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  if (S.uploading) { toast('正在上传，请稍候'); return; }
  S.uploading = true;
  const progress = $('#uploadProgress');
  const bar = $('#uploadBar');
  const text = $('#uploadText');
  progress.classList.remove('hidden');
  bar.style.width = '0%';
  const maxMB = Number(S.admin && S.admin.max_upload_mb) || 100;
  const maxBytes = Math.floor(maxMB * 1024 * 1024 * 0.9);
  const maxFiles = Number(S.admin && S.admin.max_upload_files) || 300;
  const skipped = [];
  const batches = [];
  let current = [], curBytes = 0;
  for (const f of files) {
    if (f.size > maxBytes) {
      skipped.push({ name: f.name, reason: '超过单次上传大小限制' });
      continue;
    }
    if (current.length >= maxFiles || curBytes + f.size > maxBytes) {
      batches.push(current);
      current = [];
      curBytes = 0;
    }
    current.push(f);
    curBytes += f.size;
  }
  if (current.length) batches.push(current);
  const totalValid = batches.reduce((n, b) => n + b.length, 0);
  let done = 0, addedCount = 0, failed = false;
  try {
    for (const batch of batches) {
      text.textContent = '正在上传第 ' + (done + 1) + '–' + (done + batch.length) + ' 张，共 ' + totalValid + ' 张…';
      const fd = new FormData();
      for (const f of batch) fd.append('files', f, f.name);
      const res = await request('api/admin/upload', { method: 'POST', body: fd });
      if (!res.ok) {
        failed = true;
        text.textContent = '上传中断：' + (res.data.error || '请求失败');
        toast(res.data.error || '上传失败', 3500);
        break;
      }
      addedCount += (res.data.added || []).length;
      for (const s of (res.data.skipped || [])) skipped.push(s);
      done += batch.length;
      bar.style.width = Math.round(done / Math.max(1, totalValid) * 100) + '%';
    }
    if (!failed) {
      bar.style.width = '100%';
      let msg = '上传完成：新增 ' + addedCount + ' 张，全部进入公共资源池';
      if (skipped.length) msg += '；忽略 ' + skipped.length + ' 张（' + skipped.slice(0, 3).map(s => s.name + '：' + s.reason).join('；') + (skipped.length > 3 ? '…' : '') + '）';
      text.textContent = msg;
      toast('上传完成：新增 ' + addedCount + ' 张，已放入公共资源池' + (skipped.length ? '，忽略 ' + skipped.length + ' 张' : ''), 3600);
    }
  } finally {
    S.uploading = false;
    const input = $('#fileInput');
    if (input) input.value = '';
  }
  if (addedCount > 0 || failed) {
    await loadAdmin();
    const sum = await request('api/summary');
    if (sum.ok) updateStats(sum.data);
  }
}

/* The release worker lives on the annotation server; the browser only sends
   a small start request and polls progress. No archive is downloaded here. */
const RELEASE_ACTIVE = ['queued', 'packaging', 'packaged', 'uploading', 'transferring', 'awaiting_release'];
const RELEASE_REMOTE_LABELS = {
  received: '数据包已送达发布主机，等待校验',
  verifying: '发布主机正在校验数据包',
  publishing: 'GitHub 正在上传数据包并创建 Release',
  retry_wait: '发布主机遇到临时问题，将自动重试',
  failed: '发布主机处理失败',
  rejected: '发布主机拒绝了此任务'
};

function releaseSize(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
  return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}

function releaseTime(value) {
  const d = new Date(value || '');
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', { hour12: false });
}

function renderReleasePanel() {
  const panel = $('#releasePanel');
  if (!panel) return;
  const job = S.releaseJob;
  const cfg = S.releaseConfig;
  const active = !!(job && RELEASE_ACTIVE.includes(job.status));
  const failed = !!(job && job.status === 'failed');
  const published = !!(job && job.status === 'published');
  const downloadReady = !!(job && job.status === 'ready_download');
  const completed = published || downloadReady;
  const badge = $('#releaseBadge');
  let tone = active || (job && job.status === 'queued') ? 'running' : completed ? 'success' : failed ? 'error' : 'idle';
  let badgeText = !job ? (cfg && !cfg.enabled ? '未启用' : '尚未打包') : published ? '已发布' : downloadReady ? '可下载' : failed ? '发布失败' : active ? '后台处理中' : '等待处理';
  badge.className = 'release-badge ' + tone;
  badge.innerHTML = '<i></i>' + badgeText;
  panel.classList.toggle('is-success', completed);
  panel.classList.toggle('is-error', failed);

  let stage = !job ? (cfg && cfg.enabled ? '准备就绪' : cfg ? '自动发布尚未启用' : '正在读取发布配置…') : (job.stage || '等待后台任务');
  if (job && job.status === 'awaiting_release') {
    const remoteStage = RELEASE_REMOTE_LABELS[job.remote_status];
    if (remoteStage) stage = remoteStage;
  }
  $('#releaseStage').textContent = stage;
  const rawPercent = job && job.progress ? Number(job.progress.percent) || 0 : 0;
  const percent = completed ? 100 : Math.max(0, Math.min(100, Math.round(rawPercent)));
  $('#releasePercent').textContent = percent + '%';
  $('#releaseBar').style.width = percent + '%';
  const track = panel.querySelector('.release-track');
  track.setAttribute('aria-valuenow', String(percent));
  track.setAttribute('aria-valuetext', stage + ' ' + percent + '%');

  const chips = [];
  if (!job && cfg && cfg.enabled && S.admin && S.admin.stats) {
    chips.push('<span class="release-chip"><b>' + (Number(S.admin.stats.labeled) || 0) + '</b> 张已标定待打包</span>');
  }
  if (job) {
    if (job.image_count > 0) chips.push('<span class="release-chip"><b>' + job.image_count + '</b> 张图片</span>');
    if (job.box_count > 0) chips.push('<span class="release-chip"><b>' + job.box_count + '</b> 个标注框</span>');
    if (job.class_count > 0) chips.push('<span class="release-chip"><b>' + job.class_count + '</b> 个类别</span>');
    if (job.size > 0) chips.push('<span class="release-chip">数据包 <b>' + releaseSize(job.size) + '</b></span>');
    if (job.tag) chips.push('<span class="release-chip">标签 <b>' + esc(job.tag) + '</b></span>');
    if (job.upload_route === 'direct' && !published && job.mode !== 'download') chips.push('<span class="release-chip"><b>服务端直传 GitHub</b></span>');
    if (job.upload_route === 'direct' && job.frp_error) chips.push('<span class="release-chip"><b>' + (published ? 'Home 失败后服务端直传成功' : '服务端直传备用线路') + '</b></span>');
    else if (job.upload_route === 'frp' && job.mode !== 'download') chips.push('<span class="release-chip"><b>' + (published ? '已通过 Home 线路发布' : 'Home 线路') + '</b></span>');
    if (job.mode === 'download') chips.push('<span class="release-chip"><b>浏览器下载 · 不上传 GitHub</b></span>');
    if (job.release_url) chips.push('<span class="release-chip"><b>' + (published ? '已发布到 GitHub' : '远端处理中') + '</b></span>');
    const when = releaseTime(job.published_at || job.completed_at || job.updated_at);
    if (when) chips.push('<span class="release-chip">' + (published ? '发布时间' : downloadReady ? '打包完成' : '最近更新') + ' <b>' + esc(when) + '</b></span>');
  }
  $('#releaseMeta').innerHTML = chips.join('');
  const err = $('#releaseError');
  const fallbackNote = job && job.frp_error && job.upload_route === 'direct'
    ? 'Home 线路未成功，已自动改用服务端直传 GitHub：' + job.frp_error : '';
  err.classList.toggle('hidden', !failed && !fallbackNote && !(cfg && !cfg.enabled));
  err.textContent = failed ? (job.error || '后台任务失败，请查看服务日志') : (fallbackNote || (cfg && !cfg.enabled ? 'GitHub 自动发布尚未启用，仍可使用“打包下载 ZIP”。' : ''));

  const dest = $('#releaseDestination');
  const repo = (cfg && cfg.repository) || 'sheepxray/YoloCollaboration';
  dest.textContent = job && job.mode === 'download'
    ? '打包位置 ChromeBook → 打包完成后由浏览器下载 ZIP，不上传 GitHub'
    : job && job.mode === 'frp'
      ? '打包位置 ChromeBook → Home 发布主机 ' + ((cfg && cfg.frp_host) || 'frp-shy.com') + ' → ' + repo
      : cfg && cfg.enabled
      ? '打包位置 ChromeBook → 默认经 Home 发布 → ' + repo + '（Home 失败自动由 ChromeBook 直传 GitHub）'
      : '目标仓库 ' + repo + ' · GitHub 自动发布尚未启用';
  const link = $('#releaseLink');
  const validLink = published && /^https:\/\/github\.com\/[^/\s]+\/[^/\s]+\/releases\/tag\/[^\s]+$/.test(job.release_url || '');
  const canDownload = downloadReady && job.mode === 'download' && !!job.job_id;
  link.classList.toggle('hidden', !validLink && !canDownload);
  if (validLink) {
    link.href = job.release_url;
    link.target = '_blank';
    link.textContent = '查看 GitHub Release →';
  } else if (canDownload) {
    link.href = 'api/admin/releases/' + encodeURIComponent(job.job_id) + '/download';
    link.target = '';
    link.textContent = '下载 ZIP →';
  } else {
    link.removeAttribute('href');
    link.textContent = '';
  }
  const proxyLink = $('#releaseProxyLink');
  if (proxyLink) {
    const proxyUrl = validLink
      ? ghProxyReleaseDownloadUrl(job.repository || (cfg && cfg.repository) || 'sheepxray/YoloCollaboration', job.tag, job.asset_name)
      : '';
    proxyLink.classList.toggle('hidden', !proxyUrl);
    if (proxyUrl) {
      proxyLink.href = proxyUrl;
      proxyLink.title = '通过 gh.dpik.top 代理直接下载数据集 ' + (job.asset_name || 'ZIP');
    } else {
      proxyLink.removeAttribute('href');
      proxyLink.removeAttribute('title');
    }
  }

  const busy = S.releaseSubmitting || active;
  const loaded = !!cfg;
  const hasData = !!(S.admin && S.admin.stats && Number(S.admin.stats.labeled) > 0);
  const directBtn = $('#exportZipBtn');
  if (directBtn) {
    directBtn.disabled = busy || !hasData || !loaded || !cfg.enabled || !cfg.direct_enabled;
    directBtn.title = busy ? '后台正在处理当前打包任务'
      : !loaded ? '正在读取发布配置'
        : !cfg.enabled || !cfg.direct_enabled ? '当前未启用 Windows 直传 GitHub'
          : !hasData ? '当前没有已标定照片' : '后台打包后默认经 Home 发布；Home 失败会自动由 ChromeBook 直传 GitHub';
  }
  const frpBtn = $('#releaseFrpBtn');
  if (frpBtn) {
    frpBtn.disabled = busy || !hasData || !loaded || !cfg.enabled;
    frpBtn.title = busy ? '后台正在处理当前打包任务'
      : !loaded ? '正在读取发布配置'
        : !cfg.enabled ? 'Home 发布尚未启用'
          : !hasData ? '当前没有已标定照片' : '确认后仅经 ' + ((cfg && cfg.frp_host) || 'frp-shy.com') + ' 发布，不使用直传兜底';
  }
  const downloadBtn = $('#releaseDownloadBtn');
  if (downloadBtn) {
    downloadBtn.disabled = busy || !hasData || !loaded;
    downloadBtn.title = busy ? '后台正在处理当前打包任务'
      : !loaded ? '正在读取发布配置'
        : !hasData ? '当前没有已标定照片' : '确认后仅在后台打包，完成后触发浏览器下载 ZIP，不上传 GitHub';
  }
}

function pendingReleaseDownload() {
  try { return sessionStorage.getItem('yoloReleaseDownloadJob') || ''; } catch (_) { return ''; }
}

function clearPendingReleaseDownload(jobId = '') {
  try {
    if (!jobId || sessionStorage.getItem('yoloReleaseDownloadJob') === jobId) sessionStorage.removeItem('yoloReleaseDownloadJob');
  } catch (_) { /* 浏览器禁用存储时，当前页仍可用“下载 ZIP”按钮取回已完成的包 */ }
}

function triggerReleaseDownload(job) {
  if (!job || job.mode !== 'download' || job.status !== 'ready_download') return;
  const a = document.createElement('a');
  a.href = 'api/admin/releases/' + encodeURIComponent(job.job_id) + '/download';
  a.download = job.asset_name || 'yolo-labeled.zip';
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function maybeTriggerPendingReleaseDownload() {
  const job = S.releaseJob;
  if (!job || job.mode !== 'download' || job.status !== 'ready_download') return false;
  if (S.releaseDownloadStarted === job.job_id || pendingReleaseDownload() !== job.job_id) return false;
  S.releaseDownloadStarted = job.job_id;
  clearPendingReleaseDownload(job.job_id);
  triggerReleaseDownload(job);
  return true;
}

async function loadReleaseState(showError = false) {
  const seq = ++S.releaseRequestSeq;
  const res = await request('api/admin/releases');
  if (seq !== S.releaseRequestSeq) return false;
  if (!res.ok) {
    if (showError && res.status !== 401) toast(res.data.error || '读取发布状态失败');
    return false;
  }
  const previous = S.releaseJob;
  S.releaseJob = res.data.job || null;
  S.releaseConfig = res.data.config || { enabled: false, repository: '' };
  if (previous && S.releaseJob && previous.job_id === S.releaseJob.job_id && S.releaseNoticeJob !== S.releaseJob.job_id) {
    if (RELEASE_ACTIVE.includes(previous.status) && S.releaseJob.status === 'published') {
      S.releaseNoticeJob = S.releaseJob.job_id;
      toast('GitHub Release 已自动发布', 4200);
    } else if (RELEASE_ACTIVE.includes(previous.status) && S.releaseJob.status === 'failed') {
      S.releaseNoticeJob = S.releaseJob.job_id;
      toast('后台发布失败，请查看原因', 4200);
    } else if (RELEASE_ACTIVE.includes(previous.status) && S.releaseJob.status === 'ready_download') {
      S.releaseNoticeJob = S.releaseJob.job_id;
      toast('ZIP 已打包完成，正在开始浏览器下载', 4600);
    }
  }
  if (S.releaseJob && S.releaseJob.status === 'failed') clearPendingReleaseDownload(S.releaseJob.job_id);
  renderReleasePanel();
  maybeTriggerPendingReleaseDownload();
  return true;
}

async function pollRelease() {
  if (!S.user || S.user.role !== 'admin' || S.view !== 'admin' || document.hidden || S.releasePolling) return;
  if (!S.releaseJob || !RELEASE_ACTIVE.includes(S.releaseJob.status)) return;
  S.releasePolling = true;
  try { await loadReleaseState(false); }
  finally { S.releasePolling = false; }
}

async function exportZip(mode = 'auto') {
  if (S.releaseSubmitting || (S.releaseJob && RELEASE_ACTIVE.includes(S.releaseJob.status))) return;
  const cfg = S.releaseConfig;
  const count = Number((S.admin && S.admin.stats && S.admin.stats.labeled) || 0);
  if (!count) { toast('当前没有已标定照片，无法打包'); return; }
  if (mode !== 'download' && (!cfg || !cfg.enabled)) { toast('GitHub 自动发布尚未启用，可使用“打包下载 ZIP”'); return; }
  if (mode === 'direct' && !cfg.direct_enabled) { toast('当前未启用 Windows 直传 GitHub'); return; }
  const repo = cfg.repository || 'sheepxray/YoloCollaboration';
  const snapshotNote = '此次快照包含点击时已标定且未进入回收池的 ' + count + ' 张照片；之后的修改不会进入本包。';
  if (mode === 'frp') {
    const note = '将只经 Home 线路发布：由 ChromeBook 把本次 ZIP 发送到 ' + ((cfg && cfg.frp_host) || 'frp-shy.com') + '，再由 Home 发布主机上传到 GitHub ' + repo + ' 的 Release。';
    if (!confirm('确认强制经 Home 发布当前数据？\n\n' + note + '\n\n' + snapshotNote)) return;
  } else if (mode === 'download') {
    const note = '只在 ChromeBook 后台打包，完成后自动由当前浏览器下载 ZIP，不会上传到 GitHub。大包请保持此页面打开并预留磁盘空间。';
    if (!confirm('确认打包并下载 ZIP？\n\n' + note + '\n\n' + snapshotNote)) return;
  }
  S.releaseSubmitting = true;
  renderReleasePanel();
  try {
    const res = await request('api/admin/releases', { method: 'POST', body: { mode } });
    if (res.data && res.data.config) S.releaseConfig = res.data.config;
    if (res.data && res.data.job) {
      S.releaseJob = res.data.job;
      if (res.data.job.job_id) S.releaseNoticeJob = res.data.job.job_id;
    }
    if (!res.ok) {
      toast(res.data.error || '启动后台打包失败', 4400);
    } else {
      if (mode === 'download') {
        try { sessionStorage.setItem('yoloReleaseDownloadJob', S.releaseJob.job_id); } catch (_) { /* 手动下载入口仍可用 */ }
        if (maybeTriggerPendingReleaseDownload()) toast('ZIP 已打包完成，正在开始浏览器下载', 4400);
        else toast('已开始后台打包，完成后将自动下载 ZIP', 4200);
      } else if (mode === 'frp') {
        toast('已开始后台打包，将仅经 Home 发布', 3800);
      } else {
        toast('已开始后台打包，默认经 Home 发布，失败自动由服务端直传 GitHub', 3800);
      }
    }
  } finally {
    S.releaseSubmitting = false;
    renderReleasePanel();
  }
}

/* ---------- service availability ---------- */
const MONITOR_RANGE_LABELS = { '1h': '近 1 小时', '6h': '近 6 小时', '24h': '近 24 小时', '7d': '近 7 天', '30d': '近 30 天' };
const MONITOR_STATE_LABELS = { online: '在线', offline: '离线', waiting: '等待首次心跳' };

function monitorPad(n) { return String(n).padStart(2, '0'); }
function monitorFullTime(ts) {
  if (ts === null || ts === undefined) return '—';
  const d = new Date(Number(ts) * 1000);
  return d.getFullYear() + '-' + monitorPad(d.getMonth() + 1) + '-' + monitorPad(d.getDate()) + ' ' + monitorPad(d.getHours()) + ':' + monitorPad(d.getMinutes()) + ':' + monitorPad(d.getSeconds());
}
function monitorAxisTime(ts, range) {
  const d = new Date(Number(ts) * 1000);
  const hm = monitorPad(d.getHours()) + ':' + monitorPad(d.getMinutes());
  if (range === '1h' || range === '6h') return hm;
  if (range === '24h') return monitorPad(d.getMonth() + 1) + '-' + monitorPad(d.getDate()) + ' ' + hm;
  return monitorPad(d.getMonth() + 1) + '-' + monitorPad(d.getDate());
}
function monitorDuration(seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  if (s < 60) return s.toFixed(0) + ' 秒';
  if (s < 3600) return (s / 60).toFixed(s < 600 ? 1 : 0) + ' 分钟';
  if (s < 86400) return (s / 3600).toFixed(s < 36000 ? 2 : 1) + ' 小时';
  return (s / 86400).toFixed(2) + ' 天';
}
function monitorRelative(age) {
  if (age === null || age === undefined) return '尚未收到心跳';
  if (age < 2) return '刚刚';
  if (age < 60) return Math.floor(age) + ' 秒前';
  if (age < 3600) return Math.floor(age / 60) + ' 分钟前';
  if (age < 86400) return Math.floor(age / 3600) + ' 小时前';
  return Math.floor(age / 86400) + ' 天前';
}
function monitorPercent(value) {
  if (value === null || value === undefined) return '—';
  return Number(value).toFixed(2) + '%';
}
function monitorScoreClass(value) {
  if (value === null || value === undefined) return '';
  if (value >= 99.995) return 'good';
  if (value >= 95) return 'medium';
  return 'bad';
}
function monitorAvailability(probeId) {
  const history = S.monitorHistory;
  if (!history || history.range !== S.monitorRange) return null;
  if (probeId === 'overall') return history.overall || null;
  return (history.probes || []).find(item => item.id === probeId) || null;
}

function renderMonitorStatus() {
  const data = S.monitorStatus;
  const hero = $('#monitorHero');
  const title = $('#monitorHeroTitle');
  const copy = $('#monitorHeroCopy');
  const count = $('#monitorOnlineCount');
  const cards = $('#monitorCards');
  if (!data) {
    hero.className = 'monitor-hero ' + (S.monitorStatusError ? 'offline' : 'waiting');
    title.textContent = S.monitorStatusError ? '暂时无法读取监控状态' : '正在读取探针状态…';
    copy.textContent = S.monitorStatusError ? '监控接口暂时不可用，页面将自动重试。' : '请稍候，正在汇总各主机的最近心跳。';
    count.textContent = '—';
    cards.innerHTML = S.monitorStatusError ? '<div class="monitor-empty error">实时状态暂时不可用，将自动重试。</div>' : '';
    return;
  }
  const summary = data.summary || {};
  const probes = data.probes || [];
  const total = summary.total || 0;
  const online = summary.online || 0;
  const offline = summary.offline || 0;
  const waiting = summary.waiting || 0;
  const state = summary.state || 'waiting';
  hero.className = 'monitor-hero ' + (['online', 'degraded', 'offline'].includes(state) ? state : 'waiting');
  count.textContent = online + ' / ' + total;
  if (state === 'online') {
    title.textContent = '全部主机在线';
    copy.textContent = '所有已配置的探针均在正常上报，' + online + ' 台主机当前在线。';
  } else if (state === 'offline') {
    title.textContent = '主机离线';
    copy.textContent = '最近心跳已超过离线阈值，请检查主机电源、网络和探针服务。';
  } else if (state === 'waiting') {
    title.textContent = '等待探针首次上报';
    copy.textContent = '监控接口已就绪，收到探针的首次心跳后会显示在线。';
  } else {
    title.textContent = online ? '部分主机在线' : '服务尚未全部上线';
    copy.textContent = online
      ? (offline ? online + ' 台在线，' + offline + ' 台离线' + (waiting ? '，' + waiting + ' 台等待首次心跳' : '') + '。' : online + ' 台在线，' + waiting + ' 台等待首次心跳。')
      : offline + ' 台离线，' + waiting + ' 台等待首次心跳。';
  }
  const elapsed = Math.max(0, (Date.now() - S.monitorStatusAt) / 1000);
  cards.innerHTML = probes.map(probe => {
    const st = probe.state || 'waiting';
    const age = probe.age_seconds === null || probe.age_seconds === undefined ? null : Number(probe.age_seconds) + elapsed;
    const history = monitorAvailability(probe.id);
    const score = history && history.availability !== null ? history.availability : null;
    const scoreClass = history ? monitorScoreClass(score) : '';
    const rangeLabel = MONITOR_RANGE_LABELS[S.monitorRange] || '当前区间';
    const scoreNote = history && history.observed_seconds > 0
      ? '在线 ' + monitorDuration(history.online_seconds) + ' / 已监测 ' + monitorDuration(history.observed_seconds)
      : (st === 'waiting' ? '等待首次心跳' : rangeLabel + '内暂无样本');
    return '<article class="monitor-card ' + st + '" role="listitem">' +
      '<div class="monitor-card-head"><div class="monitor-card-title"><h2>' + esc(probe.name) + '</h2>' +
      '<div class="monitor-card-location">' + esc(probe.location) + '</div></div>' +
      '<span class="monitor-status-pill ' + st + '"><i></i>' + (MONITOR_STATE_LABELS[st] || st) + '</span></div>' +
      '<p class="monitor-card-desc">' + esc(probe.description || '主机心跳探针') + '</p>' +
      '<div class="monitor-metrics">' +
      '<div class="monitor-metric monitor-metric-age"><span>最近心跳</span><strong>' + monitorRelative(age) + '</strong><small>' + (probe.last_seen !== null ? esc(monitorFullTime(probe.last_seen)) : '尚无上报记录') + '</small></div>' +
      '<div class="monitor-metric monitor-metric-score ' + scoreClass + '"><span>' + esc(rangeLabel) + '可用性</span><strong>' + monitorPercent(score) + '</strong><small>' + esc(scoreNote) + '</small></div>' +
      '</div><div class="monitor-card-foot"><span>上报周期 <strong>' + Number(data.heartbeat_interval_seconds) + ' 秒</strong></span>' +
      '<span>离线判定 <strong>' + Number(data.offline_after_seconds) + ' 秒无心跳</strong></span>' +
      '<span>判据 <strong>探针心跳</strong></span></div></article>';
  }).join('');
}

async function loadMonitorStatus() {
  const seq = ++S.monitorStatusSeq;
  S.monitorStatusLoading = true;
  try {
    const res = await request('api/monitor/status');
    if (seq !== S.monitorStatusSeq || !S.user || S.view !== 'monitor') return false;
    if (!res.ok) {
      S.monitorStatusError = res.data.error || '读取实时状态失败';
      renderMonitorStatus();
      return false;
    }
    S.monitorStatus = res.data;
    S.monitorStatusAt = Date.now();
    S.monitorStatusError = '';
    renderMonitorStatus();
    return true;
  } finally {
    if (seq === S.monitorStatusSeq) {
      S.monitorStatusLoading = false;
      const badge = $('#monitorLiveBadge');
      const failed = Boolean(S.monitorStatusError);
      badge.classList.toggle('stale', failed);
      badge.innerHTML = failed ? '<i></i>更新中断 · 将自动重试' : '<i></i>实时更新 · 每 5 秒';
    }
  }
}

function monitorBucketClass(value) {
  if (value === null || value === undefined) return 'unknown';
  if (value >= 99.995) return 'online';
  if (value > 0) return 'partial';
  return 'offline';
}
function renderMonitorTimeline(buckets) {
  if (!buckets || !buckets.length) return '<div class="monitor-timeline"><i class="monitor-bucket unknown" title="尚无监测数据"></i></div>';
  return '<div class="monitor-timeline">' + buckets.map(bucket => {
    const value = bucket.availability;
    const tip = value === null || value === undefined
      ? '尚未监测'
      : monitorPercent(value) + ' 在线 · ' + monitorFullTime(bucket.start) + ' 至 ' + monitorFullTime(bucket.end);
    return '<i class="monitor-bucket ' + monitorBucketClass(value) + '" title="' + esc(tip) + '"></i>';
  }).join('') + '</div>';
}
function renderMonitorAxis(history) {
  const buckets = history.buckets || [];
  if (!buckets.length) return '';
  return '<div class="monitor-axis"><span>' + esc(monitorAxisTime(buckets[0].start, history.range)) + '</span><span>' +
    esc(monitorAxisTime(buckets[buckets.length - 1].end, history.range)) + '</span></div>';
}
function renderMonitorRow(key, name, sub, state, record, history, isOverall) {
  const score = record && record.availability !== null ? record.availability : null;
  return '<div class="monitor-history-row ' + (isOverall ? 'overall' : '') + '">' +
    '<div class="monitor-row-identity"><strong><i class="' + esc(state) + '"></i>' + esc(name) + '</strong><small>' + esc(sub) + '</small></div>' +
    '<div class="monitor-timeline-wrap">' + renderMonitorTimeline(record && record.buckets) + renderMonitorAxis({ range: history.range, buckets: record && record.buckets }) + '</div>' +
    '<div class="monitor-row-score ' + monitorScoreClass(score) + '"><strong>' + monitorPercent(score) + '</strong><small>' +
    (record && record.observed_seconds > 0 ? '在线 ' + monitorDuration(record.online_seconds) : '暂无观察数据') + '</small></div></div>';
}
function renderMonitorHistory() {
  const box = $('#monitorHistory');
  const note = $('#monitorNote');
  const history = S.monitorHistory;
  if (!history || history.range !== S.monitorRange) {
    box.innerHTML = S.monitorHistoryError
      ? '<div class="monitor-empty error">' + esc(S.monitorHistoryError) + '，将自动重试。</div>'
      : S.monitorHistoryLoading ? '<div class="monitor-empty">正在加载历史可用性…</div>' : '<div class="monitor-empty">请选择时间范围。</div>';
    return;
  }
  const statusById = {};
  if (S.monitorStatus && S.monitorStatus.probes) S.monitorStatus.probes.forEach(p => { statusById[p.id] = p.state; });
  const rows = [];
  const overallState = S.monitorStatus ? S.monitorStatus.summary.state : 'waiting';
  const overallDot = overallState === 'online' ? 'online' : overallState === 'offline' ? 'offline' : 'waiting';
  const totalProbes = S.monitorStatus && S.monitorStatus.summary ? S.monitorStatus.summary.total : (history.probes || []).length;
  rows.push(renderMonitorRow('overall', totalProbes + ' 台主机同时在线', '可用性统计口径：所有已配置主机均在线', overallDot, history.overall, history, true));
  (history.probes || []).forEach(probe => {
    const state = statusById[probe.id] || probe.state || 'waiting';
    rows.push(renderMonitorRow(probe.id, probe.name, probe.location, state, probe, history, false));
  });
  box.innerHTML = rows.join('');
  const since = history.tracking_since ? monitorFullTime(history.tracking_since) : '—';
  note.textContent = '采样间隔 ' + history.heartbeat_interval_seconds + ' 秒 · 连续 ' + history.offline_after_seconds +
    ' 秒未收到心跳判定离线 · 从 ' + since + ' 开始监测，时间线不会把监测启用前的时间计为离线。';
}

async function loadMonitorHistory() {
  const range = S.monitorRange;
  const seq = ++S.monitorHistorySeq;
  S.monitorHistoryLoading = true;
  S.monitorHistoryError = '';
  renderMonitorHistory();
  try {
    const res = await request('api/monitor/history?range=' + encodeURIComponent(range));
    if (seq !== S.monitorHistorySeq || !S.user || S.view !== 'monitor' || range !== S.monitorRange) return false;
    if (!res.ok) {
      S.monitorHistoryError = res.data.error || '读取历史可用性失败';
      renderMonitorHistory();
      return false;
    }
    S.monitorHistory = res.data;
    S.monitorHistoryRange = range;
    S.monitorLastHistoryAt = Date.now();
    S.monitorHistoryError = '';
    renderMonitorHistory();
    renderMonitorStatus();
    return true;
  } finally {
    if (seq === S.monitorHistorySeq) S.monitorHistoryLoading = false;
  }
}

async function refreshMonitor(showToast = true) {
  const btn = $('#monitorRefreshBtn');
  if (btn) btn.disabled = true;
  try {
    const [statusOk, historyOk] = await Promise.all([loadMonitorStatus(), loadMonitorHistory()]);
    if (showToast) toast(statusOk && historyOk ? '监控数据已刷新' : '部分监控数据读取失败，将自动重试');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function pollMonitor() {
  if (!S.user || S.view !== 'monitor' || document.hidden || S.monitorPolling) return;
  S.monitorPolling = true;
  try {
    await loadMonitorStatus();
    if (!S.monitorHistory || S.monitorHistory.range !== S.monitorRange || Date.now() - S.monitorLastHistoryAt >= 30000) {
      await loadMonitorHistory();
    }
  } finally {
    S.monitorPolling = false;
  }
}

/* ---------- polling ---------- */
async function pollSummary() {
  if (!S.user || S.view !== 'workbench' || document.hidden || S.claiming || S.pendingSwitch || S.polling) return;
  S.polling = true;
  try {
    const res = await request('api/summary');
    if (!res.ok || !S.user || S.view !== 'workbench') return;
    updateStats(res.data);
    const localUn = S.images.filter(x => !x.labeled).length;
    const localLab = S.images.filter(x => x.labeled).length;
    const countChanged = res.data.my_unlabeled !== localUn || res.data.my_labeled !== localLab;
    if (countChanged && !S.dirty && !S.savingPromise && !S.pendingSwitch) {
      await loadAnnotationState({ selectFirst: !S.curId });
    }
  } finally {
    S.polling = false;
  }
}

/* ---------- global events ---------- */
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && S.trashPreviewId && !$('#trashPreviewModal').classList.contains('hidden')) {
    e.preventDefault();
    closeTrashPreview();
    return;
  }
  if (!S.user || S.view !== 'workbench' || $('#appView').classList.contains('hidden')) return;
  if ((e.key === 'Delete' || e.key === 'Backspace') && S.curId && S.sel >= 0 && !S.pendingSwitch && !isEditableTarget(e.target)) {
    e.preventDefault();
    S.boxes.splice(S.sel, 1);
    S.sel = -1;
    markDirty();
    render();
    renderBoxList();
    return;
  }
  if (e.key === 'Tab') {
    if (isEditableTarget(e.target) || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    e.preventDefault();
    const now = performance.now();
    if (now - S.lastTabAt <= 650) {
      S.lastTabAt = 0;
      advanceByTab();
    } else {
      S.lastTabAt = now;
    }
  }
});

window.addEventListener('resize', () => {
  if (S.curId && imgReady) {
    layoutCanvas();
    render();
  }
});

window.addEventListener('beforeunload', e => {
  if (S.user && S.dirty) {
    e.preventDefault();
    e.returnValue = '';
  }
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden && S.user && S.curId && S.dirty && !S.savingPromise) performSave();
});

/* ---------- 远程训练（管理员） ---------- */
const REMOTE_STATUS_LABELS = { queued: '排队中', dispatched: '已派发', running: '训练中', done: '已完成', error: '失败', cancelled: '已取消', lost: '失联' };
const REMOTE_PAIRING_LABELS = { active: '待使用', used: '已使用', expired: '已过期', revoked: '已吊销' };
const REMOTE_EVENT_LABELS = { created: '任务创建', dispatched: '已派发', progress: '训练进度', done: '训练完成', error: '训练失败', cancelled: '任务取消', cancel_requested: '请求取消', requeued: '退回队列', model_uploaded: '模型回传', model_release: '模型发布' };
const REMOTE_ACTIVE_JOB = ['queued', 'dispatched', 'running'];

function remoteTime(v) {
  if (!v) return '—';
  return formatTime(v);
}

function remoteJobStatusBadge(status) {
  const label = REMOTE_STATUS_LABELS[status] || status || '未知';
  const cls = status === 'done' ? 'done' : status === 'error' || status === 'lost' ? 'failed' : status === 'cancelled' ? 'cancelled' : status === 'running' ? 'running' : status === 'dispatched' ? 'dispatched' : 'queued';
  return '<span class="rm-badge rm-' + cls + '">' + esc(label) + '</span>';
}

function remoteProgressHtml(job) {
  const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
  return '<div class="rm-progress"><div class="rm-progress-track"><i style="width:' + percent.toFixed(1) + '%"></i></div><span>' + percent.toFixed(1) + '%</span></div>';
}

function renderRemote() {
  const d = S.remote;
  if (!d) return;
  const st = d.stats || {};
  $('#rmStatWorkers').textContent = String(st.workers_online || 0);
  $('#rmStatWorkersSub').textContent = '共 ' + (st.workers_total || 0) + ' 个';
  $('#rmStatStations').textContent = String(st.stations_online || 0);
  $('#rmStatStationsSub').textContent = '共 ' + (st.stations_total || 0) + ' 个';
  $('#rmStatQueued').textContent = String(st.jobs_queued || 0);
  $('#rmStatRunning').textContent = String(st.jobs_running || 0);
  $('#rmStatDone').textContent = String(st.jobs_done || 0);
  $('#rmStatFailed').textContent = String((st.jobs_error || 0) + (st.jobs_cancelled || 0));
  $('#rmStatFailedSub').textContent = '失败 ' + (st.jobs_error || 0) + ' · 取消 ' + (st.jobs_cancelled || 0);

  // 配对码记录
  const pairings = d.pairings || [];
  $('#rmPairingsBody').innerHTML = pairings.length ? pairings.map(p => {
    const canRevoke = p.status === 'active';
    const ops = [];
    if (canRevoke) ops.push('<button class="btn ghost small danger-text" type="button" data-rm-action="revoke-pairing" data-id="' + esc(String(p.id)) + '">作废</button>');
    else ops.push('<button class="btn ghost small danger-text" type="button" data-rm-action="delete-pairing" data-id="' + esc(String(p.id)) + '">删除</button>');
    return '<tr>' +
      '<td>' + esc(p.purpose_label || p.purpose) + '</td>' +
      '<td>' + (p.label ? esc(p.label) : '<span class="rm-dim">未备注</span>') + '</td>' +
      '<td><span class="rm-badge rm-pair-' + esc(p.status) + '">' + esc(REMOTE_PAIRING_LABELS[p.status] || p.status) + '</span></td>' +
      '<td>' + esc(remoteTime(p.created_at)) + '</td>' +
      '<td>' + esc(remoteTime(p.expires_at)) + '</td>' +
      '<td>' + (p.used_by ? '<code>' + esc(p.used_by) + '</code>' : '<span class="rm-dim">—</span>') + '</td>' +
      '<td>' + ops.join(' ') + '</td>' +
      '</tr>';
  }).join('') : '<tr><td colspan="7" class="rm-empty">还没有生成过配对码</td></tr>';

  // 训练节点
  const workers = d.workers || [];
  renderRemoteWorkerOptions();
  $('#rmWorkersBody').innerHTML = workers.length ? workers.map(w => {
    const caps = w.capabilities || {};
    const capText = [];
    if (caps.gpu) capText.push(esc(String(caps.gpu)));
    if (caps.cuda !== undefined) capText.push(caps.cuda ? 'CUDA' : 'CPU');
    if (caps.trainer) capText.push(esc(String(caps.trainer)));
    if (caps.local_dataset === true) capText.push('本机标注数据集');
    const active = w.enabled && !w.revoked_at;
    const stateHtml = active
      ? '<span class="rm-badge ' + (w.online ? 'rm-done' : 'rm-offline') + '">' + (w.online ? '在线' : '离线') + '</span>'
      : '<span class="rm-badge rm-cancelled">已吊销</span>';
    return '<tr>' +
      '<td><strong>' + esc(w.name) + '</strong><div class="rm-sub">' + esc(w.id) + (w.hostname ? ' · ' + esc(w.hostname) : '') + (w.version ? ' · v' + esc(w.version) : '') + '</div></td>' +
      '<td>' + stateHtml + '</td>' +
      '<td>' + (capText.length ? capText.join(' / ') : '<span class="rm-dim">—</span>') + '</td>' +
      '<td>' + esc(remoteTime(w.last_seen_at)) + '</td>' +
      '<td>' + (active ? '<button class="btn ghost small danger-text" type="button" data-rm-action="revoke-worker" data-id="' + esc(w.id) + '">吊销</button>' : '<button class="btn ghost small danger-text" type="button" data-rm-action="delete-worker" data-id="' + esc(w.id) + '">删除</button>') + '</td>' +
      '</tr>';
  }).join('') : '<tr><td colspan="5" class="rm-empty">还没有训练节点接入</td></tr>';

  // 标注站
  const stations = d.stations || [];
  $('#rmStationsBody').innerHTML = stations.length ? stations.map(s => {
    const active = s.enabled && !s.revoked_at;
    const stateHtml = active
      ? '<span class="rm-badge ' + (s.online ? 'rm-done' : 'rm-offline') + '">' + (s.online ? '在线' : '离线') + '</span>'
      : '<span class="rm-badge rm-cancelled">已吊销</span>';
    return '<tr>' +
      '<td><strong>' + esc(s.name) + '</strong><div class="rm-sub">' + esc(s.id) + (s.hostname ? ' · ' + esc(s.hostname) : '') + (s.version ? ' · v' + esc(s.version) : '') + '</div></td>' +
      '<td>' + stateHtml + '</td>' +
      '<td>' + esc(remoteTime(s.last_seen_at)) + '</td>' +
      '<td>' + (active ? '<button class="btn ghost small danger-text" type="button" data-rm-action="revoke-station" data-id="' + esc(s.id) + '">吊销</button>' : '<button class="btn ghost small danger-text" type="button" data-rm-action="delete-station" data-id="' + esc(s.id) + '">删除</button>') + '</td>' +
      '</tr>';
  }).join('') : '<tr><td colspan="4" class="rm-empty">还没有标注站接入</td></tr>';

  // 训练任务
  const jobs = d.jobs || [];
  $('#rmJobsBody').innerHTML = jobs.length ? jobs.map(j => {
    const epochs = j.epochs || (j.params && j.params.epochs) || 0;
    const canCancel = REMOTE_ACTIVE_JOB.includes(j.status);
    return '<tr' + (j.id === S.remoteJobId ? ' class="rm-row-active"' : '') + '>' +
      '<td><code>' + esc(j.id) + '</code><div class="rm-sub">' + esc(j.dataset_name || '') + (j.dataset_size ? ' · ' + releaseSize(j.dataset_size) : '') + '</div></td>' +
      '<td>' + esc(j.station_name || j.station_id || '—') + '</td>' +
      '<td>' + esc(j.worker_name || (j.worker_id ? j.worker_id : '未分配')) + '</td>' +
      '<td>' + remoteJobStatusBadge(j.status) + (j.cancel_requested && REMOTE_ACTIVE_JOB.includes(j.status) ? '<div class="rm-sub">取消请求中…</div>' : '') + '</td>' +
      '<td>' + remoteProgressHtml(j) + '</td>' +
      '<td>' + esc(String(j.epoch || 0)) + ' / ' + esc(String(epochs)) + '</td>' +
      '<td>' + esc(remoteTime(j.created_at)) + '</td>' +
      '<td class="rm-actions">' +
        '<button class="btn ghost small" type="button" data-rm-action="job-detail" data-id="' + esc(j.id) + '">' + (j.id === S.remoteJobId ? '刷新详情' : '详情') + '</button>' +
        (canCancel ? '<button class="btn ghost small danger-text" type="button" data-rm-action="job-cancel" data-id="' + esc(j.id) + '">取消任务</button>' : '') +
      '</td>' +
      '</tr>';
  }).join('') : '<tr><td colspan="8" class="rm-empty">还没有远程训练任务</td></tr>';

  renderRemoteMonitor(d);
}

function rmFormatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n >= 1073741824) return (n / 1073741824).toFixed(1) + ' GB';
  if (n >= 1048576) return (n / 1048576).toFixed(0) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
  return n.toFixed(0) + ' B';
}

function rmPercentClass(percent) {
  const n = Number(percent);
  if (!Number.isFinite(n)) return 'idle';
  if (n >= 85) return 'hot';
  if (n >= 60) return 'warm';
  return '';
}

function rmMetricHtml(label, percent, detail) {
  const n = Number(percent);
  const valid = Number.isFinite(n);
  const width = valid ? Math.max(0, Math.min(100, n)) : 0;
  const valueText = valid ? n.toFixed(1) + '%' : '—';
  const barCls = rmPercentClass(valid ? n : NaN);
  return '<div class="rm-metric">' +
    '<div class="rm-metric-top"><span>' + esc(label) + '</span><strong>' + esc(valueText) + '</strong></div>' +
    '<div class="rm-meter"><i class="' + barCls + '" style="width:' + width.toFixed(1) + '%"></i></div>' +
    '<div class="rm-sub">' + esc(detail || '') + '</div>' +
    '</div>';
}

function renderRemoteMonitor(d) {
  const box = $('#rmMonitorBody');
  if (!box) return;
  const updatedEl = $('#rmMonitorUpdated');
  const workers = (d && d.workers) || [];
  const active = workers.filter(w => w.enabled && !w.revoked_at && w.online);
  if (updatedEl) updatedEl.textContent = '';
  if (!active.length) {
    box.innerHTML = '<div class="rm-monitor-empty">' + (workers.length ? '当前没有在线的训练节点' : '还没有训练节点接入') + '</div>';
    return;
  }
  box.innerHTML = active.map(w => {
    const res = w.resources && typeof w.resources === 'object' ? w.resources : null;
    const head = '<div class="rm-monitor-head"><div><strong>' + esc(w.name || w.id) + '</strong>' +
      '<div class="rm-sub">' + esc(w.hostname || w.id || '') + '</div></div>' +
      '<span class="rm-badge rm-done">在线</span></div>';
    if (!res || w.resources_stale) {
      const why = !res ? '尚未上报资源数据' : '采样已过期（最近 ' + remoteTime(res.received_at) + '）';
      return '<div class="rm-monitor-item">' + head + '<div class="rm-monitor-note">' + esc(why) + '</div></div>';
    }
    const cpu = res.cpu || {};
    const mem = res.memory || {};
    const gpu = res.gpu || {};
    const devices = Array.isArray(gpu.devices) ? gpu.devices : [];
    const metrics = [
      rmMetricHtml('CPU 占用', cpu.percent, cpu.cores ? cpu.cores + ' 核心' : '处理器占用'),
      rmMetricHtml('内存占用', mem.percent, rmFormatBytes(mem.used) + ' / ' + rmFormatBytes(mem.total))
    ];
    if (devices.length) {
      devices.forEach((dev, idx) => {
        const idxLabel = dev.index !== undefined && dev.index !== null ? dev.index : idx;
        let detail = rmFormatBytes(dev.used) + ' / ' + rmFormatBytes(dev.total) + (dev.name ? ' · ' + dev.name : '');
        const util = Number(dev.utilization);
        if (dev.utilization !== undefined && dev.utilization !== null && Number.isFinite(util)) {
          detail += ' · 利用率 ' + util.toFixed(0) + '%';
        }
        metrics.push(rmMetricHtml('GPU ' + idxLabel + ' 显存占用', dev.percent, detail));
      });
    } else {
      metrics.push('<div class="rm-metric"><div class="rm-metric-top"><span>GPU 显存占用</span><strong>—</strong></div>' +
        '<div class="rm-monitor-note">' + esc(gpu.error ? 'GPU 信息不可用：' + gpu.error : '未检测到 CUDA GPU（nvidia-smi / torch.cuda 均不可用）') + '</div></div>');
    }
    return '<div class="rm-monitor-item">' + head +
      '<div class="rm-monitor-metrics">' + metrics.join('') + '</div>' +
      '<div class="rm-sub rm-monitor-foot">采样时间 ' + esc(remoteTime(res.received_at)) + '</div>' +
      '</div>';
  }).join('');
  if (updatedEl) updatedEl.textContent = '最近刷新 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
}

function renderRemoteJobDetail() {
  const box = $('#rmJobDetail');
  const detail = S.remoteJobDetail;
  if (!detail || !detail.job) {
    box.classList.add('hidden');
    box.innerHTML = '';
    return;
  }
  const job = detail.job;
  const events = detail.events || [];
  const epochs = job.epochs || (job.params && job.params.epochs) || 0;
  const params = job.params || {};
  const result = job.result || null;
  const metrics = job.metrics || null;
  let resultHtml = '';
  if (result) {
    const parts = [];
    if (result.best_weights) parts.push(['最优权重', result.best_weights]);
    if (result.last_weights) parts.push(['末轮权重', result.last_weights]);
    if (result.weights) parts.push(['权重', result.weights]);
    if (result.save_dir) parts.push(['保存目录', result.save_dir]);
    if (result.run_name) parts.push(['运行名称', result.run_name]);
    if (result.model) parts.push(['训练轮次 / 模型', result.model]);
    resultHtml = '<div class="rm-detail-block"><h4>训练结果</h4><dl class="rm-dl">' +
      parts.map(([k, v]) => '<dt>' + esc(k) + '</dt><dd>' + esc(String(v)) + '</dd>').join('') +
      '</dl></div>';
  }
  const rel = result && result.model_release;
  if (rel && typeof rel === 'object') {
    const relStatus = {
      worker_direct_uploading: '训练端直传 GitHub 中',
      worker_direct_failed: '训练端直传失败，回传服务端',
      server_received: '已回传服务端，等待发布',
      server_direct_uploading: '服务端直传 GitHub 中',
      frp_uploading: '通过 Home 线路上传中',
      awaiting_release: '等待发布节点上传 GitHub',
      published: '已发布到 GitHub Release',
      failed: '模型发布失败',
      skipped: '服务端模型发布已跳过',
    }[rel.status] || rel.status || '—';
    const routeText = { worker_direct: '训练端直传 GitHub（旧路线）', server: '回传 Collaboration 服务端', server_direct: '服务端直传 GitHub', frp: 'Home 线路发布' }[rel.route] || '—';
    const releaseUrl = String(rel.release_url || '');
    const safeUrl = /^https:\/\/github\.com\/[^/\s]+\/[^/\s]+\/releases\/tag\/[^\s]+$/.test(releaseUrl) ? releaseUrl : '';
    let relHtml = '<div class="rm-detail-block"><h4>模型保存</h4><dl class="rm-dl">' +
      '<dt>发布状态</dt><dd>' + esc(relStatus) + '</dd>' +
      '<dt>实际线路</dt><dd>' + esc(routeText) + '</dd>';
    if (rel.repository) relHtml += '<dt>目标仓库</dt><dd>' + esc(rel.repository) + '</dd>';
    if (rel.tag) relHtml += '<dt>Release 标签</dt><dd>' + esc(rel.tag) + '</dd>';
    if (rel.asset_name) relHtml += '<dt>权重文件</dt><dd>' + esc(rel.asset_name) + '</dd>';
    if (rel.size) relHtml += '<dt>文件大小</dt><dd>' + esc(releaseSize(rel.size)) + '</dd>';
    if (rel.sha256) relHtml += '<dt>SHA-256</dt><dd><code>' + esc(rel.sha256) + '</code></dd>';
    if (rel.worker_direct_error) relHtml += '<dt>训练端直传失败原因</dt><dd>' + esc(rel.worker_direct_error) + '</dd>';
    if (rel.frp_error) relHtml += '<dt>Home 线路失败原因</dt><dd>' + esc(rel.frp_error) + '</dd>';
    if (rel.server_direct_error) relHtml += '<dt>服务端直传失败原因</dt><dd>' + esc(rel.server_direct_error) + '</dd>';
    if (rel.error) relHtml += '<dt>错误</dt><dd>' + esc(rel.error) + '</dd>';
    const directUrl = safeUrl
      ? ghProxyReleaseDownloadUrl(rel.repository, rel.tag, rel.asset_name)
      : '';
    if (safeUrl) relHtml += '<dt>Release 链接</dt><dd><div class="rm-release-actions">' +
      '<a href="' + esc(safeUrl) + '" target="_blank" rel="noopener">' + esc(safeUrl) + '</a>' +
      (directUrl ? '<a class="btn ghost small rm-proxy-download" href="' + esc(directUrl) + '" target="_blank" rel="noopener noreferrer" title="通过 gh.dpik.top 代理直接下载模型权重">直接下载模型权重 ↓</a>' : '') +
      '</div></dd>';
    relHtml += '</dl></div>';
    resultHtml += relHtml;
  }
  if (metrics) {
    resultHtml += '<div class="rm-detail-block"><h4>最新指标</h4><pre class="rm-pre">' + esc(JSON.stringify(metrics, null, 2)) + '</pre></div>';
  }
  const eventsHtml = events.length ? events.slice().reverse().map(ev => {
    return '<li><span class="rm-event-time">' + esc(remoteTime(ev.ts)) + '</span><span class="rm-event-kind">' + esc(REMOTE_EVENT_LABELS[ev.kind] || ev.kind) + '</span><span class="rm-event-msg">' + esc(ev.message || '') + '</span></li>';
  }).join('') : '<li class="rm-dim">暂无事件</li>';
  box.innerHTML =
    '<div class="rm-detail-head">' +
      '<div><span class="eyebrow">TASK DETAIL</span><h3><code>' + esc(job.id) + '</code> ' + remoteJobStatusBadge(job.status) + '</h3></div>' +
      '<button class="btn ghost small" type="button" data-rm-action="job-close">收起详情</button>' +
    '</div>' +
    '<div class="rm-detail-progress">' + remoteProgressHtml(job) + '<span class="rm-detail-msg">' + esc(job.message || '') + '</span></div>' +
    (job.error ? '<div class="rm-detail-error">' + esc(job.error) + '</div>' : '') +
    '<dl class="rm-dl rm-dl-inline">' +
      '<dt>标注站</dt><dd>' + esc(job.station_name || job.station_id || '—') + '</dd>' +
      '<dt>训练节点</dt><dd>' + esc(job.worker_name || job.worker_id || '未分配') + '</dd>' +
      '<dt>数据集</dt><dd>' + esc(job.dataset_name || '—') + (job.dataset_size ? '（' + esc(releaseSize(job.dataset_size)) + '）' : '') + '</dd>' +
      '<dt>数据集来源</dt><dd>' + (params.dataset_source === 'local' ? '训练端本地已标注数据（YoloTrain 即时切分）' : '上传的数据集 ZIP') + '</dd>' +
      '<dt>训练模式</dt><dd>' + (params.auto_best ? '一键训练到最佳（自动寻优 · 验证集早停 · 最优权重）' : '标准训练') + '</dd>' +
      '<dt>轮次</dt><dd>' + esc(String(job.epoch || 0)) + ' / ' + esc(String(epochs)) + '</dd>' +
      '<dt>模型</dt><dd>' + esc(params.model || '—') + '</dd>' +
      '<dt>设备 / 批大小 / 输入尺寸</dt><dd>' + esc(params.device || '—') + ' / ' + esc(String(params.batch !== undefined ? params.batch : '—')) + ' / ' + esc(String(params.imgsz !== undefined ? params.imgsz : '—')) + '</dd>' +
      '<dt>验证集比例</dt><dd>' + esc(String(params.val_ratio !== undefined ? params.val_ratio : '—')) + '</dd>' +
      '<dt>创建 / 开始 / 结束</dt><dd>' + esc(remoteTime(job.created_at)) + ' / ' + esc(remoteTime(job.started_at)) + ' / ' + esc(remoteTime(job.finished_at)) + '</dd>' +
    '</dl>' +
    resultHtml +
    '<div class="rm-detail-block"><h4>进度事件</h4><ul class="rm-events">' + eventsHtml + '</ul></div>';
  box.classList.remove('hidden');
}

async function loadRemoteJobDetail(jobId, silent) {
  if (!jobId) return;
  const seq = ++S.remoteJobSeq;
  const res = await request('api/admin/remote/jobs/' + encodeURIComponent(jobId));
  if (seq !== S.remoteJobSeq) return;
  if (!res.ok) {
    if (!silent) toast(res.data.error || '读取任务详情失败');
    return;
  }
  S.remoteJobDetail = res.data;
  renderRemoteJobDetail();
}

async function loadRemote(showToast = false) {
  if (!S.user || S.user.role !== 'admin') return false;
  const seq = ++S.remoteSeq;
  const res = await request('api/admin/remote/overview');
  if (seq !== S.remoteSeq || S.view !== 'remote') return false;
  if (!res.ok) {
    toast(res.data.error || '读取远程训练状态失败');
    return false;
  }
  S.remote = res.data;
  renderRemote();
  syncRemoteJobForm();
  if (S.remoteJobId) await loadRemoteJobDetail(S.remoteJobId, true);
  if (showToast) toast('远程训练状态已刷新');
  return true;
}

async function pollRemote() {
  if (!S.user || S.user.role !== 'admin' || S.view !== 'remote' || document.hidden || S.remotePolling) return;
  S.remotePolling = true;
  try {
    await loadRemote(false);
  } finally {
    S.remotePolling = false;
  }
}

async function onRemotePairSubmit(ev) {
  ev.preventDefault();
  if (S.remoteSubmitting) return;
  const btn = $('#rmPairCreateBtn');
  const purpose = $('#rmPairPurpose').value;
  const label = $('#rmPairLabel').value.trim();
  const ttl = parseInt($('#rmPairTtl').value, 10);
  if (!Number.isFinite(ttl) || ttl < 1 || ttl > 60) {
    toast('有效期需为 1–60 分钟');
    return;
  }
  S.remoteSubmitting = true;
  btn.disabled = true;
  btn.textContent = '生成中…';
  try {
    const res = await request('api/admin/remote/pairings', { method: 'POST', body: { purpose, label, ttl_minutes: ttl } });
    if (!res.ok) {
      toast(res.data.error || '生成配对码失败');
      return;
    }
    S.remotePairCode = res.data.code || '';
    $('#rmPairCode').textContent = S.remotePairCode;
    const p = res.data.pairing || {};
    $('#rmPairMeta').textContent = (p.purpose_label || '') + (p.label ? ' · ' + p.label : '') + ' · 有效期至 ' + remoteTime(p.expires_at);
    $('#rmPairResult').classList.remove('hidden');
    toast('配对码已生成，仅显示这一次，请立即复制');
    await loadRemote(false);
  } finally {
    S.remoteSubmitting = false;
    btn.disabled = false;
    btn.textContent = '生成一次性配对码';
  }
}

function syncRemoteJobForm() {
  const source = $('#rmJobDatasetSource').value;
  const wrap = $('#rmJobDatasetWrap');
  const input = $('#rmJobDataset');
  if (!wrap || !input) return;
  wrap.hidden = source !== 'upload';
  input.required = source === 'upload';
  renderRemoteWorkerOptions();
  const hint = $('#rmJobCreateHint');
  if (hint) {
    hint.textContent = source === 'local'
      ? '本机数据集模式仅列出支持该能力的 YoloTrain 训练节点（需在 YoloTrain 网页端点“连接远程训练”）：节点会用其当前已标注图片按 val 比例即时切分后训练；无候选时请先让 YoloTrain 连接远程训练。'
      : '上传数据集 ZIP：支持 YoloTrain 直接导出的标注包（images/ + labels/ + classes.json/classes.txt，训练节点自动切分并生成 data.yaml），也支持含 data.yaml 的数据集包；可指定节点或留空自动分配。';
  }
}

function renderRemoteWorkerOptions() {
  const sel = $('#rmJobWorker');
  if (!sel) return;
  const sourceEl = $('#rmJobDatasetSource');
  const source = sourceEl ? sourceEl.value : 'local';
  const workers = (S.remote && S.remote.workers) || [];
  const canLocal = w => w.capabilities && w.capabilities.local_dataset === true;
  const cur = sel.value;
  const candidates = workers
    .filter(w => w.enabled && !w.revoked_at && (source !== 'local' || canLocal(w)))
    .slice()
    .sort((a, b) => (b.online ? 1 : 0) - (a.online ? 1 : 0));
  const placeholder = source === 'local'
    ? '请选择 YoloTrain 训练节点（支持本机标注数据）'
    : '自动分配（上传数据集模式）';
  sel.innerHTML = '<option value="">' + placeholder + '</option>' + candidates.map(w => {
    const gpu = (w.capabilities && (w.capabilities.gpu || w.capabilities.gpu_name)) || '';
    return '<option value="' + esc(w.id) + '">' + esc(w.name) + (gpu ? ' · ' + esc(gpu) : '') + (w.online ? ' · 在线' : ' · 离线') + (canLocal(w) ? ' · 支持本机数据集' : '') + '</option>';
  }).join('');
  if (cur && candidates.some(w => w.id === cur)) sel.value = cur;
  else if (candidates.length) sel.value = candidates[0].id;
  sel.disabled = source === 'local' && !candidates.length;
}

async function submitRemoteJob(autoBest) {
  if (S.remoteJobSubmitting) return;
  const source = $('#rmJobDatasetSource').value;
  const workerId = $('#rmJobWorker').value;
  if (source === 'local' && !workerId) {
    toast('使用训练端本地数据集时请先选择 YoloTrain 训练节点');
    return;
  }
  const params = {
    dataset_source: source,
    epochs: parseInt($('#rmJobEpochs').value, 10),
    imgsz: parseInt($('#rmJobImgsz').value, 10),
    batch: parseInt($('#rmJobBatch').value, 10),
    device: ($('#rmJobDevice').value || '0').trim(),
    val_ratio: parseFloat($('#rmJobVal').value),
    model: ($('#rmJobModel').value || 'yolo26n.pt').trim(),
    auto_best: !!autoBest
  };
  if (!Number.isFinite(params.epochs) || !Number.isFinite(params.imgsz) || !Number.isFinite(params.batch) || !Number.isFinite(params.val_ratio)) {
    toast('请检查训练参数：epochs / imgsz / batch / val 比例需为数字');
    return;
  }
  const fd = new FormData();
  fd.append('params', JSON.stringify(params));
  if (workerId) fd.append('worker_id', workerId);
  if (source === 'upload') {
    const file = $('#rmJobDataset').files[0];
    if (!file) { toast('请选择数据集 ZIP 文件'); return; }
    fd.append('dataset', file);
  }
  const btn = $('#rmJobCreateBtn');
  const autoBtn = $('#rmJobAutoBestBtn');
  S.remoteJobSubmitting = true;
  btn.disabled = true;
  if (autoBtn) autoBtn.disabled = true;
  if (autoBest && autoBtn) autoBtn.textContent = source === 'upload' ? '上传并寻优中…' : '寻优下发中…';
  else btn.textContent = source === 'upload' ? '上传并下发中…' : '下发中…';
  try {
    const res = await request('api/admin/remote/jobs', { method: 'POST', body: fd });
    if (!res.ok) {
      toast(res.data.error || '下发训练任务失败');
      return;
    }
    const job = res.data.job || {};
    toast((autoBest ? '自动寻优任务已下发：' : '训练任务已下发：') + (job.id || ''), 4000);
    $('#rmJobDataset').value = '';
    S.remoteJobId = job.id || '';
    if (S.remoteJobId) await loadRemoteJobDetail(S.remoteJobId, true);
    await loadRemote(false);
  } finally {
    S.remoteJobSubmitting = false;
    btn.disabled = false;
    btn.textContent = '下发训练任务';
    if (autoBtn) {
      autoBtn.disabled = false;
      autoBtn.textContent = '一键训练到最佳';
    }
  }
}

function onRemoteJobSubmit(ev) {
  ev.preventDefault();
  return submitRemoteJob(false);
}

function onRemoteAutoBestClick() {
  return submitRemoteJob(true);
}

async function copyRemotePairCode() {
  const code = S.remotePairCode;
  if (!code) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(code);
      toast('配对码已复制');
      return;
    }
  } catch (err) { /* 回退到 execCommand */ }
  const ta = document.createElement('textarea');
  ta.value = code;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
  document.body.removeChild(ta);
  toast(ok ? '配对码已复制' : '复制未成功，请手动选择配对码复制');
}

// 远程训练管理端统一使用页面内确认弹窗：Firefox 原生 window.confirm 被勾选
// “禁止此页面创建更多对话框”后会静默返回 false，导致“点删除没反应”。
function rmConfirm(message, options = {}) {
  return new Promise(resolve => {
    const old = document.getElementById('rmConfirmModal');
    if (old) old.remove();
    const modal = document.createElement('div');
    modal.id = 'rmConfirmModal';
    modal.className = 'rm-confirm-modal';
    modal.innerHTML =
      '<section class="rm-confirm-dialog" role="alertdialog" aria-modal="true" aria-labelledby="rmConfirmTitle" aria-describedby="rmConfirmMsg">' +
        '<div class="rm-confirm-head">' +
          '<h3 id="rmConfirmTitle">' + esc(options.title || '请确认操作') + '</h3>' +
          '<p id="rmConfirmMsg" class="rm-confirm-msg"></p>' +
        '</div>' +
        '<div class="rm-confirm-actions">' +
          '<button type="button" class="btn ghost" data-rm-confirm="cancel">' + esc(options.cancelText || '取消') + '</button>' +
          '<button type="button" class="btn danger" data-rm-confirm="ok">' + esc(options.confirmText || '确定') + '</button>' +
        '</div>' +
      '</section>';
    modal.querySelector('#rmConfirmMsg').textContent = message;
    let done = false;
    const finish = ok => {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', onKey, true);
      modal.remove();
      resolve(ok);
    };
    const onKey = ev => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        finish(false);
      }
    };
    modal.addEventListener('click', ev => {
      if (ev.target === modal) {
        finish(false);
        return;
      }
      const btn = ev.target.closest('[data-rm-confirm]');
      if (!btn) return;
      finish(btn.dataset.rmConfirm === 'ok');
    });
    document.addEventListener('keydown', onKey, true);
    document.body.appendChild(modal);
    const okBtn = modal.querySelector('[data-rm-confirm="ok"]');
    if (okBtn) okBtn.focus();
  });
}

async function onRemoteClick(ev) {
  const btn = ev.target.closest('[data-rm-action]');
  if (!btn) return;
  const action = btn.dataset.rmAction;
  const id = btn.dataset.id || '';
  if (action === 'copy-pair') {
    await copyRemotePairCode();
  } else if (action === 'revoke-pairing') {
    if (!await rmConfirm('确定作废这个配对码？作废后设备将无法再用它注册。')) return;
    const res = await request('api/admin/remote/pairings/' + encodeURIComponent(id) + '/revoke', { method: 'POST' });
    toast(res.ok ? '配对码已作废' : (res.data.error || '作废失败'));
    await loadRemote(false);
  } else if (action === 'delete-pairing') {
    if (!await rmConfirm('确定彻底删除这条配对码记录？删除后无法恢复。')) return;
    const res = await request('api/admin/remote/pairings/' + encodeURIComponent(id), { method: 'DELETE' });
    toast(res.ok ? '配对码记录已删除' : (res.data.error || '删除失败'));
    await loadRemote(false);
  } else if (action === 'revoke-worker') {
    if (!await rmConfirm('确定吊销这个训练节点？吊销后该节点的凭证立即失效，已派发但未开始的任务会退回队列。')) return;
    const res = await request('api/admin/remote/workers/' + encodeURIComponent(id) + '/revoke', { method: 'POST' });
    toast(res.ok ? '训练节点已吊销' : (res.data.error || '吊销失败'));
    await loadRemote(false);
  } else if (action === 'delete-worker') {
    if (!await rmConfirm('确定彻底删除这个已吊销的训练节点？历史任务会保留，但不再关联该节点。')) return;
    const res = await request('api/admin/remote/workers/' + encodeURIComponent(id), { method: 'DELETE' });
    toast(res.ok ? '训练节点记录已删除' : (res.data.error || '删除失败'));
    await loadRemote(false);
  } else if (action === 'revoke-station') {
    if (!await rmConfirm('确定吊销这个标注站？吊销后该标注站无法再连接或查询任务，排队中的任务会被取消。')) return;
    const res = await request('api/admin/remote/stations/' + encodeURIComponent(id) + '/revoke', { method: 'POST' });
    toast(res.ok ? '标注站已吊销' : (res.data.error || '吊销失败'));
    await loadRemote(false);
  } else if (action === 'delete-station') {
    if (!await rmConfirm('确定彻底删除这个已吊销的标注站？该站名下全部历史任务及事件记录也会一并删除，且无法恢复。')) return;
    const res = await request('api/admin/remote/stations/' + encodeURIComponent(id), { method: 'DELETE' });
    toast(res.ok ? '标注站记录已删除' : (res.data.error || '删除失败'));
    if (res.ok) {
      S.remoteJobId = '';
      S.remoteJobDetail = null;
      renderRemoteJobDetail();
    }
    await loadRemote(false);
  } else if (action === 'job-detail') {
    S.remoteJobId = id;
    S.remoteJobDetail = null;
    renderRemoteJobDetail();
    await loadRemoteJobDetail(id, false);
    renderRemote();
  } else if (action === 'job-close') {
    S.remoteJobId = '';
    S.remoteJobDetail = null;
    S.remoteJobSeq++;
    renderRemoteJobDetail();
    renderRemote();
  } else if (action === 'job-cancel') {
    if (!await rmConfirm('确定取消这个训练任务？排队中的任务会立即取消，训练中的任务会在节点下次心跳后停止。')) return;
    const res = await request('api/admin/remote/jobs/' + encodeURIComponent(id) + '/cancel', { method: 'POST' });
    toast(res.ok ? '取消请求已发送' : (res.data.error || '取消失败'));
    await loadRemote(false);
  }
}

function bindEvents() {
  $('#loginTab').addEventListener('click', () => setAuthMode('login'));
  $('#registerTab').addEventListener('click', () => setAuthMode('register'));
  $('#authForm').addEventListener('submit', handleAuthSubmit);
  $('#logoutBtn').addEventListener('click', logout);
  $('#workbenchTab').addEventListener('click', () => { if (S.view !== 'workbench') showView('workbench'); });
  $('#adminTab').addEventListener('click', () => { if (S.view !== 'admin') showView('admin'); });
  $('#trashTab').addEventListener('click', () => { if (S.view !== 'trash') showView('trash'); });
  $('#monitorTab').addEventListener('click', () => { if (S.view !== 'monitor') showView('monitor'); });
  $('#remoteTab').addEventListener('click', () => { if (S.view !== 'remote') showView('remote'); });
  $('#rmRefreshBtn').addEventListener('click', () => loadRemote(true));
  $('#rmPairForm').addEventListener('submit', onRemotePairSubmit);
  $('#rmJobForm').addEventListener('submit', onRemoteJobSubmit);
  const autoBestBtn = $('#rmJobAutoBestBtn');
  if (autoBestBtn) autoBestBtn.addEventListener('click', onRemoteAutoBestClick);
  $('#rmJobDatasetSource').addEventListener('change', syncRemoteJobForm);
  $('#remoteView').addEventListener('click', onRemoteClick);
  $('#monitorRefreshBtn').addEventListener('click', () => refreshMonitor(true));
  document.querySelectorAll('.monitor-range-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const range = btn.dataset.monitorRange;
      if (!MONITOR_RANGE_LABELS[range] || S.monitorRange === range) return;
      S.monitorRange = range;
      S.monitorHistory = null;
      S.monitorHistoryError = '';
      document.querySelectorAll('.monitor-range-btn').forEach(b => b.classList.toggle('active', b === btn));
      renderMonitorStatus();
      loadMonitorHistory();
    });
  });
  $('#trashBackBtn').addEventListener('click', () => { if (S.view !== 'admin') showView('admin'); });
  $('#trashRefreshBtn').addEventListener('click', async () => {
    const [adminOk, trashOk] = await Promise.all([loadAdmin(), loadTrash()]);
    if (adminOk && trashOk) toast('回收池已刷新');
  });
  $('#clearTrashBtn').addEventListener('click', clearTrash);
  $('#trashGrid').addEventListener('click', onImageAction);
  $('#trashPreviewClose').addEventListener('click', closeTrashPreview);
  $('#trashPreviewDelete').addEventListener('click', () => {
    const im = S.adminTrash.find(x => x.id === S.trashPreviewId);
    if (im) purgeTrashedImage(im, $('#trashPreviewDelete'));
  });
  $('#trashPreviewModal').addEventListener('click', ev => {
    if (ev.target === ev.currentTarget) closeTrashPreview();
  });

  $('#claimForm').addEventListener('submit', ev => { ev.preventDefault(); claimImages(); });
  $('#claimMinus').addEventListener('click', () => {
    const el = $('#claimCount');
    el.value = Math.max(1, (parseInt(el.value, 10) || 1) - 1);
  });
  $('#claimPlus').addEventListener('click', () => {
    const el = $('#claimCount');
    el.value = Math.min(500, (parseInt(el.value, 10) || 0) + 1);
  });
  document.querySelectorAll('.filter-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      S.filter = btn.dataset.filter;
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.toggle('active', b === btn));
      renderImageList();
    });
  });
  $('#saveBtn').addEventListener('click', async () => {
    if (!S.curId) return;
    const ok = await flushSave();
    toast(ok ? '已保存' : '保存未完成，请查看提示');
  });
  $('#releaseBtn').addEventListener('click', releaseCurrent);
  $('#trashBtn').addEventListener('click', moveCurrentToTrash);

  $('#adminRefreshBtn').addEventListener('click', async () => {
    if (await loadAdmin()) toast('数据已刷新');
  });
  $('#exportZipBtn').addEventListener('click', () => exportZip('direct'));
  $('#releaseFrpBtn').addEventListener('click', () => exportZip('frp'));
  $('#releaseDownloadBtn').addEventListener('click', () => exportZip('download'));
  $('#createUserForm').addEventListener('submit', createUser);
  $('#usersTable').addEventListener('click', onUserAction);
  $('#adminImagesTable').addEventListener('click', onImageAction);
  $('#saveClassesBtn').addEventListener('click', saveClasses);
  $('#resetPoolBtn').addEventListener('click', resetPool);
  $('#clearPoolBtn').addEventListener('click', clearResourcePool);
  $('#adminImageFilter').addEventListener('change', async ev => {
    S.adminImageFilter = ev.target.value;
    S.adminImagePage = 1;
    await loadAdmin();
  });
  $('#adminImagePageSize').addEventListener('change', async ev => {
    S.adminImagePageSize = Number(ev.target.value);
    S.adminImagePage = 1;
    await loadAdmin();
  });
  $('#adminImagesFirst').addEventListener('click', () => goAdminImagePage(1));
  $('#adminImagesPrev').addEventListener('click', () => {
    if (S.admin) goAdminImagePage(S.admin.pagination.page - 1);
  });
  $('#adminImagesNext').addEventListener('click', () => {
    if (S.admin) goAdminImagePage(S.admin.pagination.page + 1);
  });
  $('#adminImagesLast').addEventListener('click', () => {
    if (S.admin) goAdminImagePage(S.admin.pagination.total_pages);
  });
  $('#fileInput').addEventListener('change', ev => { uploadFiles(ev.target.files); });
  const dz = $('#dropZone');
  ['dragenter', 'dragover'].forEach(name => dz.addEventListener(name, ev => { ev.preventDefault(); ev.stopPropagation(); dz.classList.add('dragover'); }));
  ['dragleave', 'dragend'].forEach(name => dz.addEventListener(name, ev => { ev.preventDefault(); ev.stopPropagation(); dz.classList.remove('dragover'); }));
  dz.addEventListener('drop', ev => {
    ev.preventDefault();
    ev.stopPropagation();
    dz.classList.remove('dragover');
    if (ev.dataTransfer && ev.dataTransfer.files) uploadFiles(ev.dataTransfer.files);
  });
  window.addEventListener('dragover', ev => ev.preventDefault());
  window.addEventListener('drop', ev => ev.preventDefault());
}

async function boot() {
  bindEvents();
  setInterval(pollSummary, 4000);
  setInterval(pollMonitor, 5000);
  setInterval(pollRelease, 2000);
  setInterval(pollRemote, REMOTE_POLL_MS);
  const res = await request('api/me');
  if (res.ok && res.data.authenticated) {
    S.user = res.data.user;
    S.csrf = res.data.csrf;
    await enterApp();
  } else {
    showAuth('login');
  }
}

boot();
