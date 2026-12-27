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
function native(method, params = {}, timeoutMs = 180000) {
  if (!NATIVE) return Promise.resolve(null);
  const id = 'r' + (++seq);
  return new Promise((resolve) => {
    pending.set(id, resolve);
    window.webkit.messageHandlers.arca.postMessage(JSON.stringify({ id, method, params }));
    if (timeoutMs > 0) {
      setTimeout(() => { if (pending.has(id)) { pending.delete(id); resolve(null); } }, timeoutMs);
    }
  });
}
function fixtureChoice(labels, kind) {
  return new Promise(resolve => {
    const back = document.createElement('div');
    back.className = 'sheet-back';
    back.id = 'fixture-picker';
    const title = kind === 'export' ? '导出本次结果' : kind === 'dest' ? '选择保存位置' : (kind === 'archive' ? '打开压缩包' : '添加文件');
    back.innerHTML = `<div class="sheet" role="dialog" aria-modal="true" aria-labelledby="fixture-title">
      <div class="sheet-head"><h2 id="fixture-title">${title}</h2></div>
      <div class="sheet-body"><p>${kind === 'export' ? '只复制勾选的结果，不覆盖同名项。压缩包须先在任务页接管。' : state.meta?.sessionOutput && kind !== 'files'
        ? '仅“本次输出”可确认替换。重启后不会自动接管上次的目录。'
        : '仅显示已导入工作区的可选项目。'}</p></div>
      <div class="sheet-foot"><button type="button" class="btn">取消</button>
      <button type="button" class="btn primary" disabled>确认选择</button></div></div>`;
    const list = back.querySelector('.sheet-body');
    const [cancel, yes] = back.querySelectorAll('button');
    const inputs = labels.map(name => {
      const row = document.createElement('label');
      row.className = 'sheet-row';
      const box = document.createElement('input');
      box.type = kind === 'files' || kind === 'export' ? 'checkbox' : 'radio';
      box.name = 'fixture-entry';
      const text = document.createElement('bdi');
      text.textContent = name;
      text.style.overflowWrap = 'anywhere';
      row.append(box, text);
      list.append(row);
      return box;
    });
    document.body.append(back);
    const restore = modalize(back);
    const indices = () => inputs.flatMap((box, i) => box.checked ? [i] : []);
    const finish = value => {
      if (!back.isConnected || !topSheet(back)) return;
      document.removeEventListener('keydown', onKey);
      restore(); back.remove(); reportDragRegion(); resolve(value);
    };
    function onKey(e) {
      if (e.key === 'Escape' && !e.isComposing && topSheet(back)) finish([]);
    }
    list.onchange = () => { yes.disabled = !indices().length; };
    cancel.onclick = () => finish([]);
    yes.onclick = () => finish(indices());
    document.addEventListener('keydown', onKey);
    reportDragRegion();
  });
}
let choosingFixture = false;
let importingLocal = false;
async function pick(kind, extra = {}) {
  if (importingLocal) {
    toast('正在从本机导入文件到受保护工作区，请稍候', 'info');
    return [];
  }
  if (state.meta?.legacyCopy) {
    if (choosingFixture || importingLocal) return [];
    if (!['files', 'archive', 'dest'].includes(kind) || (kind === 'files' && extra.multiple === false)) {
      toast('隔离模式不支持选择文件夹作为输入或配置外部工具', 'info');
      return [];
    }
    choosingFixture = true;
    const page = currentExtractPageToken(), archive = state.x.archiveSeq;
    const parent = [...document.querySelectorAll('.sheet-back')].at(-1);
    const current = () => pageTokenMatches(page) && archive === state.x.archiveSeq
      && [...document.querySelectorAll('.sheet-back')].at(-1) === parent && !$('#review-dialog[open]');
    try {
      const offer = await native('pick', {kind, multiple: kind === 'files'});
      if (!offer?.ok || !Array.isArray(offer.labels)) {
        toast('无法核对隔离目录，或目录超过 256 项', 'err');
        return [];
      }
      const indices = offer.labels.length && current() ? await fixtureChoice(offer.labels, kind) : [];
      const answer = await native('choose', {ticket: offer.ticket, indices: current() ? indices : []});
      if (!offer.labels.length) toast('隔离目录中没有可选项目', 'info');
      if (!indices.length || !current()) return [];
      if (answer?.ok && answer.paths?.length === indices.length) return answer.paths;
      toast('选择已过期或项目已更改，请重新选择', 'err');
      return [];
    } finally { choosingFixture = false; }
  }
  const res = await native('pick', Object.assign({ kind }, extra));
  return (res && res.paths) || [];
}

/* --------------------------------------------------------------------- api */
function reviewButton(count) {
  const anchor = $('#q-clear');
  if (!anchor) return;
  let button = $('#q-review');
  if (!button) {
    button = document.createElement('button');
    button.id = 'q-review';
    button.type = 'button';
    button.onclick = () => openReview();
    anchor.before(button);
  }
  button.hidden = !count;
  button.textContent = `待确认 (${count})`;
}

function openReview(deliveries = null) {
  if (document.querySelector('#review-dialog')) return;
  const dialog = document.createElement('dialog');
  dialog.id = 'review-dialog';
  dialog.style.cssText = 'margin:auto;padding:20px;max-width:85vw;max-height:80vh;overflow:auto';
  document.body.append(dialog);
  let revision = 0, busy = false;
  dialog.oncancel = e => { if (busy) e.preventDefault(); };
  function clearLocation() {
    const input = dialog.querySelector('textarea');
    if (input) input.value = '';
  }
  dialog.onclose = () => { revision++; clearLocation(); dialog.remove(); };
  function action(label, fn) {
    const b = document.createElement('button'), current = revision;
    b.type = 'button';
    b.textContent = label;
    b.style.cssText = 'padding:8px;margin:4px;border:1px solid currentColor;border-radius:6px';
    b.onclick = () => { if (dialog.open && current === revision && !busy) return fn(); };
    dialog.append(b);
  }
  function reset(message) {
    revision++;
    const text = document.createElement('p');
    text.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;user-select:text';
    text.textContent = message;
    clearLocation();
    dialog.replaceChildren(text);
    dialog.scrollTop = 0;
    if (!busy) action('关闭', () => dialog.close());
    return revision;
  }
  function deliveryPage(start) {
    reset(`归档待核对 · 共 ${deliveries.length} 条\n共享文件可能被其他程序改动。清理普通历史不会移除这些记录或保全副本。`);
    for (const row of deliveries.slice(start, start + 10)) {
      action(`${row.privatePath ? '路径已隐藏' : baseName(row.target)} · ${fmtSize(row.bytes)} · ${row.id}`, () => {
        if (row.privatePath) {
          reset(`任务 ${row.id} · ${row.count} 个文件，${fmtSize(row.bytes)}。\n保全目录位于原目标旁：${row.folder}\n请输入生成时的完整绝对路径，分卷请填以 .parts 结尾的目录。不要输入压缩密码。\n仅核对原目标，不会打开其他路径或改写文件。`);
          const input = document.createElement('textarea');
          input.setAttribute('aria-label', '原目标完整路径');
          input.autocomplete = 'off';
          input.spellcheck = false;
          input.setAttribute('autocorrect', 'off');
          input.setAttribute('autocapitalize', 'off');
          input.style.cssText = 'display:block;width:100%;padding:8px;-webkit-text-security:disc';
          dialog.append(input);
          action('返回', () => deliveryPage(start));
          action('核对文件', () => inspectDelivery(row, start, input));
          input.focus();
          return;
        }
        reset(`共享路径：${row.target}\n保全目录：${row.folder}\n共 ${row.count} 个文件，逻辑大小 ${fmtSize(row.bytes)}。\n核对只读取文件，不会覆盖或修复。`);
        action('返回', () => deliveryPage(start));
        action('核对文件', () => inspectDelivery(row, start));
      });
    }
    if (start) action('上一页', () => deliveryPage(start - 10));
    if (start + 10 < deliveries.length) action('下一页', () => deliveryPage(start + 10));
  }
  async function inspectDelivery(row, start, input) {
    const request = {action:'inspect', expect:row.expect};
    if (row.privatePath) request.target = input.value;
    const current = reset('正在核对共享文件和保全副本…');
    try {
      const pending = api('/jobs/delivery', request);
      delete request.target;
      const report = await pending;
      if (!dialog.open || revision !== current) return;
      if (report.id !== row.id || report.target !== row.target || report.folder !== row.folder
          || report.privatePath !== row.privatePath || report.members.length !== row.count) throw new Error();
      const target = row.privatePath ? `刚输入的目标（任务 ${row.id}）` : row.target;
      const folder = row.privatePath ? `原目标旁的 ${row.folder}` : row.folder;
      const matches = report.matched === true && !!report.review;
      const locator = report.copyCode ? `\n保全核对码（请单独保管，勿公开）：${report.copyCode}\n本模式不提供离线副本核对命令，请保留整个工作区。` : '';
      const summary = matches ? '核对时一致。共享文件之后仍可能变化。'
        : '共享文件已变化或无法读取。请保留副本，手动核对，不要覆盖原件。';
      const files = report.members.map(m => {
        const pair = row.privatePath ? `${m.copy || '同名副本'} → ${m.suffix ? '文件后缀 ' + m.suffix : '主归档'}`
          : `${m.copy} → ${JSON.stringify(m.name)}`;
        return `${pair}\nSHA-256：${m.sha256}`;
      }).join('\n');
      reset(`${summary}\n共享路径：${target}\n保全目录：${folder}\n${files}`);
      action('保留记录并返回', () => deliveryPage(start));
      if (matches) action('接管文件…', () => {
        reset(`确认自行保管 ${target}？\n将移除这条核对记录，无法撤销。此操作不保证共享文件持续有效。\n保全目录不会自动删除，仍占用空间，请记下位置：\n${folder}${locator}`);
        action('取消并保留记录', () => deliveryPage(start));
        action('确认接管并移除记录', async () => {
          busy = true;
          reset('正在重新核对并提交，请勿重复操作…');
          let message;
          try {
            const result = await api('/jobs/delivery', {action:'take', expect:row.expect, confirm:true, review:report.review});
            if (result.custody !== 'manual' || result.folder !== row.folder) throw new Error();
            message = `已由你接管。未删除任何文件。接管不是覆盖授权；如需替换，请重新预览并确认。\n保全目录：${folder}${locator}`;
          } catch (_) {
            message = '无法确认接管结果，请刷新记录并重新核对，勿重复提交。';
          }
          busy = false;
          if (dialog.open) reset(message);
          refreshJobsNow();
        });
      });
    } catch (_) {
      if (dialog.open && revision === current) {
        reset(row.privatePath ? `无法核对，请检查完整路径及原目标旁的保全目录：\n${row.folder}`
          : `无法核对，请刷新记录并检查保全目录：\n${row.folder}`);
        action('返回', () => deliveryPage(start));
      }
    }
  }
  async function acknowledge(row) {
    busy = true;
    reset('正在确认，请勿重复操作…');
    let message;
    try {
      const result = await api('/jobs/review/ack', {confirm:true, expect:row.expect});
      if (result.ok !== true || result.acknowledged !== true) throw new Error();
      message = '已移除此条中断记录。文件未改动。';
    } catch (err) {
      message = err.data?.error || '无法确认结果，请重新查看，勿重复提交。';
    }
    busy = false;
    if (!dialog.open) return;
    reset(message);
    action('重新查看', () => page(0));
    refreshJobsNow();
  }
  function detail(row, start) {
    if (row.preserveClosure === true) {
      reset(`${row.title} · ${row.expect.id}\n${row.note}\n\n此记录用于核对中断现场和保全副本，不能移除。`);
      action('保留并返回', () => page(start));
      return;
    }
    const scope = row.scope === 'partial' ? `部分解压（${row.entries.length} 项）\n${row.entries.map(x => JSON.stringify(x)).join('\n')}`
      : row.scope === 'whole' ? '整包解压' : '范围未知或不适用';
    const extraNote = typeof row.recoveryNote === 'string' && row.recoveryNote.trim()
      && row.recoveryNote.trim() !== String(row.note || '').trim() ? `\n${row.recoveryNote}` : '';
    reset(`${row.title} · ${row.kind} · ${row.expect.id}\n来源：${row.source || '未记录'}\n目标：${row.dest || '未记录'}\n${row.note || ''}${extraNote}\n${scope}\n\n移除后无法再查看这条记录。不会删除文件或重新执行任务。`);
    action('保留并返回', () => page(start));
    if (row.retryable === true && row.canPrefill !== false && !recoveryHeld(row)) {
      action('预填重开，另行确认', () => {
        dialog.close();
        retryFromJob({id:row.expect.id});
      });
    }
    action('确认仅移除此记录', () => acknowledge(row));
  }
  async function page(start) {
    const current = reset('读取待确认记录…');
    try {
      const data = await api(`/jobs/review?start=${start}`);
      if (!dialog.open || revision !== current) return;
      reset(`中断任务 · 共 ${data.total} 条\n选择一条查看详情。普通历史清理不影响这些记录。`);
      for (const row of data.rows) action(`${row.title} · ${row.expect.id}`, () => detail(row, start));
      if (start) action('上一页', () => page(start - 10));
      if (start + 10 < data.total) action('下一页', () => page(start + 10));
    } catch (_) {
      if (dialog.open && revision === current) reset('读取失败，请关闭后重新查看。');
    }
  }
  dialog.showModal();
  if (deliveries) return deliveryPage(0);
  return page(0);
}

function queueNotice(data) {
  if (data?.code === 'queue_frozen' || data?.queuePaused === true) {
    if (!state.queueWarned) toast('队列已暂停，请核对任务状态，勿重复提交', 'err');
    state.queueWarned = true;
  }
  const count = data?.reviewCount;
  if (Number.isSafeInteger(count) && count >= 0) {
    if (count && count !== state.reviewCount) {
      toast(`另有 ${count} 个中断任务待确认，清理普通历史不会删除它们`, 'info');
    }
    state.reviewCount = count;
    reviewButton(count);
  }
  if (Array.isArray(data?.deliveries) && $('#q-clear')) {
    const rows = data.deliveries;
    let button = $('#q-delivery');
    if (!button) {
      button = document.createElement('button');
      button.id = 'q-delivery';
      button.type = 'button';
      button.className = 'btn quiet';
      $('#q-clear').before(button);
    }
    if (rows.length && rows.length !== state.deliveryCount) {
      toast(`有 ${rows.length} 个归档待核对，请到任务页查看保全副本`, 'info');
    }
    state.deliveryCount = rows.length;
    button.hidden = !rows.length;
    button.classList.toggle('hidden', !rows.length);
    button.textContent = `核对归档 (${rows.length})`;
    button.onclick = () => { if (rows.length) openReview(rows); };
  }
}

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
      if ($('.sheet-back, #review-dialog[open]')) return;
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
  viewSeq: 0,
  c: {
    items: [], format: '7z', level: 3, method: 'auto', threads: 0,
    serviceFormatApplied: false,
    splitId: 'none', splitBytes: 0, splitCustom: '',
    pw: '', encryptNames: true, excludeMeta: true, solid: true,
    par2: false, par2Pct: 5, par2Single: false,
    dest: '', name: '', touchedName: false, nameRev: 0,
    destTouched: false, destRev: 0, destPickSeq: 0, draftVersion: 0, draftEpoch: 0, draftIdentity: 1,
    preflightSeq: 0, preflightState: 'idle', preflightFailed: false,
    // 启动时表单的未编辑基线；用于区分“默认空草稿”与用户仍留在表单里的内容。
    defaults: {
      format: '7z', level: 3, method: 'auto', solid: true,
      excludeMeta: true, encryptNames: true,
      splitId: 'none', splitBytes: 0, splitCustom: '',
      par2: false, par2Pct: 5, par2Single: false, threads: 0,
    },
    target: '', exists: false, busy: false,
  },
  x: { path: '', info: null, pw: '', remember: false, dest: '', autoFolder: true,
       overwrite: 'rename', loading: false, error: '', expanded: false,
       // 意图层：唯一真相来源。旧字段 sel / selAll / selTouched 已被取代。
       clearedAll: false, roots: new Set(), exceptions: new Set(),
       intentRev: 0, opSeq: 0, editRev: 0,
       // AF-01/AF-02：异步预检的操作归属。每次预检领取单调 opId，
       // contextRev 标记归档/密码/取消造成的上下文失效，旧操作不得写回新状态。
       asyncOpId: 0, busyOp: null, contextRev: 0,
       // 逻辑数据层：loaded 可超过 800 条，与渲染行数分离（冻结稿 §2.2）
       loaded: new Map(), complete: false, childIndex: new Map(), rootList: [],
       dirCount: 0, maxDepth: 0,
       selSupported: false, busy: false, busyMsg: '',
       // AE-02：重试部分解压任务的范围保护（绑定 archiveSeq/path/意图）。
       scopeGuard: null,
       // AE-03：整包确认只属于一次提交链；输出配置/密码上下文变化用单调
       // 代次使旧待决回调失效（改后改回也不能复活旧回调）。
       extractChainSeq: 0, activeExtractChain: null,
       // E-04：选目录/解压到… 的统一选择器归属（并发逆序、迟到、异常、配置变化均作废）。
       destPickSeq: 0, activeDestPick: null, actionSeq: 0,
       // 完整目录请求生命周期：代次用来丢弃取消／切换归档后的迟到结果。
       archiveSeq: 0, entriesReq: 0, entriesLoading: false, entriesError: '',
       entriesController: null, entriesPromise: null, entriesOutcome: null,
       directoryMode: 'browse', directoryQuery: '', showPacked: false,
       directoryRev: 0, viewEntries: [], viewIndex: new Map(), viewKey: '',
       windowKey: '', scrollRaf: 0 },
  jobStatus: {},
  pollTimer: 0,
  cancelPending: new Set(),
  cancelAccepted: new Set(),
  removePending: new Set(),
  clearScope: null,
  clearBusy: false,
  clearInFlight: false,
  clearOpSeq: 0,
  clearOp: 0,
  openTaskSeq: 0,
  historyCount: 0,
  historyIds: [],
  historyLoadedFull: false,
  historySaveState: null,
  historySaveFailure: false,
  jobsRequest: 0,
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
const LEVEL_FALLBACK = 3;

/** 压缩级别归一：UI/引擎有效范围 0–5，非法值回退默认。 */
function normalizeLevel(value, fallback = LEVEL_FALLBACK) {
  if (value === null || value === undefined) return fallback;
  const text = String(value).trim();
  if (!text) return fallback;
  const n = Number(text);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(0, Math.min(5, Math.trunc(n)));
}

/** 同步级别滑块的可见名称、说明、读名与输入值（不推进草稿版本）。 */
function syncLevelControl() {
  const c = state.c;
  const level = normalizeLevel(c.level, LEVEL_FALLBACK);
  const input = $('#c-level');
  if (input) {
    input.value = String(level);
    // 原生 range 只有数字值；aria-valuetext 让读屏读出与可见名称一致的级别名。
    input.setAttribute('aria-valuetext', LEVEL_NAMES[level]);
    input.setAttribute('aria-describedby', 'c-level-hint');
  }
  $('#c-level-name').textContent = LEVEL_NAMES[level];
  $('#c-level-hint').textContent = LEVEL_HINTS[level];
}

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
    return {
      id: f.id, label: f.label,
      tag: unavailable ? '只读' : '', disabled: unavailable, title: f.create ? f.hint : '受保护工作区不提供此格式的创建功能',
    };
  });
  if (formats.length) buildSeg($('#c-format'), formats, c.format, (id) => {
    c.format = id;
    c.serviceFormatApplied = false;
    c.method = 'auto';
    bumpDraft();
    renderCompress();
    refreshTarget();
  });

  const fmt = (state.meta?.formats || []).find((f) => f.id === c.format);
  $('#c-format-hint').textContent = fmt ? fmt.hint : '';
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
  syncLevelControl();

  // split
  const presets = state.meta?.splitPresets || [];
  if (!$('#c-split').options.length) {
    $('#c-split').innerHTML = presets.map((p) => `<option value="${p.id}">${esc(p.label)}</option>`).join('');
  }
  $('#c-split').value = c.splitId;
  $('#c-split-custom').value = c.splitCustom || '';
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
      const pcts = (par2.percents || [3, 5, 10, 15]).slice();
      // 历史恢复可能带有预设之外但服务端允许的比例（0–50）：补一个选项，
      // 避免控件因无匹配 option 而显示空白、与 state/提交值不一致。
      if (c.par2 && !pcts.map(String).includes(String(c.par2Pct))) pcts.push(c.par2Pct);
      const pctSig = pcts.join(',');
      if (!pctSel.options.length || pctSel.dataset.sig !== pctSig) {
        pctSel.innerHTML = pcts.map((p) => `<option value="${p}">${p}%</option>`).join('');
        pctSel.dataset.sig = pctSig;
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
  $('#c-dest-text').textContent = '本次输出';
  $('#c-start').disabled = !has || c.busy;
  if ($('#c-replace')) {
    const restricted = state.meta?.legacyCopy && (!state.meta.sessionOutput || c.dest !== state.meta.sessionOutput
      || !['zip','7z'].includes(c.format) || c.items.some(i => dirName(i.path) === state.meta.sessionOutput));
    $('#c-replace').disabled = !has || c.busy || !!c.par2 || !!restricted;
    $('#c-replace').title = restricted ? '请从已导入项目中选择文件，并将 ZIP 或 7z 保存到“本次输出”' : '先核对同名归档清单';
  }
  $('#c-outhint').textContent = buildOutHint();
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
  // 提交等待中由“正在创建…”独占提示；空草稿保持引导语。
  if (c.busy) return '正在创建…';
  if (!c.items.length) return '选择文件后即可开始';
  const fmt = (state.meta?.formats || []).find((f) => f.id === c.format);
  const bits = [fmt ? fmt.label : c.format.toUpperCase()];
  bits.push(LEVEL_NAMES[normalizeLevel(c.level, LEVEL_FALLBACK)]);
  if (c.pw && (!fmt || fmt.encrypt !== false)) {
    bits.push(c.format === 'zip' ? 'AES-256 加密' : '加密' + (c.encryptNames ? ' + 隐藏文件名' : ''));
  }
  if (c.splitBytes > 0 && (!fmt || fmt.split !== false)) {
    bits.push('分卷 ' + fmtSize(c.splitBytes));
    if (['7z', 'zip', 'rar'].includes(c.format)) bits.push('新建时保存到独立 .parts 文件夹');
  }
  if (c.par2) bits.push(`恢复记录 ${c.par2Pct}%${c.par2Single ? ' · 单卷' : ''}`);
  if (c.exists === true) bits.push('同名文件将被自动改名');
  else if (c.preflightFailed) bits.push('未能确认同名文件，创建时由服务端检查');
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
  return state.meta?.sessionOutput || '';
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
  c.preflightSeq += 1;
  c.preflightState = 'idle';
  c.preflightFailed = false;
  c.threads = 0;
  c.draftEpoch += 1;
  c.draftIdentity = (c.draftIdentity || 0) + 1;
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
  // A newer draft generation (clear / history prefill / recompress) replaced the
  // form during the request: the old accepted response must not remove its
  // items or reset its name / destination / hidden threads.
  if (c.draftEpoch !== snapshot.draftEpoch) return;
  if (c.draftVersion === snapshot.version) {
    resetCompressDraft();
    return;
  }
  // Match by the exact submitted item instances, not by path: removing and
  // re-adding the same path creates a new entry that the old request must keep.
  const submitted = new Set(snapshot.items || []);
  c.items = c.items.filter((it) => !submitted.has(it));
  if (c.nameRev === snapshot.nameRev) {
    c.touchedName = false;
    c.name = defaultArchiveName();
  }
  if (c.destRev === snapshot.destRev) {
    c.destTouched = false;
    c.dest = defaultDestForItems(c.items);
  }
  // The accepted task is done; remaining/newly added inputs form an independent
  // draft and must not inherit an invisible historical thread setting. Pending
  // add/picker requests from the submitted draft must not land in it either.
  c.threads = 0;
  c.draftIdentity = (c.draftIdentity || 0) + 1;
  c.target = '';
  c.exists = false;
  c.preflightSeq += 1;
  c.preflightState = 'idle';
  c.preflightFailed = false;
  c.draftVersion += 1;
}

