/* ============================================================
   core.js —— 接口访问、格式化、DOM 与图形基元
   ============================================================ */

const TOKEN_KEY = 'marvis.admin_token';
const CLIENT_KEY = 'marvis.client_key';

export const store = {
  get adminToken() { return localStorage.getItem(TOKEN_KEY) || ''; },
  set adminToken(v) { v ? localStorage.setItem(TOKEN_KEY, v) : localStorage.removeItem(TOKEN_KEY); },
  get clientKey() { return localStorage.getItem(CLIENT_KEY) || ''; },
  set clientKey(v) { v ? localStorage.setItem(CLIENT_KEY, v) : localStorage.removeItem(CLIENT_KEY); },
};

/* ---------------- 接口 ---------------- */

class ApiError extends Error {
  constructor(status, message, payload) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}
export { ApiError };

async function request(method, path, body, extraHeaders) {
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (store.adminToken) headers['X-Admin-Token'] = store.adminToken;
  Object.assign(headers, extraHeaders || {});
  let res;
  try {
    res = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    throw new ApiError(0, '连不上服务：' + (e && e.message ? e.message : '网络错误'), null);
  }

  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch (_) { data = { raw: text }; }
  }
  if (!res.ok) {
    const msg = (data && (data.error || data.message)) || ('HTTP ' + res.status);
    if (res.status === 401) {
      window.dispatchEvent(new CustomEvent('marvis:unauthorized'));
    }
    throw new ApiError(res.status, typeof msg === 'string' ? msg : JSON.stringify(msg), data);
  }
  return data;
}

export const api = {
  get: (path, headers) => request('GET', path, undefined, headers),
  // body 传 undefined = 完全不发请求体。
  // 有些服务端分支压根不读 body（备份/清理/key 动作），发了也白丢。
  post: (path, body, headers) => request('POST', path, body, headers),
  // 取二进制（图片）：<img src> 带不了鉴权头，先 fetch 成 blob 再换 object URL。
  async blob(path, headers) {
    const h = Object.assign({}, headers || {});
    if (store.adminToken) h['X-Admin-Token'] = store.adminToken;
    let res;
    try {
      res = await fetch(path, { headers: h });
    } catch (e) {
      throw new ApiError(0, '连不上服务：' + (e && e.message ? e.message : '网络错误'), null);
    }
    if (!res.ok) {
      if (res.status === 401) window.dispatchEvent(new CustomEvent('marvis:unauthorized'));
      let msg = 'HTTP ' + res.status;
      try { const d = await res.json(); msg = d.error || d.message || msg; } catch (_) { /* 非 JSON */ }
      throw new ApiError(res.status, msg, null);
    }
    return URL.createObjectURL(await res.blob());
  },
};

/* ---------------- 文本安全 ---------------- */

