/* =============================================================================
   Arca — renderer
   Plain DOM, no framework: the whole UI is one state object and a few renders.
   ========================================================================== */
(() => {
'use strict';

/* ------------------------------------------------------------------ helpers */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const icon = (id, cls = '') => `<svg class="${cls}" aria-hidden="true"><use href="#${id}"/></svg>`;

const UNITS = ['B', 'KB', 'MB', 'GB', 'TB'];
function fmtSize(n) {
  n = Number(n) || 0;
  let i = 0;
  while (n >= 1024 && i < UNITS.length - 1) { n /= 1024; i += 1; }
  return `${i === 0 ? Math.round(n) : n.toFixed(n >= 100 ? 0 : 1)} ${UNITS[i]}`;
}
const fmtSpeed = (n) => (n > 1 ? `${fmtSize(n)}/s` : '');
function fmtEta(s) {
  if (s === 0) return '即将完成';
  if (!s || s < 0) return '';
  if (s < 60) return `剩余 ${Math.max(1, Math.round(s))} 秒`;
  if (s < 3600) return `剩余 ${Math.round(s / 60)} 分`;
  return `剩余 ${(s / 3600).toFixed(1)} 小时`;
}
const fmtDate = (ts) => {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, '0')} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
};
const baseName = (p) => (p || '').replace(/\/+$/, '').split('/').pop() || p;
const dirName = (p) => {
  const t = (p || '').replace(/\/+$/, '');
  const i = t.lastIndexOf('/');
  return i <= 0 ? '/' : t.slice(0, i);
};
const HOME = '/Users';
let homeDir = '';
function shortPath(p) {
  if (!p) return '';
  if (homeDir && p.startsWith(homeDir)) return '~' + p.slice(homeDir.length);
  return p;
}
const join = (a, b) => (a.replace(/\/+$/, '') + '/' + b.replace(/^\/+/, ''));

/** Shorten from the middle so both the anchor and the file name stay readable. */
function midEllipsis(text, max = 46) {
  const t = String(text || '');
  if (t.length <= max) return t;
  const head = Math.max(6, Math.ceil((max - 1) / 3));
  const tail = max - 1 - head;
  return t.slice(0, head) + '…' + t.slice(-tail);
}

function debounce(fn, ms) {
  let t = 0;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

/* -------------------------------------------------------------------- boot */
const BOOT = window.__ARCA_BOOT || {};
const TOKEN = BOOT.token || new URLSearchParams(location.search).get('t') || '';
const NATIVE = !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.arca);

const pending = new Map();
let seq = 0;
window.__arcaReply = (id, result) => {
  const resolve = pending.get(String(id));
  if (resolve) { pending.delete(String(id)); resolve(result || {}); }
};
function native(method, params = {}) {
  if (!NATIVE) return Promise.resolve(null);
  const id = 'r' + (++seq);
  return new Promise((resolve) => {
    pending.set(id, resolve);
    window.webkit.messageHandlers.arca.postMessage(JSON.stringify({ id, method, params }));
    setTimeout(() => { if (pending.has(id)) { pending.delete(id); resolve(null); } }, 180000);
  });
}
async function pick(kind, extra = {}) {
  const res = await native('pick', Object.assign({ kind }, extra));
  return (res && res.paths) || [];
}

/* --------------------------------------------------------------------- api */
async function api(path, body, options = {}) {
  const res = await fetch('/api' + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'X-Arca-Token': TOKEN, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: options.signal,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* ignore */ }
  if (!res.ok || !data || data.ok === false) {
    const err = new Error((data && data.error) || `请求失败 (${res.status})`);
    // Callers that need a decision (e.g. "folder already exists") read the
    // payload instead of parsing the message.
    err.data = data || {};
    throw err;
  }
  return data;
}

/* ------------------------------------------------------------------- toast */
function toast(message, kind = 'info', iconId = null, taskId = null) {
  const box = $('#toasts');
  const existing = [...box.children].find((item) => item.dataset.message === message && item.dataset.kind === kind
    && (item.dataset.taskId ?? null) === taskId && !item.classList.contains('out'));
  if (existing) {
    const count = Number(existing.dataset.count || 1) + 1;
    existing.dataset.count = String(count);
    const label = existing.querySelector('.toast-text');
    if (label) label.textContent = `${message} ×${count}`;
    return;
  }
  while (box.children.length >= 3) [...box.children].find((item) => !item.contains(document.activeElement)).remove();
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.dataset.message = message;
  el.dataset.kind = kind;
  el.dataset.count = '1';
  const ic = iconId || (kind === 'ok' ? 'i-check-circle' : kind === 'err' ? 'i-alert' : 'i-info');
  el.innerHTML = `${icon(ic, 'ic')}<span class="toast-text">${esc(message)}</span>${kind === 'err' ? '<button class="toast-close" aria-label="关闭">×</button>' : ''}`;
  if (taskId !== null) {
    el.dataset.taskId = taskId;
    const button = document.createElement('button');
    button.className = 'toast-task';
    button.textContent = '查看任务';
    button.addEventListener('click', () => {
      if ($('.sheet-back')) return;
      el.remove();
      openSubmittedTask(taskId);
    });
    el.insertBefore(button, el.querySelector('.toast-close'));
  }
  // 容器是 polite；错误再叠加 assertive，让读屏立即播报而不排队。
  if (kind === 'err') el.setAttribute('role', 'alert');
  box.appendChild(el);
  if (kind === 'err') el.querySelector('.toast-close').addEventListener('click', () => el.remove());
  function expire() {
    if (!el.isConnected) return;
    if (el.matches(':focus-within, :hover')) { setTimeout(expire, 1000); return; }
    el.classList.add('out');
    setTimeout(() => el.remove(), 260);
  }
  setTimeout(expire, taskId !== null ? 6000 : Math.min(6000, 2600 + message.length * 35));
}

/* ------------------------------------------------------------------- state */
const state = {
  meta: null,
  settings: {},
  jobs: [],
  history: [],
  view: 'compress',
  c: {
    items: [], format: '7z', level: 3, method: 'auto',
    splitId: 'none', splitBytes: 0, splitCustom: '',
    pw: '', encryptNames: true, excludeMeta: true, solid: true,
    par2: false, par2Pct: 5, par2Single: false,
    dest: '', name: '', touchedName: false, nameRev: 0,
    destTouched: false, destRev: 0, draftVersion: 0, preflightSeq: 0,
    target: '', exists: false, busy: false,
  },
  x: { path: '', info: null, pw: '', remember: false, dest: '', autoFolder: true,
       overwrite: 'rename', loading: false, error: '', expanded: false,
       // 意图层：唯一真相来源。旧字段 sel / selAll / selTouched 已被取代。
       clearedAll: false, roots: new Set(), exceptions: new Set(),
       intentRev: 0, opSeq: 0,
       // 逻辑数据层：loaded 可超过 800 条，与渲染行数分离（冻结稿 §2.2）
       loaded: new Map(), complete: false, childIndex: new Map(), rootList: [],
       dirCount: 0, maxDepth: 0,
       selSupported: false, busy: false, busyMsg: '',
       // 完整目录请求生命周期：代次用来丢弃取消／切换归档后的迟到结果。
       archiveSeq: 0, entriesReq: 0, entriesLoading: false, entriesError: '',
       entriesController: null, entriesPromise: null,
       directoryMode: 'browse', directoryQuery: '', showPacked: false,
       directoryRev: 0, viewEntries: [], viewIndex: new Map(), viewKey: '',
       windowKey: '', scrollRaf: 0 },
  jobStatus: {},
  pollTimer: 0,
  update: null,        // last engine-update check
  updateTimer: 0,
  componentInstall: {},  // id -> installer snapshot while a component updates
  integration: null,     // Finder services + default handler (read on demand)
};

const VIEW_META = {
  compress: { title: '压缩', sub: '把文件收进一个整洁的归档里' },
  extract: { title: '解压', sub: '预览并取出归档里的内容' },
  queue: { title: '任务', sub: '进度、速度与历史' },
};

/* -------------------------------------------------------------------- theme */
function systemDark() {
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}
function applyTheme(mode) {
  const dark = mode === 'dark' || (mode !== 'light' && systemDark());
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  $('#btn-theme').innerHTML = icon(dark ? 'i-sun' : 'i-moon');
  $('#btn-theme').title = dark ? '切换到浅色' : '切换到深色';
  $('#btn-theme').setAttribute('aria-pressed', String(dark));
  native('appearance', { mode: dark ? 'dark' : 'light' });
  // A theme swap can nudge font metrics, so re-measure any open segmented
  // control instead of leaving its pill on stale coordinates.
  syncAllSegs();
}

/** Flip the appearance and keep state in sync immediately — persisting is a
 *  round trip, and anything reading state.settings before it lands (opening
 *  the settings sheet right after a toggle) would otherwise see the old value
 *  and show the wrong option as selected. */
function setAppearance(mode) {
  state.settings.appearance = mode;
  applyTheme(mode);
  patchSettings({ appearance: mode });
}

/* ---------------------------------------------------------------- segmented */
function buildSeg(container, items, activeId, onPick, onUnavailable) {
  // Re-rendering must not rebuild. A fresh pill is a *new* element starting at
  // translateX(0), so syncSeg then animates it from the first option to the
  // real one -- a full-width slide every time an unrelated toggle re-renders
  // the row. Rebuilding also destroyed focus, which killed keyboard arrow
  // navigation after a single step.
  const sig = items.map((it) => [it.id, it.label, it.tag || '',
                                 it.disabled ? 1 : 0, it.ariaDisabled ? 1 : 0,
                                 it.title || ''].join('\u001f')).join('\u001e');
  const reuse = container.dataset.sig === sig && !!container.querySelector('button[data-id]');
  if (!reuse) {
    container.innerHTML = '<div class="seg-pill"></div>' + items.map((it) => `
      <button role="radio" data-id="${esc(it.id)}" aria-checked="false"
        ${it.disabled ? 'disabled' : ''} ${it.ariaDisabled ? 'aria-disabled="true"' : ''}
        title="${esc(it.title || '')}">
        ${esc(it.label)}${it.tag ? `<span class="ext">${esc(it.tag)}</span>` : ''}
      </button>`).join('');
    container.dataset.sig = sig;
  }

  // Selection is reflected here, not by the caller: a caller that only patches
  // its state in place (the settings sheet does) would otherwise leave the pill
  // parked on the old option and the control would look dead.
  const select = (btn, fire) => {
    $$('button[data-id]', container).forEach((b) => {
      b.setAttribute('aria-checked', String(b === btn));
    });
    syncSeg(container);
    if (fire) onPick(btn.dataset.id);
  };

  container.onclick = (e) => {
    const btn = e.target.closest('button[data-id]');
    if (!btn || btn.disabled) return;
    // A capability that only lacks setup is not "disabled": clicking it must
    // lead somewhere (the setting that unlocks it) instead of doing nothing.
    if (btn.getAttribute('aria-disabled') === 'true') {
      if (onUnavailable) onUnavailable(btn.dataset.id);
      return;
    }
    if (btn.getAttribute('aria-checked') === 'true') return;
    select(btn, true);
  };
  container.onkeydown = (e) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (step === undefined && e.key !== 'Home' && e.key !== 'End') return;
    const opts = $$('button[data-id]', container)
      .filter((b) => !b.disabled && b.getAttribute('aria-disabled') !== 'true');
    if (!opts.length) return;
    e.preventDefault();
    const at = opts.findIndex((b) => b.getAttribute('aria-checked') === 'true');
    let next;
    if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = opts.length - 1;
    else next = Math.min(opts.length - 1, Math.max(0, (at < 0 ? 0 : at) + step));
    opts[next].focus();
    if (next !== at) select(opts[next], true);
  };

  // Selection is state, not DOM history: reflect it before measuring, even
  // when the buttons were reused and their attributes still say otherwise.
  const opts = $$('button[data-id]', container);
  const wanted = opts.find((b) => b.dataset.id === activeId);
  opts.forEach((b) => {
    b.setAttribute('aria-checked', String(b === wanted));
    // radiogroup 的 roving tabindex：只有选中项在 Tab 序里。
    b.tabIndex = b === wanted || (!wanted && !b.disabled) ? 0 : -1;
  });
  let active = wanted;
  if (!active) {
    // Nothing selected (stale or unknown value)? Fall back to the first usable
    // option so the pill always has somewhere to sit.
    active = container.querySelector('button[data-id]:not([disabled]):not([aria-disabled="true"])');
    if (active) active.setAttribute('aria-checked', 'true');
  }
  // A rebuilt pill has to appear parked, not slide in from the left edge.
  syncSeg(container, { instant: !reuse });
}

function syncSeg(container, opts) {
  const pill = container.querySelector('.seg-pill');
  const active = container.querySelector('button[aria-checked="true"]');
  if (!pill || !active) return;
  // offsetLeft/offsetWidth are layout units, so an ancestor's entrance
  // transform (the sheet scales in from 0.985) can't shrink the measurement —
  // getBoundingClientRect() here left the pill permanently a hair too small.
  const padL = parseFloat(getComputedStyle(container).paddingLeft) || 0;
  const place = () => {
    pill.style.left = `${padL}px`;
    pill.style.width = `${active.offsetWidth}px`;
    pill.style.transform = `translateX(${active.offsetLeft - padL}px)`;
  };
  if (opts && opts.instant) {
    // Paint the destination with transitions off, then restore them: the pill
    // is parked, and a later real selection still slides.
    pill.classList.add('no-anim');
    place();
    void pill.offsetWidth;
    pill.classList.remove('no-anim');
    return;
  }
  place();
}

function syncAllSegs() {
  $$('.seg').forEach((seg) => { if (seg.querySelector('.seg-pill')) syncSeg(seg, { instant: true }); });
}

/* --------------------------------------------------------------- formatting */
const LEVEL_NAMES = ['仅存储', '快速', '较快', '标准', '较高', '极限'];
const LEVEL_HINTS = ['不压缩，只打包', '最快速度', '偏向速度', '速度与体积平衡', '体积更小', '最省空间'];

function pwStrength(pw) {
  if (!pw) return 0;
  let score = 0;
  if (pw.length >= 6) score += 1;
  if (pw.length >= 10) score += 1;
  if (pw.length >= 14) score += 1;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) score += 1;
  if (/\d/.test(pw)) score += 1;
  if (/[^A-Za-z0-9]/.test(pw)) score += 1;
  return Math.min(4, Math.max(1, Math.round(score * 4 / 6)));
}
const STRENGTH_TEXT = ['', '偏弱', '一般', '较强', '很强'];

function refreshCompressPasswordHint() {
  const { pw, format } = state.c;
  const s = pwStrength(pw);
  $('#c-pw-strength').dataset.s = String(s);
  $('#c-pw-text').textContent = format === 'zip' && /[^\x00-\x7f]/.test(pw)
    ? 'ZIP 格式暂不支持含中文等非 ASCII 字符的密码，请改用 7z 格式（同时会加密文件名，更安全）'
    : (pw ? STRENGTH_TEXT[s] : '');
}

function genPassword(len = 16) {
  const alphabet = 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*-_=+';
  const buf = new Uint32Array(len);
  crypto.getRandomValues(buf);
  return Array.from(buf, (v) => alphabet[v % alphabet.length]).join('');
}

/* =============================================================== compress UI */
const cEls = {};

function cTotalSize() {
  if (!state.c.items.length) return 0;
  if (state.c.items.some((i) => i.isDir)) return 0;
  return state.c.items.reduce((s, i) => s + (i.size || 0), 0);
}

function cFormatExt() {
  const fmt = (state.meta?.formats || []).find((f) => f.id === state.c.format);
  return fmt ? fmt.ext : '.7z';
}

function renderCompress() {
  const c = state.c;
  const has = c.items.length > 0;
  $('#drop-c').classList.toggle('hidden', has);
  $('#c-files').classList.toggle('hidden', !has);

  if (has) {
    const total = cTotalSize();
    const dirs = c.items.filter((i) => i.isDir).length;
    const files = c.items.length - dirs;
    // 项数、文件数、文件夹数、总大小一并给出（§5.1），大小未知时落"—"。
    $('#c-meta').textContent = `${c.items.length} 项 · ${files} 个文件 · ${dirs} 个文件夹`
      + (total ? ` · ${fmtSize(total)}` : c.items.every((i) => !i.isDir) ? '' : ' · 大小待扫描');
    $('#c-list').innerHTML = c.items.map((it, idx) => `
      <div class="file-row" data-idx="${idx}" tabindex="0" style="animation-delay:${Math.min(idx, 6) * 18}ms">
        <div class="file-ico ${it.isDir ? 'folder' : ''}">${icon(it.isDir ? 'i-folder' : 'i-file')}</div>
        <div class="file-main">
          <b title="${esc(it.name)}">${esc(midEllipsis(it.name, 52))}</b>
          <small>${esc(midEllipsis(shortPath(it.dir), 44))}</small>
        </div>
        <span class="file-size">${it.isDir ? '文件夹' : fmtSize(it.size)}</span>
        <button class="file-x" data-remove="${idx}" title="从列表移除"
                aria-label="从列表移除 ${esc(it.name)}，不删除磁盘文件">${icon('i-x')}</button>
      </div>`).join('');
  } else {
    // Leaving the old rows behind made the list reachable to anything still
    // querying the DOM after "clear" — visible state said empty, the tree didn't.
    $('#c-list').innerHTML = '';
  }

  // format segmented
  const formats = (state.meta?.formats || []).map((f) => {
    const unavailable = !f.create;
    const needsSetup = unavailable && f.id === 'rar';
    return {
      id: f.id, label: f.label,
      // "需配置" is honest: this option becomes available by pointing at
      // WinRAR, so it stays focusable and clicking it leads to that setting.
      tag: unavailable ? (needsSetup ? '需配置' : '只读') : '',
      disabled: unavailable && !needsSetup,
      ariaDisabled: needsSetup,
      title: f.create ? f.hint
        : needsSetup
          ? '创建 RAR 需要 WinRAR 命令行（5.0 及以上）。点按前往设置指定。'
          : '该格式在当前环境中不可用',
    };
  });
  if (formats.length) buildSeg($('#c-format'), formats, c.format, (id) => {
    c.format = id;
    c.method = 'auto';
    renderCompress();
    refreshTarget();
  }, (id) => {
    // RAR only lacks a path to WinRAR: take the user straight to that row.
    if (id === 'rar') openSettings('#set-rar');
  });

  const fmt = (state.meta?.formats || []).find((f) => f.id === c.format);
  $('#c-format-hint').textContent = fmt ? fmt.hint : '';
  // RAR's own sentence can never reach the hint slot via selection -- the
  // option cannot be selected -- so surface it while the tab is hovered or
  // focused. Assigned as properties so a re-render reuses one listener.
  const rarBtn = $('#c-format').querySelector('button[aria-disabled="true"]');
  if (rarBtn) {
    const rarFmt = (state.meta?.formats || []).find((f) => f.id === 'rar');
    const rarHint = (rarFmt && rarFmt.hint) || '';
    const show = () => { if (rarHint) $('#c-format-hint').textContent = rarHint; };
    const hide = () => { $('#c-format-hint').textContent = fmt ? fmt.hint : ''; };
    rarBtn.onmouseenter = show;
    rarBtn.onmouseleave = hide;
    rarBtn.onfocus = show;
    rarBtn.onblur = hide;
  }
  // Formats differ in what they can actually do (zstd is a stream: no password,
  // no volumes), so rows are hidden rather than shown-and-ignored.
  const canEncrypt = !fmt || fmt.encrypt !== false;
  const canSplit = !fmt || fmt.split !== false;
  const canMethod = !fmt || fmt.method !== false;
  const canSolid = (!fmt || fmt.solid !== false) && c.format === '7z';
  $('#c-pw-row').classList.toggle('hidden', !canEncrypt);
  $('#c-split-row').classList.toggle('hidden', !canSplit);
  $('#c-method-row').classList.toggle('hidden', !canMethod);
  $('#c-solid-row').classList.toggle('hidden', !canSolid);
  // Filename encryption only exists where it can actually work, and only
  // matters once a password is set — so reveal the row progressively.
  const namesRow = $('#c-names-row');
  const showNames = canEncrypt && c.format !== 'zip' && c.pw.length > 0;
  namesRow.classList.toggle('hidden', !showNames);

  // level
  $('#c-level').value = String(c.level);
  $('#c-level-name').textContent = LEVEL_NAMES[c.level];
  $('#c-level-hint').textContent = LEVEL_HINTS[c.level];

  // split
  const presets = state.meta?.splitPresets || [];
  if (!$('#c-split').options.length) {
    $('#c-split').innerHTML = presets.map((p) => `<option value="${p.id}">${esc(p.label)}</option>`).join('');
  }
  $('#c-split').value = c.splitId;
  $('#c-split-custom').classList.toggle('hidden', c.splitId !== 'custom');
  const total = cTotalSize();
  const bytes = c.splitId === 'custom'
    ? parseSizeInput(c.splitCustom)
    : (presets.find((p) => p.id === c.splitId)?.bytes || 0);
  c.splitBytes = bytes;
  let hint = '';
  if (c.splitId === 'custom' && !bytes && c.splitCustom) hint = '格式示例：120m、1.5g';
  else if (bytes > 0 && total) hint = `约 ${Math.ceil(total / bytes)} 个分卷`;
  else if (bytes > 0) hint = '分卷大小 ' + fmtSize(bytes);
  $('#c-split-hint').textContent = hint;

  // password
  refreshCompressPasswordHint();
  $('#c-names').setAttribute('aria-checked', String(c.encryptNames));
  $('#c-names-hint').textContent = '';

  // advanced
  $('#c-exclude').setAttribute('aria-checked', String(c.excludeMeta));
  $('#c-solid').setAttribute('aria-checked', String(c.solid));
  $('#c-solid').disabled = c.format !== '7z';
  const methods = state.meta?.methods || [];
  if (!$('#c-method').options.length) {
    $('#c-method').innerHTML = methods.map((m) => `<option value="${esc(m.id)}">${esc(m.label)}</option>`).join('');
  }
  $('#c-method').disabled = c.format === 'zip';
  $('#c-method').value = c.method;

  // recovery records: only offered when the par2 binary is actually present
  const par2 = state.meta?.par2 || {};
  const par2Row = $('#c-par2-row');
  if (par2Row) {
    par2Row.classList.toggle('hidden', !par2.available);
    if (par2.available) {
      const pctSel = $('#c-par2-pct');
      if (!pctSel.options.length) {
        pctSel.innerHTML = (par2.percents || [3, 5, 10, 15])
          .map((p) => `<option value="${p}">${p}%</option>`).join('');
      }
      pctSel.value = String(c.par2Pct);
      pctSel.classList.toggle('hidden', !c.par2);
      $('#c-par2').setAttribute('aria-checked', String(c.par2));
      const singleRow = $('#c-par2-single-row');
      if (singleRow) singleRow.classList.toggle('hidden', !c.par2);
      if (!c.par2) {
        const note = $('#c-par2-single-note');
        if (note) note.classList.add('hidden');
        const help = $('#c-par2-single-help');
        if (help) help.setAttribute('aria-expanded', 'false');
      }
      const singleBtn = $('#c-par2-single');
      if (singleBtn) singleBtn.setAttribute('aria-checked', String(!!c.par2Single));
      const bytes = cTotalSize();
      $('#c-par2-hint').textContent = par2HintText(bytes);
    }
  }

  if (!has) {
    c.target = '';
    c.exists = false;
    $('#c-outpath').textContent = '—';
  }

  // name & dest: automatic values always follow the current inputs; a manual
  // name / explicit destination lives only for this draft.
  if (!c.destTouched) c.dest = defaultDestForItems(c.items);
  if (!c.touchedName) c.name = defaultArchiveName();
  $('#c-name').value = c.name || '';
  $('#c-dest-text').textContent = c.dest ? midEllipsis(shortPath(c.dest), 34) : '与源文件相同';
  $('#c-start').disabled = !has || c.busy;
  $('#c-outhint').textContent = c.busy ? '正在创建…'
    : !has ? '选择文件后即可开始'
      : buildOutHint();
}

/** Status line under the PAR2 row. It reports the current state and nothing
 * else -- the single-volume explanation lives behind #c-par2-single-help. */
function par2HintText(bytes) {
  const c = state.c;
  if (!c.par2) return '压缩后追加冗余数据，占用额外空间';
  return bytes
    ? `约 ${fmtSize(Math.round(bytes * c.par2Pct / 100))} 冗余 + 元数据${c.par2Single ? ' · 单卷' : ''}`
    : `冗余 ${c.par2Pct}%${c.par2Single ? ' · 单卷' : ''}`;
}

function buildOutHint() {
  const c = state.c;
  const fmt = (state.meta?.formats || []).find((f) => f.id === c.format);
  const bits = [fmt ? fmt.label : c.format.toUpperCase()];
  bits.push(LEVEL_NAMES[c.level]);
  if (c.pw && (!fmt || fmt.encrypt !== false)) {
    bits.push(c.format === 'zip' ? 'AES-256 加密' : '加密' + (c.encryptNames ? ' + 隐藏文件名' : ''));
  }
  if (c.splitBytes > 0 && (!fmt || fmt.split !== false)) bits.push('分卷 ' + fmtSize(c.splitBytes));
  if (c.par2) bits.push(`恢复记录 ${c.par2Pct}%${c.par2Single ? ' · 单卷' : ''}`);
  if (c.exists) bits.push('同名文件将被自动改名');
  return bits.join(' · ');
}

function defaultArchiveName() {
  const first = state.c.items[0];
  if (!first) return '';
  if (state.c.items.length > 1) return '归档';
  let n = first.name;
  if (!first.isDir) n = n.replace(/\.[^.]+$/, '');
  return n;
}

function defaultDestForItems(items) {
  if (!items || !items.length) return '';
  const dirs = new Set(items.map((i) => i.dir));
  return dirs.size === 1 ? items[0].dir : '';
}

/** Draft-only fields never leak into the next task.  Format/level/password
 *  are user preferences and survive; inputs, names, destinations do not. */
function resetCompressDraft() {
  const c = state.c;
  c.items = [];
  c.name = '';
  c.touchedName = false;
  // nameRev / destRev are page-lifetime monotonic stamps.  Resetting them to
  // zero made an older submit snapshot compare equal to a brand-new draft's
  // manual edits (ABA), so the old response could overwrite the new name/dest.
  c.dest = '';
  c.destTouched = false;
  c.target = '';
  c.exists = false;
  c.draftVersion += 1;
  const input = $('#c-name');
  if (input) input.value = '';
}

function bumpDraft() {
  state.c.draftVersion += 1;
}

/** Recompute the automatic fields that are not user-owned. */
function syncAutoDraftFields() {
  const c = state.c;
  if (!c.destTouched) c.dest = defaultDestForItems(c.items);
  if (!c.touchedName) {
    c.name = defaultArchiveName();
    const input = $('#c-name');
    if (input) input.value = c.name;
  }
}

/** Called after /api/compress accepted the request.
 *
 *  Normal case: the submitted draft is gone, so returning to the compress page
 *  cannot show the old inputs as "待压缩".  If the user edited the draft while
 *  the request was in flight, only the submitted inputs are removed; edits
 *  made in the meantime (new inputs, a new manual name, a newly picked
 *  destination) are preserved. */
function settleSubmittedDraft(snapshot) {
  const c = state.c;
  if (c.draftVersion === snapshot.version) {
    resetCompressDraft();
    return;
  }
  const submitted = new Set(snapshot.paths);
  c.items = c.items.filter((it) => !submitted.has(it.path));
  if (c.nameRev === snapshot.nameRev) {
    c.touchedName = false;
    c.name = defaultArchiveName();
  }
  if (c.destRev === snapshot.destRev) {
    c.destTouched = false;
    c.dest = defaultDestForItems(c.items);
  }
  c.target = '';
  c.exists = false;
  c.draftVersion += 1;
}

