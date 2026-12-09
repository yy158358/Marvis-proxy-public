/* ============================================================
   pages/images.js —— 生图产物
   图存在 data/files/ 下，库里 tasks 一行一张。这里只读清单、单张或勾选批量删除；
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

/* 手机上 modal 装长图会被上下裁掉，预览改成整屏黑底、点一下就退。
   和 modal 一样自己管 Esc 与滚动锁；不套 modal 是怕两层滚动打架。 */
let lightboxEl = null;
function openLightbox(url, img) {
  if (lightboxEl) closeLightbox();
  const el = h(`<div class="lightbox" role="dialog" aria-modal="true" aria-label="图片预览">
    <button class="lightbox-x" type="button" aria-label="关闭">×</button>
    <img src="${url}" alt="">
    <div class="lightbox-cap">${esc(img.size || '随机尺寸')} · ${fmtSize(img.bytes)} · ${fmtTime(img.created)}${
      img.prompt ? ' · ' + esc(img.prompt.slice(0, 80)) : ''}</div>
  </div>`);
  const close = () => closeLightbox();
  el.addEventListener('click', close);
  el.querySelector('.lightbox-x').addEventListener('click', (e) => { e.stopPropagation(); close(); });
  document.body.appendChild(el);
  document.body.style.overflow = 'hidden';
  document.addEventListener('keydown', onKey);
  lightboxEl = el;
  function onKey(e) { if (e.key === 'Escape') close(); }
  lightboxEl._onKey = onKey;
}
function closeLightbox() {
  if (!lightboxEl) return;
  if (lightboxEl._onKey) document.removeEventListener('keydown', lightboxEl._onKey);
  lightboxEl.remove();
  lightboxEl = null;
  document.body.style.overflow = '';
}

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

function card(img, onDelete, picked, onPick, isPicking, onAgain) {
  const left = daysLeft(img.expires);
  const soon = left <= 7;
  const on = picked.has(img.id);
  const el = h(`<article class="img-card${on ? ' is-picked' : ''}" data-id="${esc(img.id)}" data-bytes="${Number(img.bytes) || 0}">
    <label class="img-pick" title="选中">
      <input type="checkbox" data-pick${on ? ' checked' : ''}>
      <span class="img-pick-box" aria-hidden="true"></span>
    </label>
    <div class="img-thumb" role="button" tabindex="0" title="点击预览">
      <img loading="lazy" alt="${esc(img.prompt.slice(0, 40))}">
    </div>
    <div class="img-body">
      <p class="img-prompt" title="${esc(img.prompt)}">${esc(img.prompt || '（无提示词）')}</p>
      <div class="img-meta">
        <span>${esc(img.size || '随机尺寸')}</span>
        <span>${fmtSize(img.bytes)}</span>
        <span>${fmtTime(img.created)}</span>
      </div>
    </div>
    <div class="img-foot">
      <span class="img-model" title="${esc(img.model)}">${esc(img.model || '—')}</span>
      <span class="img-expire${soon ? ' is-soon' : ''}">${left > 0 ? left + ' 天后清理' : '待清理'}</span>
      <button class="btn btn-xs" type="button" data-again>再来一张</button>
      <button class="btn btn-xs btn-danger" type="button" data-del>删除</button>
    </div>
  </article>`);
  const thumb = el.querySelector('.img-thumb');
  const im = thumb.querySelector('img');
  picUrl(img).then((u) => { im.src = u; }).catch(() => broken(thumb));
  const box = el.querySelector('[data-pick]');
  const preview = () => picUrl(img).then((u) => openLightbox(u, img)).catch((e) => toastError(e));
  const togglePick = () => {
    box.checked = !box.checked;
    box.dispatchEvent(new Event('change'));
  };
  /* 选择模式下点卡片整张都算选中，不再弹预览——手机上小圆圈太难点中。 */
  const activate = () => (isPicking() ? togglePick() : preview());
  thumb.addEventListener('click', activate);
  thumb.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); } });
  el.querySelector('[data-del]').addEventListener('click', () => onDelete(img, el));
  /* 同提示词、同尺寸再提交一次：失败重试与「再来一张」走同一个后端接口。 */
  el.querySelector('[data-again]').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = '提交中…';
    try {
      await api.post(`/admin/images/${encodeURIComponent(img.id)}/retry`);
      toast('已按原提示词重新提交', 'good');
      onAgain();
    } catch (err) {
      btn.disabled = false;
      btn.textContent = '再来一张';
      toastError(err);
    }
  });
  box.addEventListener('change', () => {
    el.classList.toggle('is-picked', box.checked);
    onPick(img, box.checked);
  });
  return el;
}

