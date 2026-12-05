import assert from 'node:assert/strict';
import test from 'node:test';
import { frontageBetweenHouses } from '../src/lineGeometry.js';
import { readMapSession } from '../src/mapSession.js';

globalThis.__ALEPH_DASHBOARD_ORIGIN__ = 'http://127.0.0.1:8100';
const { alephCommand, captureArea, stopCapture, watchPendingCapture, watchSavedCapture } = await import('../src/aleph.js');

test('an unreadable map session still restores the separately saved pending capture', (t) => {
  const pending = { requestId: '1a2b3333-abcd-1234-5678-a0b442372147', area: { type: 'rectangle', bounds: [101, 2, 102, 3] } };
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: key => key === 'alamat.pending-capture.v1' ? JSON.stringify(pending) : '{',
  } });
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, 'sessionStorage', descriptor);
    else delete globalThis.sessionStorage;
  });
  assert.deepEqual(readMapSession().pendingCapture, { ...pending, cancelPlan: false, captureId: null });
});

test('the capture plan and exported CLI request the missing satellite tiles at zoom 20', async (t) => {
  const area = { type: 'rectangle', bounds: [101.93, 2.76, 101.931, 2.761] };
  const plans = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, '/api/aleph/plan');
    plans.push(JSON.parse(options.body).options);
    return Response.json({ kind: 'plan', state: 'stopped' });
  });
  for (const sources of [['satellite'], ['streetview', 'satellite'], ['osm']]) {
    await captureArea(area, sources, 'sphere', () => {});
    assert.equal(plans.at(-1).satellite_zoom, sources.includes('satellite') ? 20 : undefined);
    assert.equal(alephCommand(area, sources, 'sphere').includes('--satellite-zoom 20'), sources.includes('satellite'));
  }
});

test('crops the frontage to the house row without cutting out bends', () => {
  const path = [[101.934, 2.76], [101.935, 2.7602], [101.936, 2.76], [101.937, 2.76]];
  const last = [101.9365, 2.76];
  const houses = [{ roadPoint: last }, { roadPoint: null }, { roadPoint: path[1] }];
  assert.deepEqual(frontageBetweenHouses(path, houses), [path[1], path[2], last]);
});

test('sends the job identity in the stop request', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({}));
  await stopCapture(8, 'aleph-original');
  assert.equal(fetch.mock.callCount(), 1);
  const [url, options] = fetch.mock.calls[0].arguments;
  assert.equal(url, '/api/aleph/stop');
  assert.equal(options.method, 'POST');
  assert.deepEqual(JSON.parse(options.body), { job: 8, capture: 'aleph-original' });
});

test('passes the resolved frontage and stops before downloading when cancellation races with plan completion', async (t) => {
  const area = { type: 'rectangle', bounds: [101.93, 2.76, 101.931, 2.761] };
  const frontagePath = [[101.9301, 2.7601], [101.9309, 2.7602]];
  const plan = { id: 8, kind: 'plan', state: 'running' };
  let stopRequested = false;
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => {
    if (url === '/api/aleph/plan') return Response.json(plan);
    if (url === '/api/aleph/job' || url === '/api/aleph/stop') return Response.json({ ...plan, state: 'done' });
    throw new Error(`Unexpected request ${url}`);
  });

  const result = await captureArea(area, ['streetview'], 'sphere', (job) => {
    if (job.state === 'running') {
      stopRequested = true;
      void stopCapture(job.id);
    }
  }, { frontagePath, stopRequested: () => stopRequested });

  const calls = fetch.mock.calls.map(({ arguments: args }) => args);
  assert.equal(result, null);
  assert.deepEqual(calls.map(([url]) => url), ['/api/aleph/plan', '/api/aleph/stop', '/api/aleph/job']);
  assert.deepEqual(JSON.parse(calls[0][1].body).frontagePath, frontagePath);
  assert.deepEqual(JSON.parse(calls[1][1].body), { job: 8, capture: null });
});

test('continues a plan that finished while the tab refreshed', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'done', requestId };
  const download = { id: 9, kind: 'capture', state: 'done', capture: 'aleph-original', requestId };
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => Response.json(url.endsWith('/job') ? plan : download));
  const observed = [];
  assert.deepEqual(await watchPendingCapture({ requestId }, (job) => observed.push(job.kind), () => false), download);
  const calls = fetch.mock.calls.map(({ arguments: args }) => args);
  assert.deepEqual(calls.map(([url]) => url), ['/api/aleph/job', '/api/aleph/capture']);
  assert.deepEqual(JSON.parse(calls[1][1].body), { plan: plan.id, requestId });
  assert.deepEqual(observed, ['plan', 'capture']);
});

test('reattaches after another poll has already started the same download', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'running', requestId };
  const download = { id: 9, kind: 'capture', state: 'done', capture: 'aleph-original', requestId };
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(download));
  fetch.mock.mockImplementationOnce(async () => Response.json(plan));
  assert.deepEqual(await watchPendingCapture({ requestId }, () => {}, () => false), download);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), ['/api/aleph/job', '/api/aleph/job']);
});

