import { useEffect, useLayoutEffect, useRef } from 'react';
import { GOOGLE_AUTH_ERROR, getGoogleKey, loadGoogleMaps } from './googleMaps.js';

// Google uses a 256 px world at zoom 0 and MapLibre uses 512 px.
const GOOGLE_ZOOM_OFFSET = 1;
const ZOOM_LOOKUP_DISTANCE_METERS = 500;
const ZOOM_TOLERANCE = 1e-6;

export default function GoogleSatelliteBasemap({ map, basemap, onReady, onError }) {
  const host = useRef(null);
  const mapType = basemap === 'satellite' ? 'hybrid' : 'roadmap';
  const activeType = useRef(mapType);
  const changeType = useRef(null);

  useLayoutEffect(() => {
    activeType.current = mapType;
    changeType.current?.(mapType);
  }, [mapType]);

  useEffect(() => {
    const element = host.current;
    let cancelled = false;
    let failed = false;
    let cleanup;
    let timeout;

    function fail(message) {
      if (cancelled || failed) return;
      failed = true;
      clearTimeout(timeout);
      cleanup?.();
      cleanup = undefined;
      onError(message);
    }

    function authError(event) {
      fail(event.detail);
    }

    async function show() {
      const key = getGoogleKey();
      if (!key) {
        fail('Google 底图需要浏览器密钥。');
        return;
      }
      const sdk = await loadGoogleMaps(key);
      const { Map, MaxZoomService } = await sdk.importLibrary('maps');
      if (cancelled || failed) return;

      const originalMaxZoom = map.getMaxZoom();
      const maxZoomService = new MaxZoomService();
      let zoomLookup;
      let tiles;

      function camera() {
        const { lng, lat } = map.getCenter();
        return { center: { lng, lat }, zoom: map.getZoom() + GOOGLE_ZOOM_OFFSET };
      }

      const imagery = new Map(element, {
        ...camera(), mapTypeId: activeType.current, renderingType: 'RASTER',
        tilt: 0, isFractionalZoomEnabled: true, disableDefaultUI: true,
        gestureHandling: 'none', keyboardShortcuts: false, clickableIcons: false,
      });

      function applyMaxZoom(zoom) {
        const limit = Math.max(map.getMinZoom(), Math.min(zoom, originalMaxZoom));
        if (limit === map.getMaxZoom()) return;
        if (map.getZoom() > limit) map.stop();
        map.setMaxZoom(limit);
      }

      function matchRenderedZoom() {
        if (cancelled || failed || activeType.current === 'roadmap') return;
        const renderedZoom = imagery.getZoom() - GOOGLE_ZOOM_OFFSET;
        if (!Number.isFinite(renderedZoom) || map.getZoom() <= renderedZoom + ZOOM_TOLERANCE) return;
        if (zoomLookup) zoomLookup.renderedLimit = renderedZoom;
        applyMaxZoom(renderedZoom);
      }

      function sync() {
        const requested = camera();
        imagery.moveCamera(requested);
        // The renderer may enforce a lower limit while new imagery loads.
        if (imagery.getZoom() < requested.zoom - ZOOM_TOLERANCE) queueMicrotask(matchRenderedZoom);
      }

      async function refreshMaxZoom() {
        if (activeType.current === 'roadmap') return;
        const center = map.getCenter().wrap();
        if (zoomLookup?.center.distanceTo(center) < ZOOM_LOOKUP_DISTANCE_METERS) return;
        const lookup = { center, renderedLimit: Infinity };
        zoomLookup = lookup;
        try {
          const { zoom } = await maxZoomService.getMaxZoomAtLatLng(center);
          if (cancelled || failed || zoomLookup !== lookup || !Number.isFinite(zoom)
              || center.distanceTo(map.getCenter()) >= ZOOM_LOOKUP_DISTANCE_METERS) return;
          applyMaxZoom(Math.min(zoom - GOOGLE_ZOOM_OFFSET, lookup.renderedLimit));
        } catch {
          // Camera sync still uses the zoom actually rendered by the imagery.
        }
      }

      function waitForTiles(value) {
        clearTimeout(timeout);
        tiles?.remove();
        onReady(false);
        const pending = imagery.addListener('tilesloaded', () => {
          if (cancelled || failed || tiles !== pending || imagery.getMapTypeId() !== value) return;
          pending.remove();
          tiles = undefined;
          clearTimeout(timeout);
          matchRenderedZoom();
          onReady(true);
        });
        tiles = pending;
        timeout = setTimeout(() => fail('Google 底图暂时未加载。'), 18_000);
      }

      changeType.current = (value) => {
        waitForTiles(value);
        imagery.setMapTypeId(value);
        zoomLookup = null;
        applyMaxZoom(originalMaxZoom);
        if (value === 'hybrid') refreshMaxZoom();
      };
      const idle = imagery.addListener('idle', matchRenderedZoom);
      map.on('move', sync);
      map.on('resize', sync);
      map.on('moveend', refreshMaxZoom);
      cleanup = () => {
        changeType.current = null;
        map.off('move', sync);
        map.off('resize', sync);
        map.off('moveend', refreshMaxZoom);
        tiles?.remove();
        idle.remove();
        sdk.event.clearInstanceListeners(imagery);
        element.replaceChildren();
        if (map.getStyle() && map.getMaxZoom() !== originalMaxZoom) map.setMaxZoom(originalMaxZoom);
      };
      waitForTiles(activeType.current);
      refreshMaxZoom();
    }

    window.addEventListener(GOOGLE_AUTH_ERROR, authError);
    timeout = setTimeout(() => fail('Google 底图暂时未加载。'), 22_000);
    show().catch((error) => fail(error.message || 'Google 底图加载失败。'));
    return () => {
      cancelled = true;
      clearTimeout(timeout);
      window.removeEventListener(GOOGLE_AUTH_ERROR, authError);
      cleanup?.();
    };
  }, [map, onReady, onError]);

  return <div className="google-satellite-basemap" ref={host} />;
}
