import { readFileSync } from 'node:fs';
import { chromium } from 'playwright-core';

const SIZE = 1280;
const origin = process.env.ALAMAT_SURVEY_BROWSER_ORIGIN || 'http://127.0.0.1:5174';
const key = process.env.VITE_GOOGLE_MAPS_API_KEY;
const pose = JSON.parse(readFileSync(0, 'utf8'));

if (!key) process.exit(2);

async function photograph() {
  const options = {
    headless: true,
    args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
  };
  const browser = await chromium.launch({ ...options, channel: 'chrome' }).catch(() => chromium.launch(options));
  try {
    const page = await browser.newPage({ viewport: { width: SIZE, height: SIZE } });
    page.setDefaultTimeout(10000);
    const isTile = response => new URL(response.url()).hostname.startsWith('streetviewpixels') &&
      response.ok() && response.headers()['content-type']?.startsWith('image/');
    let latestTile = 0;
    page.on('response', response => {
      if (isTile(response)) latestTile = Date.now();
    });
    const imageResponse = page.waitForResponse(isTile, { timeout: 12000 });
    imageResponse.catch(() => {});
    const viewerUrl = new URL('/survey-camera-viewer', origin).href;
    await page.route(viewerUrl, route => route.fulfill({
      contentType: 'text/html',
      body: '<!doctype html><style>html,body,#street{margin:0;width:100%;height:100%}</style><div id="street"></div>',
    }));
    await page.goto(viewerUrl);
    await page.evaluate(() => {
      window.ready = new Promise((resolve, reject) => {
        window.alamatMapsReady = resolve;
        window.gm_authFailure = reject;
      });
    });
    const maps = new URL('https://maps.googleapis.com/maps/api/js');
    maps.search = new URLSearchParams({ key, callback: 'alamatMapsReady', loading: 'async', v: 'weekly' });
    await page.addScriptTag({ url: maps.href });
    await page.waitForFunction(() => Boolean(window.google?.maps?.importLibrary));
    await page.evaluate(async ({ pano, heading, pitch, fov }) => {
      await window.ready;
      const { StreetViewPanorama } = await google.maps.importLibrary('streetView');
      window.street = new StreetViewPanorama(document.querySelector('#street'), {
        pano, pov: { heading, pitch },
        zoom: Math.log2(180 / fov),
        visible: true, addressControl: false, fullscreenControl: false,
        motionTracking: false, motionTrackingControl: false, linksControl: false,
        panControl: false, zoomControl: false, enableCloseButton: false,
        showRoadLabels: false, clickToGo: false, scrollwheel: false,
      });
    }, pose);
    await page.waitForFunction(pano => {
      const viewer = window.street;
      return viewer?.getStatus() === 'OK' && viewer.getLocation()?.pano === pano &&
        Array.from(document.querySelectorAll('#street canvas')).some(canvas => canvas.width >= 640);
    }, pose.pano);
    await imageResponse;
    const tileStart = Date.now();
    while (Date.now() - tileStart < 2500 || (Date.now() - latestTile < 600 && Date.now() - tileStart < 5500)) {
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    return await page.screenshot({ type: 'jpeg', quality: 96 });
  } finally {
    await browser.close();
  }
}

try {
  process.stdout.write(await photograph());
} catch (error) {
  process.stderr.write(error?.name === 'TimeoutError' ? 'Street View render timed out\n' : 'Street View render unavailable\n');
  process.exitCode = 1;
}