function parseSizeInput(text) {
  const m = String(text || '').trim().toLowerCase().match(/^([\d.]+)\s*([kmgt]?)b?$/);
  if (!m) return 0;
  const mult = { '': 1, k: 1024, m: 1024 ** 2, g: 1024 ** 3, t: 1024 ** 4 }[m[2]];
  return Math.round(parseFloat(m[1]) * mult);
}

function preflightKey() {
  const c = state.c;
  if (!c.items.length) return '';
  return JSON.stringify([
    c.dest || dirName(c.items[0].path),
    $('#c-name').value || defaultArchiveName(),
    c.format,
  ]);
}

const refreshTarget = debounce(async () => {
  const c = state.c;
  if (!c.items.length) {
    // Invalidate in-flight preflights and clear the previous draft's path state.
    c.preflightSeq += 1;
    c.target = '';
    c.exists = false;
    $('#c-outpath').textContent = '—';
    return;
  }
  const seq = ++c.preflightSeq;
  const key = preflightKey();
  const dest = c.dest || dirName(c.items[0].path);
  const name = ($('#c-name').value || defaultArchiveName());
  const format = c.format;
  const current = () => seq === c.preflightSeq && key === preflightKey();
  try {
    const r = await api('/preflight', { destDir: dest, name, format });
    if (!current()) return;   // a newer draft / newer request owns the display
    c.target = r.target;
    c.exists = r.exists;
    $('#c-outpath').textContent = midEllipsis(shortPath(r.target), 56);
    $('#c-outhint').textContent = buildOutHint();
  } catch (err) {
    if (!current()) return;   // stale errors must not overwrite the new draft
    c.target = '';
    $('#c-outpath').textContent = midEllipsis(
      shortPath(join(dest, name + cFormatExt())), 56);
  }
}, 220);

/* ---------------------------------------------------------------- extract UI */
function overHintText(mode) {
  if (mode === 'overwrite') return '目标目录内的同名旧文件会被替换，无法撤销';
  if (mode === 'skip') return '保留旧文件，对应的新文件不写入';
  return '保留旧文件，新解出的文件自动换名写入';
}

function normEntry(path) {
  return String(path ?? '').replace(/\/+$/, '');
}

/** Partial extraction is per-entry. zstd is a single byte stream (a bare .zst
 *  has exactly one output; a .tar.zst cannot seek), and the backend caps the
 *  UI list at 800 rows -- in either case a selection cannot faithfully
 *  represent "all", so the capability is explicitly disabled instead of
 *  silently degrading to a whole-archive extract. */
function partialSupported(info) {
  if (!info) return false;
  const type = String(info.type || '').toLowerCase();
  if (type === 'zst' || type === 'tar.zst' || info.single) return false;
  // T5：/api/entries 已就位，后端 800 条上限不再关闭能力 —— 需要完整层级时由
  // 可恢复预检按需物化一次；超上限（L>5 或 目录数×条目数）时拒绝该操作并提示，
  // 而不是静默退化成整包解压。
  return (info.entries || []).length > 0 || state.x.complete;
}

/* ============================ 意图层（冻结稿 §1.1） ============================
   三个字段是唯一真相来源，INV-R / split / 全局复位全部只操作它们。
   谓词只读意图层，不遍历 map —— 这正是消除 O(目录数 × map) 的关键。 */

function coveredByRoot(c, n) {
  for (const r of c.roots) if (n === r || n.startsWith(r + '/')) return true;
  return false;
}
function coveredByExclusion(c, n) {
  for (const e of c.exceptions) if (n === e || n.startsWith(e + '/')) return true;
  return false;
}
/** 节点是否被选中：清空态下需被 root 覆盖；排除优先于包含。 */
function isSelectedIn(c, n) {
  return (c.clearedAll ? coveredByRoot(c, n) : true) && !coveredByExclusion(c, n);
}
function exceptionWithinIn(c, d) {
  for (const e of c.exceptions) if (e.startsWith(d + '/')) return true;
  return false;
}
function hasSelectedWithinIn(c, d) {
  if (isSelectedIn(c, d)) return true;
  for (const r of c.roots) if (r.startsWith(d + '/')) return true;
  return false;
}
/** 该目录能否作为整棵子树的名字下发。 */
function canEmitWholeIn(c, d) {
  return isSelectedIn(c, d) && !exceptionWithinIn(c, d);
}

function cloneIntent(c) {
  return { clearedAll: c.clearedAll, roots: new Set(c.roots), exceptions: new Set(c.exceptions) };
}
/** 排除根只保留最上层。 */
function normalizeExceptions(c) {
  const out = new Set();
  for (const e of [...c.exceptions].sort((a, b) => a.length - b.length)) {
    let covered = false;
    for (const o of out) if (e.startsWith(o + '/')) { covered = true; break; }
    if (!covered) out.add(e);
  }
  c.exceptions = out;
}
/** root 丢弃被祖先 root 覆盖者。 */
function normalizeRoots(c) {
  const out = new Set();
  for (const r of [...c.roots].sort((a, b) => a.length - b.length)) {
    let covered = false;
    for (const o of out) if (r.startsWith(o + '/')) { covered = true; break; }
    if (!covered) out.add(r);
  }
  c.roots = out;
}
/** INV-R：不存在 root 严格位于某个 exclusion 之下。 */
function enforceInvR(c) {
  for (const r of [...c.roots]) {
    if (!c.exceptions.has(r) && coveredByExclusion(c, r)) c.roots.delete(r);
  }
}
/** 覆盖 n 的排除根（归一化后至多一个），没有则 null。 */
function coveringExclusion(c, n) {
  let best = null;
  for (const e of c.exceptions) {
    if (n === e || n.startsWith(e + '/')) {
      if (best === null || e.length < best.length) best = e;
    }
  }
  return best;
}

/* 冻结稿 §2.1 上限表（p95 口径，已向下取整到 10 万） */
const DEPTH_CAP = { 1: 20000000, 2: 13200000, 3: 11500000, 4: 10300000, 5: 9800000 };
/* 冻结稿 §2.2：L>5 拒绝该操作，不得套用未经验证的 L=5 系数 */
const MAX_SUPPORTED_DEPTH = 5;

/* 目录表：逻辑条目与 DOM 行分离，完整展开后只保留一屏窗口。 */
const ENTRY_ROW_HEIGHT = 32;
const MAX_DIRECTORY_ROWS = 80;
const DIRECTORY_OVERSCAN = 8;
const STICKY_HEADER_HEIGHT = 30;

/* ------------------------------ 逻辑数据层 ------------------------------ */
function isDirPath(p) {
  const e = state.x.loaded.get(p);
  if (e) return !!e.isDir;
  return state.x.childIndex.has(p);          // 隐式目录（ZIP 无显式目录条目）
}
function directChildrenOf(d) {
  return state.x.childIndex.get(d) || null;  // null = 该层未知
}
function rootChildren() {
  return state.x.rootList;
}
/** 冻结稿 §2.2：每次完整列表返回后用当时实际值检查上限。 */
function capCheck() {
  const x = state.x;
  const L = x.maxDepth;
  if (L > MAX_SUPPORTED_DEPTH) return { ok: false, reason: 'L>5' };
  if (x.dirCount === 0) return { ok: true };
  const cap = DEPTH_CAP[L] || DEPTH_CAP[5];
  const product = x.dirCount * x.loaded.size;
  if (product > cap) return { ok: false, reason: 'product', product, cap, dirs: x.dirCount, size: x.loaded.size, L };
  return { ok: true };
}

function ingestEntries(entries, full) {
  const x = state.x;
  const loaded = new Map();
  const childIndex = new Map();
  const rootList = [];
  const dirs = new Set();
  for (const e of entries) {
    const p = normEntry(e.path);
    loaded.set(p, e);
    if (e.isDir) dirs.add(p);
    const i = p.lastIndexOf('/');
    if (i < 0) rootList.push(p);
    else {
      const parent = p.slice(0, i);
      if (!childIndex.has(parent)) childIndex.set(parent, []);
      childIndex.get(parent).push(p);
      dirs.add(parent);
    }
  }
  let maxDepth = 0;
  for (const p of loaded.keys()) {
    const d = p.split('/').length - 1;
    if (d > maxDepth) maxDepth = d;
  }
  x.loaded = loaded;
  x.childIndex = childIndex;
  x.rootList = rootList;
  x.dirCount = dirs.size;
  x.maxDepth = maxDepth;
  x.complete = !!full;
}

/* ------------------------------ 模拟与预检 ------------------------------ */
function splitIn(c, e, n) {
  const kids = directChildrenOf(e);
  if (!kids) throw new Error('内部不变式违例：split 需要完整子层 ' + e);
  const pathChild = kids.find((k) => n === k || n.startsWith(k + '/'));
  if (!pathChild) throw new Error('内部不变式违例：split 找不到 pathChild ' + n);
  c.exceptions.delete(e);
  for (const k of kids) if (k !== pathChild) c.exceptions.add(k);
  normalizeExceptions(c);
  if (pathChild === n) {
    // roots 记录「用户显式勾选的节点」，与 clearedAll 无关：
    // 非清空态下 n 虽已默认选中，但显式勾选事实必须留痕（计划 A 组第 4/7 行）。
    if (!coveredByRoot(c, n)) c.roots.add(n);
    normalizeRoots(c);
    enforceInvR(c);
    return c;
  }
  return splitIn(c, pathChild, n);
}

/**
 * 符号化判断 split 链上是否还有未知层级。
 * 不调用 splitIn —— 缺子层时它会抛不变式违例，而预检必须先有机会加载。
 */
function splitLevelMissing(c, e, n) {
  let cur = e;
  for (let guard = 0; guard < 32; guard += 1) {
    const kids = directChildrenOf(cur);
    if (!kids) return true;
    const pathChild = kids.find((k) => n === k || n.startsWith(k + '/'));
    if (!pathChild) return false;
    if (pathChild === n) return false;
    cur = pathChild;
  }
  return false;
}

/**
 * 符号化判断本次操作是否有任何需要的层级尚未就绪。
 * **必须先于 simulate 调用** —— simulate 会在缺子层时经 splitIn 抛错，
 * 直接调用会让可恢复预检状态机失去加载的机会（冻结稿 §1.3 第 2 步）。
 */
function needsAnyLevel(op, c) {
  if (payloadCase(c) === 'C' && !state.x.complete) return true;
  if (op.type !== 'check') return false;
  const n = normEntry(op.path);
  if (isSelectedIn(c, n)) return false;
  const e = coveringExclusion(c, n);
  if (!e || e === n) return false;
  return splitLevelMissing(c, e, n);
}

/** 纯函数：在候选意图上模拟一次操作，不触碰真实意图层。 */
function simulate(op, base) {
  const c = cloneIntent(base);
  if (op.type === 'selectAll') { c.clearedAll = false; c.roots = new Set(); c.exceptions = new Set(); return c; }
  if (op.type === 'clearAll') { c.clearedAll = true; c.roots = new Set(); c.exceptions = new Set(); return c; }
  const n = normEntry(op.path);
  const selected = isSelectedIn(c, n);
  if (op.type === 'check') {
    if (selected) return c;
    const e = coveringExclusion(c, n);
    if (e === n) {
      c.exceptions.delete(n);
      normalizeExceptions(c);
      // 同 splitIn：显式勾选与 clearedAll 无关，必须记入 roots。
      if (!coveredByRoot(c, n)) c.roots.add(n);
      normalizeRoots(c);
      enforceInvR(c);
      return c;
    }
    if (e) {
      const out = splitIn(c, e, n);
      enforceInvR(out);
      return out;
    }
    c.roots.add(n);
    c.exceptions.delete(n);
    normalizeRoots(c);
    normalizeExceptions(c);
    enforceInvR(c);
    return c;
  }
  if (!selected) return c;
  c.exceptions.add(n);
  normalizeExceptions(c);
  c.roots.delete(n);
  normalizeRoots(c);
  enforceInvR(c);
  return c;
}

function payloadCase(c) {
  if (!c.clearedAll && c.exceptions.size === 0) return 'A';
  if (c.clearedAll && c.exceptions.size === 0) return 'B';
  return 'C';
}

/** 该候选意图还需要哪些层级数据。阶段一全量列举一次即满足。 */
function requiredLevels(c) {
  return (payloadCase(c) === 'C' && !state.x.complete) ? [{ kind: 'full' }] : [];
}

/**
 * 物化通道：
 *   POST /api/entries { path, password } -> { ok, entries: [...], savedPasswordUsed }
 * 服务端从 T5 快照返回；同一密码上下文里已经列举过就不再跑 7zz。
 */
/**
 * 完整目录请求：展开与选择预检共用同一份 in-flight promise。
 * 成功只物化逻辑数据，不重绘、不展开；失败与取消都不改意图。
 */
function ensureLoaded() {
  const x = state.x;
  if (!x.path) return Promise.resolve(false);
  if (x.complete) return Promise.resolve(true);
  if (x.entriesPromise) return x.entriesPromise;
  const archiveSeq = x.archiveSeq;
  const request = ++x.entriesReq;
  const path = x.path;
  const password = x.pw;
  const controller = new AbortController();
  x.entriesController = controller;
  x.entriesLoading = true;
  x.entriesError = '';
  const promise = api('/entries', { path, password }, { signal: controller.signal })
    .then((r) => {
      if (x.archiveSeq !== archiveSeq || x.entriesReq !== request || x.path !== path) return false;
      ingestEntries(r.entries || [], true);
      x.directoryRev += 1;
      x.viewKey = '';
      return true;
    })
    .catch((err) => {
      if (x.archiveSeq !== archiveSeq || x.entriesReq !== request) return false;
      x.entriesError = err && err.name === 'AbortError' ? '' : String((err && err.message) || err);
      return false;
    })
    .finally(() => {
      if (x.entriesReq !== request) return;
      x.entriesLoading = false;
      x.entriesController = null;
      x.entriesPromise = null;
    });
  x.entriesPromise = promise;
  return promise;
}

/** 取消只中断前端等待并让迟到结果过期；不声称终止后端列举。 */
function cancelFullDirectory() {
  const x = state.x;
  x.entriesReq += 1;
  if (x.entriesController) {
    try { x.entriesController.abort(); } catch (_) { /* already gone */ }
  }
  x.entriesController = null;
  x.entriesPromise = null;
  x.entriesLoading = false;
}

async function loadFullDirectory({ expand = true } = {}) {
  const x = state.x;
  if (!x.path || x.error) return false;
  // 先启动请求（ensureLoaded 会同步置 entriesLoading），再渲染，
  // 否则“正在读取完整目录…／取消”这一帧永远不会出现。
  const pending = ensureLoaded();
  renderExtract();
  const ok = await pending;
  if (!ok) {
    renderExtract();
    return false;
  }
  if (expand) x.expanded = true;
  renderExtract();
  return true;
}

/** 只在 inspect／密码成功时摄取一次；渲染函数不得再改 complete。 */
function acceptInspect(info) {
  const x = state.x;
  x.info = info;
  ingestEntries((info && info.entries) || [], !!(info && !info.entriesTruncated));
  x.directoryRev += 1;
  x.viewKey = '';
}

/** 重置归档级目录状态：代次递增，旧请求与迟到响应全部失效。 */
function resetArchiveDirectory() {
  const x = state.x;
  if (x.entriesController) {
    try { x.entriesController.abort(); } catch (_) { /* already gone */ }
  }
  x.archiveSeq += 1;
  x.entriesReq += 1;
  x.entriesLoading = false;
  x.entriesError = '';
  x.entriesController = null;
  x.entriesPromise = null;
  x.directoryMode = 'browse';
  x.directoryQuery = '';
  x.showPacked = false;
  x.directoryRev += 1;
  x.viewEntries = [];
  x.viewIndex = new Map();
  x.viewKey = '';
  // 搜索行/查询必须随归档上下文一起清空：隐藏行里的旧 query 不得泄漏到新密码会话。
  const searchInput = $('#x-search-input');
  if (searchInput) searchInput.value = '';
  const filterCount = $('#x-filter-count');
  if (filterCount) filterCount.textContent = '';
  const searchRow = $('#x-search-row');
  if (searchRow) searchRow.classList.add('hidden');
  // 意图层与逻辑数据层保留原有重置语义。
  x.clearedAll = false;
  x.roots = new Set();
  x.exceptions = new Set();
  x.intentRev += 1;
  x.opSeq = 0;
  x.loaded = new Map();
  x.childIndex = new Map();
  x.rootList = [];
  x.complete = false;
  x.dirCount = 0;
  x.maxDepth = 0;
  x.busy = false;
  x.busyMsg = '';
  x.selSupported = false;
}

/**
 * 密码上下文复位：一次新的密码验证（无论成功还是失败）都开启新的目录上下文，
 * 旧 entries 请求、完整列表、搜索/平铺状态与 packed 列显隐都不得跨上下文泄漏。
 * 只复位视图/请求状态，不动已输入密码、目标路径、记住密码选项与解压意图。
 */
function resetPasswordContextView(x) {
  if (x.entriesController) {
    try { x.entriesController.abort(); } catch (_) { /* already gone */ }
  }
  x.entriesReq += 1;
  x.entriesController = null;
  x.entriesPromise = null;
  x.entriesLoading = false;
  x.entriesError = '';
  x.expanded = false;
  // 新密码 = 新目录上下文：搜索/平铺/packed 状态不得跨密码泄漏。
  x.directoryMode = 'browse';
  x.directoryQuery = '';
  x.showPacked = false;
  x.windowKey = '';
  // 搜索行/查询必须随密码上下文一起清空：隐藏行里的旧 query 不得泄漏到新密码会话。
  const searchInput = $('#x-search-input');
  if (searchInput) searchInput.value = '';
  const filterCount = $('#x-filter-count');
  if (filterCount) filterCount.textContent = '';
  const searchRow = $('#x-search-row');
  if (searchRow) searchRow.classList.add('hidden');
}

/**
 * 可恢复预检状态机（冻结稿 §1.3）。
 * 任一阶段过期／取消／失败／超限都不改真实意图。
 *
 * 关键：先用 needsAnyLevel 符号化判断缺哪些层，**不要先 simulate** ——
 * simulate 会在缺子层时经 splitIn 抛不变式违例，使状态机失去加载机会。
 */
async function precheck(op, snap) {
  const x = state.x;
  const stale = () => x.intentRev !== snap.rev || x.opSeq !== snap.opSeq;
  for (let guard = 0; guard < 8; guard += 1) {
    if (stale()) return { ok: false, reason: 'stale' };
    if (!needsAnyLevel(op, x)) {
      let cand;
      try {
        cand = simulate(op, x);
      } catch (err) {
        // 加载后仍缺层：真·内部不变式违例，不提交
        return { ok: false, reason: 'invariant', detail: String((err && err.message) || err) };
      }
      if (!requiredLevels(cand).length) return { ok: true, next: cand, snap };
    }
    const ok = await ensureLoaded();
    if (stale()) return { ok: false, reason: 'stale' };
    if (!ok) return { ok: false, reason: 'load-failed' };
    const cap = capCheck();
    if (!cap.ok) return { ok: false, reason: 'cap', detail: cap };
  }
  return { ok: false, reason: 'load-failed' };
}

/** 提交已预检的 next —— 不重放 apply(op)。 */
function commit(next, snap) {
  const x = state.x;
  if (x.intentRev !== snap.rev || x.opSeq !== snap.opSeq) return false;
  x.clearedAll = next.clearedAll;
  x.roots = next.roots;
  x.exceptions = next.exceptions;
  x.intentRev += 1;
  return true;
}

/**
 * 同步快路径：无需物化时立即提交，保持与改造前一致的即时反馈。
 * 只有真正需要加载层级时才走异步预检（带进度与取消语义）。
 */
function applyOp(op) {
  const x = state.x;
  if (!x.selSupported || x.busy) return;
  const snap = { rev: x.intentRev, opSeq: ++x.opSeq };
  // 先符号化判断是否缺层；缺层则直接进异步预检，不得先 simulate（会抛错）。
  if (!needsAnyLevel(op, x)) {
    let cand;
    try {
      cand = simulate(op, x);
    } catch (_) {
      applyOpAsync(op, snap);
      return;
    }
    if (!requiredLevels(cand).length) {
      commit(cand, snap);
      updateSelectionUI();
      return;
    }
  }
  applyOpAsync(op, snap);
}

async function applyOpAsync(op, snap) {
  const x = state.x;
  const wasComplete = x.complete;
  x.busy = true;
  x.busyMsg = '正在确认选择范围…';
  updateSelectionUI();
  const res = await precheck(op, snap);
  if (res.ok) {
    if (!commit(res.next, res.snap)) {
      // 过期：意图未被修改，丢弃结果即可
    }
  } else if (res.reason === 'cap') {
    const d = res.detail;
    toast(d.reason === 'L>5'
      ? '目录嵌套超过 5 层，暂不支持部分选择；可选整个目录或整包解压'
      : `该选择需加载 ${d.dirs} 个目录 × ${d.size} 个条目，超出当前上限；可选整个目录或整包解压`, 'err');
  } else if (res.reason === 'load-failed') {
    toast('无法读取完整目录，选择未变更', 'err');
  } else if (res.reason === 'invariant') {
    toast('目录结构不完整，选择未变更', 'err');
  }
  x.busy = false;
  x.busyMsg = '';
  updateSelectionUI();
  // 预检可能刚物化了完整目录：只刷新页脚/按钮/选择，不重绘表格。
  // 重绘会把用户刚刚聚焦的行换成新节点，activeElement 掉到 BODY。
  if (!wasComplete && x.complete) {
    updateDirectoryStatus();
    updateSelectionUI();
  }
}

/* ------------------------------ payload ------------------------------ */
function normalizeRootsList(roots) {
  const out = [];
  for (const r of [...roots].sort((a, b) => a.length - b.length)) {
    let covered = false;
    for (const o of out) if (r.startsWith(o + '/')) { covered = true; break; }
    if (!covered) out.push(r);
  }
  return out;
}

function emitIn(x, d, out) {
  const kids = directChildrenOf(d);
  if (!kids) throw new Error('内部不变式违例：emit 需要完整子层 ' + d);
  for (const c of kids) {
    if (!hasSelectedWithinIn(x, c)) continue;
    if (!isDirPath(c) || canEmitWholeIn(x, c)) out.push(c);
    else emitIn(x, c, out);
  }
}
function emit(d, out) { return emitIn(state.x, d, out); }

/**
 * 精确下发集合。**不再触发网络或物化** —— 只消费预检已保证完整的数据；
 * 缺少完整层级视为内部不变式违例，不是提交后再次拒绝。
 */
function selectionPayloadIn(x) {
  // 能力/完整性属于归档上下文，候选对象只携带意图层。
  if (!state.x.selSupported) return null;
  const k = payloadCase(x);
  if (k === 'A') return null;
  if (k === 'B') return normalizeRootsList(x.roots);
  if (!state.x.complete) throw new Error('内部不变式违例：情形 C 需要完整根层');
  const out = [];
  for (const r of rootChildren()) {
    if (!hasSelectedWithinIn(x, r)) continue;
    if (!isDirPath(r) || canEmitWholeIn(x, r)) out.push(r);
    else emitIn(x, r, out);
  }
  return out;
}
function selectionPayload() { return selectionPayloadIn(state.x); }

/** 计数口径（冻结稿 §1.5）：payload 节点数 N + 未展开目录数 M。 */
function selectionCountsIn(x) {
  if (!state.x.selSupported) return null;
  if (payloadCase(x) === 'A') return { whole: true, n: 0, m: 0 };
  let list;
  try { list = selectionPayloadIn(x); } catch (_) { return null; }
  const m = list.filter((p) => isDirPath(p) && !directChildrenOf(p)).length;
  return { whole: false, n: list.length, m };
}
function selectionCounts() { return selectionCountsIn(state.x); }

/**
 * 主按钮计数：选中条目数（文件选中 + 目录可整棵下发）。
 * 与 payload 长度不同 —— payload 会剔除被祖先目录覆盖的后代，
 * 而按钮要显示用户视角的「选了几个条目」。半选父目录不计入。
 */
function selectedEntryCountIn(x) {
  let n = 0;
  for (const p of x.loaded.keys()) {
    if (isDirPath(p)) { if (canEmitWholeIn(x, p)) n += 1; }
    else if (isSelectedIn(x, p)) n += 1;
  }
  return n;
}
function selectedEntryCount() { return selectedEntryCountIn(state.x); }

function resetIntent() {
  const x = state.x;
  x.clearedAll = false;
  x.roots = new Set();
  x.exceptions = new Set();
  x.intentRev += 1;
}

function setSelColumn(show) {
  const table = document.querySelector('#x-table')?.closest('table');
  if (table) table.classList.toggle('no-sel', !show);
  const tools = $('#x-sel-tools');
  if (tools) tools.classList.toggle('hidden', !show);
  const allBox = $('#x-sel-all');
  if (allBox) {
    allBox.disabled = !show;
    if (!show) { allBox.checked = false; allBox.indeterminate = false; }
  }
}

/** Selection changes patch the existing rows in place: re-rendering the table
 *  would destroy the focused row after every checkbox / Space press. */
function updateSelectionUI() {
  const x = state.x;
  const info = x.info || {};
  const locked = !!info.needsPassword && !(info.entries || []).length;
  if (!x.path || x.loading || locked) return;
  const supported = x.selSupported;
  const counts = supported ? selectionCounts() : null;
  const count = $('#x-sel-count');
  if (count) {
    if (!supported) count.textContent = '当前格式不支持部分解压，将解压整包';
    else if (x.busy) count.textContent = x.busyMsg || '正在确认选择范围…';
    else if (!counts) count.textContent = '正在确认选择范围…';
    else if (counts.whole) count.textContent = '整包解压';
    else count.textContent = `已选 ${counts.n} 项`
      + (counts.m > 0 ? ` · 含 ${counts.m} 个未展开目录（整棵子树计入）` : '');
  }
  const allBox = $('#x-sel-all');
  const flat = x.directoryMode === 'flat' && searchSupported();
  if (allBox) {
    if (flat) {
      // 平铺模式：表头语义是「所有匹配项」，不是整包。
      const stats = matchedSelectionStats();
      allBox.checked = stats.matched > 0 && stats.matchedSelected === stats.matched;
      allBox.indeterminate = stats.matchedSelected > 0 && stats.matchedSelected < stats.matched;
      allBox.disabled = !supported || x.busy || stats.matched === 0;
      allBox.setAttribute('aria-label', '选择所有匹配项');
    } else {
      const whole = supported && counts && counts.whole;
      allBox.checked = !!whole;
      allBox.indeterminate = supported && !!counts && !counts.whole && counts.n > 0;
      allBox.disabled = !supported || x.busy;
      allBox.setAttribute('aria-label', '全选所有条目');
    }
  }
  const selAllBtn = $('#x-sel-all-btn');
  if (selAllBtn) selAllBtn.textContent = flat ? '选择匹配项' : '全选';
  $('#x-sel-clear').textContent = flat ? '清空全部选择' : '清空选择';
  if (supported) {
    // 三态由意图谓词派生，不遍历 map —— 避免 O(行数 × map)。
    // 冻结稿 §1.5：全选 = canEmitWhole；半选 = hasSelectedWithin && !canEmitWhole；
    // 未选 = !hasSelectedWithin。目录不能只看 isSelectedIn（含例外的目录仍为 true）。
    document.querySelectorAll('#x-table tr[data-entry]').forEach((tr) => {
      const path = normEntry(tr.dataset.entry);
      const dir = isDirPath(path);
      const has = hasSelectedWithinIn(x, path);
      const on = dir ? canEmitWholeIn(x, path) : isSelectedIn(x, path);
      const partial = dir && has && !on;
      tr.classList.toggle('is-selected', on);
      tr.classList.toggle('is-partial', partial);
      tr.setAttribute('aria-selected', on ? 'true' : 'false');
      const box = tr.querySelector('.row-sel');
      if (box) { box.checked = on; box.indeterminate = partial; }
    });
  }
  const start = $('#x-start');
  if (supported) {
    // 按钮计数 = 选中条目数（半选父目录不计入），保持改造前语义。
    // A11：目录截断时，已加载数不能代表整包请求范围。
    const truncatedWhole = counts?.whole && !x.complete && info.entriesTruncated > 0;
    const n = selectedEntryCount();
    start.disabled = n === 0 || !!x.error || x.busy;
    const label = truncatedWhole ? '解压整个归档' : `解压选中 ${n} 项`;
    start.innerHTML = `${label}<kbd>⌘↵</kbd>`;
  } else {
    start.disabled = !x.info || !!x.error;
    start.innerHTML = '开始解压<kbd>⌘↵</kbd>';
  }
}

