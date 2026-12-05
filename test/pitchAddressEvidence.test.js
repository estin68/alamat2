import assert from 'node:assert/strict';
import test from 'node:test';
import { createPitchAddressEvidence } from '../server/pitchAddressEvidence.js';

const bothGates = [
  { number: '26', source: 'photo' },
  { number: '28', source: 'photo' },
];

test('rejects the conflicting map candidate and issues the selected gate only after resident confirmation', () => {
  const engine = createPitchAddressEvidence();
  const result = engine.investigate('28', bothGates);
  assert.deepEqual(result.candidates.map(({ status }) => status), ['conflict', 'matching']);
  assert.equal(result.candidateId, 'east');
  assert.equal(engine.confirm(result.evidenceId, 'west'), null);
  assert.equal(engine.delivery(result.evidenceId, 'door'), null);

  const address = engine.confirm(result.evidenceId, 'east');
  assert.equal(address.number, '28');
  assert.match(address.code, /^ALM-/);
  assert.deepEqual(engine.confirm(result.evidenceId, 'east'), address);
  assert.equal(engine.delivery(address.code, 'door'), null);
  assert.match(engine.delivery(address.ref, 'door').handoff, /在门外交收/);
  assert.match(engine.delivery(address.ref, 'meeting').handoff, /路口交收/);
  assert.match(engine.delivery(address.ref, 'door').handoffEn, /Meet outside the dark green gate/);
  assert.match(engine.delivery(address.ref, 'meeting').handoffEn, /junction on Jalan Murni 3/);
});

test('missing, unreadable, and duplicate matches never produce a confirmable address', () => {
  const engine = createPitchAddressEvidence();
  for (const second of [
    { number: null, source: 'missing' },
    { number: null, source: 'photo' },
    { number: '26', source: 'photo' },
  ]) {
    for (const order of ['26', '28']) {
      const result = engine.investigate(order, [bothGates[0], second]);
      assert.equal(result.status, 'review');
      assert.equal(result.evidenceId, null);
      assert.equal(engine.confirm(result.evidenceId, 'west'), null);
    }
  }
});

test('a different order can select the other gate', () => {
  const engine = createPitchAddressEvidence();
  const result = engine.investigate('26', bothGates);
  assert.equal(result.candidateId, 'west');
  const address = engine.confirm(result.evidenceId, 'west');
  assert.match(engine.delivery(address.ref, 'door').handoff, /找深绿铁门旁的红棕色铁门/);
  assert.match(engine.delivery(address.ref, 'door').handoffEn, /Meet outside the reddish-brown gate/);
});