function parseSizeInput(text) {
  const m = String(text || '').trim().toLowerCase().match(/^([\d.]+)\s*([kmgt]?)b?$/);
  if (!m) return 0;
  const mult = { '': 1, k: 1024, m: 1024 ** 2, g: 1024 ** 3, t: 1024 ** 4 }[m[2]];
  return Math.round(parseFloat(m[1]) * mult);
}

/** Record the untouched form baseline once settings have been applied. */
function captureCompressDefaults() {
  const c = state.c;
  const presets = state.meta?.splitPresets || [];
  let splitBytes = 0;
  if (c.splitId === 'custom') splitBytes = parseSizeInput(c.splitCustom);
  else splitBytes = Math.max(0, Number((presets.find((p) => p.id === c.splitId) || {}).bytes) || 0);
  c.defaults = {
    format: c.format,
    level: c.level,
    method: c.method,
    solid: c.solid,
    excludeMeta: c.excludeMeta,
    encryptNames: c.encryptNames,
    splitId: c.splitId,
    splitBytes,
    splitCustom: c.splitId === 'custom' ? c.splitCustom : '',
    par2: c.par2,
    par2Pct: c.par2Pct,
    par2Single: c.par2Single,
    threads: c.threads,
  };
}

function preflightKey() {
  const c = state.c;
  if (!c.items.length) return '';
  return JSON.stringify([
    c.dest || dirName(c.items[0].path),
    $('#c-name').value || defaultArchiveName(),
    c.format,
    c.splitBytes,
  ]);
}

function targetFallbackPath() {
  const c = state.c;
  if (!c.items.length) return '—';
  const dest = c.dest || dirName(c.items[0].path);
  const name = ($('#c-name').value || defaultArchiveName());
  const ext = cFormatExt();
  const output = name.toLowerCase().endsWith(ext) ? name : name + ext;
  const suffix = c.splitBytes > 0 && ['7z','zip','rar'].includes(c.format) ? '.parts' : '';
  return midEllipsis(shortPath(join(dest, output + suffix)), 56);
}

let targetScheduleSeq = 0;

const runTargetPreflight = debounce(async () => {
  const c = state.c;
  if (c.preflightSeq !== targetScheduleSeq) return;   // reset/refresh 已使本次调度过期
  if (!c.items.length) return;
  const identity = c.draftIdentity;
  const seq = c.preflightSeq;
  const key = preflightKey();
  const dest = c.dest || dirName(c.items[0].path);
  const name = ($('#c-name').value || defaultArchiveName());
  const format = c.format;
  const current = () => state.c === c && identity === c.draftIdentity
    && seq === c.preflightSeq && key === preflightKey();
  try {
    const r = await api('/preflight', { destDir: dest, name, format, splitBytes: c.splitBytes });
    if (!current()) return;   // 旧草稿/旧请求/同键重建的旧响应不得覆盖
    c.target = r.target;
    c.exists = r.exists === true;
    c.preflightState = 'ok';
    c.preflightFailed = false;
    // 提交中必须以“正在创建…”优先；只更新状态，不写状态提示。
    if (!c.busy) {
      $('#c-outpath').textContent = midEllipsis(shortPath(r.target), 56);
      $('#c-outhint').textContent = buildOutHint();
    }
  } catch (err) {
    if (!current()) return;   // 过期/失败请求不得写新草稿或旧重名提示
    c.target = '';
    c.exists = null;          // 未知不是“无重名”
    c.preflightState = 'error';
    c.preflightFailed = true;
    if (!c.busy) {
      $('#c-outpath').textContent = targetFallbackPath();
      $('#c-outhint').textContent = buildOutHint();
    }
  }
}, 220);

function refreshTarget() {
  const c = state.c;
  // 任何会改变目标/名称/格式/草稿的变化都立即作废旧预检与旧重名提示，
  // 不等 220ms 防抖结束，避免旧提示残留或旧响应误写。
  c.preflightSeq += 1;
  c.target = '';
  if (!c.items.length) {
    c.exists = false;
    c.preflightState = 'idle';
    c.preflightFailed = false;
    if (!c.busy) $('#c-outpath').textContent = '—';
    return;
  }
  c.exists = null;            // 检查中：不沿用旧重名，也不宣称无重名
  c.preflightState = 'checking';
  c.preflightFailed = false;
  if (!c.busy) {
    $('#c-outpath').textContent = targetFallbackPath();
    $('#c-outhint').textContent = buildOutHint();
  }
  targetScheduleSeq = c.preflightSeq;
  runTargetPreflight();
}

/* ---------------------------------------------------------------- extract UI */
function overHintText(mode) {
  if (mode === 'overwrite' && state.meta?.sessionOutput) return '仅本次输出内的整包支持替换，须逐项核对清单；原件将单独保全';
  if (mode === 'overwrite') return '目标目录内的同名旧文件会被替换，无法撤销';
  if (mode === 'skip') return '保留旧文件，对应的新文件不写入';
  return '保留旧文件，新解出的文件自动换名写入';
}

// R16: extract-owned decisions are page-owned dialogs.  Asking for another
// modal from the extract flow never stacks on top of an unrelated sheet and
// switching page / archive / password context dismisses the stale dialog.
const extractModalClosers = new Set();
function dismissExtractDialogs() {
  for (const close of Array.from(extractModalClosers)) {
    try { close(); } catch (_) { /* already gone */ }
  }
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
function ensureLoadedState() {
  const x = state.x;
  if (!x.path) {
    return { promise: Promise.resolve(false), outcome: { status: 'missing' } };
  }
  if (x.complete) {
    return { promise: Promise.resolve(true), outcome: { status: 'ok' } };
  }
  if (x.entriesPromise) {
    return {
      promise: x.entriesPromise,
      outcome: x.entriesOutcome || { status: 'pending' },
    };
  }
  const archiveSeq = x.archiveSeq;
  const request = ++x.entriesReq;
  const path = x.path;
  const password = x.pw;
  const passwordRevision = x.passwordRevision || 0;
  const controller = new AbortController();
  const outcome = { status: 'pending', request };
  x.entriesController = controller;
  x.entriesLoading = true;
  x.entriesError = '';
  const promise = api('/entries', { path, password }, { signal: controller.signal })
    .then((r) => {
      if (x.archiveSeq !== archiveSeq || x.entriesReq !== request || x.path !== path
          || (x.passwordRevision || 0) !== passwordRevision) {
        if (outcome.status === 'pending') outcome.status = 'stale';
        return false;
      }
      ingestEntries(r.entries || [], true);
      x.directoryRev += 1;
      x.viewKey = '';
      outcome.status = 'ok';
      return true;
    })
    .catch((err) => {
      if (x.archiveSeq !== archiveSeq || x.entriesReq !== request || x.path !== path
          || (x.passwordRevision || 0) !== passwordRevision) {
        if (outcome.status === 'pending') outcome.status = 'stale';
        return false;
      }
      const aborted = err && err.name === 'AbortError';
      x.entriesError = aborted ? '' : String((err && err.message) || err);
      outcome.status = aborted ? 'cancelled' : 'error';
      return false;
    })
    .finally(() => {
      if (x.entriesReq !== request) return;
      x.entriesLoading = false;
      x.entriesController = null;
      x.entriesPromise = null;
      x.entriesOutcome = null;
    });
  x.entriesPromise = promise;
  x.entriesOutcome = outcome;
  return { promise, outcome };
}
function ensureLoaded() {
  return ensureLoadedState().promise;
}

/** 取消只中断前端等待并让迟到结果过期；不声称终止后端列举。 */
function cancelFullDirectory() {
  const x = state.x;
  if (x.entriesOutcome && x.entriesOutcome.status === 'pending') {
    x.entriesOutcome.status = 'cancelled';
  }
  x.entriesReq += 1;
  if (x.entriesController) {
    try { x.entriesController.abort(); } catch (_) { /* already gone */ }
  }
  x.entriesController = null;
  x.entriesPromise = null;
  x.entriesOutcome = null;
  x.entriesLoading = false;
  // 主动取消目录读取：使等待该请求的异步预检立即失效并释放自己的 busy。
  x.contextRev = (x.contextRev || 0) + 1;
  if (x.busyOp != null) {
    x.busyOp = null;
    x.busy = false;
    x.busyMsg = '';
  }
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
  // Release only the outgoing archive's controls. Its callbacks lose ownership.
  x.actionPending = false;
  $('#x-panel .actionbar')?.removeAttribute('aria-busy');
  const verify = $('#x-verify');
  if (verify) { verify.disabled = false; verify.textContent = '验证'; }
  x.editRev = (x.editRev || 0) + 1;
  x.entriesReq += 1;
  x.entriesLoading = false;
  x.entriesError = '';
  x.entriesController = null;
  x.entriesPromise = null;
  x.entriesOutcome = null;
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
  x.busyOp = null;
  x.contextRev = (x.contextRev || 0) + 1;
  x.scopeGuard = null;
  x.activeExtractChain = null;
  x.activeDestPick = null;
  x.selSupported = false;
  dismissExtractDialogs();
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
  x.entriesOutcome = null;
  x.entriesLoading = false;
  x.entriesError = '';
  x.expanded = false;
  // 密码/目录上下文复位同样使旧异步预检失效，并清掉它自己持有的 busy。
  x.busy = false;
  x.busyMsg = '';
  x.busyOp = null;
  x.contextRev = (x.contextRev || 0) + 1;
  // AE-03：密码上下文变化使旧提交链/待决弹窗回调失效（不改 guard 本身）。
  x.editRev = (x.editRev || 0) + 1;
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
  dismissExtractDialogs();
}

/**
 * 可恢复预检状态机（冻结稿 §1.3）。
 * 任一阶段过期／取消／失败／超限都不改真实意图。
 *
 * 关键：先用 needsAnyLevel 符号化判断缺哪些层，**不要先 simulate** ——
 * simulate 会在缺子层时经 splitIn 抛不变式违例，使状态机失去加载机会。
 */
function precheckContextMatches(snap) {
  const x = state.x;
  return !!snap && snap.opId !== undefined
    && x.archiveSeq === snap.archiveSeq && x.path === snap.path
    && (x.passwordRevision || 0) === snap.passwordRevision
    && (x.contextRev || 0) === snap.contextRev;
}

async function precheck(op, snap) {
  const x = state.x;
  const stale = () => x.intentRev !== snap.rev || x.opSeq !== snap.opSeq
    || x.busyOp !== snap.opId || !precheckContextMatches(snap);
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
    const pending = ensureLoadedState();
    const ok = await pending.promise;
    if (stale()) return { ok: false, reason: 'stale' };
    if (!ok) {
      const status = pending.outcome && pending.outcome.status;
      if (status === 'cancelled') return { ok: false, reason: 'cancelled' };
      if (status === 'stale') return { ok: false, reason: 'stale' };
      return { ok: false, reason: 'load-failed' };
    }
    const cap = capCheck();
    if (!cap.ok) return { ok: false, reason: 'cap', detail: cap };
  }
  return { ok: false, reason: 'load-failed' };
}

/** 提交已预检的 next —— 不重放 apply(op)。 */
function commit(next, snap) {
  const x = state.x;
  if (x.intentRev !== snap.rev || x.opSeq !== snap.opSeq) return false;
  if (snap.opId !== undefined
      && (x.busyOp !== snap.opId || !precheckContextMatches(snap))) return false;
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
  const opId = (x.asyncOpId = (x.asyncOpId || 0) + 1);
  snap.opId = opId;
  snap.archiveSeq = x.archiveSeq;
  snap.path = x.path;
  snap.passwordRevision = x.passwordRevision || 0;
  snap.contextRev = x.contextRev || 0;
  x.busyOp = opId;
  x.busy = true;
  x.busyMsg = '正在确认选择范围…';
  updateSelectionUI();
  let res;
  try {
    res = await precheck(op, snap);
  } catch (err) {
    res = { ok: false, reason: 'error', detail: err };
  }
  // 只有仍拥有 busy 的当前预检可以清理 busy、提示或刷新 UI；
  // 被切包/同路径重开/密码上下文/取消/新预检取代的旧完成静默退出。
  if (x.busyOp !== opId) return;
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
  } else if (res.reason === 'error') {
    toast((res.detail && res.detail.message) || '无法读取完整目录，选择未变更', 'err');
  }
  // 过期/取消不提示；但若本操作仍是最新持锁者，必须释放自己的 busy。
  x.busyOp = null;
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

function scopeGuardActive(x) {
  const g = x.scopeGuard;
  return !!(g && g.archiveSeq === x.archiveSeq && g.path === x.path);
}
function bumpExtractEdit() {
  state.x.editRev = (state.x.editRev || 0) + 1;
}
function currentExtractPageToken() {
  return { view: state.view, viewSeq: state.viewSeq || 0 };
}
function pageTokenMatches(token) {
  return !!token && token.view === state.view
    && token.viewSeq === (state.viewSeq || 0);
}
function canUseExtractPage(token) {
  return pageTokenMatches(token) && !$('.sheet-back, #review-dialog[open]');
}
function extractChainPageMatches(chain) {
  return !!chain && chain.view === state.view
    && chain.viewSeq === (state.viewSeq || 0);
}
function extractModalAvailable(chain) {
  return extractChainPageMatches(chain) && !$('.sheet-back, #review-dialog[open]');
}
function notifyExtractModalUnavailable(x, chain) {
  if (!extractChainMatches(x, chain)) return false;
  if (!extractChainPageMatches(chain)) {
    toast('已离开解压页，未提交；请回到解压页重新开始解压', 'info');
    return true;
  }
  if ($('.sheet-back, #review-dialog[open]')) {
    toast('另有弹窗打开，未显示解压确认；请关闭弹窗后重新开始解压', 'info');
    return true;
  }
  return false;
}
function createExtractChain(x) {
  return {
    id: (x.extractChainSeq = (x.extractChainSeq || 0) + 1),
    archiveSeq: x.archiveSeq,
    path: x.path,
    intentRev: x.intentRev,
    passwordRevision: x.passwordRevision || 0,
    editRev: x.editRev || 0,
    remember: x.remember,
    dest: x.dest,
    autoFolder: x.autoFolder,
    overwrite: x.overwrite,
    view: state.view,
    viewSeq: state.viewSeq || 0,
    confirmed: false,
  };
}
function extractChainMatches(x, chain) {
  return !!chain && chain === x.activeExtractChain
    && extractChainPageMatches(chain)
    && chain.archiveSeq === x.archiveSeq && chain.path === x.path
    && chain.intentRev === x.intentRev
    && chain.passwordRevision === (x.passwordRevision || 0)
    && chain.editRev === (x.editRev || 0)
    && chain.remember === x.remember && chain.dest === x.dest
    && chain.autoFolder === x.autoFolder && chain.overwrite === x.overwrite;
}
function endExtractChain(x, chain) {
  if (!chain || x.activeExtractChain !== chain) return;
  x.activeExtractChain = null;
  updateSelectionUI();
}
function destPickContext() {
  const x = state.x;
  return {
    archiveSeq: x.archiveSeq,
    path: x.path,
    intentRev: x.intentRev,
    passwordRevision: x.passwordRevision || 0,
    editRev: x.editRev || 0,
    view: state.view,
    viewSeq: state.viewSeq || 0,
    remember: x.remember,
    dest: x.dest,
    autoFolder: x.autoFolder,
    overwrite: x.overwrite,
    busy: !!x.busy,
    loading: !!x.loading,
    complete: !!x.complete,
    actionSeq: x.actionSeq || 0,
    chainSeq: x.extractChainSeq || 0,
    selSupported: !!x.selSupported,
  };
}
function destContextMatches(c) {
  if (!c) return true;
  const x = state.x;
  return c.archiveSeq === x.archiveSeq && c.path === x.path
    && c.intentRev === x.intentRev
    && c.passwordRevision === (x.passwordRevision || 0)
    && c.editRev === (x.editRev || 0)
    && c.view === state.view && c.viewSeq === (state.viewSeq || 0)
    && c.remember === x.remember && c.dest === x.dest
    && c.autoFolder === x.autoFolder && c.overwrite === x.overwrite
    && c.busy === !!x.busy && c.loading === !!x.loading
    && c.complete === !!x.complete
    && c.actionSeq === (x.actionSeq || 0)
    && c.chainSeq === (x.extractChainSeq || 0)
    && c.selSupported === !!x.selSupported;
}
function beginDestPick(mode) {
  const x = state.x;
  const ticket = {
    id: (x.destPickSeq = (x.destPickSeq || 0) + 1),
    mode,
    ctx: destPickContext(),
  };
  x.activeDestPick = ticket;
  return ticket;
}
function destPickOwns(ticket) {
  const x = state.x;
  const active = x.activeDestPick;
  return !!(ticket && active && active.id === ticket.id
    && destContextMatches(ticket.ctx) && !$('.sheet-back, #review-dialog[open]'));
}
function destPickMismatchReason(ticket) {
  if (!ticket) return 'context';
  const x = state.x;
  if (ticket.ctx.view !== state.view
      || ticket.ctx.viewSeq !== (state.viewSeq || 0)) return 'page';
  if ($('.sheet-back, #review-dialog[open]')) return 'modal';
  return 'context';
}
function endDestPick(ticket) {
  const x = state.x;
  if (ticket && x.activeDestPick && x.activeDestPick.id === ticket.id) x.activeDestPick = null;
}
async function pickDestOwned(mode, pickOpts, extraValid) {
  const ticket = beginDestPick(mode);
  let paths;
  try {
    paths = await pick('dest', pickOpts);
  } catch (err) {
    const stale = !destPickOwns(ticket);
    const reason = stale ? destPickMismatchReason(ticket) : '';
    endDestPick(ticket);
    return { ok: false, stale, error: err, reason };
  }
  const extraOk = !extraValid || !!extraValid();
  if (!destPickOwns(ticket) || !extraOk) {
    const reason = extraOk ? destPickMismatchReason(ticket) : 'context';
    endDestPick(ticket);
    return { ok: false, stale: true, reason };
  }
  if (!Array.isArray(paths) || !paths.length) {
    endDestPick(ticket);
    return { ok: false, cancelled: true };
  }
  endDestPick(ticket);
  return { ok: true, path: paths[0], ticket };
}
// The await in each caller yields once more after endDestPick.
function commitDestPick(result) {
  const { ticket, path } = result;
  if (!ticket || ticket.id !== state.x.destPickSeq || state.x.activeDestPick
      || typeof path !== 'string' || !path.trim() || !destContextMatches(ticket.ctx)
      || $('.sheet-back, #review-dialog[open]')) return false;
  state.x.dest = path;
  return true;
}
function scopeGuardConfirmed(x) {
  const chain = x.activeExtractChain;
  return !!(scopeGuardActive(x) && chain && chain.confirmed
    && chain.archiveSeq === x.archiveSeq && chain.path === x.path
    && chain.intentRev === x.intentRev
    && chain.editRev === (x.editRev || 0));
}
function scopeGuardBlocksWhole(x) {
  return scopeGuardActive(x) && !scopeGuardConfirmed(x);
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
    const guardWhole = counts?.whole && scopeGuardBlocksWhole(x);
    start.disabled = n === 0 || !!x.error || x.busy;
    const label = guardWhole ? '确认整包解压'
      : truncatedWhole ? '解压整个归档' : `解压选中 ${n} 项`;
    start.innerHTML = `${label}<kbd>⌘↵</kbd>`;
  } else {
    start.disabled = !x.info || !!x.error;
    const label = scopeGuardBlocksWhole(x) ? '确认整包解压' : '开始解压';
    start.innerHTML = `${label}<kbd>⌘↵</kbd>`;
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
  const canMerge = dirName(x.path) === state.meta?.sessionOutput && /[.](zip|7z)$/i.test(x.path);
  $('#x-over option[value="overwrite"]').disabled = !canMerge;
  if (x.overwrite === 'overwrite' && !canMerge) x.overwrite = 'rename';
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
  const passwordInvalid = !!(x.error && (info.needsPassword || info.encrypted || x.pw));
  if ($('#x-pw')) $('#x-pw').setAttribute('aria-invalid', String(passwordInvalid));
  // Only the persistent alert announces failures; the field description is for guidance.
  $('#x-pw-status').textContent = x.error ? '' : '仅本次使用，不保存密码';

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
    $('#x-dest-text').textContent = '本次输出';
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

  $('#x-dest-text').textContent = '本次输出';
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
  const recNote = typeof job.recoveryNote === 'string' ? job.recoveryNote.trim() : '';
  const recHtml = recNote
    ? `<div class="job-recovery" style="flex:0 0 100%;min-width:0;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;user-select:text;margin-top:4px">${esc(recNote)}</div>`
    : '';
  if (job.status === 'running') {
    const bits = [job.phase || '处理中'];
    if (job.item) bits.push(job.item);
    if (fmtSpeed(job.speed)) bits.push(fmtSpeed(job.speed));
    const eta = job.eta != null && job.percent > 2 ? fmtEta(job.eta) : '';
    if (eta) bits.push(eta);
    return bits.map((b) => esc(b)).join('<span class="sep">·</span>') + recHtml;
  }
  if (job.status === 'queued') return '等待中 · 前面还有任务' + recHtml;
  if (job.status === 'generated') return '归档已生成 · 请在“核对归档”中检查共享文件' + recHtml;
  if (job.status === 'handed') return '已由你接管 · 保全文件未删除' + recHtml;
  if (job.status === 'done') {
    const bits = [];
    if (job.result?.preservedOriginals) bits.push(`原件已保全：${job.result.preservedOriginals}`);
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
    return bits.map((b) => esc(b)).join('<span class="sep">·</span>') + recHtml;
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
    return `<span style="color:var(--err)">${esc(short)}</span>${detail}${recHtml}`;
  }
  if (job.status === 'interrupted') {
    const mode = (job.result && job.result.mode) || job.mode || '';
    const summary = (mode === 'install-pending' || mode === 'overwrite-install-pending')
      ? '安装结果待核对，请核对目标目录，勿重复提交'
      : '任务已中断，请核对以下现场说明';
    const note = typeof job.note === 'string' ? job.note.trim() : '';
    const noteHtml = note && note !== recNote
      ? `<div class="job-note" style="flex:0 0 100%;min-width:0;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;user-select:text;margin-top:4px">${esc(note)}</div>` : '';
    return `<span style="flex:0 0 100%;white-space:normal;color:var(--warn,var(--err))">${esc(summary)}</span>${noteHtml}${recHtml}`;
  }
  return (job.kind === 'extract' ? '已取消，部分文件可能已写入，请检查目标目录' : '已取消') + recHtml;
}

