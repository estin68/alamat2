import test from 'node:test';
import assert from 'node:assert/strict';
import { latestSurveyPhoto, surveyTimeline } from '../src/surveyTimeline.js';

const partition = {
  phase: 'partition', state: 'running', previewOnly: true,
  progress: { tiles: 1, captured: 0, read: 0, total: 0 }, partition: { total: 3 }, houses: [],
};

test('satellite, street census and ready timelines reflect saved checkpoints', () => {
  assert.equal(surveyTimeline(partition).progress.text, '已查看 1 / 3 张卫星图');
  const census = {
    ...partition, progress: { ...partition.progress, tiles: 3 },
    partition: { total: 3, segments: { done: 4, total: 9 } },
  };
  assert.equal(surveyTimeline(census).current, '正在沿街数大门');
  assert.equal(surveyTimeline(census).progress.text, '已核对 4 / 9 个街段');
  const ready = { ...census, phase: 'capture', state: 'outlined', progress: { ...census.progress, total: 9 } };
  assert.equal(surveyTimeline(ready).detail, '户框已就绪，等待开始拍照。');
});

test('camera actions describe the current subject and stop on pause or disconnect', () => {
  const run = { ...partition, phase: 'read', readRound: 2, houses: [
    { id: 'a', order: 1, shots: [{ reading: { reason: 'occluded' }, outlineVersion: 1 }] },
  ], cameraActivity: { houseId: 'a', action: 'move' } };
  assert.equal(surveyTimeline(run).current, '正在给第 1 户换个角度拍');
  assert.match(surveyTimeline(run).detail, /被挡住/);
  for (const [snapshot, disconnected, title] of [
    [{ ...run, state: 'paused' }, false, '调查已暂停'],
    [{ ...run, problem: { retryAt: 20 } }, false, '正在等待重试'],
    [run, true, '正在重新连接'],
    [{ ...run, cameraActivity: { houseId: 'old', action: 'magnify' } }, false, '正在读门牌并补拍'],
  ]) assert.equal(surveyTimeline(snapshot, disconnected).current, title);
  const photo = { ...run, phase: 'capture', cameraActivity: { houseId: 'a', action: 'native_photo' },
    houses: [{ id: 'a', order: 1, shots: [{ state: 'planned', role: 'exterior', pose: { viewAngle: 'frontal' } }] }] };
  assert.equal(surveyTimeline(photo).current, '正在给第 1 户拍正面照');
});

test('timeline evidence uses its own saved shot, never an unlinked crop or a neighbor', () => {
  const original = { photoUrl: '/68.jpg', sha256: 'original', attempt: 1, capturedAt: 10 };
  const neighbor = { photoUrl: '/other.jpg', sha256: 'neighbor', capturedAt: 20, reading: { reason: 'wrong_house' } };
  const house = { order: 1, shots: [original, neighbor] };
  assert.equal(latestSurveyPhoto([house]).url, '/68.jpg');
  original.reading = { zoom: { photoUrl: '/crop.png', sourceDigest: 'other' } };
  assert.equal(latestSurveyPhoto([house]).url, '/68.jpg');
  original.reading.zoom.sourceDigest = 'original';
  assert.deepEqual(latestSurveyPhoto([house]), { order: 1, url: '/crop.png', caption: '门牌特写' });
});

test('outline result counts roofs paired to gates separately from entrance-only and roof-only evidence', () => {
  const run = { ...partition, state: 'outlined', phase: 'capture', progress: { total: 14 },
    roofSummary: { paired: 10, gateOnly: 4, roofOnly: 5 } };
  const timeline = surveyTimeline(run);
  assert.match(timeline.current, /10 个屋顶已对上大门/);
  assert.match(timeline.detail, /候选屋顶 5 个，仅定位大门 4 个/);
});