/** 目录行 = 整棵子树语义；已可整棵下发则取消，否则选中。 */
function toggleEntry(path) {
  const x = state.x;
  if (!x.selSupported || x.busy) return;
  const key = normEntry(path);
  if (!x.loaded.has(key) && !x.childIndex.has(key)) return;
  const dir = isDirPath(key);
  const type = dir
    ? (canEmitWholeIn(x, key) ? 'uncheck' : 'check')
    : (isSelectedIn(x, key) ? 'uncheck' : 'check');
  applyOp({ type, path: key });
}

/** 全选／清空是全局意图复位，同时清空 roots 与 exceptions（幂等）。 */
function selectAllEntries(on) {
  const x = state.x;
  if (!x.selSupported || x.busy) return;
  applyOp({ type: on ? 'selectAll' : 'clearAll' });
}


/* ------------------------ 目录窗口：逻辑视图与有界 DOM ------------------------ */
function directoryOrdered() {
  const entries = Array.from(state.x.loaded.values());
  const AD = window.ArcaDirectory;
  if (!AD) return entries;
  return state.x.directoryMode === 'flat'
    ? AD.filterEntries(entries, state.x.directoryQuery)
    : AD.orderedEntries(entries);
}

/** 稀疏缓存：archiveSeq/directoryRev/mode/query 变化时才重建逻辑视图。 */
function rebuildDirectoryView() {
  const x = state.x;
  const key = `${x.archiveSeq}|${x.directoryRev}|${x.directoryMode}|${x.directoryQuery}`;
  if (key !== x.viewKey) {
    x.viewEntries = directoryOrdered();
    x.viewIndex = new Map(x.viewEntries.map((e, i) => [normEntry(e.path), i]));
    x.viewKey = key;
    x.windowKey = '';
  }
  return x.viewEntries;
}

function directoryRange(total) {
  const wrap = $('#x-table-wrap');
  const viewportHeight = wrap ? Math.max(ENTRY_ROW_HEIGHT, wrap.clientHeight) : 300;
  const AD = window.ArcaDirectory;
  if (!AD) {
    const count = Math.min(MAX_DIRECTORY_ROWS, total);
    return { start: 0, end: count, topPad: 0,
             bottomPad: (total - count) * ENTRY_ROW_HEIGHT };
  }
  return AD.windowRange({
    total,
    scrollTop: wrap ? wrap.scrollTop : 0,
    viewportHeight,
    rowHeight: ENTRY_ROW_HEIGHT,
    maxRows: MAX_DIRECTORY_ROWS,
    overscan: DIRECTORY_OVERSCAN,
  });
}

function entryColumnCount() {
  return state.x.showPacked ? 5 : 4;
}

/** 压缩后大小列的唯一列数与显隐同步点。
 *
 * 表头、数据行、loading/empty/error 占位行和上下 spacer 都从这里取列数；
 * 只切 class 与已有占位格的 colspan，不重建行，因此焦点、滚动窗口和选择
 * 意图（以及真实 /api/extract payload）都不受影响。
 */
function syncPackedColumn() {
  const x = state.x;
  const table = document.querySelector('#x-table')?.closest('table');
  const show = !!(x.showPacked && x.path);
  if (table) table.classList.toggle('show-packed', show);
  const toggle = $('#x-packed-toggle');
  if (toggle) {
    toggle.classList.toggle('hidden', !x.path);
    toggle.setAttribute('aria-pressed', String(show));
    toggle.textContent = show ? '隐藏压缩后大小' : '显示压缩后大小';
  }
  const count = show ? 5 : 4;
  document.querySelectorAll('#x-table td[colspan]').forEach((td) => {
    td.setAttribute('colspan', String(count));
  });
}

function directorySpacer(height) {
  return `<tr aria-hidden="true" class="virtual-spacer"><td colspan="${entryColumnCount()}" style="height:${height}px;padding:0;border:0"></td></tr>`;
}

/** 条目级 packed 只在这里解释；— 表示未知，0 B 是合法真实值。 */
function packedCellText(entry) {
  const AD = window.ArcaDirectory;
  const packed = AD ? AD.packedValue(entry, state.x.info) : null;
  return packed === null ? '—' : fmtSize(packed);
}

function entryRowHtml(entry, logicalIndex) {
  const x = state.x;
  const path = normEntry(entry.path);
  const on = x.selSupported && isSelectedIn(x, path);
  return `
    <tr data-entry="${esc(entry.path)}" tabindex="0" class="${on ? 'is-selected' : ''}"
        aria-selected="${on ? 'true' : 'false'}" aria-rowindex="${logicalIndex + 2}">
      <td class="selcol"><input type="checkbox" class="row-sel" tabindex="-1"
          aria-label="选择 ${esc(entry.path)}" ${on ? 'checked' : ''}></td>
      <td class="name ${entry.isDir ? 'dir' : ''}" title="${esc(entry.path)}">${icon(entry.isDir ? 'i-folder' : 'i-file', 'lock-ic')} ${esc(entry.path)}</td>
      <td class="num">${entry.isDir ? '—' : fmtSize(entry.size)}</td>
      <td class="num packedcol">${packedCellText(entry)}</td>
      <td>${esc((entry.modified || '').slice(5).replace('T', ' ')) || '—'}</td>
    </tr>`;
}

function updateDirectoryAria(total) {
  const tbody = $('#x-table');
  const table = tbody && tbody.closest('table');
  if (table) table.setAttribute('aria-rowcount', String(Math.max(1, total + 1)));
}

/**
 * 只刷新页脚区间与展开按钮：窗口滚动、完整目录物化后调用。
 * 不碰 #x-table 行，因此不会替换当前焦点行。
 */
function setStatusText(id, text) {
  const el = $(id);
  if (el && el.textContent !== text) el.textContent = text;
}

function updateDirectoryStatus() {
  const x = state.x;
  if (!x.path || x.loading) return;
  if (x.error) {
    $('#x-show-all').classList.add('hidden');
    $('#x-entries-cancel').classList.add('hidden');
    setStatusText('#x-more', '目录读取失败');
    return;
  }
  const info = x.info || {};
  const locked = !!info.needsPassword && !(info.entries || []).length;
  if (locked) return;

  const loadedEntries = Array.from(x.loaded.values());
  const rows = loadedEntries.filter((e) => !e.isDir);
  const dirs = loadedEntries.filter((e) => e.isDir);
  const entries = [...dirs, ...rows];
  const truncated = x.complete ? 0 : (info.entriesTruncated || 0);
  const needsFull = truncated > 0 && !x.complete;

  const more = $('#x-show-all');
  more.classList.toggle('hidden', x.entriesLoading || x.expanded
    || (!needsFull && entries.length <= 200));
  more.textContent = needsFull ? '加载完整目录' : `显示全部 ${entries.length} 条`;
  $('#x-entries-cancel').classList.toggle('hidden', !x.entriesLoading);

  if (x.entriesLoading) {
    setStatusText('#x-more', '正在读取完整目录…');
    return;
  }
  if (x.entriesError) {
    setStatusText('#x-more', `读取完整目录失败：${x.entriesError}`);
    return;
  }
  if (x.expanded && x.directoryMode === 'flat' && x.complete) {
    // 平铺筛选：页脚必须同时披露匹配数、匹配内选中数、筛选外仍选数。
    // 统计只依赖窗口外的逻辑视图；滚动不改变它。
    const view = rebuildDirectoryView();
    const stats = matchedSelectionStats();
    setStatusText('#x-filter-count',
      `匹配 ${stats.matched} 项 · 已选 ${stats.matchedSelected} 项 · 筛选外仍选 ${stats.outsideSelected} 项`);
    if (!view.length) {
      setStatusText('#x-more', '共 0 条');
      return;
    }
    const range = directoryRange(view.length);
    setStatusText('#x-more',
      `显示 ${range.start + 1}–${range.end}/${view.length} 条`
      + (stats.matchedSelected ? ` · 匹配内已选 ${stats.matchedSelected} 项` : ''));
    return;
  }
  if (x.expanded) {
    const view = rebuildDirectoryView();
    const range = directoryRange(view.length);
    setStatusText('#x-more', `${rows.length} 个文件 · ${dirs.length} 个文件夹 · 共 ${view.length} 条`
      + (view.length > (range.end - range.start)
        ? ` · 显示 ${range.start + 1}–${range.end}/${view.length} 条` : ''));
    return;
  }
  setStatusText('#x-more', `${rows.length} 个文件 · ${dirs.length} 个文件夹`
    + (entries.length > 200 && !truncated
      ? ` · 共 ${entries.length} 条 · 已显示 200 条` : '')
    + (truncated > 0 ? ` · 另有 ${truncated} 条未返回（后端列表上限）` : ''));
}

/** 只重绘当前窗口；spacer 维持逻辑总高度，真实行数最多 MAX_DIRECTORY_ROWS。 */
function renderDirectoryRows(force = false) {
  const x = state.x;
  if (!x.expanded || x.loading || x.error) return false;
  const view = rebuildDirectoryView();
  if (!view.length) {
    x.windowKey = 'empty';
    const empty = x.directoryMode === 'flat'
      ? `<tr><td colspan="${entryColumnCount()}" style="padding:22px 16px;color:var(--ink-3)">没有匹配项，<button class="btn quiet" id="x-search-clear">清空搜索</button></td></tr>`
      : `<tr><td colspan="${entryColumnCount()}" style="padding:22px 16px;color:var(--ink-3)">空归档</td></tr>`;
    $('#x-table').innerHTML = empty;
    updateDirectoryAria(0);
    updateDirectoryStatus();
    updateSelectionUI();
    syncPackedColumn();
    return true;
  }
  const range = directoryRange(view.length);
  const key = `${range.start}:${range.end}`;
  if (!force && key === x.windowKey) return false;
  x.windowKey = key;
  const html = [directorySpacer(range.topPad)];
  for (let i = range.start; i < range.end; i += 1) html.push(entryRowHtml(view[i], i));
  html.push(directorySpacer(range.bottomPad));
  $('#x-table').innerHTML = html.join('');
  updateDirectoryAria(view.length);
  updateDirectoryStatus();
  // 窗口重绘后恢复目录行的三态与表头状态；只 patch，不重建焦点行。
  updateSelectionUI();
  return true;
}

function onDirectoryScroll() {
  const x = state.x;
  if (!x.expanded || x.scrollRaf) return;
  x.scrollRaf = requestAnimationFrame(() => {
    x.scrollRaf = 0;
    // Resizing or scrolling can replace the focused row. Never scroll it
    // back into view or move focus from another control.
    const row = document.activeElement?.closest('#x-table tr[data-entry]');
    if (renderDirectoryRows() && row && document.activeElement === document.body) {
      const replacement = Array.from($('#x-table').querySelectorAll('tr[data-entry]'))
        .find(el => el.dataset.entry === row.dataset.entry);
      replacement?.focus({ preventScroll: true });
    }
  });
}

/** 键盘跨窗口：按逻辑序号移动，先把目标滚进视口再聚焦。 */
function focusEntryByOffset(delta) {
  const x = state.x;
  const view = rebuildDirectoryView();
  if (!view.length) return;
  const active = document.activeElement && document.activeElement.closest
    ? document.activeElement.closest('#x-table tr[data-entry]') : null;
  const current = active ? x.viewIndex.get(normEntry(active.dataset.entry)) : -1;
  const base = (current == null) ? (delta > 0 ? -1 : 0) : current;
  const next = Math.max(0, Math.min(view.length - 1, base + delta));
  const wrap = $('#x-table-wrap');
  if (wrap) {
    const top = next * ENTRY_ROW_HEIGHT;
    if (top < wrap.scrollTop + STICKY_HEADER_HEIGHT) {
      wrap.scrollTop = Math.max(0, top - STICKY_HEADER_HEIGHT);
    } else if (top + ENTRY_ROW_HEIGHT > wrap.scrollTop + wrap.clientHeight) {
      wrap.scrollTop = top + ENTRY_ROW_HEIGHT - wrap.clientHeight;
    }
  }
  renderDirectoryRows(true);
  const target = normEntry(view[next].path);
  const row = $$('#x-table tr[data-entry]')
    .find((tr) => normEntry(tr.dataset.entry) === target);
  if (row) row.focus({ preventScroll: true });
}

/* --------------------- 临时搜索／平铺与匹配选择（Task 4） --------------------- */
let directorySearchTimer = 0;
let matchedStatsCache = { key: '', value: null };

function searchSupported() {
  const x = state.x;
  return !!(window.ArcaDirectory
    && ArcaDirectory.supportsSearch(x.info || {}, x.complete));
}

/** 当前平铺视图中的全部匹配路径（浏览模式无人调用）。 */
function matchedPaths() {
  const x = state.x;
  if (x.directoryMode !== 'flat') return [];
  return rebuildDirectoryView().map((e) => normEntry(e.path));
}

/** M = 匹配内已选（文件 + 可整树下发目录），H = 全部已选 − M（不为负）。 */
function matchedSelectionStats(candidate) {
  const c = candidate || state.x;
  if (!candidate) {
    const key = `${state.x.archiveSeq}|${state.x.viewKey}|${state.x.intentRev}`;
    if (matchedStatsCache.key === key) return matchedStatsCache.value;
  }
  const matches = matchedPaths();
  let matchedSelected = 0;
  for (const p of matches) {
    if (isDirPath(p)) { if (canEmitWholeIn(c, p)) matchedSelected += 1; }
    else if (isSelectedIn(c, p)) matchedSelected += 1;
  }
  const total = selectedEntryCountIn(c);
  const value = { matched: matches.length, matchedSelected,
                  outsideSelected: Math.max(0, total - matchedSelected) };
  if (!candidate) matchedStatsCache = { key: `${state.x.archiveSeq}|${state.x.viewKey}|${state.x.intentRev}`, value };
  return value;
}

function openDirectorySearch() {
  const x = state.x;
  if (!searchSupported() || x.loading || x.error) return;
  x.directoryMode = 'flat';
  x.directoryQuery = '';
  x.expanded = true;
  x.windowKey = '';
  $('#x-search-row').classList.remove('hidden');
  const input = $('#x-search-input');
  if (input) input.value = '';
  const wrap = $('#x-table-wrap');
  if (wrap) wrap.scrollTop = 0;
  renderDirectoryRows(true);
  if (input) input.focus();
}

function closeDirectorySearch(restoreFocus = true) {
  const x = state.x;
  if (x.directoryMode !== 'flat') return;
  x.directoryMode = 'browse';
  x.directoryQuery = '';
  x.windowKey = '';
  $('#x-search-row').classList.add('hidden');
  setStatusText('#x-filter-count', '');
  const input = $('#x-search-input');
  if (input) input.value = '';
  const wrap = $('#x-table-wrap');
  if (wrap) wrap.scrollTop = 0;
  renderDirectoryRows(true);
  if (restoreFocus) $('#x-search-open').focus();
}

function applyDirectoryQuery(query) {
  const x = state.x;
  if (x.directoryMode !== 'flat') return;
  const next = String(query || '');
  if (next === x.directoryQuery) return;
  x.directoryQuery = next;
  x.viewKey = '';
  x.windowKey = '';
  const wrap = $('#x-table-wrap');
  if (wrap) wrap.scrollTop = 0;
  renderDirectoryRows(true);
}

/** 在候选意图上逐条模拟匹配项，归并成一次 payload 后只 commit 一次。 */
function selectMatchedEntries() {
  const x = state.x;
  if (!x.complete || !searchSupported() || x.busy || !x.selSupported) return;
  const cap = capCheck();
  if (!cap.ok) {
    // 表头点击已先改变 DOM checked；拒绝时必须按未变的选择意图恢复三态。
    updateSelectionUI();
    toast(cap.reason === 'L>5'
      ? '目录嵌套超过 5 层，暂不支持部分选择；可选整个目录或整包解压'
      : `该选择需加载 ${cap.dirs} 个目录 × ${cap.size} 个条目，超出当前上限；可选整个目录或整包解压`, 'err');
    return;
  }
  const paths = matchedPaths();
  if (!paths.length) return;
  const snap = { rev: x.intentRev, opSeq: ++x.opSeq };
  let next = cloneIntent(x);
  try {
    for (const p of paths) next = simulate({ type: 'check', path: p }, next);
  } catch (_) {
    updateSelectionUI();
    toast('目录结构不完整，选择未变更', 'err');
    return;
  }
  const payload = selectionPayloadIn(next);
  if (payload && payload.length > 1000) {
    updateSelectionUI();
    toast(`选择匹配项需要 ${payload.length} 个条目，超过一次 1000 个的上限；可改选整个目录后重试`, 'err');
    return;
  }
  if (!commit(next, snap)) return;
  updateSelectionUI();
  updateDirectoryStatus();
}

function deselectMatchedEntries() {
  const x = state.x;
  if (!x.complete || x.busy) return;
  const paths = matchedPaths();
  if (!paths.length) return;
  const snap = { rev: x.intentRev, opSeq: ++x.opSeq };
  let next = cloneIntent(x);
  try {
    for (const p of paths) next = simulate({ type: 'uncheck', path: p }, next);
  } catch (_) { return; }
  if (!commit(next, snap)) return;
  updateSelectionUI();
  updateDirectoryStatus();
}

function renderExtract() {
  const x = state.x;
  const panel = $('#x-panel');
  const has = !!x.path;
  $('#drop-x').classList.toggle('hidden', has);
  panel.classList.toggle('hidden', !has);
  // Mark the empty state so the view can centre its drop target instead of
  // leaving a screenful of dead air below it.
  $('#view-extract').classList.toggle('is-empty', !has);
  $('#x-error').classList.toggle('hidden', !x.error);
  setStatusText('#x-error-text', x.error || '');
  if (!x.error || x.error !== x.passwordAlert) {
    x.passwordAlert = null;
    setStatusText('#x-error-live', x.error || '');
  }
  $('#x-show-all').classList.add('hidden');
  $('#x-entries-cancel').classList.add('hidden');
  $('#x-search-open').classList.add('hidden');
  $('#x-search-row').classList.add('hidden');
  if (!has || x.loading || x.error) x.expanded = false;

  if (!has) {
    $('#x-start').innerHTML = '开始解压<kbd>⌘↵</kbd>';
    $('#x-start').disabled = true;
    setSelColumn(false);
    syncPackedColumn();
    return;
  }
  const info = x.info || {};
  const locked = !!info.needsPassword && !(info.entries || []).length;
  panel.classList.toggle('directory-unavailable', !!(locked || x.error || x.loading));
  $('#x-name').textContent = baseName(x.path);
  $('#x-path').textContent = midEllipsis(shortPath(dirName(x.path)), 40);
  $('#x-fmt').textContent = info.label || '—';
  $('#x-size').textContent = info.size ? fmtSize(info.size) : '—';
  $('#x-raw').textContent = info.uncompressed ? fmtSize(info.uncompressed) : '—';
  $('#x-count').textContent = locked ? '—' : (info.counts ? `${info.counts.files}` : '—');
  $('#x-chip-lock').classList.toggle('hidden', !info.encrypted);
  $('#x-chip-split').classList.toggle('hidden', !info.isSplit);
  $('#x-chip-par2').classList.toggle('hidden', !info.par2Files);
  if (info.par2Files) $('#x-chip-par2-t').textContent = `恢复记录 ${info.par2Files}`;
  $('#x-ratio').textContent = info.ratio ? `压缩率 ${Math.round(100 / Math.max(1, info.ratio))}%` : '';
  $('#x-pw-row').classList.toggle('hidden', !(info.needsPassword || info.encrypted));
  $('#x-remember').setAttribute('aria-checked', String(x.remember));
  // 密码上下文里的失败文案要区分来源：只有记住的密码自动解锁失败才提示
  // 去设置清除；手输密码错误提示重新输入，不再误导用户去设置里清记录。
  const passwordInvalid = !!(x.error && (info.needsPassword || info.encrypted || x.pw));
  if ($('#x-pw')) $('#x-pw').setAttribute('aria-invalid', String(passwordInvalid));
  // Only the persistent alert announces failures; the field description is for guidance.
  $('#x-pw-status').textContent = x.error ? ''
    : info.savedPasswordUsed ? '已使用记住的密码'
      : x.remember ? '解压或校验成功后，将输入的密码保存到本机钥匙串' : '';

  if (x.loading) {
    $('#x-table').innerHTML = `<tr><td colspan="${entryColumnCount()}" style="padding:22px 16px;color:var(--ink-3)">正在读取目录…</td></tr>`;
    $('#x-more').textContent = '';
    $('#x-outhint').textContent = '读取中…';
    $('#x-start').innerHTML = '开始解压<kbd>⌘↵</kbd>';
    $('#x-start').disabled = true;
    setSelColumn(false);
    syncPackedColumn();
    return;
  }

  if (locked) {
    $('#x-table').innerHTML = `
      <tr><td colspan="${entryColumnCount()}" style="padding:26px 16px;text-align:center;color:var(--ink-3)">
        <div style="display:flex;align-items:center;justify-content:center;gap:8px">
          ${icon('i-lock', 'lock-ic')} 目录已加密 — 输入密码后可查看内容
        </div>
      </td></tr>`;
    $('#x-more').textContent = '文件列表已加密';
    // Starting a doomed job just to learn the password is wrong is noise:
    // gate the button on a non-empty password field instead.
    $('#x-start').innerHTML = '开始解压<kbd>⌘↵</kbd>';
    $('#x-start').disabled = !x.pw;
    setSelColumn(false);
    syncPackedColumn();
    $('#x-dest-text').textContent = x.dest ? midEllipsis(shortPath(x.dest), 34) : '与压缩包同目录';
    $('#x-folder').setAttribute('aria-checked', String(x.autoFolder));
    $('#x-over').value = x.overwrite;
    $('#x-over-hint').textContent = overHintText(x.overwrite);
    $('#x-outpath').textContent = midEllipsis(shortPath(finalDest()), 56);
    $('#x-outhint').textContent = x.pw ? '将用输入的密码解压' : '先输入密码，再开始解压';
    return;
  }

  x.selSupported = partialSupported(info);
  if (!x.selSupported) resetIntent();
  setSelColumn(x.selSupported);

  // 搜索入口只在完整列表已物化且格式支持时出现；zst/tar.zst/single 永不开放。
  const canSearch = !x.error && !!(window.ArcaDirectory
    && ArcaDirectory.supportsSearch(info, x.complete));
  if (!canSearch) {
    x.directoryMode = 'browse';
    x.directoryQuery = '';
  }
  $('#x-search-open').classList.toggle('hidden', !canSearch);
  $('#x-search-row').classList.toggle('hidden', !canSearch || x.directoryMode !== 'flat');
  const searchInput = $('#x-search-input');
  if (searchInput && searchInput.value !== x.directoryQuery) searchInput.value = x.directoryQuery;

  const loadedEntries = Array.from(x.loaded.values());
  const rows = loadedEntries.filter((e) => !e.isDir);
  const dirs = loadedEntries.filter((e) => e.isDir);
  const entries = x.error ? [] : [...dirs, ...rows];

  if (x.expanded && !x.error) {
    // 窗口统一由 renderDirectoryRows 负责：重绘窗口并同步页脚区间。
    renderDirectoryRows(true);
  } else {
    x.windowKey = '';
    const show = entries.slice(0, 200);
    const placeholder = x.error
      ? (info.encrypted ? '输入正确密码后查看目录' : '无法读取目录')
      : '空归档';
    $('#x-table').innerHTML = show.length ? show.map((e, i) => entryRowHtml(e, i)).join('')
      : `<tr><td colspan="${entryColumnCount()}" style="padding:22px 16px;color:var(--ink-3)">${placeholder}</td></tr>`;
    updateDirectoryAria(show.length);
    updateDirectoryStatus();
  }

  $('#x-dest-text').textContent = x.dest ? midEllipsis(shortPath(x.dest), 34) : '与压缩包同目录';
  $('#x-folder').setAttribute('aria-checked', String(x.autoFolder));
  $('#x-over').value = x.overwrite;
  $('#x-over-hint').textContent = overHintText(x.overwrite);
  updateSelectionUI();
  const dest = finalDest('display');
  $('#x-outpath').textContent = midEllipsis(shortPath(dest), 56);
  const cnt = x.selSupported ? selectionCounts() : null;
  const sel = !cnt ? '' : cnt.whole ? ' · 整包'
    : ` · 已选 ${cnt.n} 项` + (cnt.m > 0 ? `（含 ${cnt.m} 个未展开目录）` : '');
  $('#x-outhint').textContent = x.error
    ? (info.encrypted ? '输入正确密码后可查看并解压' : '无法解压该文件')
    : `${info.encrypted || info.needsPassword ? '解压内容需要密码' : '无需密码'} · 重名 ${({ rename: '自动改名', overwrite: '覆盖', skip: '跳过' })[x.overwrite]}${sel}`;
  syncPackedColumn();
}

function finalDest() {
  const x = state.x;
  const root = x.dest || dirName(x.path);
  if (!x.autoFolder) return root;
  let stem = baseName(x.path)
    .replace(/\.(zip|7z|rar|tar|gz|bz2|xz)\.\d{3}$/i, '')
    .replace(/\.(zip|7z|rar|tar|gz|bz2|xz)$/i, '')
    .replace(/\.part\d+$/i, '');
  return join(root, stem || '解压结果');
}

/* ------------------------------------------------------------------ queue UI */
const KIND_ICON = { compress: 'i-compress', extract: 'i-extract', test: 'i-check-circle' };

function jobSub(job) {
  if (job.status === 'running') {
    const bits = [job.phase || '处理中'];
    if (job.item) bits.push(job.item);
    if (fmtSpeed(job.speed)) bits.push(fmtSpeed(job.speed));
    const eta = job.eta != null && job.percent > 2 ? fmtEta(job.eta) : '';
    if (eta) bits.push(eta);
    return bits.map((b) => esc(b)).join('<span class="sep">·</span>');
  }
  if (job.status === 'queued') return '等待中 · 前面还有任务';
  if (job.status === 'done') {
    const bits = [];
    if (job.savingPassword) bits.push('正在保存密码…');
    else if (job.passwordSaveFailed) bits.push('密码未保存');
    if (job.result && job.result.parts > 1) bits.push(`${job.result.parts} 个分卷`);
    if (job.sizeText) bits.push(job.sizeText);
    if (job.result && job.result.ratio > 1) bits.push(`压缩比 ${job.result.ratio}:1`);
    if (job.result && job.result.par2) {
      bits.push(`恢复记录 ${job.result.par2.sizeText}`
        + (job.result.par2.single ? '（单卷）' : `（${job.result.par2.files} 个文件）`));
    }
    if (job.result && job.result.par2Error) bits.push('恢复记录未生成');
    if (job.result && job.result.repaired) bits.push('已修复');
    if (job.result && job.result.recoveryFiles) bits.push(`${job.result.recoveryFiles} 个恢复文件`);
    if (job.destPath) bits.push(midEllipsis(shortPath(job.destPath), 46));
    return bits.map((b) => esc(b)).join('<span class="sep">·</span>');
  }
  if (job.status === 'error') {
    // 一句可理解的原因放主行；长错误收进可聚焦的「详情」，不铺满卡片。
    const reason = String(job.error || '失败');
    // 服务端会带结构化 errorCode / errorRecovery；旧服务或直接提交的任务没有
    // 这些字段时保留原来的关键词回退，文案不变。
    const recovery = job.errorRecovery
      || (/空间不足|磁盘已满|no space/i.test(reason) ? '请释放空间或更换目标后再试'
        : /权限|只读|不可写|permission|read.only/i.test(reason) ? '请选择可写的目标目录'
          : /卷已|断开|不存在|no such file/i.test(reason) ? '请重新连接磁盘并确认来源与目标路径' : '');
    const raw = recovery ? reason.trimEnd().replace(/([^。！？.!?])$/, '$1。') + recovery : reason;
    const short = raw.length > 72 ? raw.slice(0, 72) + '…' : raw;
    const tech = String(job.errorDetail || '');
    const target = String(job.errorTarget || '');
    const showTarget = target && target !== job.destPath;
    const detail = raw.length > 72 || job.srcPath || job.destPath || tech || showTarget
      ? `<details class="job-err"><summary tabindex="0" aria-label="展开任务详情">详情</summary>`
        + `<div>${esc(raw)}${job.srcPath ? `<br>来源：${esc(job.srcPath)}` : ''}`
        + `${job.destPath ? `<br>输出：${esc(job.destPath)}` : ''}`
        + `${showTarget ? `<br>目标：${esc(target)}` : ''}`
        + `${tech ? `<br>技术详情：${esc(tech)}` : ''}</div></details>`
      : '';
    return `<span style="color:var(--err)">${esc(short)}</span>${detail}`;
  }
  return job.kind === 'extract' ? '已取消，部分文件可能已写入，请检查目标目录' : '已取消';
}