/* The queue re-renders on every poll (450 ms while something runs).  Replacing
   innerHTML there threw away keyboard focus and any text the user was selecting
   -- which is exactly what you want to do with a long error message.  So the
   list is built once per job and then patched in place. */
const QNODES = new Map();          // job id -> card element

/* An accepted extraction cancellation precedes publication. Never promise
   rollback once the worker has crossed the durable commit boundary. */
function cancelHint(job) {
  if (job.kind === 'extract') {
    if (job.mode === 'merge') {
      return '取消任务（提交前取消会清理暂存文件，保留目标目录和所有原文件；开始提交后不能取消）';
    }
    return '取消任务（提交前取消会清理暂存文件，不创建解压子目录；开始提交后不能取消）';
  }
  if (job.kind === 'compress') {
    return '取消任务（提交前取消保留原文件，可能留下暂存归档或分卷；开始提交后不能取消）';
  }
  return '取消任务（已写出的文件会保留）';
}

function retryHint(job) {
  const tail = '；只预填原参数，确认后再开始，不会自动排队';
  if (job.kind === 'extract') {
    if (job.mode === 'merge') return '重试这个任务（合并时需重新确认同名文件替换，提交后无法撤销' + tail + '）';
    return '重试这个任务（目标已存在时需重新选择处理方式' + tail + '）';
  }
  if (job.kind === 'compress') return '重试这个任务（按上次参数预填，确认后再开始，不会自动排队）';
  return '重试这个任务（预填原参数，确认后再开始）';
}

function cancelInProgress(job) {
  if (!job) return false;
  if (state.cancelPending && state.cancelPending.has(job.id)) return true;
  if (state.cancelAccepted && state.cancelAccepted.has(job.id)) return true;
  return job.status === 'running' && String(job.phase || '').includes('取消');
}

function recoveryHeld(job) {
  return job.errorCode === 'recovery_hold' || [job.mode, job.result?.mode].some(
    mode => mode === 'install-pending' || mode === 'overwrite-install-pending');
}

function jobActions(job) {
  const actions = [];
  const hasRecNote = typeof job.recoveryNote === 'string' && job.recoveryNote.trim() !== '';
  if (job.savingPassword || recoveryHeld(job)) return actions;
  if ((job.status === 'running' || job.status === 'queued') && !job.savingPassword && !job.commitStarted) {
    const hint = cancelHint(job);
    if (cancelInProgress(job)) {
      const busyHint = '取消请求已受理，任务正在结束…';
      actions.push(`<button class="icon-btn" data-cancel="${esc(job.id)}" disabled title="${esc(busyHint)}" aria-label="${esc(busyHint)}">${icon('i-stop')}</button>`);
    } else {
      actions.push(`<button class="icon-btn" data-cancel="${job.id}" title="${esc(hint)}" aria-label="${esc(hint)}">${icon('i-stop')}</button>`);
    }
  }
  if (job.status === 'error' || job.status === 'cancelled') {
    // retryPrefill 只支持压缩/解压；其他及未知类型不显示无法兑现的入口，
    // 移除按钮照常保留。
    if (job.canPrefill !== false && (job.kind === 'compress' || job.kind === 'extract')) {
      const hint = retryHint(job);
      actions.push(`<button class="btn ghost" data-retry="${job.id}" title="${esc(hint)}" aria-label="${esc(hint)}">重试</button>`);
    }
  }
  if (job.status === 'interrupted') {
    if (job.canPrefill !== false && (job.kind === 'compress' || job.kind === 'extract')
        && job.result?.retryable === true) {
      const hint = retryHint(job);
      actions.push(`<button class="btn ghost" data-retry="${job.id}" title="${esc(hint)}" aria-label="${esc(hint)}">重试</button>`);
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
  const hasRecNote = typeof job.recoveryNote === 'string' && job.recoveryNote.trim() !== '';
  const pctText = job.status === 'running' ? Math.round(pct) + '%'
    : job.status === 'generated' ? '待核对' : job.status === 'handed' ? '已接管'
    : job.status === 'queued' ? '等待中'
    : job.status === 'interrupted' ? '中断'
    : hasRecNote || recoveryHeld(job) ? '待核对'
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
  sub.style.flexWrap = (job.status === 'interrupted' || hasRecNote) ? 'wrap' : '';

  const bar = el.querySelector('.bar');
  // 结束态收起贯穿整行的进度条：完成不再是满宽绿条，失败/取消同理，
  // 状态由文字与图标承载（详见任务书 §5.3「收起长进度条」）。
  const finished = ['done','error','cancelled','generated','handed','interrupted'].includes(job.status);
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
  if (!item || item.status === 'interrupted' || recoveryHeld(item)) return '';
  if (typeof item.recoveryNote === 'string' && item.recoveryNote.trim()) return '';
  return (item.outputs && item.outputs[0]) || item.destPath || item.srcPath || '';
}

function historyLabel(item) {
  if (item.status === 'interrupted') return '中断';
  if (item.status === 'generated') return '待核对';
  if (item.status === 'handed') return '已接管';
  return item.status === 'done' ? '已完成' : item.status === 'error' ? '失败' : '已取消';
}

function normEntry(path) {
  return String(path ?? '').replace(/\/+$/, '');
}

/** 草稿里是否还有会被一次压缩预填替换掉的内容。
 *  只看真正留在表单里的内容，不依赖可能因清空列表而复位的瞬态标记。 */
function compressDraftHasWork() {
  const c = state.c;
  if (c.items.length || c.name || c.dest || c.pw) return true;
  const d = c.defaults || {};
  const v = (key, fallback) => (Object.prototype.hasOwnProperty.call(d, key) ? d[key] : fallback);
  return c.format !== v('format', '7z')
    || c.level !== v('level', 3)
    || c.method !== v('method', 'auto')
    || c.solid !== v('solid', true)
    || c.excludeMeta !== v('excludeMeta', true)
    || c.encryptNames !== v('encryptNames', true)
    || c.splitId !== v('splitId', 'none')
    || (c.splitCustom || '') !== v('splitCustom', '')
    || Number(c.splitBytes || 0) !== Number(v('splitBytes', 0))
    || c.par2 !== v('par2', false)
    || c.par2Pct !== v('par2Pct', 5)
    || c.par2Single !== v('par2Single', false)
    || Number(c.threads || 0) !== Number(v('threads', 0));
}

/** Finder 独立请求的归属判断：草稿是否已有与该请求无关的手动内容/编辑。
 *  与 compressDraftHasWork 的区别仅在于：上一次独立 Finder 请求按 serviceFormat
 *  留下的格式不算手动编辑；用户亲手改格式（format 回调）会把标记清掉。 */
function compressDraftHasUnrelatedWork() {
  const c = state.c;
  if (c.items.length || c.name || c.dest || c.pw) return true;
  const d = c.defaults || {};
  const v = (key, fallback) => (Object.prototype.hasOwnProperty.call(d, key) ? d[key] : fallback);
  const serviceFmt = state.settings.serviceFormat || '';
  const formatOwnedByService = c.serviceFormatApplied === true
    && !!serviceFmt && c.format === serviceFmt;
  if (c.format !== v('format', '7z') && !formatOwnedByService) return true;
  return c.level !== v('level', 3)
    || c.method !== v('method', 'auto')
    || c.solid !== v('solid', true)
    || c.excludeMeta !== v('excludeMeta', true)
    || c.encryptNames !== v('encryptNames', true)
    || c.splitId !== v('splitId', 'none')
    || (c.splitCustom || '') !== v('splitCustom', '')
    || Number(c.splitBytes || 0) !== Number(v('splitBytes', 0))
    || c.par2 !== v('par2', false)
    || c.par2Pct !== v('par2Pct', 5)
    || c.par2Single !== v('par2Single', false)
    || Number(c.threads || 0) !== Number(v('threads', 0));
}

/** 人类可读地被替换内容清单；绝不包含密码值。 */
function compressDraftImpact() {
  const c = state.c;
  const d = c.defaults || {};
  const v = (key, fallback) => (Object.prototype.hasOwnProperty.call(d, key) ? d[key] : fallback);
  const parts = [];
  if (c.items.length) parts.push(`列表中的 ${c.items.length} 项`);
  if (c.name) parts.push('当前归档名称');
  if (c.dest) parts.push('当前保存位置');
  if (c.pw) parts.push('已输入的密码');
  const changed = [];
  if (c.format !== v('format', '7z')) changed.push('格式');
  if (c.level !== v('level', 3)) changed.push('压缩级别');
  if (c.method !== v('method', 'auto')) changed.push('压缩方法');
  if (c.solid !== v('solid', true)) changed.push('固实压缩');
  if (c.excludeMeta !== v('excludeMeta', true)) changed.push('元数据排除');
  if (c.encryptNames !== v('encryptNames', true)) changed.push('文件名加密');
  if (c.splitId !== v('splitId', 'none') || (c.splitCustom || '') !== v('splitCustom', '')
      || Number(c.splitBytes || 0) !== Number(v('splitBytes', 0))) changed.push('分卷设置');
  if (c.par2 !== v('par2', false) || c.par2Pct !== v('par2Pct', 5)
      || c.par2Single !== v('par2Single', false)) changed.push('恢复记录');
  if (Number(c.threads || 0) !== Number(v('threads', 0))) changed.push('线程设置');
  if (changed.length) parts.push('已修改的' + changed.join('、'));
  if (!parts.length) parts.push('当前草稿设置');
  return parts;
}

/* ------------------------------------------------ clear confirmation flow */
const CLEAR_ARM_MS = 3500;
let clearArm = null;              // { key, scope } captured at confirmation
let clearArmTimer = 0;

function toClearScope(value) {
  if (!value || typeof value !== 'object') return null;
  const jobIds = (Array.isArray(value.jobIds) ? value.jobIds : [])
    .map((x) => String(x)).sort();
  const jobState = (Array.isArray(value.jobState) ? value.jobState : [])
    .filter((row) => Array.isArray(row) && row.length >= 3)
    .map((row) => [String(row[0]), String(row[1]), !!row[2]])
    .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  const historyIds = (Array.isArray(value.historyIds) ? value.historyIds : [])
    .map((x) => String(x ?? ''));
  const historyCount = Number.isFinite(Number(value.historyCount))
    ? Number(value.historyCount) : historyIds.length;
  const retainedSaving = Number.isFinite(Number(value.retainedSaving))
    ? Number(value.retainedSaving)
    : jobState.filter((row) => row[2]).length;
  return { jobIds, jobState, historyIds, historyCount, retainedSaving };
}

function localClearScope() {
  const jobs = state.jobs || [];
  const jobState = [];
  const removable = [];
  let retainedSaving = 0;
  for (const job of jobs) {
    const status = String(job.status || '');
    const saving = !!job.savingPassword;
    jobState.push([String(job.id), status, saving]);
    if (saving) retainedSaving += 1;
    if (status !== 'running' && status !== 'queued' && !saving) removable.push(String(job.id));
  }
  jobState.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  const historyIds = (Array.isArray(state.historyIds) ? state.historyIds
    : (state.history || []).map((item) => String(item.id ?? ''))).map(String);
  const historyCount = Number.isFinite(Number(state.historyCount))
    ? Number(state.historyCount) : historyIds.length;
  return toClearScope({ jobIds: removable, jobState, historyIds, historyCount, retainedSaving });
}

function clearScopeFromState() {
  return state.clearScope ? toClearScope(state.clearScope) : localClearScope();
}

function clearScopeKey(scope) {
  if (!scope) return '';
  return JSON.stringify({
    jobIds: scope.jobIds,
    jobState: scope.jobState,
    historyIds: scope.historyIds,
    historyCount: scope.historyCount,
  });
}

function clearScopeInfo(scope) {
  const cards = scope && scope.jobIds ? scope.jobIds.length : 0;
  const history = scope ? Number(scope.historyCount) || 0 : 0;
  const visibleHistory = Math.min(history, 20);
  const parts = [];
  if (cards > 0) parts.push(`${cards} 个可移除任务`);
  if (history > 0) {
    parts.push(history > 20
      ? `${history} 条历史记录（列表显示最近 ${visibleHistory} 条）`
      : `${history} 条历史记录`);
  }
  return {
    cards, history, visibleHistory, parts,
    clearable: cards + history > 0,
    retainedSaving: scope ? Number(scope.retainedSaving) || 0 : 0,
  };
}

function clearButtonLabel(scope) {
  const info = clearScopeInfo(scope);
  if (info.cards > 0 && info.history > 0) {
    return `清理已完成（${info.cards} 个任务 · ${info.history} 条历史）`;
  }
  if (info.cards > 0) return `清理已完成（${info.cards} 个任务）`;
  if (info.history > 0) return `清除历史（${info.history} 条）`;
  return '清理已完成';
}

function clearConfirmText(scope) {
  const info = clearScopeInfo(scope);
  return `确认清理：${info.parts.join('、')}？不改动输出文件、待确认记录、旧版本数据或系统备份`;
}

function refreshClearButton() {
  const btn = $('#q-clear');
  if (!btn) return;
  const scope = clearScopeFromState();
  const info = clearScopeInfo(scope);
  if (clearArm) {
    if (!info.clearable || clearScopeKey(scope) !== clearArm.key) {
      // 列表/任务状态/历史集合已变化：原确认过期，撤销确认，要求重新点击确认。
      if (clearArmTimer) { clearTimeout(clearArmTimer); clearArmTimer = 0; }
      clearArm = null;
      delete btn.dataset.armed;
    } else {
      btn.dataset.armed = '1';
      btn.dataset.label = clearButtonLabel(scope);
      btn.textContent = clearConfirmText(scope);
      btn.disabled = !info.clearable || state.clearBusy;
      return;
    }
  }
  if (!clearArm) {
    delete btn.dataset.armed;
    delete btn.dataset.label;
    btn.textContent = clearButtonLabel(scope);
    btn.disabled = !info.clearable || state.clearBusy;
  }
}

function armClearButton(scope) {
  const btn = $('#q-clear');
  if (!btn) return;
  if (clearArmTimer) clearTimeout(clearArmTimer);
  const armed = clearArm = { key: clearScopeKey(scope), scope: toClearScope(scope) };
  btn.dataset.armed = '1';
  btn.dataset.label = clearButtonLabel(scope);
  btn.textContent = clearConfirmText(scope);
  btn.disabled = false;
  clearArmTimer = setTimeout(() => {
    if (clearArm !== armed) return;   // 旧计时器即使迟到也不得撤销新确认
    clearArm = null;
    clearArmTimer = 0;
    refreshClearButton();
  }, CLEAR_ARM_MS);
}

function disarmClearButton() {
  if (clearArmTimer) { clearTimeout(clearArmTimer); clearArmTimer = 0; }
  clearArm = null;
  const btn = $('#q-clear');
  if (btn) {
    delete btn.dataset.armed;
    delete btn.dataset.label;
  }
}

function clearResultMessage(result, scope = null) {
  const removed = Number(result && result.removed) || 0;
  const retained = Number(result && result.retainedSaving) || 0;
  const hasCleared = result && Object.prototype.hasOwnProperty.call(result, 'historyCleared')
    && result.historyCleared !== null && Number.isFinite(Number(result.historyCleared));
  const cleared = hasCleared ? Number(result.historyCleared) : null;
  const parts = [];
  if (removed > 0) parts.push(`${removed} 个可移除任务`);
  if (cleared !== null && cleared > 0) parts.push(`${cleared} 条历史记录`);
  if (parts.length) {
    let msg = `已清理 ${parts.join(' 和 ')} · 输出文件未动`;
    if (retained > 0) msg += ` · 保留 ${retained} 个正在保存密码的任务`;
    return { kind: 'ok', message: msg };
  }
  // 旧服务缺少 historyCleared：仍可能已清历史；只给不带数量的结果，不猜缓存条数。
  if (cleared === null && removed === 0 && scope && Number(scope.historyCount) > 0) {
    let msg = '已清理历史记录 · 输出文件未动';
    if (retained > 0) msg += ` · 保留 ${retained} 个正在保存密码的任务`;
    return { kind: 'ok', message: msg };
  }
  if (retained > 0) {
    return { kind: 'info', message: `未清理任何记录 · 保留 ${retained} 个正在保存密码的任务` };
  }
  return { kind: 'info', message: '没有可清理的任务或历史记录' };
}

async function executeClear(scope) {
  if (state.clearBusy) return { ok: false, busy: true };
  const opId = state.clearOpSeq = (state.clearOpSeq || 0) + 1;
  const confirmedScope = toClearScope(scope);
  state.clearOp = opId;
  state.clearBusy = true;
  state.clearInFlight = true;
  // 清理动作开始即作废更早的轮询/历史在飞响应，防止旧快照回写；
  // 只取消轮询读取，不中止/超时/重发 POST /jobs/clear 本身。
  state.jobsRequest = (state.jobsRequest || 0) + 1;
  cancelActivePollRead();
  clearTimeout(state.pollTimer);
  state.pollTimer = 0;
  const btn = $('#q-clear');
  if (btn) btn.disabled = true;
  disarmClearButton();
  try {
    const result = await api('/jobs/clear', { expect: confirmedScope });
    // 仅当前操作可结算 POST；旧操作的刷新收尾不得再触碰新操作状态。
    if (state.clearOp !== opId) return { ok: false, superseded: true };
    // POST 已结算：在进入后续刷新前释放本操作所有权与 busy/confirm 门闩。
    state.clearOp = 0;
    state.clearInFlight = false;
    state.clearBusy = false;
    // 清理期间启动的轮询也不再可信；随后 refreshJobsNow 会拉取清理后的新快照。
    state.jobsRequest = (state.jobsRequest || 0) + 1;
    cancelActivePollRead();
    // 清理已执行：先更新缓存/按钮并提示，不等后续刷新。
    applyClearSuccessCache(confirmedScope);
    const saveOutcome = applyHistorySaveStatus(result && result.historySave, { combineClear: true });
    const msg = clearResultMessage(result, confirmedScope);
    if (saveOutcome.valid && saveOutcome.failed) {
      msg.kind = 'err';
      msg.message += ` · ${HISTORY_SAVE_FAIL_TEXT}`;
    } else if (saveOutcome.valid && saveOutcome.recovered) {
      msg.message += ` · ${HISTORY_SAVE_RECOVER_TEXT}`;
    }
    refreshClearButton();
    toast(msg.message, msg.kind);
    await refreshJobsNow();
    return { ok: true, result };
  } catch (err) {
    if (state.clearOp !== opId) return { ok: false, superseded: true };
    state.clearOp = 0;
    state.clearInFlight = false;
    state.clearBusy = false;
    refreshClearButton();
    if (err?.data?.code === 'pending_commit') {
      toast('任务结果尚未确认，未清理，请刷新后核对', 'info');
      await refreshJobsNow().catch(() => {});
      return { ok: false, pendingCommit: true };
    }
    if (err && err.data && err.data.code === 'scope_changed') {
      toast('任务列表已变化，未执行清理，请重新确认清理范围', 'info');
      await refreshJobsNow().catch(() => {});
      return { ok: false, changed: true };
    }
    toast((err && err.message) || '清理任务失败', 'err');
    await refreshJobsNow().catch(() => {});
    return { ok: false, error: err };
  } finally {
    // 只释放仍属于本次操作的占用；若已有新清理 B 接管，旧 A 的刷新收尾不得解锁/刷新它。
    if (state.clearOp === opId) {
      state.clearOp = 0;
      state.clearInFlight = false;
      state.clearBusy = false;
      refreshClearButton();
    }
  }
}

async function clearFromMenu() {
  if (state.clearBusy) return { ok: false, busy: true };
  // 转用菜单清理即撤销按钮上的旧确认授权：取消/Esc/关闭弹窗后也不得残留可直接提交的按钮状态。
  disarmClearButton();
  refreshClearButton();
  let scope = clearScopeFromState();
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const info = clearScopeInfo(scope);
    if (!info.clearable) {
      disarmClearButton();
      toast('没有可清理的任务或历史记录', 'info');
      refreshClearButton();
      return { ok: false, empty: true };
    }
    let body = `即将清理 ${info.parts.join('、')}；输出文件不受影响。中断记录仍可核对，不清理旧版本数据或系统备份。`;
    if (info.retainedSaving > 0) body += ` 将保留 ${info.retainedSaving} 个正在保存密码的任务。`;
    const picked = await askChoice({
      title: '清理已完成与历史记录？',
      body,
      actions: [
        { label: '取消', kind: 'ghost', value: 'cancel' },
        { label: '确认清理', kind: 'primary', value: 'clear' },
      ],
    });
    if (picked !== 'clear') return { ok: false, cancelled: true };
    const latest = clearScopeFromState();
    if (clearScopeKey(latest) !== clearScopeKey(scope)) {
      scope = latest;
      continue;                    // 范围变化，按最新集合重新确认
    }
    disarmClearButton();
    return executeClear(scope);
  }
  toast('任务列表仍在变化，请稍后重新确认清理', 'info');
  return { ok: false, changed: true };
}


/* 预填重开的状态：每次点击领一个 token；后点的重试取代先点的。
 * 只有仍可能改写当前压缩草稿的请求才阻塞压缩提交；解压预填不会改压缩草稿，
 * 计划一确认是解压就立即释放自己。finally 只清自己的 token，过期回调解除不了
 * 新请求的保护。 */
let prefillClick = 0;
const preflights = new Map();

function prefillBlocksSubmit() {
  for (const flight of preflights.values()) if (flight.canWrite) return true;
  return false;
}

/** 当前正在等待服务端接受的压缩提交。
 *  发起于提交点击之后的添加请求(B)记录该票据，可在提交成功结算后落到新草稿；
 *  提交前遗留的请求没有 submit 票据，不得因“提交后新建”被顺带转交。 */
let activeSubmitTicket = null;
let compressAddIntentSeq = 0;
let manualCompressOpSeq = 0;
const pendingManualCompressOps = new Map();

/** 是否存在与 identity 相关且尚未结束的手动压缩操作。
 *  - 选择器/拖放/粘贴等手动添加按发起时草稿身份归属；提交在途时发起、可落到
 *    后继草稿的手动选择也匹配 submit.successorIdentity。
 *  - 历史预填/再次压缩在等待或确认期间可能改写任意当前草稿，按全局占用处理。 */
function hasPendingManualCompressOperation(identity) {
  for (const op of pendingManualCompressOps.values()) {
    if (op.identity === null || !Number.isFinite(identity) || op.identity === identity) return true;
    if (op.submit && op.submit.ok && op.submit.successorIdentity === identity
        && op.submit.successorEpoch === state.c.draftEpoch) return true;
  }
  return false;
}

function beginManualCompressOperation(kind) {
  const id = ++manualCompressOpSeq;
  pendingManualCompressOps.set(id, { identity: null, submit: null, kind });
  compressAddIntentSeq += 1;
  return id;
}

function endManualCompressOperation(id) {
  if (id !== null && id !== undefined) pendingManualCompressOps.delete(id);
}

function captureCompressAddTicket(manualKind = null) {
  const c = state.c;
  const token = activeSubmitTicket;
  const submit = token && !token.done && token.preIdentity === c.draftIdentity
    && token.snapshotEpoch === c.draftEpoch ? token : null;
  const manualPendingAtCapture = hasPendingManualCompressOperation(c.draftIdentity);
  const intent = ++compressAddIntentSeq;
  let manualOp = null;
  if (manualKind) {
    manualOp = ++manualCompressOpSeq;
    pendingManualCompressOps.set(manualOp, {
      identity: c.draftIdentity, submit, kind: manualKind,
    });
  }
  // 每次用户/外部添加入口发起都推进序号：请求等待 stat 期间若有另一个入口
  // 发起（如手动选择文件），旧请求不得再按“独立请求”自动提交/改格式。
  // manualEpoch 额外区分“之后曾发起过手动操作（即使已取消/失败）”，避免追补旧自动提交。
  return {
    identity: c.draftIdentity, submit, intent,
    manualOp, manualPendingAtCapture, manualEpochAtCapture: manualCompressOpSeq,
    view: state.view, viewSeq: state.viewSeq || 0,
  };
}

/** 把服务端给的分卷字节映射回表单可无损表达的状态。 */
function representSplitBytes(raw) {
  const presets = state.meta?.splitPresets || [];
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0) {
    return { splitId: 'none', splitCustom: '', splitBytes: 0 };
  }
  const preset = presets.find((p) => p && p.id !== 'custom' && Number(p.bytes) === value);
  if (preset) return { splitId: preset.id, splitCustom: '', splitBytes: value };
  if (Number.isSafeInteger(value)) {
    const text = String(value);
    if (parseSizeInput(text) === value) {
      return { splitId: 'custom', splitCustom: text, splitBytes: value };
    }
  }
  return {
    splitId: 'none', splitCustom: '', splitBytes: 0,
    warning: `原任务的分卷大小（${String(raw)} 字节）无法用当前分卷输入精确表示，分卷设置未预填，请手动设置`,
  };
}

