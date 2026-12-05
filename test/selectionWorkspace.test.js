import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { build } from 'vite';
import { polygonArea } from '../src/area.js';
import { confirmableLiteral, feedbackPhoto, householdNumberingNote, householdProgress, photoFeedbackText, photoPage, photoReadingText, photoReadRate, summarizePhotos } from '../server/survey_photo_info.js';

test('household progress distinguishes a recorded attempt, an unassigned read and a calculated number', () => {
  const note = { label: '屋门已对准，放大仍辨不清', text: '棕色屋门已对准。', photos: [] };
  const photographed = { status: 'pending', captureNotes: [note] };
  assert.equal(householdProgress(photographed).text, note.text);
  assert.match(householdNumberingNote({ ...photographed, reason: 'needs_anchors' }), /home has been surveyed.*estimated.*both end readings.*same side/);
  assert.equal(householdNumberingNote({ status: 'pending', reason: 'needs_anchors' }), '');
  const reading = { status: 'pending', visibility: 'unassigned', attempts: [
    { role: 'wide', doorVisible: true }, { role: 'detail', visibility: 'unassigned', readings: ['52'] }] };
  assert.deepEqual(householdProgress(reading), { label: 'Photographed 52 · home unverified',
    text: 'Saved 2 views, including wide entrance view and close-up. The photos show 52. Their link to this home is unverified.' });
  assert.equal(householdProgress({ ...photographed, status: 'inferred', number: '16', between: 2,
    anchors: [{number: '14'}, {number: '20'}] }).label, 'Inferred from neighbours · 16');
  assert.equal(householdProgress({ status: 'pending' }).label, 'No household photos on record');
  assert.equal(householdProgress({ ...photographed, status: 'verified', number: '18' }).label, 'House number confirmed · 18');
});

async function loadComponents(entry) {
  const bundle = await build({
    configFile: false, envFile: false, logLevel: 'silent',
    oxc: { jsx: { runtime: 'automatic' } },
    build: { ssr: entry, write: false,
      rolldownOptions: { output: { format: 'cjs', exports: 'named' } } },
  });
  const chunk = bundle.output.find((entry) => entry.isEntry);
  const compiled = { exports: {} };
  // These archived Chinese components also consume the bilingual survey-photo formatters.
  const browser = { location: new URL('https://example.test/?lang=zh-Hans'), addEventListener() {} };
  Function('module', 'exports', 'require', 'window', 'document', chunk.code)(
    compiled, compiled.exports, createRequire(import.meta.url), browser, { documentElement: {} });
  return compiled.exports;
}

test('a newly drawn polygon renders its results and photo panel before the first API reply', async () => {
  const { default: Workspace } = await loadComponents('src/AddressWorkspace.jsx');
  const area = polygonArea([[101.934,2.760], [101.935,2.760], [101.935,2.761]]);
  const html = renderToStaticMarkup(createElement(Workspace, {
    area, expanded: true, visibleOnMap: true, mapActions: { current: null }, streetRowRef: { current: null },
  }));
  assert.match(html, /门牌识别/);
  assert.match(html, /正在核对分户和门牌依据/);
});

test('the selected polygon counts only verified houses, keeping inference and the full street separate', async () => {
  const { HouseholdSummary } = await loadComponents('src/HouseholdResults.jsx');
  const report = {
    street: 'Jalan Desa Temiang 2', missingImagery: [],
    counts: { counted: 14, verified: 0, inferred: 2, pending: 11, conflict: 1, gap: 1 },
    streetCounts: { counted: 63, verified: 8, inferred: 9 },
  };
  const text = renderToStaticMarkup(createElement(HouseholdSummary, { report, scope: '当前选区' })).replace(/<[^>]*>/g, '');
  assert.match(text, /当前选区 · Jalan Desa Temiang 2/);
  assert.match(text, /14 户中，0 户已对上门牌/);
  assert.match(text, /按邻户推测 2 户/);
  assert.match(text, /另有 1 段尚未分清户数/);
  assert.doesNotMatch(text, /63/);
});

