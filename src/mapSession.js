import { boundsFromCorners, polygonArea } from './area.js';

const STORAGE_KEY = 'alamat.map-session.v1';
const PENDING_CAPTURE_KEY = 'alamat.pending-capture.v1';

function restoreArea(area) {
  try {
    if (area?.type === 'rectangle' && area.bounds?.length === 4 && area.bounds.every(Number.isFinite)) {
      const [west, south, east, north] = area.bounds;
      return { type: 'rectangle', bounds: boundsFromCorners({ lng: west, lat: south }, { lng: east, lat: north }) };
    }
    if (area?.type === 'polygon') return polygonArea(area.vertices, { preservePrecision: true });
  } catch {
    return null;
  }
  return null;
}

function validCaptureId(value) {
  return typeof value === 'string' && /^aleph-[A-Za-z0-9_-]+$/.test(value) ? value : null;
}

function readPendingCapture() {
  try {
    const pending = JSON.parse(sessionStorage.getItem(PENDING_CAPTURE_KEY));
    const area = restoreArea(pending?.area);
    if (area && typeof pending?.requestId === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/.test(pending.requestId)) {
      return { requestId: pending.requestId, area, cancelPlan: pending.cancelPlan === true, captureId: validCaptureId(pending.captureId) };
    }
  } catch {
    // Ignore unreadable pending capture data without affecting the map session.
  }
  return null;
}

export function readMapSession() {
  const pendingCapture = readPendingCapture();
  try {
    const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY)) ?? {};
    const { place, captureId } = saved;
    const { lat, lng } = place?.coordinate ?? {};
    return {
      area: restoreArea(saved.area),
      place: typeof place?.name === 'string' && Number.isFinite(lat) && Math.abs(lat) <= 90
        && Number.isFinite(lng) && Math.abs(lng) <= 180 && Number.isFinite(place.zoom) ? place : null,
      captureId: validCaptureId(captureId),
      captureOpen: saved.captureOpen === true,
      pendingCapture,
      showOsm: saved.showOsm !== false,
      basemap: ['map', 'satellite'].includes(saved.basemap) ? saved.basemap : null,
    };
  } catch {
    return { pendingCapture };
  }
}

export function rememberPendingCapture(pending) {
  try {
    if (pending) sessionStorage.setItem(PENDING_CAPTURE_KEY, JSON.stringify(pending));
    else sessionStorage.removeItem(PENDING_CAPTURE_KEY);
  } catch {
    // The current capture still runs when session storage is disabled.
  }
}

export function rememberMapSession(session) {
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } catch {
    // The current map remains usable when the browser disables storage.
  }
}