export function esc(v) {
  if (v === null || v === undefined) return '';
  return String(v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/* ---------------- 格式化 ---------------- */

export function fmtInt(v) {
  const n = Number(v) || 0;
  return n.toLocaleString('en-US');
}

export function fmtCompact(v) {
  const n = Number(v) || 0;
  const a = Math.abs(n);
  if (a >= 1e9) return (n / 1e9).toFixed(a >= 1e10 ? 0 : 1).replace(/\.0$/, '') + 'B';
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 0 : 1).replace(/\.0$/, '') + 'M';
  if (a >= 1e3) return (n / 1e3).toFixed(a >= 1e4 ? 0 : 1).replace(/\.0$/, '') + 'K';
  return String(Math.round(n));
}

/* 中文万/亿单位：token 量级按「万」显示，和额度的 1000万 同一把尺子。
   1e4 以下原样给整数；1e4–1e6 一位小数；1e6 以上取整；1e8 起换「亿」。 */
export function fmtWan(v) {
  const n = Number(v) || 0;
  const a = Math.abs(n);
  /* 数字和单位之间夹一个零宽的 WORD JOINER（U+2060），窄卡片里不会把「2063 / 万」拆行 */
  if (a >= 1e8) return (n / 1e8).toFixed(a >= 1e9 ? 0 : 1).replace(/\.0$/, '') + '\u2060亿';
  if (a >= 1e4) return (n / 1e4).toFixed(a >= 1e6 ? 0 : 1).replace(/\.0$/, '') + '\u2060万';
  return String(Math.round(n));
}

/* token 的细粒度中文单位：万取整、亿保留两位（1.008 亿 → 1.01亿），用于用量页所有 token 数值 */
export function fmtTok(v) {
  const n = Number(v) || 0;
  const a = Math.abs(n);
  if (a >= 1e8) return (n / 1e8).toFixed(2).replace(/\.?0+$/, '') + '\u2060亿';
  if (a >= 1e4) return Math.round(n / 1e4) + '\u2060万';
  return String(Math.round(n));
}

/* 额度点：上游计费的「点」（钱包 used_tokens），与 token 是两把尺子，不能相加。
   数字走 fmtWan（1e4–1e6 保留一位小数：32,469 → 3.2万），单位固定「点」——
   点的量级比 token 小，用 fmtTok 的整数万会把一张图 3.2 万显示成「3万」。
   页面上一律用它，别再出现「token」当消耗单位。 */
export function fmtPts(v) {
  return fmtWan(v) + '点';
}

/* 只带数字不带单位，给表头已标「（点）」的表格用 */
export function fmtPtsNum(v) {
  return fmtWan(v);
}

/* 点位单元格文案：有数就给数；改造前补记的行没有数（上游不回、也无法回溯量），
   写「未记录」；上线后正在等钱包回填的才叫「待入账」。 */
export function ptsCell(it) {
  const v = Number(it && it.points);
  if (Number.isFinite(v) && v > 0) return fmtPtsNum(v);
  const d = (it && it.detail) || '';
  return d.indexOf('历史补记') >= 0 ? '未记录' : '待入账';
}

export function fmtMs(v) {
  const n = Number(v) || 0;
  if (n <= 0) return '0';
  if (n < 1000) return Math.round(n) + 'ms';
  if (n < 60000) return (n / 1000).toFixed(n < 10000 ? 2 : 1) + 's';
  return (n / 60000).toFixed(1) + 'm';
}

export function fmtPct(v, digits) {
  const n = Number(v) || 0;
  return n.toFixed(digits === undefined ? 1 : digits) + '%';
}

export function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  const p = (x) => String(x).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/* 账号显示序号：只给界面看，和数据库 id 无关。
   规则 = 当前在池的账号按 id 升序排第几（1..N）。新加的号自动排到末尾；
   删掉一个号，它后面的号会前移一位。真实 id 留在 title 里，接口与日志照旧用 id。 */
export function accSeqMap(list) {
  const m = new Map();
  (list || []).slice()
    .sort((a, b) => (Number(a.id) || 0) - (Number(b.id) || 0))
    .forEach((a, i) => m.set(Number(a.id), i + 1));
  return m;
}

/* 从后端给的 "#8" 里取出数字 id（trace 只回 acc_no，不回 account_id） */
export function accIdOf(label) {
  const m = String(label || '').match(/(\d+)/);
  return m ? Number(m[1]) : 0;
}

export function seqNo(map, id, fallback) {
  const n = map && map.get(Number(id));
  return n ? '#' + n : (fallback || '');
}

export function fmtIsoShort(iso) {
  /* 服务端给的是 "2026-11-30T18:37:50+0800" 这种带时区的字符串。
     卡片上只留「11-30 18:37」，按字符串切，不转时区（它已经是本机时区）。
     空值返回空串（调用方本来就只在有值时调用，别多出一个「—」）。 */
  return String(iso || '').slice(5, 16).replace('T', ' ');
}

export function fmtAgo(ts) {
  if (!ts) return '从未';
  const d = Number(ts) * 1000 - Date.now();
  // 服务器和浏览器之间差个几秒很常见。刚刚发生过的事被写成「35 秒后」是显示错误，
  // 不是事实——这种情况一律按「刚刚」报，别把时钟差说给用户看。
  if (d < 0 && d > -120000) return '刚刚';
  const abs = Math.abs(d);
  // d = 时间戳 - 现在：正数才是「未来」。以前这里写成 d < 0，把已经发生的事全报成
  // 「N 后」（账号池/密钥页的「3天后」就是这么来的），只有落在 120 秒内被上一行拦成「刚刚」。
  const fut = d > 0;
  const s = Math.round(abs / 1000);
  const mk = (n, unit) => (fut ? n + unit + '后' : n + unit + '前');
  if (s < 60) return mk(s, '秒');
  const m = Math.round(s / 60);
  if (m < 60) return mk(m, '分钟');
  const h = Math.round(m / 60);
  if (h < 24) return mk(h, '小时');
  return mk(Math.round(h / 24), '天');
}

/* ---------------- DOM ---------------- */

/** 由 HTML 字符串建节点（模板片段） */
export function h(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

export function on(root, selector, event, handler) {
  root.addEventListener(event, (e) => {
    const t = e.target.closest(selector);
    if (t && root.contains(t)) handler(e, t);
  });
}

/* ---------------- 吐司 ---------------- */

export function toast(msg, kind) {
  const stack = document.getElementById('toasts');
  if (!stack) return;
  const el = h(`<div class="toast${kind ? ' is-' + kind : ''}">${esc(msg)}</div>`);
  stack.appendChild(el);
  setTimeout(() => {
    el.classList.add('is-out');
    setTimeout(() => el.remove(), 240);
  }, kind === 'bad' ? 6200 : 3200);
}

// 服务端返回的 code → 人话 + 下一步该干嘛。只说「失败」等于没说，用户还得自己猜。
const ERROR_HINTS = {
  admin_required: '控制台需要管理口令，请在页面里填入 Admin Token',
  account_busy: '在岗账号并发已满，等几秒再试；客户端会自动退避',
  current_account_unavailable: '在岗账号已失效，去「账号池」切到可用账号，或重新加号',
  no_account: '账号池里没有一个可用账号，先去「账号池」加号',
  no_models: '还没读到 models.json（或文件坏了），检查项目根目录',
  model_not_found: '模型名不在 models.json 里，核对客户端填的 model',
  image_queue_full: '生图队列排满了，等当前任务跑完再提交',
  invalid_size: '图片尺寸不合法，参考 models.json 里的 size 列表',
  risk_paused: '上游风控熔断中，暂时不发请求；等冷却结束或换号再试',
  upstream_unreachable: '连不上上游（马维斯），检查手机网络和代理',
  bad_upstream: '上游返回了看不懂的内容，稍后重试并看日志',
  previous_response_not_found: '会话已过期（服务重启会清空），请把完整 input 重发一次',
  response_not_found: '这个 response id 不存在（只保留最近若干轮）',
  invalid_api_key: 'API Key 不对或被停用了，去「密钥」页复制一把新的',
  wire_error: '接线失败，检查目标客户端目录是否存在、是否可写',
};

export function humanError(e) {
  const p = (e && e.payload) || {};
  const code = p.code || p.error_code || '';
  const base = e && e.message ? e.message : String(e);
  const hint = ERROR_HINTS[code];
  if (hint) return base + ' — ' + hint;
  if (code && typeof p.error === 'string' && p.error !== base) return base + '（' + code + '）';
  return base;
}

export function toastError(e) {
  toast(humanError(e), 'bad');
}

/* ---------------- 弹窗 ---------------- */

export function openModal({ title, body, actions }) {
  const root = document.getElementById('modal-root');
  document.getElementById('modal-title').textContent = title;
  const bodyEl = document.getElementById('modal-body');
  bodyEl.innerHTML = '';
  bodyEl.appendChild(typeof body === 'string' ? h(`<div>${body}</div>`) : body);

  const footEl = document.getElementById('modal-foot');
  footEl.innerHTML = '';
  (actions || []).forEach((a) => {
    const b = h(`<button class="btn ${a.kind || 'btn-ghost'}" type="button">${esc(a.label)}</button>`);
    b.addEventListener('click', () => a.onClick && a.onClick(b));
    footEl.appendChild(b);
  });

  root.hidden = false;
  const focusable = root.querySelector('input, textarea, select, button');
  if (focusable) setTimeout(() => focusable.focus(), 40);
  return { root, bodyEl, footEl };
}

export function closeModal() {
  const root = document.getElementById('modal-root');
  if (root) root.hidden = true;
}

export function initModal() {
  const root = document.getElementById('modal-root');
  root.addEventListener('click', (e) => {
    if (e.target.dataset && e.target.dataset.close) closeModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !root.hidden) closeModal();
  });
}

/* ---------------- 复制 ---------------- */

export async function copyText(text, label) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    toast((label || '内容') + '已复制', 'good');
    return true;
  } catch (e) {
    toast('复制失败，手动选中吧', 'bad');
    return false;
  }
}

