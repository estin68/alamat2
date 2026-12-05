import assert from 'node:assert/strict';
import test from 'node:test';
import { checkingPredictions, predictionBatchStatus, predictionCheckText, predictionEvidence } from '../src/surveyPredictionVerification.js';

test('prediction progress polls queued and running work, pauses and stops on completion', () => {
  assert.equal(checkingPredictions(null, 'running'), false);
  assert.equal(checkingPredictions({ state: 'queued' }, 'queued'), true);
  assert.equal(checkingPredictions({ status: 'running' }, 'running'), true);
  assert.equal(predictionBatchStatus({ status: 'running' }, 'paused'), 'paused');
  assert.equal(checkingPredictions({ status: 'paused' }, 'paused'), false);
  assert.equal(checkingPredictions({ status: 'complete' }, 'completed'), false);
});

test('verification results retain the original prediction, conflicts and tentative reads', () => {
  assert.equal(predictionCheckText(null), '');
  const check = { expected: '60', observed: '62' };
  assert.match(predictionCheckText({ ...check, status: 'pending' }), /First reading 62 · Checking which entrance the number belongs to/);
  assert.equal(predictionCheckText({ expected: '44', observed: 'B44', status: 'corrected' }), 'Estimate 44 · Read B44');
  assert.equal(predictionCheckText({ ...check, status: 'corrected' }), 'Estimate 60 · Read 62');
  assert.equal(predictionCheckText({ ...check, observed: '60', status: 'matched' }), 'Estimate matched · Read 60');
  assert.match(predictionCheckText({ ...check, status: 'unverified' }), /Possible reading 62 still needs verification/);
  assert.match(predictionCheckText({ ...check, status: 'conflict', evidence: [{ literal: '62' }, { literal: '64' }] }), /Conflicting readings 62, 64/);
  assert.match(predictionCheckText({ ...check, observed: null, status: 'unverified' }), /No confirmation in the imagery/);
});

test('proof links pair a crop with the matching source photo and use the best saved attempt when unresolved', () => {
  const shots = [{ attempt: 3, sha256: 'original', photoUrl: '/photos/3.jpg' }];
  const proof = { attempt: 3, sourceDigest: 'original', literal: '60', zoomUrl: '/zoom/3.png', box: [1, 2, 3, 4] };
  const evidence = check => predictionEvidence({ shots, predictionVerification: check });
  assert.deepEqual(evidence({ evidence: [proof] }), [{ attempt: 3, original: '/photos/3.jpg', crop: '/zoom/3.png', literal: '60', box: proof.box }]);
  assert.deepEqual(evidence({ evidence: [{ ...proof, sourceDigest: 'different-photo' }] }), []);
  assert.equal(evidence({ evidence: [], bestAttempt: 3 })[0].original, '/photos/3.jpg');
  assert.deepEqual(evidence({ evidence: [], bestAttempt: 2 }), []);
});