/* The queue re-renders on every poll (450 ms while something runs).  Replacing
   innerHTML there threw away keyboard focus and any text the user was selecting
   -- which is exactly what you want to do with a long error message.  So the
   list is built once per job and then patched in place. */
const QNODES = new Map();          // job id -> card element

/* Cancel rollback is owned by the task thread: compress removes the incomplete
   archive/multipart files this job wrote, and extract removes only what this
   job produced -- a fresh destination is deleted whole, a merge destination
   keeps every pre-existing file.  The hints spell out that contract, including
   merge's same-name overwrite which cannot be undone. */
function cancelHint(job) {
  if (job.kind === 'extract') {
    if (job.mode === 'merge') {
      return '取消任务（本次新增的文件会被清理；未被覆盖的既有文件保留；本次已覆盖的同名旧文件无法恢复；重试仍会合并，目标同名文件可能被覆盖）';
    }
    return '取消任务（本次解出的文件会被清理，本次新建的目标目录会一并删除；重试会重新解压）';
  }
  if (job.kind === 'compress') {
    return '取消任务（本次未完成的归档/分卷会被清理；不会删除既有文件；重试会重新压缩，目标同名文件可能被覆盖）';
  }
  return '取消任务（已写出的文件会保留）';
}

function retryHint(job) {
  const tail = '；只预填原参数，确认后再开始，不会自动排队';
  if (job.kind === 'extract') {
    if (job.mode === 'merge') return '重试这个任务（合并到目标目录；同名文件可能被覆盖，无法撤销' + tail + '）';
    return '重试这个任务（目标已存在时合并，不删除原有文件' + tail + '）';
  }
  if (job.kind === 'compress') return '重试这个任务（按上次参数预填，确认后再开始，不会自动排队）';
  return '重试这个任务（预填原参数，确认后再开始）';
}

function jobActions(job) {
  const actions = [];
  if (job.savingPassword) return actions;
  if (job.status === 'done' && job.passwordSaveFailed) {
    actions.push(`<button class="btn ghost" data-save-password="${esc(job.id)}" title="仅重试保存密码，不重复执行任务">重试保存密码</button>`);
  }
  if (job.status === 'running' || job.status === 'queued') {
    const hint = cancelHint(job);
    actions.push(`<button class="icon-btn" data-cancel="${job.id}" title="${esc(hint)}" aria-label="${esc(hint)}">${icon('i-stop')}</button>`);
  }
  if (job.status === 'error' || job.status === 'cancelled') {
    // retryPrefill 只支持压缩/解压；其他及未知类型不显示无法兑现的入口，
    // 移除按钮照常保留。
    if (job.kind === 'compress' || job.kind === 'extract') {
      const hint = retryHint(job);
      actions.push(`<button class="btn ghost" data-retry="${job.id}" title="${esc(hint)}" aria-label="${esc(hint)}">重试</button>`);
    }
  }
  if (job.status === 'done') {
    actions.push(`<button class="icon-btn" data-reveal="${esc(job.outputs[0] || job.destPath || '')}" title="在 Finder 中显示" aria-label="在 Finder 中显示">${icon('i-reveal')}</button>`);
    if (job.kind !== 'test' && job.outputs[0]) {
      actions.push(`<button class="icon-btn" data-open="${esc(job.outputs[0])}" title="打开" aria-label="打开">${icon('i-external')}</button>`);
    }
  }
  if (job.status !== 'running' && job.status !== 'queued') {
    actions.push(`<button class="icon-btn" data-remove="${job.id}" title="从列表移除" aria-label="从列表移除，不删除磁盘文件">${icon('i-x')}</button>`);
  }
  return actions;
}

function makeJobEl(job) {
  const el = document.createElement('div');
  el.className = `job ${job.status}`;
  el.dataset.job = job.id;
  el.innerHTML = `
    <div class="job-ico"></div>
    <div class="job-main">
      <div class="job-top"><b></b><span class="pct"></span></div>
      <div class="job-sub"></div>
      <div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><i></i></div>
    </div>
    <div class="job-actions"></div>`;
  return el;
}

function setText(el, text) {
  if (el && el.textContent !== text) el.textContent = text;
}

/** True when the user is selecting text inside `el` -- skip content swaps then. */
function hasSelectionIn(el) {
  const sel = window.getSelection && window.getSelection();
  if (!sel || !sel.rangeCount || sel.isCollapsed) return false;
  return el.contains(sel.anchorNode) || el.contains(sel.focusNode);
}

function patchJobEl(el, job) {
  el.className = `job ${job.status}`;
  const pct = job.status === 'done' ? 100 : job.percent;
  const pctText = job.status === 'running' ? Math.round(pct) + '%'
    : job.status === 'done' ? '已完成'
      : job.status === 'error' ? '失败' : '已取消';
  setText(el.querySelector('.job-top b'), job.title);
  // Percentage belongs beside the title; a final state belongs with the action
  // buttons so the label and the icon share one vertical centre.
  setText(el.querySelector('.job-top .pct'), job.status === 'running' ? pctText : '');

  const ico = el.querySelector('.job-ico');
  const iconId = KIND_ICON[job.kind] || 'i-box';
  if (ico.dataset.icon !== iconId) {
    ico.innerHTML = icon(iconId);
    ico.dataset.icon = iconId;
  }

  const sub = el.querySelector('.job-sub');
  const subHtml = jobSub(job);
  if (sub.dataset.html !== subHtml && !hasSelectionIn(sub)) {
    sub.innerHTML = subHtml;
    sub.dataset.html = subHtml;
  }

  const bar = el.querySelector('.bar');
  // 结束态收起贯穿整行的进度条：完成不再是满宽绿条，失败/取消同理，
  // 状态由文字与图标承载（详见任务书 §5.3「收起长进度条」）。
  const finished = job.status === 'done' || job.status === 'error' || job.status === 'cancelled';
  bar.classList.toggle('hidden', finished);
  if (!finished) {
    bar.classList.toggle('indet', job.status === 'running' && pct < 1);
    bar.querySelector('i').style.width = `${pct}%`;
    bar.setAttribute('aria-valuenow', String(Math.round(pct)));
    bar.setAttribute('aria-valuetext', pctText);
  }
  bar.setAttribute('aria-label', job.title);

  const box = el.querySelector('.job-actions');
  const statusHtml = job.status === 'running' ? '' : `<span class="pct">${esc(pctText)}</span>`;
  const sig = statusHtml + jobActions(job).join('');
  if (box.dataset.sig !== sig) {
    box.innerHTML = sig;
    box.dataset.sig = sig;
  }
}

function historyPath(item) {
  return (item.outputs && item.outputs[0]) || item.destPath || item.srcPath || '';
}

function historyLabel(item) {
  if (item.status === 'interrupted') return '中断';
  return item.status === 'done' ? '已完成' : item.status === 'error' ? '失败' : '已取消';
}


/** 预填重开（T10）：只把原任务的参数填回界面，绝不自动提交。
 *  服务端 /api/jobs/retry-plan 返回已校验的安全参数与警告；密码永不回读。 */
async function retryPrefill(id) {
  const r = await api('/jobs/retry-plan', { id });
  if (!r.ok) { toast(r.error || '该任务没有可用的重试信息', 'err'); return; }
  const plan = r.plan || {};
  const req = plan.request || {};
  const warnings = Array.isArray(plan.warnings) ? plan.warnings.slice() : [];
  if (plan.kind === 'compress') {
    resetCompressDraft();
    const c = state.c;
    if (req.format) c.format = req.format;
    if (typeof req.level === 'number') c.level = req.level;
    if (req.method) c.method = req.method;
    c.solid = req.solid !== false;
    c.excludeMeta = req.excludeMeta !== false;
    c.encryptNames = req.encryptNames !== false;
    c.splitBytes = Number(req.splitBytes) || 0;
    c.par2 = Number(req.par2Percent) > 0;
    c.par2Pct = Number(req.par2Percent) || 5;
    c.par2Single = !!req.par2Single;
    c.dest = req.destDir || '';
    // The restored destination is the original task's own choice, not an
    // automatic default: without this, syncAutoDraftFields() below would
    // overwrite it with the source directory whenever destTouched is false.
    c.destTouched = !!req.destDir;
    c.name = req.name || '';
    c.touchedName = !!req.name;
    c.pw = '';
    const paths = Array.isArray(req.inputs) ? req.inputs : [];
    const stats = await Promise.all(paths.map(async (p) => {
      const st = await statPath(p);
      return st || { path: p, missing: true, size: 0, isDir: false };
    }));
    c.items = stats.filter(Boolean);
    bumpDraft();
    syncAutoDraftFields();
    setView('compress');
    renderCompress();
    refreshTarget();
    if (req.passwordRequired) warnings.push('原任务使用过密码，请重新输入密码后再开始');
    toast('已按上次参数预填；确认后点击「开始压缩」', 'info', 'i-retry');
  } else if (plan.kind === 'extract') {
    await loadArchive(req.path);
    if (state.x.info) {
      state.x.dest = req.destDir || state.x.dest;
      state.x.overwrite = req.overwrite || 'rename';
      state.x.autoFolder = req.autoFolder !== false;
      state.x.pw = '';
      renderExtract();
    }
    if (req.passwordRequired) warnings.push('原归档使用过密码，请重新输入密码后再开始');
    toast('已按上次参数预填；确认后点击「开始解压」', 'info', 'i-retry');
  } else {
    toast('该任务类型暂不支持预填重开', 'err');
    return;
  }
  if (warnings.length) toast(warnings.join('；'), 'info');
}

function renderHistory(list) {
  const history = state.history.slice(0, 20);
  const sig = history.map((item) => `${item.id}:${item.status}:${item.finished || ''}`).join('|');
  if (list.dataset.historySig === sig) return;
  list.dataset.historySig = sig;
  list.innerHTML = history.length ? `${history.map((item) => {
    const path = historyPath(item);
    // The right-hand column already says 已完成/失败/已取消, so the subtitle must
    // not repeat it: fall back to the archive type instead.  An interrupted
    // record carries its own explanation (which files may be incomplete).
    const interrupted = item.status === 'interrupted';
    const result = interrupted ? '应用退出时未完成 · 产物可能不完整'
      : item.result && item.result.parts > 1 ? `${item.result.parts} 个分卷`
        : item.sizeText || item.format || '—';
    const reveal = path ? `<button class="icon-btn" data-reveal="${esc(path)}" title="在 Finder 中显示" aria-label="在 Finder 中显示">${icon('i-reveal')}</button>` : '';
    const retry = (item.status === 'interrupted' && item.result && item.result.retryable)
      ? `<button class="btn ghost" data-retry="${esc(item.id)}" title="按上次参数预填，确认后再开始，不会自动排队" aria-label="按上次参数预填，确认后再开始，不会自动排队">重试</button>` : '';
    return `<div class="job history-item" data-history="${esc(item.id)}"${interrupted ? ` title="${esc(item.note || '')}"` : ''}>
      <div class="job-ico ${esc(item.status || 'done')}">${icon(KIND_ICON[item.kind] || 'i-box')}</div>
      <div class="job-main"><div class="job-top"><b>${esc(item.title || '历史任务')}</b></div>
      <div class="job-sub">${interrupted ? '' : `${esc(fmtDate(item.finished))}<span class="sep">·</span>`}${esc(result)}</div></div>
      <div class="job-actions"><span class="pct">${esc(historyLabel(item))}</span>${retry}${reveal}</div>
    </div>`;
  }).join('')}` : '';
}

function renderQueue() {
  const list = $('#q-list');
  const jobs = state.jobs;
  const showHistory = jobs.length === 0 && state.history.length > 0;
  $('#q-empty').classList.toggle('hidden', jobs.length > 0 || showHistory);
  $('#q-meta').textContent = jobs.length ? `${jobs.length} 项` : showHistory ? `${Math.min(state.history.length, 20)} 条历史` : '';
  const active = jobs.filter((j) => j.status === 'running').length;
  // The panel title has to match what is actually listed: "进行中与最近" read
  // wrong once the list was pure history.
  $('#q-title').textContent = active ? '进行中'
    : (jobs.length || state.history.length) ? '最近任务' : '任务';
  // Clearing also drops persisted history, so name the action after the rows on
  // screen. An armed confirm label must survive the next poll repaint.
  const clearBtn = $('#q-clear');
  if (!clearBtn.dataset.armed) {
    clearBtn.textContent = (!jobs.length && state.history.length) ? '清除历史' : '清理已完成';
  }
  $('#nav-count').classList.toggle('hidden', active === 0);
  $('#nav-count').textContent = String(active);

  if (showHistory) {
    [...QNODES.values()].forEach((el) => { if (el.parentNode) el.remove(); });
    QNODES.clear();
    renderHistory(list);
    return;
  }
  if (list.dataset.historySig) {
    list.innerHTML = '';
    list.dataset.historySig = '';
  }
  const seen = new Set();
  // 面板秩序（§5.3）：进行中、等待在最上，失败其次，完成沉底——已完成的
  // 任务不再抢占注意力。稳定排序保持同组内的队列顺序。
  const RANK = { running: 0, queued: 1, error: 2, cancelled: 3, done: 4 };
  queueNodeSync([...jobs].sort((a, b) => (RANK[a.status] ?? 9) - (RANK[b.status] ?? 9)), list, seen);
}

function queueNodeSync(jobs, list, seen) {
  jobs.forEach((job, i) => {
    let el = QNODES.get(job.id);
    if (!el) {
      el = makeJobEl(job);
      QNODES.set(job.id, el);
    }
    patchJobEl(el, job);
    seen.add(job.id);
    if (list.children[i] !== el) list.insertBefore(el, list.children[i] || null);
  });
  [...QNODES.keys()].forEach((id) => {
    if (!seen.has(id)) {
      const el = QNODES.get(id);
      if (el && el.parentNode) el.remove();
      QNODES.delete(id);
    }
  });
}

/** Sidebar "recent": the last three finished jobs. The rail's lower half used to
 *  be a blank column (53% empty at 764px, 64% at 982px), so it now carries the
 *  only thing worth putting there -- what just happened. */
function renderRecent() {
  const box = $('#rail-recent');
  const list = $('#rail-recent-list');
  if (!box || !list) return;
  const current = state.jobs
    .filter((j) => j.status === 'done' || j.status === 'error'
       || j.status === 'cancelled')
    .slice(0, 3);
  const done = current.length ? current : state.history.slice(0, 3);
  box.classList.toggle('hidden', done.length === 0);
  const sig = done.map((j) => `${j.id}:${j.status}:${j.finished || ''}`).join('|');
  if (list.dataset.sig === sig) return;
  list.dataset.sig = sig;
  list.innerHTML = done.map((j) => {
    const status = historyLabel(j);
    const name = String(j.title || '').replace(/^(压缩|解压|校验)\s*/, '');
    return `<button class="recent-item" data-recent="${esc(j.id)}"
              title="${esc(j.title)} · ${status}">
      <span class="recent-ico ${esc(j.status || 'done')}">${icon(KIND_ICON[j.kind] || 'i-box')}</span>
      <span class="recent-name">${esc(name)}</span>
    </button>`;
  }).join('');
}

/* ------------------------------------------------------------------ polling */
function schedulePoll(fast) {
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(pollJobs, fast ? 450 : 1600);
}
async function pollJobs() {
  // A submission can request a refresh while an older /jobs or /history is pending.
  const request = state.jobsRequest = (state.jobsRequest || 0) + 1;
  try {
    const data = await api('/jobs');
    if (request !== state.jobsRequest) return;
    const jobs = data.jobs || [];
    if (jobs.length === 0) {
      const history = await api('/history');
      if (request !== state.jobsRequest) return;
      state.history = history.history || [];
    }
    const liveIds = new Set(jobs.map((j) => j.id));
    Object.keys(state.jobStatus).forEach((id) => {
      if (!liveIds.has(id)) delete state.jobStatus[id];
    });
    // 首轮轮询只登记现状不播报；此后新出现即已终态的任务（快于轮询间隔完成，
    // 或由 Finder 服务在会话中发起）同样要提示——否则小任务的成败永远无声。
    const fresh = !state.pollBooted;
    jobs.forEach((j) => {
      const prev = state.jobStatus[j.id];
      const terminal = j.status === 'done' || j.status === 'error';
      const changed = prev ? prev !== j.status : (!fresh && terminal);
      if (changed && terminal) {
        if (j.status === 'done') {
          const extra = j.result && j.result.parts > 1 ? ` · ${j.result.parts} 个分卷` : '';
          const warning = j.passwordSaveFailed ? ' · 密码未保存，可在任务页重试' : '';
          toast(`${j.kind === 'test' ? '校验通过' : '完成'}${warning} · ${j.title.replace(/^(压缩|解压|校验) /, '')}${extra}`, warning ? 'info' : 'ok');
          native('attention');
        } else {
          // 卡片不是 live region。仅在任务首次进入错误态时通过 #toasts 播报一次。
          toast(j.error || '任务失败', 'err', null, j.id);
          native('attention');
        }
      }
      state.jobStatus[j.id] = j.status;
    });
    state.pollBooted = true;
    state.jobs = jobs;
    // The rail must follow the queue from any view -- renderQueue() only runs on
    // the task page, so calling it from there left "最近任务" stale while
    // compressing, which is exactly when it matters.
    renderRecent();
    if (state.view === 'queue') renderQueue();
    else {
      const running = jobs.filter((j) => j.status === 'running').length;
      $('#nav-count').classList.toggle('hidden', running === 0);
      $('#nav-count').textContent = String(running);
    }
    const busy = jobs.some((j) => j.status === 'running' || j.status === 'queued');
    schedulePoll(busy);
  } catch (err) {
    if (request === state.jobsRequest) schedulePoll(false);
  }
}
async function refreshJobsNow() {
  clearTimeout(state.pollTimer);
  await pollJobs();
}

function jobSubmitted(message, job = null) {
  // A tiny job may already be terminal on the first poll after launch. It is
  // ours, not a historical notification, even if the boot poll is still pending.
  if (job?.id && !state.jobStatus[job.id]) state.jobStatus[job.id] = 'queued';
  toast(message, 'info', KIND_ICON[job?.kind], job?.id || '');
  refreshJobsNow();
}

async function openSubmittedTask(id) {
  setView('queue');
  const nav = $('[data-nav="queue"]');
  nav.focus();
  if (!id) return;
  if (!QNODES.has(id)) await refreshJobsNow();
  if (state.view !== 'queue' || document.activeElement !== nav || $('.sheet-back')) return;
  const card = QNODES.get(id);
  if (!card) {
    toast('该任务已被清除或不可用', 'info');
    return;
  }
  card.tabIndex = -1;
  card.focus({ preventScroll: true });
  card.scrollIntoView({ block: 'center' });
}

/* -------------------------------------------------------------------- views */
function setView(name, { instant = false } = {}) {
  state.view = name;
  $$('.view').forEach((v) => {
    const on = v.id === 'view-' + name;
    v.classList.toggle('is-active', on);
    // Keyboard-driven switches (⌘1/2/3) happen dozens of times a day; a
    // 220ms rise there reads as lag rather than polish.
    if (on) v.classList.toggle('is-instant', instant);
  });
  $$('.nav-item[data-nav]').forEach((b) => b.classList.toggle('is-active', b.dataset.nav === name));
  const m = VIEW_META[name];
  $('#view-title').textContent = m.title;
  $('#view-sub').textContent = m.sub;
  $('#scroll').scrollTop = 0;
  if (name === 'queue') renderQueue();
  if (name === 'compress') { renderCompress(); requestAnimationFrame(() => syncSeg($('#c-format'), { instant: true })); }
  if (name === 'extract') renderExtract();
}

/* ---------------------------------------------------------------- add inputs */
async function statPath(path) {
  try {
    const r = await api('/stat', { path });
    return { path, name: baseName(path), dir: dirName(path), size: r.size, isDir: r.isDir };
  } catch (_) {
    return null;
  }
}

let compressAddChain = Promise.resolve();

function addToCompress(paths) {
  const list = (Array.isArray(paths) ? paths : []).filter(Boolean);
  if (!list.length) return Promise.resolve();
  // 多个入口（启动参数 / Finder openFiles / 拖放）可能同时进入：串行化后
  // 在 stat 返回时再与当前列表去重，避免同一路径被并发 push 两次。
  compressAddChain = compressAddChain
    .then(() => addToCompressNow(list))
    .catch(() => {});
  return compressAddChain;
}

async function addToCompressNow(paths) {
  if (!paths.length) return;
  const seen = new Set(state.c.items.map((i) => normEntry(i.path)));
  const fresh = [];
  for (const p of paths) {
    const key = normEntry(p);
    if (seen.has(key)) continue;
    seen.add(key);
    fresh.push(p);
  }
  const dup = paths.length - fresh.length;
  // 重复添加不再静默（§5.1）：明确告诉用户哪些没进来、为什么。
  if (dup > 0 && !fresh.length) {
    toast(`${paths.length === 1 ? '这个文件' : `这 ${dup} 个文件`}已在列表中`, 'info');
    return;
  }
  const stats = (await Promise.all(fresh.map(statPath))).filter(Boolean);
  // stat 期间别的入口可能已把同一路径加进来；按规范化路径再筛一次。
  const present = new Set(state.c.items.map((i) => normEntry(i.path)));
  const added = [];
  for (const st of stats) {
    const key = normEntry(st.path);
    if (present.has(key)) continue;
    present.add(key);
    added.push(st);
  }
  if (!added.length) return;
  state.c.items.push(...added);
  bumpDraft();
  if (dup > 0) toast(`已添加 ${added.length} 项 · ${dup} 项已在列表中`, 'ok');
  syncAutoDraftFields();
  setView('compress');
  renderCompress();
  refreshTarget();
  toast(`已添加 ${added.length} 项`, 'info', 'i-plus');
}

const ARCHIVE_RE = /\.(zip|7z|rar|tar|gz|tgz|bz2|xz|zst)(\.\d{3}|\.part\d+\.rar|\.r\d{2}|\.z\d{2})?$/i;

async function loadArchive(path) {
  const x = state.x;
  x.path = path;
  x.info = null;
  x.error = '';
  x.loading = true;
  x.expanded = false;
  x.dest = dirName(path);
  x.passwordVerified = false;
  x.pw = '';
  x.remember = false;
  resetArchiveDirectory();
  const archiveSeq = x.archiveSeq;
  $('#x-pw').value = '';
  $('#x-pw').type = 'password';
  setView('extract');
  renderExtract();
  try {
    const r = await api('/inspect', { path });
    if (x.archiveSeq !== archiveSeq || x.path !== path) return;
    acceptInspect(r.info);
    if (r.info.needsPassword) {
      x.error = r.info.savedPasswordUsed && !(r.info.entries || []).length
        ? SAVED_PASSWORD_ERROR : '';
      setTimeout(() => $('#x-pw').focus(), 60);
    } else if (r.info.savedPasswordUsed && r.info.encrypted
               && (r.info.entries || []).some((e) => e.encrypted && !e.isDir)) {
      // 仅数据加密归档的目录无需密码即可列出；自动套用已保存密码时要实际
      // 解密一个条目确认，不能只凭 /inspect 成功就当作已解锁。
      try {
        await api('/verify-password', { path, password: '' });
      } catch (_) {
        if (x.archiveSeq !== archiveSeq || x.path !== path) return;
        x.error = SAVED_PASSWORD_ERROR;
      }
    }
  } catch (err) {
    if (x.archiveSeq !== archiveSeq || x.path !== path) return;
    x.error = err.message;
    x.info = null;
  }
  if (x.archiveSeq !== archiveSeq || x.path !== path) return;
  x.loading = false;
  renderExtract();
}

/* ------------------------------------------------------------- drag and drop */
let dragDepth = 0;
let dragCache = null;
let peekAt = 0;
let dragSession = 0;
function resetDragSession() {
  dragSession += 1;
  dragCache = null;
  peekAt = 0;
}

// While a drag hovers, ask the native side what the system drag pasteboard
// holds. WebKit owns the drag session, so this is the only way to learn the
// real file paths — the DOM event itself is stripped of them.
async function peekDrag(force) {
  if (!NATIVE) return null;
  const session = dragSession;
  const now = Date.now();
  if (!force && now - peekAt < 250) return dragCache;   // dragover fires ~60x/s
  peekAt = now;
  try {
    const r = await native('dragPaths', {});
    if (session !== dragSession) return null;
    const paths = r && Array.isArray(r.paths) ? r.paths : [];
    if (paths.length) dragCache = paths;
  } catch (_) { /* keep whatever we had */ }
  return session === dragSession ? dragCache : null;
}

function dragPaths(dt) {
  const out = [];
  const raw = (dt.getData('text/uri-list') || '') + '\n' + (dt.getData('text/plain') || '');
  raw.split(/\r?\n/).forEach((line) => {
    const l = line.trim();
    if (!l || l.startsWith('#')) return;
    if (l.startsWith('file://')) {
      let p = l.replace(/^file:\/\/(localhost)?/, '');
      try { p = decodeURIComponent(p); } catch (_) { /* keep */ }
      if (p && out.indexOf(p) < 0) out.push(p);
    }
  });
  return out;
}
// Use the same list for preview, consent and submission. If the first volume
// is explicitly selected, don't schedule its other parts as separate jobs.
function archiveSelection(paths) {
  const unique = new Set(paths.filter((p) => ARCHIVE_RE.test(p)));
  return [...unique].filter((p) => {
    const first = p.replace(/(\.part)(\d+)(\.rar)$/i, (_, prefix, n, suffix) =>
      prefix + '1'.padStart(n.length, '0') + suffix).replace(/\.\d{3}$/, '.001');
    const unpadded = first.replace(/(\.part)0+1(\.rar)$/i, '$11$2');
    return !((first !== p && unique.has(first)) || (unpadded !== p && unique.has(unpadded)));
  });
}

