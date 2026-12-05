import assert from 'node:assert/strict';
import { test } from 'node:test';

test('language selection preserves the slide or claim fragment and remembers explicit choices', async (t) => {
  const storage = new Map();
  const page = new EventTarget();
  page.location = new URL('https://alamat.example/delivery?order=demo#pass');
  page.localStorage = {
    getItem: key => storage.get(key),
    setItem: (key, value) => storage.set(key, value),
  };
  page.history = { replaceState: (_state, _title, url) => { page.location = url; } };
  globalThis.window = page;
  globalThis.document = { documentElement: {} };
  t.after(() => { delete globalThis.window; delete globalThis.document; });

  const first = await import('../server/app-language.js?first');
  assert.equal(first.getLanguage(), 'en');
  let changes = 0;
  page.addEventListener('alamat:languagechange', () => { changes++; });
  first.selectLanguage('zh-Hans');
  assert.equal(changes, 1);
  assert.equal(document.documentElement.lang, 'zh-Hans');
  assert.equal(page.location.hash, '#pass');
  assert.equal(page.location.searchParams.get('order'), 'demo');
  assert.equal(page.location.searchParams.get('lang'), 'zh-Hans');

  page.location = new URL('https://alamat.example/');
  const returning = await import('../server/app-language.js?returning');
  assert.equal(returning.getLanguage(), 'zh-Hans');
  page.location.search = '?lang=en';
  const shared = await import('../server/app-language.js?shared');
  assert.equal(shared.getLanguage(), 'en');
  assert.equal(shared.ui('选择语言', 'Choose language'), 'Choose language');
});