export function copyBox(text, label) {
  const el = h(
    `<div class="copybox"><code>${esc(text)}</code>` +
    `<button type="button">复制</button></div>`
  );
  el.querySelector('button').addEventListener('click', () => copyText(text, label));
  return el;
}

/* ---------------- 分段控件 ---------------- */

/**
 * Magpie 式分段控件：一条凹槽轨道 + 一枚会滑动的纸片拇指。
 * 整块换色看不出「滑到哪一格」，拇指自己走过去，手才跟得上。
 * @param {{v:string|number,label:string}[]} items
 * @param {string|number} value 初始值
 * @param {(v:string)=>void} onChange
 */
export function segmented(items, value, onChange) {
  const root = h(`<div class="seg" role="tablist"></div>`);
  const thumb = h(`<span class="seg-thumb" aria-hidden="true"></span>`);
  root.appendChild(thumb);

  const btns = items.map((it) => {
    const b = h(`<button type="button" role="tab" data-v="${esc(it.v)}">${esc(it.label)}</button>`);
    root.appendChild(b);
    return b;
  });

  let cur = value;

  function paint() {
    btns.forEach((b) => {
      const on = b.dataset.v === String(cur);
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-selected', String(on));
    });
  }

  /** 把拇指挪到当前项上。instant=true 时不播滑动动画（首帧 / 尺寸变化）。 */
  function place(instant) {
    const btn = btns.find((b) => b.dataset.v === String(cur));
    if (!btn) return;
    const cs = getComputedStyle(root);
    const bl = parseFloat(cs.borderLeftWidth) || 0;
    const bt = parseFloat(cs.borderTopWidth) || 0;
    const sr = root.getBoundingClientRect();
    const br = btn.getBoundingClientRect();
    if (!br.width) return;   // 还没进 DOM，等 ResizeObserver 再来一次
    if (instant) thumb.style.transition = 'none';
    // 拇指只包住文字，不吞掉整格（Magpie 那边也是这么收的）
    thumb.style.width = Math.max(8, br.width - 16) + 'px';
    thumb.style.height = Math.max(8, br.height - 4) + 'px';
    thumb.style.transform =
      `translate(${(br.left - sr.left - bl + 8).toFixed(1)}px, ${(br.top - sr.top - bt + 2).toFixed(1)}px)`;
    if (instant) {
      void thumb.offsetWidth;   // 强制回流，让「无动画」这一帧生效
      thumb.style.transition = '';
    }
  }

  root.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-v]');
    if (!b || !root.contains(b)) return;
    const v = b.dataset.v;
    if (v === String(cur)) return;
    cur = v;
    paint();
    place(false);
    if (onChange) onChange(v);
  });

  paint();
  requestAnimationFrame(() => place(true));
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => place(true));
    ro.observe(root);
  }

  return {
    node: root,
    get value() { return cur; },
    setValue(v) { cur = v; paint(); place(false); },
    relayout() { place(true); },
  };
}

