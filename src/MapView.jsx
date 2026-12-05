import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';
import 'maplibre-gl/dist/maplibre-gl.css';
import AreaSelection from './AreaSelection.jsx';
import AreaControls from './AreaControls.jsx';
import FrontageEditor from './FrontageEditor.jsx';
import GoogleSatelliteBasemap from './GoogleSatelliteBasemap.jsx';
import PolygonSelection from './PolygonSelection.jsx';
import { areaBounds, areaFeature } from './area.js';
import { captureFile } from './aleph.js';
import { GOOGLE_KEY_SAVED, getGoogleKey, needsGoogleReload } from './googleMaps.js';

export const DEFAULT_PLACE = {
  name: 'Taman Desa Temiang',
  context: 'Temiang, Seremban, Negeri Sembilan, Malaysia',
  coordinate: { lat: 2.76067, lng: 101.93458 },
  zoom: 14,
};
const OVERLAY_STYLE = { version: 8, sources: {}, layers: [] };
const EMPTY_LAYER = { type: 'FeatureCollection', features: [] };
const ADDRESS_FOOTPRINTS = 'address-footprints';
const ADDRESS_FOOTPRINT_FILL = 'address-footprint-fill';
const SAVED_ADDRESS_FOOTPRINTS = 'saved-address-footprints';
const SAVED_ADDRESS_FILL = 'saved-address-fill';
const SAVED_ADDRESS_EDGE = 'saved-address-edge';
const OVERTURE_ATTRIBUTION = '<a href="https://docs.overturemaps.org/attribution/">© Overture Maps Foundation</a>';
const DOOR_ESTIMATE = 'door-estimate';
const SEARCH_RANGE = 'search-range';
const RANGE_ROW = 'search-range-row';
const RANGE_ROOF = 'search-range-roof';
const rangeSelected = ['boolean', ['feature-state', 'selected'], false];
const rangeHover = ['boolean', ['feature-state', 'hover'], false];
const rangeInferred = ['==', ['get', 'inferred'], true];
const OSM_ATTRIBUTION = '<a href="https://www.openstreetmap.org/copyright">© OpenStreetMap contributors</a>';
const STREET_POINTS = 'aleph-street-points';
const SATELLITE_LAYER = 'aleph-satellite';
const TERRAIN_SHADE = 'aleph-terrain-shade';
const TERRAIN_DEM = 'aleph-terrain-dem';
const TERRAIN_ATTRIBUTION = 'Elevation: <a href="https://github.com/tilezen/joerd/blob/master/docs/attribution.md">AWS Terrain Tiles</a>';

function describeRangeFeature({ kind, ordinal, label, needsReview, street, frontageChecked }, streetLabel = street) {
  if (kind === 'unresolved') return [streetLabel, label || '待分户'].filter(Boolean).join(' · ');
  return [streetLabel, ordinal ? `候选户位 ${ordinal}` : '', frontageChecked ? '入口朝向已核对' : '',
    label || (needsReview ? '分界估算' : '门牌待核')]
    .filter(Boolean).join(' · ');
}

