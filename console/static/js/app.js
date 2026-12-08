/* ============================================================
   app.js —— 控制台外壳：导航、路由、页头、全局刷新
   ============================================================ */

import { api, esc, h, toast, toastError, store, initModal } from './core.js';

import overview from './pages/overview.js';
import accounts from './pages/accounts.js';
import usage from './pages/usage.js';
import agent from './pages/agent.js';
import keys from './pages/keys.js';
import images from './pages/images.js';
import logs from './pages/logs.js';

const ROUTES = [
  { id: 'overview', label: '概览', en: 'Overview', page: overview },
  { id: 'accounts', label: '账号池', en: 'Accounts', page: accounts },
  { id: 'usage', label: '用量', en: 'Traffic', page: usage },
  { id: 'agent', label: 'Agent', en: 'Agents', page: agent },
  { id: 'images', label: '图片', en: 'Images', page: images },
  { id: 'keys', label: '密钥', en: 'Keys', page: keys },
  { id: 'logs', label: '日志', en: 'Logs', page: logs },
];

const view = document.getElementById('view');
const nav = document.getElementById('nav');
const titleEl = document.getElementById('page-title');
const subEl = document.getElementById('page-sub');
const stampEl = document.getElementById('stamp');

let current = null;      // 当前路由对象
let cleanup = null;      // 当前页面的清理函数

/* ---------------- 导航 ---------------- */

function buildNav() {
  nav.innerHTML = '';
  ROUTES.forEach((r) => {
    const a = h(
      `<a class="nav-item" href="#/${r.id}" data-route="${r.id}">
        <span class="nav-chan" aria-hidden="true"></span>
        <span class="nav-label">${esc(r.label)}</span>
        <span class="nav-en">${esc(r.en)}</span>
      </a>`
    );
    nav.appendChild(a);
  });
}

function markNav(id) {
  nav.querySelectorAll('.nav-item').forEach((el) => {
    el.classList.toggle('is-active', el.dataset.route === id);
    if (el.dataset.route === id) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
}

/* ---------------- 路由 ---------------- */

function routeParts() {
  return (location.hash || '')
    .replace(/^#\/?/, '')
    .split(/[?#]/)[0]
    .split('/')
    .filter(Boolean);
}

function routeId() {
  const head = routeParts()[0] || '';
  // 「路由」页已删；旧的 #/trace、#/routing 书签别再落空，统一回概览
  if (head === 'trace' || head === 'routing') return 'overview';
  if (head === 'settings') return 'logs';   // 这一页从「设置」改名成「日志」
  // 模型 / 接线在 2026-11-30 并进 Agent，老书签照旧能用
  if (head === 'models' || head === 'wiring') return 'agent';
  return ROUTES.some((r) => r.id === head) ? head : 'overview';
}

/** 老地址 → 新地址，只改栏地址不重画（#/models → #/agent/models 等）。 */
function normalizeHash() {
  const parts = routeParts();
  const head = parts[0];
  let next = '';
  if (head === 'models') next = '#/agent/models';
  else if (head === 'wiring') next = '#/agent/agents';
  else if (head === 'agent' && parts.length < 2) next = '#/agent/agents';
  if (!next) return;
  try { history.replaceState(null, '', next); } catch (_) {}
}

async function renderRoute() {
  normalizeHash();          // 老地址在这里就地改写（replaceState 不会再触发 hashchange）
  const id = routeId();
  const r = ROUTES.find((x) => x.id === id);

  if (cleanup) { try { cleanup(); } catch (_) {} cleanup = null; }
  current = r;
  markNav(id);

  titleEl.textContent = r.label;
  subEl.textContent = r.page.sub || '';
  document.title = `${r.label} · Marvis Proxy`;

  view.classList.add('is-loading');
  stampEl.textContent = '读取中';
  // 手机上接口要几百毫秒到几秒，先把旧内容留着（淡出），没有旧内容就铺一层骨架，
  // 否则切页时就是一片空白，看着像坏了。
  let skeleton = null;
  if (!view.firstElementChild) {
    skeleton = h(`<div class="skeleton">
      <i></i><i></i><i></i>
    </div>`);
    view.appendChild(skeleton);
  } else {
    view.classList.add('is-stale');
  }

  try {
    const result = await r.page.render();
    view.classList.remove('is-stale');
    view.innerHTML = '';
    if (result && result.node) view.appendChild(result.node);
    if (result && result.cleanup) cleanup = result.cleanup;
    // 图表要在进 DOM 之后才能量到真实宽度，标签才不会被拉变形
    if (result && result.onMount) result.onMount();
  } catch (e) {
    view.innerHTML = '';
    view.appendChild(h(
      `<div class="notice is-bad">
        <strong>这一页没能读出来。</strong><br>
        ${esc(e && e.message ? e.message : String(e))}
      </div>`
    ));
    toastError(e);
  } finally {
    if (skeleton && skeleton.parentNode) skeleton.remove();
    view.classList.remove('is-stale', 'is-loading');
    stampEl.textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
  }
}

/* ---------------- 全局刷新 ---------------- */

async function refresh() {
  await renderRoute();
}

/* ---------------- 管理令牌 ---------------- */

function initToken() {
  // 左下角不再放令牌输入框；服务端真要令牌时再弹一次，填完写进 localStorage。
  window.addEventListener('marvis:unauthorized', () => {
    const cur = store.adminToken;
    const t = window.prompt('服务端要管理令牌（config.json 里的 admin_token）：', cur || '');
    if (t === null) return;
    store.adminToken = t.trim();
    toast(store.adminToken ? '令牌已保存，正在重新读取' : '令牌已清除', 'good');
    refresh();
  });
}

/* ---------------- 启动 ---------------- */

function boot() {
  buildNav();
  initModal();
  initToken();

  document.getElementById('btn-reload').addEventListener('click', () => {
    refresh();
    toast('已重新读取');
  });

  window.addEventListener('hashchange', renderRoute);

  renderRoute();
}

boot();