/* ---------------- 数字滚动 ---------------- */

export function countUp(el, to, fmt) {
  const from = Number(el.dataset.value || 0);
  const target = Number(to) || 0;
  el.dataset.value = String(target);
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    el.textContent = fmt ? fmt(target) : fmtCompact(target);
    return;
  }
  const dur = 620;
  const t0 = performance.now();
  const step = (t) => {
    const k = Math.min(1, (t - t0) / dur);
    const eased = 1 - Math.pow(1 - k, 3);
    const v = from + (target - from) * eased;
    el.textContent = fmt ? fmt(v) : fmtCompact(v);
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* ---------------- 图形基元 ---------------- */

/** 面积折线图：走势 + 渐变填充 + 可选的一条虚线（第二指标）。
 *  每个点都带 data-tip，配合 enableTips() 出悬停气泡。 */
export function areaChart(items, opt) {
  const o = Object.assign(
    { height: 230, width: 1000, pad: 18, padLeft: 44, labelBand: 20, color: '#12696E',
      line: null, lineColor: '#C43F27', lineLabel: '', showX: true, unit: '' },
    opt || {}
  );
  if (!items || !items.length) {
    return `<div class="empty"><div class="empty-title">区间内没有记录</div>
      <div class="empty-text">换一个时间窗口，或者先让上游跑几轮。</div></div>`;
  }
  const n = items.length;
  const innerW = o.width - o.pad - (o.padLeft || o.pad);
  const innerH = o.height - o.pad * 2 - (o.showX ? o.labelBand : 0);
  const baseY = o.pad + innerH;
  const maxV = Math.max(...items.map((d) => d.value), 1);
  const slot = innerW / n;
  const X = (i) => (o.padLeft || o.pad) + slot * i + slot / 2;
  const Y = (v) => baseY - (v / maxV) * innerH;
  const gid = 'ag' + Math.abs(Math.round(maxV * 7 + n * 13));

  const pts = items.map((d, i) => `${X(i).toFixed(1)} ${Y(d.value).toFixed(1)}`);
  const linePath = 'M' + pts.join(' L');
  const areaPath = `${linePath} L ${X(n - 1).toFixed(1)} ${baseY.toFixed(1)} L ${X(0).toFixed(1)} ${baseY.toFixed(1)} Z`;

  const step = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(innerW / 52))));
  const labeled = new Set();
  for (let i = 0; i < n; i += step) labeled.add(i);
  if (n > 1) labeled.add(n - 1);

  let out = `<defs>
    <linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="${o.color}" stop-opacity="0.26"/>
      <stop offset="100%" stop-color="${o.color}" stop-opacity="0.02"/>
    </linearGradient></defs>`;

  const LX = o.padLeft || o.pad;
  const yFmt = o.yFormat || ((v) => (v >= 10000 ? fmtCompact(v) : String(Math.round(v))));
  [0, 0.5, 1].forEach((f) => {
    const v = maxV * f;
    const y = (baseY - innerH * f).toFixed(1);
    out += `<line x1="${LX}" y1="${y}" x2="${o.width - o.pad}" y2="${y}"
      stroke="rgba(25,23,20,${f === 1 ? 0.18 : 0.08})" stroke-width="1"/>`;
    out += `<text x="${LX - 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="end"
      font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(yFmt(v))}</text>`;
  });

  out += `<path d="${areaPath}" fill="url(#${gid})"/>`;
  out += `<path d="${linePath}" fill="none" stroke="${o.color}" stroke-width="1.8"
    stroke-linejoin="round" stroke-linecap="round"/>`;

  /* 第二指标：单独刻度的一条虚线，不填充 */
  if (o.line && o.line.length) {
    const lmax = Math.max(...o.line, 1);
    const lmin = Math.min(...o.line);
    const span = lmax - lmin || lmax || 1;
    const lbase = lmin - span * 0.35;
    const LY = (v) => baseY - ((v - lbase) / (lmax - lbase || 1)) * innerH;
    out += `<path d="${'M' + o.line.map((v, i) => `${X(i).toFixed(1)} ${LY(v).toFixed(1)}`).join(' L')}"
      fill="none" stroke="${o.lineColor}" stroke-width="1.4" stroke-dasharray="4 3" opacity="0.85"/>`;
    if (o.lineLabel) {
      out += `<text x="${o.width - o.pad}" y="${(o.pad + 9).toFixed(1)}" text-anchor="end"
        font-family="IBM Plex Mono, monospace" font-size="10" fill="${o.lineColor}">${esc(o.lineLabel)} ${esc(fmtMs(lmax))}</text>`;
    }
  }

  items.forEach((d, i) => {
    const cx = X(i);
    const cy = Y(d.value);
    out += `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="2.8" fill="${o.color}"/>`;
    if (o.showX && d.xLabel && labeled.has(i)) {
      out += `<text x="${cx.toFixed(1)}" y="${(baseY + 14).toFixed(1)}" text-anchor="middle"
        font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(d.xLabel)}</text>`;
    }
    /* 整列热区：鼠标进这一列就出气泡，比只瞄圆点好点 */
    out += `<rect x="${(cx - slot / 2).toFixed(1)}" y="${o.pad}" width="${slot.toFixed(1)}"
      height="${innerH.toFixed(1)}" fill="transparent"
      data-tip="${esc(d.tip || `${d.label} · ${fmtCompact(d.value)} ${o.unit}`)}"/>`;
  });

  out += `<line x1="${LX}" y1="${baseY}" x2="${o.width - o.pad}" y2="${baseY}"
    stroke="rgba(25,23,20,0.28)" stroke-width="1"/>`;

  return `<svg viewBox="0 0 ${o.width} ${o.height}" width="${o.width}" height="${o.height}"
    preserveAspectRatio="xMidYMid meet" role="img" aria-label="${esc(o.unit || '走势')}">${out}</svg>`;
}

