// node scripts/extract_feedback_ui_test.mjs
// Executes the real job-error renderer, re-reads recovery dialog builder and the
// real askChoice modal against a tiny fake DOM.  No browser/AppKit required.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../src/arca/web/app.js', import.meta.url), 'utf8');
function between(start, end) {
  const i = src.indexOf(start);
  assert.ok(i >= 0, `missing marker: ${start}`);
  const j = src.indexOf(end, i + start.length);
  assert.ok(j >= 0, `missing end marker: ${end}`);
  return src.slice(i, j);
}

const helpers = between('const esc =', '/* -------------------------------------------------------------------- boot */');
const jobSubCode = between('function jobSub(job) {', '/* The queue re-renders on every poll');
const modalCode = between('const FOCUSABLE =', '/* ------------------------------------------------------------------ settings */');
const askRecoveryCode = between('function askExists(data, current) {', 'function testArchive()');

function jobFixture() {
  const ctx = { console };
  vm.runInNewContext(`${helpers}\n${jobSubCode}\n;globalThis.__jobSub = jobSub;`, ctx);
  return ctx.__jobSub;
}

const jobSub = jobFixture();

function mainText(html) {
  const i = html.indexOf('<details');
  return i < 0 ? html : html.slice(0, i);
}
function detailText(html) {
  const i = html.indexOf('<details');
  return i < 0 ? '' : html.slice(i);
}

/** Fake DOM surface used by modalize/topSheet/askChoice (mirrors
 * settings_ui_test.js so the real modal code runs unchanged). */
