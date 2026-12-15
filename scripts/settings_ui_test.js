// node --test scripts/settings_ui_test.js
// Execute the actual settings and confirmation handlers, without booting Arca.
// Only the DOM surface used by those handlers and the in-memory API are faked.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync(
  require('node:path').join(__dirname, '../src/arca/web/app.js'), 'utf8');
const code = src.slice(src.indexOf('const FOCUSABLE ='), src.indexOf('/** First-launch stats notice:'))
  + src.slice(src.indexOf('async function patchSettings('), src.indexOf('/** Hand every archive type'));

function fixture() {
  const sheets = [], keys = new Set(), calls = [], notices = [];
  const state = { settings: { appUpdateRepo: '', checkAppUpdates: true }, x: { info: {} } };
  const document = {
    querySelector: (q) => q === '.sheet-back' ? sheets.at(-1) : null,
    querySelectorAll: () => sheets,
    addEventListener: (_, fn) => keys.add(fn),
    removeEventListener: (_, fn) => keys.delete(fn),
    body: { appendChild(el) { sheets.push(el); el.isConnected = true; } },
    createElement() {
      const controls = new Map(), attrs = new Map();
      return {
        setAttribute: (k, v) => attrs.set(k, v), getAttribute: k => attrs.get(k) ?? null,
        removeAttribute: k => attrs.delete(k),
        addEventListener(event, fn) { this[event] = fn; }, removeEventListener() {},
        querySelectorAll() { return []; },
        querySelector(q) {
          const id = q.startsWith('#') ? q.slice(1) : 'first';
          if (!controls.has(id)) {
            const attr = new Map();
            controls.set(id, {
              id, isConnected: true, dataset: {}, disabled: false,
              focus() { if (!this.disabled) document.activeElement = this; },
              getAttribute: k => attr.get(k), setAttribute: (k, v) => attr.set(k, v),
              click() { return this.onclick({ currentTarget: this }); },
            });
          }
          return controls.get(id);
        },
        remove() { sheets.splice(sheets.indexOf(this), 1); this.isConnected = false; },
      };
    },
  };
  const ctx = {
    document, state, sheets, keys, calls, notices,
    $: (q, root) => root.querySelector(q), icon: () => '', esc: String, LEVEL_NAMES: [],
    loadIntegration() {}, reportDragRegion() {}, buildSeg() {}, renderExtract() {},
    toast: msg => notices.push(msg),
    async api(path, body) {
      calls.push({ path, body });
      if (path === '/appupdate') return { update: { enabled: true, current: '1' } };
      assert.equal(path, '/settings');
      if (body?.patch) return { settings: { ...state.settings, ...body.patch } };
      return { savedPasswords: { count: body?.clearSavedPasswords ? 0 : 2 } };
    },
    escape() { for (const f of [...keys]) f({ key: 'Escape' }); },
    choose(i) { sheets.at(-1).click({ target: { closest: () => ({ dataset: { choice: i } }) } }); },
    get: id => sheets[0].querySelector('#set-' + id),
  };
  vm.runInNewContext(code, ctx);
  return ctx;
}

test('menu/shortcut open once; Escape allows reopen; failed read releases guard', async () => {
  const f = fixture();
  await Promise.all([f.openSettings(), f.openSettings()]);
  await f.openSettings();
  assert.equal(f.calls.length, 1);
  assert.equal(f.sheets.length, 1);
  f.escape();
  assert.equal(f.sheets.length, 0);
  f.loadIntegration = () => { throw Error('unavailable'); };
  await f.openSettings();
  assert.equal(f.notices.at(-1), 'unavailable');
  f.loadIntegration = () => {};
  await f.openSettings();
  assert.equal(f.sheets.length, 1);
});

test('source unavailable suspends checks without changing the saved preference', async () => {
  const f = fixture();
  await f.openSettings();
  const auto = f.get('app-autocheck'), check = f.get('app-check');
  assert.equal(auto.disabled, true);
  assert.equal(check.disabled, true);
  assert.equal(auto.getAttribute('aria-checked'), 'false');
  assert.match(f.get('app-version').textContent, /未配置/);
  await auto.click();
  assert.equal(f.calls.length, 1);
  for (const pref of [true, false]) {
    f.get('app-repo').value = 'owner/repo';
    await f.get('app-save').click();
    assert.equal(check.disabled, false);
    assert.equal(auto.disabled, false);
    assert.equal(auto.getAttribute('aria-checked'), String(pref));
    if (pref) await auto.click();
    f.get('app-repo').value = '  ';
    await f.get('app-save').click();
    assert.equal(check.disabled, true);
    assert.equal(auto.disabled, true);
    assert.equal(f.state.settings.checkAppUpdates, false);
  }
});

test('late result from old source cannot re-enable update controls', async () => {
  const f = fixture(), api = f.api;
  let release;
  f.state.settings.appUpdateRepo = 'old/repo';
  f.api = (p,b) => p === '/appupdate' ? new Promise(r => { release = r; }) : api(p,b);
  await f.openSettings();
  f.get('app-repo').value = '';
  await f.get('app-save').click();
  release({ update: { enabled: true, available: true } });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.get('app-autocheck').disabled, true);
  assert.equal(f.get('app-check').disabled, true);
});

test('clear: default cancel, Escape and backdrop preserve focus; only confirm writes once', async () => {
  const f = fixture();
  await f.openSettings();
  const clear = f.get('clear-passwords');
  for (const cancel of [() => f.choose(0), f.escape, () => f.sheets[1].click({ target: f.sheets[1] })]) {
    const p = clear.click();
    assert.match(f.sheets[1].innerHTML, /data-choice="0">取消/);
    cancel(); await p;
    assert.equal(f.sheets.length, 1);
    assert.equal(f.keys.size, 1);
    assert.equal(f.document.activeElement, clear);
    assert.equal(f.calls.length, 1);
  }
  const p = clear.click(); f.choose(1); await p;
  assert.equal(f.calls.filter(c => c.body?.clearSavedPasswords).length, 1);
  assert.equal(clear.disabled, true);
  assert.equal(f.document.activeElement, f.get('password-auth'));
  assert.match(f.sheets[0].innerHTML, /id="set-saved-count">加密包密码/);
  assert.equal(f.get('saved-count').textContent, undefined);
  assert.match(f.get('saved-summary').textContent, /0 个/);
});

test('partial failure refreshes count and allows retry without success toast', async () => {
  const f = fixture();
  await f.openSettings();
  f.api = async (_, body) => {
    if (body?.clearSavedPasswords) throw Error('partial');
    return { savedPasswords: { count: 1 } };
  };
  const p = f.get('clear-passwords').click(); f.choose(1); await p;
  assert.deepEqual(f.notices, ['partial']);
  assert.equal(f.get('clear-passwords').disabled, false);
  assert.match(f.get('saved-summary').textContent, /1 个/);
});