/** 悬停气泡：给容器内所有 [data-tip] 挂上共享的浮层（图表重画也不用重新挂）。
 *  坑：h() 造出来的节点，ownerDocument 是 template 的惰性文档（没有 body），
 *  所以要等真正 hover 到、节点已挂进主文档时再建浮层。 */
let _tipEl = null;
function ensureTip(node) {
  const doc = node && node.ownerDocument && node.ownerDocument.body
    ? node.ownerDocument
    : (typeof document !== 'undefined' ? document : null);
  if (!doc || !doc.body) return null;
  if (!_tipEl || _tipEl.parentNode !== doc.body) {
    if (_tipEl && _tipEl.parentNode) _tipEl.remove();
    _tipEl = doc.createElement('div');
    _tipEl.className = 'chart-tip';
    doc.body.appendChild(_tipEl);
  }
  return _tipEl;
}

/**
 * 柱 + 折线：柱是数量（左轴），折线是另一个量纲（右轴，如平均延迟）。
 * 两个轴各自归一，柱顶与折线点不做统一缩放，只保证形状可读。
 */
export function mixChart(items, o = {}) {
  const cfg = Object.assign({
    height: 190, width: 1000, pad: 18, padLeft: 46, padRight: 46,
    labelBand: 20, barColor: '#12696E', lineColor: '#C43F27',
    barFormat: null, lineFormat: null,
  }, o);
  const n = Math.max(1, items.length);
  const innerW = cfg.width - cfg.padLeft - cfg.padRight;
  const innerH = cfg.height - cfg.pad * 2 - cfg.labelBand;
  const baseY = cfg.height - cfg.pad - cfg.labelBand;
  const slot = innerW / n;
  const barW = Math.max(5, Math.min(26, slot * 0.55));
  const maxBar = Math.max(1, ...items.map((i) => i.value || 0));
  const maxLine = Math.max(1, ...items.map((i) => i.line || 0));
  const X = (i) => cfg.padLeft + slot * i + slot / 2;
  const YB = (v) => baseY - (v / maxBar) * innerH;
  const YL = (v) => baseY - (v / maxLine) * innerH;
  const fb = cfg.barFormat || ((v) => fmtCompact(v));
  const fl = cfg.lineFormat || ((v) => fmtCompact(v));

  let out = '';
  [0, 0.5, 1].forEach((f) => {
    const y = (baseY - innerH * f).toFixed(1);
    out += `<line x1="${cfg.padLeft}" y1="${y}" x2="${cfg.width - cfg.padRight}" y2="${y}"
      stroke="rgba(25,23,20,${f === 1 ? 0.18 : 0.08})" stroke-width="1"/>`;
    out += `<text x="${cfg.padLeft - 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="end"
      font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(fb(maxBar * f))}</text>`;
    out += `<text x="${cfg.width - cfg.padRight + 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="start"
      font-family="IBM Plex Mono, monospace" font-size="10" fill="${cfg.lineColor}">${esc(fl(maxLine * f))}</text>`;
  });

  items.forEach((it, i) => {
    const v = it.value || 0;
    if (v > 0) {
      const y = YB(v);
      const h = Math.max(1, baseY - y);
      out += `<rect x="${(X(i) - barW / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}"
        height="${h.toFixed(1)}" rx="2" fill="${cfg.barColor}" opacity="0.9"/>`;
    }
    /* 桶多时抽稀横轴标签，否则 90 天的日期会糊成一条 */
    const labelStep = Math.max(1, Math.ceil(n / 10));
    if (cfg.showX && i % labelStep === 0) {
      out += `<text x="${X(i).toFixed(1)}" y="${baseY + 15}" text-anchor="middle"
        font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(it.xLabel !== undefined ? it.xLabel : (it.label || ''))}</text>`;
    }
    out += `<rect x="${(cfg.padLeft + slot * i).toFixed(1)}" y="${cfg.pad}" width="${slot.toFixed(1)}"
      height="${innerH}" fill="transparent" data-tip="${esc(it.tip || '')}"/>`;
  });

  /* 折线：每个桶都打点；没有请求的桶延迟记 0，线贴着基线走（表示「这段时间没有请求」） */
  const pts = items.map((it, i) => `${X(i).toFixed(1)},${YL(it.line || 0).toFixed(1)}`);
  out += `<polyline points="${pts.join(' ')}" fill="none" stroke="${cfg.lineColor}"
    stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/>`;
  items.forEach((it, i) => {
    out += `<circle cx="${X(i).toFixed(1)}" cy="${YL(it.line || 0).toFixed(1)}" r="2.8" fill="${cfg.lineColor}"/>`;
  });
  out += `<line x1="${cfg.padLeft}" y1="${baseY}" x2="${cfg.width - cfg.padRight}" y2="${baseY}"
    stroke="rgba(25,23,20,0.28)" stroke-width="1"/>`;

  return `<svg viewBox="0 0 ${cfg.width} ${cfg.height}" width="${cfg.width}" height="${cfg.height}"
    preserveAspectRatio="xMidYMid meet" role="img" aria-label="${esc(cfg.unit || '走势')}">${out}</svg>`;
}

