/* ============================================================
   pages/models.js —— 模型
   /v1/models 是客户端真正看到的那份清单。
   上半页画「槽位 → 上游真实模型 → 路由到它的名字」，
   真实模型名只能靠探测（POST /admin/models/probe）拿到。
   ============================================================ */

import {
  api, h, esc, fmtInt, fmtCompact, countUp, toast, toastError,
} from '../core.js';

const CAP_LABEL = { text: '文本', vision: '视觉', image: '出图', tools: '工具', reasoning: '推理' };

/* 探测时间只留「时:分」，今天以前补上日期，免得跨天看不出来。 */
function fmtProbeAt(at) {
  if (!at) return '';
  const m = String(at).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return String(at);
  const [, yy, mm, dd, hh, mi] = m;
  const now = new Date();
  const sameDay = now.getFullYear() === +yy && now.getMonth() + 1 === +mm && now.getDate() === +dd;
  return sameDay ? `${hh}:${mi}` : `${mm}-${dd} ${hh}:${mi}`;
}

export default {
  sub: '对外暴露的模型清单。多个名字可能落在同一个上游槽位上——那是刻意的路由，不是重复。',

  async render() {
    const root = h(`<div class="stack"></div>`);
    let payload = null;

    async function load() {
      payload = await api.get('/v1/models');
    }

    try {
      await load();
    } catch (e) {
      return { node: h(`<div class="notice is-bad">读不到 /v1/models：${esc(e.message)}</div>`) };
    }

    function paint() {
      root.textContent = '';
      const models = payload.data || [];
      const probe = payload.slot_probe || {};
      const probedAt = probe.at || '';
      const probedSlots = probe.slots || [];
      const probeMap = new Map(probedSlots.map((it) => [it.slot, it]));

      const slots = new Set(models.map((m) => m.marvis_slot).filter(Boolean));
      const maxCtx = models.reduce((s, m) => Math.max(s, m.context_window || 0), 0);
      const maxOut = models.reduce((s, m) => Math.max(s, m.max_output_tokens || 0), 0);

      const strip = h(`<div class="strip">
        <div class="readout"><span class="readout-label">模型</span>
          <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">个</span></span>
          <span class="readout-note">客户端看到的名字（表里按槽位合并）</span></div>
        <div class="readout"><span class="readout-label">上游槽位</span>
          <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">个</span></span>
          <span class="readout-note">真正的路由目的地</span></div>
        <div class="readout"><span class="readout-label">最大上下文</span>
          <span class="readout-value"><span class="rv-main">0</span></span>
          <span class="readout-note">按厂商公开规格填</span></div>
        <div class="readout"><span class="readout-label">单次输出上限</span>
          <span class="readout-value"><span class="rv-main">0</span></span>
          <span class="readout-note">单次响应最多 token</span></div>
      </div>`);

      const cells = strip.querySelectorAll('.rv-main');
      countUp(cells[0], models.length, fmtInt);
      countUp(cells[1], slots.size, fmtInt);
      countUp(cells[2], maxCtx, fmtCompact);
      countUp(cells[3], maxOut, fmtCompact);

      /* ---- 槽位 → 真实模型 → 路由名 ---- */
      const bySlot = new Map();
      models.forEach((m) => {
        const s = m.marvis_slot || '—';
        if (!bySlot.has(s)) bySlot.set(s, []);
        bySlot.get(s).push(m);
      });
      // 探测过但清单里没有的槽位（比如预算表里有、没挂别名）也先收进来。
      probedSlots.forEach((it) => {
        if (it.slot && !bySlot.has(it.slot)) bySlot.set(it.slot, []);
      });
      // 但它们如果没挂任何模型名，就不在这里列卡片：既不在 /v1/models 里，也没有路由名
      // 可对应，列出来只是一张写着「没有模型挂在这个槽位上」的空卡。数量与名字记到脚注。
      const hiddenSlots = [];
      bySlot.forEach((list, slot) => {
        if (!list.length) { hiddenSlots.push(slot); bySlot.delete(slot); }
      });

      const passed = probedSlots.filter((it) => it.ok).length;
      const metaText = probedAt
        ? `探测 ${probedSlots.length} 个槽位 · ${passed}/${probedSlots.length} 通 · 探于 ${fmtProbeAt(probedAt)}${probe.account ? `（#${probe.account.id}）` : ''}${probe.auto ? ' · 自动' : ' · 手动'}`
        : '还没自动探测过，下面的「真实模型」是空的；等启动后的第一轮，或点右边的按钮';

      const probeBtn = h(`<button class="btn btn-sm" id="probe-slots">${probedAt ? '重新探测' : '探测槽位'}</button>`);

      const slotList = h(`<div class="stack" style="gap:10px">
        ${Array.from(bySlot.entries()).map(([slot, list]) => {
          const hit = probeMap.get(slot);
          /* 「真实模型」一律用响应体里的 model：那是上游回显的规范模型名。
             Marvis-Actual-Model 头是内部代号（deepseek-v4.1-flash-external），
             两边写法不同、有时还只有头里有名字，所以头只放 title 备查。 */
          const bodyName = hit ? (hit.body_model || hit.actual_model || '') : '';
          const hdrName = hit ? (hit.actual_model || '') : '';
          const hdrTitle = hdrName ? `响应头：${hdrName}` : '';
          let real;
          if (!hit) {
            real = `<span class="cell-mute">未探测</span>`;
          } else if (hit.ok && hit.odd) {
            real = `<span class="slot-real mono is-odd" title="${esc(hdrTitle || '上游没报出模型名')}">${esc(bodyName || '（上游没报名字）')}</span>
              <span class="micro">疑似非对话槽位</span>`;
          } else if (hit.ok) {
            real = `<span class="slot-real mono" title="${esc(hdrTitle)}">${esc(bodyName || '（上游没报名字）')}</span>`;
          } else {
            real = `<span class="slot-real is-bad" title="${esc(hit.msg || '')}">探测失败 · ${esc(String(hit.status || '—'))}${hit.msg ? ` · ${esc(hit.msg.slice(0, 60))}` : ''}</span>`;
          }
          const when = hit
            ? `<span class="slot-ms">${hit.ms != null ? `${hit.ms} ms` : ''}${hit.ok ? '' : ' · 没拿到'}</span>`
            : '';
          const claude = (hit && hit.claude) || [];
          const ids = list.map((m) => m.id);
          const routeChips = ids.length
            ? ids.map((id) => `<span class="tag tag-idle">${esc(id)}</span>`).join('')
            : '<span class="cell-mute">没有模型挂在这个槽位上</span>';
          const claudeHtml = claude.length
            ? `<div class="row-tight slot-claude">${claude.map((n) => `<span class="tag tag-mute" title="claude 兼容名，落到同一个槽位">${esc(n)}</span>`).join('')}</div>`
            : '';
          return `<div class="slot">
            <div class="slot-head">
              <span class="slot-name">${esc(slot)}</span>
              ${when}
              <span class="micro" style="margin-left:auto">${ids.length} 个模型名${claude.length ? ` · ${claude.length} 个兼容名` : ''}</span>
            </div>
            <div class="slot-row">
              <span class="micro slot-label">真实模型</span>
              ${real}
            </div>
            <div class="slot-row">
              <span class="micro slot-label">路由名</span>
              <div class="row-tight">${routeChips}</div>
            </div>
            ${claudeHtml}
          </div>`;
        }).join('')}
      </div>`);

      /* ---- 模型表 ---- */
      // 一行一个槽位：同一个槽位挂多个名字时（HY-Vision-2.0-instruct / marvis-vision），
      // 它们是同一个上游模型的不同叫法，分行列会让人以为是两个模型。
      const rowGroups = [];
      const groupIndex = new Map();
      models.forEach((m) => {
        const key = m.marvis_slot || `id:${m.id}`;
        if (!groupIndex.has(key)) {
          groupIndex.set(key, rowGroups.length);
          rowGroups.push({ first: m, others: [] });
        } else {
          rowGroups[groupIndex.get(key)].others.push(m);
        }
      });

      const table = h(`<div class="tbl-wrap">
        <table class="tbl is-models">
          <thead><tr>
            <th style="width:21%">模型</th><th style="width:12%">槽位</th>
            <th style="width:17%">真实模型</th>
            <th style="width:14%">能力</th>
            <th class="r" style="width:7%">上下文</th><th class="r" style="width:8%">输出上限</th>
            <th style="width:21%">别名</th>
          </tr></thead>
          <tbody>
            ${rowGroups.map(({ first: m, others }) => {
              const caps = [m, ...others].reduce((acc, x) => {
                Object.entries(x.capabilities || {}).forEach(([k, v]) => { if (v) acc[k] = true; });
                return acc;
              }, {});
              const capHtml = Object.keys(CAP_LABEL)
                .filter((k) => caps[k])
                .map((k) => `<span class="tag tag-ok">${esc(CAP_LABEL[k])}</span>`).join('');
              // 同一槽位下的其它名字（例如 marvis-vision 与 HY-Vision-2.0-instruct）
              // 和各自的友好别名一起进「别名」列，不再各占一行——它们本来就是一个模型。
              const alts = others.map((o) => o.id)
                .concat(...[m, ...others].map((x) => (x.alt_ids || []).filter(Boolean)));
              const dn = m.display_name || m.name || '';
              const desc = [m.description].concat(others.map((o) => o.description)).filter(Boolean).join(' / ');
              const hit = m.marvis_slot ? probeMap.get(m.marvis_slot) : null;
              const realCell = !hit
                ? '<span class="cell-mute">未探测</span>'
                : (hit.ok
                  ? `<span class="mono${hit.odd ? ' cell-mute' : ''}" title="${esc(`响应头：${hit.actual_model || '—'} · 探于 ${m.probed_at || '—'}`)}">${esc(hit.body_model || hit.actual_model || '（上游没报名字）')}</span>`
                  : '<span class="cell-bad">探测失败</span>');
              return `<tr>
                <td>
                  <div class="cell-strong mono nowrap">${esc(m.id)}</div>
                  ${dn ? `<div class="cell-note" title="${esc(desc)}">${esc(dn)}</div>` : ''}
                </td>
                <td class="nowrap mono cell-mute">${esc(m.marvis_slot || '—')}</td>
                <td class="nowrap">${realCell}</td>
                <td class="cell-caps">${capHtml || '<span class="cell-mute">—</span>'}</td>
                <td class="r">${esc(fmtCompact(m.context_window))}</td>
                <td class="r">${esc(fmtCompact(m.max_output_tokens))}</td>
                <td>
                  ${alts.length
                    ? `<div class="row-tight">${alts.map((a) =>
                        `<span class="tag tag-idle" title="${esc(a)}">${esc(a)}</span>`).join('')}</div>`
                    : '<span class="cell-mute">—</span>'}
                </td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>`);

      const head = h(`<div class="shead">
        <span class="shead-label">槽位 → 真实模型</span><span class="shead-rule"></span>
        <span class="shead-meta" id="probe-meta">${esc(metaText)}</span>
      </div>`);
      head.appendChild(probeBtn);

      root.appendChild(strip);
      root.appendChild(head);
      root.appendChild(slotList);
      if (hiddenSlots.length) {
        root.appendChild(h(`<div class="slot-hidden-note">
          另有 ${hiddenSlots.length} 个槽位没挂任何模型名（${hiddenSlots.map((n) => esc(n)).join('、')}），不在 /v1/models 里，也不在这里列卡片。</div>`));
      }
      root.appendChild(h(`<div class="shead">
        <span class="shead-label">模型清单</span><span class="shead-rule"></span>
        <span class="shead-meta">GET /v1/models</span>
      </div>`));
      root.appendChild(table);

      probeBtn.addEventListener('click', async () => {
        probeBtn.disabled = true;
        const old = probeBtn.textContent;
        probeBtn.textContent = '探测中…';
        const meta = root.querySelector('#probe-meta');
        if (meta) meta.textContent = '正在逐个槽位打上游（每发 max_tokens=1）…';
        try {
          const r = await api.post('/admin/models/probe', {});
          await load();
          paint();
          const bad = (r.slots || []).filter((x) => !x.ok);
          toast(bad.length
            ? `${r.passed}/${r.total} 个槽位通了，${bad.length} 个没探到（${bad.map((b) => b.slot).join('、')}）`
            : `${r.total} 个槽位全部探到（${(r.ms / 1000).toFixed(1)}s）`,
            bad.length ? 'warn' : 'good');
        } catch (e) {
          probeBtn.disabled = false;
          probeBtn.textContent = old;
          if (meta) meta.textContent = '探测失败：' + (e.message || e);
          toastError(e);
        }
      });
    }

    paint();
    return { node: root };
  },
};