/** 把已经查全的参数一次性落到草稿上；只有调用方确认可以替换才进来。 */
function applyCompressPlan(req, stats) {
  const c = state.c;
  resetCompressDraft();
  const notes = [];
  // 与 server.py / engine.py 的默认值和规范化保持一致；不能把当前草稿的偏好
  // 残留进旧任务的字段，也不能让 0 / false 被误当成缺省值。
  const fmtReq = typeof req.format === 'string' ? req.format.trim() : '';
  c.format = fmtReq || '7z';
  c.serviceFormatApplied = false;
  if (req.level !== undefined && req.level !== null && req.level !== '') {
    const lvRaw = Number(req.level);
    if (Number.isFinite(lvRaw)) {
      const lv = Math.max(0, Math.min(5, Math.trunc(lvRaw)));
      c.level = lv;
      if (lv !== lvRaw || String(req.level).trim() !== String(lv)) {
        notes.push(`原任务压缩级别（${String(req.level)}）已规范化为 ${lv}`);
      }
    } else {
      c.level = 3;
      notes.push(`原任务压缩级别（${String(req.level)}）无效，已恢复为默认 3`);
    }
  } else {
    c.level = 3;
  }
  c.method = req.method || 'auto';
  c.solid = req.solid !== false;
  c.excludeMeta = req.excludeMeta !== false;
  c.encryptNames = req.encryptNames !== false;
  if (req.threads !== undefined && req.threads !== null && req.threads !== '') {
    const th = Number(req.threads);
    if (Number.isFinite(th)) c.threads = Math.trunc(th);
    else { c.threads = 0; notes.push('原任务线程设置无效，已恢复为自动线程'); }
  } else {
    c.threads = 0;
  }
  const split = representSplitBytes(req.splitBytes);
  if (split.warning) notes.push(split.warning);
  c.splitId = split.splitId;
  c.splitCustom = split.splitCustom;
  c.splitBytes = split.splitBytes;
  const par2Raw = (req.par2Percent === undefined || req.par2Percent === null || req.par2Percent === '')
    ? NaN : Number(req.par2Percent);
  let par2Pct = 0;
  if (Number.isFinite(par2Raw)) {
    par2Pct = Math.max(0, Math.min(50, Math.trunc(par2Raw)));
    if (par2Pct !== par2Raw || (par2Pct !== 0 && par2Pct !== Math.trunc(par2Raw))) {
      notes.push(`原任务恢复记录比例（${String(req.par2Percent)}%）已规范化为 ${par2Pct}%`);
    }
  } else if (req.par2Percent !== undefined && req.par2Percent !== null && req.par2Percent !== '') {
    notes.push('原任务恢复记录比例无效，已关闭恢复记录');
  }
  c.par2 = par2Pct > 0;
  c.par2Pct = par2Pct > 0 ? par2Pct : 5;
  c.par2Single = c.par2 && !!req.par2Single;
  if (req.overwrite === true) {
    notes.push('原任务启用了覆盖同名归档；当前重试不恢复覆盖选项，将按默认不覆盖处理');
  }
  c.dest = req.destDir || '';
  // The restored destination is the original task's own choice, not an
  // automatic default: without this, syncAutoDraftFields() below would
  // overwrite it with the source directory whenever destTouched is false.
  c.destTouched = !!req.destDir;
  c.name = req.name || '';
  c.touchedName = !!req.name;
  // 密码永不从历史恢复；内部状态与输入框/显示状态一起清空。
  c.pw = '';
  const pwInput = $('#c-pw');
  if (pwInput) { pwInput.value = ''; pwInput.type = 'password'; }
  const eye = $('#c-pw-eye');
  if (eye) {
    eye.innerHTML = icon('i-eye');
    eye.setAttribute('aria-label', '显示密码');
    eye.title = '显示密码';
  }
  c.items = stats;
  c.draftVersion += 1;
  syncAutoDraftFields();
  return { ...split, warnings: notes };
}

/** AE-04：任务菜单「再次解压」与卡片重试共用同一恢复入口——只经
 *  /jobs/retry-plan 预填（部分范围由 retryPrefill 装 guard），绝不普通打开；
 *  计划缺失/请求失败明确提示，不静默降级整包、不自动提交。 */
function retryFromJob(job) {
  if (!job || !job.id) return Promise.resolve();
  return retryPrefill(job.id).catch((err) => {
    toast((err && err.message) || '该任务没有可用的重试信息', 'err');
  });
}

/** 预填重开（T10）：只把原任务的参数填回界面，绝不自动提交。
 *  服务端 /api/jobs/retry-plan 返回已校验的安全参数与警告；密码永不回读。
 *
 *  计划和 stat 全部回来之前不写草稿任何一个字段：预填失败、输入已缺失、
 *  用户取消或用户仍在编辑时，原草稿必须原样还在。解压预填在计划返回和
 *  loadArchive 完成后都校验本次操作是否仍有效，绝不凭全局 info 或路径相同
 *  就套用旧参数。 */
async function retryPrefill(id) {
  const token = ++prefillClick;
  const draftAtClick = state.c.draftEpoch;
  const viewAtClick = state.view;
  const viewSeqAtClick = state.viewSeq || 0;
  const x = state.x;
  const archiveSeqAtClick = x.archiveSeq;
  const editRevAtClick = x.editRev || 0;
  const passwordRevAtClick = x.passwordRevision || 0;
  const flight = { canWrite: true, superseded: false };
  // 后点的重试接管：先点的已经不可能改写草稿，也不再阻塞提交。
  for (const entry of preflights.values()) { entry.canWrite = false; entry.superseded = true; }
  preflights.set(token, flight);
  const manualOp = beginManualCompressOperation('prefill');
  try {
    let r;
    try {
      r = await api('/jobs/retry-plan', { id });
    } catch (err) {
      // 已被更新的重试接管：旧请求的失败静默丢弃，不能弹错或解除新保护；
      // 未被取代的正常失败仍抛给调用方反馈。
      if (flight.superseded) return;
      throw err;
    }
    if (flight.superseded) return;
    if (!r.ok) { toast(r.error || '该任务没有可用的重试信息', 'err'); return; }
    const plan = r.plan || {};
    const req = plan.request || {};
    const warnings = Array.isArray(plan.warnings) ? plan.warnings.slice() : [];
    if (plan.kind === 'compress') {
      if (flight.superseded) return;   // 已有更新的重试接管
      const paths = (Array.isArray(req.inputs) ? req.inputs : []).filter(Boolean);
      // 先在草稿之外把整套参数查完：statPath 对读不到的路径返回 null，
      // 缺失项不能变成一条没有 name/dir 的假条目混进待压缩列表。
      const stats = await Promise.all(paths.map((p) => statPath(p)));
      if (flight.superseded || state.c.draftEpoch !== draftAtClick) return;
      const unreadable = paths.filter((_, i) => !stats[i]);
      if (!paths.length || unreadable.length) {
        toast(!paths.length
          ? '该任务没有可用的输入，未改动当前草稿'
          : `原任务有 ${unreadable.length} 个输入无法读取（可能已移动或删除），未改动当前草稿：`
            + unreadable.slice(0, 2).map(baseName).join('、') + (unreadable.length > 2 ? '…' : ''), 'err');
        return;
      }
      const c = state.c;
      const version = c.draftVersion;
      if (compressDraftHasWork()) {
        // 只有替换用户已有的草稿才打断：空草稿直接预填。
        const impact = compressDraftImpact();
        const replace = await askChoice({
          title: '用上次参数替换当前草稿？',
          body: `替换将覆盖${impact.join('、')}，被替换的内容无法恢复（原任务的密码也不会回填）；磁盘文件不受影响。`,
          actions: [
            { label: '保留当前草稿', kind: '', value: false },
            { label: '替换为上次参数', kind: 'primary', value: true },
          ],
        });
        if (!replace) return;   // 取消：草稿保持原样
        // 已被更新的重试接管：旧确认静默作废，不再弹误导提示。
        if (flight.superseded) return;
        // 确认期间草稿又变了（继续编辑、另一次预填、刚提交过）：替换作废。
        if (c.draftVersion !== version) {
          toast('草稿在确认期间已变化，未替换', 'info');
          return;
        }
      }
      const applied = applyCompressPlan(req, stats);
      for (const note of (applied.warnings || [])) warnings.push(note);
      // 用户等待期间自己切了页：即使又回到同名页面也不算没离开过，不能把
      // 界面拽回压缩页；正常未离开的点击仍跳转到压缩页。
      if (state.view === viewAtClick && (state.viewSeq || 0) === viewSeqAtClick) setView('compress');
      else renderCompress();
      refreshTarget();
      if (req.passwordRequired) warnings.push('原任务使用过密码，请重新输入密码后再开始');
      toast('已按上次参数预填；确认后点击「开始压缩」', 'info', 'i-retry');
    } else if (plan.kind === 'extract') {
      flight.canWrite = false;   // 解压预填不可能改写压缩草稿，不再阻塞压缩提交
      endManualCompressOperation(manualOp);
      // 计划返回时先确认这次点击仍然有效：用户切页、切包、改目标或密码都让
      // 旧请求过期，不能让它随后抢页面或重新加载。
      if (flight.superseded
          || state.view !== viewAtClick || (state.viewSeq || 0) !== viewSeqAtClick
          || x.archiveSeq !== archiveSeqAtClick
          || (x.editRev || 0) !== editRevAtClick
          || (x.passwordRevision || 0) !== passwordRevAtClick) return;
      if (typeof req.path !== 'string' || !req.path.trim() || typeof plan.scopeInvalid !== 'boolean') {
        toast('重试计划不完整或已损坏，无法判定原范围；当前内容未改动', 'err');
        return;
      }
      const loadPromise = loadArchive(req.path, {
        scopeGuard: plan.scopeInvalid ? 'retry-partial' : null,
      });
      const mySeq = x.archiveSeq;   // loadArchive 同步推进了代次
      const editRevAtLoad = x.editRev || 0;
      const passwordRevAtLoad = x.passwordRevision || 0;
      const viewSeqAtLoad = state.viewSeq || 0;
      const loaded = await loadPromise;
      // loadArchive 完成后再次核对：加载失败、旧代次、切页、切包、或用户在
      // 等待期间修改目标/密码，都不得回填旧参数、清掉新输入或报成功。
      if (!loaded) return;
      if (flight.superseded
          || x.archiveSeq !== mySeq || x.path !== req.path
          || (x.editRev || 0) !== editRevAtLoad
          || (x.passwordRevision || 0) !== passwordRevAtLoad
          || (state.viewSeq || 0) !== viewSeqAtLoad
          || state.view !== 'extract') return;
      bumpExtractEdit();
      x.dest = req.destDir || x.dest;
      x.overwrite = ['rename', 'skip', 'overwrite'].includes(req.overwrite)
        ? req.overwrite : 'rename';
      x.autoFolder = req.autoFolder !== false;
      x.pw = '';
      const pwInput = $('#x-pw');
      if (pwInput) pwInput.value = '';
      renderExtract();
      if (req.passwordRequired) warnings.push('原归档使用过密码，请重新输入密码后再开始');
      toast('已按上次参数预填；确认后点击「开始解压」', 'info', 'i-retry');
    } else {
      flight.canWrite = false;
      toast('该任务类型暂不支持预填重开', 'err');
      return;
    }
    if (warnings.length) toast(warnings.join('；'), 'info');
  } finally {
    preflights.delete(token);   // 只清自己：过期回调解除不了新请求的保护
    endManualCompressOperation(manualOp);
  }
}

function renderHistory(list) {
  const history = state.history.slice(0, 20);
  const sig = JSON.stringify(history.map(item => [item.id, item.status, item.finished, item.note,
    item.recoveryNote, item.canPrefill, item.result?.retryable, item.mode, item.result?.mode, item.errorCode, historyPath(item)]));
  if (list.dataset.historySig === sig) return;
  list.dataset.historySig = sig;
  list.innerHTML = history.length ? `${history.map((item) => {
    const path = historyPath(item);
    // The right-hand column already says 已完成/失败/已取消, so the subtitle must
    // not repeat it: fall back to the archive type instead.  An interrupted
    // record carries its own explanation (which files may be incomplete).
    const interrupted = item.status === 'interrupted';
    const mode = (item.result && item.result.mode) || item.mode || '';
    const result = interrupted
      ? ((mode === 'install-pending' || mode === 'overwrite-install-pending')
        ? '安装结果待核对，请核对目标目录' : '中断时未完成，请核对下方说明')
      : item.result && item.result.parts > 1 ? `${item.result.parts} 个分卷`
        : item.sizeText || item.format || '—';
    // 预定暂存位置说明必须直接可见，不能只放进悬停 title。
    const noteParts = [];
    if (typeof item.note === 'string' && item.note.trim()) noteParts.push(item.note.trim());
    if (typeof item.recoveryNote === 'string' && item.recoveryNote.trim()
        && !noteParts.includes(item.recoveryNote.trim())) noteParts.push(item.recoveryNote.trim());
    const noteHtml = noteParts.length
      ? `<div class="job-history-note" style="margin-top:4px;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;user-select:text;color:var(--ink)">${esc(noteParts.join('\n'))}</div>` : '';
    const reveal = '';
    const retry = (interrupted && item.canPrefill !== false && !recoveryHeld(item)
      && item.result?.retryable === true)
      ? `<button class="btn ghost" data-retry="${esc(item.id)}" title="按上次参数预填，确认后再开始，不会自动排队" aria-label="按上次参数预填，确认后再开始，不会自动排队">重试</button>` : '';
    return `<div class="job history-item" data-history="${esc(item.id)}">
      <div class="job-ico ${esc(item.status || 'done')}">${icon(KIND_ICON[item.kind] || 'i-box')}</div>
      <div class="job-main"><div class="job-top"><b>${esc(item.title || '历史任务')}</b></div>
      <div class="job-sub">${interrupted ? '' : `${esc(fmtDate(item.finished))}<span class="sep">·</span>`}${esc(result)}</div>${noteHtml}</div>
      <div class="job-actions"><span class="pct">${esc(historyLabel(item))}</span>${retry}${reveal}</div>
    </div>`;
  }).join('')}` : '';
}

