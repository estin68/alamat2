import { ui } from './workbenchLanguage.jsx';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { GOOGLE_AUTH_ERROR, loadGoogleMaps } from './googleMaps.js';
import { placeSurveyLabels } from './houseSurveyLabels.js';
import { boundaryStrokes, polygonPaths } from './surveyBoundaryGeometry.js';

const INITIAL = { lat: 2.7586, lng: 101.9344 };
const OUTLINE = '#ffe3a6';
const INK = '#352b1d';
const ORDER_LABEL_ZOOM = 20;

function strokePath(ctx, points, dashed = false) {
  if (points.length < 2) return;
  ctx.beginPath();
  ctx.moveTo(points[0].x, points[0].y);
  for (const point of points.slice(1)) ctx.lineTo(point.x, point.y);
  ctx.setLineDash(dashed ? [5, 5] : []);
  ctx.lineWidth = dashed ? 3.5 : 5;
  ctx.strokeStyle = '#352b1dc9';
  ctx.stroke();
  ctx.lineWidth = dashed ? 1.6 : 2.5;
  ctx.strokeStyle = OUTLINE;
  ctx.stroke();
  ctx.setLineDash([]);
}

function drawVertex(ctx, pixel, label, { first = false, pending = false, held = false } = {}) {
  ctx.beginPath();
  ctx.arc(pixel.x, pixel.y, first ? 11 : label ? 9 : 5, 0, Math.PI * 2);
  ctx.fillStyle = held ? '#77e9b8' : first || pending ? OUTLINE : '#fff6dc';
  ctx.fill();
  ctx.lineWidth = 1.7;
  ctx.strokeStyle = INK;
  ctx.stroke();
  if (!label) return;
  ctx.fillStyle = INK;
  ctx.font = '700 10px system-ui';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(String(label), pixel.x, pixel.y);
}

