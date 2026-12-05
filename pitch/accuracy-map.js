import { distanceBetween } from '../src/lineGeometry.js';
import { investigateAddress } from './delivery-client.js';

const form = document.querySelector('#accuracy-form');
const dialog = document.querySelector('#accuracy-dialog');
const formError = document.querySelector('#accuracy-form-error');
const routeLink = document.querySelector('#accuracy-google-route');
const sampleMap = document.querySelector('#accuracy-sample-map');
const realMap = document.querySelector('#accuracy-real-map');
const samplePin = document.querySelector('#accuracy-sample-pin');
const run = document.querySelector('#accuracy-run');
const reset = document.querySelector('#accuracy-reset');
const note = document.querySelector('#accuracy-note');
const mapLabels = {
  mode: document.querySelector('#accuracy-mode'),
  address: document.querySelector('#accuracy-address'),
  baselineSymbol: document.querySelector('#accuracy-baseline-symbol'),
  googleLabel: document.querySelector('#accuracy-google-label'),
  google: document.querySelector('#accuracy-google'),
  alamat: document.querySelector('#accuracy-alamat'),
  referenceLabel: document.querySelector('#accuracy-reference-label'),
  reference: document.querySelector('#accuracy-reference'),
};
const markers = [...realMap.querySelectorAll('[data-coordinate-point]')];
const scale = document.querySelector('#accuracy-scale');
const storageKey = 'alamat-arrival-comparison';
const coordinateFields = ['google', 'alamat', 'reference'];

let comparison = null;
let sampleResult = null;

function parseCoordinates(text) {
  const tokens = (text ?? '').trim().split(/[,，]/);
  if (tokens.length !== 2 || tokens.some((token) => !token.trim())) return null;
  const [lat, lng] = tokens.map(Number);
  if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat) > 90 || Math.abs(lng) > 180) return null;
  return [lng, lat];
}

function readMeasurement(fields) {
  if (!fields?.address?.trim()) return null;
  const points = Object.fromEntries(coordinateFields.map((key) => [key, parseCoordinates(fields[key])]));
  return coordinateFields.every((key) => points[key]) ? { fields, points } : null;
}

function formatDistance(meters) {
  if (meters >= 1000) {
    return new Intl.NumberFormat('zh-Hans', { maximumFractionDigits: 1 }).format(meters / 1000) + ' 公里';
  }
  return new Intl.NumberFormat('zh-Hans', { maximumFractionDigits: meters < 10 ? 1 : 0 }).format(meters) + ' 米';
}

function renderPositions() {
  const { clientWidth: width, clientHeight: height } = realMap;
  if (!comparison || !width || !height) return;
  const { points } = comparison;
  const [lng, lat] = points.reference;
  const offsets = Object.fromEntries(coordinateFields.map((key) => {
    const [pointLng, pointLat] = points[key];
    return [key, [
      Math.sign(pointLng - lng) * distanceBetween(points.reference, [pointLng, lat]),
      Math.sign(pointLat - lat) * distanceBetween(points.reference, [lng, pointLat]),
    ]];
  }));
  const extent = [0, 1].map((axis) => Math.max(5, ...Object.values(offsets).map((position) => Math.abs(position[axis]))));
  const pixelsPerMeter = Math.min(width * .34 / extent[0], height * .29 / extent[1]);
  for (const marker of markers) {
    const [east, north] = offsets[marker.dataset.coordinatePoint];
    marker.style.left = width / 2 + east * pixelsPerMeter + 'px';
    marker.style.top = height / 2 - north * pixelsPerMeter + 'px';
  }

  const suggestedScale = width * .16 / pixelsPerMeter;
  const step = 10 ** Math.floor(Math.log10(suggestedScale));
  const scaleMeters = ([5, 2, 1].find((multiple) => multiple * step <= suggestedScale) ?? 1) * step;
  scale.style.setProperty('--scale-width', scaleMeters * pixelsPerMeter + 'px');
  scale.textContent = formatDistance(scaleMeters);
}