function renderQueue() {
  const list = $('#q-list');
  const jobs = state.jobs;
  const showHistory = jobs.length === 0 && state.history.length > 0;
  $('#q-empty').classList.toggle('hidden', jobs.length > 0 || showHistory);
  $('#q-meta').textContent = jobs.length ? `${jobs.length} 项`
    : showHistory ? (state.history.length > 20
      ? `最近 20 / 共 ${state.history.length} 条历史`
      : `${state.history.length} 条历史`) : '';
  const active = jobs.filter((j) => j.status === 'running').length;
  // The panel title has to match what is actually listed: "进行中与最近" read
  // wrong once the list was pure history.
  $('#q-title').textContent = active ? '进行中'
    : (jobs.length || state.history.length) ? '最近任务' : '任务';
  refreshClearButton();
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
  const RANK = { running: 0, queued: 1, error: 2, cancelled: 3, generated: 4, done: 5, handed: 5 };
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
    .filter((j) => ['done', 'error', 'cancelled', 'generated', 'handed'].includes(j.status))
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

function historyIdsOf(list) {
  return (Array.isArray(list) ? list : []).map((item) =>
    String(item && typeof item === 'object' ? (item.id ?? '') : ''));
}

function parseClearScope(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  if (!Array.isArray(value.jobIds) || !Array.isArray(value.jobState)
      || !Array.isArray(value.historyIds)) return null;
  if (value.historyCount === undefined || value.historyCount === null
      || !Number.isFinite(Number(value.historyCount))) return null;
  if (!value.jobState.every((row) => Array.isArray(row) && row.length >= 3)) return null;
  const scope = toClearScope(value);
  if (!scope || scope.historyIds.length !== scope.historyCount) return null;
  return scope;
}

function jobsMatchClearScope(jobs, scope) {
  if (!scope) return true;
  const rows = [];
  const removable = [];
  let retainedSaving = 0;
  const seen = new Set();
  for (const job of jobs) {
    if (!job || typeof job !== 'object') return false;
    const id = String(job.id ?? '');
    if (!id || seen.has(id)) return false;
    seen.add(id);
    const status = String(job.status || '');
    const saving = !!job.savingPassword;
    rows.push([id, status, saving]);
    if (saving) retainedSaving += 1;
    if (status !== 'running' && status !== 'queued' && !saving) removable.push(id);
  }
  rows.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  removable.sort();
  if (scope.jobIds.length !== removable.length || scope.jobState.length !== rows.length) return false;
  if (Number(scope.retainedSaving) !== retainedSaving) return false;
  for (let i = 0; i < rows.length; i += 1) {
    const a = rows[i];
    const b = scope.jobState[i];
    if (a[0] !== b[0] || a[1] !== b[1] || a[2] !== b[2]) return false;
  }
  for (let i = 0; i < removable.length; i += 1) {
    if (removable[i] !== scope.jobIds[i]) return false;
  }
  return true;
}

function historyMatchesScope(history, scope) {
  if (!scope) return true;
  const ids = historyIdsOf(history);
  if (ids.length !== scope.historyIds.length || Number(scope.historyCount) !== ids.length) return false;
  for (let i = 0; i < ids.length; i += 1) if (ids[i] !== scope.historyIds[i]) return false;
  return true;
}

function cachedHistoryMatchesScope(scope) {
  return !scope || historyMatchesScope(state.history, scope);
}

function validHistorySave(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  if (value.scope !== 'snapshot') return null;
  if (value.state !== 'saved' && value.state !== 'writing' && value.state !== 'failed') return null;
  if (typeof value.saved !== 'boolean') return null;
  if (value.saved !== (value.state === 'saved')) return null;
  return { scope: 'snapshot', state: value.state, saved: value.saved };
}

const HISTORY_SAVE_FAIL_TEXT = '历史记录写入失败，重启后可能恢复旧历史；无需重复清理，后续任务或清理会自动重试保存';
const HISTORY_SAVE_RECOVER_TEXT = '历史记录已恢复保存';

/** 仅消费当前快照的 historySave 反馈：旧服务缺字段/非法/矛盾值一律视为未知忽略；
 *  不用作清理凭据、不触发重试或清理；failed 锁存去重，只有显式 saved 才报一次恢复。 */
function applyHistorySaveStatus(value, { combineClear = false } = {}) {
  const sample = validHistorySave(value);
  if (!sample) return { valid: false, state: 'unknown', failed: false, recovered: false };
  const wasFailed = state.historySaveFailure;
  state.historySaveState = sample.state;
  if (sample.state === 'failed') {
    state.historySaveFailure = true;
    if (!combineClear && !wasFailed) toast(HISTORY_SAVE_FAIL_TEXT, 'err');
    return { valid: true, state: 'failed', failed: true, recovered: false, newlyFailed: !wasFailed };
  }
  if (sample.state === 'writing') {
    // failed→writing 不提前报恢复；保留失败锁存直到显式 saved。
    return { valid: true, state: 'writing', failed: false, recovered: false };
  }
  state.historySaveFailure = false;
  if (wasFailed) {
    if (!combineClear) toast(HISTORY_SAVE_RECOVER_TEXT, 'ok');
    return { valid: true, state: 'saved', failed: false, recovered: true };
  }
  return { valid: true, state: 'saved', failed: false, recovered: false };
}

/** 清理成功后的即时缓存失效：只移走本次确认可移除的任务，保留运行/排队/保存中
 *  与之后新登记项；历史全部清空，旧范围作废为未知（等待下一次一致快照）。 */
function applyClearSuccessCache(scope) {
  const clearedJobs = new Set(((scope && scope.jobIds) || []).map((id) => String(id)));
  if (Array.isArray(state.jobs)) {
    for (let i = state.jobs.length - 1; i >= 0; i -= 1) {
      if (clearedJobs.has(String(state.jobs[i] && state.jobs[i].id))) state.jobs.splice(i, 1);
    }
  } else {
    state.jobs = [];
  }
  for (const id of clearedJobs) {
    delete state.jobStatus[id];
    state.cancelAccepted.delete(id);
    state.cancelPending.delete(id);
    state.removePending.delete(id);
  }
  if (Array.isArray(state.history)) state.history.length = 0;
  else state.history = [];
  if (Array.isArray(state.historyIds)) state.historyIds.length = 0;
  else state.historyIds = [];
  state.historyCount = 0;
  state.historyLoadedFull = true;
  state.clearScope = null;
  refreshClearButton();
  renderRecent();
  if (state.view === 'queue') {
    renderQueue();
  } else {
    const running = state.jobs.filter((job) => job.status === 'running').length;
    $('#nav-count').classList.toggle('hidden', running === 0);
    $('#nav-count').textContent = String(running);
  }
}

/* ------------------------------------------------------------------ polling */
function schedulePoll(fast) {
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(pollJobs, fast ? 450 : 1600);
}
const POLL_READ_TIMEOUT_MS = 8000;
let activePollRead = null;

/** 失效/取消当前唯一的轮询读取：清掉其超时计时器并通知 abort。
 *  每个读取有独立 controller，旧请求的 abort 不会影响新请求；替身忽略取消时，
 *  外层 Promise 已由 finish(reject) 释放，晚到结果也会被 done/request 门闩忽略。 */
function cancelActivePollRead() {
  const active = activePollRead;
  if (!active) return;
  activePollRead = null;
  active.cancel();
}

/** 仅用于轮询的 GET 读取：覆盖等待响应头（fetch）与读取响应体（res.json）两段挂起；
 *  不修改全局 api 默认超时，不影响 POST /jobs/clear、提交、取消等其它操作。 */
function readPollApi(path, body) {
  return new Promise((resolve, reject) => {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    let done = false;
    let timerId = 0;
    const finish = (settle, value) => {
      if (done) return;
      done = true;
      clearTimeout(timerId);
      if (activePollRead && activePollRead.timerId === timerId) activePollRead = null;
      settle(value);
    };
    const cancel = () => {
      if (done) return;
      if (controller) { try { controller.abort(); } catch (_) {} }
      const err = new Error('轮询已被新请求取代');
      err.name = 'PollCancelledError';
      err.code = 'poll_cancelled';
      finish(reject, err);
    };
    timerId = setTimeout(() => {
      if (done) return;
      if (controller) { try { controller.abort(); } catch (_) {} }
      const err = new Error('任务轮询超时');
      err.name = 'PollTimeoutError';
      err.code = 'poll_timeout';
      finish(reject, err);
    }, POLL_READ_TIMEOUT_MS);
    activePollRead = { timerId, cancel };
    let operation;
    try {
      operation = api(path, body, controller ? { signal: controller.signal } : {});
    } catch (err) {
      finish(reject, err);
      return;
    }
    Promise.resolve(operation).then(
      (value) => finish(resolve, value),
      (err) => finish(reject, err),
    );
  });
}
async function pollJobs() {
  // 每次开始都回收旧轮询计时器并取消旧读取；只有最新 request 可提交/安排下一轮。
  clearTimeout(state.pollTimer);
  state.pollTimer = 0;
  cancelActivePollRead();
  const request = state.jobsRequest = (state.jobsRequest || 0) + 1;
  const stale = () => request !== state.jobsRequest || state.clearInFlight;
  const retryLater = () => {
    if (request === state.jobsRequest && !state.clearInFlight) schedulePoll(false);
  };
  try {
    const data = await readPollApi('/jobs');
    if (stale()) return { applied: false, reason: 'stale' };
    if (!data || !Array.isArray(data.jobs)) {
      retryLater();
      return { applied: false, reason: 'invalid_jobs' };
    }
    const jobs = data.jobs;
    // 服务端 clearScope 需要完整合法；缺失/畸形时按旧服务兼容保留 null（未知范围，
    // 不把它当成已确认的服务端范围）。
    const scope = parseClearScope(data.clearScope);
    if (scope && !jobsMatchClearScope(jobs, scope)) {
      retryLater();
      return { applied: false, reason: 'inconsistent_scope' };
    }
    const needHistory = jobs.length === 0
      || (scope ? !cachedHistoryMatchesScope(scope)
                : (jobs.length > 0 && !state.historyLoadedFull));
    let nextHistory = null;
    if (needHistory) {
      const history = await readPollApi('/history');
      if (stale()) return { applied: false, reason: 'stale' };
      if (!history || !Array.isArray(history.history)) {
        retryLater();
        return { applied: false, reason: 'invalid_history' };
      }
      nextHistory = history.history;
      if (scope && !historyMatchesScope(nextHistory, scope)) {
        retryLater();
        return { applied: false, reason: 'inconsistent_history' };
      }
    }
    if (stale()) return { applied: false, reason: 'stale' };
    // 原子提交：任务、历史、数量与确认范围全部来自同一份有效且一致的快照。
    state.clearScope = scope;
    if (nextHistory !== null) {
      state.history = nextHistory;
      state.historyIds = historyIdsOf(nextHistory);
      state.historyCount = scope ? scope.historyCount : state.historyIds.length;
      state.historyLoadedFull = true;
    } else if (scope) {
      state.historyIds = scope.historyIds.slice();
      state.historyCount = scope.historyCount;
    }
    const liveIds = new Set(jobs.map((j) => j.id));
    Object.keys(state.jobStatus).forEach((id) => {
      if (!liveIds.has(id)) delete state.jobStatus[id];
    });
    // 已受理的取消保留按钮锁存，直到任务真正进入终态/消失才释放。
    for (const id of [...state.cancelAccepted]) {
      const job = jobs.find((j) => j.id === id);
      if (!job || (job.status !== 'running' && job.status !== 'queued')) {
        state.cancelAccepted.delete(id);
      }
    }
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
          const warning = '';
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
    // 仅当前一致快照已提交后，才消费本响应顶层的 historySave 反馈。
    applyHistorySaveStatus(data.historySave);
    queueNotice(data);
    const busy = jobs.some((j) => j.status === 'running' || j.status === 'queued');
    schedulePoll(busy);
    return { applied: true, jobs, scope };
  } catch (err) {
    if (!stale() && err?.data?.code === 'queue_frozen') queueNotice(err.data);
    retryLater();
    const reason = err && (err.code === 'poll_timeout' || err.code === 'poll_cancelled')
      ? err.code : 'error';
    return { applied: false, reason, error: err };
  }
}
async function refreshJobsNow() {
  clearTimeout(state.pollTimer);
  state.pollTimer = 0;
  return pollJobs();
}

function jobSubmitted(message, job = null) {
  // A tiny job may already be terminal on the first poll after launch. It is
  // ours, not a historical notification, even if the boot poll is still pending.
  if (job?.id && !state.jobStatus[job.id]) state.jobStatus[job.id] = 'queued';
  toast(message, 'info', KIND_ICON[job?.kind], job?.id || '');
  refreshJobsNow();
}

async function openSubmittedTask(id) {
  const locateSeq = state.openTaskSeq = (state.openTaskSeq || 0) + 1;
  setView('queue');
  const nav = $('[data-nav="queue"]');
  nav.focus();
  if (!id) return { focused: false };
  let pollResult = null;
  if (!QNODES.has(id)) {
    pollResult = await refreshJobsNow();
    // 定位请求被后来的点击取代/切页离开：静默退出，不抢焦点、不滚动、不提示。
    if (state.openTaskSeq !== locateSeq) return { superseded: true };
    // 普通即时刷新（jobSubmitted/刷新入口/清理）取代了这次定位读取：
    // 旧读取仅是被取消/替换，不是超时/失败，也不是“确认缺失”，静默退出。
    if (pollResult && (pollResult.reason === 'stale' || pollResult.reason === 'poll_cancelled')) {
      return { superseded: true };
    }
  }
  if (state.view !== 'queue' || document.activeElement !== nav || $('.sheet-back, #review-dialog[open]')) return { skipped: true };
  const card = QNODES.get(id);
  if (!card) {
    if (pollResult && pollResult.applied === true) {
      toast('该任务已不存在或已被清除', 'info');
      return { focused: false, missing: true };
    }
    // 超时、拒绝、畸形、被取代或无一致快照：只能说明列表暂未更新，不能暗示提交失败/已被清除。
    toast('任务列表暂未更新，正在重试，请稍后再试', 'info');
    return { focused: false, missing: false, stale: true };
  }
  card.tabIndex = -1;
  card.focus({ preventScroll: true });
  card.scrollIntoView({ block: 'center' });
  return { focused: true };
}

/* -------------------------------------------------------------------- views */
function setView(name, { instant = false } = {}) {
  if (name !== 'queue') {
    state.openTaskSeq = (state.openTaskSeq || 0) + 1;
    if (clearArm) {
      disarmClearButton();
      refreshClearButton();
    }
  }
  state.view = name;
  state.viewSeq += 1;
  $$('.view').forEach((v) => {
    const on = v.id === 'view-' + name;
    v.classList.toggle('is-active', on);
    // Keyboard-driven switches (⌘1/2/3) happen dozens of times a day; a
    // 220ms rise there reads as lag rather than polish.
    if (on) v.classList.toggle('is-instant', instant);
  });
  $$('.nav-item[data-nav]').forEach((b) => b.classList.toggle('is-active', b.dataset.nav === name));
  // Extract confirmations belong to one extract-view instance.  Switching away
  // (and coming back) or reloading the page cancels only the stale dialog; an
  // already enqueued task result is still registered by submitExtract.
  dismissExtractDialogs();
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
let compressAddChainIdentity = null;

function addToCompress(paths, options = {}) {
  const list = (Array.isArray(paths) ? paths : []).filter(Boolean);
  if (!list.length) return Promise.resolve({ added: 0, duplicates: 0, failed: 0, stale: false });
  const quiet = !!(options && options.quiet);
  // 归属在用户/事件发起时确定：不能在出队或 stat 回来后再读当前草稿代次。
  let ticket;
  if (options && options.ticket && Number.isFinite(options.ticket.identity)) {
    ticket = options.ticket;
  } else if (Number.isFinite(options.identity)) {
    ticket = { identity: options.identity, submit: options.submit || null };
  } else {
    ticket = captureCompressAddTicket();
  }
  // 不同草稿身份不共用旧队列：清空/预填/再次压缩/结算后，新事件不必等待
  // 旧草稿中卡在 stat 的遗留请求；同身份请求仍串行以保持追加顺序与去重。
  if (compressAddChainIdentity !== ticket.identity) {
    compressAddChain = Promise.resolve();
    compressAddChainIdentity = ticket.identity;
  }
  // 多个入口（启动参数 / Finder openFiles / 拖放）可能同时进入：串行化后
  // 在 stat 返回时再与当前列表去重，避免同一路径被并发 push 两次。
  const run = compressAddChain
    .then(() => addToCompressNow(list, ticket, quiet))
    .catch(() => ({ added: 0, duplicates: 0, failed: 0, stale: false, error: true }));
  compressAddChain = run.then(() => {}, () => {});
  return run;
}

async function addToCompressNow(paths, ticket, quiet = false) {
  if (!paths.length) return { added: 0, duplicates: 0, failed: 0, stale: false };
  const identity = ticket && Number.isFinite(ticket.identity)
    ? ticket.identity : state.c.draftIdentity;
  const submitToken = ticket && ticket.submit ? ticket.submit : null;
  const sameDraft = () => state.c.draftIdentity === identity;
  const onSuccessor = () => !!(submitToken && submitToken.ok
    && submitToken.successorIdentity === state.c.draftIdentity
    && submitToken.successorEpoch === state.c.draftEpoch);
  const canApply = () => sameDraft() || onSuccessor();
  // 提交前遗留请求：如果当前提交正在等待结果，先等它落定。成功则身份
  // 已切换到新草稿 → 丢弃；失败仍是同一草稿 → 正常应用。点击提交后发起
  // 的 B 带 submitToken，不等待，可在提交前正常加入并由结算保留。
  const oldSubmitPending = () => {
    if (submitToken) return false;
    const token = activeSubmitTicket;
    return !!(token && !token.done && token.preIdentity === identity
      && token.snapshotEpoch === state.c.draftEpoch);
  };
  if (oldSubmitPending()) await activeSubmitTicket.promise;
  if (!canApply()) return { added: 0, duplicates: 0, failed: 0, stale: true };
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
    if (!quiet) toast(`${paths.length === 1 ? '这个文件' : `这 ${dup} 个文件`}已在列表中`, 'info');
    return { added: 0, duplicates: dup, failed: 0, stale: false, identity: state.c.draftIdentity };
  }
  const stats = (await Promise.all(fresh.map(statPath))).filter(Boolean);
  if (oldSubmitPending()) await activeSubmitTicket.promise;
  if (!canApply()) return { added: 0, duplicates: 0, failed: 0, stale: true };
  const failed = fresh.length - stats.length;
  // stat 期间别的入口可能已把同一路径加进来；按规范化路径再筛一次。
  const present = new Set(state.c.items.map((i) => normEntry(i.path)));
  const added = [];
  for (const st of stats) {
    const key = normEntry(st.path);
    if (present.has(key)) continue;
    present.add(key);
    added.push(st);
  }
  const duplicates = dup + (stats.length - added.length);
  if (!added.length) {
    return { added: 0, duplicates, failed, stale: false, identity: state.c.draftIdentity };
  }
  const pendingOtherIntent = Number.isFinite(ticket && ticket.intent)
    && ticket.intent !== compressAddIntentSeq;
  const pendingManualAtCapture = !!(ticket && ticket.manualPendingAtCapture);
  const pendingManualNow = hasPendingManualCompressOperation(state.c.draftIdentity);
  const manualOccurredDuringWait = Number.isFinite(ticket && ticket.manualEpochAtCapture)
    && ticket.manualEpochAtCapture !== manualCompressOpSeq;
  const manualBlocked = pendingManualAtCapture || pendingManualNow || manualOccurredDuringWait;
  const independent = !compressDraftHasUnrelatedWork()
    && !pendingOtherIntent && !manualBlocked;
  state.c.items.push(...added);
  bumpDraft();
  if (!quiet && dup > 0) toast(`已添加 ${added.length} 项 · ${dup} 项已在列表中`, 'ok');
  syncAutoDraftFields();
  // 仅当用户仍在发起时的页面（同 viewSeq）才按原归属跳转压缩页：
  // 等待期间已切到任务页的旧手动回调、被手动意图阻塞的 Finder 请求、
  // 读取失败/混合草稿均不得抢页；保留 R16 既有可读新增/有效独立请求归属。
  const followView = !Number.isFinite(ticket && ticket.viewSeq)
    ? true : (state.view === ticket.view && (state.viewSeq || 0) === ticket.viewSeq);
  if (followView && (!quiet || (failed === 0 && independent))) setView('compress');
  renderCompress();
  refreshTarget();
  if (!quiet) toast(`已添加 ${added.length} 项`, 'info', 'i-plus');
  return {
    added: added.length, duplicates, failed, independent, manualBlocked,
    stale: false, identity: state.c.draftIdentity,
  };
}

/** 手动文件/目录选择器：从打开到选择返回并完成 stat/加入都属于未决手动意图；
 *  成功、取消([])、异常都只释放本次自己的 token，旧回调不会解除后来操作的保护。 */
async function manualPickAndAdd(kind, extra = {}) {
  // 打开手动选择器即进入另一项用户操作：撤销仍在等待的清理按钮确认，
  // 即使选择器取消/异常也不得保留可直接执行清理的旧授权。
  if (clearArm) {
    disarmClearButton();
    refreshClearButton();
  }
  const ticket = captureCompressAddTicket('picker');
  try {
    const paths = await pick(kind, extra);
    if (!paths || !paths.length) return [];
    await addToCompress(paths, { ticket });
    return paths;
  } catch (err) {
    toast((err && err.message) || '无法读取所选项目', 'err');
    return [];
  } finally {
    endManualCompressOperation(ticket.manualOp);
  }
}

const ARCHIVE_RE = /\.(zip|7z|rar|tar|gz|tgz|bz2|xz|zst)(\.\d{3}|\.part\d+\.rar|\.r\d{2}|\.z\d{2})?$/i;

async function loadArchive(path, opts = {}) {
  const x = state.x;
  const guardMode = opts && opts.scopeGuard === 'retry-partial' ? 'retry-partial' : '';
  x.path = path;
  x.info = null;
  x.error = '';
  x.loading = true;
  x.expanded = false;
  x.dest = state.meta?.sessionOutput || '';
  x.passwordVerified = false;
  x.pw = '';
  x.remember = false;
  resetArchiveDirectory();
  const archiveSeq = x.archiveSeq;
  $('#x-pw').value = '';
  $('#x-pw').type = 'password';
  setView('extract');
  renderExtract();
  const pageToken = currentExtractPageToken();
  try {
    const r = await api('/inspect', { path });
    if (x.archiveSeq !== archiveSeq || x.path !== path) return false;
    acceptInspect(r.info);
    if (r.info.needsPassword) {
      x.error = r.info.savedPasswordUsed && !(r.info.entries || []).length
        ? SAVED_PASSWORD_ERROR : '';
      // Only give the initial focus when this archive load still owns the
      // extract page and no dialog/user focus took over during the delay.
      setTimeout(() => {
        if (state.x === x && state.view === 'extract'
            && pageTokenMatches(pageToken)
            && x.archiveSeq === archiveSeq && x.path === path
            && !$('.sheet-back, #review-dialog[open]') && document.activeElement === document.body) {
          const box = $('#x-pw');
          if (box) box.focus();
        }
      }, 60);
    } else if (r.info.savedPasswordUsed && r.info.encrypted
               && (r.info.entries || []).some((e) => e.encrypted && !e.isDir)) {
      // 仅数据加密归档的目录无需密码即可列出；自动套用已保存密码时要实际
      // 解密一个条目确认，不能只凭 /inspect 成功就当作已解锁。
      try {
        await api('/verify-password', { path, password: '' });
      } catch (_) {
        if (x.archiveSeq !== archiveSeq || x.path !== path) return false;
        x.error = SAVED_PASSWORD_ERROR;
      }
    }
  } catch (err) {
    if (x.archiveSeq !== archiveSeq || x.path !== path) return false;
    x.error = err.message;
    x.info = null;
  }
  if (x.archiveSeq !== archiveSeq || x.path !== path) return false;
  // AE-02：先保护再开放可提交界面。重试部分任务加载成功时，在最终 render
  // 之前就把选择清空并装上与本次归档/意图绑定的范围保护；默认选择不再
  // 是“整包”。整包必须通过 submitExtract 的明确确认，或先重选真子集。
  if (guardMode && x.info) {
    x.clearedAll = true;
    x.roots = new Set();
    x.exceptions = new Set();
    x.intentRev += 1;
    x.scopeGuard = { archiveSeq, path, mode: guardMode };
  }
  x.loading = false;
  renderExtract();
  // 只有这次调用确实完成了且没有错误，调用方才能把旧计划应用到归档上。
  return !x.error && !!x.info;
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
    if (!(Array.isArray(paths) && paths.length)) return;
    const ticket = captureCompressAddTicket(state.view === 'extract' ? null : 'drop');
    const finish = () => { if (ticket.manualOp) endManualCompressOperation(ticket.manualOp); };
    try {
      Promise.resolve(ingest(paths, { ticket }))
        .catch((err) => toast((err && err.message) || '无法读取拖入的文件', 'err'))
        .finally(finish);
    } catch (err) {
      finish();
      toast((err && err.message) || '无法读取拖入的文件', 'err');
    }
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
    // 用户松手时确定归属，不能在 await peekDrag 后再读当前草稿/提交票据。
    const ticket = captureCompressAddTicket(state.view === 'extract' ? null : 'drop');
    try {
      const own = dragPaths(e.dataTransfer);
      const paths = own.length ? own : (dragCache || await peekDrag(true) || []);
      if (session !== dragSession) return;
      hide();
      if (!paths.length) {
        toast('拖入的文件无法读取，请改用「选择文件」按钮', 'err');
        return;
      }
      await ingest(paths, { ticket });
    } catch (err) {
      toast((err && err.message) || '无法读取拖入的文件', 'err');
    } finally {
      if (ticket.manualOp) endManualCompressOperation(ticket.manualOp);
    }
  });
}

