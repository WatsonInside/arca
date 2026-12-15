// node scripts/drop_preview_test.mjs
// Re-runs the Phase 2 drop dispatch matrix (24 combinations) plus the Phase 2.1
// preview wording, count-only fallback and 800 ms native/DOM de-dup window.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync(new URL('../src/arca/web/app.js', import.meta.url), 'utf8');
const archLine = src.match(/const ARCHIVE_RE = .+;/);
assert.ok(archLine, 'ARCHIVE_RE not found');
const start = src.indexOf('let dragDepth = 0;');
const end = src.indexOf('/* ------------------------------------------------------------------- actions */');
assert.ok(start >= 0 && end > start, 'drag section not found');
const dragCode = src.slice(start, end);
const inboxCode = src.slice(src.indexOf('async function handleInbox(item)'), src.indexOf('window.arcaInbox = pollInbox;'));

const flush = () => new Promise((resolve) => setImmediate(resolve));

function fixture(initialView, native = null) {
  const state = { view: initialView || 'compress', x: {}, c: { items: [], busy: false } };
  const title = { textContent: '' };
  const count = { textContent: '' };
  const classes = new Set();
  const overlay = {
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    querySelector: (sel) => (sel === 'b' ? title : null),
    __title: title,
    __count: count,
    __classes: classes,
  };
  const listeners = {};
  const win = { addEventListener: (type, fn) => { listeners[type] = fn; } };
  const calls = { setView: [], loadArchive: [], addToCompress: [], toast: [], ask: [], requests: [], errors: [] };
  const clock = { now: 1000 };
  const ctx = {
    window: win,
    document: {},
    state,
    $: (sel) => (sel === '#drag-overlay' ? overlay : sel === '#drag-count' ? overlay.__count : null),
    NATIVE: !!native, native,
    baseName: (p) => (p || '').replace(/\/+$/, '').split('/').pop() || p,
    Date: { now: () => clock.now },
    setView: (view) => { calls.setView.push(view); state.view = view; },
    loadArchive: (p) => { calls.loadArchive.push(p); return Promise.resolve(); },
    addToCompress: (paths) => { calls.addToCompress.push([...paths]); return Promise.resolve(); },
    toast: (message, kind) => { calls.toast.push([message, kind]); },
    dirName: (p) => p.slice(0, p.lastIndexOf('/')),
    askBatch: async (paths, ignored) => { calls.ask.push([[...paths], ignored]); return null; },
    api: async (path, body) => { calls.requests.push([path, {...body}]); },
    jobSubmitted(message) { calls.toast.push([message, 'ok']); },
    midEllipsis: (text) => text,
    askChoice: async (data) => { calls.errors.push(data); },
  };
  vm.runInNewContext(`${archLine[0]}\n${dragCode}\n${inboxCode}\n;wireDragDrop();`, ctx);
  return { state, overlay, listeners, win, calls, clock, title, count, ctx };
}

function domDrop(f, paths) {
  assert.equal(typeof f.listeners.drop, 'function', 'drop listener missing');
  f.listeners.drop({
    preventDefault() {},
    dataTransfer: {
      types: ['Files'],
      items: paths.map(() => ({})),
      getData: (type) => (type === 'text/uri-list'
        ? paths.map((p) => 'file://' + encodeURI(p)).join('\r\n') : ''),
    },
  });
}

const results = [];
async function test(name, fn) {
  try { await fn(); results.push([name, true]); }
  catch (err) { results.push([name, false, err]); }
}

await test('dispatch-24-combinations', async () => {
  const views = ['compress', 'extract', 'queue'];
  const pathSets = [
    ['/tmp/a.zip'],
    ['/tmp/a.zip', '/tmp/b.7z'],
    ['/tmp/c.txt'],
    ['/tmp/c.txt', '/tmp/a.zip'],
  ];
  let total = 0;
  for (const view of views) {
    for (const paths of pathSets) {
      for (const order of ['native-first', 'dom-first']) {
        const f = fixture(view);
        f.win.__arcaDragEnter(paths.length, paths);
        const runNative = async () => { f.win.__arcaDrop(paths); await flush(); };
        const runDom = async () => { domDrop(f, paths); await flush(); };
        if (order === 'native-first') { await runNative(); await runDom(); }
        else { await runDom(); await runNative(); }
        if (view === 'extract') {
          const expected = paths.find((p) => /\.(zip|7z|rar|tar|gz|tgz|bz2|xz|zst)(\.\d{3}|\.part\d+\.rar|\.r\d{2}|\.z\d{2})?$/i.test(p)) || paths[0];
          const batch = paths.length === 2 && paths[1].endsWith('.7z');
          assert.deepEqual(f.calls.ask, batch ? [[paths, 0]] : []);
          assert.deepEqual(f.calls.requests, []);
          assert.deepEqual(f.calls.loadArchive, batch ? [] : [expected], `${view} ${order} ${paths}`);
          assert.deepEqual(f.calls.addToCompress, []);
          assert.deepEqual(f.calls.setView, []);
          assert.equal(f.state.view, 'extract');
        } else if (view === 'compress') {
          assert.deepEqual(f.calls.addToCompress, [paths], `${view} ${order} ${paths}`);
          assert.deepEqual(f.calls.loadArchive, []);
          assert.deepEqual(f.calls.setView, []);
          assert.equal(f.state.view, 'compress');
        } else {
          assert.deepEqual(f.calls.setView, ['compress'], `${view} ${order} ${paths}`);
          assert.deepEqual(f.calls.addToCompress, [paths], `${view} ${order} ${paths}`);
          assert.deepEqual(f.calls.loadArchive, []);
          assert.equal(f.state.view, 'compress');
        }
        total += 1;
      }
    }
  }
  assert.equal(total, 24);
  console.log(`dispatch matrix: ${total}/24 combinations`);
});

