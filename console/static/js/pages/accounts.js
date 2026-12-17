/* ============================================================
   pages/accounts.js —— 账号池
   一行一个号：左边身份 + 额度条（条在名字下面），中间今日用量与健康信息，右边操作。
   号一多就折叠：正常的号压成一行（约 52px），有问题的（失效/停用/3 天内到期）
   默认展开成完整版；列表头可「全部展开 / 全部收起」。
   ============================================================ */

import {
  api, h, esc, fmtInt, fmtAgo, fmtTime, fmtPct, fmtTok, fmtPts,
  ledTag, toast, toastError, copyBox, countUp, accSeqMap, seqNo,
  openModal, closeModal,
} from '../core.js';

const STATE_KIND = { active: 'ok', disabled: 'warn', expired: 'bad' };
// 接口给的是原始英文状态词，界面上要说人话
const STATE_LABEL = { active: '正常', disabled: '已停用', expired: '已失效' };


/* 有问题的号排前面：失效 → 停用 → 正常；同组按 id */
function rank(a) {
  if (a.status === 'expired') return 0;
  if (a.status === 'disabled') return 1;
  return 2;
}

/* 额度条：没拿到上游数据时先占位，别显示 0 骗人 */
function quotaHtml(w) {
  if (!w) return `<div class="acc-bar"><i style="width:0%"></i></div>
    <div class="acc-quota-num"><span class="cell-mute">额度读取中…</span></div>`;
  if (!w.ok || w.used === null || w.total === null) {
    return `<div class="acc-bar"><i style="width:0%"></i></div>
      <div class="acc-quota-num"><span class="cell-mute">额度读取失败 · 上游没给数</span></div>`;
  }
  const pct = Number(w.percent) || 0;
  const cls = pct > 90 ? ' is-alert' : pct > 70 ? ' is-warn' : '';
  return `<div class="acc-bar${cls}"><i style="width:${Math.min(100, pct).toFixed(1)}%"></i></div>
    <div class="acc-quota-num">${esc(fmtPts(w.used))} / ${esc(fmtPts(w.total))}
      <em>${esc(fmtPct(pct))}</em></div>`;
}

function usageHtml(t) {
  if (!t) return '今日用量读取中…';
  if (!t.requests) return '今日还没有请求';
  return `今日 ${esc(fmtInt(t.requests))} 次 · 输入 ${esc(fmtTok(t.prompt))} · 输出 ${esc(fmtTok(t.completion))} · 消耗 ${esc(fmtPts(t.spend))}`;
}

/* 卡片只放这几样：是谁、额度用掉多少、还剩多久、启停。
   今日用量、上次使用、在途、完整指纹、凭证、备注都收进点开的详情弹窗。 */
function rowHtml(a, seq) {
  const kind = STATE_KIND[a.status] || 'idle';
  const stateText = a.status === 'active' ? '正常' : (STATE_LABEL[a.status] || a.status);
  const tag = ledTag(stateText, kind);
  const bad = a.status === 'expired' ? ' is-bad' : '';
  const q36 = String(a.qimei36 || '').toLowerCase();
  const q36Short = q36 ? q36.slice(0, 8) + '…' + q36.slice(-4) : '全局';
  const days = a.days_left;
  const expText = days === null || days === undefined
    ? '有效期未知'
    : days < 0 ? `有效期已过 ${Math.abs(days).toFixed(0)} 天` : `有效期 ${days.toFixed(0)} 天`;
  const expCls = (days !== null && days !== undefined && days < 0) ? ' is-bad'
    : (days !== null && days !== undefined && days < 4) ? ' is-warn' : '';
  const cur = a.current ? ' is-current' : '';
  return `<article class="acc-item${bad}${cur}" data-id="${a.id}" role="button" tabindex="0" title="点击查看详情">
      <div class="acc-idline">
        <span class="acc-id">${esc(seqNo(seq, a.id, '#' + a.id))}</span>
        <span class="acc-oid" title="OpenID 前 6 位（脱敏）">${esc(a.openid || a.tail || '')}</span>
        <span class="acc-q36${q36 ? '' : ' is-global'}" title="${esc(q36 || '未单独设置，沿用全局 marvis_qimei36')}">指纹 <span class="acc-q36-val">${esc(q36Short)}</span></span>
        ${tag}
        ${a.current ? '<span class="acc-cur">使用中</span>' : ''}
        <span class="acc-exp${expCls}">${esc(expText)}</span>
      </div>
      <div class="acc-quota" data-slot="quota">${quotaHtml(a.wallet)}</div>
      <div class="acc-acts">
        <button class="btn btn-xs btn-ghost" data-act="toggle" type="button">${a.status === 'active' ? '停用' : '启用'}</button>
        <button class="btn btn-xs btn-ghost" data-act="switch" type="button"${a.current ? ' disabled' : ''}>切到此号</button>
        <button class="btn btn-xs btn-ghost acc-more" data-act="detail" type="button" title="账号详情" aria-label="账号详情">⋯</button>
      </div>
    </article>`;
}

