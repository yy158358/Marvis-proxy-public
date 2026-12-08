/* ============================================================
   pages/images.js —— 生图产物
   图存在 data/files/ 下，库里 tasks 一行一张。这里只读清单 + 单张删除；
   过期清理仍由后台 cleanup 按 artifact_keep_days 跑，页面上把到期日标出来。
   ============================================================ */

import { api, h, esc, fmtInt, toast, toastError, openModal, closeModal } from '../core.js';

const PAGE = 60;

// 图片下载走 /files/，要 client key（<img> 带不了头），所以统一 fetch 成 blob。
// 同一张图只取一次；列表刷新时统一 revoke，别把内存漏在那儿。
const urls = new Map();
const picUrl = (img) => {
  if (!urls.has(img.id)) {
    urls.set(img.id, api.blob(img.url).catch((e) => { urls.delete(img.id); throw e; }));
  }
  return urls.get(img.id);
};
const dropUrls = () => {
  urls.forEach((p) => p.then((u) => URL.revokeObjectURL(u)).catch(() => {}));
  urls.clear();
};
const broken = (el) => {
  const im = el.querySelector('img');
  if (im) { im.removeAttribute('src'); im.alt = '加载失败'; }
  el.classList.add('is-broken');
};

const fmtSize = (n) => {
  const v = Number(n) || 0;
  if (v >= 1048576) return (v / 1048576).toFixed(1) + ' MB';
  if (v >= 1024) return Math.round(v / 1024) + ' KB';
  return v + ' B';
};

const fmtTime = (ts) => {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

const daysLeft = (ts) => Math.ceil((Number(ts) * 1000 - Date.now()) / 86400000);

function card(img, onDelete) {
  const left = daysLeft(img.expires);
  const soon = left <= 7;
  const el = h(`<article class="img-card">
    <div class="img-thumb" role="button" tabindex="0" title="点击预览">
      <img loading="lazy" alt="${esc(img.prompt.slice(0, 40))}">
    </div>
    <div class="img-body">
      <p class="img-prompt" title="${esc(img.prompt)}">${esc(img.prompt || '（无提示词）')}</p>
      <div class="img-meta">
        <span>${esc(img.size || '—')}</span>
        <span>${fmtSize(img.bytes)}</span>
        <span>${fmtTime(img.created)}</span>
      </div>
    </div>
    <div class="img-foot">
      <span class="img-model" title="${esc(img.model)}">${esc(img.model || '—')}</span>
      <span class="img-expire${soon ? ' is-soon' : ''}">${left > 0 ? left + ' 天后清理' : '待清理'}</span>
      <button class="btn btn-xs btn-danger" type="button" data-del>删除</button>
    </div>
  </article>`);
  const thumb = el.querySelector('.img-thumb');
  const im = thumb.querySelector('img');
  picUrl(img).then((u) => { im.src = u; }).catch(() => broken(thumb));
  const preview = () => picUrl(img).then((u) => {
    openModal({
      title: img.prompt ? img.prompt.slice(0, 60) : '预览',
      body: h(`<div class="stack" style="gap:8px">
        <img src="${u}" alt="" style="max-width:100%;border:1px solid var(--rule);border-radius:6px">
        <p style="margin:0;font-size:12px;color:var(--ink-3)">${esc(img.size || '—')} · ${fmtSize(img.bytes)} · ${fmtTime(img.created)}</p>
      </div>`),
      actions: [{ label: '关闭', onClick: closeModal }],
    });
  }).catch((e) => toastError(e));
  thumb.addEventListener('click', preview);
  thumb.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); preview(); } });
  el.querySelector('[data-del]').addEventListener('click', () => onDelete(img, el));
  return el;
}