await test('preview-extract-archive', async () => {
  const f = fixture('extract');
  f.win.__arcaDragEnter(2, ['/tmp/photo.jpg', '/tmp/report.tar.gz']);
  assert.ok(f.overlay.__classes.has('on'));
  assert.equal(f.title.textContent, '松手打开压缩包');
  assert.match(f.count.textContent, /仅打开一项/);
  assert.match(f.count.textContent, /report\.tar\.gz/);
  assert.doesNotMatch(f.count.textContent, /photo\.jpg/);
});

await test('preview-extract-non-archive', async () => {
  const f = fixture('extract');
  f.win.__arcaDragEnter(1, ['/tmp/note.txt']);
  assert.equal(f.title.textContent, '松手打开文件');
  assert.notEqual(f.title.textContent, '松手打开压缩包');
  assert.match(f.count.textContent, /note\.txt/);
  assert.match(f.count.textContent, /未识别出压缩包/);
});

await test('preview-extract-count-only', async () => {
  for (const call of [
    (f) => f.win.__arcaDragEnter(3),
    (f) => f.win.__arcaDragEnter(3, []),
  ]) {
    const f = fixture('extract');
    call(f);
    assert.ok(f.overlay.__classes.has('on'));
    assert.equal(f.title.textContent, '松手打开所选项目');
    assert.doesNotMatch(f.title.textContent, /压缩包/);
    assert.doesNotMatch(f.count.textContent, /将打开/);
    assert.match(f.count.textContent, /多个压缩包将先确认再解压/);
  }
});

await test('preview-compress-and-queue', async () => {
  const f = fixture('compress');
  f.win.__arcaDragEnter(2, ['/x/a.zip', '/x/b.zip']);
  assert.equal(f.title.textContent, '松手加入压缩列表');
  assert.equal(f.count.textContent, '2 项将加入压缩列表');
  const q = fixture('queue');
  q.win.__arcaDragEnter(0);
  assert.equal(q.title.textContent, '松手加入压缩列表');
  assert.equal(q.count.textContent, '文件和文件夹将加入压缩列表');
});

await test('preview-multiple-archives-confirm', async () => {
  const f = fixture('extract');
  f.win.__arcaDragEnter(3, ['/x/one.txt', '/x/first.zip', '/x/second.7z']);
  assert.equal(f.title.textContent, '松手确认批量解压');
  assert.match(f.count.textContent, /识别出 2 个压缩包，确认后才会开始/);
});

await test('batch-finder-cancel-and-single', async () => {
  const f = fixture('extract');
  const paths = ['/x/a.7z.001', '/x/a.7z.002', '/x/b.zip', '/x/b.zip', '/x/note.txt'];
  await f.ctx.handleInbox({ action: 'extract', paths });
  assert.deepEqual(f.calls.ask, [[['/x/a.7z.001', '/x/b.zip'], 3]]);
  assert.deepEqual(f.calls.requests, []);
  await f.ctx.handleInbox({ action: 'extract', paths: ['/x/a.part2.rar', '/x/a.part1.rar'] });
  assert.deepEqual(f.calls.loadArchive, ['/x/a.part1.rar']);
});

await test('batch-confirm-before-submission-and-no-overlap', async () => {
  const f = fixture('extract');
  const paths = ['/x/a.zip', '/y/b.7z'];
  let approve;
  f.ctx.askBatch = () => new Promise(resolve => { approve = resolve; });
  f.win.__arcaDrop(paths);
  await f.ctx.handleInbox({ action: 'extract', paths: ['/z/c.zip', '/x/a.zip'] });
  assert.deepEqual(f.calls.requests, []);
  approve({dest: '', autoFolder: true, overwrite: 'rename'});
  await flush();
  assert.deepEqual(f.calls.requests, paths.map(path => ['/extract', {
    path, destDir: path.slice(0, 2), autoFolder: true, overwrite: 'rename', onExists: 'rename',
  }]));
});