export function enableTips(root) {
  const move = (e) => {
    const t = e.target && e.target.closest ? e.target.closest('[data-tip]') : null;
    const tip = ensureTip(t || root);
    if (!tip) return;
    if (!t) { tip.classList.remove('is-on'); return; }
    tip.innerHTML = t.getAttribute('data-tip');
    tip.classList.add('is-on');
    const w = window.innerWidth || 9999;
    const hgt = window.innerHeight || 9999;
    const r = tip.getBoundingClientRect();
    let x = e.clientX + 14;
    let y = e.clientY - r.height - 14;
    if (x + r.width > w - 8) x = e.clientX - r.width - 14;
    if (y < 8) y = e.clientY + 18;
    if (y + r.height > hgt - 8) y = hgt - r.height - 8;
    tip.style.left = x + 'px';
    tip.style.top = y + 'px';
  };
  const hide = () => { if (_tipEl) _tipEl.classList.remove('is-on'); };
  root.addEventListener('mousemove', move);
  root.addEventListener('touchstart', move, { passive: true });
  root.addEventListener('mouseleave', hide);
  root.addEventListener('touchend', () => setTimeout(hide, 1600), { passive: true });
}

/** 竖条图：请求量柱 + 可选的一条折线（p95 延迟）。
 *  柱用单一颜色；折线用另一把尺（右轴），两件事各说各的。 */
