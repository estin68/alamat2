import assert from 'node:assert/strict';
import test from 'node:test';
import { createDeliveryVoice } from '../server/deliveryVoice.js';
import { connectDeliveryVoice } from '../pitch/delivery-voice.js';

test('Realtime gets only the claimed order’s handoff and the grant is single-use', async () => {
  const request = async (_url, { body }) => {
    const session = JSON.parse(body.get('session'));
    assert.equal(session.type, 'realtime');
    assert.match(session.instructions, /沿街找深绿色铁门/);
    assert.doesNotMatch(session.instructions, /someone-else|private phone/);
    return new Response('test SDP', { headers: { Location: '/v1/realtime/calls/rtc_example' } });
  };
  const voice = createDeliveryVoice({ apiKey: 'test-key', now: () => 1000, request });
  const token = voice.grant({ handoff: '沿街找深绿色铁门', name: 'someone-else', phone: 'private phone' }, 3000);
  const sdp = 'v=0\r\n';
  assert.equal(await voice.connect('different-grant', sdp), null);
  const replies = await Promise.all([voice.connect(token, sdp), voice.connect(token, sdp)]);
  assert.deepEqual(replies, [{ sdp: 'test SDP', expiresAt: 3000 }, null]);
});

test('expired order grants never reach OpenAI', async () => {
  let now = 1000;
  const voice = createDeliveryVoice({ apiKey: 'test-key', now: () => now, request: () => assert.fail('Expired grant reached OpenAI') });
  const token = voice.grant({ handoff: 'Demo gate' }, 1100);
  now = 1100;
  assert.equal(await voice.connect(token, 'v=0\r\n'), null);
});

test('an unreadable Realtime answer hangs up the already-created call', async () => {
  const paths = [];
  const request = async (url) => {
    paths.push(new URL(url).pathname);
    return { ok: true, headers: new Headers({ Location: '/v1/realtime/calls/rtc_partial' }),
      text: async () => { throw new Error('answer interrupted'); } };
  };
  const voice = createDeliveryVoice({ apiKey: 'test-key', now: () => 1000, request });
  const token = voice.grant({ handoff: 'Demo gate' }, 2000);
  await assert.rejects(voice.connect(token, 'v=0\r\n'), /answer interrupted/);
  assert.deepEqual(paths, ['/v1/realtime/calls', '/v1/realtime/calls/rtc_partial/hangup']);
});

test('the browser releases the microphone when WebRTC cannot initialize', async (t) => {
  let stopped = false;
  const microphone = { getTracks: () => [{ stop() { stopped = true; } }] };
  const unavailable = class { constructor() { throw new Error('WebRTC unavailable'); } };
  const globals = {
    navigator: { mediaDevices: { getUserMedia: async () => microphone } },
    Audio: class {}, RTCPeerConnection: unavailable,
  };
  for (const [name, value] of Object.entries(globals)) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => descriptor ? Object.defineProperty(globalThis, name, descriptor) : Reflect.deleteProperty(globalThis, name));
  }
  await assert.rejects(connectDeliveryVoice('grant', new AbortController().signal, () => {}), /WebRTC unavailable/);
  assert.equal(stopped, true);
});