test('photo totals count frames on the linked batch page and each distinct reading opens an original', async () => {
  const { BatchPhotoLinks } = await loadComponents('src/SelectionPhotos.jsx');
  const base = 'http://127.0.0.1:8101/alamat';
  const job = 'gs-0123456789abcdef0123456789abcdef';
  const photos = [['12'], ['42'], ['42', '52'], [], ['6072']].map((readings, index) => ({
    index: index + 1, readings, href: `${base}/survey-photo/${job}/${index + 1}.html`,
    candidateReadings: index === 3 ? ['68'] : [],
  }));
  const href = `${base}/survey-photo-batch/${job}.html?from=2&count=3`;
  photos[1].reviewPhoto = { href: `${base}/survey-photo/${job}/feedback-copy.html`, readings: ['42'] };
  const html = renderToStaticMarkup(createElement(BatchPhotoLinks, {
    current: { photos }, href, linked: true, counts: { counted: 14, verified: 0 },
  }));
  assert.match(html, /查看本批 3 张照片与反馈/);
  assert.match(html, /3 张照片中，2 张读到号码/);
  assert.match(html, /本次取景读出率 4\/5（80%）/);
  assert.equal((html.match(/>42<\/a>/g) || []).length, 1);
  assert.ok(html.includes(`href="${photos[1].reviewPhoto.href}"`));
  assert.ok(html.includes(`href="${photos[1].href}"`) && html.includes(`href="${photos[2].href}"`));
  assert.doesNotMatch(html, />12<|>68<|>6072</);
});

test('saved photo reviews link to their feedback independently of a new batch or its household count', async () => {
  const { RegistryPlateResults } = await loadComponents('src/HouseholdResults.jsx');
  const plates = ['44', '52'].map(plateText => ({
    id: 'review-' + plateText, street: 'Jalan Desa Temiang 2', plateText,
    reviewHref: 'http://127.0.0.1:8101/alamat/street-review/example.html#frame-' + plateText,
  }));
  const html = renderToStaticMarkup(createElement(RegistryPlateResults, { plates }));
  assert.match(html, /数据库已复核 2 个门牌号码/);
  assert.match(html, /具体属于哪一户还需核对/);
  for (const plate of plates) assert.ok(html.includes('href="' + plate.reviewHref + '"'));
  assert.equal(renderToStaticMarkup(createElement(RegistryPlateResults, { plates: [] })), '');
});

test('a reopened Jalan 6 batch keeps its original range and distinguishes candidates and corrections from machine reads', async () => {
  const { BatchPhotoLinks, batchPhotoHref } = await loadComponents('src/SelectionPhotos.jsx');
  const { HouseholdSummary } = await loadComponents('src/HouseholdResults.jsx');
  const street = 'Jalan Desa Temiang 11', streetLabel = 'Jalan Desa Temiang 6';
  const jobId = 'gs-0123456789abcdef0123456789abcdef';
  const photos = Array.from({ length: 22 }, (_, i) => ({
    index: i + 1, href: `http://127.0.0.1:8202/alamat/survey-photo/${jobId}/${i.toString(16).padStart(20, '0')}.html`,
    readings: [], feedback: { action: 'pending' },
  }));
  photos[2] = { ...photos[2], readings: ['29'], readingSource: 'ocr', feedback: { action: 'missed', literal: '28' } };
  photos[3] = { ...photos[3], candidateReadings: ['3'], candidateSource: 'openai', feedback: { action: 'correct', literal: '3' } };
  photos[20] = { ...photos[20], readings: ['600'] };
  const run = { photos, jobId, street, streetLabel };
  const href = batchPhotoHref(run, photoPage(new URLSearchParams('from=2&count=4')));
  assert.equal(href, `http://127.0.0.1:8202/alamat/survey-photo-batch/${jobId}.html?from=2&count=4`);
  const html = renderToStaticMarkup(createElement(BatchPhotoLinks, { current: run, linked: true, href }));
  assert.match(html, /4 张照片中，1 张读到号码。已反馈 2 张/);
  assert.match(html, /本次取景读出率 2\/22（9.09%）/);
  assert.match(html, /OpenAI 视觉候选 3/);
  assert.match(html, /人工纠正为 28/);
  assert.match(html, /人工确认 3 · 户位待定位/);
  assert.doesNotMatch(html, />600</);
  const report = { street, streetLabel, missingImagery: [], counts: { counted: 4, verified: 0, inferred: 0, pending: 4 } };
  assert.match(renderToStaticMarkup(createElement(HouseholdSummary, { report, scope: '当前选区' })), /Jalan Desa Temiang 6（底图街名 Jalan Desa Temiang 11）/);
});