/* 详情弹窗：卡片上省掉的那些信息，全在这里一次看全 */
function detailBody(a) {
  const t = a.today || {};
  const w = a.wallet || {};
  const q36 = String(a.qimei36 || '').toLowerCase();
  const days = a.days_left;
  const expText = days === null ? '未知' : days < 0 ? `已过期 ${Math.abs(days)} 天` : `${days.toFixed(0)} 天`;
  const walletText = (w.ok && w.used !== null && w.used !== undefined)
    ? `${fmtPts(w.used)} / ${fmtPts(w.total)}（${fmtPct(w.percent)}）`
    : (w.used === undefined ? '读取中…' : '读取失败 · 上游没给数');
  const todayText = t.requests
    ? `${fmtInt(t.requests)} 次 · 输入 ${fmtTok(t.prompt)} · 输出 ${fmtTok(t.completion)} · 消耗 ${fmtPts(t.spend)}`
    : (t.requests === undefined ? '读取中…' : '今日还没有请求');
  const probeRow = (() => {
    const pr = probeCache[String(a.id)];
    if (!pr) return [];
    const text = pr.ok
      ? `${pr.status} · ${fmtInt(pr.ms)}ms（${fmtTime(pr.at)}）`
      : `${pr.msg || '失败'}（${fmtTime(pr.at)}）`;
    return [['最近探活', text, pr.ok ? 'wide is-probe' : 'wide is-probe is-probe-bad']];
  })();
  /* 每个格子：k 是标签、v 是值，第三位控制附加类（wide=整行、mono=等宽）。
     手机上一行放两格，长文本（用量/额度/指纹/凭证）占整行，比原来一列到底短一半。 */
  const items = [
    ...probeRow,
    ['状态', (STATE_LABEL[a.status] || a.status) + (a.current ? ' · 在岗' : '')],
    ['剩余有效期', expText + (a.expiry_warn ? ` · ${a.expiry_warn}` : '')],
    ['在途请求', String(a.inflight === undefined ? 0 : a.inflight)],
    ['成功 / 失败', `${fmtInt(a.ok_count)} / ${fmtInt(a.fail_count)}`],
    ['上次使用', a.last_used ? `${fmtTime(a.last_used)}（${fmtAgo(a.last_used)}）` : '从未使用', 'wide'],
    ['今日用量', todayText, 'wide'],
    ['池内额度', walletText, 'wide'],
    ['设备指纹', q36 || '未单独设置，沿用全局', 'wide mono q36'],
    ['凭证', `token ${fmtInt(a.token_len)} 字符 · ${a.has_refresh ? '有 refresh' : '无 refresh'}`, 'wide'],
  ];
  return h(`<div class="acc-detail">
      <div class="acc-kv-list">${items.map(([k, v, cls]) => `<div class="acc-kv${cls ? ' ' + cls : ''}"><span class="k">${esc(k)}</span><span class="v">${esc(v)}${cls && cls.includes('q36') ? `<button class="acc-q36-refresh" data-act="rotate-qimei" data-id="${a.id}" title="换一枚设备码（生成新的设备指纹后重新探活）" aria-label="换设备码"><svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.9-4.2"/><path d="M13.5 2.2v3.1h-3.1"/></svg></button>` : ''}</span></div>`).join('')}</div>
      <div class="acc-detail-note">
        <span class="acc-detail-note-label">备注</span>
        <span class="acc-detail-note-text">${esc(a.note || '—')}</span>
      </div>
    </div>`);
}

