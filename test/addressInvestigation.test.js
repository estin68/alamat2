import test from 'node:test';
import assert from 'node:assert/strict';
import { investigateAddress, pauseSurveyJob } from '../src/addressInvestigation.js';
import { beginBrowserSurvey, browserSurveySignal, finishBrowserSurvey, syncBrowserSurveys } from '../src/surveyBrowserWork.js';
import { dispatchSurveyGoogle, readStreetFrame, surveyTimeout } from '../src/addressApi.js';

test('pausing an area survey during startup cancels the eventual job', async (t) => {
  const requests = [];
  const startup = Promise.withResolvers();
  t.mock.method(globalThis, 'fetch', async (_url, { body, signal }) => {
    const request = JSON.parse(body);
    requests.push(request);
    if (request.operation === 'survey-area') {
      await startup.promise;
      assert.equal(signal.aborted, false);
      return Response.json({ status: 'running', jobId: 'pending-survey' });
    }
    if (request.operation === 'cancel') return Response.json({ status: 'cancelled' });
    return Response.json({ status: 'complete' });
  });
  const controller = new AbortController();
  const scan = investigateAddress({ operation: 'survey-area' }, controller.signal);
  controller.abort();
  startup.resolve();
  await assert.rejects(scan, { name: 'AbortError' });
  assert.deepEqual(requests, [
    { operation: 'survey-area', browserStreet: false },
    { operation: 'cancel', jobId: 'pending-survey' },
    { operation: 'poll', jobId: 'pending-survey' },
  ]);
});

test('browser surveys stop on an individual or service pause, including during preflight', async (t) => {
  const active = { held: false, jobs: [{ jobId: 'camera', state: 'running' }] };
  const held = { held: true, jobs: [] };
  let response = async () => Response.json(active);
  t.mock.method(globalThis, 'fetch', (...args) => response(...args));
  t.after(() => syncBrowserSurveys({ held: false, jobs: [] }));
  const signal = new AbortController().signal;
  const camera = await browserSurveySignal(signal, 'camera');
  const other = await browserSurveySignal(signal);
  syncBrowserSurveys({ held: false, jobs: [] });
  assert.equal(camera.aborted, true);
  assert.equal(other.aborted, false);
  const pending = Promise.withResolvers();
  response = () => pending.promise;
  const next = browserSurveySignal(signal);
  syncBrowserSurveys(held);
  syncBrowserSurveys(active);
  pending.resolve(Response.json(active));
  await assert.rejects(next, reason => reason === 'global_hold');
  assert.equal(other.aborted, true);
});

test('an explicit pause keeps the exact job for retry until the server confirms its checkpoint', async (t) => {
  const id = 'gs-area';
  const controller = new AbortController();
  const requests = [];
  let connected = false;
  t.mock.method(globalThis, 'fetch', async (_url, { body }) => {
    const request = JSON.parse(body);
    requests.push(request);
    if (request.operation === 'survey-area') {
      controller.abort('explicit-pause');
      return Response.json({ status: 'running', durable: true, jobId: id });
    }
    if (!connected) throw new TypeError('offline');
    return Response.json({ status: 'paused', jobId: id, reason: 'user_paused', result: { reports: [{ street: 'Jalan Test' }] } });
  });
  await assert.rejects(investigateAddress({ operation: 'survey-area' }, controller.signal),
    error => error.pauseJobId === id && /尚未确认/.test(error.message));
  connected = true;
  const result = await pauseSurveyJob(id);
  assert.equal(result.status, 'paused');
  assert.deepEqual(result.reports, [{ street: 'Jalan Test' }]);
  assert.deepEqual(requests.slice(1), [{ operation: 'pause', jobId: id }, { operation: 'pause', jobId: id }]);
});

test('a suspended tab cannot carry work across a pause and release it missed', async (t) => {
  const active = { held: false, version: 1, lastStop: 0, sampledAt: 1, jobs: [{ jobId: 'old', state: 'running' }] };
  t.mock.method(globalThis, 'fetch', async () => Response.json(active));
  const old = await browserSurveySignal(new AbortController().signal, 'old');
  const released = { held: false, version: 3, lastStop: 2, sampledAt: 3, jobs: [{ jobId: 'old', state: 'stopped' }] };
  syncBrowserSurveys(released);
  assert.equal(old.aborted, true);
  assert.equal(syncBrowserSurveys(active), false);
  await assert.rejects(browserSurveySignal(new AbortController().signal, 'old'));
});

test('fallback and derived zoom requests share one owner and stop before another provider send', async (t) => {
  let active = false;
  let stop = false;
  const calls = [];
  const sent = [];
  const encoded = Buffer.from('fixture').toString('base64');
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url === '/frame') {
      sent.push(url);
      return new Response(new Blob(['fixture'], { type: 'image/jpeg' }));
    }
    const payload = JSON.parse(options.body);
    calls.push(payload);
    if (payload.operation === 'survey-activity') return Response.json({ held: false, version: 3, lastStop: 2,
      jobs: active ? [{ jobId: 'fallback', state: 'running' }] : [] });
    if (payload.operation === 'browser-start') {
      assert.equal(payload.lastStop, 2);
      active = true;
      return Response.json({ status: 'running', jobId: 'fallback' });
    }
    if (payload.operation === 'browser-google') return Response.json({ status: stop ? 'paused' : 'reserved', reason: 'user_paused' });
    if (url.endsWith('/read-street-frame')) return Response.json({ status: 'read' });
    return Response.json({ status: 'complete' });
  });
  class Reader {
    readAsDataURL() { this.result = 'data:image/jpeg;base64,' + encoded; this.onload(); }
  }
  const previous = globalThis.FileReader;
  globalThis.FileReader = Reader;
  t.after(() => { if (previous) globalThis.FileReader = previous; else delete globalThis.FileReader; });
  const { signal, jobId } = await beginBrowserSurvey(new AbortController().signal, 'Jalan Test');
  const bounded = surveyTimeout(signal, 3000);
  assert.equal((await readStreetFrame('/frame', 'Jalan Test', bounded, { vision: true })).status, 'read');
  assert.equal(calls.find(item => item.vision).jobId, jobId);
  stop = true;
  await assert.rejects(dispatchSurveyGoogle(bounded, () => sent.push('retry')), reason => reason === 'user_paused');
  await finishBrowserSurvey(jobId, signal.aborted);
  assert.deepEqual(sent, ['/frame']);
  assert.deepEqual(calls.at(-1), { operation: 'browser-finish', jobId, stopped: true });
});