function modalFixture({ stubAskChoice = null } = {}) {
  const sheets = [];
  const keys = new Set();
  const calls = { pick: [], startExtract: [], renderExtract: [], focus: [] };
  let active = null;
  const opener = { id: 'opener', isConnected: true, focus() { active = this; } };
  active = opener;
  const shell = { inert: false, focus() { active = this; } };
  const start = { id: 'x-start', focus() { calls.focus.push(this.id); active = this; } };
  const destEl = { id: 'x-dest', focus() { calls.focus.push('x-dest'); active = this; } };
  const state = { x: { dest: '', path: '/tmp/a.zip' } };
  const document = {
    get activeElement() { return active; },
    set activeElement(v) { active = v; },
    querySelector(q) {
      if (q === '.sheet-back') return sheets.at(-1) || null;
      if (q === '.shell') return shell;
      if (q === '#x-dest') return destEl;
      if (q === '#x-start') return start;
      return null;
    },
    querySelectorAll: () => sheets,
    addEventListener: (_, fn) => keys.add(fn),
    removeEventListener: (_, fn) => keys.delete(fn),
    body: { isConnected: true, focus() {}, appendChild(el) { sheets.push(el); el.isConnected = true; } },
    createElement() {
      const controls = new Map();
      return {
        innerHTML: '',
        isConnected: false,
        setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
        addEventListener(event, fn) { this[`on${event}`] = fn; },
        removeEventListener(event) { delete this[`on${event}`]; },
        querySelectorAll() { return []; },
        querySelector(q) {
          const id = q.startsWith('#') ? q.slice(1) : 'first';
          if (!controls.has(id)) {
            const attr = new Map();
            controls.set(id, {
              id, isConnected: true, dataset: {}, disabled: false,
              focus() { active = this; },
              getAttribute: k => attr.get(k), setAttribute: (k, v) => attr.set(k, v),
            });
          }
          return controls.get(id);
        },
        remove() {
          if ([...controls.values()].includes(active)) active = document.body;
          const i = sheets.indexOf(this);
          if (i >= 0) sheets.splice(i, 1);
          this.isConnected = false;
        },
      };
    },
  };
  const ctx = {
    document, state, sheets, keys, calls, opener, destEl,
    esc: (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
    baseName: (p) => (p || '').replace(/\/+$/, '').split('/').pop() || p,
    shortPath: (p) => p,
    dirName: (p) => (p || '').replace(/\/+$/, '').split('/').slice(0, -1).join('/'),
    $: (q) => document.querySelector(q),
    reportDragRegion() {},
    renderExtract() { calls.renderExtract.push(state.x.dest); },
    startExtract(choice) { calls.startExtract.push(choice); return Promise.resolve(); },
    async pick(kind, extra) { calls.pick.push([kind, extra]); return state.x.pickResult || []; },
  };
  vm.runInNewContext(`${modalCode}\n${askRecoveryCode}
    globalThis.__askRecovery = data => askRecovery(data, () => true);
    globalThis.__askChoice = askChoice;`, ctx);
  if (stubAskChoice) ctx.askChoice = stubAskChoice;
  return ctx;
}

function pressEscape(f) {
  for (const fn of [...f.keys]) fn({ key: 'Escape' });
}
function choose(f, index) {
  const back = f.sheets.at(-1);
  assert.ok(back && typeof back.onclick === 'function', 'sheet click handler missing');
  back.onclick({ target: { closest: () => ({ dataset: { choice: String(index) } }) } });
}
function flush() { return new Promise((resolve) => setImmediate(resolve)); }

const results = [];
async function test(name, fn) {
  try { await fn(); results.push([name, true]); }
  catch (err) { results.push([name, false, err]); }
}

await test('jobSub-structured-dest-changed', async () => {
  const html = jobSub({
    status: 'error', kind: 'extract',
    error: '目标目录已发生变化：原目标文件夹已不存在。',
    errorCode: 'dest_changed',
    errorRecovery: '请确认目标位置后重试；不会删除或覆盖你新放入的内容。',
    srcPath: '/home/u/a.zip', destPath: '/home/u/out/plain',
  });
  const main = mainText(html);
  assert.match(main, /目标目录已发生变化/);
  assert.match(main, /请确认目标位置后重试/);
  assert.ok(main.includes('目标位置已发生变化') === false);
  const detail = detailText(html);
  assert.match(detail, /来源：\/home\/u\/a\.zip/);
  assert.match(detail, /输出：\/home\/u\/out\/plain/);
  assert.match(detail, /<summary[^>]*aria-label="展开任务详情"/);
});

await test('jobSub-structured-conflict-layering', async () => {
  const raw = 'ERROR: Cannot delete output folder : errno=66 : Directory not empty : /home/u/out/item.txt';
  const html = jobSub({
    status: 'error', kind: 'extract',
    error: '无法解压「item.txt」：目标位置已有同名文件夹，但归档需要在这里写入普通文件。',
    errorCode: 'type_conflict',
    errorRecovery: '请更换解压位置、另建文件夹，或先手动处理同名文件夹。',
    errorDetail: raw,
    errorTarget: '/home/u/out/item.txt',
    srcPath: '/home/u/a.7z', destPath: '/home/u/out',
  });
  const main = mainText(html);
  assert.match(main, /无法解压「item\.txt」/);
  assert.ok(!main.includes('errno=66'), 'raw errno must not leak into the main line');
  assert.ok(!main.includes('ERROR:'), 'raw engine line must not leak into the main line');
  const detail = detailText(html);
  assert.match(detail, /技术详情：ERROR: Cannot delete output folder/);
  assert.match(detail, /目标：\/home\/u\/out\/item\.txt/);
  assert.match(detail, /来源：\/home\/u\/a\.7z/);
  assert.match(detail, /输出：\/home\/u\/out/);
});

await test('jobSub-legacy-recovery-fallback', async () => {
  const expectations = [
    ['磁盘空间不足', '释放空间', 'recovery'],
    ['权限不足', '可写', 'recovery'],
    ['外置卷已断开', '重新连接', 'recovery'],
    ['目标不存在', '确认来源与目标路径', 'recovery'],
    ['目标已变更', null, 'recovery'],
    ['操作失败', null, 'recovery'],
    ['File exists', null, 'recovery'],
  ];
  for (const [error, expected] of expectations) {
    const html = jobSub({ status: 'error', kind: 'extract', error, destPath: '/fixture/out' });
    assert.ok(html.includes('/fixture/out'), `${error}: details must carry the output path`);
    if (expected) assert.ok(html.includes(expected), `${error}: missing ${expected}`);
    else {
      for (const word of ['释放空间', '可写', '重新连接', '确认来源与目标路径']) {
        assert.ok(!html.includes(word), `${error}: unexpected recovery ${word}`);
      }
    }
  }
  const cancelled = jobSub({ status: 'cancelled', kind: 'extract' });
  assert.match(cancelled, /部分文件可能已写入，请检查目标目录/);
  const compressed = jobSub({ status: 'cancelled', kind: 'compress' });
  assert.equal(compressed, '已取消');
});

await test('jobSub-cancelled-partial-hint', async () => {
  const html = jobSub({ status: 'cancelled', kind: 'extract', mode: 'merge' });
  assert.equal(html, '已取消，部分文件可能已写入，请检查目标目录');
  assert.doesNotMatch(html, /已清理/);
});

await test('askRecovery-dest-type-actions', async () => {
  const offers = [];
  let next = null;
  const f = modalFixture({
    stubAskChoice(opts) { offers.push(opts); return Promise.resolve(next); },
  });
  const data = {
    code: 'dest_type',
    error: '无法创建解压目录。目标位置已有同名文件，请选择其他位置，或使用新的文件夹名称。',
    recovery: '请选择其他位置，或使用新的文件夹名称。',
    target: '/home/u/out/plain',
    dest: '/home/u/out/plain',
    suggestion: '/home/u/out/plain 2',
  };
  next = null;
  assert.equal(f.__askRecovery(data), true);
  await flush();
  assert.equal(offers.length, 1);
  const opts = offers[0];
  assert.equal(opts.title, '目标位置已有同名文件');
  assert.ok(opts.body.includes(data.error));
  assert.ok(opts.body.includes(data.recovery));
  assert.ok(opts.body.includes('目标位置：/home/u/out/plain'));
  assert.deepEqual(Array.from(opts.actions, (a) => a.label), ['取消', '更换位置', '另建名称']);
  assert.ok(!Array.from(opts.actions).some((a) => /合并/.test(a.label)), 'merge must not be offered');
  assert.equal(f.calls.startExtract.length, 0);

  next = 'rename';
  f.__askRecovery(data);
  await flush();
  assert.deepEqual([...f.calls.startExtract], ['rename']);

  next = 'change';
  f.state.x.pickResult = ['/home/u/other'];
  f.__askRecovery(data);
  await flush();
  assert.equal(f.calls.pick.length, 1);
  assert.equal(f.calls.pick[0][0], 'dest');
  assert.equal(f.state.x.dest, '/home/u/other');
  assert.deepEqual([...f.calls.renderExtract], ['/home/u/other']);
  assert.equal(f.calls.focus.at(-1), 'x-dest');
});

await test('askRecovery-other-codes-and-guards', async () => {
  const offers = [];
  const f = modalFixture({
    stubAskChoice(opts) { offers.push(opts); return Promise.resolve(null); },
  });
  // exists is handled by askExists; unknown codes fall back to the generic toast.
  assert.equal(f.__askRecovery({ code: 'exists', dest: '/x/y', suggestion: '/x/y 2' }), false);
  assert.equal(f.__askRecovery({ error: 'boom' }), false);
  assert.equal(offers.length, 0);

  f.__askRecovery({ code: 'permission', error: '没有写入权限：无法创建解压目录。',
    recovery: '请选择可写的目标目录。', target: '/ro/out' });
  f.__askRecovery({ code: 'read_only', error: '目标磁盘是只读的，无法创建解压目录。',
    recovery: '请更换到可写入的位置。', target: '/ro/out' });
  f.__askRecovery({ code: 'no_space', error: '磁盘空间不足：无法继续写入文件。',
    recovery: '请释放空间或更换到其他磁盘。', target: '/ro/out' });
  f.__askRecovery({ code: 'dest_changed', error: '目标目录已发生变化：原目标文件夹已不存在。',
    recovery: '请确认目标位置后重试；不会删除或覆盖你新放入的内容。', target: '/ro/out' });
  f.__askRecovery({ code: 'dest_type', error: '目标位置已有同名文件。',
    recovery: '请选择其他位置。', target: '/ro/out' });
  await flush();
  assert.deepEqual(Array.from(offers, (o) => o.title), [
    '目标位置不可写', '目标位置不可写', '磁盘空间不足',
    '目标位置已发生变化', '目标位置已有同名文件',
  ]);
  for (const o of offers) {
    assert.deepEqual(Array.from(o.actions, (a) => a.label), ['取消', '更换位置']);
    assert.ok(!Array.from(o.actions).some((a) => /合并|另建/.test(a.label)));
  }
});

await test('askChoice-escape-and-focus-return', async () => {
  const f = modalFixture();
  f.document.activeElement = f.opener;
  const chosen = f.__askChoice({
    title: '目标位置已有同名文件',
    body: '正文',
    actions: [{ label: '取消', kind: 'quiet', value: null },
      { label: '另建名称', kind: 'primary', value: 'rename' }],
  });
  assert.equal(f.sheets.length, 1);
  const back = f.sheets[0];
  assert.match(back.innerHTML, /role="dialog"/);
  assert.match(back.innerHTML, /aria-modal="true"/);
  assert.equal(f.document.activeElement.id, 'first');
  pressEscape(f);
  assert.equal(await chosen, null);
  assert.equal(f.sheets.length, 0);
  assert.equal(f.document.activeElement, f.opener);
  assert.equal(f.keys.size, 0);

  const chosen2 = f.__askChoice({
    title: 'T', body: 'B',
    actions: [{ label: '取消', kind: 'quiet', value: null },
      { label: '另建名称', kind: 'primary', value: 'rename' }],
  });
  choose(f, 1);
  assert.equal(await chosen2, 'rename');
  assert.equal(f.sheets.length, 0);
  assert.equal(f.document.activeElement, f.opener);
});

await test('askRecovery-modal-escape-and-rename', async () => {
  const f = modalFixture();
  f.document.activeElement = f.opener;
  const data = {
    code: 'dest_type',
    error: '无法创建解压目录。目标位置已有同名文件，请选择其他位置，或使用新的文件夹名称。',
    recovery: '请选择其他位置，或使用新的文件夹名称。',
    target: '/home/u/out/plain',
    suggestion: '/home/u/out/plain 2',
  };
  assert.equal(f.__askRecovery(data), true);
  assert.equal(f.sheets.length, 1);
  assert.match(f.sheets[0].innerHTML, /另建名称/);
  assert.ok(!f.sheets[0].innerHTML.includes('合并'));
  // Esc cancels: nothing is submitted, focus goes back to the opener.
  pressEscape(f);
  await flush();
  assert.equal(f.sheets.length, 0);
  assert.equal(f.document.activeElement, f.opener);
  assert.deepEqual([...f.calls.startExtract], []);

  f.document.activeElement = f.opener;
  f.__askRecovery(data);
  choose(f, 2); // 另建名称
  await flush();
  assert.deepEqual([...f.calls.startExtract], ['rename']);
  assert.equal(f.sheets.length, 0);
  assert.equal(f.document.activeElement, f.opener);

  // WKWebView may leave BODY active on pointer clicks. Preserve a real opener,
  // but when none exists, cancel should return to the current extract action.
  for (const open of ['askExists', 'askRecovery']) {
    for (const scenario of ['escape', 'cancel', 'stale', 'switched', 'disabled']) {
      const m = modalFixture();
      m.state.view = 'extract';
      m.document.activeElement = m.document.body;
      let current = true;
      m[open](data, () => current);
      if (scenario === 'stale') current = false;
      if (scenario === 'switched') m.state.view = 'queue';
      if (scenario === 'disabled') m.$('#x-start').disabled = true;
      if (scenario === 'cancel') choose(m, 0); else pressEscape(m);
      await flush();
      const expected = ['escape', 'cancel'].includes(scenario) ? m.$('#x-start') : m.document.body;
      assert.equal(m.document.activeElement, expected, `${open}: ${scenario}`);
      assert.deepEqual(m.calls.startExtract, []);
    }
  }
});

await test('extract-conflict-bound-to-request', async () => {
  const code = between('async function runArchiveAction(action)', 'function testArchive()');
  for (const phase of ['response', 'merge', 'rename', 'pick', 'settings', 'unchanged']) {
    const x = { path: '/a.zip', archiveSeq: 1, info: {}, dest: '/a', overwrite: 'skip' };
    const requests = [];
    let reject, choose, select;
    const ctx = {
      state: { x }, $: () => ({ setAttribute() {}, removeAttribute() {} }),
      selectionPayload: () => null, confirmPasswordForAction: async () => true,
      baseName: p => p, shortPath: p => p,
      api(url, body) { requests.push(body); return new Promise((_, no) => { reject = no; }); },
      askChoice: () => new Promise(resolve => { choose = resolve; }),
      pick: () => new Promise(resolve => { select = resolve; }),
    };
    vm.runInNewContext(code, ctx);
    const change = () => Object.assign(x, { path: '/b.zip', archiveSeq: 2, dest: '/b' });
    const p = ctx.startExtract();
    await flush();
    if (phase === 'response') change();
    reject({ data: { code: phase === 'merge' ? 'exists' : 'dest_type', dest: '/a/a', suggestion: '/a/a 2' } });
    await p;
    if (phase === 'response') assert.equal(choose, undefined);
    else {
      if (phase === 'merge' || phase === 'rename') change();
      if (phase === 'settings') x.overwrite = 'overwrite';
      choose(phase === 'pick' ? 'change' : phase === 'merge' ? 'merge' : 'rename');
      await flush();
      if (phase === 'pick') {
        change(); select(['/old']); await flush();
        assert.equal(x.dest, '/b');
      }
    }
    assert.equal(requests.length, phase === 'unchanged' ? 2 : 1, phase);
    if (phase === 'unchanged') assert.equal(requests[1].onExists, 'rename');
  }
});

await test('queue-error-announces-once', async () => {
  const job = { id: 'one', status: 'running', error: '权限不足' };
  const announcements = [];
  const ctx = {
    state: { view: 'queue', jobStatus: {} }, api: async () => ({ jobs: [job] }),
    toast: (...args) => announcements.push(args), native() {}, renderRecent() {}, renderQueue() {}, schedulePoll() {},
  };
  vm.runInNewContext(between('async function pollJobs()', 'async function refreshJobsNow()'), ctx);
  await ctx.pollJobs();
  job.status = 'error';
  await ctx.pollJobs();
  await ctx.pollJobs();
  assert.deepEqual(announcements, [['权限不足', 'err', null, 'one']]);
});

await test('submitted-task-stays-until-navigation', async () => {
  const job = { id: 'new', kind: 'extract', status: 'error', error: '读取失败' };
  const state = { view: 'extract', jobStatus: {} };
  const document = { activeElement: null };
  const nav = { focus() { document.activeElement = nav; } };
  let scrolled = false;
  const card = { focus() { document.activeElement = card; }, scrollIntoView() { scrolled = true; } };
  const messages = [];
  const ctx = {
    state, document, KIND_ICON: { extract: 'i-extract' }, QNODES: new Map(),
    api: async () => ({ jobs: [job] }), toast: (...args) => messages.push(args),
    $: s => s === '.sheet-back' ? null : nav, native() {}, renderRecent() {}, schedulePoll() {},
    setView(v) { state.view = v; ctx.QNODES.set(job.id, card); }, clearTimeout,
  };
  vm.runInNewContext(between('async function pollJobs()', '/* -------------------------------------------------------------------- views'), ctx);
  ctx.jobSubmitted('提交解压', job);
  await flush();
  assert.equal(state.view, 'extract');
  assert.equal(document.activeElement, null);
  assert.deepEqual(messages, [['提交解压', 'info', 'i-extract', 'new'], ['读取失败', 'err', null, 'new']]);
  await ctx.openSubmittedTask(job.id);
  assert.equal(state.view, 'queue');
  assert.equal(document.activeElement, card);
  assert.ok(scrolled);
});

await test('extract-test-and-par2-do-not-steal-view', async () => {
  const submissions = [];
  const ctx = {
    state: { x: { path: '/a.7z', info: {}, dest: '/out' }, view: 'extract' },
    $: () => ({ setAttribute() {}, removeAttribute() {} }),
    selectionPayload: () => null, confirmPasswordForAction: async () => true,
    baseName: p => p,
    api: async url => ({ dest: '/out', job: { id: url } }),
    jobSubmitted(message, job) { submissions.push(job.id); },
    setView(view) { ctx.state.view = view; },
  };
  vm.runInNewContext(between('async function runArchiveAction(action)', 'function par2Menu(path, count)'), ctx);
  await ctx.startExtract();
  await ctx.testArchive();
  await ctx.runPar2('/a.par2', 'verify');
  await ctx.runPar2('/a.par2', 'repair');
  assert.deepEqual(submissions, ['/extract', '/test', '/par2/verify', '/par2/repair']);
  assert.equal(ctx.state.view, 'extract');
});

await test('late-poll-does-not-regress-task-status', async () => {
  for (const late of ['/jobs', '/history']) {
    let resume;
    const state = { view: 'queue', jobStatus: { one: 'running' } };
    const messages = [];
    const ctx = {
      state, api: path => path === late ? new Promise(resolve => { resume = resolve; }) : { jobs: [] },
      toast: (...args) => messages.push(args), native() {}, renderRecent() {}, renderQueue() {}, schedulePoll() {},
    };
    vm.runInNewContext(between('async function pollJobs()', 'async function refreshJobsNow()'), ctx);
    const older = ctx.pollJobs();
    await flush();
    ctx.api = async () => ({ jobs: [{ id: 'one', status: 'error', error: '权限不足' }] });
    await ctx.pollJobs();
    resume({ jobs: [{ id: 'one', status: 'running' }], history: [{ id: 'old' }] });
    await older;
    assert.equal(state.jobs[0].status, 'error');
    assert.equal(state.history, undefined);
    await ctx.pollJobs();
    assert.equal(messages.length, 1);
  }
});

let failed = 0;
for (const [name, ok, err] of results) {
  if (ok) console.log(`PASS ${name}`);
  else {
    failed += 1;
    console.log(`FAIL ${name}`);
    console.error(err && err.stack ? err.stack : err);
  }
}
console.log(`${results.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