function wireDragDrop() {
  const overlay = $('#drag-overlay');
  const show = (n, paths) => {
    overlay.classList.add('on');
    const title = overlay.querySelector('b');
    const count = $('#drag-count');
    if (state.view !== 'extract') {
      title.textContent = '松手加入压缩列表';
      count.textContent = n ? `${n} 项将加入压缩列表` : '文件和文件夹将加入压缩列表';
      return;
    }
    const known = Array.isArray(paths) && paths.length ? paths : null;
    if (!known) {
      // Only the count is available: do not claim to have identified a ZIP.
      title.textContent = '松手打开所选项目';
      count.textContent = '多个压缩包将先确认再解压；否则打开识别出的压缩包或第一项';
      return;
    }
    const archives = archiveSelection(known);
    if (archives.length > 1) {
      title.textContent = '松手确认批量解压';
      count.textContent = `识别出 ${archives.length} 个压缩包，确认后才会开始`;
    } else if (archives.length) {
      title.textContent = '松手打开压缩包';
      count.textContent = `仅打开一项，将打开 ${baseName(archives[0])}`;
    } else {
      title.textContent = '松手打开文件';
      count.textContent = `仅打开一项；未识别出压缩包，将尝试打开 ${baseName(known[0])}`;
    }
  };
  const hide = () => { dragDepth = 0; resetDragSession(); overlay.classList.remove('on'); };

  // Peek through the bridge and keep the overlay count honest — WebKit strips
  // the file list from the DOM event, so its own count is usually zero.
  const peek = async (force) => {
    const session = dragSession;
    const paths = await peekDrag(force);
    if (session === dragSession && paths && paths.length && dragDepth) show(paths.length, paths);
    return paths;
  };

  // Drop is handled natively: WebKit never hands local file paths to an
  // http:// page, so AppKit collects them and calls these hooks instead.
  window.__arcaDragEnter = (n, paths) => {
    resetDragSession();
    dragDepth = 1;
    show(Number(n) || 0, Array.isArray(paths) ? paths : null);
  };
  window.__arcaDragLeave = () => hide();
  window.__arcaDrop = (paths) => {
    hide();
    if (Array.isArray(paths) && paths.length) ingest(paths);
  };

  // Fallback for when the page runs in a browser (development, screenshots).
  window.addEventListener('dragenter', (e) => {
    if (!e.dataTransfer || !Array.from(e.dataTransfer.types).includes('Files')) return;
    e.preventDefault();
    if (!dragDepth) resetDragSession();
    dragDepth += 1;
    show(e.dataTransfer.items ? e.dataTransfer.items.length : 0, null);
    peek(true);
  });
  window.addEventListener('dragover', (e) => {
    if (!e.dataTransfer || !Array.from(e.dataTransfer.types).includes('Files')) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
    peek();
  });
  window.addEventListener('dragleave', (e) => {
    if (e.relatedTarget === null) hide();
    else { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) hide(); }
  });
  window.addEventListener('drop', async (e) => {
    e.preventDefault();
    const session = dragSession;
    const own = dragPaths(e.dataTransfer);
    const paths = own.length ? own : (dragCache || await peekDrag(true) || []);
    if (session !== dragSession) return;
    hide();
    if (!paths.length) {
      toast('拖入的文件无法读取，请改用「选择文件」按钮', 'err');
      return;
    }
    await ingest(paths);
  });
}

let lastIngest = { key: '', at: 0 };
async function ingest(paths) {
  if (!paths || !paths.length) return;
  // Native shim and the DOM fallback can both report the same drop.
  const key = paths.join('\u0000');
  const now = Date.now();
  if (key === lastIngest.key && now - lastIngest.at < 800) return;
  if (state.view === 'extract') {
    const archives = archiveSelection(paths);
    // Only accepted drops own the native/DOM deduplication window.
    if (archives.length <= 1 || !pendingBatch) lastIngest = { key, at: now };
    if (archives.length > 1) return startBatch(archives, paths.length);
    return loadArchive(archives[0] || paths[0]);
  }
  lastIngest = { key, at: now };
  if (state.view === 'queue') setView('compress');
  return addToCompress(paths);
}

/* ------------------------------------------------------------------- actions */
async function startCompress() {
  const c = state.c;
  if (!c.items.length || c.busy) return;
  const name = ($('#c-name').value || defaultArchiveName()).trim();
  if (!name) { toast('请填写归档名称', 'err'); return; }
  // Snapshot the submitted draft: the response is applied only to this exact
  // generation, so edits made while it is in flight cannot be wiped later.
  const snapshot = {
    version: c.draftVersion,
    paths: c.items.map((i) => i.path),
    name,
    dest: c.dest || dirName(c.items[0].path),
    nameRev: c.nameRev,
    destRev: c.destRev,
  };
  c.busy = true;
  $('#c-start').disabled = true;
  $('#c-outhint').textContent = '正在创建…';
  try {
    const r = await api('/compress', {
      inputs: snapshot.paths,
      name: snapshot.name,
      destDir: snapshot.dest,
      format: c.format,
      level: c.level,
      method: c.method,
      splitBytes: c.splitBytes,
      password: c.pw,
      encryptNames: c.encryptNames,
      excludeMeta: c.excludeMeta,
      solid: c.solid,
      par2Percent: c.par2 ? c.par2Pct : 0,
      par2Single: c.par2 && !!c.par2Single,
    });
    // Accepted: this draft is no longer "待压缩".  A failed request keeps it.
    settleSubmittedDraft(snapshot);
    c.busy = false;
    renderCompress();
    jobSubmitted(`开始压缩 · ${baseName(r.target)}`, r.job);
  } catch (err) {
    toast(err.message, 'err');
    c.busy = false;
    renderCompress();
    refreshTarget();
  }
}

const SAVED_PASSWORD_ERROR = '已保存的密码未能解锁此归档，请重新输入';
/** 密码错误/缺失：复位旧密码上下文、显示横幅并把焦点放回密码框。 */
function showPasswordError(message) {
  const x = state.x;
  resetPasswordContextView(x);
  if (!message || message === '密码不正确，或该文件已损坏') {
    x.error = x.info?.savedPasswordUsed ? SAVED_PASSWORD_ERROR
      : x.passwordVerified ? '新密码未通过验证，请重新输入' : '密码不正确，请重新输入';
  } else x.error = message;
  // Give VoiceOver time to process secure field selection before speaking.
  const error = x.passwordAlert = x.error;
  const { archiveSeq, passwordRevision } = x;
  clearTimeout(x.passwordAlertTimer);
  setStatusText('#x-error-live', '');
  renderExtract();
  const box = $('#x-pw');
  if (box) { box.focus(); box.select(); }
  x.passwordAlertTimer = setTimeout(() => {
    if (state.x === x && state.view === 'extract' && x.archiveSeq === archiveSeq
        && x.passwordRevision === passwordRevision && x.passwordAlert === error
        && x.error === error && !$('.sheet-back')) setStatusText('#x-error-live', error);
  }, 400);
}

/** 加密归档在入队前先确认密码：避免先弹“开始解压”成功提示、再变成失败任务。 */
async function confirmPasswordForAction() {
  const x = state.x;
  const revision = x.passwordRevision;
  const seq = x.archiveSeq;
  const current = () => x.archiveSeq === seq && x.passwordRevision === revision;
  if (!x.info || !(x.info.needsPassword || x.info.encrypted)) return true;
  if (!x.pw && !x.info.savedPasswordUsed) {
    showPasswordError('请输入密码');
    return false;
  }
  try {
    await api('/verify-password', { path: x.path, password: x.pw });
    if (!current()) return false;
    if (x.error) {
      x.error = '';
      renderExtract();
    }
    return true;
  } catch (err) {
    if (!current()) return false;
    showPasswordError(err.message || '密码不正确，或该文件已损坏');
    return false;
  }
}

// Shared guard for clicks, menu commands and keyboard shortcuts, through enqueue.
async function runArchiveAction(action) {
  const x = state.x;
  if (x.loading || x.actionPending || $('#x-verify').disabled) return;
  x.actionPending = true;
  const actions = $('#x-panel .actionbar');
  actions.setAttribute('aria-busy', 'true');
  try { await action(); } finally {
    x.actionPending = false;
    actions.removeAttribute('aria-busy');
  }
}
function startExtract(onExists) {
  return runArchiveAction(() => submitExtract(onExists));
}
async function submitExtract(onExists) {
  const x = state.x;
  if (!x.path || !x.info) return;
  // 冲突选择仅对发起它的归档、选择和输出配置有效。原生打开、拖放或
  // 目标选择器返回都可能在等待响应或确认期间切换上下文。
  const { archiveSeq, path, intentRev, passwordRevision, remember, dest, autoFolder, overwrite } = x;
  const current = () => state.x === x && x.archiveSeq === archiveSeq && x.path === path
    && x.intentRev === intentRev && x.passwordRevision === passwordRevision && x.remember === remember
    && x.dest === dest && x.autoFolder === autoFolder && x.overwrite === overwrite;
  // Click handlers pass the MouseEvent here; only the two explicit choices
  // from the decision dialog are meaningful to the server.
  const choice = onExists === 'rename' || onExists === 'merge' ? onExists : '';
  if (x.selSupported && x.busy) return;
  // selectionPayload() 不再触发网络或物化：预检已保证数据完整。
  // 缺少完整层级属内部不变式违例，不是提交后再次拒绝。
  let entries;
  try {
    entries = selectionPayload();
  } catch (_) {
    toast('选择状态不完整，请重新选择', 'err');
    return;
  }
  if (x.selSupported && entries && entries.length === 0) return;
  // D2-2：UI 提交前拒绝超 1000 条（服务端 _MAX_PARTIAL_ENTRIES 同样会 400）。
  if (entries && entries.length > 1000) {
    toast(`一次最多选择 1000 个条目（当前 ${entries.length} 个）；可改选整个目录以整棵子树下发`, 'err');
    return;
  }
  // 加密归档先验证密码再入队，避免“已开始”成功提示随后变成失败任务。
  if (!(await confirmPasswordForAction()) || !current()) return;
  try {
    const r = await api('/extract', {
      path: x.path,
      password: x.pw,
      remember: x.remember,
      info: x.info,
      destDir: x.dest || dirName(x.path),
      autoFolder: x.autoFolder,
      overwrite: x.overwrite,
      ...(entries ? { entries } : {}),
      ...(choice ? { onExists: choice } : {}),
    });
    jobSubmitted(entries
      ? `开始解压选中 ${entries.length} 项到 ${baseName(r.dest)}`
      : `开始解压到 ${baseName(r.dest)}`, r.job);
  } catch (err) {
    if (!current()) return;
    const data = (err && err.data) || {};
    if (data.code === 'exists') {
      askExists(data, current);
      return;
    }
    if (askRecovery(data, current)) return;
    toast(err.message, 'err');
  }
}

/** "That folder is already there": merge, make a copy, or stop.  The old flow
 * silently produced 包 2, 包 3 … and people never knew which copy was current. */
function askExists(data, current) {
  const destName = baseName(data.dest || '');
  askChoice({
    title: `「${destName}」已存在`,
    body: '目标位置已有同名文件夹。合并会把新文件解压进去（按当前覆盖规则处理重名）；'
      + '新建副本会解压到「' + (data.suggestion ? baseName(data.suggestion) : '新文件夹') + '」。',
    actions: [
      { label: '取消', kind: 'quiet', value: null },
      { label: '新建副本', kind: 'ghost', value: 'rename' },
      { label: '合并', kind: 'primary', value: 'merge' },
    ],
  }).then((choice) => {
    if (!current()) return;
    if (choice) startExtract(choice);
    else restoreExtractFocus();
  });
}

// WKWebView 鼠标点按钮后可能只有 BODY 处于焦点。弹窗关闭后只补缺失的焦点，
// 不覆盖键盘发起者、其他弹窗或已切换的页面。
function restoreExtractFocus() {
  if (state.view !== 'extract' || document.activeElement !== document.body || $('.sheet-back')) return;
  const start = $('#x-start');
  if (start && !start.disabled) start.focus({ preventScroll: true });
}

/** Submit-time destination problem: explain the specific cause, name the
 * target path, and offer only actions that can actually succeed.  A merge is
 * never offered for a file/dir type conflict. */
function askRecovery(data, current) {
  const code = data && data.code;
  if (!code || code === 'exists') return false;
  const known = ['dest_type', 'dest_changed', 'permission', 'read_only',
    'no_space', 'dest_uncreatable', 'path_missing', 'not_dir', 'is_dir',
    'type_conflict'];
  if (known.indexOf(code) < 0) return false;
  const title = code === 'dest_type' || code === 'type_conflict' ? '目标位置已有同名文件'
    : code === 'dest_changed' ? '目标位置已发生变化'
      : code === 'permission' || code === 'read_only' ? '目标位置不可写'
        : code === 'no_space' ? '磁盘空间不足'
          : '无法创建解压目录';
  const target = data.target || data.dest || '';
  const parts = [data.error || '无法解压到这个位置。'];
  if (data.recovery) parts.push(data.recovery);
  if (target) parts.push(`目标位置：${shortPath(target)}`);
  const actions = [
    { label: '取消', kind: 'quiet', value: null },
    { label: '更换位置', kind: 'ghost', value: 'change' },
  ];
  if (code === 'dest_type' && data.suggestion) {
    actions.push({ label: '另建名称', kind: 'primary', value: 'rename' });
  }
  askChoice({ title, body: parts.join(' '), actions }).then(async (picked) => {
    if (!current()) return;
    if (!picked) { restoreExtractFocus(); return; }
    if (picked === 'rename') { startExtract('rename'); return; }
    if (picked !== 'change') return;
    const paths = await pick('dest', {
      title: '选择解压位置',
      dir: state.x.dest || dirName(state.x.path),
    });
    if (!paths.length || !current()) return;
    state.x.dest = paths[0];
    renderExtract();
    const dest = $('#x-dest');
    if (dest) dest.focus();
  });
  return true;
}

