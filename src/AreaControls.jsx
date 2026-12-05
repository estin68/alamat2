import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { boundsFromCorners, polygonArea } from './area.js';
import { useMapWheelZoom } from './useMapWheelZoom.js';

const CORNERS = [
  { name: '左上角', left: true, top: true, cursor: 'nwse-resize' },
  { name: '右上角', left: false, top: true, cursor: 'nesw-resize' },
  { name: '左下角', left: true, top: false, cursor: 'nesw-resize' },
  { name: '右下角', left: false, top: false, cursor: 'nwse-resize' },
];
const ARROW_STEPS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

function cornerPosition([west, south, east, north], corner) {
  return [corner.left ? west : east, corner.top ? north : south];
}

function polygonClearAnchor(vertices, width, height) {
  let anchor = null;

  function consider(x, y) {
    if (!(x >= 0 && x <= width && y >= 0 && y <= height)) return;
    if (!anchor || x > anchor.x || (x === anchor.x && y < anchor.y)) anchor = { x, y };
  }

  for (const { x, y } of vertices) consider(x, y);
  if (anchor) return anchor;

  // A boundary can cross the viewport even when all of its vertices are offscreen.
  for (let index = 0; index < vertices.length; index += 1) {
    const start = vertices[index];
    const end = vertices[(index + 1) % vertices.length];
    const dx = end.x - start.x;
    const dy = end.y - start.y;

    if (dx) {
      for (const x of [0, width]) {
        const along = (x - start.x) / dx;
        if (along >= 0 && along <= 1) consider(x, start.y + along * dy);
      }
    }
    if (dy) {
      for (const y of [0, height]) {
        const along = (y - start.y) / dy;
        if (along >= 0 && along <= 1) consider(start.x + along * dx, y);
      }
    }
  }
  return anchor;
}

function adjustRectangle(bounds, corner, point) {
  const [west, south, east, north] = bounds;
  const [origin] = cornerPosition(bounds, corner);
  const longitude = point.lng - 360 * Math.round((point.lng - origin) / 360);
  const first = { lng: corner.left ? longitude : west, lat: corner.top ? south : point.lat };
  const second = { lng: corner.left ? east : longitude, lat: corner.top ? point.lat : north };
  if (first.lng >= second.lng || first.lat >= second.lat) return null;

  try {
    const updated = boundsFromCorners(first, second);
    return { type: 'rectangle', bounds: updated.some((value, index) => value !== bounds[index]) ? updated : bounds };
  } catch {
    return null;
  }
}

function gripCoordinates(area, grip) {
  return area.type === 'polygon' ? area.vertices[grip.index] : cornerPosition(area.bounds, grip);
}

function adjustArea(area, grip, point) {
  if (area.type === 'rectangle') {
    const next = adjustRectangle(area.bounds, grip, point);
    return next?.bounds === area.bounds ? area : next;
  }
  const adjusted = [point.lng, point.lat].map((value) => Math.round(value * 1_000_000) / 1_000_000);
  if (adjusted.every((value, axis) => value === area.vertices[grip.index][axis])) return area;
  try {
    return polygonArea(area.vertices.map((vertex, index) => index === grip.index ? adjusted : vertex));
  } catch {
    return null;
  }
}