/* 探活结果写到弹窗里：不依赖整页重绘，点完立刻能看到 */
function showProbeRow(id) {
  /* 探活结果写进 probeCache，任何一次重绘（paint → refreshOpenDetail）都会把它渲染成
     第一格；这里只做「不等重绘、立刻显示」，直接改已打开弹窗里那一格。 */
  const pr = probeCache[String(id)];
  const bodyEl = document.getElementById('modal-body');
  if (!pr || !bodyEl) return;
  const list = bodyEl.querySelector('.acc-kv-list');
  if (!list) return;
  const text = pr.ok
    ? `${pr.status} · ${fmtInt(pr.ms)}ms（${fmtTime(pr.at)}）`
    : `${pr.msg || '失败'}（${fmtTime(pr.at)}）`;
  let cell = list.querySelector('.acc-kv.is-probe');
  if (!cell) {
    cell = document.createElement('div');
    cell.innerHTML = '<span class="k">最近探活</span><span class="v"></span>';
    list.insertBefore(cell, list.firstChild);
  }
  cell.className = 'acc-kv wide is-probe' + (pr.ok ? '' : ' is-probe-bad');
  const v = cell.querySelector('.v');
  if (v) v.textContent = text;
}

/* 详情弹窗里「设备指纹」后面的刷新图标：换一枚新设备码 */
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('.acc-q36-refresh');
  if (!btn || btn.disabled) return;
  const id = btn.dataset.id;
  btn.disabled = true;
  btn.classList.add('is-busy');
  try {
    const r = await api.post(`/admin/accounts/${id}/rotate_qimei`, {});
    const q = String(r.qimei36 || '');
    toast(`#${id} 设备码已更换 · ${q.slice(0, 6)}…${q.slice(-4)}`, 'good');
    await reloadRef();
  } catch (err) {
    toastError(err);
    btn.disabled = false;
  } finally {
    btn.classList.remove('is-busy');
  }
});


let probeCache = {};   // id -> {status, ms, actual_model, at, ok, msg}
let rowsCacheRef = () => [];
let reloadRef = () => {};
let detailOpen = null;   // 当前详情弹窗对应的账号 id

/* 详情里的「今日用量 / 上游额度」要二次请求才有，数据晚到时把已打开的弹窗重画一遍 */
function refreshOpenDetail() {
  if (!detailOpen) return;
  const root = document.getElementById('modal-root');
  if (!root || root.hidden) { detailOpen = null; return; }
  const a = rowsCacheRef().find((x) => String(x.id) === String(detailOpen));
  if (!a) return;
  const bodyEl = document.getElementById('modal-body');
  if (!bodyEl) return;
  bodyEl.innerHTML = '';
  bodyEl.appendChild(detailBody(a));
}