export default function HouseSurveyMap({ mapKey, basemap, activeArea, features, selectedPin, fitId, recordedItems = null,
  recordedFit = 0, showRecordNumbers = true, focus, tool, navigating, vertices, onVertices, onFinish, onPoint, onSelect, onReady, children }) {
  const surface = useRef(null), native = useRef(null), preview = useRef(null);
  const pointer = useRef(null), cursor = useRef(null), frame = useRef(0), handlers = useRef(null);
  const [google, setGoogle] = useState(null);
  const [error, setError] = useState('');
  const returnView = useRef(null);
  const lastFit = useRef(null);
  const viewingRecords = recordedItems !== null;
  const selectedHouse = features.find(item => item.selected && item.anchor);
  const selectedId = selectedHouse?.id, latitude = selectedHouse?.anchor.lat, longitude = selectedHouse?.anchor.lng;
  handlers.current = { tool, vertices, onSelect, onReady };

  function paint(projection) {
    const canvas = preview.current;
    const viewport = projection?.getProjection();
    if (!canvas || !viewport) return;
    const width = canvas.clientWidth, height = canvas.clientHeight;
    const scale = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(width * scale)) canvas.width = Math.round(width * scale);
    if (canvas.height !== Math.round(height * scale)) canvas.height = Math.round(height * scale);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    const { tool, vertices } = handlers.current;
    const held = pointer.current;
    const project = point => viewport.fromLatLngToContainerPixel(point);
    const pixels = vertices.map((point, index) => project(held?.index === index && held.end ? held.end : point));
    strokePath(ctx, pixels);
    const next = held ? (held.index < 0 ? held.point : null) : cursor.current;
    if (next && pixels.length) strokePath(ctx, [pixels.at(-1), project(next)], true);
    const closing = tool === 'frame' && next === vertices[0] && vertices.length >= 3;
    pixels.forEach((pixel, index) => drawVertex(ctx, pixel, tool === 'replace' || (tool === 'frame' && index === 0) ? index + 1 : null, {
      first: (tool === 'frame' || tool === 'replace') && index === 0,
      held: held?.index === index || (closing && index === 0),
    }));
    if (held && next) drawVertex(ctx, project(next), tool === 'replace' ? pixels.length + 1 : null, {
      first: tool === 'replace' && !pixels.length, pending: true,
    });
  }

  function queuePaint(projection) {
    if (!preview.current || frame.current) return;
    frame.current = requestAnimationFrame(() => {
      frame.current = 0;
      paint(projection);
    });
  }

  useEffect(() => {
    if (!mapKey) {
      setGoogle(null);
      setError('');
      return undefined;
    }
    let active = true;
    let authFailed = false;
    let projection;
    function auth(event) {
      authFailed = true;
      setError(event.detail);
      handlers.current.onReady(false);
    }
    window.addEventListener(GOOGLE_AUTH_ERROR, auth);
    loadGoogleMaps(mapKey).then(maps => {
      if (!active || authFailed) return;
      const map = new maps.Map(native.current, { center: INITIAL, zoom: 18, mapTypeId: 'hybrid',
        mapTypeControl: false, fullscreenControl: false, streetViewControl: true, clickableIcons: false, gestureHandling: 'greedy' });
      projection = new maps.OverlayView();
      projection.onAdd = () => {};
      projection.onRemove = () => {};
      projection.draw = () => {
        if (!authFailed) handlers.current.onReady(true);
        queuePaint(projection);
      };
      projection.setMap(map);
      setGoogle({ maps, map, projection });
      setError('');
    }).catch(err => { if (active) setError(err.message); });
    return () => {
      active = false;
      projection?.setMap(null);
      cancelAnimationFrame(frame.current);
      frame.current = 0;
      window.removeEventListener(GOOGLE_AUTH_ERROR, auth);
      handlers.current.onReady(false);
    };
  }, [mapKey]);

  useEffect(() => {
    if (google) google.map.setMapTypeId(basemap);
  }, [google, basemap]);

  useEffect(() => {
    if (!fitId) lastFit.current = null;
    if (!google || !fitId || viewingRecords) return;
    if (lastFit.current?.map === google.map && lastFit.current.id === fitId) return;
    const bounds = new google.maps.LatLngBounds();
    polygonPaths(activeArea).flat(2).forEach(point => bounds.extend(point));
    if (!bounds.isEmpty()) {
      lastFit.current = { map: google.map, id: fitId };
      google.map.fitBounds(bounds, 64);
    }
  }, [google, fitId, viewingRecords]);

  useEffect(() => {
    if (!google || !viewingRecords) return;
    const { map } = google;
    const center = map.getCenter(), zoom = map.getZoom();
    return () => { if (center && Number.isFinite(zoom)) map.moveCamera({ center, zoom }); };
  }, [google, viewingRecords]);

  useEffect(() => {
    if (!google || !recordedItems?.length) return;
    const { map, maps } = google;
    const chosen = recordedItems.find(item => item.id === selectedId);
    const bounds = new maps.LatLngBounds();
    for (const item of chosen ? [chosen] : recordedItems) {
      bounds.extend(item.anchor);
      polygonPaths(item.geometry).flat(2).forEach(point => bounds.extend(point));
    }
    if (bounds.getNorthEast().equals(bounds.getSouthWest())) map.moveCamera({ center: bounds.getCenter(), zoom: 20 });
    else map.fitBounds(bounds, 48);
  }, [google, recordedItems, selectedId, recordedFit]);

  useEffect(() => {
    if (!google || !focus || viewingRecords) return;
    if (focus.fromStory && !returnView.current) {
      returnView.current = { map: google.map, fitId, center: google.map.getCenter(), zoom: google.map.getZoom() };
    }
    google.map.panTo(focus.point);
    google.map.setZoom(20);
    if (!focus.gate) return;
    const ring = new google.maps.Marker({
      map: google.map, position: focus.point, clickable: false, zIndex: 1000, title: ui('本户入口', 'Entrance to this home'),
      icon: { path: google.maps.SymbolPath.CIRCLE, scale: 12, fillOpacity: 0,
        strokeColor: '#124e38', strokeWeight: 3 },
    });
    return () => ring.setMap(null);
  }, [google, focus, viewingRecords, fitId]);

  useEffect(() => {
    if (!google || viewingRecords) return;
    const map = google.map;
    if (!selectedId) {
      const saved = returnView.current;
      returnView.current = null;
      if (saved?.map === map && saved.fitId === fitId && saved.center) {
        map.moveCamera({ center: saved.center, ...(Number.isFinite(saved.zoom) && { zoom: saved.zoom }) });
      }
      return;
    }
    const bounds = map.getBounds();
    const point = { lat: latitude, lng: longitude };
    if (!bounds || bounds.contains(point)) return;
    if (window.matchMedia('(max-width: 690px)').matches && !returnView.current) {
      returnView.current = { map, fitId, center: map.getCenter() };
    }
    map.panTo(point);
  }, [google, fitId, selectedId, latitude, longitude, viewingRecords]);

  // Polls return fresh objects even when the same polygons and marker targets are still on screen.
  // Keep those Google overlays attached throughout a click or a drag between polls.
  const overlayData = useMemo(() => JSON.stringify([viewingRecords ? null : activeArea, features, selectedPin]), [activeArea, features, selectedPin, viewingRecords]);
  useEffect(() => {
    if (!google) return;
    const [area, items, pin] = JSON.parse(overlayData);
    const { map, maps, projection } = google;
    const overlays = [];
    const labels = [];
    const add = (Shape, options) => {
      const item = new Shape({ map, ...options });
      overlays.push(item);
      return item;
    };
    function addOutline(geometry, options, select) {
      for (const paths of polygonPaths(geometry)) {
        const polygon = add(maps.Polygon, { paths, ...options });
        if (select) polygon.addListener('click', select);
      }
    }
    if (area && tool !== 'frame') addOutline(area, { strokeColor: '#3de3a9', fillColor: '#1c8b62', fillOpacity: .07,
      strokeWeight: 2, clickable: false });
    const hasLiveOrders = items.some(item => item.order && !item.historical && !item.provisional && !item.issue);
    for (const item of items) {
      const candidate = item.issue === 'roof_candidate';
      const color = candidate ? '#ffd184' : item.kind === 'outline' ? '#79dbff' : item.kind === 'predicted' ? '#ffd184' : item.kind === 'partial' ? '#7fe1de' : item.kind === 'registered' ? '#b7c6ff'
        : item.roofReference ? '#bfd0d9' : item.issue || item.frontageReview ? '#ff9c79' : item.manual ? '#8abffb'
        : item.historical ? '#ffd184' : item.provisional ? '#a6c7d1' : '#50efb1';
      const clickable = !tool && !item.roofReference && (!item.preview || Boolean(item.order || item.issue || item.confirmedPlate));
      const select = clickable ? () => handlers.current.onSelect(item.id) : null;
      const uncertain = candidate ? polygonPaths(item.geometry).flatMap(rings => rings.map(ring => ring.map(p => [p.lng, p.lat]))) : item.uncertainEdges;
      const mixed = Boolean(uncertain?.length);
      addOutline(item.geometry, { strokeColor: item.selected ? '#fff' : color, strokeOpacity: mixed ? 0 : 1, fillColor: color, fillOpacity: item.roofReference ? 0 : item.selected ? .33 : viewingRecords ? .16 : .08,
        strokeWeight: item.roofReference ? 1 : item.selected ? 3.5 : viewingRecords ? 2 : 1.6, zIndex: item.selected ? 2 : item.roofReference ? 0 : 1, clickable }, select);
      if (mixed) for (const { path, dashed } of boundaryStrokes(item.geometry, uncertain)) {
        add(maps.Polyline, { path, clickable: false, zIndex: item.selected ? 4 : 2,
          strokeColor: item.selected ? '#fff' : color, strokeWeight: item.selected ? 3 : 1.8, strokeOpacity: dashed ? 0 : 1,
          ...(dashed ? { icons: [{ icon: { path: 'M 0,-1 0,1', strokeColor: item.selected ? '#fff' : item.boundaryStatus || viewingRecords ? color : '#ffe2a2', strokeOpacity: 1, scale: 1.7 }, repeat: '7px' }] } : {}) });
      }
      if (item.anchor && (viewingRecords ? item.plate && showRecordNumbers : item.confirmedPlate || (item.order && (!item.historical || !hasLiveOrders)))) {
        const registered = item.kind === 'registered';
        const plate = item.confirmedPlate;
        const partial = !plate && item.visiblePrefix;
        const prediction = !plate && !partial && item.predictedPlate;
        const markerText = plate || (partial ? `${partial}…` : prediction ? `≈${prediction}` : '');
        const doorNumber = registered ? ui(`登记门牌 ${plate}`, `Registered number ${plate}`) : plate ? ui(`已确认门牌 ${plate}`, `Confirmed number ${plate}`) : partial ? ui(`门牌部分读清 ${partial}…`, `Partial number ${partial}…`) : prediction ? ui(`推测门牌 ${prediction}`, `Estimated number ${prediction}`) : '';
        const source = item.savedConfirmation || (item.historical && !item.manual) ? ui('已存记录 · ', 'Saved record · ') : '';
        const title = item.kind ? [doorNumber, item.street].filter(Boolean).join(' · ')
          : `${source}${item.order ? ui(`第 ${item.order} ${item.manual ? '段 · 手动分界' : '户'}`, `${item.manual ? 'Manual section' : 'House'} ${item.order}`) : ''}${item.order && doorNumber ? ' · ' : ''}${doorNumber}${item.frontageReview ? ui(' · 临街边界待复核', ' · Frontage boundary needs review') : ''}`;
        const radius = markerText ? Math.max(15, Math.ceil(markerText.length * 4 + 6)) : 11;
        const icon = markerText ? {
          path: `M${7 - radius} -10 H${radius - 7} Q${radius} -10 ${radius} -3 V3 Q${radius} 10 ${radius - 7} 10 H${7 - radius} Q${-radius} 10 ${-radius} 3 V-3 Q${-radius} -10 ${7 - radius} -10 Z`,
          fillColor: prediction ? '#fff0c9' : partial ? '#e1f4f3' : registered ? '#405382' : '#125e48', fillOpacity: 1,
          strokeColor: prediction ? '#a97631' : partial ? '#236e6b' : '#fff', strokeWeight: 1.5, scale: 1,
        } : { path: maps.SymbolPath.CIRCLE, fillColor: item.frontageReview ? '#ffdfd3' : '#f9fbf6', fillOpacity: 1,
          strokeColor: item.frontageReview ? '#8a412a' : '#186247', strokeWeight: 1.6, scale: 11 };
        if (item.selected) {
          icon.strokeWeight = 3;
          icon.strokeColor = '#fff';
        }
        const label = add(maps.Marker, { map: null, position: item.anchor, title, clickable, ...(item.selected ? { zIndex: 10000 } : {}),
          label: markerText ? { text: markerText, fontSize: '13px', fontWeight: '700', color: prediction ? '#633b0a' : partial ? '#175451' : '#fff' }
            : { text: String(item.order), fontSize: '11px', fontWeight: '600' }, icon });
        if (select) label.addListener('click', select);
        labels.push({ id: item.id, label, anchor: label.getPosition(), address: Boolean(markerText), radius,
          selected: Boolean(item.selected), lineColor: prediction ? '#ffce71' : '#80e8bc' });
      } else if (viewingRecords && !item.geometry && item.anchor) {
        const dot = add(maps.Marker, { position: item.anchor, title: ui('已记录入口点', 'Recorded entrance'), clickable,
          icon: { path: maps.SymbolPath.CIRCLE, fillColor: color, fillOpacity: 1, strokeColor: '#fff', strokeWeight: 2, scale: 6 } });
        if (select) dot.addListener('click', select);
      }
      if (item.primary) {
        const marker = add(maps.Marker, { position: item.primary, title: item.boundaryStatus ? ui('已拍到的大门', 'Gate photographed') : ui('到达点', 'Arrival point'), clickable: Boolean(select),
        icon: { path: maps.SymbolPath.CIRCLE, fillColor: '#50efb1', fillOpacity: 1, strokeColor: '#174238', strokeWeight: 1.4, scale: 4 } });
        if (select) marker.addListener('click', select);
      }
    }
    if (pin) add(maps.Marker, { position: pin, title: ui('人工标记到达点', 'Manually marked arrival point'), clickable: false });
    function layoutLabels() {
      if (!surface.current) return;
      const view = projection.getProjection();
      const { clientWidth, clientHeight } = surface.current;
      const detail = (map.getZoom() ?? 0) >= ORDER_LABEL_ZOOM;
      const pixels = [];
      for (const entry of labels) {
        entry.pixel = detail || entry.selected || entry.address ? view?.fromLatLngToContainerPixel(entry.anchor) : null;
        if (entry.pixel) pixels.push({ ...entry, x: entry.pixel.x, y: entry.pixel.y });
      }
      const visible = placeSurveyLabels(pixels, clientWidth, clientHeight);
      for (const entry of labels) {
        const { id, label, anchor, pixel } = entry;
        const point = visible.get(id);
        const offset = point && Math.hypot(point.x - pixel.x, point.y - pixel.y) > 1;
        if (point) {
          const destination = offset ? view.fromContainerPixelToLatLng(new maps.Point(point.x, point.y)) : anchor;
          if (!label.getPosition()?.equals(destination)) label.setPosition(destination);
          if (offset) {
            if (!entry.leader) entry.leader = add(maps.Polyline, { map: null, clickable: false,
              strokeColor: entry.lineColor, strokeWeight: 2, zIndex: 3 });
            entry.leader.setPath([anchor, destination]);
          }
        }
        if (entry.leader && Boolean(entry.leader.getMap()) !== Boolean(offset)) entry.leader.setMap(offset ? map : null);
        if (Boolean(label.getMap()) !== Boolean(point)) label.setMap(point ? map : null);
      }
    }
    let layoutFrame = 0;
    function queueLayout() {
      if (!layoutFrame) layoutFrame = requestAnimationFrame(() => { layoutFrame = 0; layoutLabels(); });
    }
    const idle = map.addListener('idle', queueLayout);
    const bounds = map.addListener('bounds_changed', queueLayout);
    const resize = new ResizeObserver(queueLayout);
    resize.observe(surface.current);
    layoutLabels();
    return () => {
      idle.remove();
      bounds.remove();
      resize.disconnect();
      cancelAnimationFrame(layoutFrame);
      overlays.forEach(item => { maps.event.clearInstanceListeners(item); item.setMap(null); });
    };
  }, [google, overlayData, tool, viewingRecords, showRecordNumbers]);

  useLayoutEffect(() => {
    pointer.current = null;
    cursor.current = null;
  }, [google, tool, navigating]);

  useLayoutEffect(() => { paint(google?.projection); }, [google, tool, navigating, vertices]);

  useEffect(() => {
    if (!google || !tool) return undefined;
    const observer = new ResizeObserver(() => queuePaint(google.projection));
    observer.observe(surface.current);
    return () => observer.disconnect();
  }, [google, tool]);

  function pixelAt(event) {
    const bounds = surface.current.getBoundingClientRect();
    const x = Math.max(0, Math.min(bounds.width, event.clientX - bounds.left));
    const y = Math.max(0, Math.min(bounds.height, event.clientY - bounds.top));
    return new google.maps.Point(x, y);
  }

  function mapPoint(pixel) {
    return google.projection.getProjection()?.fromContainerPixelToLatLng(pixel)?.toJSON();
  }

  function nearStart(pixel, pointerType) {
    if (vertices.length < 3) return false;
    const start = google.projection.getProjection()?.fromLatLngToContainerPixel(vertices[0]);
    return start && Math.hypot(pixel.x - start.x, pixel.y - start.y) <= (pointerType === 'touch' ? 22 : 14);
  }

  function vertexAt(pixel, touch) {
    const projection = google.projection.getProjection();
    let closest = -1, distance = Infinity;
    vertices.forEach((vertex, index) => {
      const at = projection?.fromLatLngToContainerPixel(vertex);
      const gap = at ? Math.hypot(at.x - pixel.x, at.y - pixel.y) : Infinity;
      const radius = touch ? 15 : index === 0 ? 11 : 9;
      if (gap <= radius && gap < distance) { distance = gap; closest = index; }
    });
    return closest;
  }

  function down(event) {
    if (!event.isPrimary || event.button !== 0) return;
    const pixel = pixelAt(event);
    if (tool === 'frame' && nearStart(pixel, event.pointerType)) {
      onFinish();
      return;
    }
    const point = mapPoint(pixel);
    if (!point) return;
    event.currentTarget.focus({ preventScroll: true });
    if (tool === 'frame' || tool === 'dividers') {
      cursor.current = null;
      onVertices([...vertices, point]);
      return;
    }
    event.currentTarget.setPointerCapture(event.pointerId);
    const index = tool === 'replace' ? vertexAt(pixel, event.pointerType === 'touch') : -1;
    pointer.current = { point, pixel, index, id: event.pointerId };
    paint(google.projection);
  }

  function move(event) {
    if (!event.isPrimary || (tool === 'frame' && event.pointerType === 'touch')) return;
    const pixel = pixelAt(event);
    const point = mapPoint(pixel);
    if (!point) return;
    const start = pointer.current;
    if (start?.id === event.pointerId) {
      const dragHandle = start.index >= 0 && (start.end || Math.hypot(pixel.x - start.pixel.x, pixel.y - start.pixel.y) >= 5);
      if (dragHandle) start.end = point;
    }
    if (event.pointerType !== 'touch') {
      cursor.current = tool === 'frame' && nearStart(pixel, event.pointerType) ? vertices[0] : point;
    }
    queuePaint(google.projection);
  }

  function endPointer(event) {
    if (pointer.current?.id !== event.pointerId) return;
    pointer.current = null;
    cursor.current = null;
    queuePaint(google.projection);
  }

  function up(event) {
    const start = pointer.current;
    if (start?.id !== event.pointerId) return;
    const pixel = pixelAt(event);
    const dx = Math.abs(pixel.x - start.pixel.x), dy = Math.abs(pixel.y - start.pixel.y);
    endPointer(event);
    if (start.index >= 0) {
      if (start.end || Math.hypot(dx, dy) >= 5) {
        const end = mapPoint(pixel);
        if (end) onVertices(vertices.map((point, index) => index === start.index ? end : point));
      } else if (start.index === 0 && vertices.length >= 3) onFinish();
      return;
    }
    if (tool === 'pin') onPoint(start.point);
    else onVertices([...vertices, start.point]);
  }

  function clearGuide() {
    cursor.current = null;
    queuePaint(google.projection);
  }

  return <div className="survey-map" ref={surface}>
    <div className="survey-map-layer" ref={native} />
    {google && tool && <canvas ref={preview} className="survey-map-preview" aria-hidden="true" />}
    {google && tool && !navigating && <div className="survey-map-input" data-testid="map-input" tabIndex={0}
      aria-label={tool === 'frame' ? ui('点选边界，点回起点闭合', 'Mark boundary points, then select the first to close') : ui('地图绘制区', 'Map drawing area')} onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerLeave={clearGuide}
      onPointerCancel={endPointer} onLostPointerCapture={endPointer} />}
    {error && <div className="map-error">
      <p role="alert">{error}</p>
      <a href="https://www.google.com/maps/search/?api=1&query=Taman%20Desa%20Temiang%2C%20Seremban%2C%20Malaysia"
        target="_blank" rel="noreferrer">{ui('在 Google Maps 查看 Temiang ↗', 'View Temiang in Google Maps ↗')}</a>
    </div>}
    {children}
  </div>;
}
