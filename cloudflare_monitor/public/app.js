(() => {
  'use strict';

  const STATUS_LABEL = { online: '在线', offline: '离线', waiting: '等待观测' };
  const LEVEL_NAME = { '-1': 'nodata', 0: 'offline', 1: 'partial', 2: 'online' };
  const RANGE_LABEL = { '1h': '近 1 小时', '6h': '近 6 小时', '24h': '近 24 小时', '7d': '近 7 天', '30d': '近 30 天' };
  const BIN_LABEL = { 60: '每分钟', 300: '每 5 分钟', 900: '每 15 分钟', 3600: '每小时', 10800: '每 3 小时' };
  const ICONS = {
    edge: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.6"/><path d="M3.7 12h16.6M12 3.4c3.1 3 3.1 14.2 0 17.2M12 3.4c-3.1 3-3.1 14.2 0 17.2"/></svg>',
    agent: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="7" rx="2"/><rect x="4" y="13" width="16" height="7" rx="2"/><path d="M8 7.5h.1M8 16.5h.1M12 7.5h4M12 16.5h4"/></svg>',
  };

  const state = {
    status: null,
    history: null,
    range: '24h',
    lastSuccessAt: 0,
    lastHistoryAt: 0,
    busyStatus: false,
    busyHistory: false,
    historyQueued: false,
    tipTarget: null,
  };

  const $ = (id) => document.getElementById(id);
  const el = {
    hero: $('hero'), title: $('overallTitle'), subtitle: $('overallSubtitle'),
    updated: $('lastUpdated'), online: $('onlineCount'), total: $('totalCount'),
    notice: $('notice'), noticeText: $('noticeText'), probeGrid: $('probeGrid'),
    overallHistory: $('overallHistory'), probeHistory: $('probeHistory'),
    historyError: $('historyError'), footnote: $('historyFootnote'), chart: $('chartScroll'),
    tabs: Array.from(document.querySelectorAll('#rangeTabs button')), tip: $('chartTip'),
  };

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  const pad2 = (n) => String(n).padStart(2, '0');

  function relTime(sec) {
    if (sec == null) return '等待首次上报';
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - sec);
    if (diff < 2) return '刚刚';
    if (diff < 60) return `${diff} 秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return `${Math.floor(diff / 86400)} 天前`;
  }

  function fullTime(sec) {
    const d = new Date(sec * 1000);
    return `${d.getMonth() + 1}月${d.getDate()}日 ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function clockTime(sec) {
    const d = new Date(sec * 1000);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function updateStamp(sec) {
    const d = new Date(sec * 1000);
    return `更新于 ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }

  function pct(value) {
    if (value == null || !Number.isFinite(value)) return '—';
    const clamped = Math.min(100, Math.max(0, value));
    if (clamped >= 99.995) return '100%';
    return `${clamped.toFixed(2)}%`;
  }

  function showNotice(text) {
    el.noticeText.textContent = text;
    el.notice.hidden = false;
  }

  function heroState(data) {
    const probes = data.probes || [];
    const down = probes.filter((p) => p.status === 'offline');
    const waiting = probes.filter((p) => p.status === 'waiting');
    switch (data.overall) {
      case 'healthy':
        return { state: 'healthy', title: '全部服务在线', subtitle: '所有观测点均正常上报，当前公网链路运行稳定。' };
      case 'degraded':
        if (down.length === 0) {
          return { state: 'degraded', title: '正在等待全部探针就绪', subtitle: `${waiting.map((p) => p.name).join('、')} 尚在进行首次观测，其余探针在线。` };
        }
        return {
          state: 'degraded', title: '部分服务受影响',
          subtitle: `${down.map((p) => p.name).join('、')} 当前不可用${waiting.length ? `，另有 ${waiting.length} 个观测点等待首次上报` : ''}。其余探针仍正常。`,
        };
      case 'offline':
        return { state: 'offline', title: '服务暂时不可用', subtitle: '所有观测点都未确认服务可用，请检查应用服务、主机与网络链路。' };
      case 'waiting':
        return { state: 'waiting', title: '正在等待首次观测', subtitle: '外部监控已经上线，探针将在下一轮检查后显示状态。' };
      default:
        return { state: 'waiting', title: '尚未配置观测探针', subtitle: '等待管理员启用可用性探针。' };
    }
  }

  function probeMarkup(p) {
    const status = Object.prototype.hasOwnProperty.call(STATUS_LABEL, p.status) ? p.status : 'waiting';
    const online = status === 'online';
    const latency = p.last_latency_ms == null ? '—' : `${Math.round(p.last_latency_ms)} ms`;
    let small;
    if (status === 'online') small = p.last_http_status == null ? 'TCP 已连通' : `HTTP ${p.last_http_status}`;
    else if (status === 'offline') small = p.stale ? '已超过心跳阈值' : (p.last_error || (p.last_http_status == null ? '连通性检查失败' : `HTTP ${p.last_http_status}`));
    else small = '尚无检查结果';
    let errorLine = '';
    if (status === 'offline') {
      if (p.last_error) errorLine = `<p class="probe-error">最近错误：${esc(p.last_error)}</p>`;
      else if (p.stale) errorLine = `<p class="probe-error">已超过 ${esc(p.offline_after_seconds)} 秒未收到该探针的上报。</p>`;
    }
    return `<article class="probe-card" data-status="${esc(status)}">
      <div class="probe-head">
        <span class="probe-icon">${ICONS[p.role] || ICONS.agent}</span>
        <div class="probe-title"><h3>${esc(p.name)}</h3><p>${esc(p.subtitle)}</p></div>
        <span class="state-pill"><i></i>${STATUS_LABEL[status]}</span>
      </div>
      <p class="probe-desc">${esc(p.description)}</p>
      <div class="probe-metrics">
        <div class="metric"><span>最近心跳</span><strong>${esc(relTime(p.last_seen))}</strong><small>${p.last_seen == null ? '等待首次上报' : esc(fullTime(p.last_seen))}</small></div>
        <div class="metric"><span>响应延迟</span><strong>${esc(latency)}</strong><small>${esc(small)}</small></div>
      </div>
      <div class="probe-foot"><span>每 ${esc(p.interval_seconds)} 秒检查</span><span>离线判定 ${esc(p.offline_after_seconds)} 秒</span></div>
      ${errorLine}
    </article>`;
  }

  function renderStatus(data) {
    const info = heroState(data);
    el.hero.dataset.state = info.state;
    el.title.textContent = info.title;
    el.subtitle.textContent = info.subtitle;
    el.online.textContent = String(data.online);
    el.total.textContent = String(data.total);
    el.updated.textContent = updateStamp(data.generated_at);
    el.probeGrid.innerHTML = (data.probes || []).map(probeMarkup).join('');
    el.notice.hidden = true;
  }

  function levelOf(n) {
    return LEVEL_NAME[String(n)] || 'nodata';
  }

  function binTip(start, seconds, level, overall) {
    const end = start + seconds;
    const ds = new Date(start * 1000);
    const de = new Date(end * 1000);
    const sameDay = ds.getFullYear() === de.getFullYear() && ds.getMonth() === de.getMonth() && ds.getDate() === de.getDate();
    const startText = fullTime(start);
    const endText = sameDay ? clockTime(end) : fullTime(end);
    const label = overall ? { online: '整体在线', partial: '部分时间在线', offline: '整体离线', nodata: '尚无完整观测' } : { online: '持续在线', partial: '部分时间在线', offline: '离线', nodata: '尚未观测' };
    return `${startText} – ${endText} · ${label[level]}`;
  }

  function ticksMarkup(bins, seconds, overall, from) {
    const html = bins.map((level, index) => {
      const name = levelOf(level);
      const tip = binTip(from + index * seconds, seconds, name, overall);
      return `<i class="tick" data-level="${name}" data-tip="${esc(tip)}" title="${esc(tip)}" role="img" aria-label="${esc(tip)}"></i>`;
    }).join('');
    return `<div class="ticks" style="grid-template-columns:repeat(${bins.length},minmax(0,1fr))">${html}</div>`;
  }

  function axisMarkup(history) {
    const lastStart = history.from + (history.bins_count - 1) * history.bin_seconds;
    return [0, 0.25, 0.5, 0.75, 1].map((part) => {
      const stamp = history.from + Math.round((lastStart - history.from) * part);
      const d = new Date(stamp * 1000);
      return `<span>${history.range === '24h' || history.range === '1h' || history.range === '6h' ? `${pad2(d.getHours())}:${pad2(d.getMinutes())}` : `${d.getMonth() + 1}/${d.getDate()}`}</span>`;
    }).join('');
  }

  function renderHistory(history) {
    const binsCount = history.overall.bins.length;
    history.bins_count = binsCount;
    const overall = history.overall;
    el.overallHistory.innerHTML = `<div class="history-row is-overall">
      <div><div class="row-title"><i></i><strong>整体服务</strong></div><p class="row-desc">全部探针同时在线</p></div>
      <div>${ticksMarkup(overall.bins, history.bin_seconds, true, history.from)}<div class="axis-labels">${axisMarkup(history)}</div></div>
      <div class="row-stat"><strong>${esc(pct(overall.availability))}</strong><span>${RANGE_LABEL[history.range]}可用性</span></div>
    </div>`;
    el.probeHistory.innerHTML = (history.probes || []).map((p) => `<div class="history-row">
      <div><div class="row-title"><i></i><strong>${esc(p.name)}</strong></div><p class="row-desc">${esc(p.subtitle)}</p></div>
      <div>${ticksMarkup(p.bins, history.bin_seconds, false, history.from)}</div>
      <div class="row-stat"><strong>${esc(pct(p.availability))}</strong><span>期间可用性</span></div>
    </div>`).join('');
    el.footnote.textContent = `每格 = ${BIN_LABEL[history.bin_seconds] || `${history.bin_seconds} 秒`} · 从首次观测开始统计，缺失采样按不可用计。`;
    el.historyError.hidden = true;
    el.chart.classList.remove('is-loading');
    el.chart.removeAttribute('aria-busy');
    hideTip();
  }

  async function fetchJson(path) {
    const response = await fetch(path, { cache: 'no-store', headers: { accept: 'application/json' } });
    let data;
    try { data = await response.json(); } catch { throw new Error(`HTTP ${response.status}`); }
    if (!response.ok || !data || data.ok !== true) throw new Error((data && data.error) || `HTTP ${response.status}`);
    return data;
  }

  async function loadStatus() {
    if (state.busyStatus) return;
    state.busyStatus = true;
    try {
      const data = await fetchJson('api/status');
      state.status = data;
      state.lastSuccessAt = Date.now();
      renderStatus(data);
      if (Date.now() - state.lastHistoryAt >= 30000) loadHistory();
    } catch {
      if (state.status) {
        showNotice('暂时无法连接监控数据接口，下面保留上一次成功获取的状态，并会自动重试。');
      } else {
        el.hero.dataset.state = 'error';
        el.title.textContent = '暂时无法读取监控数据';
        el.subtitle.textContent = '监控页正在自动重试连接数据接口，请稍候。';
        el.online.textContent = '—';
        el.total.textContent = '—';
        el.updated.textContent = '等待重新连接';
        showNotice('尚未取得任何观测数据。这通常表示监控接口暂时不可用。');
      }
    } finally {
      state.busyStatus = false;
    }
  }

  async function loadHistory() {
    if (state.busyHistory) { state.historyQueued = true; return; }
    state.busyHistory = true;
    const requestedRange = state.range;
    const previousRange = state.history && state.history.range;
    el.historyError.hidden = true;
    el.chart.classList.add('is-loading');
    el.chart.setAttribute('aria-busy', 'true');
    try {
      const data = await fetchJson(`api/history?range=${encodeURIComponent(requestedRange)}`);
      if (state.range !== requestedRange) return;
      state.history = data;
      state.lastHistoryAt = Date.now();
      renderHistory(data);
    } catch {
      if (state.range !== requestedRange) return;
      if (previousRange && previousRange !== requestedRange) {
        state.range = previousRange;
        updateTabs();
      }
      el.historyError.hidden = false;
      el.chart.classList.remove('is-loading');
      el.chart.removeAttribute('aria-busy');
    } finally {
      state.busyHistory = false;
      if (state.historyQueued) {
        state.historyQueued = false;
        loadHistory();
      }
    }
  }

  function updateTabs() {
    for (const button of el.tabs) {
      const active = button.dataset.range === state.range;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
      button.disabled = false;
    }
  }

  function hideTip() {
    state.tipTarget = null;
    el.tip.hidden = true;
    el.tip.classList.remove('below');
  }

  function moveTip(x, y) {
    const width = el.tip.offsetWidth || 160;
    const half = width / 2;
    const pad = 10;
    const left = Math.min(Math.max(x, pad + half), window.innerWidth - pad - half);
    el.tip.style.left = `${left}px`;
    el.tip.style.top = `${y}px`;
    el.tip.classList.toggle('below', y < 75);
  }

  el.tabs.forEach((button) => {
    button.addEventListener('click', () => {
      const next = button.dataset.range;
      if (!next || next === state.range) return;
      state.range = next;
      updateTabs();
      loadHistory();
    });
  });

  el.chart.addEventListener('pointerover', (event) => {
    const tick = event.target.closest('.tick');
    if (!tick) return;
    state.tipTarget = tick;
    el.tip.textContent = tick.dataset.tip || '';
    el.tip.hidden = false;
    moveTip(event.clientX, event.clientY);
  });
  el.chart.addEventListener('pointermove', (event) => {
    if (state.tipTarget) moveTip(event.clientX, event.clientY);
  });
  el.chart.addEventListener('pointerout', (event) => {
    const tick = event.target.closest('.tick');
    if (!tick) return;
    if (!event.relatedTarget || !tick.contains(event.relatedTarget)) hideTip();
  });
  el.chart.addEventListener('scroll', hideTip, { passive: true });
  window.addEventListener('blur', hideTip);

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      loadStatus();
      if (Date.now() - state.lastHistoryAt >= 30000) loadHistory();
    }
  });

  updateTabs();
  loadStatus();
  loadHistory();
  window.setInterval(loadStatus, 5000);
})();