function failedCard(img, onDelete, onRetry) {
  const el = h(`<article class="img-card is-failed" data-id="${esc(img.id)}" data-bytes="0">
    <div class="img-thumb is-broken"><span class="img-fail" aria-hidden="true">!</span></div>
    <div class="img-body">
      <p class="img-prompt" title="${esc(img.prompt)}">${esc(img.prompt || '（无提示词）')}</p>
      <div class="img-meta">
        <span>${esc(img.size || '随机尺寸')}</span>
        <span>${fmtTime(img.created)}</span>
      </div>
      <p class="img-error" title="${esc(img.error || '')}">${esc(img.error || '生成失败')}</p>
    </div>
    <div class="img-foot">
      <span class="img-model" title="${esc(img.model)}">${esc(img.model || '—')}</span>
      <button class="btn btn-xs" type="button" data-retry>重试</button>
      <button class="btn btn-xs btn-danger" type="button" data-del>删除</button>
    </div>
  </article>`);
  el.querySelector('[data-retry]').addEventListener('click', (e) => onRetry(img, el, e.currentTarget));
  el.querySelector('[data-del]').addEventListener('click', () => onDelete(img, el));
  return el;
}

export default {
  sub: '顶部写提示词直接生成；下面的产物按时间倒序，可搜索、可勾选批量删除，失败的可以重试。过期由后台清理线程按保留天数删除。',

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
    const pickToggle = h(`<button class="btn btn-sm" type="button">批量删除</button>`);
    const head = h(`<div class="shead">
      <span class="shead-label">产物</span><span class="shead-rule"></span>
      <span class="shead-meta" data-k="meta">—</span>
    </div>`);
    head.appendChild(search);
    head.appendChild(searchBtn);
    head.appendChild(pickToggle);

    const grid = h(`<div class="img-grid"></div>`);
    const pendingGrid = h(`<div class="img-grid is-pending" hidden></div>`);
    const busy = h(`<div class="img-busy" hidden>
      <span class="img-spin" aria-hidden="true"></span>
      <span data-k="busy-text">正在读取…</span>
    </div>`);
    const gridWrap = h(`<div class="img-wrap"></div>`);
    gridWrap.appendChild(busy);
    gridWrap.appendChild(pendingGrid);
    gridWrap.appendChild(grid);

    /* ---------- 生成区 ---------- */
    const promptEl = h(`<textarea class="input gen-prompt" rows="2" maxlength="2000"
      placeholder="描述你想画的画面，例如：一只戴墨镜的橘猫，扁平插画风格，米白背景"></textarea>`);
    const sizeEl = h(`<select class="input gen-size" aria-label="尺寸"></select>`);
    const genBtn = h(`<button class="btn btn-primary btn-sm" type="button">生成</button>`);
    const genHint = h(`<span class="gen-hint">单张约 30–110 秒；提交后可以离开这一页</span>`);
    const genBox = h(`<div class="genbox">
      <div class="shead"><span class="shead-label">生成</span><span class="shead-rule"></span>
        <span class="shead-meta">和 API 共用同一条生图队列</span></div>
      <div class="genbox-body"></div>
    </div>`);
    const genBody = genBox.querySelector('.genbox-body');
    genBody.appendChild(promptEl);
    const genTools = h(`<div class="gen-tools"></div>`);
    genTools.appendChild(sizeEl);
    genTools.appendChild(genBtn);
    genTools.appendChild(genHint);
    genBody.appendChild(genTools);

    function fillSizes(list) {
      const want = (list && list.length ? list : [512, 768, 1024, 1280]).map(Number);
      const sig = 'r,' + want.join(',');
      if (sizeEl.dataset.sig === sig) return;
      sizeEl.dataset.sig = sig;
      const old = sizeEl.value;
      sizeEl.innerHTML = '';
      /* 默认「随机」：不写尺寸，让上游自己挑。空字符串就是"不传"，后端认得。 */
      sizeEl.appendChild(h(`<option value="">随机（由上游决定）</option>`));
      want.forEach((v) => sizeEl.appendChild(h(`<option value="${v}">${v} × ${v}</option>`)));
      sizeEl.value = (old === '' || old === undefined) ? '' : old;
    }
    fillSizes();

    /* 在途任务：先铺一张带转圈的占位卡，完成后由 load() 换成真图。 */
    const stateText = (s, pos) => (s === 'queued' && pos ? `排队中 · 第 ${pos} 位` : ''
      || { queued: '排队中', submitted: '已提交', working: '生成中' }[s] || s || '—');
    const pendingCards = new Map();
    function renderPending(items) {
      const ids = new Set(items.map((t) => t.id));
      pendingCards.forEach((el, id) => {
        if (!ids.has(id)) { el.remove(); pendingCards.delete(id); }
      });
      items.forEach((t) => {
        let el = pendingCards.get(t.id);
        if (!el) {
          el = h(`<article class="img-card is-pending" data-pending="${esc(t.id)}">
            <div class="img-thumb"><span class="img-spin" aria-hidden="true"></span></div>
            <div class="img-body">
              <p class="img-prompt" title="${esc(t.prompt)}">${esc(t.prompt || '（无提示词）')}</p>
              <div class="img-meta"><span>${esc(t.size || '随机尺寸')}</span><span data-k="st">${stateText(t.state, t.queue_pos)}</span></div>
            </div>
            <div class="img-foot"><button class="btn btn-xs btn-danger" type="button" data-cancel>取消</button></div>
          </article>`);
          el.querySelector('[data-cancel]').addEventListener('click', async (e) => {
            const btn = e.currentTarget;
            btn.disabled = true;
            try {
              await api.post(`/admin/images/${encodeURIComponent(t.id)}/cancel`);
              toast('已取消这张的等待', 'good');
              await pollActive();
            } catch (err) {
              btn.disabled = false;
              toastError(err);
            }
          });
          pendingCards.set(t.id, el);
          pendingGrid.appendChild(el);
        } else {
          const st = el.querySelector('[data-k="st"]');
          if (st) st.textContent = stateText(t.state, t.queue_pos);
        }
      });
      pendingGrid.hidden = pendingCards.size === 0;
    }

    let pollTimer = null;
    let activeSeen = 0;
    const seenFailed = new Set();
    let firstPoll = true;
    async function pollActive() {
      pollTimer = null;
      let items = [];
      let failed = [];
      try {
        const got = await api.get('/admin/images/active');
        items = got.items || [];
        failed = got.failed_recent || [];
      } catch (_) { items = []; failed = []; }
      renderPending(items);
      /* 失败的卡不会变成果，直接 toast 说一声，别让占位卡无声消失。
         首次轮询只登记不弹窗：进页面时先把历史失败吃掉，免得一进来就糊一脸旧错。 */
      failed.forEach((f) => {
        if (seenFailed.has(f.id)) return;
        seenFailed.add(f.id);
        if (firstPoll) return;
        toastError(new Error(`生成失败：${(f.prompt || '').slice(0, 24)} — ${f.error}`));
      });
      firstPoll = false;
      const dropped = activeSeen > items.length;
      activeSeen = items.length;
      /* 有任务收口了就重读列表，把成品换上来；正在勾选时先不动，免得清掉选择。 */
      if (dropped && !picking && !loading) await load(false);
      if (items.length || dropped) pollTimer = setTimeout(pollActive, 3000);
    }
    function startPolling() {
      if (pollTimer) return;
      pollTimer = setTimeout(pollActive, 1200);
    }

    async function doGenerate() {
      const prompt = promptEl.value.trim();
      if (!prompt) { promptEl.focus(); toast('先写一句画面描述', 'bad'); return; }
      genBtn.disabled = true;
      genBtn.textContent = '提交中…';
      try {
        await api.post('/admin/images/generate', { prompt, size: sizeEl.value });
        promptEl.value = '';
        toast('已提交，生成好会自动出现在下面', 'good');
        startPolling();
      } catch (e) {
        toastError(e);
      } finally {
        genBtn.disabled = false;
        genBtn.textContent = '生成';
      }
    }
    genBtn.addEventListener('click', doGenerate);
    promptEl.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); doGenerate(); }
    });

    /* 勾选状态按 id 存，翻页/加载更多都不会丢；一次删除只提交当前选中的 id。 */
    const picked = new Set();
    const bytesById = new Map();
    /* 默认不进选择模式：卡片上不显示勾选圈，只有点了「批量删除」才铺出来，
       免得平时每张图左上角都挂个圆圈、点图时误触。 */
    let picking = false;

    const pickBar = h(`<div class="pickbar" hidden>
      <span class="pickbar-info">已选 <b data-k="pick-n">0</b> 张<span data-k="pick-size"></span></span>
    </div>`);
    const pickAll = h(`<button class="btn btn-ghost btn-xs" type="button">全选本页</button>`);
    const pickNone = h(`<button class="btn btn-ghost btn-xs" type="button">取消选择</button>`);
    const pickDel = h(`<button class="btn btn-danger btn-xs" type="button">删除选中</button>`);
    pickBar.appendChild(pickAll);
    pickBar.appendChild(pickNone);
    pickBar.appendChild(pickDel);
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

    function refreshPickBar() {
      const n = picked.size;
      pickBar.hidden = !picking;
      const el = pickBar.querySelector('[data-k="pick-n"]');
      if (el) el.textContent = fmtInt(n);
      const sz = pickBar.querySelector('[data-k="pick-size"]');
      if (sz) {
        let bytes = 0;
        picked.forEach((id) => { bytes += bytesById.get(id) || 0; });
        sz.textContent = bytes ? ' · ' + fmtSize(bytes) : '';
      }
      pickDel.disabled = n === 0;
      pickAll.disabled = grid.querySelectorAll('.img-card:not(.is-picked)').length === 0;
    }

    function setPicked(img, on) {
      if (on) { picked.add(img.id); bytesById.set(img.id, img.bytes || 0); }
      else picked.delete(img.id);
      refreshPickBar();
    }

    function setPicking(on) {
      picking = !!on;
      grid.classList.toggle('is-picking', picking);
      pickToggle.textContent = picking ? '退出选择' : '批量删除';
      if (!picking) clearPicked();
      refreshPickBar();
    }

    function clearPicked() {
      picked.clear();
      bytesById.clear();
      grid.querySelectorAll('.img-card').forEach((el) => {
        el.classList.remove('is-picked');
        const b = el.querySelector('[data-pick]');
        if (b) b.checked = false;
      });
      refreshPickBar();
    }

    async function askDeleteMany() {
      const ids = Array.from(picked);
      if (!ids.length) return;
      let bytes = 0;
      ids.forEach((id) => { bytes += bytesById.get(id) || 0; });
      openModal({
        title: `删除选中的 ${ids.length} 张图？`,
        body: h(`<div class="stack" style="gap:8px">
          <p style="margin:0;font-size:12.5px;color:var(--ink-2)">共 ${fmtSize(bytes)}，文件会从磁盘删掉，记录一并删除，不能恢复。</p>
          <p style="margin:0;font-size:12px;color:var(--ink-3)">一次最多删 500 张；如果这次超过，就分两批。</p>
        </div>`),
        actions: [
          { label: '取消', onClick: closeModal },
          {
            label: '全部删除', kind: 'btn-danger',
            onClick: async (btn) => {
              btn.disabled = true;
              btn.textContent = '删除中…';
              try {
                const got = await api.post('/admin/images/delete', { ids });
                const gone = got.deleted || [];
                const failed = got.failed || [];
                gone.forEach((id) => {
                  const el = grid.querySelector(`.img-card[data-id="${id}"]`);
                  if (el) el.remove();
                  picked.delete(id);
                  bytesById.delete(id);
                });
                total -= gone.length;
                if (total < 0) total = 0;
                setText('n', fmtInt(total));
                setText('n-note', q ? '筛选结果' : 'data/files/ 全部');
                setText('meta', `${fmtInt(total)} 张 · 显示 ${grid.children.length}`);
                refreshPickBar();
                closeModal();
                if (failed.length) {
                  toastError(new Error(`删了 ${gone.length} 张，${failed.length} 张失败：${failed[0].id} ${failed[0].error}`));
                } else {
                  toast(`已删除 ${gone.length} 张`, 'good');
                }
                if (!grid.children.length && total > 0) load(false);
                else if (!grid.querySelector('.img-card:not(.notice)')) setPicking(false);
              } catch (e) {
                btn.disabled = false;
                btn.textContent = '全部删除';
                toastError(e);
              }
            },
          },
        ],
      });
    }

    pickToggle.addEventListener('click', () => setPicking(!picking));

    pickAll.addEventListener('click', () => {
      grid.querySelectorAll('.img-card').forEach((el) => {
        if (el.classList.contains('is-picked')) return;
        const box = el.querySelector('[data-pick]');
        if (box) box.checked = true;
        el.classList.add('is-picked');
        const id = el.getAttribute('data-id');
        picked.add(id);
        bytesById.set(id, Number(el.getAttribute('data-bytes')) || 0);
      });
      // 只把本页可见的图片体积补进来（不在当前页的体积未知，按 0 算）
      refreshPickBar();
    });
    pickNone.addEventListener('click', clearPicked);
    pickDel.addEventListener('click', askDeleteMany);

    function bumpCount(delta) {
      total += delta;
      setText('n', fmtInt(total));
      setText('n-note', q ? '筛选结果' : 'data/files/ 全部');
    }

    async function retryOne(img, el, btn) {
      btn.disabled = true;
      btn.textContent = '提交中…';
      try {
        await api.post(`/admin/images/${encodeURIComponent(img.id)}/retry`);
        toast('已按原提示词重新提交', 'good');
        startPolling();
        await load(false);   // 失败卡换掉，新任务由在途卡接上
      } catch (e) {
        btn.disabled = false;
        btn.textContent = '重试';
        toastError(e);
      }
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
                picked.delete(img.id);
                bytesById.delete(img.id);
                refreshPickBar();
                if (img.state !== 'failed') bumpCount(-1);   // 失败卡不算在「N 张」里
                closeModal();
                toast('已删除', 'good');
                if (!grid.children.length && total > 0) load(false);
                else if (!grid.querySelector('.img-card:not(.notice)')) setPicking(false);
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
      busy.hidden = false;
      const bt = busy.querySelector('[data-k="busy-text"]');
      if (bt) bt.textContent = append ? '正在读取更多…' : '正在读取…';
      moreBtn.disabled = true;
      moreBtn.textContent = '读取中…';
      try {
        const data = await api.get(`/admin/images?q=${encodeURIComponent(q)}&limit=${PAGE}&offset=${append ? offset : 0}`);
        if (!append) {
          grid.innerHTML = '';
          dropUrls();
          offset = 0;
        }
        fillSizes(data.sizes);
        total = Number(data.total) || 0;
        const failed = data.failed || [];
        if (!append) failed.forEach((img) => grid.appendChild(failedCard(img, askDelete, retryOne)));
        const items = data.items || [];
        items.forEach((img) => grid.appendChild(card(img, askDelete, picked, setPicked, () => picking, startPolling)));
        offset += items.length;
        setText('n', fmtInt(total));
        setText('n-note', q ? '筛选结果' : 'data/files/ 全部');
        setText('size', fmtSize(data.total_bytes));
        setText('size-note', `本次 ${fmtSize(data.page_bytes)}`);
        setText('keep', data.keep_days);
        setText('meta', `${fmtInt(total)} 张 · 显示 ${offset}`);
        moreWrap.style.display = offset < total ? 'flex' : 'none';
        if (!total && !failed.length) {
          grid.innerHTML = '';
          grid.appendChild(h(`<div class="notice">还没有生图产物。用 <code>/v1/images/generations</code> 生成后会出现在这里。</div>`));
        }
      } catch (e) {
        toastError(e);
      } finally {
        loading = false;
        busy.hidden = true;
        moreBtn.disabled = false;
        moreBtn.textContent = '加载更多';
      }
    }

    searchBtn.addEventListener('click', () => { q = search.value.trim(); clearPicked(); load(false); });
    search.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { q = search.value.trim(); load(false); }
    });
    moreBtn.addEventListener('click', () => load(true));

    root.appendChild(strip);
    root.appendChild(genBox);
    root.appendChild(head);
    root.appendChild(pickBar);
    root.appendChild(gridWrap);
    root.appendChild(moreWrap);

    await load(false);
    startPolling();   // 进来时可能已经有别的客户端在跑任务

    return {
      node: root,
      cleanup: () => {
        if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
        const r = lightboxEl;
        if (r) closeLightbox();
      },
    };
  },
};