let lastIngest = { key: '', at: 0 };
async function ingest(paths, options = {}) {
  if (!paths || !paths.length) return;
  // 原生拖放入口没有额外 await，归属在入口当下确定；DOM drop 在松手时传入。
  const ticket = options && options.ticket && Number.isFinite(options.ticket.identity)
    ? options.ticket
    : (Number.isFinite(options && options.identity)
      ? { identity: options.identity, submit: options.submit || null }
      : captureCompressAddTicket());
  // 按松手时的页面归属路由；不能在 await peekDrag 后改用返回时的页面（会把拖入误路由到
  // 解压/压缩或抢页）。解压拖放离开松手时页面（含离开又返回）即过期静默丢弃；
  // 压缩/任务页拖放保留票据身份与 viewSeq 归属，由 addToCompressNow 防止抢页/污染新草稿。
  const originView = ticket && (ticket.view === 'extract' || ticket.view === 'compress' || ticket.view === 'queue')
    ? ticket.view : state.view;
  const sameViewAtDrop = !ticket || !Number.isFinite(ticket.viewSeq)
    ? true : (state.view === originView && (state.viewSeq || 0) === ticket.viewSeq);
  // Native shim and the DOM fallback can both report the same drop.
  // 去重按操作上下文分区：queue/压缩同属压缩添加；解压与压缩同路径属于不同意图；
  // 压缩添加再按当前草稿身份区分，清空/替换/提交结算后的新草稿不被旧 800ms 记录吞掉。
  const actionKind = originView === 'extract' ? 'extract' : 'compress-add';
  const dedupeContext = actionKind === 'extract'
    ? 'extract' : `compress-add:${state.c.draftIdentity}`;
  const key = dedupeContext + '\u0000' + paths.join('\u0000');
  const now = Date.now();
  if (key === lastIngest.key && now - lastIngest.at < 800) return;
  if (actionKind === 'extract') {
    if (!sameViewAtDrop) return;
    if (ticket && ticket.manualOp) endManualCompressOperation(ticket.manualOp);
    const archives = archiveSelection(paths);
    // Only accepted drops own the native/DOM deduplication window.
    if (archives.length <= 1 || !pendingBatch) lastIngest = { key, at: now };
    if (archives.length > 1) return startBatch(archives, paths.length);
    return loadArchive(archives[0] || paths[0]);
  }
  // 已过期的旧草稿/旧页面票据（含清空/替换后迟到的 DOM drop）不得占用去重窗口，
  // 否则会吞掉随后在新草稿上的独立重拖；合法提交后继草稿由 submit 票据放行。
  const submit = ticket && ticket.submit;
  const ticketLive = !ticket || !Number.isFinite(ticket.identity)
    || state.c.draftIdentity === ticket.identity
    || !!(submit && submit.ok
      && submit.successorIdentity === state.c.draftIdentity
      && submit.successorEpoch === state.c.draftEpoch);
  if (!ticketLive) return;
  lastIngest = { key, at: now };
  if (originView === 'queue' && sameViewAtDrop) setView('compress');
  return addToCompress(paths, { ticket });
}

/* ------------------------------------------------------------------- actions */
function replacementNotice(err) {
  const data = err && err.data;
  if (data && data.ok === false) {
    if (data.protection === 'pending') return '文件待接管，不能覆盖。请在“归档待核对”中核对并自行接管，再重新预览；也可改名另存。';
    if (data.protection === 'installing') return '安装还没结束，请稍后核对任务。不要重复提交。';
    if (data.protection === 'closed') return '中断安装已封存，原位置仍受保护。请保留现场，另选位置。';
    if (data.code === 'commit_refused') return '未获得覆盖授权。请先核对任务列表，确认没有在途任务后再重新预览。';
  }
  return err.message;
}

async function confirmReplacement(body, current) {
  let p;
  try {
    await api('/compress/preview', body);
    throw new Error('未收到覆盖预览，请检查任务列表');
  } catch (e) {
    p = e.data;
    if (!p || p.ok !== false || p.needsConfirmation !== true || p.protection || p.pendingDeliveries) throw e;
  }
  const safe = s => typeof s === 'string' && s.startsWith('/') && !/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(s);
  if (!safe(p.target) || dirName(p.target) !== body.destDir || /\/(?:\.{1,2})?$/.test(p.target)
      || typeof p.approval !== 'string' || !/^[\w-]{32}$/.test(p.approval)
      || !Array.isArray(p.members) || new Set(p.members).size !== p.members.length
      || !p.members.every(m => safe(m) && (m === p.target ||
        (m.startsWith(p.target) && /^\.\d{3}$/.test(m.slice(p.target.length)))))) {
    throw new Error('覆盖清单异常，请另存');
  }
  if (!p.members.length) throw new Error('没有同名归档，请使用普通压缩');
  if (!current()) return null;
  const choice = await askChoice({title: `确认替换 ${p.members.length} 个文件？`,
    body: ['输出：' + p.target, '以下旧文件将被替换，原件单独保全，不会自动还原：', ...p.members].join('\n'),
    multiline: true, actions: [{label:'取消', kind:'ghost', value:false},
      {label:'确认覆盖', kind:'danger', value:true}]});
  if (choice !== true || !current()) return null;
  let r;
  try {
    r = await api('/compress', {...body, approval:p.approval});
  } catch (err) {
    if (err.data && err.data.ok === false) throw err;
    throw new Error('提交结果不明，请先核对任务列表，勿重复提交。');
  }
  if (r.ok !== true || !r.job || r.target !== p.target) throw new Error('提交结果不明，请先核对任务列表');
  return r;
}

async function startCompress(replace = false) {
  const c = state.c;
  if (!c.items.length || c.busy) return;
  const replacing = replace === true;
  const page = currentExtractPageToken();
  if (replacing && (c.par2 || state.view !== 'compress' || !canUseExtractPage(page))) return;
  // 预填还没落地就提交，会让“刚提交的草稿”和随后落地的“上次参数”互相覆盖。
  if (prefillBlocksSubmit()) { toast('正在按上次参数预填，请稍候再开始', 'info'); return; }
  const name = ($('#c-name').value || defaultArchiveName()).trim();
  if (!name) { toast('请填写归档名称', 'err'); return; }
  // Snapshot the submitted draft: the response is applied only to this exact
  // generation, so edits made while it is in flight cannot be wiped later.
  const snapshot = {
    version: c.draftVersion,
    draftEpoch: c.draftEpoch,
    items: c.items.slice(),
    paths: c.items.map((i) => i.path),
    name,
    dest: c.dest || dirName(c.items[0].path),
    nameRev: c.nameRev,
    destRev: c.destRev,
  };
  let resolveSubmit = null;
  const submitTicket = {
    preIdentity: c.draftIdentity,
    snapshotEpoch: c.draftEpoch,
    done: false,
    ok: false,
    successorIdentity: null,
    successorEpoch: null,
    promise: new Promise((resolve) => { resolveSubmit = resolve; }),
  };
  activeSubmitTicket = submitTicket;
  c.busy = true;
  $('#c-start').disabled = true;
  $('#c-outhint').textContent = '正在创建…';
  try {
    const payload = () => ({
      inputs: c.items.map(i => i.path),
      name: ($('#c-name').value || defaultArchiveName()).trim(),
      destDir: c.dest || dirName(c.items[0].path),
      format: c.format,
      level: c.level,
      method: c.method,
      threads: c.threads || 0,
      splitBytes: c.splitBytes,
      password: c.pw,
      encryptNames: c.encryptNames,
      excludeMeta: c.excludeMeta,
      solid: c.solid,
      par2Percent: c.par2 ? c.par2Pct : 0,
      par2Single: c.par2 && !!c.par2Single,
    });
    const body = payload();
    const current = () => state.c === c && activeSubmitTicket === submitTicket && c.busy
      && canUseExtractPage(page) && !prefillBlocksSubmit() && !hasPendingManualCompressOperation(c.draftIdentity)
      && c.draftIdentity === submitTicket.preIdentity && c.draftEpoch === snapshot.draftEpoch
      && c.draftVersion === snapshot.version && c.nameRev === snapshot.nameRev && c.destRev === snapshot.destRev
      && c.items.length && JSON.stringify(payload()) === JSON.stringify(body);
    const r = replacing ? await confirmReplacement({...body, overwrite:true}, current) : await api('/compress', body);
    if (!r) { c.busy = false; renderCompress(); refreshTarget(); return; }
    // Accepted: this draft is no longer "待压缩".  A failed request keeps it.
    const identityBefore = c.draftIdentity;
    settleSubmittedDraft(snapshot);
    if (c.draftIdentity !== identityBefore) {
      // 结算实际落地：记录后继草稿身份，仅允许“点击提交后发起”的 B 落到新草稿。
      submitTicket.ok = true;
      submitTicket.successorIdentity = c.draftIdentity;
      submitTicket.successorEpoch = c.draftEpoch;
    }
    c.busy = false;
    renderCompress();
    // 成功结算后若还有等待期间留下的输入，必须重新检查其目标/重名。
    refreshTarget();
    jobSubmitted(r.target && !r.target.includes('[REDACTED]') ? `开始压缩 · ${baseName(r.target)}` : '开始压缩 · 位置已隐藏', r.job);
  } catch (err) {
    toast(replacing ? replacementNotice(err) : err.message, 'err');
    c.busy = false;
    renderCompress();
    refreshTarget();
  } finally {
    submitTicket.done = true;
    if (resolveSubmit) resolveSubmit();
  }
}

const SAVED_PASSWORD_ERROR = '已保存的密码未能解锁此归档，请重新输入';
/** 密码错误/缺失：复位旧密码上下文、显示横幅并把焦点放回密码框。 */
function showPasswordError(message, pageToken = null) {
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
  const ownsFocus = !pageToken || canUseExtractPage(pageToken);
  const box = $('#x-pw');
  if (box && ownsFocus) { box.focus(); box.select(); }
  x.passwordAlertTimer = setTimeout(() => {
    if (state.x === x && state.view === 'extract' && x.archiveSeq === archiveSeq
        && x.passwordRevision === passwordRevision && x.passwordAlert === error
        && x.error === error && !$('.sheet-back, #review-dialog[open]')
        && (!pageToken || pageTokenMatches(pageToken))) {
      setStatusText('#x-error-live', error);
    }
  }, 400);
}

/** 加密归档在入队前先确认密码：避免先弹“开始解压”成功提示、再变成失败任务。 */
async function confirmPasswordForAction() {
  const x = state.x;
  const revision = x.passwordRevision;
  const seq = x.archiveSeq;
  const pageToken = currentExtractPageToken();
  const current = () => x.archiveSeq === seq && x.passwordRevision === revision;
  if (!x.info || !(x.info.needsPassword || x.info.encrypted)) return true;
  if (!x.pw && !x.info.savedPasswordUsed) {
    showPasswordError('请输入密码', pageToken);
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
    showPasswordError(err.message || '密码不正确，或该文件已损坏', pageToken);
    return false;
  }
}

// Shared guard for clicks, menu commands and keyboard shortcuts, through enqueue.
async function runArchiveAction(action) {
  const x = state.x;
  if (x.loading || x.actionPending || $('#x-verify').disabled) return;
  x.actionSeq = (x.actionSeq || 0) + 1;
  const owner = x.archiveSeq;
  x.actionPending = true;
  const actions = $('#x-panel .actionbar');
  actions.setAttribute('aria-busy', 'true');
  try { await action(); } finally {
    if (x.archiveSeq === owner) {
      x.actionPending = false;
      actions.removeAttribute('aria-busy');
    }
  }
}
function startExtract(onExists, chain) {
  const x = state.x;
  if (chain) {
    // AE-03：冲突/恢复回调只能续链，不能新建操作；旧链已被替换或配置变化
    // （含改后改回）时 extractChainMatches 为假，直接丢弃。
    if (!extractChainMatches(x, chain)) return undefined;
    if (x.actionPending) {
      // 冲突对话框若在上一动作的 finally 清 actionPending 之前就 resolve，
      // 延后一个微任务再续链；仍被其它动作占用则放弃，不抢当前操作。
      Promise.resolve().then(() => {
        if (!extractChainMatches(x, chain)) return undefined;
        if (x.actionPending) return undefined;
        return runArchiveAction(() => submitExtract(onExists, chain));
      });
      return undefined;
    }
    return runArchiveAction(() => submitExtract(onExists, chain));
  }
  return runArchiveAction(() => submitExtract(onExists));
}
async function submitExtract(onExists, chainArg) {
  const x = state.x;
  if (!x.path || !x.info) return;
  // AE-03：整包确认属于“一次提交链”。新的按钮/菜单/快捷键发起创建新链，
  // 必须重新确认；只有同一链的冲突/恢复回调携带 chain 才能复用确认。
  const chain = chainArg || createExtractChain(x);
  if (chainArg) {
    if (!extractChainMatches(x, chainArg)) return;
  } else {
    x.activeExtractChain = chain;
  }
  // 冲突选择仅对发起它的归档、选择和输出配置有效。原生打开、拖放或
  // 目标选择器返回都可能在等待响应或确认期间切换上下文。
  const { archiveSeq, path, intentRev, passwordRevision, remember, dest, autoFolder, overwrite } = x;
  const editRev = x.editRev || 0;
  const current = () => state.x === x && x.archiveSeq === archiveSeq && x.path === path
    && x.intentRev === intentRev && x.passwordRevision === passwordRevision && x.remember === remember
    && x.dest === dest && x.autoFolder === autoFolder && x.overwrite === overwrite
    && (x.editRev || 0) === editRev;
  const alive = () => current() && extractChainMatches(x, chain) && extractChainPageMatches(chain);
  // Click handlers pass the MouseEvent here; only the two explicit choices
  // from the decision dialog are meaningful to the server.
  const choice = onExists === 'rename' || onExists === 'merge' ? onExists : '';
  if (x.selSupported && x.busy) { endExtractChain(x, chain); return; }
  // selectionPayload() 不再触发网络或物化：预检已保证数据完整。
  // 缺少完整层级属内部不变式违例，不是提交后再次拒绝。
  let entries;
  try {
    entries = selectionPayload();
  } catch (_) {
    endExtractChain(x, chain);
    toast('选择状态不完整，请重新选择', 'err');
    return;
  }
  if (x.selSupported && entries && entries.length === 0) { endExtractChain(x, chain); return; }
  // D2-2：UI 提交前拒绝超 1000 条（服务端 _MAX_PARTIAL_ENTRIES 同样会 400）。
  if (entries && entries.length > 1000) {
    endExtractChain(x, chain);
    toast(`一次最多选择 1000 个条目（当前 ${entries.length} 个）；可改选整个目录以整棵子树下发`, 'err');
    return;
  }
  // 加密归档先验证密码再入队，避免“已开始”成功提示随后变成失败任务。
  if (!(await confirmPasswordForAction()) || !alive()) { endExtractChain(x, chain); return; }
  // AE-02/AE-03：重试的部分任务默认不扩大范围。只有“整包”（entries === null）
  // 且本提交链尚未确认过整包时要求明确确认；重选的子集载荷直接放行。
  // 确认只写入本链（chain.confirmed），不写 guard、不发服务端。
  if (entries === null && scopeGuardBlocksWhole(x)) {
    if (!extractModalAvailable(chain)) {
      notifyExtractModalUnavailable(x, chain);
      endExtractChain(x, chain);
      return;
    }
    const choice = await askChoice({
      title: '确认整包解压',
      body: '原任务为部分解压，原条目选择已失效，当前未重新选择条目。'
        + '继续将改为解压整个归档；也可点取消后回到列表重新勾选要解压的条目。',
      actions: [
        { label: '取消', kind: 'quiet', value: null },
        { label: '确认整包', kind: 'primary', value: 'whole' },
      ],
      extractOwned: true,
    });
    if (!alive()) { endExtractChain(x, chain); return; }
    if (!extractModalAvailable(chain)) {
      notifyExtractModalUnavailable(x, chain);
      endExtractChain(x, chain);
      return;
    }
    if (choice !== 'whole') { endExtractChain(x, chain); restoreExtractFocus(); return; }
    const g = x.scopeGuard;
    if (!scopeGuardActive(x) || !g || g.archiveSeq !== x.archiveSeq || g.path !== x.path) {
      endExtractChain(x, chain);
      return;
    }
    chain.confirmed = true;
  }
  try {
    const request = {
      path: x.path,
      password: x.pw,
      remember: x.remember,
      info: x.info,
      destDir: x.dest || dirName(x.path),
      autoFolder: x.autoFolder,
      overwrite: x.overwrite,
      ...(entries ? { entries } : {}),
      ...(choice ? { onExists: choice } : {}),
    };
    let r;
    try {
      r = await api('/extract', request);
    } catch (err) {
      const p = err && err.data;
      if (!p || p.ok !== false || p.code !== 'confirm_merge' || choice !== 'merge' || overwrite !== 'overwrite'
          || chain.mergeAllowed !== true || p.dest !== chain.conflictDest
          || typeof p.mergeApproval !== 'string' || !/^[\w-]{32}$/.test(p.mergeApproval)
          || typeof p.dest !== 'string' || !p.dest.startsWith('/') || dirName(p.dest) !== request.destDir
          || /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}:\\]/u.test(p.dest) || /\/(?:\.{1,2})?$/.test(p.dest)
          || !Array.isArray(p.members) || !p.members.length || p.members.length > 128
          || new Set(p.members).size !== p.members.length || p.members.some(m => typeof m !== 'string'
            || /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}:\\]/u.test(m) || m.split('/').some(n => !n || n === '.' || n === '..'))) throw err;
      if (!alive() || !extractModalAvailable(chain)) { endExtractChain(x, chain); return; }
      const approved = await askChoice({ title: `确认替换 ${p.members.length} 个文件？`,
        body: `目标：${p.dest}\n以下文件将被替换，原件单独保全，不会自动还原：\n${p.members.join('\n')}`,
        extractOwned: true, multiline: true,
        actions: [{ label: '取消', kind: 'quiet', value: null },
          { label: '确认替换', kind: 'primary', value: 'replace' }],
      });
      if (approved !== 'replace' || !alive() || !extractModalAvailable(chain)) {
        endExtractChain(x, chain); return;
      }
      r = await api('/extract', { ...request, mergeApproval: p.mergeApproval });
    }
    const location = r.dest && !r.dest.includes('[REDACTED]') ? `到 ${baseName(r.dest)}` : ' · 位置已隐藏';
    jobSubmitted(entries ? `开始解压选中 ${entries.length} 项${location}` : `开始解压${location}`, r.job);
    endExtractChain(x, chain);
  } catch (err) {
    if (!alive()) { endExtractChain(x, chain); return; }
    const data = (err && err.data) || {};
    if (data.code === 'exists') {
      if (!extractModalAvailable(chain)) {
        notifyExtractModalUnavailable(x, chain);
        endExtractChain(x, chain);
        return;
      }
      const root = state.meta?.sessionOutput;
      chain.conflictDest = data.dest;
      chain.mergeAllowed = !state.meta?.legacyCopy || (!!root && !entries && autoFolder && overwrite === 'overwrite'
        && (dest || dirName(path)) === root && dirName(path) === root && /\.(zip|7z)$/i.test(path));
      askExists(data, alive, chain);
      return;
    }
    if (isExtractRecoveryCode(data.code)) {
      if (!extractModalAvailable(chain)) {
        notifyExtractModalUnavailable(x, chain);
        endExtractChain(x, chain);
        return;
      }
      if (askRecovery(data, alive, chain)) return;
    }
    endExtractChain(x, chain);
    toast(err.message, 'err');
  }
}

/** "That folder is already there": merge, make a copy, or stop.  The old flow
 * silently produced 包 2, 包 3 … and people never knew which copy was current. */
function askExists(data, current, chain) {
  const merge = chain.mergeAllowed === true;
  const destName = baseName(data.dest || '');
  askChoice({
    title: `「${destName}」已存在`,
    body: (!merge ? '此处只能新建副本。' : state.meta?.sessionOutput
      ? '合并仅替换已有普通文件，下一步须核对清单。'
      : '目标位置已有同名文件夹。合并会把新文件解压进去（按当前覆盖规则处理重名）；')
      + '新建副本会解压到「' + (data.suggestion ? baseName(data.suggestion) : '新文件夹') + '」。',
    actions: [
      { label: '取消', kind: 'quiet', value: null },
      { label: '新建副本', kind: 'ghost', value: 'rename' },
      ...(merge ? [{ label: '合并', kind: 'primary', value: 'merge' }] : []),
    ],
    extractOwned: true,
  }).then((choice) => {
    if (!current()) { endExtractChain(state.x, chain); return; }
    if (!extractModalAvailable(chain)) {
      notifyExtractModalUnavailable(state.x, chain);
      endExtractChain(state.x, chain);
      return;
    }
    if (choice) startExtract(choice, chain);
    else { endExtractChain(state.x, chain); restoreExtractFocus(); }
  });
}

// WKWebView 鼠标点按钮后可能只有 BODY 处于焦点。弹窗关闭后只补缺失的焦点，
// 不覆盖键盘发起者、其他弹窗或已切换的页面。
function restoreExtractFocus() {
  if (state.view !== 'extract' || document.activeElement !== document.body || $('.sheet-back, #review-dialog[open]')) return;
  const start = $('#x-start');
  if (start && !start.disabled && start.offsetParent !== null) start.focus({ preventScroll: true });
}

/** Submit-time destination problem: explain the specific cause, name the
 * target path, and offer only actions that can actually succeed.  A merge is
 * never offered for a file/dir type conflict. */
const EXTRACT_RECOVERY_CODES = ['dest_type', 'dest_changed', 'permission', 'read_only',
  'no_space', 'dest_uncreatable', 'path_missing', 'not_dir', 'is_dir',
  'type_conflict'];
