/* ============================================================
   pages/wiring.js —— 智能体（Agent 板块的上半页，原「接线」）
   把本机的 agent 工具（Claude Code / Codex / DSH / zcode）指向这个代理。
   写操作会改 ~/.claude 等目录；不给 key 也行 —— 服务端会自己发一把接入钥匙（mkx_）。
   卡片上的「一键配置」不带任何参数：模型、思考强度、全部模型清单和能力上限都由
   服务端按默认值一次写全（见 api/wire.py 的 default_model / DEFAULT_EFFORT）。
   ============================================================ */

import {
  api, h, esc, toast, toastError, ledTag, fmtIsoShort,
  openModal, closeModal,
} from '../core.js';

export default {
  sub: '改写本机 agent 工具的配置，让它们把请求打到这个代理上。会先备份再改，rollback 能退回去。',

  async render() {
    const root = h(`<div class="stack"></div>`);

    let agentsPayload = null;
    let modelsPayload = null;
    try {
      agentsPayload = await api.get('/v1/wire/agents');
      modelsPayload = await api.get('/v1/wire/models');
    } catch (e) {
      return { node: h(`<div class="notice is-bad">读不到配置信息：${esc(e.message)}</div>`) };
    }

    const agents = agentsPayload.agents || [];
    const modelCount = agentsPayload.model_count || 0;
    /* 卡片上不再显示「当前模型 / 思考强度」：这两样已经由服务端一次写全，
       摆出来只会让人以为还得自己挑。时间格式走 core.js 的 fmtIsoShort。 */

    /* 服务端 warnings 里混着「说明」和「真错误」。DSH 那条 profile 说明有大半行是
       推断依据，整句摊在卡片上是三行朱红字，看着像出事了 —— 这里把它压成
       「profile：web」一行灰字，原文挂 title。真错误（error / apply 失败）仍然红。 */
    function hintLine(w) {
      const text = String(w || '');
      const m = text.match(/^DSH profile\s*[:：]\s*改的是\s*([^\s（(；;，,]+)/);
      if (m) {
        return `<div class="agent-hint" title="${esc(text)}">profile：${esc(m[1])}</div>`;
      }
      return `<div class="agent-warn">${esc(text)}</div>`;
    }

    /* ---- agent 卡片 ---- */
    const cardsWrap = h(`<div class="agents"></div>`);
    const cardMeta = h(`<span class="shead-meta"></span>`);

    /* 一张卡 = 状态 + 这个工具自己的两个按钮。按钮不带参数：写什么是服务端定的
       默认模型 + 默认强度，卡片只决定「写哪一个工具」。 */
    function cardEl(a) {
      const wired = !!a.wired;
      const el = h(`<div class="agent" data-agent="${esc(a.id)}">
          <div class="agent-top">
            <div class="agent-name">
              <span class="agent-glyph" aria-hidden="true">${esc(a.glyph || '·')}</span>
              <div>
                <div class="agent-title">${esc(a.display_name)}</div>
                <div class="agent-sub">${esc(a.id)}</div>
              </div>
            </div>
            ${ledTag(a.installed ? (a.wired ? '已配置' : '未配置') : '未安装',
              a.installed ? (a.wired ? 'ok' : 'idle') : 'warn')}
          </div>

          <div>
            <div class="micro">写入</div>
            <div class="agent-model">${wired
              ? `全部 ${modelCount} 个模型可用`
              : '<span class="muted">还没配置</span>'}</div>
            ${a.applied ? `<div class="agent-path" style="margin-top:3px">${esc(fmtIsoShort(a.applied.at))}</div>` : ''}
          </div>

          <div>
            <div class="micro">配置文件</div>
            ${(a.files || []).map((f) => `<div class="agent-path">${esc(f)}</div>`).join('') || '<div class="agent-path muted">—</div>'}
          </div>

          ${a.error ? `<div class="agent-warn">${esc(a.error)}</div>` : ''}
          ${a.needs_restart ? '<div class="agent-hint">改完要重启这个工具才会生效</div>' : ''}
          ${(a.warnings || []).map((w) => hintLine(w)).join('')}

          <div class="agent-acts">
            <button class="btn btn-primary btn-sm" data-act="wire"${a.installed ? '' : ' disabled'}>${wired ? '重新配置' : '一键配置'}</button>
            <button class="btn btn-ghost btn-sm" data-act="restore"${wired ? '' : ' disabled'}>还原</button>
            <span class="agent-note" data-slot="note"></span>
          </div>
        </div>`);

      const wireBtn = el.querySelector('[data-act="wire"]');
      const restoreBtn = el.querySelector('[data-act="restore"]');
      const note = el.querySelector('[data-slot="note"]');
      const setNote = (text, kind) => {
        note.textContent = text || '';
        note.className = 'agent-note' + (kind ? ' is-' + kind : '');
      };

      wireBtn.title = a.installed
        ? `把 ${a.display_name} 一次配全：模型、能力上限、思考强度`
        : '这个工具没装，配置不了';
      restoreBtn.title = wired
        ? `把 ${a.display_name} 的配置还原成配置之前的样子`
        : '还没配置过，没有可还原的快照';

      /* 一键配置 → 重新配置：卡片的标签跟着服务端快照走，写完刷新整排卡片。
         stateWired 只在这个节点被换掉之前兜住「写成功了但刷新失败」的情况 ——
         那种时候卡上不能还显示「一键配置」，否则用户会以为没写进去。 */
      let stateWired = wired;
      wireBtn.addEventListener('click', async () => {
        wireBtn.disabled = true;
        wireBtn.textContent = '配置中…';
        setNote('');
        try {
          const r = await applyWithForce([a.id]);
          const bad = failedOf(r.results)[0];
          if (bad) throw new Error(bad.error || '配置失败');
          const res = (r.results || [])[0] || {};
          const warns = (r.warnings || []).concat(res.warnings || []);
          stateWired = true;
          // changed 为空 = 文件本来就长这样（例如路由早就手配过、被复用），
          // 这时候说「已配置」会让人以为刚写了什么，直说没改动。
          const touched = (res.changed || []).length;
          // 写进去的是一条「网关路由 + 全部模型」；默认模型只是其中一项的指向，
          // 挂在提示里反而像「这次只配了那一个模型」，所以只报网关名。
          const route = r.provider || 'Marvis Proxy';
          toast(touched
            ? `${a.display_name} 已接入 ${route}`
            : `${a.display_name} 已经就是这个配置，没有改动`,
            warns.length ? 'warn' : 'good');
          await refreshCards().catch((e2) => {
            setNote('已写入，但刷新状态失败：' + (e2.message || e2), 'warn');
          });
        } catch (e) {
          setNote(e.message || String(e), 'bad');
          toastError(e);
        } finally {
          wireBtn.disabled = !a.installed;
          wireBtn.textContent = stateWired ? '重新配置' : '一键配置';
          restoreBtn.disabled = !stateWired;
        }
      });

      restoreBtn.addEventListener('click', async () => {
        if (!stateWired) return;
        if (!window.confirm(`还原会把 ${a.display_name} 的配置文件恢复成配置之前的样子，并删掉这次写的快照。继续？`)) return;
        restoreBtn.disabled = true;
        restoreBtn.textContent = '还原中…';
        setNote('');
        try {
          const r = await rollbackWithForce([a.id]);
          const bad = failedOf(r.results)[0];
          if (bad) throw new Error(bad.error || '还原失败');
          const untouched = (r.untouched || []).includes(a.id);
          stateWired = false;
          toast(untouched ? `${a.display_name} 没有快照，文件没动` : `${a.display_name} 已还原`,
            untouched ? 'warn' : 'good');
          await refreshCards().catch((e2) => {
            setNote('已还原，但刷新状态失败：' + (e2.message || e2), 'warn');
          });
        } catch (e) {
          setNote(e.message || String(e), 'bad');
          toastError(e);
        } finally {
          restoreBtn.textContent = '还原';
          restoreBtn.disabled = !stateWired;
          wireBtn.textContent = stateWired ? '重新配置' : '一键配置';
        }
      });

      return el;
    }

    function paintCards(list) {
      cardsWrap.textContent = '';
      list.forEach((a) => cardsWrap.appendChild(cardEl(a)));
      const wired = list.filter((a) => a.wired).length;
      const installed = list.filter((a) => a.installed).length;
      cardMeta.textContent = `${wired} / ${installed} 已接`;
    }

    /* 写完重新拉一次 /v1/wire/agents：标签、当前模型、快照时间都以服务端为准，
       不在浏览器里自己推断「现在算不算配过」。 */
    async function refreshCards() {
      const p = await api.get('/v1/wire/agents');
      paintCards(p.agents || []);
    }

    /* ---- 网关地址 ---- */
    const gw = agentsPayload.gateway || '';
    const gatewayBlock = h(`<div class="ledger">
      <div class="ledger-row"><dt>网关地址</dt><dd class="mono">${esc(gw)}</dd></div>
      <div class="ledger-row"><dt>Anthropic 入口</dt><dd class="mono">${esc(modelsPayload.anthropic_url || '—')}</dd></div>
      <div class="ledger-row"><dt>OpenAI 入口</dt><dd class="mono">${esc(modelsPayload.openai_url || '—')}</dd></div>
      <div class="ledger-row"><dt>主目录</dt><dd class="mono">${esc(agentsPayload.home || '—')}</dd></div>
    </div>`);

    /* ---- 写操作 ---- */

    /* 服务端每个 agent 的结果里没有 ok 字段：成功就是「没有 error」。
       以前按 x.ok 判成功，永远算成 0 个（toast 一直是 0/N）。 */
    const failedOf = (results) => (results || []).filter((x) => x.error);

    /* 配置文件在上次写入后被外部改过时，适配器抛 DriftError，服务端把那句英文原样
       转发过来。这种情况先问一句，再带 force 重来 —— 不静默覆盖别人的改动。 */
    const isDrift = (msg) => /changed outside this tool|force=true/i.test(msg || '');
    const ASK_FORCE_APPLY = '这个工具的配置在上次写入后被外部改过，强制写入会覆盖那些改动。继续？';
    const ASK_FORCE_ROLLBACK = '这个工具的配置在上次写入后被外部改过，强制还原会覆盖现在的文件内容。继续？';

    /* 以前这里用 window.confirm：手机浏览器和内嵌 WebView 里它可能静默返回 false，
       用户只看到一行红字、点「继续」什么也没发生（DSH 配置漂移那次就是这么卡住的）。
       改成页面内弹窗，返回 Promise<boolean>。 */
    function ask(title, text, okLabel) {
      return new Promise((resolve) => {
        let done = false;
        const finish = (value) => {
          if (done) return;
          done = true;
          closeModal();
          resolve(value);
        };
        openModal({
          title,
          body: h(`<p class="muted">${esc(text)}</p>`),
          actions: [
            { label: '取消', kind: 'btn-ghost', onClick: () => finish(false) },
            { label: okLabel, kind: 'btn-primary', onClick: () => finish(true) },
          ],
        });
      });
    }

    /* 一键配置不带 key，也不带模型/强度：服务端自己发接入钥匙（mkx_）、自己挑默认
       模型和思考强度，一次把全部模型清单与能力上限写全。鉴权按 admin_token 判
       （留空 = 本机免鉴权），跟 /admin/* 同一条。 */
    async function callApply(ids, force) {
      const body = { agents: ids };
      if (force) body.force = true;
      return api.post('/v1/wire/apply', body);
    }

    async function callRollback(ids, force) {
      const body = { agents: ids };
      if (force) body.force = true;
      return api.post('/v1/wire/rollback', body);
    }

    async function applyWithForce(ids) {
      try {
        return await callApply(ids, false);
      } catch (e) {
        if (!isDrift(e.message) || !(await ask('配置被外部改过', ASK_FORCE_APPLY, '仍然写入'))) throw e;
        return callApply(ids, true);
      }
    }

    async function rollbackWithForce(ids) {
      try {
        return await callRollback(ids, false);
      } catch (e) {
        if (!isDrift(e.message) || !(await ask('配置被外部改过', ASK_FORCE_ROLLBACK, '仍然还原'))) throw e;
        return callRollback(ids, true);
      }
    }

    paintCards(agents);

    const statusHead = h(`<div class="shead">
      <span class="shead-label">工具状态</span><span class="shead-rule"></span>
    </div>`);
    statusHead.appendChild(cardMeta);

    root.appendChild(statusHead);
    root.appendChild(cardsWrap);
    root.appendChild(h(`<div class="shead">
      <span class="shead-label">接入点</span><span class="shead-rule"></span>
    </div>`));
    root.appendChild(gatewayBlock);

    return { node: root };
  },
};