function testArchive() { return runArchiveAction(submitTest); }
async function submitTest() {
  const x = state.x;
  if (!x.path) return;
  if (!(await confirmPasswordForAction())) return;
  try {
    const r = await api('/test', { path: x.path, password: x.pw, remember: x.remember, info: x.info });
    jobSubmitted('开始校验整个归档', r.job);
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ------------------------------------------------------- recovery records */
// PAR2 verification is a long job (it re-reads every byte), so it goes through
// the same queue as everything else instead of blocking the dialog.
async function runPar2(path, action) {
  if (!path) return;
  try {
    const r = await api(`/par2/${action}`, { path });
    jobSubmitted(action === 'repair' ? '开始 PAR2 修复' : '开始 PAR2 校验', r.job);
  } catch (err) {
    toast(err.message, 'err');
  }
}

// `count` is the number of .par2 files found next to the archive; zero means
// the action would only fail, so the whole group is hidden.
function par2Menu(path, count) {
  if (!count) return [];
  const verify = { label: '校验恢复记录', icon: 'i-check-circle',
    action: () => runPar2(path, 'verify') };
  if (!state.meta?.par2?.available) {
    verify.disabled = true;
    verify.title = '缺少 par2 组件';
  }
  return [
    verify,
    { label: '修复损坏的文件', icon: 'i-refresh', danger: true,
      disabled: !state.meta?.par2?.available,
      action: () => runPar2(path, 'repair') },
  ];
}

// Appends a separator plus the recovery items when the archive actually has
// them, so menus that do not offer recovery stay exactly as before.
function withPar2(items, path, count) {
  const extra = par2Menu(path, count);
  if (!extra.length) return items;
  if (items.length) items.push({ sep: true });
  items.push(...extra);
  return items;
}

/* -------------------------------------------------------------- window drag */
// The window has a full-size web view, so WebKit owns every mouse-down and the
// title bar can no longer move it. The native side therefore keeps an
// invisible strip over the header and needs two things from the page: where
// that header is, and which controls sit inside it (those must keep falling
// through to the page, or the header buttons go dead).
function reportDragRegion() {
  const header = document.querySelector('.topbar');
  if (!NATIVE || !header) return;
  // The strip spans the whole top band, not just the header: the empty space
  // above the sidebar is where a normal title bar would be, and that is what
  // people reach for. The brand sits in that band, so it is reported as a hole
  // and keeps behaving like a normal, non-draggable element.
  // A menu or the settings sheet can sit inside that band, and the native
  // strip would swallow clicks meant for them. Collapse it to nothing while
  // any overlay is up; the page reports again when it closes.
  const overlay = document.querySelector('.menu, .sheet-back');
  const band = overlay ? 0 : Math.round(header.getBoundingClientRect().bottom);
  const holes = [];
  document.querySelectorAll('.brand, .top-actions, button, input, a, [data-no-drag]')
    .forEach((el) => {
      const b = el.getBoundingClientRect();
      if (b.width > 0 && b.height > 0 && b.top < band && b.bottom > 0) {
        holes.push([Math.round(b.left), Math.round(b.top),
                    Math.round(b.width), Math.round(b.height)]);
      }
    });
  native('dragRegion', {
    rect: [0, 0, Math.round(window.innerWidth), band],
    holes,
  });
}

/* ------------------------------------------------------------ clipboard glue */
async function copyText(text) {
  if (NATIVE) {
    const r = await native('copy', { text });
    return !!(r && r.ok);
  }
  try { await navigator.clipboard.writeText(text); return true; }
  catch (_) { return false; }
}

async function copyPaths(paths) {
  const list = (paths || []).filter(Boolean);
  if (!list.length) return;
  const ok = await copyText(list.join('\n'));
  if (!ok) { toast('无法写入剪贴板', 'err'); return; }
  toast(list.length > 1 ? `已拷贝 ${list.length} 条路径` : '已拷贝路径', 'info', 'i-copy');
}

/** Files sitting on the general pasteboard — "paste" from Finder, in effect. */
async function clipboardFiles() {
  if (!NATIVE) return [];
  const r = await native('clipPaths', {});
  return (r && Array.isArray(r.paths)) ? r.paths : [];
}

// A menu must appear on the same tick as the click, so the pasteboard is read
// ahead of time and the cached count is what the item shows. The count is
// decoration only — the item stays enabled, because a stale cache must never
// stop the user from pasting what they copied a second ago.
let clipCache = null;
async function refreshClipCache() {
  try { clipCache = await clipboardFiles(); } catch (_) { clipCache = null; }
  return clipCache || [];
}

async function pasteFromClipboard() {
  const paths = await refreshClipCache();
  if (!paths.length) { toast('剪贴板里没有文件', 'info', 'i-clipboard'); return; }
  await addToCompress(paths);
}

/* --------------------------------------------------------------- list ops */
function clearCompressList() {
  if (!state.c.items.length) return;
  resetCompressDraft();
  renderCompress();
  refreshTarget();
}

function removeCompressItem(idx) {
  if (!state.c.items[idx]) return;
  state.c.items.splice(idx, 1);
  bumpDraft();
  syncAutoDraftFields();
  renderCompress();
  refreshTarget();
}

async function cancelJob(id) {
  await api('/job/cancel', { id });
  refreshJobsNow();
}

async function removeJob(id) {
  await api('/job/remove', { id });
  refreshJobsNow();
}

/** Re-run a finished compression with the exact same inputs. */
async function recompress(job) {
  const inputs = (job.inputs || []).filter(Boolean);
  if (!inputs.length) { toast('原始文件列表已不可用', 'err'); return; }
  // A recompress is a brand-new draft: neither the unrelated draft nor its
  // destination may leak into it.
  setView('compress');
  resetCompressDraft();
  renderCompress();
  await addToCompress(inputs);
}

/** Extract to a directory picked on the spot, then start right away. */
async function extractTo() {
  const x = state.x;
  if (!x.path || !x.info) return;
  const paths = await pick('dest', { title: '解压到…', dir: x.dest || dirName(x.path) });
  if (!paths.length) return;
  x.dest = paths[0];
  renderExtract();
  startExtract();
}

/* ------------------------------------------------------------- context menu */
function menuCompressRow(idx) {
  const it = state.c.items[idx];
  if (!it) return null;
  return [
    { label: '开始压缩', icon: 'i-compress', kbd: '⌘↵', action: startCompress },
    { label: '仅压缩此项', disabled: state.c.items.length === 1, action: () => {
        state.c.items = [it];
        state.c.touchedName = false;
        state.c.name = '';
        bumpDraft();
        syncAutoDraftFields();
        renderCompress();
        refreshTarget();
      } },
    { sep: true },
    { label: '在 Finder 中显示', icon: 'i-folder', action: () => native('reveal', { path: it.path }) },
    { label: '拷贝路径', icon: 'i-copy', action: () => copyPaths([it.path]) },
    { sep: true },
    { label: '从列表移除', icon: 'i-x', danger: true, action: () => removeCompressItem(idx) },
    { label: '清空列表', icon: 'i-trash', danger: true, action: clearCompressList },
  ];
}

/* ------------------------------------------------------- update shortcuts */
// Three menus offer the same update entry points; keeping them in one place
// stops the wording and the availability rules from drifting apart.
async function checkEngineNow() {
  const info = await checkEngineUpdate({ refresh: true, verbose: true });
  if (!info) return;
  if (!info.ok) { toast(info.error || '检查更新失败', 'err'); return; }
  if (info.available) openEngineUpdate(info);
  else toast(`已是最新版本 7-Zip ${info.latest || info.current}`, 'ok');
}

function updateItems() {
  const items = [{ label: '检查引擎更新…', icon: 'i-refresh', action: checkEngineNow }];
  const comps = (state.meta?.components || []).filter((c) => c.id !== '7zz');
  if (comps.length) {
    items.push({ label: '检查组件更新…', icon: 'i-layers',
      action: () => openSettings('#set-components') });
  }
  return items;
}

function menuCompressBlank() {
  const n = (clipCache || []).length;
  return [
    { label: '添加文件…', icon: 'i-plus', kbd: '⌘O', action: () => $('#c-pick').click() },
    { label: '添加文件夹…', icon: 'i-folder',
      action: async () => addToCompress(await pick('folder', { prompt: '添加' })) },
    { label: n ? `从剪贴板添加 ${n} 项` : '从剪贴板添加',
      icon: 'i-clipboard', action: pasteFromClipboard },
    { sep: true },
    { label: '清空列表', icon: 'i-trash', danger: true,
      disabled: !state.c.items.length, action: clearCompressList },
    ...updateItems(),
    { label: '设置…', icon: 'i-gear', action: openSettings },
  ];
}

function menuExtractRow(entry) {
  const x = state.x;
  return withPar2([
    { label: '拷贝条目名称', icon: 'i-copy', action: () => copyPaths([entry]) },
    { sep: true },
    { label: '在 Finder 中显示压缩包', icon: 'i-folder', action: () => native('reveal', { path: x.path }) },
    { label: '拷贝压缩包路径', icon: 'i-file', action: () => copyPaths([x.path]) },
    { sep: true },
    { label: '解压到…', icon: 'i-extract', disabled: !!x.error, action: extractTo },
    { label: '校验整个归档', icon: 'i-check-circle', action: testArchive },
  ], x.path, x.info && x.info.par2Files);
}

function menuExtractBlank() {
  const x = state.x;
  if (!x.path) {
    return [
      { label: '选择压缩包…', icon: 'i-plus', kbd: '⌘O', action: () => $('#x-pick').click() },
      { label: '压缩文件', icon: 'i-compress', action: () => setView('compress') },
      { sep: true },
      { label: '设置…', icon: 'i-gear', action: openSettings },
    ];
  }
  const ready = !!x.info && !x.error;
  return withPar2([
    { label: '开始解压', icon: 'i-extract', kbd: '⌘↵', disabled: !ready, action: startExtract },
    { label: '解压到…', icon: 'i-folder', disabled: !ready, action: extractTo },
    { label: '校验整个归档', icon: 'i-check-circle', disabled: !x.info, action: testArchive },
    { sep: true },
    { label: '在 Finder 中显示压缩包', icon: 'i-folder', action: () => native('reveal', { path: x.path }) },
    { label: '拷贝压缩包路径', icon: 'i-copy', action: () => copyPaths([x.path]) },
    { sep: true },
    { label: '更换压缩包…', icon: 'i-refresh', action: () => $('#x-change').click() },
  ], x.path, x.info && x.info.par2Files);
}

function menuJob(job) {
  if (!job || !job.id) return null;
  const live = job.status === 'running' || job.status === 'queued';
  const done = job.status === 'done';
  const target = (job.outputs && job.outputs[0]) || job.destPath || '';
  const items = [];

  if (live && !job.savingPassword) {
    items.push({ label: '取消任务', icon: 'i-stop', danger: true, action: () => cancelJob(job.id) });
  }
  if (done && target) {
    items.push(
      { label: '在 Finder 中显示', icon: 'i-folder', action: () => native('reveal', { path: target }) },
      { label: job.kind === 'extract' ? '打开所在位置' : '打开归档', icon: 'i-external',
        action: () => native('open', { path: target }) },
      { label: '拷贝路径', icon: 'i-copy', action: () => copyPaths([target]) },
    );
  }
  if (job.status === 'error') {
    items.push({ label: '拷贝错误信息', icon: 'i-copy', action: () => copyPaths([job.error || '']) });
  }

  const redo = [];
  if (job.kind === 'compress' && (job.inputs || []).length) {
    redo.push({ label: '再次压缩这些文件', icon: 'i-refresh', action: () => recompress(job) });
  }
  if (job.kind === 'extract' && job.srcPath) {
    redo.push({ label: '再次解压', icon: 'i-refresh', action: () => loadArchive(job.srcPath) });
  }
  if ((job.kind === 'test' || job.kind === 'par2') && job.srcPath) {
    redo.push({ label: '再次校验', icon: 'i-refresh', action: async () => {
      try {
        const r = await api(job.kind === 'par2' ? '/par2/verify' : '/test', { path: job.srcPath });
        jobSubmitted('开始再次校验', r.job);
      } catch (err) { toast(err.message, 'err'); }
    } });
  }
  if (redo.length) {
    if (items.length) items.push({ sep: true });
    items.push(...redo);
  }
  // Recovery actions belong to finished jobs that produced or used .par2 files,
  // otherwise the menu would offer a repair that has nothing to repair from.
  const hasRecov = done && target && (job.kind === 'par2'
    || (job.result && (job.result.par2 || job.result.recoveryFiles)));
  if (hasRecov) {
    if (items.length) items.push({ sep: true });
    items.push(...par2Menu(job.srcPath || target, 1));
  }
  if (!live) {
    if (items.length) items.push({ sep: true });
    items.push({ label: '从列表移除', icon: 'i-x', danger: true, action: () => removeJob(job.id) });
  }
  return items;
}

function menuQueueBlank() {
  const finished = state.jobs.filter((j) => j.status !== 'running' && j.status !== 'queued').length;
  // The endpoint clears the persisted history too, so count it — otherwise the
  // entry reads "disabled" while the list still shows history rows.
  const records = finished + (state.jobs.length ? 0 : state.history.length);
  return [
    { label: '刷新任务列表', icon: 'i-refresh', action: refreshJobsNow },
    { label: records ? `清理已完成（${records}）` : '清理已完成', icon: 'i-trash',
      disabled: !records,
      action: async () => { await api('/jobs/clear', {}); refreshJobsNow(); } },
    { sep: true },
    { label: '压缩文件', icon: 'i-compress', action: () => setView('compress') },
    ...updateItems(),
    { label: '设置…', icon: 'i-gear', action: openSettings },
  ];
}

function menuGlobal() {
  const mode = state.settings.appearance || 'system';
  return [
    { label: '压缩文件', icon: 'i-compress', action: () => setView('compress') },
    { label: '解压压缩包', icon: 'i-extract', action: () => setView('extract') },
    { sep: true },
    { label: '外观：自动', checked: mode === 'system', action: () => setAppearance('system') },
    { label: '外观：浅色', checked: mode === 'light', action: () => setAppearance('light') },
    { label: '外观：深色', checked: mode === 'dark', action: () => setAppearance('dark') },
    { sep: true },
    ...updateItems(),
    { label: '设置…', icon: 'i-gear', action: openSettings },
  ];
}

function wireContextMenu() {
  const MENU = window.ArcaMenu;
  if (!MENU) return;

  // Everything below runs synchronously: the menu has to be on screen in the
  // same frame as the click, so nothing in this path may await the bridge.
  document.addEventListener('contextmenu', (e) => {
    const t = e.target;
    if (!(t instanceof Element) || t.closest('.menu')) return;
    // Text fields keep the system menu: it is the only way to reach
    // Copy / Paste / Look Up inside the password and name inputs.
    if (t.closest('input, textarea, select, [contenteditable="true"]')) return;
    e.preventDefault();

    let items = null;
    const row = t.closest('#c-list .file-row');
    const jobEl = t.closest('.job[data-job]');
    const entryRow = t.closest('#x-table tr[data-entry]');

    if (row) items = menuCompressRow(Number(row.dataset.idx));
    else if (jobEl) items = menuJob(state.jobs.find((j) => j.id === jobEl.dataset.job));
    else if (entryRow) items = menuExtractRow(entryRow.dataset.entry);
    else if (t.closest('.rail, .topbar')) items = menuGlobal();
    else if (state.view === 'compress') items = menuCompressBlank();
    else if (state.view === 'extract') items = menuExtractBlank();
    else if (state.view === 'queue') items = menuQueueBlank();
    else items = menuGlobal();

    if (items && items.length) MENU.open({ x: e.clientX, y: e.clientY, items });
    // Keep the paste count current for the next open.
    refreshClipCache();
  });
}

/* ------------------------------------------------- Finder / 默认打开方式 */
/** What the Finder service an the 打开方式 association look like right now. */
async function loadIntegration() {
  try {
    const r = await api('/integration');
    state.integration = r;
    return r;
  } catch (err) {
    return null;
  }
}

/** Requests that arrive from outside the window: Finder 服务、打开方式、
 *  双击、拖到 Dock 图标。 它们先落在一个队列里（冷启动时页面还没加载完，
 *  直接 eval JS 会丢），这里定时取走并执行。 */
async function pollInbox() {
  if (pollInbox.busy) return;
  pollInbox.busy = true;
  try {
    const r = await api('/inbox');
    for (const item of (r.items || [])) await handleInbox(item);
  } catch (_) {
    /* shutting down, or a stale page during reload */
  }
  pollInbox.busy = false;
}
pollInbox.busy = false;

async function handleInbox(item) {
  const paths = (item.paths || []).filter(Boolean);
  if (!paths.length) return;
  if (item.action === 'compress') {
    const fmt = state.settings.serviceFormat;
    if (fmt && fmt !== state.c.format) {
      state.c.format = fmt;
      renderCompress();
    }
    await addToCompress(paths);
    if (state.settings.serviceAutoStart === false) {
      toast(`已加入压缩列表 · ${paths.length} 项`, 'info', 'i-plus');
      return;
    }
    await startCompress();
    return;
  }
  const arch = archiveSelection(paths);
  if (!arch.length) { toast('选中的项目里没有压缩包', 'err'); return; }
  if (arch.length === 1) {
    if (state.x.path === arch[0] && state.x.info) { setView('extract'); return; }
    await loadArchive(arch[0]);
    toast('来自 Finder · ' + baseName(arch[0]), 'ok', 'i-extract');
    return;
  }
  return startBatch(arch, paths.length);
}

let pendingBatch = null;
async function startBatch(archives, inputCount) {
  // A second native gesture or Finder delivery must not stack another
  // confirmation over the active one or reuse the previous user's decision.
  if (pendingBatch) {
    toast('请先完成当前批量操作，再重新选择压缩包', 'info');
    return;
  }
  pendingBatch = archives;
  try {
    const options = await askBatch(archives, inputCount - archives.length);
    if (options) await submitBatch(archives, options);
  } finally {
    pendingBatch = null;
  }
}

async function submitBatch(arch, { dest, autoFolder, overwrite }) {
  // A failed extraction cannot undo replacements in a shared directory.
  if (!autoFolder && overwrite !== 'skip') overwrite = 'rename';
  let started = 0;
  const failed = [];
  for (const p of arch) {
    try {
      await api('/extract', { path: p, destDir: dest || dirName(p), autoFolder, overwrite,
                              ...(autoFolder ? { onExists: 'rename' } : {}) });
      started += 1;
    } catch (err) {
      failed.push(`${baseName(p)}：${err.message}`);
    }
  }
  if (failed.length) {
    await askChoice({ title: `已提交 ${started} 项，${failed.length} 项未提交`,
      body: failed.slice(0, 3).map((line) => midEllipsis(line, 80)).join('；')
        + (failed.length > 3 ? `；另有 ${failed.length - 3} 项未提交` : ''),
      actions: [{ label: '好', kind: 'primary', value: true }] });
  }
  if (started) jobSubmitted(`已提交 ${started} 个解压任务`);
}

window.arcaInbox = pollInbox;

/* -------------------------------------------------------------------- modals */
const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** A sheet is `aria-modal`, so Tab must stay inside it and the page behind it
 * must go inert -- otherwise the keyboard walks into controls the user cannot
 * see, and after Esc the focus is gone.  Returns the restore function. */
function modalize(back) {
  const shell = document.querySelector('.shell');
  const opener = document.activeElement;
  // Sheets stack (settings → update dialog → ...).  Only the top sheet may be
  // exposed as a modal dialog: everything underneath gets inert + aria-hidden
  // and loses aria-modal, so a screen reader cannot wander into the old layer.
  const saved = [...document.querySelectorAll('.sheet-back')]
    .filter((el) => el !== back)
    .map((el) => ({
      el,
      inert: el.inert,
      ariaHidden: el.getAttribute('aria-hidden'),
      modals: [...el.querySelectorAll('[aria-modal]')].map((d) => [d, d.getAttribute('aria-modal')]),
    }));
  if (shell && 'inert' in shell) shell.inert = true;
  for (const s of saved) {
    if ('inert' in s.el) s.el.inert = true;
    s.el.setAttribute('aria-hidden', 'true');
    for (const [dialog] of s.modals) dialog.removeAttribute('aria-modal');
  }
  const onKey = (e) => {
    if (e.key !== 'Tab') return;
    const items = [...back.querySelectorAll(FOCUSABLE)]
      .filter((el) => el.offsetParent !== null);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  back.addEventListener('keydown', onKey);
  const firstFocus = back.querySelector(FOCUSABLE);
  (firstFocus || back).focus({ preventScroll: true });
  return () => {
    back.removeEventListener('keydown', onKey);
    // Restore only layers that are still on screen; an async close may have
    // removed one underneath while this sheet was open.
    for (const s of saved) {
      if (!s.el.isConnected) continue;
      if ('inert' in s.el) s.el.inert = s.inert;
      if (s.ariaHidden === null) s.el.removeAttribute('aria-hidden');
      else s.el.setAttribute('aria-hidden', s.ariaHidden);
      for (const [dialog, value] of s.modals) {
        if (dialog.isConnected && value !== null) dialog.setAttribute('aria-modal', value);
      }
    }
    /**
     * Sheets stack (settings → update dialog). Removing the top one must not
     * re-enable the shell or drop focus while a sheet underneath is still up.
     */
    const underneath = [...document.querySelectorAll('.sheet-back')].filter((el) => el !== back && el.isConnected);
    if (shell && 'inert' in shell) shell.inert = underneath.length > 0;
    if (opener && opener.isConnected && opener.focus) opener.focus({ preventScroll: true });
    else {
      // Opener was removed while the sheet was open (async close): fall back
      // to the newly top sheet, or to the page when nothing is left.
      const top = underneath[underneath.length - 1];
      const target = (top && top.querySelector(FOCUSABLE)) || document.querySelector('.shell');
      if (target && target.focus) target.focus({ preventScroll: true });
    }
  };
}

/** Escape belongs to the topmost sheet only: closing an update dialog opened
 *  from settings must not take the settings sheet down with it. */
function topSheet(back) {
  const sheets = [...document.querySelectorAll('.sheet-back')];
  return sheets[sheets.length - 1] === back;
}

/** Small decision dialog: resolves with the chosen value, or null on cancel. */
function askChoice({ title, body, actions }) {
  return new Promise((resolve) => {
    const back = document.createElement('div');
    back.className = 'sheet-back';
    back.innerHTML = `
      <div class="sheet sheet-ask" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="ask-body">
          <h2>${esc(title)}</h2>
          <p>${esc(body)}</p>
        </div>
        <div class="sheet-foot">
          ${actions.map((a, i) => `<button class="btn ${a.kind}" data-choice="${i}">${esc(a.label)}</button>`).join('')}
        </div>
      </div>`;
    document.body.appendChild(back);
    reportDragRegion();
    const restore = modalize(back);
    let done = false;
    const close = (value) => {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', onKey);
      restore();
      back.remove();
      reportDragRegion();
      resolve(value);
    };
    back.addEventListener('click', (e) => {
      if (e.target === back) { close(null); return; }
      const btn = e.target.closest('[data-choice]');
      if (btn) close(actions[Number(btn.dataset.choice)].value);
    });
    function onKey(e) {
      if (e.key === 'Escape' && topSheet(back)) close(null);
    }
    document.addEventListener('keydown', onKey);
  });
}

function askBatch(archives, ignored) {
  return new Promise((resolve) => {
    const back = document.createElement('div');
    back.className = 'sheet-back';
    back.innerHTML = `
      <div class="sheet batch-sheet" role="dialog" aria-modal="true" aria-labelledby="batch-title">
        <div class="sheet-head"><h2 id="batch-title">解压 ${archives.length} 个压缩包</h2></div>
        <div class="sheet-body">
          <ul tabindex="0" aria-label="待解压的压缩包">${archives.map((p) =>
            `<li>${esc(baseName(p))}<small>${esc(dirName(p))}</small></li>`).join('')}</ul>
          ${ignored ? `<small>其余 ${ignored} 项不单独提交（未识别、重复或分卷）。</small>` : ''}
          <div class="sheet-row">
            <label for="batch-pick"><span id="batch-pick-name">解压到</span><small id="batch-dest" aria-live="polite">各压缩包所在位置</small></label>
            <button class="btn hidden" id="batch-reset">还原</button>
            <button class="btn" id="batch-pick" aria-labelledby="batch-pick-name" aria-describedby="batch-dest">选择位置…</button>
          </div>
          <div class="sheet-row">
            <label for="batch-over">同名文件<small id="batch-hint" aria-live="polite"></small></label>
            <select class="select" id="batch-over" aria-describedby="batch-hint">
              <option value="rename">自动重命名</option><option value="skip">跳过</option><option value="overwrite">覆盖</option>
            </select>
          </div>
          <div class="sheet-row">
            <label for="batch-folder"><span id="batch-folder-name">为每个压缩包创建独立文件夹</span><small id="batch-folder-hint" aria-live="polite"></small></label>
            <button class="toggle" role="switch" id="batch-folder" aria-labelledby="batch-folder-name" aria-checked="true" aria-describedby="batch-folder-hint"></button>
          </div>
        </div>
        <div class="sheet-foot"><button class="btn" id="batch-cancel">取消</button>
          <button class="btn primary" id="batch-start">开始解压 ${archives.length} 项</button></div>
      </div>`;
    document.body.appendChild(back);
    reportDragRegion();
    const restore = modalize(back);
    const start = $('#batch-start', back), over = $('#batch-over', back);
    const folder = $('#batch-folder', back), choose = $('#batch-pick', back), reset = $('#batch-reset', back);
    let done = false, dest = '', autoFolder = true;
    const render = () => {
      $('#batch-dest', back).textContent = dest || '各压缩包所在位置';
      reset.classList.toggle('hidden', !dest);
      over.querySelector('option[value="overwrite"]').disabled = !autoFolder;
      if (!autoFolder && over.value === 'overwrite') over.value = 'rename';
      $('#batch-hint', back).textContent = overHintText(over.value);
      folder.setAttribute('aria-checked', String(autoFolder));
      $('#batch-folder-hint', back).textContent = autoFolder ? '目标文件夹重名时自动改名' : '文件可能混合。为保护已有文件，已禁用覆盖';
    };
    const close = (value) => {
      if (done || !topSheet(back)) return;
      done = true;
      document.removeEventListener('keydown', onKey);
      restore();
      back.remove();
      // Finder drops and launch arguments may have no focusable opener.
      if (document.activeElement === document.body && state.view === 'extract' && !$('.sheet-back')) {
        const entry = [$('#x-change'), $('#drop-x')].find(el => el?.getClientRects().length && !el.disabled);
        entry?.focus({ preventScroll: true });
      }
      reportDragRegion();
      resolve(value);
    };
    function onKey(e) {
      if (e.key === 'Escape' && !e.isComposing) close(null);
    }
    document.addEventListener('keydown', onKey);
    back.onclick = (e) => { if (e.target === back) close(null); };
    $('#batch-cancel', back).onclick = () => close(null);
    choose.onclick = async () => {
      choose.disabled = start.disabled = reset.disabled = true;
      try {
        const paths = await pick('dest', { title: '选择批量解压位置', dir: dest || dirName(archives[0]) });
        if (!done && paths?.length) { dest = paths[0]; render(); }
      } finally {
        choose.disabled = start.disabled = reset.disabled = false;
        if (!done && topSheet(back)) choose.focus();
      }
    };
    reset.onclick = () => { dest = ''; render(); choose.focus(); };
    folder.onclick = () => { autoFolder = !autoFolder; render(); };
    over.onchange = render;
    start.onclick = () => close({ dest, autoFolder, overwrite: over.value });
    start.onkeydown = event => {
      if (event.key !== 'Enter' || event.isComposing || event.metaKey || event.altKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      start.click();
      const entry = document.activeElement;
      if (!entry?.matches('#x-change, #drop-x')) return;
      // A second Return can otherwise activate the newly focused file picker.
      const release = () => {
        entry.removeEventListener('keydown', guard, true);
        entry.removeEventListener('blur', release);
      };
      const guard = e => {
        if (e.key !== 'Enter' || e.isComposing || e.metaKey || e.altKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        e.stopImmediatePropagation();
      };
      entry.addEventListener('keydown', guard, true);
      entry.addEventListener('blur', release, { once: true });
      setTimeout(release, 350);
    };
    render();
  });
}

/* ------------------------------------------------------------------ settings */
let openingSettings = false;
async function openSettings(focus) {
  // The native menu and the WebView can report the same shortcut before the
  // first settings read completes. Keep the guard across both async reads.
  if (openingSettings || document.querySelector('.sheet-back')) return;
  openingSettings = true;
  try {
    await loadIntegration();
    const saved = (await api('/settings')).savedPasswords || { count: 0 };
    if (!document.querySelector('.sheet-back')) showSettingsSheet(focus, saved);
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    openingSettings = false;
  }
}

function showSettingsSheet(focus, saved) {
  // `#btn-settings` is wired straight to this function, so a click event lands
  // in the first argument; only a selector string may be used below.
  if (typeof focus !== 'string') focus = '';
  const s = state.settings;
  const meta = state.meta || {};
  const integ = state.integration || { types: [], services: [], ours: 0, total: 0 };
  const mainTypes = (integ.types || []).filter((t) => t.headline);
  const svcAuto = s.serviceAutoStart !== false;
  // One line replaces the old "引擎" + "版本" pair: the same three versions
  // used to be printed twice, in two sections, one scroll apart.
  const comps = (meta.components || []).filter((c) => c.id !== '7zz');
  // Component versions live on their own rows below, so the engine line stays
  // short instead of repeating them.
  const versionLine = [
    `${meta.engine?.engine || '7-Zip'} ${meta.engine?.engineVersion || '?'}`,
    meta.engine?.rarEncode ? 'RAR 可创建' : 'RAR 只读',
  ].join(' · ');
  const back = document.createElement('div');
  back.className = 'sheet-back';
  back.innerHTML = `
    <div class="sheet" role="dialog" aria-modal="true" aria-label="设置">
      <div class="sheet-head">
        <h2>设置</h2><span class="spacer"></span>
        <button class="icon-btn" data-close aria-label="关闭设置" title="关闭设置">${icon('i-x')}</button>
      </div>
      <div class="sheet-body">
      <div class="sheet-section">
        <h3>常规</h3>
        <div class="sheet-row">
          <label>主题<small>跟随系统或强制指定</small></label>
          <div class="seg" id="set-theme" role="radiogroup" aria-label="主题"></div>
        </div>
        <div class="sheet-row">
          <label>压缩格式</label>
          <select class="select" id="set-format" style="width:110px">
            ${(meta.formats || []).map((f) => `<option value="${f.id}" ${f.create ? '' : 'disabled'}>${f.label}</option>`).join('')}
          </select>
        </div>
        <div class="sheet-row">
          <label>压缩级别</label>
          <select class="select" id="set-level" style="width:110px">
            ${LEVEL_NAMES.map((n, i) => `<option value="${i}">${n}</option>`).join('')}
          </select>
        </div>
        <details class="sheet-fold">
          <summary>${icon('i-chevron')}<span>更多压缩选项</span><span class="fold-hint">提示音 · 系统文件 · WinRAR</span></summary>
          <div class="sheet-row">
            <label>完成提示音<small>压缩或解压完成后播放系统提示音</small></label>
            <button class="toggle" id="set-sound" role="switch" aria-checked="${s.suppressSound ? 'false' : 'true'}"></button>
          </div>
          <div class="sheet-row">
            <label>跳过系统文件<small>.DS_Store、__MACOSX、._* 等</small></label>
            <button class="toggle" id="set-meta" role="switch" aria-checked="${s.excludeMeta ? 'true' : 'false'}"></button>
          </div>
          <div class="sheet-row">
            <label>WinRAR 命令行<small>用于创建 .rar 归档（可选）</small></label>
            <button class="btn ghost" id="set-rar">${meta.engine?.rarEncode ? '更换…' : '选择…'}</button>
          </div>
        </details>
      </div>
      <div class="sheet-section" id="set-default">
        <h3>系统集成</h3>
        <div class="sheet-row">
          <label>解压 / 浏览压缩包<small>双击压缩包用哪个 App 打开</small></label>
          <span class="chip ${integ.ours ? 'ok' : ''}" id="set-def-chip">${integ.ours || 0}/${integ.total || 0} 项为 Arca</span>
          <div class="row-actions">
            <button class="btn primary" id="set-def-on" ${integ.canSetDefault ? '' : 'disabled'}>设为默认</button>
            <button class="btn quiet" id="set-def-off" ${integ.ours ? '' : 'disabled'}>恢复默认</button>
          </div>
        </div>
        <div class="sheet-row" id="set-finder">
          <label>用 Arca 压缩 / 解压<small>选中项目（可多选）→ 右键 → 快速操作 / 服务子菜单</small></label>
          <div class="row-actions">
            <span class="chip ${integ.quickActions ? 'ok' : ''}">${integ.quickActions ? '已安装' : '未安装'}</span>
            <button class="btn primary" id="set-qa-install">${integ.quickActions ? '重新安装' : '安装快速操作'}</button>
          </div>
        </div>
        <details class="sheet-fold" id="set-def-detail">
          <summary>${icon('i-chevron')}<span>逐项打开方式</span><span class="fold-hint">ZIP · 7Z · RAR · TAR · ZST</span></summary>
          ${mainTypes.map((t) => `
            <div class="sheet-row" data-def="${esc(t.ext)}">
              <label>${esc(t.label)}<small>${esc(t.uti || '未注册')}</small></label>
              <span class="chip ${t.ours ? 'ok' : ''}">${esc(t.handlerName || '系统默认')}</span>
            </div>`).join('')}
        </details>
        <details class="sheet-fold">
          <summary>${icon('i-chevron')}<span>右键菜单细节</span><span class="fold-hint">直接压缩 · 格式 · 入口</span></summary>
          <div class="sheet-row">
            <label>右键后直接开始压缩<small>默认关闭：文件进压缩页，选好格式与选项再按「开始压缩」</small></label>
            <button class="toggle" id="set-svc-auto" role="switch" aria-checked="${svcAuto ? 'true' : 'false'}"></button>
          </div>
          <div class="sheet-row">
            <label>右键压缩的格式<small>只影响 Finder 右键，不改上面的默认格式</small></label>
            <select class="select" id="set-svc-format" style="width:150px">
              ${(integ.creatable || [{ id: '', label: '跟随默认格式' }]).map((f) =>
                `<option value="${esc(f.id)}">${esc(f.label)}</option>`).join('')}
            </select>
          </div>
          <div class="sheet-row">
            <label>右键菜单看不到？<small>入口在「快速操作」或最底部「服务」子菜单；首次使用需在快捷键设置里勾选</small></label>
            <button class="btn ghost" id="set-svc-prefs">打开快捷键设置</button>
          </div>
        </details>
      </div>
      <div class="sheet-section">
        <h3>更新与密码</h3>
        <div class="sheet-row">
          <label for="set-app-autocheck">应用更新 · 启动时自动检查<small id="set-app-version"></small></label>
          <div class="row-actions">
            <button class="btn ghost" id="set-app-check" ${s.appUpdateRepo ? '' : 'disabled'}>检查更新…</button>
            <button class="toggle" id="set-app-autocheck" role="switch" aria-label="启动时自动检查应用更新" aria-describedby="set-app-version" aria-checked="false" disabled></button>
          </div>
        </div>
        <div class="sheet-row">
          <label for="set-updcheck">内置引擎 · 启动时自动检查<small>${esc(versionLine)}${meta.engine?.engineSource === 'user' ? ' · 已使用应用外安装版本' : ''}</small></label>
          <div class="row-actions">
            <button class="btn ghost" id="set-updnow">检查更新…</button>
            <button class="toggle" id="set-updcheck" role="switch" aria-checked="${s.checkEngineUpdates === false ? 'false' : 'true'}" title="启动时自动检查 7-Zip 更新"></button>
          </div>
        </div>
        <div class="sheet-row">
          <label for="set-password-auth" id="set-saved-count">加密包密码 · 读取前验证身份<small id="set-saved-summary">已记住 ${saved.count} 个，仅存本机钥匙串</small></label>
          <div class="row-actions">
            <button class="toggle" id="set-password-auth" role="switch" aria-label="读取记住的密码前要求触控 ID 或登录密码" aria-checked="${s.passwordAuth === 'touchid' ? 'true' : 'false'}" title="读取记住的密码前要求触控 ID 或登录密码"></button>
            <button class="btn quiet" id="set-clear-passwords" ${saved.count ? '' : 'disabled'}>全部清除</button>
          </div>
        </div>
        <details class="sheet-fold">
          <summary>${icon('i-chevron')}<span>更新来源与隐私</span><span class="fold-hint">匿名统计 · GitHub · 组件</span></summary>
          <div class="sheet-row">
            <label for="set-stats">匿名使用统计<small>安装与每日首次启动各发一条记录：随机标识、版本与系统信息；不涉及文件内容与密码</small></label>
            <button class="toggle" id="set-stats" role="switch" aria-label="匿名使用统计" aria-checked="${s.anonymousStats === false ? 'false' : 'true'}"></button>
          </div>
          <details class="sheet-fold sn-fold">
            <summary>${icon('i-chevron')}<span>查看发送内容</span><span class="fold-hint">字段示例</span></summary>
            <div class="sheet-row">
              <label>每条记录包含<small>事件类型（安装或每日活跃）· 日期 · App 版本 · macOS 大版本 · 芯片架构 · 随机安装标识（形如 a3f9…c2，首次启动时在本机生成）</small></label>
            </div>
            <div class="sheet-row" style="border-bottom:0;padding-bottom:0">
              <label>不会发送<small>文件名与路径 · 归档内容 · 密码 · 压缩任务参数</small></label>
            </div>
          </details>
          <div class="sheet-row">
            <label>更新来源<small>owner/repo，留空关闭应用更新</small></label>
            <input class="input" id="set-app-repo" aria-label="应用更新 GitHub 仓库" value="${esc(s.appUpdateRepo || '')}" placeholder="owner/repo" style="width:180px">
            <button class="btn ghost" id="set-app-save">保存</button>
          </div>
          ${meta.engine?.engineSource === 'user' ? `
          <div class="sheet-row">
            <label>引擎来源<small>已使用应用外安装的版本</small></label>
            <button class="btn quiet" id="set-updreset">恢复内置</button>
          </div>` : ''}
          ${(meta.components || []).filter((c) => c.id !== '7zz').map((c) => `
          <div class="sheet-row" data-comp="${esc(c.id)}">
            <label>${esc(c.label)}<small>${esc(c.kind)} · ${c.version ? 'v' + esc(c.version) : '缺失'} · ${compSourceText(c.source)}</small></label>
            <div class="row-actions">
              <button class="btn ghost" data-comp-check="${esc(c.id)}">检查更新…</button>
              ${c.source === 'user' ? `<button class="btn quiet" data-comp-reset="${esc(c.id)}">恢复内置</button>` : ''}
            </div>
          </div>`).join('') || '<div class="sheet-row"><label>没有可用的组件</label></div>'}
        </details>
      </div>

      <div class="sheet-foot">
        <span class="foot-version">v${esc(meta.version || '1.0.0')}</span>
        <span class="spacer"></span>
        <button class="btn primary" data-close>完成</button>
      </div>
    </div>`;
  document.body.appendChild(back);
  reportDragRegion();
  const restoreModal = modalize(back);
  if (focus) {
    const target = back.querySelector(focus);
    if (target) {
      // A row inside a collapsed <details> cannot be scrolled to: open the
      // group first, then reveal it. Highlighting matters as much as scrolling
      // -- otherwise the jump lands on a sheet that looks unchanged.
      const fold = target.closest('details.sheet-fold');
      if (fold) fold.open = true;
      target.scrollIntoView({ block: 'center' });
      // Highlight the whole row: a lone outline on a small button is easy to
      // miss when the sheet is busy.
      const row = target.closest('.sheet-row') || target;
      row.classList.add('is-target');
      setTimeout(() => row.classList.remove('is-target'), 1800);
      if (target.matches('button, select, input, textarea')) {
        target.focus({ preventScroll: true });
      }
    }
  }

  const close = () => {
    document.removeEventListener('keydown', onKey);
    restoreModal();
    back.remove();
    reportDragRegion();
  };
  back.addEventListener('click', (e) => { if (e.target === back || e.target.closest('[data-close]')) close(); });
  back._close = close;   // 让内部动作（改默认打开方式）能干净地关掉再重开
  function onKey(e) {
    if (e.key === 'Escape' && topSheet(back)) close();
  }
  document.addEventListener('keydown', onKey);

  buildSeg($('#set-theme', back), [
    { id: 'system', label: '自动' }, { id: 'light', label: '浅色' }, { id: 'dark', label: '深色' },
  ], s.appearance || 'system', (id) => {
    setAppearance(id);
  });
  $('#set-clear-passwords', back).onclick = async (e) => {
    const btn = e.currentTarget;
    if (btn.disabled || !topSheet(back)) return;
    // macOS may not focus a button clicked with the mouse. Give modalize a
    // live opener to restore on Cancel, Escape or an outside click.
    btn.focus({ preventScroll: true });
    const confirmed = await askChoice({
      title: '清除全部已记住的密码？',
      body: '将从本机钥匙串删除 Arca 记住的全部加密包密码。此操作无法撤销，不会删除压缩包。',
      actions: [
        { label: '取消', kind: 'ghost', value: null },
        { label: '全部清除', kind: 'danger', value: 'clear' },
      ],
    });
    if (confirmed !== 'clear' || !topSheet(back)) return;
    $('#set-password-auth', back).focus({ preventScroll: true });
    btn.disabled = true;
    try {
      const { savedPasswords } = await api('/settings', { clearSavedPasswords: true });
      $('#set-saved-summary', back).textContent = `已记住 ${savedPasswords.count} 个，仅存本机钥匙串`;
      btn.disabled = savedPasswords.count === 0;
      state.x.remember = false;
      if (state.x.info) state.x.info.savedPasswordUsed = false;
      renderExtract();
      toast('已清除记住的密码', 'ok');
    } catch (err) {
      // Some records may already be gone. Do not retain a stale count.
      const summary = $('#set-saved-summary', back);
      summary.textContent = '未能确认剩余数量，请重新打开设置查看';
      toast(err.message, 'err');
      try {
        const { savedPasswords } = await api('/settings');
        summary.textContent = `已记住 ${savedPasswords.count} 个，仅存本机钥匙串`;
        btn.disabled = savedPasswords.count === 0;
      } catch (_) { btn.disabled = false; }
    }
  };
  $('#set-format', back).value = s.format || '7z';
  $('#set-level', back).value = String(s.level ?? 3);
  $('#set-format', back).onchange = (e) => patchSettings({ format: e.target.value });
  $('#set-level', back).onchange = (e) => patchSettings({ level: Number(e.target.value) });
  $('#set-password-auth', back).onclick = async (e) => {
    const btn = e.currentTarget;
    const next = btn.getAttribute('aria-checked') !== 'true';
    btn.disabled = true;
    try {
      await patchSettings({ passwordAuth: next ? 'touchid' : 'off' });
      btn.setAttribute('aria-checked', String(state.settings.passwordAuth === 'touchid'));
    } finally {
      btn.disabled = false;
    }
  };
  $('#set-meta', back).onclick = (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    patchSettings({ excludeMeta: next });
  };
  $('#set-sound', back).onclick = (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    patchSettings({ suppressSound: !next });
  };
  $('#set-stats', back).onclick = (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    patchSettings({ anonymousStats: next });
  };
  // ---------------------------------------------------- Finder 集成
  const svcFormat = $('#set-svc-format', back);
  if (svcFormat) {
    svcFormat.value = s.serviceFormat || '';
    svcFormat.onchange = (e) => patchSettings({ serviceFormat: e.target.value });
  }
  const svcAutoBtn = $('#set-svc-auto', back);
  if (svcAutoBtn) svcAutoBtn.onclick = (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    patchSettings({ serviceAutoStart: next });
  };
  const svcPrefs = $('#set-svc-prefs', back);
  if (svcPrefs) svcPrefs.onclick = async () => {
    try {
      await api('/integration/services', {});
      toast('在「键盘快捷键」列表里勾选「用 Arca 压缩 / 解压」两项', 'info', 'i-gear');
    } catch (err) {
      toast(err.message, 'err');
    }
  };
  const qaInstall = $('#set-qa-install', back);
  if (qaInstall) qaInstall.onclick = async () => {
    qaInstall.disabled = true;
    const old = qaInstall.textContent;
    qaInstall.textContent = '正在安装…';
    try {
      const r = await api('/integration/quickactions', {});
      if (r.ok) {
        toast('已写入「快速操作」· 回 Finder 选中文件 → 右键 → 快速操作', 'ok', 'i-download');
        if (state.integration) state.integration.quickActions = true;
      } else {
        toast('安装失败：' + (r.failed || []).join(' '), 'err');
      }
    } catch (err) {
      toast(err.message, 'err');
    }
    qaInstall.disabled = false;
    qaInstall.textContent = old;
  };
  const defOn = $('#set-def-on', back);
  if (defOn) defOn.onclick = () => setDefaultHandler(true, back);
  const defOff = $('#set-def-off', back);
  if (defOff) defOff.onclick = () => setDefaultHandler(false, back);

  back.querySelectorAll('[data-comp-check]').forEach((btn) => {
    btn.onclick = () => openComponentUpdate(btn.dataset.compCheck, { refresh: true });
  });
  back.querySelectorAll('[data-comp-reset]').forEach((btn) => {
    btn.onclick = async () => {
      await resetComponent(btn.dataset.compReset);
      close();
      openSettings();
    };
  });
  $('#set-updcheck', back).onclick = (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    patchSettings({ checkEngineUpdates: next });
  };
  const appAuto = $('#set-app-autocheck', back);
  const appCheck = $('#set-app-check', back);
  const appSave = $('#set-app-save', back);
  let updateGeneration = 0;
  function syncAppAuto(enabled) {
    // Lack of a source suspends automatic checks. Never overwrite the user's
    // preferred setting just because the repository is temporarily blank.
    appAuto.disabled = !enabled;
    appAuto.setAttribute('aria-checked', String(enabled && state.settings.checkAppUpdates !== false));
  }
  function syncAppSource() {
    ++updateGeneration;
    const enabled = !!state.settings.appUpdateRepo;
    syncAppAuto(enabled);
    appCheck.disabled = !enabled;
    appCheck.dataset.recovery = appCheck.dataset.confirm = appCheck.title = '';
    appCheck.textContent = '检查应用更新…';
    $('#set-app-version', back).textContent = enabled
      ? `Arca ${meta.version || ''}` : '未配置，请在「更新来源与隐私」中设置';
    return enabled;
  }
  appAuto.onclick = async () => {
    if (appAuto.disabled) return;
    appAuto.disabled = appSave.disabled = true;
    await patchSettings({ checkAppUpdates: appAuto.getAttribute('aria-checked') !== 'true' });
    appSave.disabled = false;
    syncAppAuto(!!state.settings.appUpdateRepo);
  };
  $('#set-updnow', back).onclick = async (e) => {
    const btn = e.currentTarget;
    if (btn.disabled) return;
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = '检查中…';
    try {
      // The sheet stays open while the check runs; the dialog stacks on top
      // instead of replacing settings, so closing it lands back here.
      const info = await checkEngineUpdate({ refresh: true, verbose: false });
      if (!info) return;
      if (!info.ok) { toast(info.error || '检查更新失败', 'err'); return; }
      if (!info.available) { toast(`已是最新版本 7-Zip ${info.latest || info.current}`, 'ok'); return; }
      // 检查期间按钮被禁用会丢掉焦点；openUpdateSheet 以当前 activeElement
      // 作为关闭后的焦点恢复目标，所以先还焦点再叠对话框。
      btn.disabled = false;
      btn.textContent = label;
      btn.focus({ preventScroll: true });
      openEngineUpdate(info, {
        afterDone: async () => {
          try {
            const m = await api('/meta');
            state.meta = m;
            renderEngineBadge();
            const small = btn.closest('.sheet-row')?.querySelector('small');
            if (small) {
              small.textContent = `${m.engine?.engine || '7-Zip'} ${m.engine?.engineVersion || '?'}`
                + ` · ${m.engine?.rarEncode ? 'RAR 可创建' : 'RAR 只读'}`
                + (m.engine?.engineSource === 'user' ? ' · 已使用应用外安装版本' : '');
            }
          } catch (_) { /* the dialog already showed the result */ }
        },
      });
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  };
  async function loadAppUpdate(refresh = false) {
    const generation = updateGeneration;
    const info = (await api('/appupdate' + (refresh ? '?refresh=1' : ''))).update;
    if (generation !== updateGeneration || !back.isConnected) return null;
    syncAppAuto(!!info.enabled);
    const here = info.current || (state.meta && state.meta.version) || '?';
    $('#set-app-version', back).textContent = info.recovery || (info.enabled
      ? `Arca ${here}${info.available ? ' · ' + (info.skipped ? '已跳过 ' : '新版本 ') + info.latest : ''}` : `Arca ${here} · 应用更新已关闭`);
    const button = $('#set-app-check', back);
    button.dataset.recovery = info.recovery || '';
    button.dataset.confirm = '';
    if (info.recovery) {
      button.disabled = false;
      button.title = info.recovery;
      button.textContent = '清理更新恢复标记…';
    } else {
      button.title = '';
      button.disabled = !info.enabled;
      button.textContent = info.available ? `新版本 ${info.latest} · 下载并更新` : '检查应用更新…';
    }
    return info;
  }
  if (syncAppSource()) loadAppUpdate().catch((err) => toast(err.message, 'err'));
  appSave.onclick = async () => {
    if (appSave.disabled) return;
    appSave.disabled = appAuto.disabled = appCheck.disabled = true;
    ++updateGeneration;
    try {
      await patchSettings({ appUpdateRepo: $('#set-app-repo', back).value.trim() });
      if (syncAppSource()) await loadAppUpdate();
    } catch (err) { toast(err.message, 'err'); }
    finally { appSave.disabled = false; }
  };
  $('#set-app-check', back).onclick = async () => {
    const btn = $('#set-app-check', back);
    if (btn.disabled) return;
    if (btn.dataset.recovery) {
      if (btn.dataset.confirm !== '1') {
        btn.dataset.confirm = '1';
        btn.textContent = '确认清理恢复标记？';
        return;
      }
      btn.dataset.confirm = '';
      btn.disabled = true;
      btn.textContent = '正在清理…';
      try {
        const r = await api('/appupdate/recovery', { action: 'discard' });
        toast(r.recovery.message, 'ok');
        await loadAppUpdate(true);
      } catch (err) {
        toast(err.message, 'err');
        // 清理失败时服务端会保留恢复标记；重新渲染真实状态，不能停留在
        // 内部确认态已清空的“确认清理恢复标记？”文案上。
        try {
          await loadAppUpdate(true);
        } catch (_) {
          btn.disabled = false;
          btn.textContent = '清理更新恢复标记…';
        }
      }
      return;
    }
    try {
      let info = await loadAppUpdate();
      if (!info) return;
      const resuming = info.install && info.install.phase !== 'error';
      if (!resuming) info = await loadAppUpdate(true);
      if (!info) return;
      if (!resuming && !info.ok) throw new Error(info.error || '检查应用更新失败');
      if (!info.available && !info.install) { toast('应用已是最新版本', 'ok'); return; }
      close();
      openUpdateSheet(Object.assign({}, info, {
        page: `https://github.com/${info.repo}/releases`,
        highlights: info.highlights ? [{ tag: 'official', label: '应用', text: info.highlights }] : [],
      }), {
        id: 'app', title: '应用更新', chip: 'Arca', poll: '/appupdate', apply: '/appupdate/apply',
        skip: true, dismiss: '/appupdate/dismiss', restart: true,
        doneText: () => '更新已下载并安装，重启后生效',
        toastText: () => '应用更新已就绪，点击「立即重启」生效',
        note: '重启会关闭当前窗口并打开新版本。新版本成功启动前保留旧应用以便恢复。',
      });
    } catch (err) { toast(err.message, 'err'); }
  };
  const reset = $('#set-updreset', back);
  if (reset) reset.onclick = async () => {
    try {
      const r = await api('/engine/reset', {});
      if (state.meta) state.meta.engine = r.engine;
      state.update = null;
      renderEngineBadge();
      close();
      toast(`已恢复内置引擎 ${r.engine.engineVersion}`, 'ok');
    } catch (err) {
      toast(err.message, 'err');
    }
  };
  $('#set-rar', back).onclick = async () => {
    const paths = await pick('files', { multiple: false, title: '选择 rar 命令行工具（通常位于 WinRAR 安装目录）' });
    if (paths.length) {
      await patchSettings({ rarPath: paths[0] });
      const meta2 = await api('/meta');
      state.meta = meta2;
      close();
      renderCompress();   // the RAR tab flips to enabled, the setup link goes away
      toast('已设置 RAR 命令行', 'ok');
    }
  };
}

/** First-launch stats notice: equal-weight allow/deny; nothing is sent until
 *  a choice is made (see stats.maybe_ping's statsPrompted guard). */
function renderStatsNotice() {
  if (state.settings.statsPrompted !== false) return;
  if (document.getElementById('stats-notice')) return;
  const topbar = document.querySelector('.topbar');
  if (!topbar) return;
  const bar = document.createElement('div');
  bar.className = 'stats-notice';
  bar.id = 'stats-notice';
  bar.setAttribute('role', 'note');
  bar.setAttribute('aria-label', '匿名使用统计说明');
  bar.innerHTML = `
    <div class="sn-body">
      <b>匿名使用统计</b>
      <span>发送随机标识、版本与系统信息，不涉及文件内容与密码；可随时在设置中修改。</span>
      <details class="sn-detail">
        <summary aria-label="展开统计发送内容详情">详情</summary>
        <p>为估算安装量与活跃设备，Arca 会在首次启动与每日首次启动时各发送一条记录：本机保存的随机标识、App 版本、macOS 大版本与架构。不收集文件名、路径、压缩内容或密码。之后可随时在「设置 → 更新来源与隐私」中修改。</p>
      </details>
    </div>
    <div class="sn-actions">
      <button class="btn ghost" id="sn-allow">允许</button>
      <button class="btn ghost" id="sn-deny">不允许</button>
    </div>`;
  topbar.after(bar);
  // 横幅在场时收紧它与上下元素的过渡间距，给首屏内容找回高度（复核 P5）。
  document.body.classList.add('stats-notice-on');
  const settle = async (allow) => {
    for (const b of bar.querySelectorAll('button')) b.disabled = true;
    await patchSettings({ statsPrompted: true, anonymousStats: allow });
    bar.remove();
    document.body.classList.remove('stats-notice-on');
  };
  bar.querySelector('#sn-allow').onclick = () => settle(true);
  bar.querySelector('#sn-deny').onclick = () => settle(false);
}

async function patchSettings(patch) {
  try {
    const r = await api('/settings', { patch });
    state.settings = r.settings;
  } catch (err) {
    toast(err.message, 'err');
  }
}

/** Hand every archive type to Arca (or back to the system) and redraw. */
async function setDefaultHandler(on, back) {
  const btn = on ? $('#set-def-on', back) : $('#set-def-off', back);
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '正在设置…'; }
  try {
    const r = await api('/integration/default', { mode: on ? 'on' : 'reset' });
    if (state.integration) {
      state.integration.types = r.types || state.integration.types;
      state.integration.ours = r.ours || 0;
    }
    const failed = (r.failed || []).map((f) => f.ext.toUpperCase());
    if (failed.length) {
      toast(`部分类型没能切换：${failed.join(' ')} · 请把 Arca 放进「应用程序」再试`, 'err');
    } else {
      toast(on ? `已设为默认解压软件 · ${r.applied} 项` : '已还原系统默认打开方式', 'ok');
    }
    if (back && back._close) back._close(); else if (back) back.remove();
    openSettings('#set-default');
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = label; }
    toast(err.message, 'err');
  }
}

/* -------------------------------------------------------- component updates */
function compSourceText(source) {
  return { user: '已更新', bundled: '应用内置', path: '系统路径', none: '缺失' }[source] || '未知';
}

async function checkComponent(id, opts = {}) {
  try {
    const r = await api('/components/check?id=' + encodeURIComponent(id)
      + (opts.refresh ? '&refresh=1' : ''));
    if (r.components && state.meta) state.meta.components = r.components;
    return r.update;
  } catch (err) {
    if (opts.verbose) toast(err.message, 'err');
    return { ok: false, error: err.message };
  }
}

/** Same dialog as the engine updater: a component is only ever built or
 *  downloaded after this click. */
async function openComponentUpdate(id, opts = {}) {
  const info = await checkComponent(id, { refresh: opts.refresh, verbose: true });
  if (!info) return;
  if (!info.ok) { toast(info.error || '检查更新失败', 'err'); return; }
  if (!info.available) {
    toast(`${info.label} ${info.currentVersion || ''} 已是最新`, 'ok');
    return;
  }
  openUpdateSheet(info, {
    id,
    title: `${info.label} 更新`,
    chip: info.label,
    poll: '/components/check?id=' + encodeURIComponent(id),
    apply: '/components/apply',
    skip: false,
    snooze: false,
    goLabel: '编译并安装',
    doneText: (v) => `已安装 ${v}，之后的压缩任务会直接使用`,
    toastText: (v) => `${info.label} 已更新到 ${v}`,
    note: `组件会编译到 ~/Library/Application Support/Arca/components/，不会修改应用本身；
           上游只发布源码，所以更新需要本机命令行工具（Xcode Command Line Tools），编译失败会保留原版本。`,
    afterDone: async () => {
      try {
        const m = await api('/meta');
        state.meta = m;
        renderEngineBadge();
        renderCompress();
      } catch (_) { /* the dialog already showed the result */ }
    },
  });
}

async function resetComponent(id) {
  try {
    const r = await api('/components/reset', { id });
    if (r.components && state.meta) state.meta.components = r.components;
    if (r.engine && state.meta) { state.meta.engine = r.engine; renderEngineBadge(); }
    toast('已恢复内置版本', 'ok');
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ------------------------------------------------------------ engine updates */
function renderEngineBadge() {
  const info = (state.meta && state.meta.engine) || {};
  const ver = info.engineVersion || '?';
  const tag = info.engineSource === 'user' ? '已更新' : '内置';
  const el = $('#engine-ver');
  if (el) el.textContent = `v${ver} · ${tag}`;
  const card = $('#engine-card');
  if (!card) return;
  const stale = state.update && state.update.ok && state.update.available;
  card.classList.toggle('has-update', !!stale);
  const parts = [`7-Zip ${ver}（${tag}）`];
  if (info.rarEncode) parts.push('RAR 可创建');
  else parts.push('RAR 只读；创建 RAR 需安装 WinRAR 命令行');
  if (stale) parts.push(`有新版本 ${state.update.latest}，右键或设置里可更新`);
  card.title = parts.join('\n');
}

/** Ask the local service (which talks to 7-zip.org) whether a newer 7-Zip
 *  exists.  Never installs: that is the user's click in the dialog. */
async function checkEngineUpdate(opts = {}) {
  try {
    const r = await api('/engine/update' + (opts.refresh ? '?refresh=1' : ''));
    state.update = r.update;
    if (state.meta) state.meta.engine = r.engine;
    renderEngineBadge();
    return r.update;
  } catch (err) {
    if (opts.verbose) toast(err.message, 'err');
    return { ok: false, error: err.message };
  }
}

function updateNoteLine(note) {
  return `<li><span class="upd-tag ${esc(note.tag)}">${esc(note.label)}</span>
    <span>${esc(note.text)}</span></li>`;
}

function openEngineUpdate(info, opts) {
  return openUpdateSheet(info, Object.assign({
    id: '7zz',
    title: '引擎更新',
    chip: '7-Zip',
    poll: '/engine/update',
    apply: '/engine/update/apply',
    skip: true,
    snooze: true,
    doneText: (v) => `已更新到 ${v}，下一次压缩就会用新引擎`,
    toastText: (v) => `7-Zip 引擎已更新到 ${v}`,
    note: `引擎会下载到 ~/Library/Application Support/Arca/engines/，不会修改应用本身；
          更新后立即生效，随时可以在设置里恢复内置版本。「稍后」24 小时后再提醒。`,
  }, opts || {}));
}

/** Shared dialog for application, engine and component updates. */
/** Jobs write files; swapping the bundle or an engine under them leaves a
 *  half-written archive. The server refuses as well — this is the fast path. */
function jobsBusy() {
  return (state.jobs || []).some((j) => j.status === 'running' || j.status === 'queued');
}

function openUpdateSheet(info, opts) {
  if (!info) return;
  const cur = info.currentVersion || (typeof info.current === 'string' ? info.current : '') || '?';
  const latest = info.latest || '?';
  const rows = info.versions || [];
  const jump = rows.length;
  const sec = info.securityFixes || 0;
  const metaBits = [];
  if (info.released) metaBits.push(`发布于 ${info.released}`);
  metaBits.push(jump > 1 ? `跨越 ${jump} 个版本` : `较 ${cur} 更新`);
  if (sec) metaBits.push(`官方记录了 ${sec} 项安全修复`);
  if (info.license) metaBits.push(info.license);

  const highlights = (info.highlights || []).length
    ? `<ul class="upd-hl">${info.highlights.map(updateNoteLine).join('')}</ul>`
    : '';

  const detail = rows.map((row) => {
    let body;
    if (row.notes && row.notes.length) {
      const hasOfficial = row.notes.some((n) => n.tag === 'official');
      body = `<ul class="upd-notes${hasOfficial ? ' en' : ''}">${row.notes.map(updateNoteLine).join('')}</ul>`
        + (hasOfficial ? '<p class="upd-hint">该版本暂无中文摘要，以上为官方原文。</p>' : '');
    } else if (row.official && row.official.length) {
      body = `<ul class="upd-notes en">${row.official.slice(0, 6)
        .map((t) => `<li><span>${esc(t)}</span></li>`).join('')}</ul>
        <p class="upd-hint">该版本暂无中文摘要，以上为官方原文。</p>`;
    } else {
      body = '<p class="upd-hint">官方未列出具体条目。</p>';
    }
    return `<div class="upd-row">
      <div class="upd-row-head"><b>${esc(row.version)}</b>
        <span>${esc(row.date || '')}</span></div>${body}</div>`;
  }).join('');

  const back = document.createElement('div');
  back.className = 'sheet-back';
  back.innerHTML = `
    <div class="sheet upd" role="dialog" aria-modal="true" aria-label="${esc(opts.title)}">
      <div class="sheet-head">
        <h2>${esc(opts.title)}</h2><span class="spacer"></span>
        <span class="chip accent">${esc(opts.chip)}</span>
        <button class="icon-btn" data-close title="${opts.snooze ? '稍后' : '关闭'}">${icon('i-x')}</button>
      </div>
      <div class="sheet-body">
        <div class="upd-hero">
          <div class="upd-vers"><b>${esc(cur)}</b>
            <span class="upd-arrow">${icon('i-chevron')}</span>
            <b class="upd-new">${esc(latest)}</b></div>
          <div class="upd-meta">${esc(metaBits.join(' · '))}</div>
        </div>
        <div class="upd-progress hidden" id="upd-prog">
          <div class="bar indet"><i></i></div>
          <div class="upd-prog-row"><span id="upd-msg">准备中…</span><b id="upd-pct"></b></div>
        </div>
        ${highlights ? `<div class="upd-section"><h3>这次更新带来什么</h3>${highlights}</div>` : ''}
        <div class="upd-section">
          <h3>逐版本变更</h3>
          <div class="upd-list">${detail || '<p class="upd-hint">没有可显示的条目。</p>'}</div>
        </div>
        <p class="upd-hint">
          ${opts.note || ''}
          <a href="#" id="upd-page">查看官方页面</a>
        </p>
      </div>
      <div class="sheet-foot">
        <button class="btn quiet ${opts.skip ? '' : 'hidden'}" id="upd-skip">跳过此版本</button>
        <span style="flex:1"></span>
        <button class="btn ghost" id="upd-later" data-close>${opts.snooze ? '稍后' : '取消'}</button>
        <button class="btn primary" id="upd-go">${icon('i-download')}${opts.goLabel || '下载并更新'}</button>
      </div>
    </div>`;
  document.body.appendChild(back);
  reportDragRegion();
  const restoreModal = modalize(back);

  let stopped = false;
  let settled = false;      // installed or explicitly skipped
  let doneSeen = false;     // the sheet itself watched this install reach done
  let busy = false;
  const close = () => {
    stopped = true;
    clearTimeout(state.updateTimer);
    document.removeEventListener('keydown', onKey);
    restoreModal();
    back.remove();
    reportDragRegion();
    // "稍后" is not a decision: hold the prompt for a day so it does not
    // reappear every single launch.
    if (!settled && opts.snooze && info.latest) {
      api('/engine/update/snooze', { version: info.latest, hours: 24 }).catch(() => {});
    }
  };
  function onKey(e) {
    if (e.key === 'Escape' && !busy && topSheet(back)) close();
  }
  document.addEventListener('keydown', onKey);
  back.addEventListener('click', (e) => {
    if (e.target.closest('[data-close]') || e.target === back) { close(); return; }
    if (e.target.closest('#upd-page')) {
      e.preventDefault();
      native('openUrl', { url: info.page || (state.update && state.update.page) || 'https://www.7-zip.org/download.html' });
    }
  });

  const prog = $('#upd-prog', back);
  const bar = $('.bar', back);
  const msg = $('#upd-msg', back);
  const pct = $('#upd-pct', back);
  const go = $('#upd-go', back);

  const paint = (st) => {
    if (!st) return;
    const phase = st.phase || '';
    if (['download', 'unpack', 'build', 'verify', 'install'].includes(phase)) {
      const first = prog.classList.contains('hidden');
      prog.classList.remove('hidden');
      // The strip sits under the summary now, but the sheet may already be
      // scrolled into the changelog: bring it back into view.
      if (first) prog.scrollIntoView({ block: 'nearest' });
      const skip = $('#upd-skip', back);
      if (skip) skip.disabled = true;
      const known = st.percent > 0 && phase === 'download';
      bar.classList.toggle('indet', !known);
      if (known) bar.firstElementChild.style.width = `${Math.max(2, st.percent)}%`;
      msg.textContent = st.message || (phase === 'build' ? '正在编译…' : '正在更新…');
      pct.textContent = known ? `${st.percent}%` : '';
      go.disabled = true;
      go.innerHTML = `${icon('i-download')}更新中…`;
      busy = true;
    } else if (phase === 'done') {
      prog.classList.remove('hidden');
      bar.classList.remove('indet');
      bar.firstElementChild.style.width = '100%';
      bar.classList.add('ok');
      msg.textContent = opts.doneText(st.version || '');
      pct.textContent = '100%';
      go.disabled = false;
      go.innerHTML = opts.restart
        ? `${icon('i-refresh')}立即重启`
        : `${icon('i-check')}完成`;
      if (!opts.restart) go.classList.remove('primary');
      busy = false;
      doneSeen = true;   // observed locally: global state may not know this install
      $('#upd-skip', back).classList.add('hidden');
      // Nothing left to postpone and nothing left to decide: one primary
      // button ("完成") closes the sheet, the header X still works.
      const later = $('#upd-later', back);
      if (later) later.classList.add('hidden');
      settled = true;
      toast(opts.toastText(st.version || ''), 'ok');
      if (opts.afterDone) opts.afterDone();
    } else if (phase === 'error') {
      prog.classList.remove('hidden');
      bar.classList.remove('indet');
      bar.firstElementChild.style.width = '100%';
      bar.classList.add('err');
      msg.textContent = st.error || '更新失败';
      pct.textContent = '';
      go.disabled = false;
      go.innerHTML = `${icon('i-download')}重试`;
      busy = false;
    }
  };

  async function poll() {
    if (stopped) return;
    let r;
    try {
      r = await api(opts.poll);
    } catch (_) {
      state.updateTimer = setTimeout(poll, 1200);
      return;
    }
    const inst = r.update && r.update.install;
    if (r.engine && state.meta) { state.meta.engine = r.engine; renderEngineBadge(); }
    if (r.components && state.meta) { state.meta.components = r.components; }
    paint(inst);
    if (inst && (inst.phase === 'done' || inst.phase === 'error')) {
      if (inst.phase === 'done') {
        if (opts.id === '7zz') { state.update = r.update; renderEngineBadge(); }
        if (opts.afterDone) opts.afterDone();
      }
      return;
    }
    state.updateTimer = setTimeout(poll, 400);
  }

  go.onclick = async () => {
    if (busy) return;
    if (jobsBusy()) { toast('有任务正在进行，完成后再更新', 'err'); return; }
    // The app sheet's install state is only visible to this sheet's own poll
    // loop; state.componentInstall never carries it, so the old lookup always
    // returned {} and the restart branch never fired.
    const inst = opts.id === '7zz'
      ? ((state.update && state.update.install) || {})
      : ((state.componentInstall && state.componentInstall[opts.id]) || {});
    const done = doneSeen || inst.phase === 'done';
    if (settled || done) {
      if (opts.restart && done) {
        go.disabled = true;
        go.innerHTML = `${icon('i-refresh')}正在重启…`;
        try {
          await api('/appupdate/restart', {});
          return;            // the process exits on its own
        } catch (err) {
          go.disabled = false;
          go.innerHTML = `${icon('i-refresh')}立即重启`;
          toast(err.message, 'err');
        }
        return;
      }
      close();
      return;
    }
    go.disabled = true;
    try {
      const r = await api(opts.apply, { version: latest, id: opts.id });
      paint(r.install);
      busy = true;
      poll();
    } catch (err) {
      go.disabled = false;
      toast(err.message, 'err');
    }
  };

  const skipBtn = $('#upd-skip', back);
  if (skipBtn && opts.skip) {
    skipBtn.onclick = async () => {
      try {
        if (opts.dismiss) await api(opts.dismiss, { version: latest });
        else await patchSettings({ engineSkipVersion: latest });
        settled = true;
        if (!opts.dismiss && state.update) state.update.skipped = true;
        close();
        toast(opts.id === 'app' ? `已跳过应用版本 ${latest}，可手动重新检查`
          : `已跳过 ${latest}，下次启动不再提示`, 'ok');
      } catch (err) { toast(err.message, 'err'); }
    };
  }

  prog.classList.add('hidden');
  if (opts.id === 'app' && info.install) {
    paint(info.install);
    if (!['done', 'error'].includes(info.install.phase)) poll();
  }
}

/** Launch-time check: quiet about failures, loud only when there is news. */
async function maybeCheckEngineUpdate() {
  if (state.settings.checkEngineUpdates === false) return;
  if (state.update && state.update.available && !state.update.skipped
      && !state.update.install) return openEngineUpdate(state.update);
  const info = await checkEngineUpdate();
  if (!info || !info.ok || !info.available || info.skipped || info.snoozed) return;
  if (info.install && ['download', 'unpack', 'verify', 'install'].includes(info.install.phase)) {
    return openEngineUpdate(info);      // finish showing an interrupted update
  }
  openEngineUpdate(info);
}

/** Same shape for the app itself; silent unless a newer release exists. */
async function maybeCheckAppUpdate() {
  if (state.settings.checkAppUpdates === false) return;
  if (!state.settings.appUpdateRepo) return;
  if ($('.sheet.upd')) return;          // the engine dialog already asked
  // One update prompt at a time: while the engine has news pending, the app
  // check waits for the next launch instead of stacking a second dialog.
  if (state.update && state.update.available && !state.update.skipped) return;
  let info;
  try {
    info = (await api('/appupdate')).update;
  } catch (_) {
    return;                             // offline or rate-limited: stay quiet
  }
  if (!info || !info.ok || info.skipped) return;
  const resuming = info.install && info.install.phase !== 'error';
  if (!info.available && !resuming) return;
  openUpdateSheet(Object.assign({}, info, {
    page: `https://github.com/${info.repo}/releases`,
    highlights: info.highlights ? [{ tag: 'official', label: '应用', text: info.highlights }] : [],
  }), {
    id: 'app', title: '应用更新', chip: 'Arca', poll: '/appupdate', apply: '/appupdate/apply',
    skip: true, dismiss: '/appupdate/dismiss', restart: true,
    doneText: () => '更新已下载并安装，重启后生效',
    toastText: () => '应用更新已就绪，点击「立即重启」生效',
    note: '重启会关闭当前窗口并打开新版本。新版本成功启动前保留旧应用以便恢复。',
  });
}

/* --------------------------------------------------------------------- wire */
function wireEvents() {
  $$('.nav-item[data-nav]').forEach((btn) => btn.addEventListener('click', () => setView(btn.dataset.nav)));
  const railRecent = $('#rail-recent');
  if (railRecent) {
    railRecent.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-recent]');
      if (!btn) return;
      setView('queue');
      const card = $(`.job[data-job="${btn.dataset.recent}"], .history-item[data-history="${btn.dataset.recent}"]`);
      if (card) {
        card.scrollIntoView({ block: 'center' });
        card.classList.add('is-target');
        setTimeout(() => card.classList.remove('is-target'), 1600);
      } else {
        const item = state.history.find((entry) => entry.id === btn.dataset.recent);
        const path = item && historyPath(item);
        if (path) native('reveal', { path });
      }
    });
  }
  $('#btn-settings').addEventListener('click', openSettings);

  // The credit is a real <a> (copyable, announced as a link) but the webview
  // must never follow it: a navigation here would replace the app with a web
  // page and there is no back button. Same route as the release-notes link.
  const railCredit = $('#rail-credit');
  if (railCredit) {
    railCredit.addEventListener('click', (e) => {
      e.preventDefault();
      native('openUrl', { url: railCredit.href });
    });
  }

  $('#btn-theme').addEventListener('click', () => {
    const dark = document.documentElement.dataset.theme === 'dark';
    const wasSystem = (state.settings.appearance || 'system') === 'system';
    const next = dark ? 'light' : 'dark';
    setAppearance(next);
    if (wasSystem) toast(`已固定为${next === 'dark' ? '深色' : '浅色'}外观，可在设置 → 主题改回跟随系统`, 'info');
  });

  // Pill geometry follows layout, not paint: re-measure when the window or the
  // font metrics change, otherwise a resized window leaves every pill behind.
  window.addEventListener('resize', debounce(syncAllSegs, 60));
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(syncAllSegs);

  // compress
  $('#c-pick').addEventListener('click', async (e) => { e.stopPropagation(); await addToCompress(await pick('files', { multiple: true, prompt: '添加' })); });
  $('#c-pick-dir').addEventListener('click', async (e) => { e.stopPropagation(); await addToCompress(await pick('folder', { multiple: true, prompt: '添加' })); });
  $('#c-add').addEventListener('click', async () => addToCompress(await pick('files', { multiple: true, prompt: '添加' })));
  $('#drop-c').addEventListener('click', async () => addToCompress(await pick('files', { multiple: true, prompt: '添加' })));
  $('#drop-c').addEventListener('keydown', async (e) => {
    // 子按钮（选择文件/选择文件夹）自己处理 Enter/Space；只接管 dropzone 本体。
    if (e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); await addToCompress(await pick('files', { multiple: true })); }
  });
  $('#c-clear').addEventListener('click', clearCompressList);
  $('#c-list').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-remove]');
    if (!btn) return;
    removeCompressItem(Number(btn.dataset.remove));
  });
  // 列表键盘化（§10.2）：行可聚焦，↑↓ 移动，Delete 移除行——移除的只是列表项。
  $('#c-list').addEventListener('keydown', (e) => {
    const row = e.target.closest('.file-row');
    if (!row) return;
    const rows = [...document.querySelectorAll('#c-list .file-row')];
    const at = rows.indexOf(row);
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const next = rows[at + (e.key === 'ArrowDown' ? 1 : -1)];
      if (next) next.focus();
    } else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      removeCompressItem(Number(row.dataset.idx));
      const rest = document.querySelectorAll('#c-list .file-row');
      const target = rest[Math.min(at, rest.length - 1)];
      if (target) target.focus();
    }
  });
  $('#c-level').addEventListener('input', (e) => {
    state.c.level = Number(e.target.value);
    $('#c-level-name').textContent = LEVEL_NAMES[state.c.level];
    $('#c-level-hint').textContent = LEVEL_HINTS[state.c.level];
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-split').addEventListener('change', (e) => {
    state.c.splitId = e.target.value;
    if (state.c.splitId === 'custom') { $('#c-split-custom').classList.remove('hidden'); setTimeout(() => $('#c-split-custom').focus(), 30); }
    else $('#c-split-custom').classList.add('hidden');
    renderCompress();
  });
  $('#c-split-custom').addEventListener('input', (e) => {
    state.c.splitCustom = e.target.value;
    state.c.splitBytes = parseSizeInput(e.target.value);
    const total = cTotalSize();
    $('#c-split-hint').textContent = state.c.splitBytes
      ? (total ? `约 ${Math.ceil(total / state.c.splitBytes)} 个分卷` : '分卷大小 ' + fmtSize(state.c.splitBytes))
      : '格式示例：120m、1.5g';
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-pw').addEventListener('input', (e) => {
    state.c.pw = e.target.value;
    refreshCompressPasswordHint();
    $('#c-names-row').classList.toggle('hidden', !(state.c.pw && state.c.format !== 'zip'));
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-pw-eye').addEventListener('click', () => {
    const input = $('#c-pw');
    const show = input.type === 'password';
    input.type = show ? 'text' : 'password';
    $('#c-pw-eye').innerHTML = icon(show ? 'i-eye-off' : 'i-eye');
    // 图标换了，读屏名称与提示也要跟着换（§5.2）。
    $('#c-pw-eye').setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
    $('#c-pw-eye').title = show ? '隐藏密码' : '显示密码';
  });
  $('#c-pw-gen').addEventListener('click', async () => {
    const pw = genPassword();
    $('#c-pw').value = pw;
    $('#c-pw').type = 'text';
    state.c.pw = pw;
    $('#c-pw-eye').innerHTML = icon('i-eye-off');
    $('#c-pw-eye').setAttribute('aria-label', '隐藏密码');
    $('#c-pw-eye').title = '隐藏密码';
    refreshCompressPasswordHint();
    $('#c-names-row').classList.toggle('hidden', !(state.c.pw && state.c.format !== 'zip'));
    $('#c-outhint').textContent = buildOutHint();
    // 生成的这一刻就是要把它存走的时刻：直接进剪贴板，省掉选中-拷贝。
    const ok = await copyText(pw);
    toast(ok ? '强密码已生成，并拷贝到剪贴板' : '强密码已生成', 'info', ok ? 'i-copy' : 'i-dice');
  });
  $('#c-pw-copy').addEventListener('click', async () => {
    const pw = $('#c-pw').value;
    if (!pw) { toast('密码为空', 'info'); return; }
    const ok = await copyText(pw);
    if (!ok) { toast('无法写入剪贴板', 'err'); return; }
    toast('已拷贝密码', 'info', 'i-copy');
  });
  $('#c-names').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.encryptNames = next;
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-exclude').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.excludeMeta = next;
  });
  $('#c-solid').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.solid = next;
  });
  $('#c-method').addEventListener('change', (e) => { state.c.method = e.target.value; });
  $('#c-par2').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.par2 = next;
    // No toast here: the row's own status line already states the consequence
    // and stays readable. A toast is for results, not for explaining an option
    // -- it vanished after ~3s, far from the control, with nothing to re-read.
    renderCompress();
  });
  $('#c-par2-pct').addEventListener('change', (e) => {
    state.c.par2Pct = parseInt(e.target.value, 10) || 5;
    renderCompress();
  });
  const singleRow = $('#c-par2-single-row');
  if (singleRow) {
    // The advice used to live on hover, which keyboard and touch users can never
    // reach, and which reflowed the card by a line every time the pointer
    // crossed the row. It is now a disclosure: same text, opened on purpose,
    // focusable, and it does not touch the status line.
    const help = $('#c-par2-single-help');
    if (help) {
      help.addEventListener('click', () => {
        const open = help.getAttribute('aria-expanded') === 'true';
        help.setAttribute('aria-expanded', String(!open));
        $('#c-par2-single-note').classList.toggle('hidden', open);
      });
    }
    $('#c-par2-single').addEventListener('click', (e) => {
      const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
      e.currentTarget.setAttribute('aria-checked', String(next));
      state.c.par2Single = next;
      renderCompress();
    });
  }
  $('#c-dest').addEventListener('click', async () => {
    const paths = await pick('dest', { title: '选择保存位置', dir: state.c.dest || (state.c.items[0] ? dirName(state.c.items[0].path) : homeDir) });
    if (paths.length) {
      state.c.dest = paths[0];
      state.c.destTouched = true;
      state.c.destRev += 1;
      bumpDraft();
      renderCompress();
      refreshTarget();
    }
  });
  $('#c-name').addEventListener('input', (e) => {
    state.c.name = e.target.value;
    state.c.touchedName = true;
    state.c.nameRev += 1;
    bumpDraft();
    refreshTarget();
  });
  $('#c-start').addEventListener('click', startCompress);
  $('#c-adv-toggle').addEventListener('click', (e) => {
    const open = e.currentTarget.getAttribute('aria-expanded') === 'true';
    e.currentTarget.setAttribute('aria-expanded', String(!open));
    $('#c-adv').classList.toggle('is-open', !open);
  });

  // extract
  $('#x-pick').addEventListener('click', async (e) => {
    e.stopPropagation();
    const paths = await pick('archive', { multiple: false, prompt: '打开' });
    if (paths.length) loadArchive(paths[0]);
  });
  $('#drop-x').addEventListener('click', async () => {
    const paths = await pick('archive', { multiple: false, prompt: '打开' });
    if (paths.length) loadArchive(paths[0]);
  });
  $('#drop-x').addEventListener('keydown', async (e) => {
    if (e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); const p = await pick('archive', { multiple: false }); if (p.length) loadArchive(p[0]); }
  });
  $('#x-change').addEventListener('click', async () => {
    const paths = await pick('archive', { multiple: false, prompt: '打开' });
    if (paths.length) loadArchive(paths[0]);
  });
  $('#x-remember').addEventListener('click', () => {
    state.x.remember = !state.x.remember;
    renderExtract();
  });
  $('#x-pw').addEventListener('input', (e) => {
    state.x.passwordRevision = (state.x.passwordRevision || 0) + 1;
    state.x.pw = e.target.value;
    if (state.x.info) state.x.info.savedPasswordUsed = false;
    // 错误提示保留到下一次“验证/开始解压/仅校验”结算：输入时不要把状态行
    // 刷成辅助提示，否则会和仍然显示的错误横幅自相矛盾。
    if (!state.x.error) {
      $('#x-pw-status').textContent = state.x.remember ? '解压或校验成功后，将输入的密码保存到本机钥匙串' : '';
    }
    // Unlock the start button as soon as a password exists -- without this the
    // locked state asks for a password but keeps the button disabled-looking.
    const locked = !!(state.x.info && state.x.info.needsPassword
                      && !(state.x.info.entries || []).length);
    if (locked) {
      $('#x-start').disabled = !state.x.pw;
      $('#x-outhint').textContent = state.x.pw ? '将用输入的密码解压' : '先输入密码，再开始解压';
    }
  });
  $('#x-pw').addEventListener('keydown', async (e) => {
    if (e.key === 'Enter' && state.x.pw) await verifyPassword();
  });
  $('#x-pw-eye').addEventListener('click', () => {
    const input = $('#x-pw');
    const show = input.type === 'password';
    input.type = show ? 'text' : 'password';
    $('#x-pw-eye').innerHTML = icon(show ? 'i-eye-off' : 'i-eye');
    $('#x-pw-eye').setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
    $('#x-pw-eye').title = show ? '隐藏密码' : '显示密码';
  });
  $('#x-verify').addEventListener('click', verifyPassword);
  $('#x-dest').addEventListener('click', async () => {
    const paths = await pick('dest', { title: '选择解压位置', dir: state.x.dest || dirName(state.x.path) });
    if (paths.length) { state.x.dest = paths[0]; renderExtract(); }
  });
  $('#x-folder').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.x.autoFolder = next;
    renderExtract();
  });
  $('#x-over').addEventListener('change', (e) => { state.x.overwrite = e.target.value; renderExtract(); });
  $('#x-sel-all').addEventListener('change', (e) => {
    if (state.x.directoryMode === 'flat') {
      if (e.target.checked) selectMatchedEntries(); else deselectMatchedEntries();
      return;
    }
    selectAllEntries(e.target.checked);
  });
  $('#x-sel-all-btn').addEventListener('click', () => {
    if (state.x.directoryMode === 'flat') selectMatchedEntries();
    else selectAllEntries(true);
  });
  $('#x-sel-clear').addEventListener('click', () => {
    selectAllEntries(false);
    if (state.x.directoryMode === 'flat') updateDirectoryStatus();
  });
  $('#x-search-open').addEventListener('click', openDirectorySearch);
  $('#x-search-close').addEventListener('click', () => closeDirectorySearch(true));
  $('#x-search-input').addEventListener('input', (e) => {
    clearTimeout(directorySearchTimer);
    const value = e.target.value;
    directorySearchTimer = setTimeout(() => applyDirectoryQuery(value), 120);
  });
  $('#x-search-input').addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeDirectorySearch(true);
    }
  });
  $('#x-table').addEventListener('click', (e) => {
    if (e.target.closest('#x-search-clear')) {
      applyDirectoryQuery('');
      const input = $('#x-search-input');
      if (input) { input.value = ''; input.focus(); }
    }
  });
  $('#x-table').addEventListener('change', (e) => {
    const box = e.target.closest('.row-sel');
    if (box) toggleEntry(box.closest('tr').dataset.entry);
  });
  $('#x-table').addEventListener('keydown', (e) => {
    const tr = document.activeElement && document.activeElement.closest
      ? document.activeElement.closest('#x-table tr[data-entry]') : null;
    if (e.key === ' ' || e.key === 'Spacebar') {
      if (!tr || !state.x.selSupported) return;
      e.preventDefault();
      toggleEntry(tr.dataset.entry);
      return;
    }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    if (state.x.expanded) {
      focusEntryByOffset(e.key === 'ArrowDown' ? 1 : -1);
      return;
    }
    const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
    const at = rows.indexOf(document.activeElement);
    if (at < 0) return;
    const next = rows[at + (e.key === 'ArrowDown' ? 1 : -1)];
    if (next) next.focus();
  });
  $('#x-table-wrap').addEventListener('scroll', onDirectoryScroll, { passive: true });
  // A taller window or a wrapped footer changes the virtual row budget even
  // when scrollTop does not change. Reuse the coalesced scroll render.
  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(([entry]) => {
      if (entry.contentRect.height > 0) onDirectoryScroll();
    }).observe($('#x-table-wrap'));
  }
  $('#x-show-all').addEventListener('click', () => {
    const x = state.x;
    if (!x.path || x.loading || x.error) return;
    if (!x.complete && x.info && x.info.entriesTruncated) {
      loadFullDirectory({ expand: true });
      return;
    }
    x.expanded = true;
    renderExtract();
  });
  // 压缩后大小只影响展示：切换不重绘行、不发请求，显隐同步走同一函数。
  $('#x-packed-toggle').addEventListener('click', () => {
    state.x.showPacked = !state.x.showPacked;
    syncPackedColumn();
  });
  $('#x-entries-cancel').addEventListener('click', () => {
    cancelFullDirectory();
    renderExtract();
  });
  $('#x-start').addEventListener('click', startExtract);
  $('#x-test').addEventListener('click', testArchive);

  // queue
  $('#q-list').addEventListener('click', async (e) => {
    const save = e.target.closest('[data-save-password]');
    if (save) {
      save.disabled = true;
      try {
        await api('/jobs/retry-password-save', { id: save.dataset.savePassword });
        toast('密码已保存到本机钥匙串', 'ok');
      } catch (err) { toast(err.message, 'err'); }
      finally { await refreshJobsNow(); save.disabled = false; }
      return;
    }
    const retry = e.target.closest('[data-retry]');
    if (retry) {
      retry.disabled = true;
      try {
        await retryPrefill(retry.dataset.retry);
      } catch (err) {
        toast(err.message, 'err');
      } finally {
        retry.disabled = false;
      }
      return;
    }
    const cancel = e.target.closest('[data-cancel]');
    const remove = e.target.closest('[data-remove]');
    const reveal = e.target.closest('[data-reveal]');
    const open = e.target.closest('[data-open]');
    if (cancel) await cancelJob(cancel.dataset.cancel);
    if (remove) await removeJob(remove.dataset.remove);
    if (reveal && reveal.dataset.reveal) native('reveal', { path: reveal.dataset.reveal });
    if (open && open.dataset.open) native('open', { path: open.dataset.open });
  });
  // 清理动作先说清范围（§5.3）：清历史要二次确认并写明条数与「文件不受影响」；
  // 有已完成任务在屏时直接清卡片，但完成后用 toast 披露实际清了什么。
  const qClear = $('#q-clear');
  let qClearTimer = null;
  qClear.addEventListener('click', async () => {
    const historyOnly = !state.jobs.length && state.history.length > 0;
    if (historyOnly && qClear.dataset.armed !== '1') {
      qClear.dataset.armed = '1';
      qClear.dataset.label = qClear.textContent;
      qClear.textContent = `确认清除 ${state.history.length} 条历史？文件不受影响`;
      qClearTimer = setTimeout(() => {
        delete qClear.dataset.armed;
        qClear.textContent = qClear.dataset.label || '清除历史';
      }, 3500);
      return;
    }
    clearTimeout(qClearTimer);
    delete qClear.dataset.armed;
    const historyCount = state.history.length;
    const { removed: jobsOnScreen, retainedSaving } = await api('/jobs/clear', {});
    if (retainedSaving) {
      toast(`已清理 ${jobsOnScreen} 个任务 · 保留 ${retainedSaving} 个正在保存密码的任务`, 'info');
    } else if (historyOnly) {
      toast(`已清除 ${historyCount} 条历史 · 输出文件未动`, 'ok');
    } else if (jobsOnScreen || historyCount) {
      const parts = [];
      if (jobsOnScreen) parts.push(`${jobsOnScreen} 个已完成任务`);
      if (historyCount) parts.push(`${historyCount} 条历史`);
      toast(`已清理 ${parts.join('与')} · 输出文件未动`, 'ok');
    }
    refreshJobsNow();
  });
  const qEmptyGo = $('#q-empty-go');
  if (qEmptyGo) qEmptyGo.addEventListener('click', () => setView('compress'));
  const qEmptyPick = $('#q-empty-pick');
  if (qEmptyPick) qEmptyPick.addEventListener('click', () => { setView('extract'); $('#x-pick').click(); });

  // keyboard
  document.addEventListener('keydown', (e) => {
    const mod = e.metaKey || e.ctrlKey;
    if (!mod || $('.batch-sheet')) return;
    if (e.key === '1') { e.preventDefault(); setView('compress', { instant: true }); }
    else if (e.key === '2') { e.preventDefault(); setView('extract', { instant: true }); }
    else if (e.key === '3') { e.preventDefault(); setView('queue', { instant: true }); }
    else if (e.key === 'o') {
      e.preventDefault();
      if (state.view === 'extract') $('#x-pick').click(); else $('#c-pick').click();
    } else if (e.key === ',') {
      e.preventDefault();
      openSettings();
    } else if (e.key === 'f' && state.view === 'extract') {
      if (state.x.directoryMode === 'flat') { e.preventDefault(); const si = $('#x-search-input'); if (si) si.focus(); }
      else if (state.x.path && searchSupported() && !state.x.loading && !state.x.error) {
        e.preventDefault();
        openDirectorySearch();
      }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (state.view === 'extract') startExtract();
      else if (state.view === 'compress') startCompress();
    }
  });
}