export default function AreaControls({ map, area, preview, onPreview, onResize, onClear, onCancelEdit }) {
  const surface = useRef(null);
  const gesture = useRef(null);
  const [layout, setLayout] = useState(null);
  const displayedArea = preview ?? area;
  const cancelOrClear = useEffectEvent(() => {
    if (gesture.current) gesture.current.cancel();
    else if (!onCancelEdit()) onClear();
  });
  useMapWheelZoom(map, surface, gesture, { overButtons: true });

  useLayoutEffect(() => {
    function positionControls() {
      const { clientWidth, clientHeight } = map.getContainer();
      let positions = [];
      let anchor;
      if (displayedArea.type === 'polygon') {
        positions = displayedArea.vertices.map((vertex) => map.project(vertex));
        anchor = polygonClearAnchor(positions, clientWidth, clientHeight);
      } else {
        positions = CORNERS.map((corner) => map.project(cornerPosition(displayedArea.bounds, corner)));
        const overlapsViewport = positions.some(({ x }) => x >= 0) && positions.some(({ x }) => x <= clientWidth)
          && positions.some(({ y }) => y >= 0) && positions.some(({ y }) => y <= clientHeight);
        if (overlapsViewport) anchor = positions[1];
      }
      setLayout({
        positions,
        close: anchor ? {
          x: Math.max(17, Math.min(clientWidth - 17, anchor.x + 18)),
          y: Math.max(17, Math.min(clientHeight - 17, anchor.y - 18)),
        } : null,
      });
    }
    positionControls();
    map.on('move', positionControls);
    map.on('resize', positionControls);
    return () => {
      map.off('move', positionControls);
      map.off('resize', positionControls);
    };
  }, [map, displayedArea]);

  useEffect(() => {
    function handleEscape(event) {
      if (event.key !== 'Escape' || event.repeat || event.defaultPrevented || document.querySelector('dialog[open]')
        || event.target?.closest?.('input, textarea, select, [contenteditable]')) return;
      event.preventDefault();
      cancelOrClear();
    }
    window.addEventListener('keydown', handleEscape);
    return () => {
      window.removeEventListener('keydown', handleEscape);
      gesture.current?.cancel();
    };
  }, []);

  function beginResize(event, corner) {
    if (event.button !== 0 || gesture.current) return;
    event.preventDefault();
    const button = event.currentTarget;
    button.focus({ preventScroll: true });
    map.stop();
    const { pointerId, pointerType, clientX, clientY } = event;
    const origin = map.project(gripCoordinates(area, corner));
    const listeners = new AbortController();
    const options = { capture: true, signal: listeners.signal };
    let lastValid;

    function propose(input) {
      const dx = input.clientX - clientX;
      const dy = input.clientY - clientY;
      if (Math.hypot(dx, dy) < 2) return area;
      return adjustArea(area, corner, map.unproject([origin.x + dx, origin.y + dy]));
    }

    function cancel() {
      listeners.abort();
      gesture.current = null;
      if (button.hasPointerCapture(pointerId)) button.releasePointerCapture(pointerId);
      onPreview(null);
    }

    function finish(input) {
      const next = propose(input) ?? lastValid;
      cancel();
      if (next && next !== area) onResize(next);
    }

    gesture.current = { cancel };
    onPreview(area);
    window.addEventListener('pointermove', (input) => {
      if (input.pointerId !== pointerId) return;
      const next = propose(input);
      if (next) {
        lastValid = next;
        onPreview(next);
      }
    }, options);
    window.addEventListener('pointerup', (input) => { if (input.pointerId === pointerId) finish(input); }, options);
    window.addEventListener('pointercancel', (input) => { if (input.pointerId === pointerId) cancel(); }, options);
    window.addEventListener('mouseup', (input) => { if (pointerType === 'mouse' && input.button === 0) finish(input); }, options);
    window.addEventListener('blur', cancel, { signal: listeners.signal });
    try {
      button.setPointerCapture(pointerId);
    } catch {
      // The window listeners also handle a drag that leaves the resize button.
    }
  }

  function resizeWithKeyboard(event, corner) {
    const step = ARROW_STEPS[event.key];
    if (!step || gesture.current) return;
    event.preventDefault();
    event.stopPropagation();
    const distance = event.shiftKey ? 20 : 5;
    const { x, y } = map.project(gripCoordinates(area, corner));
    const next = adjustArea(area, corner, map.unproject([x + step[0] * distance, y + step[1] * distance]));
    if (next && next !== area) onResize(next);
  }

  const grips = area.type === 'rectangle' ? CORNERS : area.vertices.map((_, index) => ({
    index, name: `多边形顶点 ${index + 1}`, cursor: 'move',
  }));
  return (
    <div className="selected-area-controls" ref={surface} role="group" aria-label="选区编辑">
      {layout ? grips.map((corner, index) => (
        <button key={corner.name} type="button" className="area-resize-handle" aria-label={`调整${area.type === 'rectangle' ? '选框' : ''}${corner.name}`}
          title={`拖动${corner.name}调整选框`} style={{ left: layout.positions[index].x, top: layout.positions[index].y, cursor: corner.cursor }}
          onPointerDown={(event) => beginResize(event, corner)} onKeyDown={(event) => resizeWithKeyboard(event, corner)} />
      )) : null}
      {layout?.close ? (
        <button type="button" className="button icon-button area-clear-button" aria-label="清除地图选区" title="清除选区 (Esc)"
          style={{ left: layout.close.x, top: layout.close.y }} onClick={onClear}>
          <XIcon size={16} weight="bold" aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
}