await test('batch-finder-shared-destination-partial-error', async () => {
  const f = fixture('extract');
  const paths = ['/x/a.zip', '/y/b.7z'];
  f.ctx.askBatch = async () => ({ dest: '/out', autoFolder: false, overwrite: 'skip' });
  const send = f.ctx.api;
  f.ctx.api = async (...args) => {
    await send(...args);
    if (args[1].path === paths[0]) throw new Error('无法读取');
  };
  await f.ctx.handleInbox({ action: 'extract', paths });
  assert.deepEqual(f.calls.requests, paths.map(path => ['/extract', {path, destDir: '/out', autoFolder: false, overwrite: 'skip'}]));
  assert.match(f.calls.errors[0].title, /已提交 1 项，1 项未提交/);
  assert.deepEqual(f.calls.setView, []);
  assert.equal(f.calls.toast.at(-1)[0], '已提交 1 个解压任务');
  assert.match(f.calls.errors[0].body, /a.zip：无法读取/);
});

await test('preview-count-only-then-drop', async () => {
  const f = fixture('extract');
  f.win.__arcaDragEnter(2);
  await flush();
  f.win.__arcaDrop(['/tmp/note.txt', '/tmp/a.zip']);
  await flush();
  assert.deepEqual(f.calls.loadArchive, ['/tmp/a.zip']);
});

await test('preview-dom-fallback-count', async () => {
  const f = fixture('extract');
  f.listeners.dragenter({
    preventDefault() {},
    dataTransfer: { types: ['Files'], items: [{}, {}] },
  });
  await flush();
  assert.equal(f.title.textContent, '松手打开所选项目');
  assert.ok(f.overlay.__classes.has('on'));
  domDrop(f, ['/x/a.zip']);
  await flush();
  assert.deepEqual(f.calls.loadArchive, ['/x/a.zip']);
  assert.ok(!f.overlay.__classes.has('on'));
});

await test('drag-leave-hides-overlay', async () => {
  const f = fixture('extract');
  f.win.__arcaDragEnter(1, ['/x/a.zip']);
  assert.ok(f.overlay.__classes.has('on'));
  f.win.__arcaDragLeave();
  assert.ok(!f.overlay.__classes.has('on'));
  f.win.__arcaDrop(['/x/a.zip']);
  await flush();
  assert.deepEqual(f.calls.loadArchive, ['/x/a.zip']);

  // A late dragPaths reply must neither replace a new preview nor prime
  // the fallback drop cache with the previous gesture's paths.
  const pending = [];
  const g = fixture('extract', () => new Promise(resolve => pending.push(resolve)));
  const event = { preventDefault() {}, dataTransfer: { types: ['Files'], items: [{}], getData: () => '' } };
  g.listeners.dragenter(event);
  g.win.__arcaDragLeave();
  g.win.__arcaDragEnter(1, ['/x/b.txt']);
  pending.shift()({ paths: ['/x/a.zip'] });
  await flush();
  assert.match(g.count.textContent, /b\.txt/);
  const drop = g.listeners.drop(event);
  assert.equal(pending.length, 1);
  g.win.__arcaDrop(['/x/b.txt']);
  g.win.__arcaDragEnter(1, ['/x/c.txt']);
  pending.shift()({ paths: ['/x/b.txt'] });
  await drop;
  assert.deepEqual(g.calls.loadArchive, ['/x/b.txt']);
  assert.ok(g.overlay.__classes.has('on'));
  assert.match(g.count.textContent, /c\.txt/);
});

await test('dedup-window-800ms', async () => {
  const f = fixture('extract');
  f.clock.now = 1000;
  f.win.__arcaDrop(['/tmp/a.zip']);
  await flush();
  assert.equal(f.calls.loadArchive.length, 1);
  f.clock.now = 1200;
  f.win.__arcaDrop(['/tmp/a.zip']);
  await flush();
  assert.equal(f.calls.loadArchive.length, 1, 'same drop inside 800 ms must be ignored');
  f.clock.now = 1801;
  f.win.__arcaDrop(['/tmp/a.zip']);
  await flush();
  assert.equal(f.calls.loadArchive.length, 2, 'drop after 800 ms must run again');
  f.clock.now = 1900;
  f.win.__arcaDrop(['/tmp/b.zip']);
  await flush();
  assert.deepEqual(f.calls.loadArchive, ['/tmp/a.zip', '/tmp/a.zip', '/tmp/b.zip']);
});

await test('dom-drop-without-paths-toasts', async () => {
  const f = fixture('extract');
  f.listeners.drop({
    preventDefault() {},
    dataTransfer: { types: ['Files'], items: [], getData: () => '' },
  });
  await flush();
  assert.deepEqual(f.calls.loadArchive, []);
  assert.deepEqual(f.calls.toast, [['拖入的文件无法读取，请改用「选择文件」按钮', 'err']]);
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