function isExtractRecoveryCode(code) {
  return !!code && code !== 'exists' && EXTRACT_RECOVERY_CODES.indexOf(code) >= 0;
}
function askRecovery(data, current, chain) {
  const code = data && data.code;
  if (!isExtractRecoveryCode(code)) return false;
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
  askChoice({ title, body: parts.join(' '), actions, extractOwned: true }).then(async (picked) => {
    if (!current()) { endExtractChain(state.x, chain); return; }
    if (!extractModalAvailable(chain)) {
      notifyExtractModalUnavailable(state.x, chain);
      endExtractChain(state.x, chain);
      return;
    }
    if (!picked) { endExtractChain(state.x, chain); restoreExtractFocus(); return; }
    if (picked === 'rename') { startExtract('rename', chain); return; }
    if (picked !== 'change') { endExtractChain(state.x, chain); return; }
    const destPicked = await pickDestOwned('recovery-change', {
      title: '选择解压位置',
      dir: state.x.dest || dirName(state.x.path),
    }, () => current());
    if (!destPicked.ok) {
      if (destPicked.error && !destPicked.stale) {
        toast(destPicked.error.message || '无法选择目录', 'err');
      } else if (destPicked.stale && destPicked.reason === 'page') {
        toast('已离开解压页，未应用所选目录；请回到解压页重新选择', 'info');
      } else if (destPicked.stale && destPicked.reason === 'modal') {
        toast('另有弹窗打开，未应用所选目录；请关闭弹窗后重新选择', 'info');
      }
      endExtractChain(state.x, chain);
      return;
    }
    if (!current()) { endExtractChain(state.x, chain); return; }
    if (!extractModalAvailable(chain)) {
      notifyExtractModalUnavailable(state.x, chain);
      endExtractChain(state.x, chain);
      return;
    }
    if (!commitDestPick(destPicked)) { endExtractChain(state.x, chain); return; }
    bumpExtractEdit();
    endExtractChain(state.x, chain);
    renderExtract();
    const dest = $('#x-dest');
    if (dest && dest.offsetParent !== null) dest.focus();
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

async function copyPaths() { return false; }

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

function cancelFailureMessage(job) {
  if (!job) return { kind: 'info', message: '任务已不存在或已从列表消失，已刷新' };
  if (job.savingPassword) return { kind: 'info', message: '任务正在保存密码，暂时不能取消' };
  if (job.status !== 'running' && job.status !== 'queued') {
    return { kind: 'info', message: '任务已结束，无需取消' };
  }
  if (String(job.phase || '').includes('取消')) {
    return { kind: 'info', message: '取消请求已受理，任务正在结束…' };
  }
  return { kind: 'info', message: '取消未生效：任务状态已变化，请查看最新列表' };
}

async function cancelJob(id) {
  if (!id) return { ok: false };
  const existing = state.jobs.find((job) => job.id === id);
  if (state.cancelPending.has(id) || state.cancelAccepted.has(id) || cancelInProgress(existing)) {
    toast('取消请求已受理，任务正在结束…', 'info');
    return { ok: false, busy: true };
  }
  state.cancelPending.add(id);
  if (state.view === 'queue') renderQueue();
  try {
    await api('/job/cancel', { id });
    await refreshJobsNow();
    const job = state.jobs.find((item) => item.id === id);
    if (!job) {
      state.cancelAccepted.delete(id);
      toast('任务已不存在或已从列表消失，已刷新', 'info');
      return { ok: true, terminal: true, gone: true };
    }
    if (job.status !== 'running' && job.status !== 'queued') {
      state.cancelAccepted.delete(id);
      if (job.status === 'cancelled') toast('任务已取消', 'ok');
      else toast(`任务已${job.status === 'done' ? '完成' : job.status === 'error' ? '失败' : '结束'}，无需取消`, 'info');
      return { ok: true, terminal: true };
    }
    // 请求已受理但任务仍在收尾：锁存取消按钮，保持轮询直到真正终态。
    state.cancelAccepted.add(id);
    toast('取消请求已受理，任务正在结束…', 'info');
    return { ok: true, terminal: false };
  } catch (err) {
    await refreshJobsNow().catch(() => {});
    const job = state.jobs.find((item) => item.id === id);
    // 注意：不能用 cancelInProgress（它包含当前正在进行的 cancelPending），
    // 否则本次请求被拒绝/通信失败时会被误判成“已被受理”。
    if (job && job.status === 'running'
        && (state.cancelAccepted.has(id) || String(job.phase || '').includes('取消'))) {
      state.cancelAccepted.add(id);
      toast('取消请求已受理，任务正在结束…', 'info');
      return { ok: true, terminal: false, accepted: true };
    }
    const hasPayload = !!(err && err.data && typeof err.data === 'object');
    if (hasPayload && err.data.ok === false && !err.data.error) {
      const fb = cancelFailureMessage(job);
      toast(fb.message, fb.kind);
    } else if (hasPayload && err.data.error) {
      toast(err.data.error, 'err');
    } else {
      toast((err && err.message) || '取消任务失败，请稍后重试', 'err');
    }
    return { ok: false, error: err };
  } finally {
    state.cancelPending.delete(id);
    if (state.view === 'queue') renderQueue();
  }
}

async function removeJob(id) {
  if (!id) return { ok: false };
  if (state.removePending.has(id)) return { ok: false, busy: true };
  state.removePending.add(id);
  try {
    await api('/job/remove', { id });
    await refreshJobsNow();
    const still = state.jobs.find((item) => item.id === id);
    if (still) {
      // 兼容旧服务/竞态：即使 HTTP 说 ok，只要列表里还在就不能报成功。
      const msg = still.savingPassword ? '任务正在保存密码，暂时不能移除'
        : (still.status === 'running' || still.status === 'queued')
          ? '运行中或排队中的任务不能直接移除，请先取消'
          : '任务未能移除，请重试';
      toast(msg, 'info');
      return { ok: false, retained: true };
    }
    state.cancelAccepted.delete(id);
    toast('已从列表移除 · 输出文件未动', 'ok');
    return { ok: true };
  } catch (err) {
    await refreshJobsNow().catch(() => {});
    const still = state.jobs.find((item) => item.id === id);
    if (!still) {
      toast('任务已不存在或已从列表移除', 'info');
      return { ok: false, gone: true };
    }
    if (still.savingPassword) {
      toast('任务正在保存密码，暂时不能移除', 'info');
      return { ok: false };
    }
    if (still.status === 'running' || still.status === 'queued') {
      toast('运行中或排队中的任务不能直接移除，请先取消', 'info');
      return { ok: false };
    }
    if (err && err.data && err.data.error) toast(err.data.error, 'err');
    else toast((err && err.message) || '移除任务失败，请稍后重试', 'err');
    return { ok: false, error: err };
  } finally {
    state.removePending.delete(id);
  }
}

/** Re-run a finished compression with the exact same inputs. */
async function recompress(job) {
  const inputs = (job && Array.isArray(job.inputs) ? job.inputs : []).filter(Boolean);
  if (!inputs.length) {
    toast('原始文件列表已不可用，未改动当前草稿', 'err');
    return { ok: false, empty: true };
  }
  // 与历史预填共用替换请求归属：后发起的替换接管，旧请求过期后静默作废；
  // 准备/确认期间阻塞开始压缩，避免旧草稿被提交。
  const token = ++prefillClick;
  const viewAtClick = state.view;
  const viewSeqAtClick = state.viewSeq || 0;
  const flight = { canWrite: true, superseded: false };
  for (const entry of preflights.values()) {
    entry.canWrite = false;
    entry.superseded = true;
  }
  preflights.set(token, flight);
  const manualOp = beginManualCompressOperation('recompress');
  try {
    // 先在草稿之外把全部输入查完；任何缺失都不写草稿、不静默缩减。
    const statResults = await Promise.all(inputs.map((p) => statPath(p)));
    if (flight.superseded) return { ok: false, superseded: true };
    const missing = inputs.filter((_, i) => !statResults[i]);
    if (missing.length) {
      const names = missing.slice(0, 2).map(baseName).join('、')
        + (missing.length > 2 ? '…' : '');
      toast(missing.length === inputs.length
        ? `该任务的全部 ${inputs.length} 个输入都无法读取（可能已移动或删除），未改动当前草稿：${names}`
        : `该任务有 ${missing.length} 个输入无法读取（可能已移动或删除），不会静默缩减，未改动当前草稿：${names}`,
        'err');
      return { ok: false, missing: missing.length };
    }
    const seen = new Set();
    const usable = [];
    for (let i = 0; i < inputs.length; i += 1) {
      const key = normEntry(inputs[i]);
      if (seen.has(key)) continue;
      seen.add(key);
      usable.push(statResults[i]);
    }
    if (!usable.length) {
      toast('原始文件列表已不可用，未改动当前草稿', 'err');
      return { ok: false, empty: true };
    }
    const c = state.c;
    const version = c.draftVersion;
    if (compressDraftHasWork()) {
      const impact = compressDraftImpact();
      const replace = await askChoice({
        title: '用该任务的输入替换当前草稿？',
        body: `替换将覆盖${impact.join('、')}，被替换的内容无法恢复（不会恢复原任务密码）；磁盘文件不受影响。`,
        actions: [
          { label: '保留当前草稿', kind: '', value: false },
          { label: '替换为原任务文件', kind: 'primary', value: true },
        ],
      });
      if (!replace) return { ok: false, cancelled: true };
      if (flight.superseded) return { ok: false, superseded: true };
      if (c.draftVersion !== version) {
        toast('草稿在确认期间已变化，未替换', 'info');
        return { ok: false, changed: true };
      }
    }
    // 一次性应用：仅在这里替换列表/名称/目标；格式、级别、方法、固实、
    // 元数据、加密文件名、分卷、PAR2 等无关偏好保留，密码清空且不回读任务。
    resetCompressDraft();
    c.items = usable;
    c.pw = '';
    const pwInput = $('#c-pw');
    if (pwInput) { pwInput.value = ''; pwInput.type = 'password'; }
    const eye = $('#c-pw-eye');
    if (eye) {
      eye.innerHTML = icon('i-eye');
      eye.setAttribute('aria-label', '显示密码');
      eye.title = '显示密码';
    }
    syncAutoDraftFields();
    if (state.view === viewAtClick && (state.viewSeq || 0) === viewSeqAtClick) {
      setView('compress');
    } else {
      renderCompress();
    }
    refreshTarget();
    toast('已用该任务的文件替换当前草稿；确认后点击「开始压缩」', 'info', 'i-retry');
    return { ok: true };
  } finally {
    preflights.delete(token);
    endManualCompressOperation(manualOp);
  }
}

/** E-04：解压到…（两个菜单共用）。菜单打开时捕获上下文，点击时先核对
 *  旧动作是否仍属当前界面；选择器打开→返回期间再经统一选择器归属校验，
 *  任何过期结果零写入、零提交；有效结果只更新目标并经正常 startExtract
 *  （含校验、整包确认与 actionPending 锁）至多提交一次。 */
async function extractTo(menuCtx) {
  const x = state.x;
  if (!x.path || !x.info) return;
  if (menuCtx && !destContextMatches(menuCtx)) return;
  const picked = await pickDestOwned('extractTo', {
    title: '解压到…',
    dir: x.dest || dirName(x.path),
  });
  if (!picked.ok) {
    if (picked.error && !picked.stale) {
      toast(picked.error.message || '无法选择目录', 'err');
    } else if (picked.stale && picked.reason === 'page') {
      toast('已离开解压页，未应用所选目录；请回到解压页重新选择', 'info');
    } else if (picked.stale && picked.reason === 'modal') {
      toast('另有弹窗打开，未应用所选目录；请关闭弹窗后重新选择', 'info');
    }
    return;
  }
  if (!commitDestPick(picked)) return;
  bumpExtractEdit();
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
function updateItems() { return []; }

function menuCompressBlank() {
  return [
    { label: '添加文件…', icon: 'i-plus', kbd: '⌘O', action: () => $('#c-pick').click() },
    { sep: true },
    { label: '清空列表', icon: 'i-trash', danger: true,
      disabled: !state.c.items.length, action: clearCompressList },
    ...updateItems(),
    { label: '设置…', icon: 'i-gear', action: openSettings },
  ];
}

function menuExtractRow(entry) {
  const x = state.x;
  const menuCtx = destPickContext();
  return withPar2([
    { label: '拷贝条目名称', icon: 'i-copy', action: () => copyPaths([entry]) },
    { sep: true },
    { label: '在 Finder 中显示压缩包', icon: 'i-folder', action: () => native('reveal', { path: x.path }) },
    { label: '拷贝压缩包路径', icon: 'i-file', action: () => copyPaths([x.path]) },
    { sep: true },
    { label: '解压到…', icon: 'i-extract', disabled: !!x.error, action: () => extractTo(menuCtx) },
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
  const menuCtx = destPickContext();
  return withPar2([
    { label: '开始解压', icon: 'i-extract', kbd: '⌘↵', disabled: !ready,
      action: () => {
        if (!destContextMatches(menuCtx)) {
          toast('页面或解压设置已变化，请重新打开菜单后开始解压', 'info');
          return;
        }
        return startExtract();
      } },
    { label: '解压到…', icon: 'i-folder', disabled: !ready, action: () => extractTo(menuCtx) },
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
  const recNote = typeof job.recoveryNote === 'string' ? job.recoveryNote.trim() : '';
  const held = recoveryHeld(job);
  const unverified = !!recNote || held || job.status === 'interrupted';
  const items = [];

  if (live && !held && !job.savingPassword && !job.commitStarted) {
    const busyCancel = cancelInProgress(job);
    items.push({
      label: busyCancel ? '取消任务（正在取消…）' : '取消任务',
      icon: 'i-stop', danger: true, disabled: busyCancel,
      action: () => cancelJob(job.id),
    });
  }
  // Manual custody identifies a shared path, not trusted file contents.
  const handed = job.status === 'handed' && job.kind === 'compress' && job.outputs?.[0];
  if ((done || handed) && target && !unverified) {
    items.push({ label: '在 Finder 中显示', icon: 'i-folder', action: () => native('reveal', { path: target }) });
    if (done) {
      items.push({ label: job.kind === 'extract' ? '打开所在位置' : '打开归档', icon: 'i-external',
        action: () => native('open', { path: target }) });
    }
    items.push({ label: '拷贝路径', icon: 'i-copy', action: () => copyPaths([target]) });
  }
  if (job.status === 'error') {
    items.push({ label: '拷贝错误信息', icon: 'i-copy',
      action: () => copyPaths([recNote ? `${job.error || ''}\n${recNote}`.trim() : (job.error || '')]) });
  }

  const redo = [];
  if (!unverified && job.kind === 'compress' && (job.inputs || []).length) {
    redo.push({ label: '再次压缩这些文件', icon: 'i-refresh', action: () => recompress(job) });
  }
  if (!unverified && job.kind === 'extract' && job.srcPath && job.canPrefill !== false) {
    redo.push({ label: '再次解压', icon: 'i-refresh', action: () => retryFromJob(job) });
  }
  if (!unverified && (job.kind === 'test' || job.kind === 'par2') && job.srcPath) {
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
  const hasRecov = done && !unverified && target && (job.kind === 'par2'
    || (job.result && (job.result.par2 || job.result.recoveryFiles)));
  if (hasRecov) {
    if (items.length) items.push({ sep: true });
    items.push(...par2Menu(job.srcPath || target, 1));
  }
  if (!live && !held && !job.savingPassword) {
    if (items.length) items.push({ sep: true });
    items.push({ label: '从列表移除', icon: 'i-x', danger: true, action: () => removeJob(job.id) });
  }
  return items;
}

function menuQueueBlank() {
  const scope = clearScopeFromState();
  const info = clearScopeInfo(scope);
  return [
    { label: '刷新任务列表', icon: 'i-refresh', action: refreshJobsNow },
    { label: clearButtonLabel(scope), icon: 'i-trash',
      disabled: !info.clearable || state.clearBusy,
      action: () => clearFromMenu() },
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
    const ticket = captureCompressAddTicket();
    const entryHasWork = compressDraftHasUnrelatedWork();
    const result = await addToCompress(paths, { ticket, quiet: true });
    // 旧外部事件在等待 stat 期间草稿已被清空/替换/结算：丢弃结果，不抢页、
    // 不改格式偏好、不自动开始、不误报。
    if (!result || result.stale) return;
    if (result.error) { toast('无法加入压缩列表，请重试', 'err'); return; }
    const appliedIdentity = Number.isFinite(result.identity)
      ? result.identity : state.c.draftIdentity;
    if (state.c.draftIdentity !== appliedIdentity) return;
    const added = Number.isFinite(result.added) ? result.added : 0;
    const duplicates = Number.isFinite(result.duplicates) ? result.duplicates : 0;
    const failed = Number.isFinite(result.failed) ? result.failed : 0;
    // 读取失败（含部分失败）：保留可读项，但不自动提交、不改格式、不称完整成功。
    if (failed > 0) {
      const parts = [];
      if (added > 0) parts.push(`仅加入 ${added} 项`);
      if (duplicates > 0) parts.push(`${duplicates} 项已在列表中`);
      parts.push(`${failed} 项无法读取`);
      parts.push('未自动开始，请检查后手动开始压缩');
      toast(parts.join(' · '), 'err');
      return;
    }
    // 零新增（重复/空结果）：只反馈重复，不当作新增成功，不自动开始。
    if (added <= 0) {
      if (duplicates > 0) {
        toast(`${paths.length === 1 ? '这个文件' : `这 ${duplicates} 个文件`}已在列表中`, 'info');
      }
      return;
    }
    const requestedAuto = state.settings.serviceAutoStart !== false;
    const independent = !entryHasWork && result.independent === true;
    const dupNote = duplicates > 0 ? ` · ${duplicates} 项已在列表中` : '';
    if (!independent) {
      // 已有手动草稿 / 等待期间另有编辑、新增或尚未完成的手动操作：
      // 不自动提交，不覆盖用户参数；保留可读输入并明确提示人工确认。
      if (requestedAuto || result.manualBlocked) {
        toast(`已加入压缩列表 · ${added} 项${dupNote}；当前草稿已有内容、编辑或未完成的手动操作，未自动开始，请确认后手动开始压缩`, 'info', 'i-plus');
      } else {
        toast(`已加入压缩列表 · ${added} 项${dupNote}`, 'info', 'i-plus');
      }
      return;
    }
    // 空草稿的有效独立请求：应用 Finder 格式，保留正常自动/手动正例。
    const fmt = state.settings.serviceFormat;
    if (fmt) {
      state.c.serviceFormatApplied = true;
      if (fmt !== state.c.format) {
        state.c.format = fmt;
        renderCompress();
        refreshTarget();
      }
    }
    if (!requestedAuto) {
      toast(`已加入压缩列表 · ${added} 项${dupNote}`, 'info', 'i-plus');
      return;
    }
    if (duplicates > 0) toast(`已添加 ${added} 项${dupNote}`, 'ok');
    else toast(`已添加 ${added} 项`, 'info', 'i-plus');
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
  // 打开任何弹窗都作废尚未返回的任务定位：即使弹窗关闭、焦点已恢复，迟到定位也不得再抢焦点/滚动/误报。
  state.openTaskSeq = (state.openTaskSeq || 0) + 1;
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
    if (e.key !== 'Tab' || e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || back.inert) return;
    // WebKit may skip buttons in its native Tab order, including the last
    // control. Cycle within this sheet even when that control is skipped.
    const items = [...back.querySelectorAll(FOCUSABLE)]
      .filter((el) => el.tabIndex >= 0 && !el.matches(':disabled') && !el.closest('[inert]')
        && el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
    e.preventDefault();
    const current = items.indexOf(document.activeElement);
    const start = current < 0 && e.shiftKey ? 0 : current;
    for (let i = 1; i <= items.length; i++) {
      const next = items[(start + (e.shiftKey ? -i : i) + items.length) % items.length];
      next.focus();
      if (document.activeElement === next) break;
    }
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
    const canFocus = (el) => !!(el && el.isConnected && typeof el.focus === 'function'
      && (el === document.body || el.offsetParent !== null));
    const top = underneath[underneath.length - 1];
    if (top) {
      const inside = !!(opener && canFocus(opener)
        && ((top.contains && top.contains(opener)) || opener === top));
      const target = inside ? opener
        : (top.querySelector(FOCUSABLE) || document.querySelector('.shell') || document.body);
      if (canFocus(target)) target.focus({ preventScroll: true });
      else if (typeof top.focus === 'function') top.focus({ preventScroll: true });
      return;
    }
    if (canFocus(opener)) {
      opener.focus({ preventScroll: true });
      return;
    }
    // Opener was removed/hidden while the sheet was open (async close or a
    // page switch): never focus a hidden extract control; fall back to the
    // newly active navigation/page shell.
    const nav = document.querySelector('.nav-item.is-active[data-nav]');
    const target = (nav && canFocus(nav) ? nav : null)
      || document.querySelector('.shell') || document.body;
    if (canFocus(target)) target.focus({ preventScroll: true });
  };
}

/** Escape belongs to the topmost sheet only: closing an update dialog opened
 *  from settings must not take the settings sheet down with it. */
function topSheet(back) {
  const sheets = [...document.querySelectorAll('.sheet-back')];
  return sheets[sheets.length - 1] === back;
}

/** Small decision dialog: resolves with the chosen value, or null on cancel. */
function askChoice({ title, body, actions, extractOwned = false, multiline = false }) {
  return new Promise((resolve) => {
    const back = document.createElement('div');
    back.className = 'sheet-back';
    back.innerHTML = `
      <div class="sheet sheet-ask" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="ask-body">
          <h2>${esc(title)}</h2>
          <p${multiline ? ' style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto"' : ''}>${esc(body)}</p>
        </div>
        <div class="sheet-foot">
          ${actions.map((a, i) => `<button class="btn ${a.kind}" data-choice="${i}">${esc(a.label)}</button>`).join('')}
        </div>
      </div>`;
    document.body.appendChild(back);
    reportDragRegion();
    const restore = modalize(back);
    let done = false;
    let cancelOwned = null;
    const close = (value) => {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', onKey);
      if (cancelOwned) extractModalClosers.delete(cancelOwned);
      restore();
      back.remove();
      reportDragRegion();
      resolve(value);
    };
    cancelOwned = () => close(null);
    if (extractOwned) extractModalClosers.add(cancelOwned);
    back.addEventListener('click', (e) => {
      if (!topSheet(back) || $('#review-dialog[open]')) return;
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
      if (document.activeElement === document.body && state.view === 'extract' && !$('.sheet-back, #review-dialog[open]')) {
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
function openSettings() {
  if (document.querySelector('.sheet-back, #review-dialog[open]')) return;
  const back = document.createElement('div');
  back.className = 'sheet-back';
  back.innerHTML = `<div class="sheet" role="dialog" aria-modal="true" aria-labelledby="beacon-title">
    <div class="sheet-head"><h2 id="beacon-title">Arca 1.4.0 · 受保护工作区</h2></div>
    <div class="sheet-body"><p>设置只读。外观调整仅在本次运行中有效。</p>
      <p>选择已导入的副本。文件写入“本次输出”，再从“导出结果”选择保存位置。</p>
      <p>密码仅本次使用，退出后需重新输入。请勿使用真实密码。</p>
      <p>新归档生成后，请在任务页逐项核对并接管。退出不会自动接管。</p>
      <p>未启用联网更新、统计或 Finder 集成。</p></div>
    <div class="sheet-foot"><button class="btn primary" type="button">知道了</button></div></div>`;
  document.body.append(back);
  const restore = modalize(back);
  function close() {
    if (!topSheet(back)) return;
    document.removeEventListener('keydown', escape);
    restore(); back.remove(); reportDragRegion();
  }
  function escape(e) { if (e.key === 'Escape' && !e.isComposing) close(); }
  back.querySelector('button').onclick = close;
  document.addEventListener('keydown', escape);
  reportDragRegion();
}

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
  parts.push('受保护工作区 · 不创建 RAR');
  card.title = parts.join('\n');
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
        toast('记录已更新，请在任务页核对', 'info');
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
    if (wasSystem) toast(`已切换到${next === 'dark' ? '深色' : '浅色'}外观，仅本次有效。重启后将跟随系统。`, 'info');
  });

  // Pill geometry follows layout, not paint: re-measure when the window or the
  // font metrics change, otherwise a resized window leaves every pill behind.
  window.addEventListener('resize', debounce(syncAllSegs, 60));
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(syncAllSegs);

  // compress
  $('#c-pick').addEventListener('click', async (e) => {
    e.stopPropagation();
    await manualPickAndAdd('files', { multiple: true, prompt: '添加' });
  });
  $('#c-add').addEventListener('click', async () => {
    await manualPickAndAdd('files', { multiple: true, prompt: '添加' });
  });
  $('#drop-c').addEventListener('click', async () => {
    await manualPickAndAdd('files', { multiple: true, prompt: '添加' });
  });
  $('#drop-c').addEventListener('keydown', async (e) => {
    // 子按钮（选择文件/选择文件夹）自己处理 Enter/Space；只接管 dropzone 本体。
    if (e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      await manualPickAndAdd('files', { multiple: true });
    }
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
    state.c.level = normalizeLevel(e.target.value, LEVEL_FALLBACK);
    bumpDraft();
    syncLevelControl();
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-split').addEventListener('change', (e) => {
    state.c.splitId = e.target.value;
    bumpDraft();
    if (state.c.splitId === 'custom') { $('#c-split-custom').classList.remove('hidden'); setTimeout(() => $('#c-split-custom').focus(), 30); }
    else $('#c-split-custom').classList.add('hidden');
    renderCompress();
    refreshTarget();
  });
  $('#c-split-custom').addEventListener('input', (e) => {
    state.c.splitCustom = e.target.value;
    state.c.splitBytes = parseSizeInput(e.target.value);
    bumpDraft();
    const total = cTotalSize();
    $('#c-split-hint').textContent = state.c.splitBytes
      ? (total ? `约 ${Math.ceil(total / state.c.splitBytes)} 个分卷` : '分卷大小 ' + fmtSize(state.c.splitBytes))
      : '格式示例：120m、1.5g';
    $('#c-outhint').textContent = buildOutHint();
    refreshTarget();
  });
  $('#c-pw').addEventListener('input', (e) => {
    state.c.pw = e.target.value;
    bumpDraft();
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
    bumpDraft();
    $('#c-pw-eye').innerHTML = icon('i-eye-off');
    $('#c-pw-eye').setAttribute('aria-label', '隐藏密码');
    $('#c-pw-eye').title = '隐藏密码';
    refreshCompressPasswordHint();
    $('#c-names-row').classList.toggle('hidden', !(state.c.pw && state.c.format !== 'zip'));
    $('#c-outhint').textContent = buildOutHint();
    toast('已生成临时密码，不复制、不保存', 'info', 'i-dice');
  });
  $('#c-names').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.encryptNames = next;
    bumpDraft();
    $('#c-outhint').textContent = buildOutHint();
  });
  $('#c-exclude').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.excludeMeta = next;
    bumpDraft();
  });
  $('#c-solid').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.solid = next;
    bumpDraft();
  });
  $('#c-method').addEventListener('change', (e) => { state.c.method = e.target.value; bumpDraft(); });
  $('#c-par2').addEventListener('click', (e) => {
    const next = e.currentTarget.getAttribute('aria-checked') !== 'true';
    e.currentTarget.setAttribute('aria-checked', String(next));
    state.c.par2 = next;
    bumpDraft();
    // No toast here: the row's own status line already states the consequence
    // and stays readable. A toast is for results, not for explaining an option
    // -- it vanished after ~3s, far from the control, with nothing to re-read.
    renderCompress();
  });
  $('#c-par2-pct').addEventListener('change', (e) => {
    state.c.par2Pct = parseInt(e.target.value, 10) || 5;
    bumpDraft();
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
      bumpDraft();
      renderCompress();
    });
  }
  $('#c-dest').addEventListener('click', async () => {
    const c = state.c;
    const identity = c.draftIdentity;
    const destRevAtOpen = c.destRev || 0;
    const pickSeq = c.destPickSeq = (c.destPickSeq || 0) + 1;
    const current = () => state.c === c && c.draftIdentity === identity
      && c.destPickSeq === pickSeq && (c.destRev || 0) === destRevAtOpen;
    let paths;
    try {
      paths = await pick('dest', {
        title: '选择保存位置',
        dir: c.dest || (c.items[0] ? dirName(c.items[0].path) : homeDir),
      });
    } catch (err) {
      // 异常同样不得改动目标/修订号/预检；只有仍属当前草稿与最新选择时提示。
      if (state.c === c && c.draftIdentity === identity && c.destPickSeq === pickSeq) {
        toast((err && err.message) || '选择保存位置失败', 'err');
      }
      return;
    }
    if (!Array.isArray(paths) || !paths.length) return;   // 取消不改任何状态
    // 旧返回不得写 dest / destTouched / destRev，不得触发旧预检或抢页；
    // 同草稿内只改名称/参数不会改变 identity/destRev/destPickSeq，仍正常生效。
    if (!current()) return;
    c.dest = paths[0];
    c.destTouched = true;
    c.destRev = destRevAtOpen + 1;
    bumpDraft();
    renderCompress();
    refreshTarget();
  });
  $('#c-name').addEventListener('input', (e) => {
    state.c.name = e.target.value;
    state.c.touchedName = true;
    state.c.nameRev += 1;
    bumpDraft();
    refreshTarget();
  });
  $('#c-start').addEventListener('click', startCompress);
  const replaceButton = document.createElement('button');
  replaceButton.id = 'c-replace';
  replaceButton.type = 'button';
  replaceButton.className = 'btn ghost';
  replaceButton.textContent = '覆盖…';
  replaceButton.disabled = $('#c-start').disabled || !!state.c.par2;
  replaceButton.addEventListener('click', () => startCompress(true));
  $('#c-start').before(replaceButton);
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
  $('#x-pw').addEventListener('input', (e) => {
    state.x.passwordRevision = (state.x.passwordRevision || 0) + 1;
    bumpExtractEdit();
    state.x.pw = e.target.value;
    if (state.x.info) state.x.info.savedPasswordUsed = false;
    // 错误提示保留到下一次“验证/开始解压/仅校验”结算：输入时不要把状态行
    // 刷成辅助提示，否则会和仍然显示的错误横幅自相矛盾。
    if (!state.x.error) {
      $('#x-pw-status').textContent = '仅本次使用，不保存密码';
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
    const picked = await pickDestOwned('dest', {
      title: '选择解压位置',
      dir: state.x.dest || dirName(state.x.path),
    });
    if (!picked.ok) {
      if (picked.error && !picked.stale) {
        toast(picked.error.message || '无法选择目录', 'err');
      } else if (picked.stale && picked.reason === 'page') {
        toast('已离开解压页，未应用所选目录；请回到解压页重新选择', 'info');
      } else if (picked.stale && picked.reason === 'modal') {
        toast('另有弹窗打开，未应用所选目录；请关闭弹窗后重新选择', 'info');
      }
      return;
    }
    if (!commitDestPick(picked)) return;
    bumpExtractEdit();
    renderExtract();
  });
  $('#x-over').addEventListener('change', (e) => { state.x.overwrite = e.target.value; bumpExtractEdit(); renderExtract(); });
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
  // 清理动作先说清范围（§5.3）：统一入口见 clear* 流程。
  // 队列按钮与空白队列菜单共用同一份范围快照、确认、条件校验与结果反馈。
  const qClear = $('#q-clear');
  qClear.addEventListener('click', async () => {
    if (state.clearBusy) return;
    const scope = clearScopeFromState();
    const info = clearScopeInfo(scope);
    if (!info.clearable) {
      disarmClearButton();
      refreshClearButton();
      return;                      // 无可清项不发清理请求
    }
    if (clearArm) {
      if (clearScopeKey(scope) !== clearArm.key) {
        armClearButton(scope);     // 范围已变化：重新确认最新范围，不提交
        return;
      }
      const armedScope = clearArm.scope;
      disarmClearButton();
      await executeClear(armedScope);
      return;
    }
    armClearButton(scope);
  });
  const qEmptyGo = $('#q-empty-go');
  if (qEmptyGo) qEmptyGo.addEventListener('click', () => setView('compress'));
  const qEmptyPick = $('#q-empty-pick');
  if (qEmptyPick) qEmptyPick.addEventListener('click', () => { setView('extract'); $('#x-pick').click(); });

  // keyboard
  document.addEventListener('keydown', (e) => {
    const mod = e.metaKey || e.ctrlKey;
    if (!mod) return;
    // 任何模态弹窗（askChoice/设置/更新/批量等 .sheet-back）未决时，应用级快捷键
    // 不得穿透到后台页面；弹窗自身 Tab/Escape/按钮激活/文本编辑与焦点恢复保持原样。
    if ($('.sheet-back, #review-dialog[open]') || $('.batch-sheet')) {
      if (['1', '2', '3', 'o', ',', 'f', 'Enter'].includes(e.key)) e.preventDefault();
      return;
    }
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
  const pageToken = currentExtractPageToken();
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
      showPasswordError('密码不正确，或该文件已损坏', pageToken);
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
    renderExtract();
    // UI feedback/focus belongs to the extract page instance that started the
    // verification and only when no other modal is on top.
    if (canUseExtractPage(pageToken)) {
      toast('密码正确', 'ok');
      $('#x-start').focus();
    }
  } catch (err) {
    if (x.archiveSeq !== archiveSeq || x.path !== path || x.pw !== password || x.passwordRevision !== revision) return;
    showPasswordError(err.message || '密码不正确，或该文件已损坏', pageToken);
  } finally {
    if (x.archiveSeq === archiveSeq) {
      btn.disabled = false;
      btn.textContent = '验证';
    }
  }
}

/* ---------------------------------------------------------------------- init */
// T05：主进程要等这份"页面真的可用"的报告才清理旧版本。检查项与
// server.confirm_app_update 的判定一致：JS bridge、关键 DOM、/api/meta、
// 引擎版本自检。headless 进程没有页面，永远不会发这个请求，旧包会保留。
function showCopyNotice(copy) {
  if (!copy || !['empty', 'snapshot-only', 'restored'].includes(copy.mode) || !/^[a-f0-9]{64}$/.test(copy.receiptId)
      || ![copy.initialRows, copy.skippedSettings, copy.unreadEntries].every(n => Number.isSafeInteger(n) && n >= 0)) return;
  const note = document.createElement('details');
  note.id = 'legacy-copy';
  note.dataset.receipt = copy.receiptId;
  const summary = document.createElement('summary');
  summary.textContent = '旧版数据只复制一次，两版不会同步';
  const detail = document.createElement('p');
  detail.textContent = `首次复制时读入 ${copy.initialRows} 条历史，跳过 ${copy.skippedSettings} 项设置，另有 ${copy.unreadEntries} 个条目未读取。`
    + `复制期间及之后的更改可能只保留在旧版。需要核对时，请先退出本应用，再查看旧版原件。快照编号：${copy.receiptId.slice(0, 12)}`;
  if (copy.mode === 'empty') {
    if (copy.initialRows || copy.skippedSettings || copy.unreadEntries) return;
    summary.textContent = '此资料从空白开始，未导入旧版数据';
    detail.textContent = `独立保存，不与旧版同步。资料编号：${copy.receiptId.slice(0, 12)}`;
  }
  if (copy.mode === 'restored') {
    if (typeof copy.origin !== 'string' || !/^[a-f0-9]{64}$/.test(copy.origin)) return;
    note.open = true;
    note.style.cssText = 'padding:12px;border:1px solid currentColor;border-radius:10px;line-height:1.6';
    summary.style.cssText = 'font-weight:600;cursor:pointer';
    summary.textContent = '已从备份恢复，旧任务不会自动执行';
    detail.textContent = `恢复时有 ${copy.initialRows} 条历史，可能不含备份后的更改。请核对下方摘要与另存的摘要。若不一致，请退出并保留原资料、备份和当前站点。`;
    const digest = document.createElement('code');
    digest.style.cssText = 'display:block;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text;margin:6px 0';
    digest.textContent = `来源备份 SHA-256：${copy.origin}`;
    detail.append(digest, '待交付不等于已交付。请逐项核对文件，不确定时保留记录。旧任务需重新选择输入、范围和目标后另建。');
  }
  note.append(summary, detail);
  $('#view-queue').prepend(note);
}

function notifyUiReady() {
  const meta = state.meta || {};
  const checks = {
    bridge: NATIVE,
    dom: !!document.querySelector('#engine-card')
         && !!document.querySelector('#c-format')
         && !document.querySelector('[id$="-remember"], #c-pw-copy, #c-pick-dir, #rail-credit')
         && document.querySelector('#x-folder')?.disabled === true
         && !!meta.sessionOutput && defaultDestForItems([{}]) === meta.sessionOutput
         && !!document.querySelector('#btn-settings'),
    meta: !!meta.ok,
    engine: !!(meta.engine && meta.engine.engineVersion),
  };
  const note = document.querySelector('#view-queue > #legacy-copy');
  if (note?.querySelector('summary')?.textContent && note.querySelector('p')?.textContent) {
    checks.copyNotice = note.dataset.receipt;
  }
  if (!TOKEN) return;
  // 不是关键路径：失败时主进程按超时策略保留旧包并给出恢复标记。
  api('/ui-ready', checks).catch(() => {});
}

async function addImported(paths, ticket) {
  if (state.view === 'compress' && !$('.sheet-back, #review-dialog[open]')) {
    const result = await addToCompress(paths, { ticket });
    if (result.added === paths.length) return toast(`已添加 ${paths.length} 项，原件未改动`, 'info');
  }
  toast('已导入副本。可从“选择文件”或“打开压缩包”中选择。', 'info');
}

let exportingLocal = false;
async function followExport(exportId) {
  const back = document.createElement('div');
  back.className = 'sheet-back';
  back.innerHTML = `<div class="sheet sheet-ask" role="dialog" aria-modal="true" aria-label="导出结果">
    <div class="ask-body"><h2>正在导出</h2><p role="status" style="overflow-wrap:anywhere">正在准备…</p></div>
    <div class="sheet-foot"><button class="btn">取消导出</button></div></div>`;
  document.body.append(back);
  const restore = modalize(back), status = back.querySelector('p'), cancel = back.querySelector('button');
  cancel.onclick = async () => {
    cancel.disabled = true;
    cancel.textContent = '正在取消…';
    await native('cancelExport', {exportId}, 5000);
  };
  try {
    for (;;) {
      const r = await native('exportStatus', {exportId}, 15000);
      if (!r?.ok) throw new Error(r?.error || '未取得导出状态，请核对目标目录，勿重复提交。');
      if (r.result) return r.result;
      status.textContent = `${r.percent}% · ${fmtSize(r.doneBytes)} / ${fmtSize(r.totalBytes)} · ${r.currentName || ''}`;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  } finally { restore(); back.remove(); reportDragRegion(); }
}

async function openExport() {
  if (exportingLocal || importingLocal || choosingFixture || $('.sheet-back, #review-dialog[open]')) return;
  exportingLocal = true;
  try {
    const info = await native('exportInfo');
    if (!info?.ok || !info.visible || info.unavailable) throw new Error(info?.error || info?.note || '暂不能导出');
    let id = info.activeExportId;
    if (!id) {
      const options = info.candidates;
      if (!options.length) return await askChoice({title:'暂无可导出的结果', multiline:true,
        body: info.excluded.slice(0, 8).map(x => `${x.title}：${x.reason}`).join('\n') || '请在本次启动中完成解压，或先在任务页接管压缩包。合并目录不支持整目录导出。',
        actions:[{kind:'primary', label:'知道了'}]});
      const picks = await fixtureChoice(options.map(x => `${x.name} · ${x.sizeText}`), 'export');
      if (!picks.length) return;
      if (picks.length > info.maxItems) throw new Error(`每次最多导出 ${info.maxItems} 项`);
      const start = await native('exportLocal', {jobIds:picks.map(i => options[i].id)}, 0);
      if (start?.cancelled) return toast('已取消选择', 'info');
      if (!start?.started || !start.exportId) throw new Error(start?.error || '未取得回执，请先核对目标目录。');
      id = start.exportId;
    }
    const result = await followExport(id);
    if (result.state !== 'done') throw new Error(result.error || result.message || '导出未完成，请核对目标目录。');
    const reveal = await askChoice({title:'导出完成', body:result.targetDir, multiline:true,
      actions:[{label:'关闭',kind:'ghost'},{label:'在访达中显示',kind:'primary',value:true}]});
    if (reveal && !(await native('reveal', {path:result.targetDir}))?.ok) toast('未能在访达中定位', 'err');
  } catch (err) { toast(err.message, 'err'); }
  finally { exportingLocal = false; }
}
window.ArcaLocalActions = Object.freeze({openExport, addImported, importLocal:kind => importLocalToFixtures(null, kind)});

async function importLocalToFixtures(e, kind = 'both') {
  if (e) {
    e.preventDefault();
    e.stopPropagation();
  }
  if (importingLocal || choosingFixture || exportingLocal) {
    toast('正在处理文件选择或本机导入，请稍候', 'info');
    return;
  }
  if (document.querySelector('.sheet-back, #review-dialog[open]')
      || (window.ArcaMenu && window.ArcaMenu.isOpen && window.ArcaMenu.isOpen())) {
    toast('请先关闭当前对话框或菜单，再导入本机文件', 'info');
    return;
  }
  const btn = $('#c-import-local');
  importingLocal = true;
  if (btn) btn.disabled = true;
  try {
    const ticket = captureCompressAddTicket();
    const r = await native('importLocal', {kind}, 0);
    if (r && r.ok && r.cancelled) {
      toast('已取消导入，未写入任何文件', 'info');
    } else if (r?.ok && Array.isArray(r.paths) && r.paths.length) {
      await addImported(r.paths, ticket);
    } else if (!r) {
      toast('本机导入未收到回执；未自动重试，请先核对工作区导入目录', 'err');
    } else {
      toast(r.error || '本机文件导入未成功，未覆盖任何文件', 'err');
    }
  } finally {
    importingLocal = false;
    if (btn) btn.disabled = false;
  }
}

function initLocalImport() {
  const btn = $('#c-import-local');
  if (!btn) return;
  btn.hidden = true;
  btn.classList.add('hidden');
  btn.addEventListener('click', (e) => { importLocalToFixtures(e); });
  btn.addEventListener('keydown', (e) => { e.stopPropagation(); });
  if (!NATIVE) return;
  native('localImportInfo', {}).then((info) => {
    const show = !!(info && info.ok && info.visible === true);
    const exportBtn = $('#export-local');
    exportBtn.hidden = !show;
    exportBtn.classList.toggle('hidden', !show);
    exportBtn.onclick = openExport;
    btn.hidden = !show;
    btn.classList.toggle('hidden', !show);
  }).catch(() => {
    btn.hidden = true;
    btn.classList.add('hidden');
  });
}

async function init() {
  try {
    const meta = await api('/meta');
    state.meta = meta;
    showCopyNotice(meta.legacyCopy);
    state.history = meta.history || [];
    const metaHasFullHistory = Array.isArray(meta.historyIds)
      && Number.isFinite(Number(meta.historyCount));
    state.historyIds = metaHasFullHistory
      ? meta.historyIds.map(String)
      : state.history.map((item) => String(item.id ?? ''));
    state.historyCount = Number.isFinite(Number(meta.historyCount))
      ? Number(meta.historyCount) : state.history.length;
    state.historyLoadedFull = metaHasFullHistory;
    // 初始范围保持未知（clearScope=null）：等首次 /jobs 快照或旧服务本地兼容回退，
    // 不把 /meta 的展示窗口当成已确认的清理范围。
    const interrupted = state.history.filter((item) => item.status === 'interrupted');
    if (interrupted.length) {
      // Fail-visible on boot: the journal recorded that a task did not finish,
      // and its partial output was left in place on purpose.
      setTimeout(() => toast(`上次退出时有 ${interrupted.length} 个任务中断，产物可能不完整（见任务页）`, 'info', 'i-alert'), 400);
    }
    state.settings = meta.settings || {};
    homeDir = meta.home || '';
    $('#engine-ver').textContent = `v${meta.engine.engineVersion} · 内置`;
  } catch (err) {
    toast('无法连接到本地服务：' + err.message, 'err');
  }

  applyTheme(state.settings.appearance || 'system');
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if ((state.settings.appearance || 'system') === 'system') applyTheme('system');
  });

  // restore defaults into the compress form
  const s = state.settings;
  state.c.format = s.format || '7z';
  state.c.serviceFormatApplied = false;
  state.c.level = normalizeLevel(s.level, LEVEL_FALLBACK);
  state.c.excludeMeta = s.excludeMeta !== false;
  state.c.encryptNames = s.encryptNames !== false;
  state.c.splitId = s.splitId || 'none';
  state.c.overwrite = s.overwrite || 'rename';
  state.x.overwrite = state.c.overwrite;
  captureCompressDefaults();

  wireEvents();
  initLocalImport();
  for (const type of ['dragenter','dragover','drop','contextmenu','copy','cut','paste']) {
    document.addEventListener(type, e => e.preventDefault(), true);
  }
  renderCompress();
  if (state.meta?.legacyCopy?.mode === 'restored' && !BOOT.argv?.length) {
    setView('queue', { instant: true });
  }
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

  pollJobs();

  renderEngineBadge();
  notifyUiReady();
}

document.addEventListener('DOMContentLoaded', init);
})();