async function verifyPassword() {
  const x = state.x;
  if (!x.pw || !x.path) return;
  const btn = $('#x-verify');
  // 校验期间 Enter 仍可能重复触发：按钮禁用时忽略，避免旧请求回报
  // 覆盖已成功解锁的新状态（并发竞态）。
  if (btn.disabled || x.actionPending || x.loading) return;
  const revision = x.passwordRevision;
  const archiveSeq = x.archiveSeq;
  const path = x.path;
  const password = x.pw;
  btn.disabled = true;
  btn.textContent = '校验中';
  try {
    const r = await api('/inspect', { path, password });
    if (x.archiveSeq !== archiveSeq || x.path !== path || x.pw !== password || x.passwordRevision !== revision) return;
    const info = r.info || {};
    // An encrypted archive answers a wrong password with the same
    // "needsPassword" payload as no password at all -- that is a failure,
    // not a success with an empty listing.
    if (info.needsPassword && !(info.entries || []).length) {
      showPasswordError('密码不正确，或该文件已损坏');
      return;
    }
    // 仅数据加密（7z 未开 -mhe、加密 ZIP/RAR）的目录无需密码即可列举，
    // inspect 无法区分密码对错；实际解密一个加密条目确认后再报“密码正确”。
    if (info.encrypted
        && (info.entries || []).some((e) => e.encrypted && !e.isDir)) {
      await api('/verify-password', { path, password });
      if (x.archiveSeq !== archiveSeq || x.path !== path || x.pw !== password || x.passwordRevision !== revision) return;
    }
    // 密码上下文变化：旧 entries 请求与旧完整列表全部作废，
    // 不能让上一个密码的 complete／筛选结果泄漏到新上下文。
    resetPasswordContextView(x);
    acceptInspect(info);
    x.passwordVerified = true;
    x.error = '';
    toast('密码正确', 'ok');
    renderExtract();
    $('#x-start').focus();
  } catch (err) {
    if (x.archiveSeq !== archiveSeq || x.path !== path || x.pw !== password || x.passwordRevision !== revision) return;
    showPasswordError(err.message || '密码不正确，或该文件已损坏');
  } finally {
    btn.disabled = false;
    btn.textContent = '验证';
  }
}