export function bars(items, opt) {
  const o = Object.assign(
    { height: 210, width: 1000, pad: 14, label: 'req', color: '#8B8477', showX: false },
    opt || {}
  );
  if (!items || !items.length) {
    return `<div class="empty"><div class="empty-title">区间内没有记录</div>
      <div class="empty-text">换一个时间窗口，或者先让上游跑几轮。</div></div>`;
  }
  const n = items.length;
  const maxV = Math.max(...items.map((d) => d.value)) || 1;
  const labelBand = o.showX ? 20 : 0;
  const innerW = o.width - o.pad * 2;
  const innerH = o.height - o.pad * 2 - labelBand;
  const baseY = o.pad + innerH;
  const slot = innerW / n;
  const bw = Math.max(2, Math.min(slot * 0.62, 58));

  // x 轴标签抽稀：每 46px 最多一个，否则 30 天 / 90 天会糊成一片。
  // 首尾必标，末位若与前一个挤在一起就把前一个让掉。
  const step = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(innerW / 46))));
  const labeled = new Set();
  for (let i = 0; i < n; i += step) labeled.add(i);
  if (n > 1) {
    const last = n - 1;
    if (!labeled.has(last)) {
      const prev = Math.max(...labeled);
      if (last - prev < step * 0.6) labeled.delete(prev);
      labeled.add(last);
    }
  }

  let out = '';

  // 参考横线 + 峰值刻度
  [0.5, 1].forEach((f) => {
    const y = (baseY - innerH * f).toFixed(1);
    out += `<line x1="${o.pad}" y1="${y}" x2="${o.width - o.pad}" y2="${y}"
      stroke="rgba(25,23,20,${f === 1 ? 0.22 : 0.09})" stroke-width="1"/>`;
  });
  // 峰值刻度：左轴（请求数）放左边，右轴留给下面的 p95 折线。
  out += `<text x="${o.pad}" y="${(baseY - innerH + 9).toFixed(1)}"
    font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(fmtCompact(maxV))}</text>`;

  items.forEach((d, i) => {
    const x = o.pad + slot * i + slot / 2;
    const h = Math.max(1.5, (d.value / maxV) * innerH);
    const y = baseY - h;
    out += `<g class="bar-g">
      <rect x="${(x - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}"
        height="${h.toFixed(1)}" fill="${o.color}"/>
      <title>${esc(d.label)} · ${esc(fmtCompact(d.value))} ${esc(o.label)}</title></g>`;

    if (o.showX && d.xLabel && labeled.has(i)) {
      out += `<text x="${x.toFixed(1)}" y="${(baseY + 14).toFixed(1)}" text-anchor="middle"
        font-family="IBM Plex Mono, monospace" font-size="10" fill="#8B8477">${esc(d.xLabel)}</text>`;
    }
  });

  // 折线：右轴，自成一套刻度
  if (o.line && o.line.length) {
    const lmax = Math.max(...o.line.map((v) => v)) || 1;
    const lmin = Math.min(...o.line.map((v) => v));
    const span = lmax - lmin || lmax || 1;
    const lbase = lmin - span * 0.35;
    const lspan = lmax - lbase || 1;
    const LY = (v) => baseY - ((v - lbase) / lspan) * innerH;

    let d = '';
    o.line.forEach((v, i) => {
      const x = (o.pad + slot * i + slot / 2).toFixed(1);
      const y = LY(v).toFixed(1);
      d += (i ? ' L' : 'M') + x + ' ' + y;
    });
    out += `<path d="${d}" fill="none" stroke="${o.lineColor || '#C43F27'}"
      stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>`;
    o.line.forEach((v, i) => {
      const x = (o.pad + slot * i + slot / 2).toFixed(1);
      const y = LY(v).toFixed(1);
      out += `<circle cx="${x}" cy="${y}" r="2.6" fill="${o.lineColor || '#C43F27'}"/>`;
    });
    out += `<text x="${o.width - o.pad}" y="${(baseY - innerH + 9).toFixed(1)}" text-anchor="end"
      font-family="IBM Plex Mono, monospace" font-size="10" fill="${o.lineColor || '#C43F27'}">${esc(o.lineLabel || '')} ${esc(fmtMs(lmax))}</text>`;
  }

  out += `<line x1="${o.pad}" y1="${baseY}" x2="${o.width - o.pad}" y2="${baseY}"
    stroke="rgba(25,23,20,0.30)" stroke-width="1"/>`;

  return `<svg viewBox="0 0 ${o.width} ${o.height}" width="${o.width}" height="${o.height}"
    preserveAspectRatio="xMidYMid meet" role="img"
    aria-label="${esc(o.label)} 分布">${out}</svg>`;
}