function openDetail(id) {
  const a = rowsCacheRef().find((x) => String(x.id) === String(id));
  if (!a) return;
  detailOpen = String(a.id);
  const seq = accSeqMap(rowsCacheRef());
  const title = `${seqNo(seq, a.id, '#' + a.id)} 账号详情`;
  const body = detailBody(a);
  const fail = (e, btn) => { toastError(e); if (btn) btn.disabled = false; };
  const actions = [
    {
      label: a.current ? '使用中' : '切到此号',
      kind: a.current ? 'btn-ghost' : 'btn-primary',
      onClick: async (btn) => {
        if (a.current) return;
        btn.disabled = true;
        try { await api.post(`/admin/accounts/${a.id}/use`, {}); toast(`已切到 #${a.id}`, 'good'); closeModal(); await reloadRef(); }
        catch (e) { fail(e, btn); }
      },
    },
    {
      label: '探活',
      onClick: async (btn) => {
        btn.disabled = true;
        const label = btn.textContent;
        btn.textContent = '探测中…';
        try {
          const r = await api.post(`/admin/accounts/${a.id}/probe`, {});
          const pr = (r && r.probe) || {};
          probeCache[String(a.id)] = {
            ok: pr.ok !== false,
            status: pr.status || 0,
            ms: pr.ms || 0,
            actual_model: pr.actual_model || '',
            msg: pr.msg || pr.code || '',
            at: Math.floor(Date.now() / 1000),
          };
          if (probeCache[String(a.id)].ok) {
            toast(`#${a.id} 探活 ${pr.status} · ${fmtInt(pr.ms)}ms`, 'good');
          } else {
            toast(`#${a.id} 探活失败：${pr.msg || pr.code || '未知原因'}`, 'bad');
          }
          showProbeRow(a.id);
          try { await reloadRef(); } catch (_) { /* 列表刷新失败不影响弹窗里的结果 */ }
        } catch (e) { fail(e, btn); }
        finally { btn.textContent = label; btn.disabled = false; }
      },
    },
    {
      label: '续期',
      onClick: async (btn) => {
        btn.disabled = true;
        try { await api.post(`/admin/accounts/${a.id}/refresh`, {}); toast(`#${a.id} 已续期`, 'good'); closeModal(); await reloadRef(); }
        catch (e) { fail(e, btn); }
      },
    },
    {
      label: '启用',
      onClick: async (btn) => {
        btn.disabled = true;
        try {
          await api.post(`/admin/accounts/${a.id}/enable`);
          toast(`#${a.id} 已启用`, 'good');
          closeModal(); await reloadRef();
        } catch (e) { fail(e, btn); }
      },
    },
    {
      label: '停用',
      onClick: async (btn) => {
        btn.disabled = true;
        try {
          await api.post(`/admin/accounts/${a.id}/disable`);
          toast(`#${a.id} 已停用`, 'good');
          closeModal(); await reloadRef();
        } catch (e) { fail(e, btn); }
      },
    },
    { label: '改备注', onClick: () => editNote(a) },
    {
      label: '删除', kind: 'btn-danger',
      onClick: async (btn) => {
        if (!window.confirm(`确定删除 #${a.id}？这个号会连同凭证一起移除，撤不回来。`)) return;
        btn.disabled = true;
        try { await api.post(`/admin/accounts/${a.id}/delete`); toast(`已删除 #${a.id}`, 'good'); closeModal(); await reloadRef(); }
        catch (e) { fail(e, btn); }
      },
    },
  ];
  openModal({ title, body, actions });
}

function editNote(a) {
  detailOpen = null;
  const body = h(`<div class="stack" style="gap:10px">
      <div class="field">
        <label class="field-label" for="acc-note-in">备注</label>
        <input class="input" id="acc-note-in" type="text" maxlength="200"
               placeholder="这个号用在哪、怎么来的…" value="${esc(a.note || '')}">
      </div>
    </div>`);
  const input = body.querySelector('#acc-note-in');
  openModal({
    title: `#${a.id} 备注`,
    body,
    actions: [
      {
        label: '保存', kind: 'btn-primary',
        onClick: async (btn) => {
          btn.disabled = true;
          try {
            await api.post(`/admin/accounts/${a.id}/note`, { note: input.value.trim() });
            toast(`#${a.id} 备注已保存`, 'good');
            closeModal();
            await reloadRef();
          } catch (e) { toastError(e); btn.disabled = false; }
        },
      },
      { label: '取消', onClick: () => closeModal() },
    ],
  });
  setTimeout(() => { input.focus(); input.select(); }, 60);
}

