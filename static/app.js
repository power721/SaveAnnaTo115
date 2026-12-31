/* SaveAnna × 115 救援面板 前端逻辑（原生 JS，无构建） */
(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const LS = {
    get(key, dflt) { const v = localStorage.getItem('sa115.' + key); return v === null ? dflt : v; },
    set(key, val) { localStorage.setItem('sa115.' + key, String(val)); },
  };

  function openRiskDialog(prechecked = false) {
    const dialog = $('#risk-dialog');
    const acknowledgement = $('#risk-ack');
    const confirm = $('#risk-confirm');
    acknowledgement.checked = prechecked;
    confirm.disabled = !prechecked;
    dialog.showModal();
  }

  function bindRiskDialog() {
    $('#btn-risk').onclick = () => openRiskDialog(true);
    $('#risk-ack').onchange = (event) => { $('#risk-confirm').disabled = !event.target.checked; };
    $('#risk-dialog').addEventListener('cancel', (event) => event.preventDefault());
    $('#risk-confirm').onclick = () => {
      if (!$('#risk-ack').checked) return;
      LS.set('risk_acknowledged', '1');
      $('#risk-dialog').close();
    };
  }

  async function openSettingsDialog() {
    try {
      const v = await getJSON('/api/settings');
      $('#setting-saveanna-url').value = v.saveanna_url;
      $('#setting-page-delay').value = v.page_delay;
      $('#setting-batch-delay').value = v.batch_delay;
      $('#setting-share-delay').value = v.share_delay;
      $('#setting-share-quota').value = v.share_daily_limit;
      $('#setting-save-dir').value = v.wp_path_id;
      $('#setting-share-code').value = v.share_code;
      $('#setting-page-size').value = v.page_size;
      $('#setting-share-batch').value = v.share_batch;
      $('#setting-cookie').value = '';
      $('#setting-cookie-status').textContent = v.has_cookie ? '已配置 Cookie。留空会保留当前值，输入新 Cookie 会替换。' : '尚未配置 Cookie。';
      $('#settings-dialog').showModal();
    } catch (e) { toast('读取配置失败：' + e.message, 'error'); }
  }

  function bindSettingsDialog() {
    $('#btn-settings').onclick = openSettingsDialog;
    $('#setting-pick-dir').onclick = async () => {
      state.pickingSettingsDir = true;
      $('#settings-dialog').close();
      $('#dir-dialog').showModal();
      $('#dir-filter').value = '';
      await loadDir($('#setting-save-dir').value || S.wpPathId || '0');
    };
    $('#settings-cancel').onclick = () => $('#settings-dialog').close();
    $('#settings-form').onsubmit = async (event) => {
      event.preventDefault();
      const button = $('#settings-save');
      button.disabled = true;
      const payload = {
        saveanna_url: $('#setting-saveanna-url').value.trim(),
        page_delay: Number($('#setting-page-delay').value),
        batch_delay: Number($('#setting-batch-delay').value),
        share_delay: Number($('#setting-share-delay').value),
        share_daily_limit: Number($('#setting-share-quota').value),
        wp_path_id: $('#setting-save-dir').value.trim(),
        share_code: $('#setting-share-code').value.trim(),
        page_size: Number($('#setting-page-size').value),
        share_batch: Number($('#setting-share-batch').value),
        cookie: $('#setting-cookie').value,
      };
      try {
        const v = await fetch('/api/settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        if (!v.ok) {
          let detail = v.statusText;
          try { detail = (await v.json()).detail || detail; } catch {}
          throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
        }
        const saved = await v.json();
        state.saveannaUrl = saved.saveanna_url;
        S.pageSize = saved.page_size; S.shareBatch = saved.share_batch; S.shareCode = saved.share_code;
        S.wpPathId = saved.wp_path_id; S.wpPathName = '';
        S.save();
        LS.set('settings_saved', '1');
        if (state.meta) {
          state.meta.save_dir = { configured: Boolean(saved.wp_path_id), wp_path_id: saved.wp_path_id };
          renderSaveDir();
        }
        const pageSizeInput = $('#in-page-size');
        if (pageSizeInput) pageSizeInput.value = saved.page_size;
        if (state.items.length) renderRows();
        $('#settings-dialog').close();
        toast('配置已保存', 'ok');
      } catch (e) { toast('保存配置失败：' + e.message, 'error', 8000); }
      finally { button.disabled = false; }
    };
  }

  async function loadSettings() {
    const v = await getJSON('/api/settings');
    state.saveannaUrl = v.saveanna_url;
    S.pageSize = v.page_size; S.shareBatch = v.share_batch; S.shareCode = v.share_code;
    S.wpPathId = v.wp_path_id;
  }

  const state = {
    meta: null,
    saveannaUrl: '',
    stats: null,
    items: [],
    total: 0,
    page: 1,
    pages: 1,
    listSeq: 0,
    selection: new Set(),
    busy: false,
    steps: 0,
    dir: { cid: '0', items: [], count: 0, path: [], loading: false },
    pickingSettingsDir: false,
  };

  // 设置（持久化到 localStorage）
  const S = {
    pageSize: num(LS.get('page_size', 500)) || 500,
    maxPages: num(LS.get('max_pages', 3)) || 3,
    auto: LS.get('auto', '1') !== '0',
    fullSync: LS.get('full_sync', '0') === '1',  // 一次性：勾选后只对下一次同步生效
    tableSize: num(LS.get('table_size', 100)) || 100,
    wpPathId: LS.get('wp_path_id', ''),
    wpPathName: LS.get('wp_path_name', ''),
    shareCode: LS.get('share_code', null),  // null = 还没存过（用环境变量默认值）；'' = 用户故意留空
    shareBatch: clamp(num(LS.get('share_batch', 10)), 1, 100),
    hiddenHint: LS.get('hidden_hint', ''),  // 已点关闭的 115 同步警告原文；警告内容变了会重新显示
    save() {
      LS.set('page_size', this.pageSize); LS.set('max_pages', this.maxPages); LS.set('auto', this.auto ? '1' : '0');
      LS.set('full_sync', this.fullSync ? '1' : '0');
      LS.set('table_size', this.tableSize); LS.set('wp_path_id', this.wpPathId); LS.set('wp_path_name', this.wpPathName);
      if (this.shareCode !== null) LS.set('share_code', this.shareCode);
      LS.set('share_batch', this.shareBatch);
      LS.set('hidden_hint', this.hiddenHint);
    },
  };
  function clamp(v, lo, hi) { v = num(v); return v ? Math.min(hi, Math.max(lo, v)) : lo; }
  const clampNum = (v, lo, hi, dflt) => { v = Math.round(num(v)); return v ? Math.min(hi, Math.max(lo, v)) : dflt; };

  // 筛选条件
  const F = { danger: '', domains: new Set(), source: '', status: '', share: '', unsaved: false, q: '', sort: 'default' };
  function filterQS() {
    const p = new URLSearchParams();
    if (F.danger) p.set('danger', F.danger);
    F.domains.forEach((d) => p.append('domain', d));
    if (F.source) p.set('source', F.source);
    if (F.status) p.set('status', F.status);
    if (F.share) p.set('share', F.share);
    if (F.unsaved) p.set('unsaved', 'true');
    if (F.q) p.set('q', F.q);
    if (F.sort !== 'default') p.set('sort', F.sort);
    return p;
  }
  function reload(resetPage = true) {
    if (resetPage) state.page = 1;
    return loadList();
  }

  // ---------- 工具函数 ----------
  function num(v) { return Number(v) || 0; }
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const torrentHashLink = (btih) => {
    const hash = String(btih ?? '');
    return `<a class="h hash-link" href="${esc(state.saveannaUrl)}/map/torrent/${encodeURIComponent(hash)}" target="_blank" rel="noopener noreferrer" title="在 SaveAnna 查看种子 ${esc(hash)}">${esc(hash)}</a>`;
  };
  const fmtGB = (gb) => gb >= 1024 ? (gb / 1024).toFixed(2) + ' TB' : gb >= 100 ? gb.toFixed(0) + ' GB' : gb >= 10 ? gb.toFixed(1) + ' GB' : num(gb).toFixed(2) + ' GB';
  const fmtBytes = (b) => b >= 1e12 ? (b / 1e12).toFixed(2) + ' TB' : b >= 1e9 ? (b / 1e9).toFixed(2) + ' GB' : b >= 1e6 ? (b / 1e6).toFixed(1) + ' MB' : b >= 1e3 ? (b / 1e3).toFixed(0) + ' KB' : (b || 0) + ' B';
  const fmtTime = (ts) => ts ? new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false }) : '–';
  // 网盘空间按 1024 进制（与 115 自己的显示一致）
  const fmtSpace = (b) => { const u = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']; let i = 0; b = num(b); while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; } return (i >= 3 ? b.toFixed(2) : b.toFixed(0)) + ' ' + u[i]; };
  function ago(ts) {
    if (!ts) return '–';
    const d = Date.now() / 1000 - ts;
    if (d < 60) return '刚刚';
    if (d < 3600) return Math.floor(d / 60) + ' 分钟前';
    if (d < 86400) return Math.floor(d / 3600) + ' 小时前';
    return Math.floor(d / 86400) + ' 天前';
  }
  async function api(path, opts) {
    const r = await fetch(path, opts);
    if (!r.ok) {
      let detail = '';
      try { const j = await r.json(); detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail); } catch { detail = r.statusText; }
      throw new Error(detail || ('HTTP ' + r.status));
    }
    return r;
  }
  const getJSON = (path) => api(path).then((r) => r.json());
  const postJSON = (path, body) => api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).then((r) => r.json());
  // 读 NDJSON 事件流（提交 / 分享等长操作的进度），每行一个 JSON 事件
  async function readEvents(r, onEvent) {
    const reader = r.body.getReader(); const dec = new TextDecoder(); let buf = '';
    while (true) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
        if (line) onEvent(JSON.parse(line));
      }
    }
  }
  function toast(msg, kind = 'info', ms = 5000) {
    const el = document.createElement('div');
    el.className = 'toast ' + kind; el.textContent = msg;
    $('#toasts').appendChild(el);
    setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 400); }, ms);
  }
  function fillSelect(sel, options, extra = []) {
    const cur = sel.value;
    sel.innerHTML = '<option value="">全部</option>' + options.concat(extra).map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
    sel.value = [...sel.options].some((o) => o.value === cur) ? cur : '';
  }
  function downloadBlob(blob, name) {
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  const stamp = () => new Date().toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15);

  // ---------- meta / 统计 ----------
  async function loadMeta() {
    state.meta = await getJSON('/api/meta');
    const m = state.meta;
    fillSelect($('#f-danger'), m.focus_danger.map((d) => ({ value: d, label: m.danger_labels[d] || d })));
    fillSelect($('#f-source'), m.sources.map((s) => ({ value: s.id, label: s.zh || s.en || s.id })));
    fillSelect($('#f-status'), m.status_order.map((k) => ({ value: k, label: m.status_labels[k] })),
      [{ value: 'active', label: '进行中（等待 / 下载中 / 暂停）' }, { value: 'claimable', label: '已完成且 100%（可认领）' }]);
    fillSelect($('#f-share'), (m.share_order || []).map((k) => ({ value: k, label: m.share_labels[k] })),
      [{ value: 'vio', label: m.share_labels.vio || '分享含隐藏文件' }]);
    renderDomainChips();
    renderSaveDir();
    render115Info();
    renderSaInfo();
    if (!m.cookie_file.exists) toast(`未找到 ${m.cookie_file.name}，115 相关功能不可用`, 'error', 10000);
    if (m.torrents_count === 0) toast('种子库为空，请先点击「同步种子数据」', 'warn', 10000);
  }
  function renderSaInfo() {
    const s = state.meta.saveanna;
    $('#sa-info').textContent = s.last_sync ? `共 ${state.meta.torrents_count} 条 · ${ago(s.last_sync)}同步 · 数据时间 ${fmtTime(Date.parse(s.scrape_time || s.generated_at) / 1000)}` : '尚未同步';
  }
  function render115Info() {
    const m = state.meta['115'];
    $('#quota-left').textContent = m.quota ?? '–';
    $('#quota-total').textContent = m.total ?? '–';
    const parts = [];
    // 115 自己的三个计数（全部任务，含个人下载），与我们只统计死种/濒危种子的口径不同
    if (m.counts && m.counts.active != null) parts.push(`115 全部任务：下载中 ${m.counts.active} · 失败 ${m.counts.failed} · 完成 ${m.counts.finished}`);
    else if (m.count != null) parts.push(`115 共 ${m.count} 条任务 / ${m.page_count} 页`);
    if (m.synced_at) parts.push(`${ago(m.synced_at)}${m.mode === 'incremental' ? '按状态' : '全量'}同步`);
    if (m.pages_fetched) {
      parts.push(`拉取 ${m.pages_fetched} 页，SaveAnna ${m.tasks_kept} 条` + (m.mode === 'incremental' ? `（${m.tasks_changed ?? 0} 条有变化）` : ''));
    }
    const info = $('#s115-info');
    if (m.hint && m.hint !== S.hiddenHint) {
      info.innerHTML = `<span class="warn">⚠️ ${esc(m.hint)}<button type="button" class="hint-close" title="关闭这条警告，直到内容变化" aria-label="关闭警告">×</button></span>${parts.length ? ' · ' + esc(parts.join(' · ')) : ''}`;
      info.querySelector('.hint-close').onclick = () => { S.hiddenHint = m.hint; S.save(); render115Info(); };
    } else info.textContent = parts.join(' · ');
  }
  async function loadStats() {
    state.stats = await getJSON('/api/stats');
    renderStats();
  }
  function renderStats() {
    const s = state.stats, m = state.meta, L = m.status_labels;
    const el = $('#stats'); el.innerHTML = '';
    const add = (text, cls, title, onclick) => {
      const d = document.createElement('span');
      d.className = 'chipstat ' + cls + (onclick ? ' click' : '');
      d.title = title; d.innerHTML = text;
      if (onclick) d.onclick = onclick;
      el.appendChild(d);
    };
    add('仅统计死种 / 濒危种子', 'scope', '下面的数字只算种子库里的死种 / 濒危种子；115 页面上的「下载中」等数字是全部任务（含等待中和你的个人下载），口径不同');
    m.focus_danger.forEach((d) => add(`<b>${s.by_danger[d] || 0}</b> ${esc(m.danger_labels[d])}`, '', `其中未保存 ${s.by_danger_unsaved[d] || 0} 条`));
    add(`<b>${s.unsaved}</b> 未保存`, 'warn', '既没有被认领，也没有网盘提交');
    const pickStatus = (k) => { F.status = k; $('#f-status').value = k; reload(); };
    m.status_order.forEach((k) => {
      if (k === 'other' && !s.by_status.other) return;
      const title = { incomplete: '115 标记完成但进度不足 100%，可重新提交（点击筛选）' }[k] || '点击按此 115 状态筛选';
      add(`<b>${s.by_status[k] || 0}</b> ${esc(L[k])}`, 'st-' + k, title, () => pickStatus(k));
      if (k === 'finished') add(`<b>${s.claimable || 0}</b> 可认领`, 'st-finished', '115 已完成且进度 100%，并且所在分享正常、不含对匿名访客隐藏的文件的种子，可到 SaveAnna 批量认领（点击筛选）', () => pickStatus('claimable'));
    });
    const byShare = s.by_share || {};
    const pickShare = (k) => { F.share = k; $('#f-share').value = k; reload(); };
    add(`<b>${byShare.shared || 0}</b> 已分享`, 'st-finished', '已创建 115 分享链接的种子（点击筛选）', () => pickShare('shared'));
    if (s.share_vio) add(`<b>${s.share_vio}</b> 分享含隐藏文件`, 'warn', '所在分享含被 115 对匿名访客隐藏的文件，别人下不全，不能认领（点击筛选）', () => pickShare('vio'));
    if (byShare.invalid) add(`<b>${byShare.invalid}</b> 分享失效`, 'warn', '所在分享已被取消 / 违规 / 过期，下次「创建分享」时会重新分享（点击筛选）', () => pickShare('invalid'));
    add(`<b>${s.total}</b> 合计`, 'muted');
  }
  function renderDomainChips() {
    const box = $('#f-domains'); box.innerHTML = '';
    state.meta.domains.forEach((d) => {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'chip' + (F.domains.has(d.id) ? ' on' : '');
      b.textContent = d.zh || d.id; b.title = d.en || d.id; b.style.setProperty('--c', d.color || '#888');
      b.onclick = () => { F.domains.has(d.id) ? F.domains.delete(d.id) : F.domains.add(d.id); renderDomainChips(); reload(); };
      box.appendChild(b);
    });
    if (F.domains.size) {
      const c = document.createElement('button'); c.type = 'button'; c.className = 'chip clear'; c.textContent = '清除领域筛选';
      c.onclick = () => { F.domains.clear(); renderDomainChips(); reload(); };
      box.appendChild(c);
    }
  }

  // ---------- 列表 ----------
  async function loadList() {
    const seq = ++state.listSeq;  // 翻页 / 跳转可能连点，只采用最后一次请求的结果
    const p = filterQS(); p.set('page', state.page); p.set('page_size', S.tableSize);
    try {
      const d = await getJSON('/api/torrents?' + p);
      if (seq !== state.listSeq) return;
      state.items = d.items; state.total = d.total; state.page = d.page; state.pages = d.pages;
      renderRows();
      $('#list-info').textContent = `共 ${d.total} 条`;
      $('#pg-input').value = d.page; $('#pg-input').max = d.pages; $('#pg-total').textContent = d.pages;
      $('#pg-first').disabled = $('#pg-prev').disabled = d.page <= 1;
      $('#pg-next').disabled = $('#pg-last').disabled = d.page >= d.pages;
    } catch (e) { toast(e.message, 'error'); }
  }
  function goPage(p) {  // 跳到第 p 页：超出范围取边界值；已是当前页则只把输入框改回去
    p = clampNum(p, 1, state.pages, state.page);
    if (p !== state.page) { state.page = p; loadList(); } else $('#pg-input').value = p;
  }
  function domainChips(item) {
    const map = Object.fromEntries(state.meta.domains.map((d) => [d.id, d]));
    return item.domains.map((id) => { const d = map[id]; return `<span class="dchip" style="--c:${d ? d.color : '#888'}" title="${esc(d ? d.en : id)}">${esc(d ? d.zh : id)}</span>`; }).join('');
  }
  function sourceName(id) { const s = state.meta.sources.find((x) => x.id === id); return s ? (s.zh || s.en || id) : id; }
  function statusBadge(item) {
    const L = state.meta.status_labels;
    if (!item.task) return `<span class="badge st-none">${esc(L.none)}</span>`;
    const g = item.status_group; let extra = '';
    const pct = num(item.task.percentDone);
    if (g === 'downloading' || g === 'incomplete') extra = `<div class="bar"><i style="width:${Math.min(100, pct)}%"></i></div><span class="pct">${pct.toFixed(1)}%</span>`;
    if (g === 'incomplete') return `<span class="badge st-incomplete" title="115 标记完成但进度不足 100%，可重新提交">${esc(L.incomplete || '不完整')}</span>${extra}`;
    const label = esc(item.task.status_text || L[g] || g);
    if (g === 'finished') {
      const cid = encodeURIComponent(item.task.file_id || '0');
      return `<a class="status-link" href="https://115.com/storage/allfiles?cid=${cid}&amp;mode=wangpan" target="_blank" rel="noopener noreferrer" title="在 115 网盘打开下载目录"><span class="badge st-${g}">${label}</span></a>${extra}`;
    }
    return `<span class="badge st-${g}">${label}</span>${extra}`;
  }
  function saveBadge(item) {
    const parts = [];
    if (item.claimed) parts.push(`认领 ${item.claim_count}`);
    if (item.submitted) parts.push(`网盘 ${item.submission_count}`);
    return parts.length ? `<span class="ok">${parts.join(' · ')}</span>` : '<span class="warn">未保存</span>';
  }
  // 「可认领」标记：分享正常且不含对匿名访客隐藏的文件；分享含隐藏文件的不能认领
  function claimMark(item) {
    if (!item.share || item.share_group === 'invalid') return '';
    if (item.share.have_vio === 1) return ' <span class="badge sh-invalid" title="分享含被 115 对匿名访客隐藏的文件，别人下不全，不能认领">隐藏</span>';
    if (item.share.claimed) return ' <span class="ok" title="已在本工具标记为认领完成">✓ 已认领</span>';
    if (item.share.claim_ok) return ' <span class="ok" title="分享正常且不含隐藏文件，可认领">✓ 可认领</span>';
    return '';
  }
  // 分享列：未分享 / 分享码徽标（点击复制「链接?password=提取码」）/ 已失效
  function shareCell(item) {
    const s = item.share;
    if (!s) return '<span class="dim" title="尚未创建分享">–</span>';
    if (item.share_group === 'invalid') {
      return `<span class="badge sh-invalid" title="分享已失效（${esc(s.state_text || '已取消 / 违规 / 过期')}），下次「创建分享」时会重新分享">已失效</span>`;
    }
    const code = s.receive_code ? ` · 提取码 ${esc(s.receive_code)}` : '';
    return `<button class="sharelink" data-link="${esc(s.link)}" title="点击复制分享链接${code}">${esc(s.share_code)}</button>${claimMark(item)}`
      + (s.state === 0 ? '<div class="warn" title="115 审核中，审核通过后链接可访问">处理中</div>' : '');
  }
  // 单独分享按钮：115 已 100% 下载完成，且还没分享、分享已失效、或所在分享含隐藏文件
  //（「含隐藏文件」是分享级的标记，看不出批里是哪个种子，所以要把种子逐个单独分享）
  function canShareOne(it) {
    return !!it.task && it.status_group === 'finished' && num(it.task.percentDone) >= 100
      && (!it.share || it.share_group === 'invalid' || it.share.have_vio === 1);
  }
  // 为一个种子单独创建分享：确认 → 调接口（和「逐个分享选中」同一个事件流）→ 刷新列表和统计
  async function shareOne(btih) {
    const it = state.items.find((x) => x.btih === btih);
    if (!it || state.busy) return;
    const code = S.shareCode !== null ? S.shareCode : (state.meta.defaults.share_code || '');
    const cur = !it.share ? '' : it.share_group === 'invalid'
      ? '\n\n它原来的分享已失效，会改记到新的分享。'
      : `\n\n它现在在分享 ${it.share.share_code} 里（该分享含隐藏文件）。创建后它会改记到新的单独分享；原分享在 115 上不变，要取消请到 115 网页操作。`;
    if (!confirm(`为「${it.name}」创建单独的分享链接？\n长期有效${code ? `，提取码 ${code}` : '，提取码由 115 自动生成'}。${cur}`)) return;
    state.busy = true; updateSelInfo();
    try {
      const r = await api('/api/shares/single', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ btih: [btih], receive_code: code }) });
      let done = null, failure = '';
      await readEvents(r, (ev) => {
        if (ev.type === 'done') done = ev;
        else if (ev.type === 'error') failure = ev.message;
        else if (ev.type === 'step' && !ev.ok) failure = ev.message;
      });
      if (done && done.summary.created) toast(`已创建单独分享：${done.shares[0].link}（115 处理中，稍后到「分享链接」里刷新状态）`, 'ok', 12000);
      else toast(failure || '没有创建分享', 'error', 10000);
    } catch (e) { toast(e.message, 'error', 10000); }
    finally {
      state.busy = false; updateSelInfo();
      Promise.all([loadStats(), loadList()]).catch(() => {});
    }
  }
  function renderRows() {
    const tb = $('#rows');
    if (!state.items.length) {
      tb.innerHTML = `<tr><td colspan="13" class="empty">${state.meta.torrents_count ? '没有符合筛选条件的种子' : '种子库为空，请先「同步种子数据」'}</td></tr>`;
    } else {
      tb.innerHTML = state.items.map((it) => {
        const sel = state.selection.has(it.btih);
        const one = canShareOne(it) ? ` <button class="btn tiny share" data-share-one="${it.btih}" title="只为这个种子创建一个分享链接（长期有效）">创建分享</button>` : '';
        return `<tr class="${sel ? 'sel' : ''}" data-btih="${it.btih}">
          <td class="ck"><input type="checkbox" ${sel ? 'checked' : ''}></td>
          <td class="name" title="${esc(it.name)}"><div class="n">${esc(it.name)}</div>${torrentHashLink(it.btih)}</td>
          <td><span class="badge dg-${esc(it.danger)}">${esc(it.danger_label)}</span></td>
          <td class="num">${it.seeders}</td>
          <td class="num">${fmtGB(it.size_gb)}</td>
          <td>${domainChips(it)}</td>
          <td class="src" title="${esc(it.source)}">${esc(sourceName(it.source))}</td>
          <td>${saveBadge(it)}</td>
          <td class="stcell">${statusBadge(it)}</td>
          <td class="num">${it.task ? fmtBytes(it.task.size) : '–'}</td>
          <td class="time" title="${esc(it.task ? fmtTime(it.task.add_time) : '')}">${it.task ? ago(it.task.add_time) : '–'}</td>
          <td class="shcell">${shareCell(it)}</td>
          <td class="act"><button class="btn tiny copy" data-magnet="${esc(it.magnet)}">复制磁力</button>${one}</td>
        </tr>`;
      }).join('');
    }
    updateSelInfo();
  }
  function updateSelInfo() {
    const n = state.selection.size;
    $('#sel-info').textContent = n ? `已选 ${n} 条` : '未选择';
    $('#btn-submit').disabled = !n || state.busy;
    $('#btn-share-one').disabled = !n || state.busy;
    $('#btn-export-sel').disabled = !n; $('#btn-copy').disabled = !n; $('#btn-clear').disabled = !n;
    $('#ck-page').checked = state.items.length > 0 && state.items.every((it) => state.selection.has(it.btih));
  }
  function toggle(btih, on) { on ? state.selection.add(btih) : state.selection.delete(btih); }

  // ---------- 115 账号与空间 ----------
  async function loadAccount(refresh = false) {
    try {
      const a = await getJSON('/api/account' + (refresh ? '?refresh=true' : ''));
      $('#acc-name').textContent = a.user_name || '–';
      $('#acc-name').title = `uid ${a.user_id}`;
      const face = $('#acc-face');
      if (a.face) { face.src = a.face; face.hidden = false; }
      const total = num(a.total), used = num(a.used), pct = total ? Math.min(100, used / total * 100) : 0;
      $('#acc-space').textContent = `空间 ${fmtSpace(used)} / ${fmtSpace(total)}${total ? `（${pct.toFixed(1)}%）` : ''}`;
      $('#acc-space').title = `剩余 ${fmtSpace(a.remain)}`;
      const bar = $('#acc-space-bar');
      bar.style.width = pct + '%';
      bar.classList.toggle('high', pct >= 90);
    } catch (e) {
      $('#acc-name').textContent = '账号信息获取失败';
      $('#acc-name').title = e.message;
    }
  }

  // ---------- 同步 ----------
  async function syncSaveanna() {
    const b = $('#btn-sync-sa'); b.disabled = true; $('#sa-info').textContent = '同步中…';
    try {
      const r = await postJSON('/api/sync/saveanna', {});
      await loadMeta(); await loadStats();
      toast(`种子数据已同步：${r.count} 条`, 'ok');
    } catch (e) { toast(e.message, 'error', 10000); renderSaInfo(); }
    finally { b.disabled = false; }
  }
  async function sync115() {
    state.busy = true; const b = $('#btn-sync-115'); b.disabled = true;
    $('#s115-info').textContent = '拉取中…';
    const full = S.fullSync;
    try {
      const p = new URLSearchParams({ page_size: S.pageSize, max_pages: S.maxPages, auto: S.auto, full });
      const r = await postJSON('/api/sync/115?' + p, {});
      state.meta['115'] = r;
      await Promise.all([loadMeta(), loadStats()]);
      if (r.hint) toast(r.hint, 'warn', 10000);
      else toast(`${r.mode === 'incremental' ? '按状态' : '全量'}同步完成：拉取 ${r.pages_fetched} 页，${r.tasks_changed ?? r.tasks_kept} 条有变化`, 'ok', 4000);
      if (full) { S.fullSync = false; S.save(); $('#in-full').checked = false; }  // 全量只生效一次
      await Promise.all([loadList(), loadAccount(true)]);
    } catch (e) { $('#s115-info').textContent = ''; toast(e.message, 'error', 10000); }
    finally { state.busy = false; b.disabled = false; updateSelInfo(); }
  }

  // ---------- 保存目录 ----------
  function saveDirId() { return state.meta.save_dir.configured ? state.meta.save_dir.wp_path_id : S.wpPathId; }
  function saveDirName() {
    const sd = state.meta.save_dir;
    if (sd.configured) return `${sd.name || sd.wp_path_id} · 来自配置`;
    return S.wpPathName || S.wpPathId || '未选择';
  }
  function renderSaveDir() {
    const sd = state.meta.save_dir;
    $('#save-dir').textContent = saveDirName();
    $('#save-dir').title = saveDirId() ? `115 目录 ID：${saveDirId()}` : '';  // ID 只放在悬停提示里，不占工具栏
    $('#btn-pick-dir').hidden = sd.configured;
    if (sd.configured && !sd.name) {
      getJSON(`/api/folders?cid=${sd.wp_path_id}&limit=1`).then((d) => {
        const last = d.path[d.path.length - 1];
        sd.name = last ? last.name : '';
        $('#save-dir').textContent = saveDirName();
      }).catch(() => {});
    }
  }
  async function openDirDialog(startCid = S.wpPathId || '0') {
    const d = state.dir;
    if (!d.cid) d.cid = '0';
    $('#dir-dialog').showModal();
    $('#dir-filter').value = '';
    await loadDir(startCid);
  }
  function renderDirPath() {
    const p = state.dir.path;
    $('#dir-path').innerHTML = p.map((x) => `<button class="crumb" data-cid="${x.cid}">${esc(x.name || x.cid)}</button>`).join('<span class="sep">/</span>') || '根目录';
  }
  function renderDirList() {
    const d = state.dir; const f = $('#dir-filter').value.trim().toLowerCase();
    const items = f ? d.items.filter((x) => x.name.toLowerCase().includes(f)) : d.items;
    $('#dir-list').innerHTML = items.length
      ? items.map((x) => `<li><button class="dir-item" data-cid="${x.cid}" title="进入「${esc(x.name)}」">📁 ${esc(x.name)} <span class="h">${x.cid}</span></button></li>`).join('')
      : `<li class="empty">${d.loading ? '加载中…' : '没有子目录'}</li>`;
  }
  async function loadDir(cid, more = false) {
    const d = state.dir; d.loading = true; d.cid = String(cid);
    if (!more) { d.items = []; d.count = 0; d.path = []; renderDirList(); }
    $('#dir-info').textContent = '加载中…'; $('#dir-more').hidden = true;
    try {
      const r = await getJSON(`/api/folders?cid=${d.cid}&offset=${d.items.length}&limit=115`);
      d.items = d.items.concat(r.items); d.count = r.count; d.path = r.path;
      $('#dir-info').textContent = `当前目录 ${d.cid} · 显示 ${d.items.length} / ${d.count} 个子目录`;
      $('#dir-more').hidden = d.items.length >= d.count;
      $('#dir-up').disabled = d.cid === '0';
      renderDirPath(); renderDirList();
    } catch (e) { $('#dir-info').textContent = '加载失败：' + e.message; if (d.cid !== '0') loadDir('0'); }
    finally { d.loading = false; }
  }
  function pickDir() {
    const d = state.dir; const last = d.path[d.path.length - 1];
    if (state.pickingSettingsDir) {
      $('#setting-save-dir').value = d.cid;
      state.pickingSettingsDir = false;
      $('#dir-dialog').close();
      $('#settings-dialog').showModal();
      return;
    }
    S.wpPathId = d.cid; S.wpPathName = last ? last.name : d.cid;
    S.save(); renderSaveDir();
    $('#dir-dialog').close();
    toast(`保存目录已设为：${S.wpPathName}`, 'ok');
  }

  // ---------- 提交 ----------
  async function openSubmit() {
    const ids = [...state.selection]; if (!ids.length) return;
    if (!saveDirId()) { toast('请先选择保存目录', 'warn'); openDirDialog(); return; }
    let pv;
    try { pv = await postJSON('/api/submit/preview', { btih: ids }); } catch (e) { toast(e.message, 'error'); return; }
    const total = pv.new + pv.retry; const L = state.meta.status_labels;
    const skipped = Object.entries(pv.skipped).map(([k, v]) => `${L[k] || k} ${v}`).join('、') || '无';
    const quota = num(state.meta['115'] && state.meta['115'].quota);
    const warn = quota && total > quota ? `<div class="warnbox">⚠️ 本次将添加 ${total} 条，超过 115 离线配额剩余 ${quota} 条，超出的部分可能被 115 拒绝。</div>` : '';
    const batches = Math.ceil(total / state.meta.limits.add_batch) + Math.ceil(pv.retry / state.meta.limits.add_batch);
    $('#submit-summary').innerHTML = `
      <ul class="kv">
        <li><b>未提交</b> ${pv.new} 条 → 添加到保存目录</li>
        <li><b>失败 / 不完整</b> ${pv.retry} 条 → 先删除任务，再重新添加</li>
        <li><b>跳过</b> ${esc(skipped)}${pv.unknown ? `、不在种子库 ${pv.unknown}` : ''}</li>
        <li><b>保存目录</b> ${esc(saveDirName())}</li>
        <li><b>分批</b> 每 ${state.meta.limits.add_batch} 条一批，共约 ${batches} 步</li>
      </ul>${warn}`;
    $('#submit-progress').hidden = true; $('#submit-log').textContent = ''; $('#progress-fill').style.width = '0';
    $('#submit-ok').hidden = false; $('#submit-cancel').textContent = '取消';
    $('#submit-dialog').showModal();
  }
  async function runSubmit() {
    const ids = [...state.selection];
    $('#submit-ok').hidden = true; $('#submit-cancel').textContent = '后台继续';
    $('#submit-progress').hidden = false;
    state.busy = true; updateSelInfo();
    const log = $('#submit-log');
    try {
      const r = await api('/api/submit', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ btih: ids, wp_path_id: saveDirId() }) });
      await readEvents(r, (ev) => handleEvent(ev, log));
    } catch (e) { log.textContent += `\n出错：${e.message}`; toast(e.message, 'error', 10000); }
    finally {
      state.busy = false; updateSelInfo(); $('#submit-cancel').textContent = '关闭';
      loadMeta().then(() => Promise.all([loadStats(), loadList(), loadAccount(true)])).catch(() => {});
    }
  }
  function handleEvent(ev, log) {
    const T = { submit: '新提交', retry: '失败重试', delete: '删除', add: '添加' };
    if (ev.type === 'start') {
      state.steps = ev.steps;
      const quota = ev.quota_before == null ? '' : `，提交前离线配额 ${ev.quota_before}`;
      log.textContent += `开始：新提交 ${ev.new} 条，失败 / 不完整重试 ${ev.retry} 条，共 ${ev.steps} 步${quota}\n`;
    } else if (ev.type === 'step') {
      log.textContent += `[${ev.no}/${state.steps}] ${T[ev.kind]} · ${T[ev.step]} ${ev.count} 条 → ${ev.ok ? '成功' : '失败：' + ev.message}\n`;
      $('#progress-fill').style.width = Math.round(ev.no / Math.max(1, state.steps) * 100) + '%';
      log.scrollTop = log.scrollHeight;
    } else if (ev.type === 'done') {
      // 提交成功的从选中里移除；失败 / 被跳过的保留选中，方便处理后再提交
      (ev.ok || []).forEach((h) => state.selection.delete(h));
      const s = ev.summary;
      const kept = (ev.failed || []).length;
      const apiAccepted = s.added + s.retried;
      const quotaResult = ev.quota_successful == null
        ? `配额核验不可用，115 接口接受 ${apiAccepted} 条`
        : `按离线配额变化核算实际成功 ${ev.quota_successful} 条（${ev.quota_before} → ${ev.quota_after}）`;
      log.textContent += `\n完成：${quotaResult}；\n接口新增 ${s.added} 条、重试 ${s.retried} 条，删除失败 ${s.delete_failed} 条，添加失败 ${s.add_failed} 条${ev.sync_error ? '\n' + ev.sync_error : ''}\n`;
      if (kept) log.textContent += `${kept} 条添加失败，仍保持选中，可处理后重新提交\n`;
      $('#progress-fill').style.width = '100%';
      toast(`完成：${ev.quota_successful == null ? `接口接受 ${apiAccepted}` : `配额核算成功 ${ev.quota_successful}`} 条`,
        s.add_failed || s.delete_failed ? 'warn' : 'ok', 8000);
    } else if (ev.type === 'error') {
      (ev.ok || []).forEach((h) => state.selection.delete(h));
      log.textContent += `\n错误：${ev.message}\n`;
      toast(ev.message, 'error', 10000);
    }
  }

  // ---------- 导出 ----------
  function exportFiltered() {
    const a = document.createElement('a');
    a.href = '/api/export?' + filterQS().toString();
    a.download = `saveanna-${stamp()}.json`;
    document.body.appendChild(a); a.click(); a.remove();
  }
  async function exportSelected() {
    const ids = [...state.selection];
    try {
      const r = await api('/api/export', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ btih: ids }) });
      downloadBlob(await r.blob(), `saveanna-selected-${stamp()}.json`);
    } catch (e) { toast(e.message, 'error'); }
  }

  // ---------- 批量认领用磁力 ----------
  // SaveAnna「批量认领」只读取 xt=urn:btih:，每批最多 2000 个；只应认领 100% 下载完成的种子
  const claim = { idsFiltered: [], idsSelected: [], ids: [] };
  const claimMagnet = (btih) => `magnet:?xt=urn:btih:${btih}`;
  function claimScope() { return document.querySelector('input[name="claim-scope"]:checked').value; }
  async function openClaimDialog() {
    const size = state.meta.limits.claim_batch || 2000;
    $('#claim-batch-size').textContent = size;
    $('#claim-n-filtered').textContent = '…'; $('#claim-n-selected').textContent = '…';
    $('#claim-batches').innerHTML = '<li class="empty">加载中…</li>';
    $('#claim-download').disabled = true;
    $('#claim-dialog').showModal();
    const p = filterQS(); p.set('status', 'claimable');  // 强制：115 已完成且进度 100%，其余筛选沿用
    const selected = [...state.selection];
    const [filtered, picked] = await Promise.all([
      getJSON('/api/torrents/ids?' + p),
      selected.length
        ? api('/api/export', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ btih: selected }) }).then((r) => r.json())
        : Promise.resolve({ items: [] }),
    ]).catch((e) => { toast(e.message, 'error'); return null; });
    if (!picked) { $('#claim-dialog').close(); return; }
    claim.idsFiltered = filtered.ids;
    claim.idsSelected = picked.items.filter((it) => it.status_group === 'finished' && num(it.task.percentDone) >= 100).map((it) => it.btih);
    $('#claim-n-filtered').textContent = claim.idsFiltered.length;
    $('#claim-n-selected').textContent = claim.idsSelected.length;
    const selRadio = document.querySelector('input[name="claim-scope"][value="selected"]');
    selRadio.disabled = !claim.idsSelected.length;
    document.querySelector('input[name="claim-scope"][value="filtered"]').checked = true;
    renderClaimBatches();
  }
  function renderClaimBatches() {
    const size = state.meta.limits.claim_batch || 2000;
    claim.ids = claimScope() === 'selected' ? claim.idsSelected : claim.idsFiltered;
    const ids = claim.ids, n = Math.ceil(ids.length / size), ul = $('#claim-batches');
    ul.innerHTML = !ids.length ? '<li class="empty">没有符合条件的种子</li>'
      : Array.from({ length: n }, (_, i) => {
        const a = i * size, b = Math.min(ids.length, (i + 1) * size);
        return `<li><span>第 ${i + 1} 批 · ${b - a} 条${n > 1 ? `（第 ${a + 1}–${b} 条）` : ''}</span><button class="btn small" data-copy="${i}">复制</button></li>`;
      }).join('');
    $('#claim-download').disabled = !ids.length;
  }
  function copyClaimBatch(i) {
    const size = state.meta.limits.claim_batch || 2000;
    const part = claim.ids.slice(i * size, (i + 1) * size);
    navigator.clipboard.writeText(part.map(claimMagnet).join('\n'))
      .then(() => toast(`已复制 ${part.length} 条磁力链接，去 SaveAnna 批量认领处粘贴`, 'ok', 6000))
      .catch(() => toast('复制失败', 'error'));
  }
  function downloadClaimTxt() {
    const blob = new Blob([claim.ids.map(claimMagnet).join('\n') + '\n'], { type: 'text/plain' });
    downloadBlob(blob, `saveanna-claim-${stamp()}.txt`);
  }

  // ---------- 115 分享 ----------
  // 把 115 离线任务里已 100% 下载完成、尚未分享的种子按批创建分享链接；每个种子的分享状态记在库里
  // 对话框有两种模式：batch = 把离线任务里可分享的种子按批分享；single = 为选中的每个种子各建一个分享
  const share = { total: 0, done: 0, items: [], mode: 'batch', okHashes: [], rebuildCode: '', selected: new Set() };
  const shareBatchSize = () => clampNum($('#share-batch').value, ...state.meta.limits.share_batch_range, state.meta.limits.share_batch);
  const excludedText = (ex) => {
    const X = share.mode === 'batch' ? (state.meta.excluded_labels || {}) : (state.meta.single_labels || {});
    return Object.entries(ex || {}).filter(([, v]) => v).map(([k, v]) => `${X[k] || k} ${v}`).join('、');
  };
  // 今天的分享额度（预演接口都带 quota = {limit, used, left}）：每天最多建 limit 个，用完了明天再继续。
  // want = 这次要建的个数，超过剩余额度时说明只会建一部分
  const quotaLine = (q, want) => !q ? '' : q.left === 0
    ? `<li><b>今日额度</b> 已建 ${q.used} / ${q.limit}，已用完，明天再继续</li>`
    : `<li><b>今日额度</b> 已建 ${q.used} / ${q.limit}${want > q.left ? `，这次最多再建 ${q.left} 个，其余的明天继续` : ''}</li>`;
  function copyText(text, msg, kind = 'ok', ms = 3000) {
    navigator.clipboard.writeText(text).then(() => toast(msg, kind, ms)).catch(() => toast('复制失败', 'error'));
  }
  // rebuild：把「含隐藏文件」的分享里的种子逐个单独重建（rebuildCode 为空 = 全部这样的分享），事件流同 single
  async function openShareDialog(mode = 'batch', rebuildCode = '') {
    if (state.busy) return;
    share.mode = mode; share.okHashes = []; share.rebuildCode = rebuildCode;
    const rebuild = mode === 'rebuild';
    $('#share-title').textContent = rebuild ? '逐个重建分享（每个种子单独一个）' : mode === 'single' ? '逐个分享选中的种子' : '创建 115 分享';
    $('#share-batch-label').hidden = mode !== 'batch';  // 单独 / 重建分享固定每个种子一个分享，没有「每批」
    $('#share-summary').innerHTML = `<p class="info">${rebuild ? '正在统计含隐藏文件的分享里的种子…' : '正在拉取 115 离线任务列表…'}</p>`;
    $('#share-options').hidden = true; $('#share-progress').hidden = true;
    $('#share-log').textContent = ''; $('#share-progress-fill').style.width = '0';
    $('#share-ok').hidden = false; $('#share-ok').disabled = true; $('#share-cancel').textContent = '取消';
    // 提取码：上次用过的 > 环境变量默认值；留空 = 沿用 115 自动生成的
    $('#share-code').value = S.shareCode !== null ? S.shareCode : (state.meta.defaults.share_code || '');
    $('#share-batch').value = S.shareBatch;
    $('#share-dialog').showModal();
    await loadSharePreview();
  }
  async function loadSharePreview() {
    const per = shareBatchSize();
    const single = share.mode === 'single', rebuild = share.mode === 'rebuild';
    try {
      if (rebuild) {
        // 只看库：含隐藏文件的分享里的种子；已改记到正常分享里的（重建过）、未完成的跳过
        const pv = await postJSON('/api/shares/rebuild/preview', { share_code: share.rebuildCode || '' });
        share.preview = pv;
        const ex = excludedText(pv.excluded) || '无';
        const list = (pv.shares || []).map((s) => `${esc(s.share_code)}（${s.count} 个种子）`).join('、');
        $('#share-summary').innerHTML = `
          <ul class="kv">
            <li><b>含隐藏文件的分享</b> ${list || '无'}</li>
            <li><b>单独分享</b> ${pv.total} 个种子（每个种子各建一个分享链接）${pv.pending ? `，其中 ${pv.pending} 个还没有下载结果 id，开始时会先拉一遍 115 任务列表补上` : ''}</li>
            <li><b>跳过</b> ${esc(ex)}</li>
            ${quotaLine(pv.quota, pv.total)}
          </ul>
          <p class="info">批量分享被标记「含隐藏文件」时看不出是哪个种子有问题：把每个种子各建一个单独分享，建完后到「分享链接」里点「刷新状态」，各自的标记就说明了问题。
          只有 1 个种子的分享不重建（被隐藏的就是它自己）。种子会改记到新的单独分享；<b>里面的种子全部重建成功后，原来的批量分享会在 115 上取消</b>（链接失效，文件不动），有失败则保留原分享。</p>`;
      } else if (single) {
        // 只看库：已选中且 115 已完成 100% 的种子；已在正常分享里的、未完成的跳过
        const pv = await postJSON('/api/shares/single/preview', { btih: [...state.selection] });
        share.preview = pv;
        const ex = excludedText(pv.excluded) || '无';
        $('#share-summary').innerHTML = `
          <ul class="kv">
            <li><b>已选</b> ${pv.selected} 个 → <b>单独分享 ${pv.total} 个</b>（每个种子各建一个分享链接）${pv.pending ? `，其中 ${pv.pending} 个还没有下载结果 id，开始时会先拉一遍 115 任务列表补上` : ''}</li>
            <li><b>跳过</b> ${esc(ex)}</li>
            ${quotaLine(pv.quota, pv.total)}
          </ul>
          <p class="info">按添加时间先后逐个创建，每个分享长期有效。用于批量分享被标记「含隐藏文件」时把种子拆出来：各自的分享再看标记，就知道是哪个种子有问题。
          种子会改记到新的单独分享；它们原来所在的「含隐藏文件」分享被拆空时，会在 115 上取消那个分享（链接失效，文件不动；有失败则保留）。建成的会从选中里移除，失败的保留选中。</p>`;
      } else {
        // 分享对象来自 115 离线任务（已完成 100% 且未分享的种子），不依赖任何目录
        const pv = await postJSON('/api/share/preview', { per_share: per });
        share.preview = pv;
        const ex = excludedText(pv.excluded) || '无';
        const sizes = pv.batches || [];
        const desc = sizes.length ? `${sizes.length} 个分享（${sizes.slice(0, 10).join(' + ')}${sizes.length > 10 ? ' + …' : ''}）` : '0 个分享';
        // 115 要求一个分享里的条目在同一目录，所以按任务的保存目录分组
        const groups = (pv.groups || []).map((g) => `${esc(g.name)} ${g.count} 个 → ${g.shares} 个分享`).join('；');
        $('#share-summary').innerHTML = `
          <ul class="kv">
            <li><b>可分享</b> ${pv.total} 个种子（115 离线任务已完成且 100%，尚未分享）→ ${esc(desc)}</li>
            <li><b>不分享</b> ${esc(ex)}</li>
            ${groups ? `<li><b>分目录</b> ${groups}</li>` : ''}
            ${quotaLine(pv.quota, sizes.length)}
          </ul>
          <p class="info">分享的是任务的下载结果（文件夹移动过也没关系），按添加时间先后分批，每个分享长期有效、每个最多 ${per} 个种子；
          新建后 115 要处理一段时间（「处理中」），状态不会自动更新，可在「分享链接」里点「刷新状态」查看。</p>`;
      }
      $('#share-options').hidden = false;
      // 今天的额度用完了就不能开始（quota 缺失 = 后端还是旧版，不拦）
      $('#share-ok').disabled = !share.preview.total || !!(share.preview.quota && !share.preview.quota.left);
    } catch (e) {
      $('#share-summary').innerHTML = `<p class="warn">预演失败：${esc(e.message)}</p>`;
    }
  }
  async function runShare() {
    const code = $('#share-code').value.trim(), per = shareBatchSize();
    if (code && !/^[A-Za-z0-9]{4}$/.test(code)) { toast('提取码需为 4 位字母或数字', 'warn'); return; }
    const single = share.mode === 'single', rebuild = share.mode === 'rebuild';
    S.shareCode = code; S.shareBatch = per; S.save();
    $('#share-ok').hidden = true; $('#share-cancel').textContent = '后台继续'; $('#share-options').hidden = true;
    $('#share-progress').hidden = false;
    state.busy = true; updateSelInfo();
    const log = $('#share-log');
    share.okHashes = [];
    try {
      const r = await api(rebuild ? '/api/shares/rebuild' : single ? '/api/shares/single' : '/api/share',
        { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(rebuild ? { share_code: share.rebuildCode || '', receive_code: code }
            : single ? { btih: [...state.selection], receive_code: code } : { receive_code: code, per_share: per }) });
      await readEvents(r, (ev) => handleShareEvent(ev, log));
    } catch (e) { log.textContent += `\n出错：${e.message}`; toast(e.message, 'error', 10000); }
    finally {
      // 单独分享：建成的从选中里移除；失败 / 跳过的保留选中
      share.okHashes.forEach((h) => state.selection.delete(h));
      state.busy = false; updateSelInfo(); $('#share-cancel').textContent = '关闭';
      loadMeta().then(() => Promise.all([loadStats(), loadList(), loadAccount(true)])).catch(() => {});
      if (rebuild && $('#shares-dialog').open) loadShares();  // 重建后分享列表变了（种子改记到新的单独分享）
    }
  }
  function handleShareEvent(ev, log) {
    if (ev.type === 'progress') {
      log.textContent += ev.message + '\n';
    } else if (ev.type === 'start') {
      share.total = ev.total; share.done = 0;
      const ex = excludedText(ev.excluded);
      log.textContent += `开始：${ev.total} 个种子，${ev.shares} 个分享${ex ? `（跳过：${ex}）` : ''}\n`;
    } else if (ev.type === 'step') {
      if (ev.ok) {
        share.done += ev.count;
        if (ev.btih) share.okHashes.push(ev.btih);
        log.textContent += `✓ ${ev.name ? `${ev.name.slice(0, 60)} → ` : `${ev.count} 个种子 → `}${ev.link}${ev.receive_code ? `  提取码 ${ev.receive_code}` : ''}${ev.state_text ? `（${ev.state_text}）` : ''}\n`;
      } else log.textContent += `✗ ${ev.name ? `${ev.name.slice(0, 60)} → ` : `${ev.count} 个种子 → `}失败：${ev.message}\n`;
      $('#share-progress-fill').style.width = Math.round(share.done / Math.max(1, share.total) * 100) + '%';
      log.scrollTop = log.scrollHeight;
    } else if (ev.type === 'done') {
      const s = ev.summary;
      log.textContent += `\n完成：创建 ${s.created} 个分享，覆盖 ${s.shared} 个种子，失败 ${s.failed} 个\n`;
      // 逐个重建：种子都重建成功的原分享已在 115 上取消；有失败 / 取消失败的保留并说明原因
      if ((ev.cancelled || []).length) log.textContent += `已取消原来的批量分享：${ev.cancelled.join('、')}\n`;
      (ev.kept || []).forEach((k) => { log.textContent += `原分享保留 ${k}\n`; });
      (ev.errors || []).forEach((e) => { log.textContent += `  ✗ ${e}\n`; });
      // 今天建的分享到了每日上限、就此停下时带 notice（还剩多少没处理，明天再继续）
      if (ev.notice) log.textContent += `${ev.notice}\n`;
      if ((ev.shares || []).length) log.textContent += '\n分享链接（提交给 SaveAnna 时，到「分享链接」里点「复制提交内容」，会带上每个分享包含的种子清单）：\n' + ev.shares.map((x) => x.link).join('\n') + '\n';
      $('#share-progress-fill').style.width = '100%';
      const cancelled = (ev.cancelled || []).length;
      if (ev.notice) toast(ev.notice, 'warn', 12000);
      else toast(`完成：创建 ${s.created} 个分享，覆盖 ${s.shared} 个种子，失败 ${s.failed} 个${cancelled ? `，取消原分享 ${cancelled} 个` : ''}${(ev.kept || []).length ? `，保留原分享 ${ev.kept.length} 个` : ''}`,
        s.failed || (ev.kept || []).length ? 'warn' : 'ok', 8000);
    } else if (ev.type === 'error') {
      log.textContent += `\n中止：${ev.message}\n`;
      toast(ev.message, 'error', 10000);
    }
  }
  async function openSharesDialog() {
    $('#shares-dialog').showModal();
    // 只显示库里记录的状态，不去 115 查询：大分享 115 要处理很久，状态由用户点「刷新状态」时再更新
    await loadShares(false);
  }
  async function loadShares(refresh = false) {
    const info = $('#shares-info'), ul = $('#shares-list');
    info.textContent = refresh ? '正在从 115 刷新分享状态…' : '加载中…';
    try {
      const d = refresh ? await postJSON('/api/shares/refresh', {}) : await getJSON('/api/shares');
      const list = d.items ? d : d.shares;  // 刷新接口把列表放在 shares 字段里
      share.items = list.items || [];
      renderShares();
      const checked = Math.max(0, ...share.items.map((s) => num(s.checked_at)));
      info.textContent = sharesSummary(list, refresh ? d : null);
    } catch (e) {
      info.textContent = '加载失败：' + e.message;
      if (share.items.length) renderShares();
    }
  }
  // 可认领 / 可提交 = 分享状态正常且不含对匿名访客隐藏的文件（have_vio_file，点「刷新状态」时从 115 读取）
  function sharesSummary(list, d) {
    const it = list.items || [];
    const claimOk = it.filter((s) => s.claim_ok && !s.claimed).length;
    const claimed = it.filter((s) => s.claimed).length, vio = it.filter((s) => s.have_vio === 1).length;
    const submissionSeeds = it.filter((s) => s.claim_ok).reduce((total, s) => total + num(s.torrent_count), 0);
    const pending = it.filter((s) => s.active && s.have_vio === -1).length;
    const checked = Math.max(0, ...it.map((s) => num(s.checked_at)));
    const parts = [`待认领 ${claimOk} 个`, `已标记认领 ${claimed} 个`, `提交内容共 ${submissionSeeds} 个种子`];
    if (vio) parts.push(`含隐藏文件 ${vio} 个（别人下不全，不能认领，也不在提交内容里）`);
    if (pending) parts.push(`${pending} 个还没读取隐藏文件标记，点「刷新状态」`);
    const head = d
      ? `已从 115 刷新（${fmtTime(Date.now() / 1000)}）：115 上共 ${d.total} 个分享，其中本工具创建 ${list.count} 个${d.missing ? `，${d.missing} 个在 115 上已找不到` : ''}`
      : `本工具创建的分享 ${list.count} 个${checked ? ` · 状态更新于 ${ago(checked)}` : ''}`;
    return `${head} · ${parts.join('，')}`;
  }
  function renderShares() {
    const ul = $('#shares-list'), items = share.items;
    if (!items.length) {
      ul.innerHTML = '<li class="empty">还没有创建分享。点「创建分享」把已 100% 下载完成的种子分批分享。</li>';
    } else {
      const st = (s) => s.share_group === 'invalid' ? 'sh-invalid' : (s.share_state === 0 ? 'st-waiting' : 'st-finished');
      const extra = (s) => s.have_vio === 1
        ? '<span class="badge sh-invalid" title="含被 115 对匿名访客隐藏的文件：别人下不全，不能认领，也不在提交内容里">含隐藏文件</span>'
        : (s.claimed ? '<span class="ok" title="已在本工具标记为认领完成">✓ 已认领</span>'
          : (s.claim_ok ? '<span class="ok" title="分享正常且不含隐藏文件">可认领</span>'
            : (s.active && s.have_vio === -1 ? '<span class="dim" title="还没从 115 读取隐藏文件标记，点「刷新状态」">未检查</span>' : '')));
      ul.innerHTML = items.map((s) => `
        <li class="share-item${s.active ? '' : ' invalid'}" data-code="${esc(s.share_code)}">
          <div class="share-head">
            ${s.claim_ok && !s.claimed ? `<label class="share-select"><input type="checkbox" data-mark-select="${esc(s.share_code)}" aria-label="选择分享 ${esc(s.share_code)}" ${share.selected.has(s.share_code) ? 'checked' : ''}></label>` : ''}
            <button class="sharelink" data-link="${esc(s.link)}" title="点击复制分享链接 · 提取码 ${esc(s.receive_code || '无')}">${esc(s.share_code)}</button>
            <span class="h">提取码 ${esc(s.receive_code || '无')}</span>
            <span class="badge ${st(s)}">${esc(s.share_state_text || (state.meta.share_labels || {})[s.share_group] || '')}</span>
            ${extra(s)}
            <span class="info">${s.torrent_count} 个种子 · ${fmtBytes(s.file_size)} · ${fmtTime(s.created_at)}</span>
            <span class="spacer"></span>
            ${s.claim_ok ? `<button class="btn tiny" data-copytext="${esc(s.share_code)}" title="复制这个分享的提交文本：链接、提取码、包含的种子清单">复制清单</button>` : ''}
            ${s.have_vio === 1 && num(s.torrent_count) > 1 ? `<button class="btn tiny share" data-rebuild="${esc(s.share_code)}" title="把这个分享里的 ${s.torrent_count} 个种子各建一个单独的分享链接（之后点「刷新状态」看各自的标记）；全部成功后在 115 上取消这个分享">逐个重建</button>` : ''}
            <button class="btn tiny" data-toggle="${esc(s.share_code)}">查看种子</button>
          </div>
          <ul class="share-torrents" hidden></ul>
        </li>`).join('');
    }
    // 链接和提交内容只取可认领的分享（正常且不含隐藏文件）；一键重建只针对不止一个种子的「含隐藏文件」分享
    //（只有 1 个种子的拆不拆都一样，被隐藏的就是它自己）
    const ok = items.filter((s) => s.claim_ok).length;
    $('#shares-copy').disabled = !ok; $('#shares-submit').disabled = !ok; $('#shares-download').disabled = !ok;
    $('#shares-rebuild').disabled = state.busy || !items.some((s) => s.have_vio === 1 && num(s.torrent_count) > 1);
    const pending = items.filter((s) => s.claim_ok && !s.claimed);
    share.selected = new Set([...share.selected].filter((code) => pending.some((s) => s.share_code === code)));
    $('#shares-select-claimable').disabled = state.busy || !pending.length;
    $('#shares-mark-selected').disabled = state.busy || !share.selected.size;
    $('#shares-mark-all').disabled = state.busy || !pending.length;
  }
  async function markSharesClaimed(allClaimable = false) {
    const codes = [...share.selected];
    if (!allClaimable && !codes.length) return;
    if (allClaimable && !confirm('将所有尚未标记的可认领分享标记为已认领？')) return;
    state.busy = true;
    renderShares();
    try {
      const result = await postJSON('/api/shares/mark-claimed', allClaimable
        ? { all_claimable: true }
        : { share_codes: codes });
      share.selected.clear();
      await loadShares();
      toast(`已标记 ${result.marked} 个分享为已认领`, 'ok');
    } catch (e) {
      toast('标记失败：' + e.message, 'error');
    } finally {
      state.busy = false;
      renderShares();
    }
  }
  // 提交文本（给 SaveAnna「批量上传」）由后端生成：链接、提取码、包含的种子清单
  async function copyShareText(code) {
    try {
      const r = await api(code ? `/api/shares/${encodeURIComponent(code)}/text` : '/api/shares/text');
      copyText(await r.text(), code ? '已复制这个分享的提交文本（链接 + 提取码 + 种子清单）' : '已复制全部分享的提交文本（链接 + 提取码 + 种子清单）');
    } catch (e) { toast(e.message, 'error'); }
  }
  async function toggleShareTorrents(code, box) {
    if (!box.hidden) { box.hidden = true; return; }
    if (!box.children.length) {
      box.innerHTML = '<li class="empty">加载中…</li>';
      try {
        const d = await getJSON(`/api/shares/${encodeURIComponent(code)}/torrents`);
        box.innerHTML = d.items.length ? d.items.map((it) => `<li>${torrentHashLink(it.btih)}<span class="tn" title="${esc(it.btih)}">${esc(it.name)}</span><span class="info">${it.size_gb != null ? fmtGB(num(it.size_gb)) : ''}</span></li>`).join('')
          : '<li class="empty">没有记录</li>';
      } catch (e) { box.innerHTML = `<li class="empty">加载失败：${esc(e.message)}</li>`; }
    }
    box.hidden = false;
  }

  // ---------- 事件绑定 ----------
  function bindUI() {
    // 设置项
    const inPageSize = $('#in-page-size'), inMaxPages = $('#in-max-pages'), inAuto = $('#in-auto'), inFull = $('#in-full');
    inPageSize.value = S.pageSize; inMaxPages.value = S.maxPages; inAuto.checked = S.auto; inFull.checked = S.fullSync;
    inMaxPages.disabled = S.auto;
    const applySettings = () => {
      S.pageSize = clampNum(inPageSize.value, ...state.meta.limits.page_size_range, 500);
      S.maxPages = clampNum(inMaxPages.value, ...state.meta.limits.max_pages_range, 3);
      S.auto = inAuto.checked; S.fullSync = inFull.checked; inMaxPages.disabled = S.auto;
      S.save();
      inPageSize.value = S.pageSize; inMaxPages.value = S.maxPages;
    };
    $('#in-table-size').value = String(S.tableSize);
    if (![...$('#in-table-size').options].some((o) => o.value === String(S.tableSize))) $('#in-table-size').value = '100';
    const applyTableSize = () => { S.tableSize = num($('#in-table-size').value) || 100; S.save(); reload(); };
    $('#in-table-size').onchange = applyTableSize;
    inPageSize.onchange = applySettings; inMaxPages.onchange = applySettings; inAuto.onchange = applySettings; inFull.onchange = applySettings;
    // 同步按钮
    $('#btn-sync-sa').onclick = syncSaveanna;
    $('#btn-sync-115').onclick = sync115;
    $('#btn-pick-dir').onclick = openDirDialog;
    // 筛选
    $('#f-danger').onchange = (e) => { F.danger = e.target.value; reload(); };
    $('#f-source').onchange = (e) => { F.source = e.target.value; reload(); };
    $('#f-status').onchange = (e) => { F.status = e.target.value; reload(); };
    $('#f-share').onchange = (e) => { F.share = e.target.value; reload(); };
    $('#f-unsaved').onchange = (e) => { F.unsaved = e.target.checked; reload(); };
    $('#f-sort').onchange = (e) => { F.sort = e.target.value; reload(); };
    let qTimer;
    $('#f-q').oninput = (e) => { clearTimeout(qTimer); qTimer = setTimeout(() => { F.q = e.target.value.trim(); reload(); }, 300); };
    $('#btn-export').onclick = exportFiltered;
    $('#btn-export-sel').onclick = exportSelected;
    // 批量认领
    $('#btn-claim').onclick = openClaimDialog;
    document.querySelectorAll('input[name="claim-scope"]').forEach((r) => { r.onchange = renderClaimBatches; });
    $('#claim-batches').onclick = (e) => { const b = e.target.closest('button[data-copy]'); if (b) copyClaimBatch(Number(b.dataset.copy)); };
    $('#claim-close').onclick = () => $('#claim-dialog').close();
    $('#claim-download').onclick = downloadClaimTxt;
    // 选择
    $('#ck-page').onchange = (e) => { state.items.forEach((it) => toggle(it.btih, e.target.checked)); renderRows(); };
    $('#rows').onchange = (e) => {
      if (e.target.type !== 'checkbox') return;
      const tr = e.target.closest('tr'); toggle(tr.dataset.btih, e.target.checked);
      tr.classList.toggle('sel', e.target.checked); updateSelInfo();
    };
    $('#rows').onclick = (e) => {
      const one = e.target.closest('button[data-share-one]');
      if (one) { shareOne(one.dataset.shareOne); return; }
      const btn = e.target.closest('button.copy'); if (!btn) return;
      navigator.clipboard.writeText(btn.dataset.magnet).then(() => toast('磁力链接已复制', 'ok', 2000)).catch(() => toast('复制失败', 'error'));
    };
    // 分享码徽标（表格里和分享列表里都有）：按钮只显示分享码，点击复制「链接?password=提取码」
    document.addEventListener('click', (e) => {
      const b = e.target.closest('button.sharelink'); if (!b) return;
      const link = b.dataset.link;
      // 不带提取码的只会是早期版本没记下提取码的旧记录：「刷新状态」从 115 拉取后就有了
      if (/[?&]password=/.test(link)) copyText(link, '分享链接已复制（含提取码）');
      else copyText(link, '链接已复制，但这条旧记录还没有提取码：请在分享对话框点「刷新状态」后再复制', 'warn', 6000);
    });
    $('#btn-select-all').onclick = async () => {
      try {
        const d = await getJSON('/api/torrents/ids?' + filterQS());
        d.ids.forEach((id) => state.selection.add(id));
        renderRows(); toast(`已全选 ${d.count} 条`, 'ok', 3000);
      } catch (e) { toast(e.message, 'error'); }
    };
    $('#btn-clear').onclick = () => { state.selection.clear(); renderRows(); };
    $('#btn-copy').onclick = async () => {
      const ids = [...state.selection];
      // 选中项可能跨页，导出接口按 id 取完整记录以拿到磁力链接
      const r = await api('/api/export', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ btih: ids }) });
      let magnets = [];
      try { magnets = (await r.json()).items.map((it) => it.magnet); } catch { }
      navigator.clipboard.writeText(magnets.join('\n')).then(() => toast(`已复制 ${magnets.length} 条磁力链接`, 'ok')).catch(() => toast('复制失败', 'error'));
    };
    // 分页
    $('#pg-first').onclick = () => goPage(1);
    $('#pg-prev').onclick = () => { if (state.page > 1) { state.page--; loadList(); } };
    $('#pg-next').onclick = () => { if (state.page < state.pages) { state.page++; loadList(); } };
    $('#pg-last').onclick = () => goPage(state.pages);
    $('#pg-input').onchange = () => goPage($('#pg-input').value);  // 回车或失焦时生效
    // 提交对话框
    $('#btn-submit').onclick = openSubmit;
    $('#submit-ok').onclick = runSubmit;
    $('#submit-cancel').onclick = () => $('#submit-dialog').close();
    $('#submit-dialog').addEventListener('cancel', (e) => { if (state.busy) e.preventDefault(); });
    $('#submit-dialog').addEventListener('close', () => { if (!state.busy) { $('#submit-ok').hidden = false; } });
    $('#dir-list').onclick = (e) => {
      const b = e.target.closest('.dir-item'); if (!b) return;
      loadDir(b.dataset.cid);
    };
    $('#dir-path').onclick = (e) => {
      const b = e.target.closest('.crumb'); if (!b) return;
      loadDir(b.dataset.cid);
    };
    $('#dir-more').onclick = () => loadDir(state.dir.cid, true);
    $('#dir-up').onclick = () => { const p = state.dir.path; const up = p[p.length - 2]; loadDir(up ? up.cid : '0'); };
    $('#dir-filter').oninput = () => renderDirList();
    $('#dir-dialog').addEventListener('close', () => {
      if (!state.pickingSettingsDir) return;
      state.pickingSettingsDir = false;
      $('#settings-dialog').showModal();
    });
    $('#dir-cancel').onclick = () => {
      const returnToSettings = state.pickingSettingsDir;
      state.pickingSettingsDir = false;
      $('#dir-dialog').close();
      if (returnToSettings) $('#settings-dialog').showModal();
    };
    $('#dir-pick').onclick = pickDir;
    // 创建分享对话框
    $('#btn-share').onclick = () => openShareDialog('batch');
    $('#btn-share-one').onclick = () => openShareDialog('single');
    $('#btn-shares').onclick = openSharesDialog;
    let batchTimer;
    // 改每批数量后重新预演（提取码不影响预演）
    $('#share-batch').oninput = () => { clearTimeout(batchTimer); batchTimer = setTimeout(() => { if (!state.busy && share.mode === 'batch') loadSharePreview(); }, 400); };
    $('#share-code').oninput = (e) => { S.shareCode = e.target.value.trim(); S.save(); };
    $('#share-ok').onclick = runShare;
    $('#share-cancel').onclick = () => $('#share-dialog').close();
    $('#share-dialog').addEventListener('cancel', (e) => { if (state.busy) e.preventDefault(); });
    $('#share-dialog').addEventListener('close', () => { if (!state.busy) { $('#share-ok').hidden = false; } });
    // 分享链接对话框
    $('#shares-refresh').onclick = () => { if (!state.busy) loadShares(true); };
    $('#shares-select-claimable').onclick = () => {
      share.selected = new Set(share.items.filter((s) => s.claim_ok && !s.claimed).map((s) => s.share_code));
      renderShares();
    };
    $('#shares-mark-selected').onclick = () => markSharesClaimed(false);
    $('#shares-mark-all').onclick = () => markSharesClaimed(true);
    $('#shares-list').onchange = (e) => {
      const checkbox = e.target.closest('input[data-mark-select]');
      if (!checkbox) return;
      if (checkbox.checked) share.selected.add(checkbox.dataset.markSelect);
      else share.selected.delete(checkbox.dataset.markSelect);
      renderShares();
    };
    $('#shares-rebuild').onclick = () => openShareDialog('rebuild');
    $('#shares-copy').onclick = () => {
      const ok = share.items.filter((s) => s.claim_ok);
      if (ok.length) copyText(ok.map((s) => s.link).join('\n'), `已复制 ${ok.length} 条分享链接`);
    };
    $('#shares-submit').onclick = () => { if (!state.busy) copyShareText(''); };
    $('#shares-download').onclick = () => {
      const a = document.createElement('a');
      a.href = '/api/shares/text?download=true'; a.download = `saveanna-shares-${stamp()}.txt`;
      document.body.appendChild(a); a.click(); a.remove();
    };
    $('#shares-close').onclick = () => $('#shares-dialog').close();
    $('#shares-list').onclick = (e) => {
      const c = e.target.closest('button[data-copytext]');
      if (c) { copyShareText(c.dataset.copytext); return; }
      const rb = e.target.closest('button[data-rebuild]');  // 只重建这一个「含隐藏文件」的分享
      if (rb) { openShareDialog('rebuild', rb.dataset.rebuild); return; }
      const b = e.target.closest('button[data-toggle]'); if (!b) return;
      toggleShareTorrents(b.dataset.toggle, b.closest('.share-item').querySelector('.share-torrents'));
    };
  }

  // ---------- 启动 ----------
  async function init() {
    bindRiskDialog();
    bindSettingsDialog();
    if (LS.get('risk_acknowledged', '0') !== '1') {
      openRiskDialog();
      await new Promise((resolve) => $('#risk-dialog').addEventListener('close', resolve, { once: true }));
    }
    if (LS.get('settings_saved', '0') !== '1') {
      await openSettingsDialog();
      if ($('#settings-dialog').open) await new Promise((resolve) => $('#settings-dialog').addEventListener('close', resolve, { once: true }));
    }
    bindUI();
    try { await loadSettings(); await loadMeta(); } catch (e) { toast('加载失败：' + e.message + '（服务未启动？）', 'error', 15000); return; }
    await Promise.all([loadStats(), loadList(), loadAccount()]);
    // 首次使用：库里还没有 115 任务时自动做一次全量拉取（之后手动点按钮走增量）
    if (state.meta.tasks_count === 0 && state.meta.cookie_file.exists) sync115();
  }
  init();
})();
