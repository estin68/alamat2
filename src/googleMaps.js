import { getLanguage, ui } from './appLanguage.js';
const KEY_STORAGE = 'alamat.google-maps-key.v1';
const STREET_VIEW_STATIC = 'https://maps.googleapis.com/maps/api/streetview';
export const GOOGLE_AUTH_ERROR = 'alamat:google-maps-auth-error';
export const GOOGLE_KEY_SAVED = 'alamat:google-maps-key-saved';
export const GOOGLE_PAUSED = import.meta.env?.VITE_ALAMAT_GOOGLE_PAUSED === '1';

if (GOOGLE_PAUSED) {
  try { globalThis.sessionStorage?.removeItem(KEY_STORAGE); } catch { /* Storage may be disabled. */ }
}

let runtime;
let pageKey;

export function getGoogleKey() {
  if (GOOGLE_PAUSED) return '';
  let key = pageKey;
  if (key === undefined) {
    try { key = sessionStorage.getItem(KEY_STORAGE); } catch { /* Storage may be disabled. */ }
  }
  return key?.trim() || import.meta.env?.VITE_GOOGLE_MAPS_API_KEY?.trim() || '';
}

export function saveGoogleKey(key) {
  if (GOOGLE_PAUSED) return;
  pageKey = key;
  try { sessionStorage.setItem(KEY_STORAGE, key); } catch { /* Keep this tab's key in memory. */ }
  window.dispatchEvent(new Event(GOOGLE_KEY_SAVED));
}

export function needsGoogleReload(key) {
  return Boolean(runtime && (runtime.key !== key || runtime.authFailed));
}

export function streetViewImageUrl({ pano, heading, pitch, fov = 48 }, key) {
  if (GOOGLE_PAUSED || !key || !pano || !Number.isFinite(heading) || !Number.isFinite(pitch)) return null;
  const url = new URL(STREET_VIEW_STATIC);
  url.search = new URLSearchParams({
    pano, heading, pitch, fov, size: '640x480', return_error_code: 'true', key,
  });
  return url.href;
}

export function streetViewMetadataUrl({ lat, lng }, key) {
  if (GOOGLE_PAUSED || !key) return null;
  const url = new URL(`${STREET_VIEW_STATIC}/metadata`);
  url.search = new URLSearchParams({ location: `${lat},${lng}`, radius: 16, source: 'google', key });
  return url.href;
}

export function loadGoogleMaps(key) {
  if (GOOGLE_PAUSED) return Promise.reject(new Error(ui('Google 调用已暂停。', 'Google requests are paused.')));
  if (needsGoogleReload(key)) {
    return Promise.reject(new Error(ui('请重新加载页面以应用 Google Maps 密钥。', 'Reload the page to apply the Google Maps key.')));
  }
  if (runtime) return runtime.promise;

  const script = document.createElement('script');
  const url = new URL('https://maps.googleapis.com/maps/api/js');
  const callback = 'alamatGoogleMapsReady';
  url.search = new URLSearchParams({ key, v: 'weekly', loading: 'async', callback, language: getLanguage() === 'en' ? 'en' : 'zh-CN' });
  script.src = url;
  script.async = true;

  const entry = { key, authFailed: false };
  entry.promise = new Promise((resolve, reject) => {
    const timeout = setTimeout(fail, 20_000);
    function fail() {
      clearTimeout(timeout);
      script.remove();
      delete window[callback];
      runtime = undefined;
      reject(new Error(ui('无法加载 Google Maps，请检查网络后重试。', 'Could not load Google Maps. Check your network and try again.')));
    }
    window[callback] = () => {
      clearTimeout(timeout);
      delete window[callback];
      resolve(window.google.maps);
    };
    window.gm_authFailure = () => {
      clearTimeout(timeout);
      entry.authFailed = true;
      const message = ui(`Google 拒绝了地图请求。请核对 ${window.location.origin} 的网站授权、Maps JavaScript API 和计费。`, `Google declined the map request. Check site authorization for ${window.location.origin}, Maps JavaScript API access, and billing.`);
      window.dispatchEvent(new CustomEvent(GOOGLE_AUTH_ERROR, { detail: message }));
      reject(new Error(message));
    };
    script.onerror = fail;
  });
  runtime = entry;
  document.head.append(script);
  return entry.promise;
}
