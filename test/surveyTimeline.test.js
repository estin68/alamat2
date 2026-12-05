import test from 'node:test';
import assert from 'node:assert/strict';
import { latestSurveyPhoto, surveyTimeline } from '../src/surveyTimeline.js';

const partition = {
  phase: 'partition', state: 'running', previewOnly: true,
  progress: { tiles: 1, captured: 0, read: 0, total: 0 }, partition: { total: 3 }, houses: [],
};

test('satellite, street census and ready timelines reflect saved checkpoints', () => {
  assert.equal(surveyTimeline(partition).progress.text, 'Viewed 1 / 3 satellite images');
  const census = {
    ...partition, progress: { ...partition.progress, tiles: 3 },
    partition: { total: 3, segments: { done: 4, total: 9 } },
  };
  assert.equal(surveyTimeline(census).current, 'Counting gates along the street');
  assert.equal(surveyTimeline(census).progress.text, 'Checked 4 / 9 street segments');
  const ready = { ...census, phase: 'capture', state: 'outlined', progress: { ...census.progress, total: 9 } };
  assert.equal(surveyTimeline(ready).detail, 'The home boundaries are ready for photography.');
});

test('camera actions describe the current subject and stop on pause or disconnect', () => {
  const run = { ...partition, phase: 'read', readRound: 2, houses: [
    { id: 'a', order: 1, shots: [{ reading: { reason: 'occluded' }, outlineVersion: 1 }] },
  ], cameraActivity: { houseId: 'a', action: 'move' } };
  assert.equal(surveyTimeline(run).current, 'Trying another camera angle for home 1');
  assert.match(surveyTimeline(run).detail, /obscured/);
  for (const [snapshot, disconnected, title] of [
    [{ ...run, state: 'paused' }, false, 'Survey paused'],
    [{ ...run, problem: { retryAt: 20 } }, false, 'Waiting to retry'],
    [run, true, 'Reconnecting'],
    [{ ...run, cameraActivity: { houseId: 'old', action: 'magnify' } }, false, 'Reading house numbers and taking follow-up photos'],
  ]) assert.equal(surveyTimeline(snapshot, disconnected).current, title);
  const photo = { ...run, phase: 'capture', cameraActivity: { houseId: 'a', action: 'native_photo' },
    houses: [{ id: 'a', order: 1, shots: [{ state: 'planned', role: 'exterior', pose: { viewAngle: 'frontal' } }] }] };
  assert.equal(surveyTimeline(photo).current, 'Taking a front view of home 1');
});

test('timeline evidence uses its own saved shot, never an unlinked crop or a neighbor', () => {
  const original = { photoUrl: '/68.jpg', sha256: 'original', attempt: 1, capturedAt: 10 };
  const neighbor = { photoUrl: '/other.jpg', sha256: 'neighbor', capturedAt: 20, reading: { reason: 'wrong_house' } };
  const house = { order: 1, shots: [original, neighbor] };
  assert.equal(latestSurveyPhoto([house]).url, '/68.jpg');
  original.reading = { zoom: { photoUrl: '/crop.png', sourceDigest: 'other' } };
  assert.equal(latestSurveyPhoto([house]).url, '/68.jpg');
  original.reading.zoom.sourceDigest = 'original';
  assert.deepEqual(latestSurveyPhoto([house]), { order: 1, url: '/crop.png', caption: 'House number close-up' });
});

test('outline result counts roofs paired to gates separately from entrance-only and roof-only evidence', () => {
  const run = { ...partition, state: 'outlined', phase: 'capture', progress: { total: 14 },
    roofSummary: { paired: 10, gateOnly: 4, roofOnly: 5 } };
  const timeline = surveyTimeline(run);
  assert.match(timeline.current, /Roofs matched to gates: 10/);
  assert.match(timeline.detail, /Candidate roofs \(dashed\): 5\. Gates with no matched roof: 4/);
});
