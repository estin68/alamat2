import assert from 'node:assert/strict';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { createRequire } from 'node:module';

const { chromium } = createRequire(path.resolve('package.json'))('playwright-core');
const root = path.resolve(process.argv[2]);
const trial = JSON.parse(await readFile(path.join(root, 'results.json'), 'utf8'));
const folder = path.join(root, 'report', 'screenshots');
await mkdir(folder, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: 'chrome' })
  .catch(() => chromium.launch({ headless: true }));
const errors = [];
const context = await browser.newContext({ viewport: { width: 1320, height: 900 }, deviceScaleFactor: 1 });
context.on('page', page => page.on('pageerror', error => errors.push(error.message)));

async function readyImages(page) {
  await page.locator('img').evaluateAll(async images => {
    for (const image of images) await image.decode();
    if (images.some(image => image.naturalWidth < 1)) throw new Error('Missing photographic evidence');
  });
}

try {
  const page = await context.newPage();
  const index = pathToFileURL(path.join(root, 'report.html')).href;
  await page.goto(index);
  await readyImages(page);
  assert.equal(await page.locator('.map .pin').count(), trial.rows.length);
  assert.equal(await page.locator('#gate-table tr[data-street]').count(), trial.rows.length);
  await page.locator('#overview').screenshot({ path: path.join(folder, 'street-map.png') });
  for (const street of Object.keys(trial.streets)) {
    await page.locator('#street').selectOption(street);
    assert.equal(await page.locator('#gate-table tr[data-street]:visible').count(), trial.streets[street].gates);
  }
  await page.locator('#street').selectOption('');
  await page.locator('#kind').selectOption('different');
  assert.equal(await page.locator('#gate-table tr[data-street]:visible').count(), trial.different.length);
  await page.locator('#kind').selectOption('');
  const verifiedIds = [...new Set([...trial.summary.bOnly, ...trial.summary.aOnly])];
  const anyVerified = trial.rows.find(row => ['A','B'].some(arm => row.arms[arm].status === 'correct'));
  if (!verifiedIds.length && anyVerified) verifiedIds.push(anyVerified.id);
  const checks = [];
  for (const gate of verifiedIds) {
    const row = trial.rows.find(entry => entry.id === gate);
    const hit = [row.arms.A, row.arms.B].find(arm => arm.status === 'correct');
    const pin = page.locator('.map a[href$="/'+gate+'.html"]');
    assert.equal(await pin.locator('.plaque').textContent(),hit.plate);
    await pin.focus();
    await page.keyboard.press('Enter');
    await page.waitForURL('**/'+gate+'.html');
    assert.equal(await page.locator('h1').textContent(),gate);
    const before = await page.locator('.reading').allTextContents();
    await page.reload();
    assert.deepEqual(await page.locator('.reading').allTextContents(),before);
    await page.goto(index);
    await page.reload();
    assert.equal(await pin.locator('.plaque').textContent(),hit.plate);
    checks.push({gate,plate:hit.plate});
  }
  const sample = trial.rows.find(row => row.id === verifiedIds[0]) ?? trial.rows[0];
  await page.locator('.map a[href$="/'+sample.id+'.html"]').focus();
  await page.keyboard.press('Enter');
  await page.waitForURL('**/'+sample.id+'.html');
  const readings = await page.locator('.reading').allTextContents();
  for (const [i, arm] of ['A','B'].entries()) {
    if (sample.arms[arm].plate) assert.ok(readings[i].includes(sample.arms[arm].plate));
  }
  await page.locator('summary').first().click();
  assert.ok(await page.locator('details').first().evaluate(el => el.open));
  await page.reload();
  assert.deepEqual(await page.locator('.reading').allTextContents(), readings);
  const cases = [...new Set([...trial.different, sample.id])];
  const queue = cases.values();
  async function capture() {
    const tab = await context.newPage();
    for (const id of queue) {
      await tab.goto(pathToFileURL(path.join(root,'report','houses',id+'.html')).href);
      await readyImages(tab);
      assert.equal(await tab.locator('h1').innerText(), id);
      await tab.locator('#comparison').screenshot({ path: path.join(folder,id+'.png') });
    }
    await tab.close();
  }
  await Promise.all(Array.from({length:4},capture));
  await page.goto(pathToFileURL(path.join(root,'report','differences.html')).href);
  assert.equal(await page.locator('img.diffshot').count(),trial.different.length);
  if (trial.different.length) {
    await page.locator('img.diffshot').first().evaluate(el => el.decode());
  }
  assert.deepEqual(errors,[]);
  const verification = { gates:trial.rows.length, differences:trial.different.length,
    sample:sample.id, readingsAfterRefresh:readings, confirmedMarkersAfterRefresh:checks,
    screenshots:cases.length+1, browser:browser.version() };
  await writeFile(path.join(folder,'e2e.json'),JSON.stringify(verification,null,2));
  console.log(JSON.stringify(verification));
} finally {
  await browser.close();
}