export default {
  sub: '生图产物：按时间倒序，可搜索、可单张删除。过期由后台清理线程按保留天数删除。',

  async render() {
    const root = h(`<div class="stack"></div>`);
    const strip = h(`<div class="strip">
      <div class="readout"><span class="readout-label">图片</span>
        <span class="readout-value"><span class="rv-main" data-k="n">0</span><span class="readout-unit">张</span></span>
        <span class="readout-note" data-k="n-note">—</span></div>
      <div class="readout"><span class="readout-label">目录占用</span>
        <span class="readout-value"><span class="rv-main" data-k="size">—</span></span>
        <span class="readout-note" data-k="size-note">data/files/</span></div>
      <div class="readout"><span class="readout-label">保留</span>
        <span class="readout-value"><span class="rv-main" data-k="keep">—</span><span class="readout-unit">天</span></span>
        <span class="readout-note" data-k="keep-note">artifact_keep_days</span></div>
    </div>`);

    const search = h(`<input class="input" type="search" placeholder="搜提示词 / 模型 / id" style="max-width:260px">`);
    const searchBtn = h(`<button class="btn btn-sm" type="button">搜索</button>`);
    const head = h(`<div class="shead">
      <span class="shead-label">产物</span><span class="shead-rule"></span>
      <span class="shead-meta" data-k="meta">—</span>
    </div>`);
    head.appendChild(search);
    head.appendChild(searchBtn);

    const grid = h(`<div class="img-grid"></div>`);
    const moreWrap = h(`<div style="display:flex;justify-content:center"></div>`);
    const moreBtn = h(`<button class="btn btn-ghost btn-sm" type="button">加载更多</button>`);
    moreWrap.appendChild(moreBtn);

    let q = '';
    let offset = 0;
    let total = 0;
    let loading = false;

    const setText = (k, v) => {
      const el = root.querySelector(`[data-k="${k}"]`);
      if (el) el.textContent = v;
    };

    function bumpCount(delta) {
      total += delta;
      setText('n', fmtInt(total));
      setText('n-note', q ? '筛选结果' : 'data/files/ 全部');
    }

    async function askDelete(img, el) {
      let u = '';
      try { u = await picUrl(img); } catch (_) { /* 图坏了也能删 */ }
      openModal({
        title: '删除这张图？',
        body: h(`<div class="stack" style="gap:8px">
          ${u ? `<img src="${u}" alt="" style="max-width:100%;border:1px solid var(--rule);border-radius:6px">` : ''}
          <p style="margin:0;font-size:12.5px;color:var(--ink-2)">${esc(img.prompt || '')}</p>
          <p style="margin:0;font-size:12px;color:var(--ink-3)">文件会从磁盘删掉，记录一并删除，不能恢复。</p>
        </div>`),
        actions: [
          { label: '取消', onClick: closeModal },
          {
            label: '删除', kind: 'btn-danger',
            onClick: async (btn) => {
              btn.disabled = true;
              try {
                await api.post(`/admin/images/${encodeURIComponent(img.id)}/delete`);
                el.remove();
                bumpCount(-1);
                closeModal();
                toast('已删除', 'good');
                if (!grid.children.length && total > 0) load(false);
              } catch (e) {
                btn.disabled = false;
                toastError(e);
              }
            },
          },
        ],
      });
    }

    async function load(append) {
      if (loading) return;
      loading = true;
      moreBtn.disabled = true;
      moreBtn.textContent = '读取中…';
      try {
        const data = await api.get(`/admin/images?q=${encodeURIComponent(q)}&limit=${PAGE}&offset=${append ? offset : 0}`);
        if (!append) {
          grid.innerHTML = '';
          dropUrls();
          offset = 0;
        }
        total = Number(data.total) || 0;
        const items = data.items || [];
        items.forEach((img) => grid.appendChild(card(img, askDelete)));
        offset += items.length;
        setText('n', fmtInt(total));
        setText('n-note', q ? '筛选结果' : 'data/files/ 全部');
        setText('size', fmtSize(data.total_bytes));
        setText('size-note', `本次 ${fmtSize(data.page_bytes)}`);
        setText('keep', data.keep_days);
        setText('meta', `${fmtInt(total)} 张 · 显示 ${offset}`);
        moreWrap.style.display = offset < total ? 'flex' : 'none';
        if (!total) {
          grid.innerHTML = '';
          grid.appendChild(h(`<div class="notice">还没有生图产物。用 <code>/v1/images/generations</code> 生成后会出现在这里。</div>`));
        }
      } catch (e) {
        toastError(e);
      } finally {
        loading = false;
        moreBtn.disabled = false;
        moreBtn.textContent = '加载更多';
      }
    }

    searchBtn.addEventListener('click', () => { q = search.value.trim(); load(false); });
    search.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { q = search.value.trim(); load(false); }
    });
    moreBtn.addEventListener('click', () => load(true));

    root.appendChild(strip);
    root.appendChild(head);
    root.appendChild(grid);
    root.appendChild(moreWrap);

    await load(false);
    return { node: root };
  },
};