function addSearchRangeLayers(map) {
  const kind = (name) => ['==', ['get', 'kind'], name];
  const needsReview = ['==', ['get', 'needsReview'], true];
  const individual = ['any', kind('house'), kind('unresolved')];
  map.addSource(SEARCH_RANGE, { type: 'geojson', data: EMPTY_LAYER, promoteId: 'id',
    attribution: `${OVERTURE_ATTRIBUTION} · ${OSM_ATTRIBUTION}` });
  map.addLayer({ id: 'search-range-missing-imagery', source: SEARCH_RANGE, type: 'line',
    filter: kind('missing-imagery'), layout: { 'line-join': 'round' },
    paint: { 'line-color': '#e3e9ed', 'line-width': 1.5, 'line-dasharray': [2, 2.5] } });
  map.addLayer({ id: RANGE_ROW, source: SEARCH_RANGE, type: 'fill', filter: kind('row'),
    paint: { 'fill-color': '#57cea4', 'fill-opacity': .025 } });
  map.addLayer({ id: 'search-range-row-edge', source: SEARCH_RANGE, type: 'line',
    filter: ['all', kind('row'), ['!=', ['get', 'reviewExtent'], true]],
    paint: { 'line-color': '#a8f9da', 'line-width': 2, 'line-dasharray': [3, 1.5] } });
  map.addLayer({ id: RANGE_ROOF, source: SEARCH_RANGE, type: 'fill', filter: individual,
    paint: { 'fill-color': ['case', kind('unresolved'), '#e6d1fa', rangeInferred, '#ffce69', needsReview, '#ffbd64', '#bef6de'],
      'fill-opacity': ['case', rangeHover, .47, rangeInferred, .32, kind('unresolved'), .19, .12] } });
  map.addLayer({ id: 'search-range-roof-edge', source: SEARCH_RANGE, type: 'line',
    filter: ['all', kind('house'), ['!', needsReview]],
    paint: { 'line-color': ['case', rangeSelected, '#ffca69', rangeInferred, '#ffd87d', '#fff0ce'],
      'line-width': ['case', rangeSelected, 3.5, rangeHover, 3.2, rangeInferred, 3.2, 1.65] } });
  map.addLayer({ id: 'search-range-review-edge', source: SEARCH_RANGE, type: 'line',
    filter: ['all', kind('house'), needsReview],
    paint: { 'line-color': '#ffbd64', 'line-width': ['case', rangeSelected, 3.5, rangeHover, 3.2, 2.1],
      'line-dasharray': [2, 1.25] } });
  map.addLayer({ id: 'search-range-unresolved-edge', source: SEARCH_RANGE, type: 'line',
    filter: kind('unresolved'),
    paint: { 'line-color': '#ebd8ff', 'line-width': ['case', rangeHover, 3.2, 2.1], 'line-dasharray': [1, 1.75] } });
  map.addLayer({ id: 'search-range-frontage', source: SEARCH_RANGE, type: 'line',
    filter: kind('reviewed-frontage'), layout: { 'line-cap': 'round' },
    paint: { 'line-color': '#99efca', 'line-width': 4 } });
  map.addLayer({ id: 'search-range-boundary', source: SEARCH_RANGE, type: 'line', filter: kind('boundary'),
    layout: { 'line-join': 'round' }, paint: { 'line-color': '#f03237', 'line-width': 3.5 } });
  map.addLayer({ id: 'search-range-road', source: SEARCH_RANGE, type: 'line', filter: kind('road'),
    paint: { 'line-color': '#ffbe6b', 'line-width': 3, 'line-dasharray': [3, 1.5] } });
  map.addSource('frontage-edit', { type: 'geojson', data: EMPTY_LAYER });
  map.addLayer({ id: 'frontage-edit-fill', source: 'frontage-edit', type: 'fill', filter: kind('part'),
    paint: { 'fill-color': '#ffd488', 'fill-opacity': .36 } });
  map.addLayer({ id: 'frontage-edit-outline', source: 'frontage-edit', type: 'line',
    filter: ['any', kind('outline'), kind('part')],
    paint: { 'line-color': ['case', kind('outline'), '#7ff3d4', '#ffb13b'], 'line-width': 2 } });
  map.addLayer({ id: 'frontage-edit-lines', source: 'frontage-edit', type: 'line',
    filter: ['any', kind('divider'), kind('pending')],
    paint: { 'line-color': '#fff1b2', 'line-width': 2, 'line-dasharray': [2, 1] } });
  map.addLayer({ id: 'frontage-edit-points', source: 'frontage-edit', type: 'circle', filter: kind('point'),
    paint: { 'circle-color': '#fff', 'circle-radius': 4, 'circle-stroke-width': 2, 'circle-stroke-color': '#a35e19' } });
}

function satelliteImage(satellite, maxTextureSize) {
  if (!satellite.hasPng) return null;
  const [south, west, north, east] = satellite.bounds;
  const size = 256 * 2 ** satellite.zoom;
  // Aleph pads the cropped PNG to whole Web Mercator pixels at the capture zoom.
  const snap = (value) => Math.abs(value - Math.round(value)) < Math.max(1e-7, 8 * Number.EPSILON * size)
    ? Math.round(value) : value;
  const x = (lng) => snap((lng + 180) / 360 * size);
  const y = (lat) => snap((1 - Math.asinh(Math.tan(lat * Math.PI / 180)) / Math.PI) / 2 * size);
  const left = Math.floor(x(west));
  const right = Math.ceil(x(east));
  const top = Math.floor(y(north));
  const bottom = Math.ceil(y(south));
  if (Math.max(right - left, bottom - top) > maxTextureSize) return null;
  const longitude = (pixel) => pixel / size * 360 - 180;
  const latitude = (pixel) => Math.atan(Math.sinh(Math.PI * (1 - 2 * pixel / size))) * 180 / Math.PI;
  return {
    type: 'image', url: captureFile(satellite.captureId, 'satellite.png'),
    coordinates: [[longitude(left), latitude(top)], [longitude(right), latitude(top)],
      [longitude(right), latitude(bottom)], [longitude(left), latitude(bottom)]],
  };
}

