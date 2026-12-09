/* ============================================================
   pages/keys.js —— 客户端密钥
   给 /v1/* 用的 key。卡片上只显示掩码，全文只在新建那一次的弹窗里出现；
   之后要拿全文只能按「复制」。
   ============================================================ */

import {
  api, h, esc, fmtInt, fmtTime, fmtAgo, ledTag, toast, toastError,
  openModal, closeModal, countUp, copyText,
} from '../core.js';

export default {
  sub: '客户端访问 /v1/* 要带的 key。全文只在新建时显示一次，之后按「复制」取。',

  async render() {
    const root = h(`<div class="stack"></div>`);

    const strip = h(`<div class="strip">
      <div class="readout"><span class="readout-label">已启用</span>
        <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">把</span></span>
        <span class="readout-note" data-note="en">—</span></div>
      <div class="readout"><span class="readout-label">总调用</span>
        <span class="readout-value"><span class="rv-main">0</span><span class="readout-unit">次</span></span>
        <span class="readout-note" data-note="use">—</span></div>
      <div class="readout"><span class="readout-label">最近使用</span>
        <span class="readout-value" style="font-size:20px">—</span>
        <span class="readout-note" data-note="last">—</span></div>
    </div>`);

    const tableWrap = h(`<div class="tbl-wrap"></div>`);

    const newBtn = h(`<button class="btn btn-sm btn-primary" type="button">新建 key</button>`);
    const head = h(`<div class="shead">
      <span class="shead-label">密钥</span><span class="shead-rule"></span>
      <span class="shead-meta" id="keys-meta">—</span>
    </div>`);
    head.appendChild(newBtn);

    async function reload() {
      const data = await api.get('/admin/keys');
      const keys = data.keys || [];
      const enabled = keys.filter((k) => k.enabled).length;
      const uses = keys.reduce((s, k) => s + (k.uses || 0), 0);
      const last = keys.reduce((m, k) => Math.max(m, k.last_used || 0), 0);

      const cells = strip.querySelectorAll('.rv-main');
      countUp(cells[0], enabled, fmtInt);
      countUp(cells[1], uses, fmtInt);
      strip.children[2].querySelector('.readout-value').textContent = last ? fmtAgo(last) : '从未';

      const notes = strip.querySelectorAll('[data-note]');
      const disabled = keys.length - enabled;
      const topKey = keys.slice().sort((a, b) => (b.uses || 0) - (a.uses || 0))[0];
      notes[0].textContent = keys.length
        ? `${keys.length} 把${disabled ? ` · ${disabled} 把已停用` : ''}`
        : '一把都没有';
      notes[1].textContent = topKey && topKey.uses
        ? `最多的一把用了 ${fmtInt(topKey.uses)} 次`
        : '还没有调用记录';
      notes[2].textContent = last ? '按最后一次调用算' : '从未被使用过';
      const meta = root.querySelector('#keys-meta');
      if (meta) meta.textContent = keys.length ? `${keys.length} 把 · ${enabled} 把启用` : '还没有';

      if (!keys.length) {
        tableWrap.innerHTML = `<div class="empty">
          <div class="empty-title">一把 key 都没有</div>
          <div class="empty-text">客户端访问 <code>/v1/*</code> 需要 <code>X-API-Key</code> 或
            <code>Authorization: Bearer …</code>。点右上角「新建 key」，起个名字就能用。</div>
        </div>`;
        return;
      }

      tableWrap.innerHTML = `
        <table class="tbl is-keys">
          <thead><tr>
            <th>名字</th><th>KEY</th><th>备注</th><th>状态</th>
            <th class="r">调用次数</th><th>创建于</th><th>最近使用</th><th class="r">操作</th>
          </tr></thead>
          <tbody>
            ${keys.map((k) => `
              <tr data-id="${esc(k.id)}"${k.remark ? '' : ' class="no-remark"'}>
                <td class="cell-strong">${esc(k.name || k.note || '（没名字）')}</td>
                <td class="nowrap">
                  <span class="mono key-mask" title="${k.has_plain ? '全文不显示，按复制取' : '这把 key 没存明文，复制不出来'}">${esc(k.key_masked || k.prefix || k.id)}</span>
                  <button class="btn btn-xs btn-ghost" data-act="copy"${k.has_plain ? '' : ' disabled title="老 key 没存明文，删掉重建一把"'}>复制</button>
                </td>
                <td><div class="cell-note">${esc(k.remark || '—')}</div></td>
                <td>${ledTag(k.enabled ? '启用' : '停用', k.enabled ? 'ok' : 'idle')}</td>
                <td class="r">${esc(fmtInt(k.uses || 0))}</td>
                <td class="nowrap cell-mute">${esc(fmtTime(k.created))}</td>
                <td class="nowrap cell-mute">${esc(k.last_used ? fmtAgo(k.last_used) : '从未')}<span class="only-mobile"> · 调用 ${esc(fmtInt(k.uses || 0))} 次</span></td>
                <td class="r">
                  <div class="row-actions">
                    <button class="btn btn-xs btn-ghost" data-act="toggle">${k.enabled ? '停用' : '启用'}</button>
                    <button class="btn btn-xs btn-danger" data-act="delete">删除</button>
                  </div>
                </td>
              </tr>`).join('')}
          </tbody>
        </table>`;
    }

    /** 建完之后的那一屏：全文只在这里出现一次，带复制。 */
    function showCreated(r) {
      const body = h(`<div class="stack" style="gap:12px">
        <div class="notice is-warn">
          <strong>全文只显示这一次。</strong>关掉就不会再整段展示，之后卡片上只有掩码，要拿全文请按「复制」。
        </div>
        <div class="copybox" id="k-plain"><code>${esc(r.key)}</code><button type="button">复制</button></div>
        <p class="field-hint">${esc(r.hint || '')}</p>
        <div>
          <p class="field-hint" style="margin-bottom:6px">客户端用法，二选一：</p>
          <div class="codeblock">
            <code>X-API-Key: ${esc(r.key)}</code>
            <code>Authorization: Bearer ${esc(r.key)}</code>
          </div>
        </div>
      </div>`);
      body.querySelector('#k-plain button').addEventListener('click', () => copyText(r.key, 'key'));
      openModal({
        title: `key 已创建${r.name ? '：' + r.name : ''}`,
        body,
        actions: [
          { label: '复制并关闭', kind: 'btn-primary', onClick: () => { copyText(r.key, 'key'); closeModal(); } },
          { label: '我存好了', kind: 'btn-ghost', onClick: () => closeModal() },
        ],
      });
    }

    async function openCreate() {
      const nameInput = h(`<input class="input" id="k-name" maxlength="60" placeholder="比如「笔记本 · Cursor」">`);
      const remarkInput = h(`<input class="input" id="k-remark" maxlength="200" placeholder="可留空，比如「给哪台机器用、什么时候到期」">`);
      const errEl = h(`<p class="field-hint" style="color:var(--vermilion);display:none">名字得填一个，方便以后认出是哪把。</p>`);
      const body = h(`<div class="stack" style="gap:12px">
        <div class="field">
          <label class="field-label" for="k-name">名字</label>
          <div id="k-name-slot"></div>
        </div>
        <div class="field">
          <label class="field-label" for="k-remark">备注</label>
          <div id="k-remark-slot"></div>
        </div>
      </div>`);
      body.querySelector('#k-name-slot').appendChild(nameInput);
      body.querySelector('#k-remark-slot').appendChild(remarkInput);
      body.appendChild(errEl);

      const submit = async (btn) => {
        const name = nameInput.value.trim();
        if (!name) {
          errEl.style.display = '';
          nameInput.focus();
          return;
        }
        errEl.style.display = 'none';
        btn.disabled = true;
        const old = btn.textContent;
        btn.textContent = '创建中…';
        try {
          const r = await api.post('/admin/keys', { name, remark: remarkInput.value.trim() });
          closeModal();
          showCreated(r);
          await reload();
        } catch (e) {
          toastError(e);
        } finally {
          btn.disabled = false;
          btn.textContent = old;
        }
      };

      openModal({
        title: '新建 key',
        body,
        actions: [
          { label: '创建', kind: 'btn-primary', onClick: (btn) => submit(btn) },
          { label: '取消', kind: 'btn-ghost', onClick: () => closeModal() },
        ],
      });
      nameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') submit(document.querySelector('#modal-foot .btn-primary'));
      });
    }

    newBtn.addEventListener('click', openCreate);

    tableWrap.addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-act]');
      if (!btn) return;
      const tr = btn.closest('tr');
      const id = tr.dataset.id;
      const act = btn.dataset.act;
      if (act === 'copy') {
        try {
          const r = await api.post(`/admin/keys/${id}/reveal`);
          copyText(r.key, 'key');
        } catch (err) {
          toastError(err);
        }
        return;
      }
      const label = btn.textContent;
      btn.disabled = true;
      try {
        if (act === 'delete') {
          if (!window.confirm('删除这把 key？用它访问的客户端会立刻被拒。')) return;
          await api.post(`/admin/keys/${id}/delete`);
          toast('已删除', 'good');
        } else {
          const isEnabled = label === '停用';
          await api.post(`/admin/keys/${id}/${isEnabled ? 'disable' : 'enable'}`);
          toast(`已${isEnabled ? '停用' : '启用'}`, 'good');
        }
        await reload();
      } catch (err) {
        toastError(err);
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });

    root.appendChild(strip);
    root.appendChild(head);
    root.appendChild(tableWrap);

    await reload();
    return { node: root };
  },
};