function render() {
  sampleMap.hidden = Boolean(comparison);
  realMap.hidden = !comparison;
  run.hidden = Boolean(comparison);
  reset.hidden = !comparison;

  if (comparison) {
    const { fields, points } = comparison;
    mapLabels.mode.textContent = '实测坐标对照 · 录入数据';
    mapLabels.address.textContent = fields.address;
    mapLabels.address.title = fields.address;
    mapLabels.baselineSymbol.textContent = 'G';
    mapLabels.googleLabel.textContent = 'Google Maps 终点';
    mapLabels.google.textContent = formatDistance(distanceBetween(points.reference, points.google));
    mapLabels.alamat.textContent = formatDistance(distanceBetween(points.reference, points.alamat));
    mapLabels.referenceLabel.textContent = '现场核定交收点';
    mapLabels.reference.textContent = '参照';
    note.textContent = '距离为到参照点的直线距离。' + (fields.source?.trim() ? ' 核定来源 ' + fields.source.trim() : '');
    renderPositions();
    return;
  }

  const candidate = sampleResult?.candidates.find(({ id }) => id === sampleResult.candidateId);
  samplePin.hidden = !candidate;
  samplePin.style.left = candidate?.id === 'west' ? '39%' : '61%';
  mapLabels.mode.textContent = '路线示意';
  mapLabels.address.textContent = '28, Jalan Murni 3';
  mapLabels.address.removeAttribute('title');
  mapLabels.baselineSymbol.textContent = 'B';
  mapLabels.googleLabel.textContent = '导航终点示例';
  mapLabels.google.textContent = '26 号前';
  mapLabels.alamat.textContent = candidate ? candidate.number + ' 号候选' : '待运行';
  mapLabels.referenceLabel.textContent = '示例交收点';
  mapLabels.reference.textContent = '28 号门口';
  run.firstChild.textContent = candidate ? '查看读号依据 ' : '运行 Alamat ';
  note.textContent = candidate
    ? '已现场读号。导航终点是示意数据，Google Maps 尚待实测。'
    : 'Google Maps 尚待实测。示例用预设导航点演示差别。';
}

function updateRouteLink() {
  const address = form.elements.namedItem('address').value.trim();
  const origin = form.elements.namedItem('origin').value.trim();
  routeLink.hidden = !(address && origin);
  if (routeLink.hidden) return;
  const url = new URL('https://www.google.com/maps/dir/');
  url.search = new URLSearchParams({ api: '1', origin, destination: address, travelmode: 'driving' });
  routeLink.href = url.href;
}

document.querySelector('#accuracy-edit').addEventListener('click', () => {
  formError.textContent = '';
  dialog.showModal();
});

document.querySelector('#accuracy-close').addEventListener('click', () => dialog.close());
form.addEventListener('input', updateRouteLink);
form.addEventListener('submit', (event) => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(form));
  const measurement = readMeasurement(fields);
  if (!measurement) {
    formError.textContent = '请补齐地址，并按「纬度, 经度」填写三组有效坐标。';
    return;
  }
  try {
    sessionStorage.setItem(storageKey, JSON.stringify(fields));
  } catch {
    // The current comparison can still be presented without browser storage.
  }
  comparison = measurement;
  dialog.close();
  render();
});

reset.addEventListener('click', () => {
  comparison = null;
  try {
    sessionStorage.removeItem(storageKey);
  } catch {
    // Browser storage is optional.
  }
  render();
});

run.addEventListener('click', async () => {
  const openingEvidence = Boolean(sampleResult?.evidenceId);
  const currentSlide = window.location.hash;
  run.disabled = true;
  note.textContent = '正在用样例照片现场读号…';
  try {
    const result = await investigateAddress('28', 'full');
    sampleResult = result.evidenceId ? result : null;
    render();
    if (!result.evidenceId) {
      if (!comparison) note.textContent = '照片证据不足，本次未生成 Alamat 建议点。';
      return;
    }
    if (openingEvidence && !comparison && window.location.hash === currentSlide) {
      window.dispatchEvent(new CustomEvent('alamat:opening-evidence', { detail: result }));
    }
  } catch {
    if (!comparison) note.textContent = '读号服务暂时无法连接，可重新运行。';
  } finally {
    run.disabled = false;
  }
});

try {
  comparison = readMeasurement(JSON.parse(sessionStorage.getItem(storageKey)));
  if (comparison) {
    for (const [name, value] of Object.entries(comparison.fields)) {
      form.elements.namedItem(name).value = value;
    }
    updateRouteLink();
  }
} catch {
  comparison = null;
}
new ResizeObserver(renderPositions).observe(realMap);
render();