export default {
  sub: '手动选号：服务端只用「使用中」那一个号，不自动轮换、不自动换号。要换就在行上点「切到此号」。',

  async render() {
    const root = h(`<div class="stack"></div>`);

    /* ---------------- 读数带 ---------------- */
    const strip = h(`<div class="strip">
      <div class="readout is-good"><span class="readout-label">正常</span>
        <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">个</span></span>
        <span class="readout-note" data-note="act">—</span></div>
      <div class="readout"><span class="readout-label">在岗</span>
        <span class="readout-value"><span class="rv-main">—</span></span>
        <span class="readout-note" data-note="cur">—</span></div>
      <div class="readout"><span class="readout-label">已失效</span>
        <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">个</span></span>
        <span class="readout-note" data-note="exp">—</span></div>
      <div class="readout"><span class="readout-label">池内额度</span>
        <span class="readout-value"><span class="rv-main">—</span></span>
        <span class="readout-note" data-note="quota">读取上游额度…</span></div>
    </div>`);

    /* ---------------- 加号面板 ---------------- */
    const addPanel = h(`
      <div class="block" id="add-panel" style="display:none">
        <div class="shead"><span class="shead-label">加号</span><span class="shead-rule"></span>
          <span class="shead-meta">授权链接约 5 分钟有效</span></div>
        <div class="well" style="padding:16px">
          <p class="field-hint" style="margin:0 0 12px">
            ⚠️ <strong>别连着加号</strong>：短时间内加超过两个号会直接招来风控（新号一登录就
            <code>403 / 4100404</code>，严重时整池暂停）。加完一个先用它跑一句话，确认能出内容，再加下一个。
          </p>
          <div class="form-row">
            <div class="field" style="min-width:150px">
              <label class="field-label" for="login-type">登录方式</label>
              <select class="select" id="login-type">
                <option value="QC">QQ 登录</option>
                <option value="WX">微信登录</option>
              </select>
            </div>
            <button class="btn btn-primary" id="login-start">生成授权链接</button>
          </div>
          <div id="login-step2" style="display:none;margin-top:16px">
            <div class="field">
              <span class="field-label">在手机浏览器打开</span>
              <div id="login-url"></div>
              <p class="field-hint" id="login-hint"></p>
              <p class="field-hint" id="login-expire"></p>
            </div>
            <div class="field" style="margin-top:16px">
              <label class="field-label" for="login-text">把落地页整段内容粘回来</label>
              <textarea class="textarea" id="login-text" placeholder="JSON 正文优先；没有就贴地址栏整条 URL"></textarea>
              <p class="field-hint">回填后调用 <code>POST /admin/login/exchange</code>，凭证直接入库，不会回显明文。</p>
            </div>
            <div class="row" style="margin-top:12px">
              <button class="btn btn-primary" id="login-exchange">兑换并加入池子</button>
              <button class="btn btn-ghost" id="login-cancel">取消</button>
            </div>
          </div>
        </div>
      </div>`);

    const addBtn = h(`<button class="btn btn-xs btn-primary" id="add-open" type="button">＋ 加号</button>`);
    addBtn.addEventListener('click', () => {
      const open = addPanel.style.display === 'none';
      addPanel.style.display = open ? '' : 'none';
      addBtn.textContent = open ? '收起' : '＋ 加号';
      if (open) {
        addPanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        document.getElementById('login-type').focus();
      }
    });

    /* 一键探测：以前每行一个「探测」，号多了要点 N 次；现在列表头一次全打（并发 4 路）。
       结果用列表上方居中的气泡弹一下，2 秒后自己消失——不用全局吐司（在右下角，离按钮太远）。 */
    const probeNote = h(`<div class="acc-probe-note" id="probe-note" style="display:none"><span class="acc-bubble"></span></div>`);
    const probeBubble = probeNote.querySelector('.acc-bubble');
    let probeTimer = 0;
    function sayBubble(text, kind, ms) {
      clearTimeout(probeTimer);
      /* 浮层贴到列表头的正下方、内容列居中，不挤动列表 */
      const hb = head.getBoundingClientRect();
      const cb = cardsWrap.getBoundingClientRect();
      probeNote.style.left = cb.left + 'px';
      probeNote.style.width = cb.width + 'px';
      probeNote.style.top = (hb.bottom + 6) + 'px';
      probeNote.style.display = '';
      probeBubble.className = 'acc-bubble' + (kind ? ' is-' + kind : '');
      probeBubble.textContent = text;
      probeBubble.classList.remove('is-out');
      /* 重新触发入场动画：摘掉节点再放回 */
      void probeBubble.offsetWidth;
      if (ms > 0) {
        probeTimer = setTimeout(() => {
          probeBubble.classList.add('is-out');
          probeTimer = setTimeout(() => { probeNote.style.display = 'none'; }, 220);
        }, ms);
      }
    }
    const probeAllBtn = h(`<button class="btn btn-xs btn-ghost" id="probe-all" type="button">一键探测</button>`);
    probeAllBtn.addEventListener('click', async () => {
      const label = probeAllBtn.textContent;
      probeAllBtn.disabled = true;
      probeAllBtn.textContent = '探测中…';
      sayBubble('正在探测（并发 4）…', '', 0);
      try {
        const r = await api.post('/admin/accounts/probe-all', {});
        const res = r.results || [];
        const secs = ((r.ms || 0) / 1000).toFixed(1);
        const at = new Date().toLocaleTimeString('zh-CN', { hour12: false });
        /* 一键探测的结果直接记进 probeCache：之后点开任一账号详情，
           「最近探活」那一格就是这次的结果，不用再单独点一次探活。 */
        const stamp = Math.floor(Date.now() / 1000);
        for (const x of res) {
          probeCache[String(x.id)] = {
            ok: x.ok !== false,
            status: x.status || 0,
            ms: x.ms || 0,
            actual_model: x.actual_model || '',
            msg: x.msg || x.code || '',
            at: stamp,
          };
        }
        if (res.length && detailOpen) refreshOpenDetail();
        if (!res.length) {
          sayBubble('池子里还没有号', 'bad', 2000);
        } else if (res.every((x) => x.ok)) {
          sayBubble(`探测 ${res.length}/${res.length} 全部通过 · ${secs}s · ${at}`, 'good', 2000);
        } else {
          const bad = res.filter((x) => !x.ok)
            .map((x) => `#${x.id}${x.status ? ' ' + x.status : ''}${x.msg ? ' ' + String(x.msg).slice(0, 60) : ''}`);
          sayBubble(`探测 ${r.passed}/${r.total} 通过 · ${secs}s · ${at} —— ${bad.join('；')}`, 'bad', 2000);
        }
        await reload();
      } catch (err) {
        sayBubble('探测失败：' + (err && err.message ? err.message : String(err)), 'bad', 2000);
      } finally {
        probeAllBtn.disabled = false;
        probeAllBtn.textContent = label;
      }
    });

    /* ---------------- 列表 ---------------- */
    const cardsWrap = h(`<div class="acc-list"></div>`);
    const detailMap = new Map();
    let rowsCache = [];
    let countsCache = {};

    function view(a) {
      const d = detailMap.get(a.id);
      return d ? { ...a, ...d } : a;
    }

    function paint(rows, counts) {
      rowsCache = rows;
      if (counts) countsCache = counts;
      const c = countsCache || {};
      const cells = strip.querySelectorAll('.rv-main');
      countUp(cells[0], c.active || 0, (v) => String(Math.round(v)));
      countUp(cells[2], c.expired || 0, (v) => String(Math.round(v)));
      strip.children[0].classList.toggle('is-alert', (c.expired || 0) > 0);
      strip.children[2].classList.toggle('is-alert', (c.expired || 0) > 0);

      const notes = strip.querySelectorAll('[data-note]');
      const expiring = rows.filter((a) => a.days_left !== null && a.days_left >= 0 && a.days_left < 4);
      notes[0].textContent = `共 ${c.total || 0} 个号在池子里`;
      /* 「在岗」这格放当前号：所有请求都走它（不再轮换） */
      const curRow = rows.find((a) => a.current) || rows.find((a) => a.id === c.active_id) || null;
      cells[1].textContent = curRow ? seqNo(accSeqMap(rows), curRow.id, '#' + curRow.id) : '—';
      notes[1].textContent = curRow ? '所有请求都走这个号' : '没有可用的在岗号';
      notes[2].textContent = (c.expired || 0) > 0 ? '需重新授权才能恢复' : '没有失效的号';
      if (expiring.length) notes[3].textContent = `${expiring.length} 个号即将到期`;

      const sorted = rows.slice().sort((x, y) => rank(x) - rank(y) || x.id - y.id);
      const seq = accSeqMap(rows);
      cardsWrap.innerHTML = sorted.map((a) => rowHtml(view(a), seq)).join('');
      refreshOpenDetail();
    }

    async function reload() {
      const data = await api.get('/admin/accounts');
      paint(data.accounts || [], data.counts);

      /* 额度与今日用量是第二次请求：上游钱包最慢 25 秒，
         先把状态、按钮放出来，别让整页等在那儿转圈。 */
      api.get('/admin/accounts?detail=1').then((d) => {
        const detail = (d && d.accounts) || [];
        if (!detail.length) return;
        let used = 0; let total = 0; let got = false;
        detail.forEach((a) => {
          detailMap.set(a.id, { today: a.today, wallet: a.wallet });
          if (a.wallet && a.wallet.ok) {
            used += Number(a.wallet.used) || 0;
            total += Number(a.wallet.total) || 0;
            got = true;
          }
        });
        /* 整排重画：折叠态与展开态的额度块结构不同，逐节点改容易漏 */
        paint(rowsCache, countsCache);

        const cells = strip.querySelectorAll('.rv-main');
        if (got && total) {
          countUp(cells[3], total, fmtPts);
          const pct = (used / total) * 100;
          strip.children[3].querySelector('[data-note="quota"]').textContent =
            `已用 ${fmtPts(used)} · ${fmtPct(pct)}`;
          strip.children[3].classList.toggle('is-alert', pct > 90);
        } else {
          cells[3].textContent = '—';
          strip.children[3].querySelector('[data-note="quota"]').textContent = '上游额度读取失败';
        }
      }).catch(() => {
        strip.children[3].querySelector('[data-note="quota"]').textContent = '上游额度读取失败';
      });
    }

    /* ---------------- 行交互：点开详情 ---------------- */
    rowsCacheRef = () => rowsCache.map((a) => view(a));
    reloadRef = reload;

    /* 卡片上的行内动作：启用 / 停用 / 切到此号 / ⋯（详情） */
    cardsWrap.addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-act]');
      if (btn && !btn.disabled) {
        const card = btn.closest('.acc-item');
        const id = card.dataset.id;
        const act = btn.dataset.act;
        if (act === 'detail') { openDetail(id); return; }
        btn.disabled = true;
        try {
          if (act === 'toggle') {
            const a = rowsCacheRef().find((x) => String(x.id) === String(id));
            const wasActive = a ? a.status === 'active' : true;
            await api.post(`/admin/accounts/${id}/${wasActive ? 'disable' : 'enable'}`);
            toast(`#${id} 已${wasActive ? '停用' : '启用'}`, 'good');
          } else if (act === 'switch') {
            await api.post(`/admin/accounts/${id}/use`, {});
            toast(`已切到 #${id}`, 'good');
          }
          await reloadRef();
        } catch (err) { toastError(err); btn.disabled = false; }
        return;
      }
      const card = e.target.closest('.acc-item');
      if (card) openDetail(card.dataset.id);
    });
    cardsWrap.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const card = e.target.closest('.acc-item');
      if (!card) return;
      e.preventDefault();
      openDetail(card.dataset.id);
    });

    /* ---------------- 加号交互 ---------------- */
    const typeSel = addPanel.querySelector('#login-type');
    const startBtn = addPanel.querySelector('#login-start');
    const step2 = addPanel.querySelector('#login-step2');
    const urlBox = addPanel.querySelector('#login-url');
    const hintEl = addPanel.querySelector('#login-hint');
    const expireEl = addPanel.querySelector('#login-expire');

    startBtn.addEventListener('click', async () => {
      startBtn.disabled = true;
      startBtn.textContent = '生成中…';
      try {
        const r = await api.post('/admin/login/start', { type: typeSel.value });
        urlBox.innerHTML = '';
        urlBox.appendChild(copyBox(r.url, '授权链接'));
        hintEl.textContent = r.hint || '';
        expireEl.textContent = r.expires_note || '';
        step2.style.display = '';
        addPanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } catch (err) {
        toastError(err);
      } finally {
        startBtn.disabled = false;
        startBtn.textContent = '重新生成链接';
      }
    });

    addPanel.querySelector('#login-cancel').addEventListener('click', () => {
      step2.style.display = 'none';
      urlBox.innerHTML = '';
      addPanel.querySelector('#login-text').value = '';
    });

    addPanel.querySelector('#login-exchange').addEventListener('click', async (e) => {
      const btn = e.target;
      const text = addPanel.querySelector('#login-text').value.trim();
      if (!text) { toast('先粘贴落地页内容', 'bad'); return; }
      btn.disabled = true;
      btn.textContent = '兑换中…';
      try {
        const r = await api.post('/admin/login/exchange', { text });
        const probe = r.probe || {};
        toast(`已加入池子 #${r.id}（${r.source}），探测${probe.ok ? '通过' : '未通过'}`, probe.ok ? 'good' : 'bad');
        step2.style.display = 'none';
        urlBox.innerHTML = '';
        addPanel.querySelector('#login-text').value = '';
        await reload();
      } catch (err) {
        toastError(err);
      } finally {
        btn.disabled = false;
        btn.textContent = '兑换并加入池子';
      }
    });

    /* ---------------- 组装 ---------------- */
    const head = h(`<div class="shead">
      <span class="shead-label">账号池</span><span class="shead-rule"></span>
      <span class="shead-meta">点任意一行看详情、改备注、切号</span>
    </div>`);
    head.appendChild(probeAllBtn);
    head.appendChild(addBtn);

    root.appendChild(strip);
    root.appendChild(addPanel);
    root.appendChild(head);
    root.appendChild(probeNote);
    root.appendChild(cardsWrap);

    await reload();

    return { node: root };
  },
};