/* ---------------------------------------------------------------------- init */
// T05：主进程要等这份"页面真的可用"的报告才清理旧版本。检查项与
// server.confirm_app_update 的判定一致：JS bridge、关键 DOM、/api/meta、
// 引擎版本自检。headless 进程没有页面，永远不会发这个请求，旧包会保留。
function notifyUiReady() {
  const meta = state.meta || {};
  const checks = {
    bridge: NATIVE,
    dom: !!document.querySelector('#engine-card')
         && !!document.querySelector('#c-format')
         && !!document.querySelector('#btn-settings'),
    meta: !!meta.ok,
    engine: !!(meta.engine && meta.engine.engineVersion),
  };
  if (!TOKEN) return;
  // 不是关键路径：失败时主进程按超时策略保留旧包并给出恢复标记。
  api('/ui-ready', checks).catch(() => {});
}

async function init() {
  try {
    const meta = await api('/meta');
    state.meta = meta;
    state.history = meta.history || [];
    const interrupted = state.history.filter((item) => item.status === 'interrupted');
    if (interrupted.length) {
      // Fail-visible on boot: the journal recorded that a task did not finish,
      // and its partial output was left in place on purpose.
      setTimeout(() => toast(`上次退出时有 ${interrupted.length} 个任务中断，产物可能不完整（见任务页）`, 'info', 'i-alert'), 400);
    }
    state.settings = meta.settings || {};
    homeDir = meta.home || '';
    $('#engine-ver').textContent = `v${meta.engine.engineVersion} · 内置`;
    if (!meta.engine.rarEncode) {
      $('#engine-card').title = 'RAR 解压可用；创建 RAR 需安装 WinRAR 命令行';
    }
  } catch (err) {
    toast('无法连接到本地服务：' + err.message, 'err');
  }
  renderStatsNotice();

  applyTheme(state.settings.appearance || 'system');
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if ((state.settings.appearance || 'system') === 'system') applyTheme('system');
  });

  // restore defaults into the compress form
  const s = state.settings;
  state.c.format = s.format || '7z';
  state.c.level = Number(s.level ?? 3);
  state.c.excludeMeta = s.excludeMeta !== false;
  state.c.encryptNames = s.encryptNames !== false;
  state.c.splitId = s.splitId || 'none';
  state.c.overwrite = s.overwrite || 'rename';
  state.x.overwrite = state.c.overwrite;

  wireEvents();
  wireDragDrop();
  wireContextMenu();
  renderCompress();
  requestAnimationFrame(() => syncSeg($('#c-format')));
  window.addEventListener('resize', debounce(() => syncSeg($('#c-format'), { instant: true }), 120));

  // Hand the native drag strip the header geometry (and keep it in step when
  // the window is resized or the font finishes loading).
  reportDragRegion();
  window.addEventListener('resize', debounce(reportDragRegion, 120));
  // The menu is its own component; it announces when it appears or goes away.
  document.addEventListener('arca:overlay', reportDragRegion);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(reportDragRegion).catch(() => {});
  }

  // files passed on the command line (open -a Arca file.zip)
  if (BOOT.argv && BOOT.argv.length) {
    const archives = archiveSelection(BOOT.argv);
    if (archives.length > 1) startBatch(archives, BOOT.argv.length);
    else if (archives.length) loadArchive(archives[0]);
    else addToCompress(BOOT.argv);
  }

  // Finder 服务 / 打开方式送来的请求：冷启动时它们早于页面就绪，所以是拉
  // 而不是推。 1.2s 的轮询跟任务轮询同量级，不值得再开一条事件通道。
  pollInbox();
  setInterval(pollInbox, 1200);

  pollJobs();

  // The pasteboard is outside our process, so keep its file list warm: on
  // boot and whenever the window comes back to the front.
  refreshClipCache();
  window.addEventListener('focus', () => refreshClipCache());

  renderEngineBadge();
  // Let the window settle first: the dialog should not race the first paint.
  setTimeout(maybeCheckEngineUpdate, 900);
  // An app update sits behind the same quiet check, but only after the engine
  // dialog had its chance to claim the screen.
  setTimeout(maybeCheckAppUpdate, 1600);
  notifyUiReady();
}

document.addEventListener('DOMContentLoaded', init);
})();
