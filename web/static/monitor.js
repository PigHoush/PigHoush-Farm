/* ==================================================================
 * PigHoush UI Base —— 通用工具集 + 资源监控模块
 * 用法：在 index.html 末尾 <script src="monitor.js"></script> 引入。
 * 依赖 DOM 元素缺失时自动跳过，不报错；业务脚本可直接用 window.PigUI。
 *
 * 可在引入前用 window.PigUI_CONFIG 覆盖：
 *   window.PigUI_CONFIG = {
 *     prefKey: 'xxx_monitor_v1',   // 偏好 localStorage 键（各工具独立）
 *     statsPath: '/api/stats',     // 监控数据接口
 *     logoDark: '/static/icon-white.png',
 *     logoLight: '/static/icon.png'
 *   };
 * ================================================================== */

(() => {
  'use strict';

  const CONFIG = Object.assign({
    prefKey: 'pighoush_monitor_v1',
    statsPath: '/api/stats',
    logoDark: '/static/icon-white.png',
    logoLight: '/static/icon.png'
  }, window.PigUI_CONFIG || {});

  const $ = (id) => document.getElementById(id);

  /* ---------------- 通用工具（挂到 PigUI 供业务脚本复用） ---------------- */

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  async function api(path, opts = {}) {
    const r = await fetch(path, opts);
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  }

  function toast(msg, kind) {
    const box = $('toasts');
    if (!box) return;
    const t = document.createElement('div');
    t.className = 'toast' + (kind ? ' ' + kind : '');
    t.textContent = msg;
    box.appendChild(t);
    setTimeout(() => t.remove(), 3000);
  }

  function fmtMB(mb) {
    if (mb >= 1024) return (mb / 1024).toFixed(1) + 'G';
    return Math.round(mb) + 'M';
  }

  function fmtTime(ts) {
    if (!ts) return '—';
    const d = new Date(Number(ts) * 1000);
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getMonth() + 1}-${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function hexA(hex, a) {
    const r = parseInt(hex.slice(1, 3), 16);
    const g = parseInt(hex.slice(3, 5), 16);
    const b = parseInt(hex.slice(5, 7), 16);
    return `rgba(${r},${g},${b},${a})`;
  }

  function smoothArr(arr, win) {
    win = win | 0;
    if (!win || win < 1) return arr;
    const out = [];
    for (let i = 0; i < arr.length; i++) {
      const s = Math.max(0, i - win), e = Math.min(arr.length - 1, i + win);
      let t = 0;
      for (let j = s; j <= e; j++) t += arr[j];
      out.push(t / (e - s + 1));
    }
    return out;
  }

  function syncRangeFill(el) {
    if (!el) return;
    const min = Number(el.min) || 0, max = Number(el.max) || 1, v = Number(el.value);
    const pct = max > min ? ((v - min) / (max - min)) * 100 : 0;
    el.style.setProperty('--fill', pct + '%');
  }

  window.PigUI = { $, api, toast, escapeHtml, fmtMB, fmtTime, hexA, smoothArr, syncRangeFill, CONFIG };

  /* ---------------- 主题切换（可选控件） ---------------- */

  function bindTheme() {
    const btn = $('themeToggle');
    const root = document.documentElement;
    function updateLogo() {
      const img = $('brandLogo');
      if (img) img.src = (root.dataset.theme === 'dark' ? CONFIG.logoDark : CONFIG.logoLight) + '?t=' + Date.now();
    }
    if (btn) {
      btn.textContent = root.dataset.theme === 'light' ? '深色' : '浅色';
      btn.addEventListener('click', () => {
        root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
        btn.textContent = root.dataset.theme === 'light' ? '深色' : '浅色';
        updateLogo();
      });
    }
    updateLogo();
  }

  /* ---------------- 资源监控 ---------------- */

  const MON_SCALES = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
  const MON_FONTS = [10, 11, 12, 13, 14, 16, 18, 20];
  const MON_HEIGHTS = [56, 72, 88, 104];
  const MON_KEYS = ['cpu', 'gpu', 'vram', 'mem', 'swap'];
  const MON_STYLES = [
    { key: 'area', label: '面积' },
    { key: 'bars', label: '柱状' },
    { key: 'dots', label: '圆点' },
    { key: 'ticker', label: '涨跌' }
  ];
  const MON_COLOR_DEFS = { vram: '#4E9BE8', mem: '#fbbf24', gpu: '#4ade80' };
  const MON_DEFAULTS = {
    scale: 1, fontSize: 12, hidden: [], graphHeight: 72,
    graphStyle: 'area'
  };

  const HIST_MAX = 120;
  const hist = { vram: [], mem: [], gpu: [], cpu: [] };
  let monTimer = null;
  let monPref = Object.assign({}, MON_DEFAULTS, loadMonPref());

  function loadMonPref() {
    let p = {};
    try { p = JSON.parse(localStorage.getItem(CONFIG.prefKey)) || {}; } catch (e) { p = {}; }
    // 齿轮入口已撤掉：这些键在新工程里没有修改途径，留着会让指标被永久隐藏或字号被写死，统一抹掉
    const dead = ['hidden', 'graphHeight', 'graphStyle', 'interval', 'scale', 'fontSize'];
    let dirty = false;
    for (const k of dead) { if (k in p) { delete p[k]; dirty = true; } }
    if (dirty) { try { localStorage.setItem(CONFIG.prefKey, JSON.stringify(p)); } catch (e) {} }
    return p;
  }

  function saveMonPref(patch) {
    const cur = loadMonPref();
    const next = Object.assign(cur, patch);
    try { localStorage.setItem(CONFIG.prefKey, JSON.stringify(next)); } catch (e) {}
    return next;
  }

  function pushHist(s) {
    const vp = s.vram_total > 0 ? s.vram_used / s.vram_total : 0;
    const mp = s.mem_total > 0 ? s.mem_used / s.mem_total : 0;
    hist.vram.push(vp); hist.mem.push(mp);
    hist.gpu.push((s.gpu_util || 0) / 100); hist.cpu.push((s.cpu || 0) / 100);
    for (const k of Object.keys(hist)) {
      if (hist[k].length > HIST_MAX) hist[k].shift();
    }
  }

  function drawGraph() {
    const cv = $('monGraph');
    if (!cv) return;
    const ctx = cv.getContext('2d');
    const W = cv.clientWidth || 300;
    if (cv.width !== W) cv.width = W;
    const H = cv.height;
    ctx.clearRect(0, 0, W, H);

    ctx.strokeStyle = 'rgba(128,128,128,0.14)';
    ctx.lineWidth = 1;
    for (const pct of [0.25, 0.5, 0.75]) {
      const y = Math.round(H - H * pct) + 0.5;
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
    }

    const n = hist.vram.length;
    if (n < 2) return;
    const stepX = W / (HIST_MAX - 1);
    const xAt = (i) => (HIST_MAX - n + i) * stepX;
    const yFor = (v) => H - Math.max(0, Math.min(1, v)) * H;

    const vramCol = MON_COLOR_DEFS.vram;
    const memCol = MON_COLOR_DEFS.mem;
    const gpuCol = MON_COLOR_DEFS.gpu;
    const memS = hist.mem;
    const style = monPref.graphStyle || 'area';

    function strokeSeries(arr, color, width) {
      ctx.beginPath();
      for (let i = 0; i < arr.length; i++) { i ? ctx.lineTo(xAt(i), yFor(arr[i])) : ctx.moveTo(xAt(i), yFor(arr[i])); }
      ctx.strokeStyle = color; ctx.lineWidth = width; ctx.stroke();
    }

    if (style === 'bars') {
      const bw = Math.max(2, stepX * 0.32);
      for (let i = 0; i < n; i++) {
        ctx.fillStyle = hexA(vramCol, 0.55);
        ctx.fillRect(xAt(i) - bw, yFor(hist.vram[i]), bw, H - yFor(hist.vram[i]));
        ctx.fillStyle = hexA(memCol, 0.5);
        ctx.fillRect(xAt(i), yFor(memS[i]), bw, H - yFor(memS[i]));
      }
    } else if (style === 'dots') {
      for (let i = 0; i < n; i++) {
        ctx.fillStyle = vramCol;
        ctx.beginPath(); ctx.arc(xAt(i), yFor(hist.vram[i]), 2, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = memCol;
        ctx.beginPath(); ctx.arc(xAt(i), yFor(memS[i]), 2, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = gpuCol;
        ctx.beginPath(); ctx.arc(xAt(i), yFor(hist.gpu[i]), 1.6, 0, Math.PI * 2); ctx.fill();
      }
    } else if (style === 'ticker') {
      for (let i = 1; i < n; i++) {
        const up = hist.vram[i] >= hist.vram[i - 1];
        ctx.beginPath();
        ctx.moveTo(xAt(i - 1), yFor(hist.vram[i - 1]));
        ctx.lineTo(xAt(i), yFor(hist.vram[i]));
        ctx.strokeStyle = up ? gpuCol : '#f87171';
        ctx.lineWidth = 1.5; ctx.stroke();
      }
      strokeSeries(memS, hexA(memCol, 0.7), 1.25);
    } else {
      ctx.beginPath();
      ctx.moveTo(xAt(0), H);
      for (let i = 0; i < n; i++) ctx.lineTo(xAt(i), yFor(hist.vram[i]));
      ctx.lineTo(xAt(n - 1), H);
      ctx.closePath();
      ctx.fillStyle = hexA(vramCol, 0.22);
      ctx.fill();
      strokeSeries(hist.vram, vramCol, 1.5);

      ctx.beginPath();
      ctx.moveTo(xAt(0), H);
      for (let i = 0; i < n; i++) ctx.lineTo(xAt(i), yFor(memS[i]));
      ctx.lineTo(xAt(n - 1), H);
      ctx.closePath();
      ctx.fillStyle = hexA(memCol, 0.14);
      ctx.fill();
      strokeSeries(memS, memCol, 1.25);

      strokeSeries(hist.gpu, gpuCol, 1.25);

      const lx = xAt(n - 1);
      ctx.fillStyle = vramCol;
      ctx.beginPath(); ctx.arc(lx, yFor(hist.vram[n - 1]), 3, 0, Math.PI * 2); ctx.fill();
    }
  }

  function renderDetail(s) {
    const box = $('monDetail');
    if (!box) return;
    const items = [];
    items.push(`<span class="d-item">本进程 <b>${fmtMB(s.proc_ram || 0)}</b></span>`);
    items.push(`<span class="d-item">页面文件 <b>${fmtMB(s.swap_used || 0)}/${fmtMB(s.swap_total || 0)}</b></span>`);
    if (s.gpu_name && s.gpu_name !== '—') {
      items.push(`<span class="d-item">GPU <b>${escapeHtml(s.gpu_name)}</b></span>`);
    }
    box.innerHTML = items.join('');
  }

  async function refreshStats() {
    try {
      const s = await api(CONFIG.statsPath);
      const set = (id, bar, val) => { const el = $(id), b = $(bar); if (el) el.textContent = val; if (b) b.style.width = val; };
      if ($('monCpu')) $('monCpu').textContent = s.cpu + '%';
      if ($('monCpuBar')) $('monCpuBar').style.width = s.cpu + '%';

      const gpuParts = [s.gpu_temp + '°', s.gpu_power.toFixed(0) + 'W'];
      if ($('monGpu')) $('monGpu').textContent = gpuParts.join(' · ');
      if ($('monGpuBar')) $('monGpuBar').style.width = s.gpu_util + '%';
      if ($('monTempBar')) $('monTempBar').style.width = (s.gpu_temp / 100 * 100) + '%';
      if ($('monPowerBar')) $('monPowerBar').style.width = (s.gpu_power / 400 * 100) + '%';

      const vramPct = s.vram_total > 0 ? (s.vram_used / s.vram_total * 100).toFixed(0) : 0;
      if ($('monVram')) $('monVram').textContent = (s.vram_used / 1024).toFixed(0) + '/' + (s.vram_total / 1024).toFixed(0) + 'GB';
      if ($('monVramBar')) $('monVramBar').style.width = vramPct + '%';

      const memPct = s.mem_total > 0 ? (s.mem_used / s.mem_total * 100).toFixed(0) : 0;
      if ($('monMem')) $('monMem').textContent = (s.mem_used / 1024).toFixed(0) + '/' + (s.mem_total / 1024).toFixed(0) + 'GB';
      if ($('monMemBar')) $('monMemBar').style.width = memPct + '%';

      const swapPct = s.swap_total > 0 ? (s.swap_used / s.swap_total * 100).toFixed(0) : 0;
      if ($('monSwap')) $('monSwap').textContent = fmtMB(s.swap_used || 0) + '/' + fmtMB(s.swap_total || 0);
      if ($('monSwapBar')) $('monSwapBar').style.width = swapPct + '%';

      pushHist(s);
      drawGraph();
      renderDetail(s);

      if ($('monSummary')) {
        $('monSummary').textContent =
          `显存 ${(s.vram_used / 1024).toFixed(1)}/${(s.vram_total / 1024).toFixed(1)}G · ` +
          `内存 ${(s.mem_used / 1024).toFixed(1)}/${(s.mem_total / 1024).toFixed(1)}G · GPU ${s.gpu_util}%`;
      }
    } catch (e) {}
  }

  function startMonTimer(ms) {
    if (monTimer) clearInterval(monTimer);
    monTimer = setInterval(refreshStats, ms);
  }

  function buildOpt(box, value, label, active, onPick) {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'mon-menu-opt' + (active ? ' active' : '');
    el.textContent = label;
    el.addEventListener('click', () => onPick(value));
    box.appendChild(el);
  }

  function applyMonPref() {
    const bar = document.querySelector('.sys-monitor');
    if (bar) {
      bar.style.fontSize = monPref.fontSize + 'px';
      const sc = monPref.scale || 1;
      bar.style.transform = sc === 1 ? '' : 'scale(' + sc + ')';
      bar.style.transformOrigin = 'top left';
    }
    for (const k of MON_KEYS) {
      const el = document.querySelector('.mon-item[data-mon="' + k + '"]');
      if (el) el.style.display = monPref.hidden.includes(k) ? 'none' : '';
    }
    const cv = $('monGraph');
    if (cv) {
      cv.height = monPref.graphHeight;
      cv.style.height = monPref.graphHeight + 'px';
    }
    drawGraph();
  }

  function renderMonMenu() {
    const scaleBox = $('monScaleOpts'), fontBox = $('monFontOpts'), hBox = $('monHeightOpts'), styleBox = $('monStyleOpts');
    if (scaleBox) scaleBox.innerHTML = '';
    if (fontBox) fontBox.innerHTML = '';
    if (hBox) hBox.innerHTML = '';
    if (styleBox) styleBox.innerHTML = '';

    if (scaleBox) for (const v of MON_SCALES) {
      buildOpt(scaleBox, v, Math.round(v * 100) + '%', Math.abs(monPref.scale - v) < 1e-6, (nv) => {
        monPref.scale = nv; saveMonPref({ scale: nv }); applyMonPref(); renderMonMenu();
      });
    }
    if (fontBox) for (const v of MON_FONTS) {
      buildOpt(fontBox, v, v + 'px', monPref.fontSize === v, (nv) => {
        monPref.fontSize = nv; saveMonPref({ fontSize: nv }); applyMonPref(); renderMonMenu();
      });
    }
    if (hBox) for (const v of MON_HEIGHTS) {
      buildOpt(hBox, v, v + 'px', monPref.graphHeight === v, (nv) => {
        monPref.graphHeight = nv; saveMonPref({ graphHeight: nv }); applyMonPref(); renderMonMenu();
      });
    }
    if (styleBox) for (const s of MON_STYLES) {
      buildOpt(styleBox, s.key, s.label, monPref.graphStyle === s.key, (nv) => {
        monPref.graphStyle = nv; saveMonPref({ graphStyle: nv }); applyMonPref(); renderMonMenu();
      });
    }
  }

  function bindMonChecks() {
    document.querySelectorAll('#monSettingsMenu input[data-mon]').forEach((cb) => {
      const key = cb.dataset.mon;
      cb.checked = !monPref.hidden.includes(key);
      cb.addEventListener('change', () => {
        let next = monPref.hidden;
        if (cb.checked) next = next.filter((x) => x !== key);
        else if (!next.includes(key)) next = next.concat(key);
        monPref.hidden = next; saveMonPref({ hidden: next.slice() });
        applyMonPref();
      });
    });
  }

  function initMonitor() {
    const intervalSel = $('monInterval');
    if (intervalSel) {
      intervalSel.value = String(monPref.interval || 500);
      intervalSel.addEventListener('change', () => {
        const ms = parseInt(intervalSel.value, 10);
        saveMonPref({ interval: ms });
        startMonTimer(ms);
      });
    }

    window.addEventListener('resize', drawGraph);

    // 齿轮入口已撤掉：不再绑定按钮与浮层（趋势图 / 显示开关 / 样式 / 缩放字号一并下线）

    applyMonPref();
    renderMonMenu();
    bindMonChecks();

    refreshStats();
    startMonTimer(parseInt(intervalSel ? intervalSel.value : '500', 10));
  }

  function init() {
    bindTheme();
    if ($('monCpu')) initMonitor();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