export default function MapView({
  basemap, googleStreetFocus, layer, coordinate, place, addressEstimate, onPick, focusRequest,
  mode, area, surveyBoundary, surveyCoverage, wheelLocked, detailsOpen, onDrawStart, onCancelDrawing, onAreaSelect, onAreaResize, onAreaClear, onMapReady, terrain, terrainMode,
  streetPoints, onStreetPick, satellite, addressMapActions, searchRange, rangeFocusKey,
  selectedCandidate, onSelectCandidate,
  frontageEdit, onCancelFrontage, onPartitionSaved, onPreviewCount,
  savedAddresses, savedAddressId, onSavedAddressSelect,
}) {
  const container = useRef(null);
  const [map, setMap] = useState(null);
  const markerType = useRef(null);
  const hoverTooltip = useRef(null);
  const pin = useRef(null);
  const savedMarkers = useRef(new Map());
  const [googleReady, setGoogleReady] = useState(false);
  const [googleError, setGoogleError] = useState('');
  const googleActive = googleReady && !googleError && terrainMode !== 'relief';
  const activeStreetFocus = googleActive ? googleStreetFocus : null;
  const [status, setStatus] = useState('loading');
  const [areaPreview, setAreaPreview] = useState(null);
  const [addressFootprints, setAddressFootprints] = useState(null);
  const [selectedRangeRow, setSelectedRangeRow] = useState(null);
  const showingSaved = savedAddresses !== null;
  const displayedArea = showingSaved ? null : (areaPreview ?? area);
  const selectionOpacity = satellite ? 0 : addressFootprints?.features.length ? 0.06 : 0.29;
  const preventScrollZoom = wheelLocked || areaPreview !== null;
  const pickStreet = useEffectEvent(onStreetPick);
  const pickSavedAddress = useEffectEvent(onSavedAddressSelect);
  const browsingSaved = useEffectEvent(() => showingSaved);
  const currentRange = useEffectEvent(() => searchRange);
  const pickCandidate = useEffectEvent((id) => onSelectCandidate?.(id));
  const editingFrontage = useEffectEvent(() => Boolean(frontageEdit));
  const pickRangeRow = useEffectEvent((id) => {
    if (selectedRangeRow?.range === searchRange && selectedRangeRow.id === id) return;
    const row = searchRange?.geometry?.features.find(({ properties }) => properties.kind === 'row' && properties.id === id);
    if (!row) return;
    setSelectedRangeRow({ range: searchRange, id });
    const rings = row.geometry.type === 'Polygon' ? [row.geometry.coordinates] : row.geometry.coordinates;
    const bounds = rings.flatMap(([ring]) => ring).reduce(([w, s, e, n], [lng, lat]) =>
      [Math.min(w, lng), Math.min(s, lat), Math.max(e, lng), Math.max(n, lat)], [Infinity, Infinity, -Infinity, -Infinity]);
    fitSearchBounds(bounds, 20);
  });

  function fitSearchBounds(bounds, maxZoom, { wholeArea = false, clearDock = false } = {}) {
    const width = map.getContainer().clientWidth;
    const height = map.getContainer().clientHeight;
    map.fitBounds(bounds, { padding: {
      top: Math.min(wholeArea ? 220 : 205, height * .31), right: Math.min(235, width * .26),
      bottom: Math.min(wholeArea || clearDock ? 160 : 90, height * .24), left: Math.min(60, width * .1),
    }, maxZoom, duration: 0, pitch: 0, bearing: 0 });
  }

  useEffect(() => {
    let instance;
    let didLoad = false;
    let cancelled = false;
    let hovered = null;

    function featureAt(point) {
      if (!didLoad) return null;
      if (editingFrontage()) return null;
      if (browsingSaved()) return instance.queryRenderedFeatures(point, { layers: [SAVED_ADDRESS_FILL] })[0];
      if (addressMapActions.current?.pick) return null;
      if (currentRange()) {
        const hits = instance.queryRenderedFeatures(point, { layers: [RANGE_ROOF, RANGE_ROW] });
        return hits.find(({ layer }) => layer.id === RANGE_ROOF) ?? hits[0];
      }
      const layers = [STREET_POINTS];
      if (addressMapActions.current?.selectHouse) layers.push(ADDRESS_FOOTPRINT_FILL);
      return instance.queryRenderedFeatures(point, { layers }).find(({ layer, properties }) =>
        layer.id === STREET_POINTS || properties.linked === true || properties.kind === 'unresolved');
    }

    function updateHover(feature, screen) {
      const source = feature?.layer.id === SAVED_ADDRESS_FILL ? SAVED_ADDRESS_FOOTPRINTS
        : feature?.layer.id === ADDRESS_FOOTPRINT_FILL ? ADDRESS_FOOTPRINTS
        : feature?.layer.id === RANGE_ROOF ? SEARCH_RANGE : null;
      const next = source && feature.id != null ? { source, id: feature.id } : null;
      if (hovered?.source !== next?.source || hovered?.id !== next?.id) {
        if (hovered) instance.removeFeatureState(hovered, 'hover');
        if (next) instance.setFeatureState(next, { hover: true });
        if (hovered?.source === SAVED_ADDRESS_FOOTPRINTS) savedMarkers.current.get(hovered.id)?.removeAttribute('data-hover');
        if (next?.source === SAVED_ADDRESS_FOOTPRINTS) savedMarkers.current.get(next.id)?.setAttribute('data-hover', '');
        hovered = next;
      }
      const tooltip = hoverTooltip.current;
      const label = source === SEARCH_RANGE || (source === ADDRESS_FOOTPRINTS && feature.properties.kind === 'unresolved')
        ? describeRangeFeature(feature.properties, currentRange()?.streetLabel)
        : source === ADDRESS_FOOTPRINTS ? addressMapActions.current?.describeHouse?.(feature.properties.houseId) : null;
      if (tooltip) {
        tooltip.hidden = !label;
        if (label && screen) {
          tooltip.textContent = label;
          tooltip.style.left = `${screen.x}px`;
          tooltip.style.top = `${screen.y}px`;
        }
      }
      const canvas = instance.getCanvas();
      const cursor = feature ? 'pointer' : '';
      if (canvas.style.cursor !== cursor) canvas.style.cursor = cursor;
    }

    async function openMap() {
      const { default: sdk } = await import('maplibre-gl');
      if (cancelled) return;
      instance = new sdk.Map({
        container: container.current,
        style: OVERLAY_STYLE,
        center: DEFAULT_PLACE.coordinate,
        zoom: DEFAULT_PLACE.zoom,
        maxPitch: 70,
        attributionControl: false,
      });
      markerType.current = sdk.Marker;
      setMap(instance);
      instance.addControl(new sdk.NavigationControl({ showZoom: false }), 'bottom-right');
      instance.addControl(new sdk.AttributionControl(), 'bottom-left');
      instance.addControl(new sdk.ScaleControl({ unit: 'metric' }), 'bottom-left');

      instance.on('load', () => {
        instance.addSource('aleph-osm', { type: 'geojson', data: EMPTY_LAYER, attribution: OSM_ATTRIBUTION });
        instance.addLayer({
          id: 'aleph-buildings',
          type: 'fill',
          source: 'aleph-osm',
          layout: { visibility: 'none' },
          filter: ['==', ['get', 'kind'], 'building'],
          paint: { 'fill-color': '#0e8670', 'fill-opacity': 0.32, 'fill-outline-color': '#076354' },
        });
        instance.addLayer({
          id: 'aleph-roads',
          type: 'line',
          source: 'aleph-osm',
          layout: { visibility: 'none' },
          filter: ['==', ['get', 'kind'], 'road'],
          paint: { 'line-color': '#067664', 'line-width': 2, 'line-opacity': 0.8 },
        });
        instance.addSource('selected-area', { type: 'geojson', data: EMPTY_LAYER });
        instance.addLayer({
          id: 'selected-area-fill',
          type: 'fill',
          source: 'selected-area',
          paint: { 'fill-color': '#a1f2c8', 'fill-opacity': 0.29 },
        });
        instance.addSource(ADDRESS_FOOTPRINTS, { type: 'geojson', data: EMPTY_LAYER, promoteId: 'houseId' });
        const linked = ['==', ['get', 'linked'], true];
        const active = ['==', ['get', 'active'], true];
        const estimated = ['==', ['get', 'estimated'], true];
        const unresolved = ['==', ['get', 'kind'], 'unresolved'];
        const hover = ['boolean', ['feature-state', 'hover'], false];
        const solid = ['all', linked, ['!', estimated]];
        instance.addLayer({
          id: ADDRESS_FOOTPRINT_FILL, type: 'fill', source: ADDRESS_FOOTPRINTS,
          paint: {
            'fill-color': ['case', unresolved, '#e6d1fa', active, '#ffdb7c', estimated, '#ffc684', '#8fe9bd'],
            'fill-opacity': ['case', active, 0.31, hover, 0.28, ['any', unresolved, linked], 0.18, 0.08],
          },
        });
        instance.addLayer({
          id: 'address-footprint-halo', type: 'line', source: ADDRESS_FOOTPRINTS, filter: solid,
          layout: { 'line-join': 'round' },
          paint: { 'line-color': '#214739', 'line-opacity': 0.88, 'line-width': ['case', active, 5, hover, 4.5, 3.5] },
        });
        instance.addLayer({
          id: 'address-footprint-edge', type: 'line', source: ADDRESS_FOOTPRINTS, filter: solid,
          layout: { 'line-join': 'round' },
          paint: {
            'line-color': ['case', active, '#ffe192', hover, '#e5fff1', '#b6f9d4'],
            'line-width': ['case', active, 3.2, hover, 2.8, 1.6],
          },
        });
        instance.addLayer({
          id: 'address-footprint-unlinked', type: 'line', source: ADDRESS_FOOTPRINTS,
          filter: ['any', estimated, ['!', linked]],
          paint: {
            'line-color': ['case', unresolved, '#ebd8ff', active, '#ffe192', hover, '#ffe6b8', estimated, '#ffbb69', '#5f9e88'],
            'line-width': ['case', active, 3.2, hover, 2.8, 2.2],
            'line-dasharray': [2, 1.25],
          },
        });
        instance.addSource(SAVED_ADDRESS_FOOTPRINTS, {
          type: 'geojson', data: EMPTY_LAYER, promoteId: 'houseId', attribution: OVERTURE_ATTRIBUTION,
        });
        instance.addLayer({
          id: SAVED_ADDRESS_FILL, type: 'fill', source: SAVED_ADDRESS_FOOTPRINTS,
          layout: { visibility: 'none' },
          paint: {
            'fill-color': ['case', active, '#ffdb7c', '#8fe9bd'],
            'fill-opacity': ['case', active, .48, hover, .48, .23],
          },
        });
        instance.addLayer({
          id: SAVED_ADDRESS_EDGE, type: 'line', source: SAVED_ADDRESS_FOOTPRINTS,
          layout: { 'line-join': 'round', visibility: 'none' },
          paint: {
            'line-color': ['case', active, '#795009', hover, '#00503e', '#08735a'],
            'line-width': ['case', active, 4, hover, 3, 2],
          },
        });
        instance.addLayer({
          id: 'selected-area-border',
          type: 'line',
          source: 'selected-area',
          paint: { 'line-color': '#075742', 'line-width': 4 },
        });
        instance.addLayer({
          id: 'selected-area-outline',
          type: 'line',
          source: 'selected-area',
          paint: { 'line-color': '#e1fff0', 'line-width': 2.5, 'line-dasharray': [3, 1.5] },
        });
        instance.addSource(DOOR_ESTIMATE, { type: 'geojson', data: EMPTY_LAYER });
        const preferred = ['==', ['get', 'preferred'], true];
        const estimateBuilding = ['==', ['get', 'kind'], 'building'];
        instance.addLayer({
          id: 'door-estimate-street', type: 'line', source: DOOR_ESTIMATE,
          filter: ['==', ['get', 'kind'], 'street'],
          layout: { 'line-cap': 'round', 'line-join': 'round' },
          paint: { 'line-color': '#bf5606', 'line-width': 5, 'line-opacity': .85, 'line-dasharray': [2, 1] },
        });
        instance.addLayer({
          id: 'door-estimate-building-fill', type: 'fill', source: DOOR_ESTIMATE, filter: estimateBuilding,
          paint: { 'fill-color': '#fa9d2d', 'fill-opacity': ['case', preferred, .66, .26] },
        });
        instance.addLayer({
          id: 'door-estimate-building-edge', type: 'line', source: DOOR_ESTIMATE, filter: estimateBuilding,
          paint: { 'line-color': ['case', preferred, '#8f3900', '#c35f10'], 'line-width': ['case', preferred, 3, 2] },
        });
        instance.addSource(STREET_POINTS, { type: 'geojson', data: EMPTY_LAYER, attribution: '街景 © Google' });
        instance.addLayer({
          id: STREET_POINTS,
          type: 'circle',
          source: STREET_POINTS,
          paint: { 'circle-radius': 7, 'circle-color': '#075b46', 'circle-stroke-color': '#fff', 'circle-stroke-width': 2.5 },
        });
        instance.addSource('polygon-draft', { type: 'geojson', data: EMPTY_LAYER });
        instance.addLayer({
          id: 'polygon-draft-fill',
          type: 'fill',
          source: 'polygon-draft',
          filter: ['==', ['geometry-type'], 'Polygon'],
          paint: { 'fill-color': '#a1f2c8', 'fill-opacity': 0.22 },
        });
        instance.addLayer({
          id: 'polygon-draft-line',
          type: 'line',
          source: 'polygon-draft',
          filter: ['==', ['geometry-type'], 'LineString'],
          paint: { 'line-color': '#e1fff0', 'line-width': 2.5, 'line-dasharray': [2, 1] },
        });
        instance.addLayer({
          id: 'polygon-draft-vertices',
          type: 'circle',
          source: 'polygon-draft',
          filter: ['==', ['geometry-type'], 'Point'],
          paint: {
            'circle-radius': ['case', ['boolean', ['get', 'first'], false], 7, 4],
            'circle-color': '#e1fff0',
            'circle-stroke-width': 2,
            'circle-stroke-color': '#0d4d3b',
          },
        });
        instance.addSource('survey-boundary', { type: 'geojson', data: EMPTY_LAYER });
        instance.addLayer({
          id: 'survey-boundary', type: 'line', source: 'survey-boundary',
          paint: { 'line-color': '#f03237', 'line-width': 3.5 },
          layout: { 'line-join': 'round' },
        });
        instance.addSource('survey-coverage', { type: 'geojson', data: EMPTY_LAYER });
        instance.addLayer({
          id: 'survey-coverage', type: 'line', source: 'survey-coverage',
          paint: { 'line-color': ['match', ['get', 'count'], 2, '#35c099', 1, '#ffc16a', '#ddd7cf'],
            'line-width': 4, 'line-opacity': .9 },
          layout: { 'line-cap': 'round', 'line-join': 'round' },
        });
        addSearchRangeLayers(instance);
        didLoad = true;
        setStatus('ready');
        onMapReady({ map: instance, Marker: sdk.Marker, setAddressFootprints });
      });
      instance.on('error', () => {
        if (!didLoad) setStatus('error');
      });
      instance.on('mousemove', ({ point, originalEvent }) => {
        if (!originalEvent.buttons) updateHover(featureAt(point), point);
      });
      instance.on('mouseout', () => updateHover(null));
      instance.on('movestart', () => updateHover(null));
      instance.on('click', ({ point, lngLat }) => {
        if (editingFrontage()) return;
        const saved = browsingSaved();
        if (!saved && addressMapActions.current?.pick?.(lngLat.wrap())) return;
        const feature = featureAt(point);
        if (feature?.layer.id === ADDRESS_FOOTPRINT_FILL) addressMapActions.current?.selectHouse?.(feature.properties.houseId);
        else if (feature?.layer.id === SAVED_ADDRESS_FILL) pickSavedAddress(feature.properties.houseId);
        else if (feature?.layer.id === RANGE_ROOF && feature.properties.candidateId) pickCandidate(feature.properties.candidateId);
        else if (feature?.layer.id === RANGE_ROW || feature?.layer.id === RANGE_ROOF) pickRangeRow(feature.properties.rowId);
        else if (feature) pickStreet(feature.properties.sequence);
        else if (!saved && !currentRange()) onPick(lngLat.wrap());
      });
    }

    openMap().catch(() => {
      if (!cancelled) setStatus('error');
    });

    return () => {
      cancelled = true;
      pin.current?.remove();
      pin.current = null;
      markerType.current = null;
      instance?.remove();
    };
  }, [onPick, onMapReady, addressMapActions]);

  useEffect(() => {
    const Marker = markerType.current;
    if (!map || !Marker) return;

    if (!coordinate) {
      pin.current?.remove();
      pin.current = null;
    } else if (pin.current) {
      pin.current.setLngLat(coordinate);
    } else {
      pin.current = new Marker({ color: '#076452' }).setLngLat(coordinate).addTo(map);
    }
  }, [coordinate, map]);

  useLayoutEffect(() => {
    if (terrainMode === 'relief') setGoogleReady(false);
  }, [terrainMode]);

  const retryGoogle = useCallback(() => {
    setGoogleReady(false);
    setGoogleError('');
  }, []);

  useEffect(() => {
    if (!googleError) return;
    function retryWithSavedKey() {
      const key = getGoogleKey();
      if (key && !needsGoogleReload(key)) retryGoogle();
    }
    window.addEventListener(GOOGLE_KEY_SAVED, retryWithSavedKey);
    return () => window.removeEventListener(GOOGLE_KEY_SAVED, retryWithSavedKey);
  }, [googleError, retryGoogle]);

  useLayoutEffect(() => {
    if (!map || status !== 'ready' || !googleActive) return;
    const original = {
      pitchLimit: map.getMaxPitch(),
      rotate: map.dragRotate.isEnabled(),
      touchRotate: map.touchZoomRotate.isEnabled(),
    };
    map.stop();
    map.jumpTo({ pitch: 0, bearing: 0 });
    map.setMaxPitch(0);
    map.dragRotate.disable();
    map.keyboard.disableRotation();
    if (original.touchRotate) map.touchZoomRotate.disableRotation();
    return () => {
      if (!map.getStyle()) return;
      map.setMaxPitch(original.pitchLimit);
      map.keyboard.enableRotation();
      if (original.rotate) map.dragRotate.enable();
      if (original.touchRotate) map.touchZoomRotate.enableRotation();
    };
  }, [map, status, googleActive]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    const data = layer?.collection ?? EMPTY_LAYER;
    map.getSource('aleph-osm').setData(data);
    const visibility = data.features.length ? 'visible' : 'none';
    map.setLayoutProperty('aleph-buildings', 'visibility', visibility);
    map.setLayoutProperty('aleph-roads', 'visibility', visibility);
  }, [map, status, layer]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    map.getSource('selected-area').setData(displayedArea ? areaFeature(displayedArea) : EMPTY_LAYER);
  }, [map, status, displayedArea]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    map.getSource('survey-boundary').setData(surveyBoundary ? areaFeature(surveyBoundary) : EMPTY_LAYER);
  }, [map, status, surveyBoundary]);

  useEffect(() => {
    if (map && status === 'ready') map.getSource('survey-coverage').setData(surveyCoverage ?? EMPTY_LAYER);
  }, [map, status, surveyCoverage]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    if (searchRange) map.removeFeatureState({ source: SEARCH_RANGE });
    const boundary = searchRange?.boundary && { type: 'Feature', geometry: searchRange.boundary, properties: { kind: 'boundary' } };
    const features = searchRange?.geometry?.features ?? [];
    map.getSource(SEARCH_RANGE).setData(boundary && !surveyBoundary
      ? { type: 'FeatureCollection', features: [boundary, ...features] }
      : searchRange?.geometry ?? EMPTY_LAYER);
    const markers = features.filter(({ properties }) => ['label', 'review-label', 'reviewed-entrance', 'house-number'].includes(properties.kind))
      .map(({ geometry, properties }) => {
        const label = document.createElement(properties.kind === 'house-number' ? 'button' : 'span');
        label.className = 'survey-marker range-marker';
        label.textContent = properties.label;
        if (properties.kind === 'house-number') {
          label.type = 'button';
          label.dataset.state = properties.status === 'read' ? 'plate-read' : properties.status;
          label.setAttribute('aria-label', `选择 ${properties.label} 号`);
          label.addEventListener('click', (event) => {
            event.stopPropagation();
            pickCandidate(properties.candidateId);
          });
        } else if (properties.kind === 'reviewed-entrance') {
          label.dataset.state = 'frontage';
          label.setAttribute('aria-label', `${properties.label}，街景已对照，整户分界待核`);
          label.setAttribute('role', 'img');
        } else if (properties.kind === 'review-label') {
          label.dataset.state = 'unresolved';
          label.setAttribute('role', 'img');
          label.setAttribute('aria-label', properties.label);
        } else if (properties.label.startsWith('推测')) label.dataset.state = 'inferred';
        return new markerType.current({
          element: label,
          ...(properties.kind === 'reviewed-entrance' && { anchor: 'bottom', offset: [0, -5] }),
        }).setLngLat(geometry.coordinates).addTo(map);
      });
    return () => markers.forEach((marker) => marker.remove());
  }, [map, status, searchRange, surveyBoundary]);

  useEffect(() => {
    if (!map || status !== 'ready' || !searchRange?.rangeRevision || !selectedCandidate) return;
    const target = { source: SEARCH_RANGE, id: selectedCandidate };
    map.setFeatureState(target, { selected: true });
    return () => { if (map.getSource(SEARCH_RANGE)) map.removeFeatureState(target, 'selected'); };
  }, [map, status, searchRange, selectedCandidate]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    map.getSource(ADDRESS_FOOTPRINTS).setData(showingSaved ? EMPTY_LAYER : (addressFootprints ?? EMPTY_LAYER));
  }, [map, status, addressFootprints, showingSaved]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    const features = (savedAddresses ?? []).flatMap(({ id, footprint }) => footprint ? [{
      type: 'Feature', geometry: footprint, properties: { houseId: id, active: id === savedAddressId },
    }] : []);
    map.getSource(SAVED_ADDRESS_FOOTPRINTS).setData({ type: 'FeatureCollection', features });
    for (const layer of [SAVED_ADDRESS_FILL, SAVED_ADDRESS_EDGE]) {
      map.setLayoutProperty(layer, 'visibility', features.length ? 'visible' : 'none');
    }
  }, [map, status, savedAddresses, savedAddressId]);

  useEffect(() => {
    const Marker = markerType.current;
    if (!map || status !== 'ready' || !Marker || !savedAddresses?.length) return;
    const elements = new Map();
    const markers = savedAddresses.flatMap(({ id, entrance, mapPoint, houseNumber, plateText, street }) => {
      if (!mapPoint) return [];
      const button = document.createElement('button');
      button.type = 'button';
      button.className = entrance ? 'saved-map-number' : 'saved-map-number saved-map-estimate';
      button.textContent = entrance ? (plateText ?? houseNumber) : `已存 ${plateText ?? houseNumber}`;
      const location = entrance ? '已存门牌' : '临街位置估算';
      const label = `${location} ${plateText ?? houseNumber} ${street}`;
      button.setAttribute('aria-label', label);
      if (!entrance) button.title = label;
      button.onclick = (event) => {
        event.stopPropagation();
        pickSavedAddress(id);
      };
      elements.set(id, button);
      return new Marker({ element: button }).setLngLat(mapPoint).addTo(map);
    });
    savedMarkers.current = elements;
    return () => {
      markers.forEach((marker) => marker.remove());
      savedMarkers.current = new Map();
    };
  }, [map, status, savedAddresses]);

  useEffect(() => {
    for (const [id, button] of savedMarkers.current) button.setAttribute('aria-pressed', String(id === savedAddressId));
  }, [map, status, savedAddresses, savedAddressId]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    map.getSource(DOOR_ESTIMATE).setData(addressEstimate?.collection ?? EMPTY_LAYER);
    const Marker = markerType.current;
    const markers = (addressEstimate?.surveyGates ?? []).map((door) => {
      const element = document.createElement('span');
      element.className = 'survey-marker';
      element.dataset.state = door.status;
      element.textContent = door.literal ?? door.number;
      element.title = door.status === 'inferred' ? `推测 · 同侧 ${door.neighbors.join(' 和 ')} 号之间共 ${door.between ?? 1} 户` : '已核对门口';
      return new Marker({ element }).setLngLat(door.point).addTo(map);
    });
    return () => markers.forEach((marker) => marker.remove());
  }, [map, status, addressEstimate]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    map.setPaintProperty('selected-area-fill', 'fill-opacity', selectionOpacity);
  }, [map, status, selectionOpacity]);

  useEffect(() => {
    if (!map || status !== 'ready') return;
    const leftPanos = new Set(streetPoints?.filter(({ side, panoId }) => side === 'left' && panoId).map(({ panoId }) => panoId));
    const markers = streetPoints?.filter(({ side, panoId }) => side !== 'right' || !leftPanos.has(panoId));
    map.getSource(STREET_POINTS).setData(markers?.length ? {
      type: 'FeatureCollection',
      features: markers.map(({ coordinates, sequence }) => ({
        type: 'Feature', properties: { sequence }, geometry: { type: 'Point', coordinates },
      })),
    } : EMPTY_LAYER);
    map.setLayoutProperty(STREET_POINTS, 'visibility', markers?.length ? 'visible' : 'none');
  }, [map, status, streetPoints]);

  useLayoutEffect(() => {
    if (!map || status !== 'ready' || !satellite) return;
    const [south, west, north, east] = satellite.bounds;
    const bounds = [west, south, east, north];
    const root = `${window.location.origin}/api/aleph/captures/${encodeURIComponent(satellite.captureId)}`;
    const gl = map.getCanvas().getContext('webgl2');
    const maxTextureSize = Math.min(4096, gl?.getParameter(gl.MAX_TEXTURE_SIZE) ?? 2048);
    map.addSource(SATELLITE_LAYER, satelliteImage(satellite, maxTextureSize) ?? {
      type: 'raster', tileSize: 256, bounds, minzoom: satellite.minzoom, maxzoom: satellite.zoom,
      tiles: [`${root}/satellite/{z}/{x}/{y}`],
    });
    map.addLayer({
      id: SATELLITE_LAYER, type: 'raster', source: SATELLITE_LAYER,
      paint: { 'raster-fade-duration': 0 },
    }, map.getLayer(TERRAIN_SHADE) ? TERRAIN_SHADE : 'aleph-buildings');
    map.fitBounds(bounds, { padding: 70, maxZoom: 19, duration: 450 });
    return () => {
      if (!map.getStyle()) return;
      map.removeLayer(SATELLITE_LAYER);
      map.removeSource(SATELLITE_LAYER);
    };
  }, [map, status, satellite]);

  useLayoutEffect(() => {
    if (!map || status !== 'ready' || !terrainMode || !terrain) return;
    const [south, west, north, east] = terrain.bounds;
    const bounds = [west, south, east, north];
    const root = `${window.location.origin}/api/aleph/captures/${encodeURIComponent(terrain.captureId)}`;
    const tileset = {
      tileSize: 512, bounds, minzoom: terrain.minzoom, maxzoom: terrain.zoom, attribution: TERRAIN_ATTRIBUTION,
    };
    const relief = terrainMode === 'relief';
    const oldTerrain = map.getTerrain();
    const oldView = { pitch: map.getPitch(), bearing: map.getBearing() };

    map.addSource(TERRAIN_SHADE, { type: 'raster', tiles: [`${root}/hillshade/{z}/{x}/{y}`], ...tileset });
    map.addLayer({
      id: TERRAIN_SHADE, type: 'raster', source: TERRAIN_SHADE,
      paint: { 'raster-opacity': 0.8, 'raster-fade-duration': 0 },
    }, 'aleph-buildings');

    if (relief) {
      map.addSource(TERRAIN_DEM, {
        type: 'raster-dem', encoding: 'terrarium', tiles: [`${root}/dem/{z}/{x}/{y}`], ...tileset,
      });
      map.setTerrain({ source: TERRAIN_DEM, exaggeration: 1.4 });
    }
    map.fitBounds(bounds, { padding: 64, maxZoom: 17, duration: 450, pitch: relief ? 55 : 0, bearing: relief ? 25 : 0 });

    return () => {
      if (!map.getStyle()) return;
      if (relief) {
        if (map.getTerrain()?.source === TERRAIN_DEM) map.setTerrain(oldTerrain ?? null);
        map.removeSource(TERRAIN_DEM);
        map.jumpTo(oldView);
      }
      map.removeLayer(TERRAIN_SHADE);
      map.removeSource(TERRAIN_SHADE);
    };
  }, [map, status, terrain, terrainMode]);

  useLayoutEffect(() => {
    if (!map) return;
    if (preventScrollZoom) {
      map.stop();
      map.scrollZoom.disable();
    } else {
      map.scrollZoom.enable();
    }
  }, [map, preventScrollZoom]);

  const focusMap = useEffectEvent(() => {
    if (!map || showingSaved || searchRange) return;
    if (area && place) {
      map.fitBounds(areaBounds(area), { padding: 80, maxZoom: 19, duration: 0 });
    } else if (activeStreetFocus) {
      map.jumpTo({ center: activeStreetFocus.point, zoom: 19, pitch: 0, bearing: 0 });
    } else if (addressEstimate) {
      map.fitBounds(addressEstimate.bounds, { padding: 95, maxZoom: 19.5, duration: 0, pitch: 0, bearing: 0 });
    } else if (place) {
      map.jumpTo({ center: place.coordinate, zoom: place.zoom, pitch: 0, bearing: 0 });
    } else if (layer) {
      map.fitBounds(layer.bounds, { padding: 80, maxZoom: 18 });
    } else {
      map.easeTo({ center: DEFAULT_PLACE.coordinate, zoom: DEFAULT_PLACE.zoom, pitch: 0, bearing: 0 });
    }
  });

  useLayoutEffect(() => {
    focusMap();
  }, [focusRequest, map, place, activeStreetFocus]);

  const focusRange = useEffectEvent(() => {
    if (searchRange) fitSearchBounds(searchRange.bounds, searchRange.kind === 'address' ? 20 : 18.9, {
      wholeArea: searchRange.kind === 'locality',
      clearDock: Boolean(searchRange.satelliteScan),
    });
  });
  useLayoutEffect(() => {
    if (map && status === 'ready') focusRange();
  }, [map, status, rangeFocusKey]);

  useLayoutEffect(() => {
    if (mode === 'pan' || !map) return;
    map.stop();
    map.jumpTo({ bearing: 0, pitch: 0 });
  }, [mode, map]);

  return (
    <>
      {map && status === 'ready' && !googleError && terrainMode !== 'relief' ? (
        <GoogleSatelliteBasemap map={map} basemap={basemap} onReady={setGoogleReady} onError={setGoogleError} />
      ) : null}
      <div className="map-canvas" ref={container} aria-label="可交互地图" data-google-satellite={googleActive} />
      <span className="map-house-tooltip" ref={hoverTooltip} aria-hidden="true" hidden />
      {status === 'ready' && !googleActive && terrainMode !== 'relief' ? (
        <div className="map-notice">
          <p role="status">{googleError || '正在加载 Google 底图…'}</p>
          {googleError && getGoogleKey() && !needsGoogleReload(getGoogleKey()) ? (
            <button type="button" onClick={retryGoogle}>重试 Google 底图</button>
          ) : null}
        </div>
      ) : null}
      {satellite ? <span className="satellite-credit">卫星影像 © Google</span> : null}
      {mode === 'pan' && area && map && status === 'ready' ? (
        <AreaControls key={area.type} map={map} area={area} preview={areaPreview} onPreview={setAreaPreview} onResize={onAreaResize} onClear={onAreaClear}
          onCancelEdit={() => addressMapActions.current?.cancel?.()} />
      ) : null}
      {mode === 'rectangle' && map ? (
        <AreaSelection
          key={focusRequest}
          map={map}
          detailsOpen={detailsOpen}
          onBegin={onDrawStart}
          onSelect={onAreaSelect}
          onCancel={onCancelDrawing}
        />
      ) : null}
      {mode === 'polygon' && map ? (
        <PolygonSelection
          key={focusRequest}
          map={map}
          ready={status === 'ready'}
          detailsOpen={detailsOpen}
          onBegin={onDrawStart}
          onSelect={onAreaSelect}
          onCancel={onCancelDrawing}
        />
      ) : null}
      {frontageEdit && map && status === 'ready' ? (
        <FrontageEditor key={frontageEdit.id} map={map} Marker={markerType.current} draft={frontageEdit}
          onClose={onCancelFrontage} onSaved={onPartitionSaved} onPreviewCount={onPreviewCount} />
      ) : null}
      {status === 'loading' ? <p className="map-notice" role="status">正在加载底图…</p> : null}
      {status === 'error' ? (
        <div className="map-notice" role="status">
          <p>底图未能加载，请检查网络。</p>
        </div>
      ) : null}
    </>
  );
}