test('a readable plaque without a location counts once and a navigation preview adds no analysis', () => {
  const photo = { readingSource: 'ocr', unlocatedReadings: ['60'], candidateReadings: ['60'] };
  const result = summarizePhotos([photo, { candidateReadings: ['42'] }, { viewRole: 'step' }]);
  assert.equal(photoReadRate(result), '1/2 (50%)');
  assert.deepEqual([...result.readings.keys()], ['60']);
  assert.deepEqual([...result.candidates.keys()], ['42']);
  assert.equal(photoReadingText(photo), 'Local OCR read 60 · home not yet located');
  assert.equal(summarizePhotos([{ readings: ['12'], unlocatedReadings: ['60'] }]).readFrames, 1);
  assert.equal(photoReadRate(summarizePhotos([photo, { readings: ['14'], repeatedImage: true }, {}]).fresh), '1/2 (50%)');
  const reviewed = summarizePhotos([{ ...photo, reviewFeedbackPhoto: { href: '/copy', feedback: { action: 'correct', literal: '60' } } }]);
  assert.equal(reviewed.reviewedFrames, 1);
  assert.equal(reviewed.confirmed[0].href, '/copy');
  assert.equal(reviewed.analyzedFrames, 1);
  const original = { href: '/read-60', candidateReadings: ['60'], reviewPhoto: { href: '/unreadable' } };
  assert.equal(feedbackPhoto(original).href, '/read-60');
  assert.equal(photoReadRate(summarizePhotos([])), 'No analysed photos yet');
});

test('a single photo preserves its reader and accepts a direct confirmation only for a unique number', () => {
  const photo = { readings: [], candidateReadings: ['3'], candidateSource: 'openai' };
  assert.match(photoReadingText(photo), /OpenAI vision candidate: 3/);
  assert.equal(photoReadingText({ candidateReadings: ['68'], candidateSource: 'ocr', visionStatus: 'failed' }),
    'Local OCR candidate: 68 · OpenAI could not identify the entrance');
  assert.equal(confirmableLiteral(photo), '3');
  assert.equal(confirmableLiteral({ ...photo, readings: ['3','4'] }), null);
  assert.equal(confirmableLiteral({ ...photo, candidateReadings: ['3','4'] }), null);
  assert.equal(confirmableLiteral({}), null);
  assert.equal(photoFeedbackText({ ...photo, feedback: { action: 'missed', literal: '8' } }), 'Reviewer corrected the number to 8');
  assert.match(photoFeedbackText({ ...photo, feedback: { action: 'correct', literal: '3',
    registry: { status: 'address_already_registered', addressId: 'another-original' } } }), /A separate record already has this number.*home in this photo is still unlocated/);
});

test('archived selections explain unavailable household totals and the scope of a cold survey', async () => {
  const { HouseholdSummary } = await loadComponents('src/HouseholdResults.jsx');
  const summary = (scopeStatus, count) => renderToStaticMarkup(createElement(HouseholdSummary, {
    scope: '当前选区', report: { scopeStatus, street: 'Saved Road', counts: { counted: count }, missingImagery: [] },
  })).replace(/<[^>]*>/g, '');
  const missing = summary('road_unavailable', 0);
  assert.match(missing, /户数暂时无法核对/);
  assert.doesNotMatch(missing, /0 户|户已对上门牌/);
  const cold = summary('cold_survey', 3);
  assert.match(cold, /本地已划出 3 户。门牌归属结果未载入/);
  assert.doesNotMatch(cold, /户已对上门牌|推测|待查/);
});

test('a photographed number without a unique frontage links its original wide and detail images', async () => {
  const { UnlocatedReadings } = await loadComponents('src/HouseholdResults.jsx');
  const photos = ['wide', 'detail'].map(viewRole => ({ viewRole, href: `https://example.test/${viewRole}` }));
  const html = renderToStaticMarkup(createElement(UnlocatedReadings, {
    readings: [{ number: '62', literal: '62', reason: 'frontage_uncertain', photos }],
  }));
  assert.match(html, /读数 62/);
  assert.match(html, /户位待定位/);
  for (const photo of photos) assert.ok(html.includes(`href="${photo.href}"`));
  assert.match(html, /入口广角/);
  assert.match(html, /门牌特写/);
  assert.equal(renderToStaticMarkup(createElement(UnlocatedReadings, { readings: [] })), '');
});