/** 行内迷你折线 */
export function sparkline(values, opt) {
  const o = Object.assign({ width: 108, height: 26, color: '#12696E' }, opt || {});
  const vals = (values || []).filter((v) => Number.isFinite(v));
  if (vals.length < 2) return `<span class="cell-mute">—</span>`;
  const max = Math.max(...vals) || 1;
  const min = Math.min(...vals);
  const span = max - min || 1;
  const step = o.width / (vals.length - 1);
  let d = '';
  vals.forEach((v, i) => {
    const x = (i * step).toFixed(1);
    const y = (o.height - 2 - ((v - min) / span) * (o.height - 4)).toFixed(1);
    d += (i ? ' L' : 'M') + x + ' ' + y;
  });
  return `<svg viewBox="0 0 ${o.width} ${o.height}" width="${o.width}" height="${o.height}"
    preserveAspectRatio="none" aria-hidden="true" style="display:block">
    <path d="${d}" fill="none" stroke="${o.color}" stroke-width="1.3" stroke-linejoin="round"/></svg>`;
}


/** 状态标签 */
export function tag(text, kind) {
  return `<span class="tag tag-${kind || 'idle'}">${esc(text)}</span>`;
}

/** 带 LED 的状态标签 */
export function ledTag(text, kind) {
  const fill = kind === 'ok' ? 'fill-ok' : kind === 'bad' ? 'fill-bad' : kind === 'warn' ? 'fill-warn' : 'fill-off';
  return `<span class="tag tag-${kind || 'idle'}"><i class="led ${fill}"></i>${esc(text)}</span>`;
}