test('finds the saved capture if another job has already replaced the original plan', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'running', requestId };
  const saved = { capture: 'aleph-original' };
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => Response.json(
    url.endsWith('/job') ? { id: 10, kind: 'plan', state: 'running' } : saved,
  ));
  fetch.mock.mockImplementationOnce(async () => Response.json(plan));
  assert.deepEqual(await watchPendingCapture({ requestId }, () => {}, () => false), saved);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), [
    '/api/aleph/job', '/api/aleph/job', `/api/aleph/capture-request/${requestId}`,
  ]);
});

test('does not start an unrelated or cancelled plan after refreshing', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const unrelated = '2a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'done', requestId };
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => Response.json(url.endsWith('/job') ? plan : null));
  await assert.rejects(watchPendingCapture({ requestId: unrelated }, () => {}, () => false), /原采集任务已不在运行/);
  assert.equal(await watchPendingCapture({ requestId }, () => {}, () => true), null);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), [
    '/api/aleph/job', `/api/aleph/capture-request/${unrelated}`, '/api/aleph/job',
  ]);
});

test('finds the accepted download after the capture response is lost', async (t) => {
  const area = { type: 'rectangle', bounds: [101.93, 2.76, 101.931, 2.761] };
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'done', requestId };
  const download = { id: 9, kind: 'capture', state: 'done', capture: 'aleph-original', requestId };
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => {
    if (url.endsWith('/plan')) return Response.json(plan);
    if (url.endsWith('/capture')) throw new TypeError('Response lost');
    return Response.json(download);
  });
  const observed = [];
  assert.deepEqual(await captureArea(area, ['osm'], 'sphere', (job) => observed.push(job.kind), { requestId }), download);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), ['/api/aleph/plan', '/api/aleph/capture', '/api/aleph/job']);
  assert.deepEqual(observed, ['plan', 'capture']);
});

test('retries an uncertain handoff when the original plan is still ready', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'done', requestId };
  const download = { id: 9, kind: 'capture', state: 'done', capture: 'aleph-original', requestId };
  let captures = 0;
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (url.endsWith('/job')) return Response.json(plan);
    if (++captures === 1) return Response.json({}, { status: 502 });
    return Response.json(download);
  });
  assert.deepEqual(await watchPendingCapture({ requestId }, () => {}, () => false), download);
  assert.equal(captures, 2);
});

test('restores the saved capture after a stale plan response on either handoff attempt', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const plan = { id: 8, kind: 'plan', state: 'done', requestId };
  const saved = { capture: 'aleph-original' };
  for (const failures of [[400], [502, 400]]) {
    let calls = 0;
    const fetch = t.mock.method(globalThis, 'fetch', async (url) => {
      if (url.endsWith('/job')) return Response.json(calls < failures.length ? plan : null);
      if (url.endsWith('/capture')) return Response.json({ error: 'This capture plan is no longer active.' }, { status: failures[calls++] });
      assert.equal(url, `/api/aleph/capture-request/${requestId}`);
      return Response.json(saved);
    });
    assert.deepEqual(await watchPendingCapture({ requestId }, () => {}, () => false), saved);
    assert.equal(calls, failures.length);
    fetch.mock.restore();
  }
});

test('lets the calling page restore its known checkpoint after a restart', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json(null));
  const pending = { requestId: '1a2b3333-abcd-1234-5678-a0b442372147', captureId: 'aleph-original' };
  assert.deepEqual(await watchPendingCapture(pending, () => assert.fail('No live job'), () => false), { capture: 'aleph-original' });
  assert.equal(fetch.mock.callCount(), 1);
});

test('locates the matching manifest when the original download response never arrived', async (t) => {
  const requestId = '1a2b3333-abcd-1234-5678-a0b442372147';
  const saved = { capture: 'aleph-original' };
  const fetch = t.mock.method(globalThis, 'fetch', async (url) => Response.json(url.endsWith('/job') ? null : saved));
  assert.deepEqual(await watchPendingCapture({ requestId }, () => assert.fail('No live job'), () => false), saved);
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url), [
    '/api/aleph/job', `/api/aleph/capture-request/${requestId}`,
  ]);
});

test('can load the original saved capture after another job takes its place', async (t) => {
  const first = { id: 1, kind: 'capture', capture: 'aleph-original', state: 'running' };
  const replacement = { ...first, capture: 'aleph-other', state: 'done' };
  t.mock.method(globalThis, 'fetch', async () => Response.json(first)).mock.mockImplementationOnce(
    async () => Response.json(replacement), 1,
  );
  const observed = [];
  await watchSavedCapture(first.capture, (job) => observed.push(job.capture));
  assert.deepEqual(observed, [first.capture]);
});

test('resumes polling a saved capture after a single transport failure', async (t) => {
  const first = { id: 1, kind: 'capture', capture: 'aleph-original', state: 'running' };
  const done = { ...first, state: 'done' };
  let calls = 0;
  t.mock.method(globalThis, 'fetch', async () => {
    calls += 1;
    if (calls === 2) throw new TypeError('Test connection lost');
    return Response.json(calls === 1 ? first : done);
  });
  const observed = [];
  await watchSavedCapture(first.capture, (job) => observed.push(job.state));
  assert.equal(calls, 3);
  assert.deepEqual(observed, ['running', 'done']);
});
