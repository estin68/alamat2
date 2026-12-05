import test from 'node:test';
import assert from 'node:assert/strict';
import { watchSurveyRead } from '../src/surveyRefresh.js';

test('a transient survey read retries, settled data rests until the tab returns, and cleanup cancels refreshes', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  for (const key of ['window', 'document']) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value: new EventTarget(), configurable: true });
    t.after(() => original ? Object.defineProperty(globalThis, key, original) : Reflect.deleteProperty(globalThis, key));
  }
  const errors = [];
  let calls = 0, lastSignal;
  const stop = watchSurveyRead(async signal => {
    lastSignal = signal;
    calls++;
    if (calls === 1) throw Error('offline');
    if (calls === 2) return 470;
  }, err => errors.push(err.message));
  await Promise.resolve();
  assert.deepEqual(errors, ['offline']);
  t.mock.timers.tick(1000);
  await Promise.resolve();
  t.mock.timers.tick(470);
  await Promise.resolve();
  assert.equal(calls, 3);
  t.mock.timers.tick(60000);
  assert.equal(calls, 3);
  document.hidden = true;
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(calls, 3);
  document.hidden = false;
  document.dispatchEvent(new Event('visibilitychange'));
  window.dispatchEvent(new Event('focus'));
  assert.equal(calls, 4);
  await Promise.resolve();
  window.dispatchEvent(new Event('online'));
  assert.equal(calls, 5);
  stop();
  assert.equal(lastSignal.aborted, true);
  window.dispatchEvent(new Event('focus'));
  assert.equal(calls, 5);
});
