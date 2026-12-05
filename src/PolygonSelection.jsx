import { useEffect, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { MAX_POLYGON_POINTS, polygonArea } from './area.js';
import { useMapWheelZoom } from './useMapWheelZoom.js';

const EMPTY_DRAFT = { type: 'FeatureCollection', features: [] };
const CLOSING_RADIUS = 10;

function draftFeatures(points, cursor) {
  const features = points.map((coordinate, index) => ({
    type: 'Feature', properties: { first: index === 0 }, geometry: { type: 'Point', coordinates: coordinate },
  }));
  const line = cursor ? [...points, cursor] : points;
  if (line.length >= 2) {
    features.push({ type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: line } });
  }
  if (points.length >= 3) {
    features.push({ type: 'Feature', properties: {}, geometry: { type: 'Polygon', coordinates: [[...points, points[0]]] } });
  }
  return { type: 'FeatureCollection', features };
}

function pixelAt(event, surface) {
  const { left, top } = surface.getBoundingClientRect();
  return [event.clientX - left, event.clientY - top];
}

function mapPoint(map, pixel) {
  const { lng, lat } = map.unproject(pixel).wrap();
  return [lng, lat];
}

export default function PolygonSelection({ map, ready, detailsOpen, onBegin, onSelect, onCancel,
  instructions = '沿房屋边缘点击，至少标出 3 个点。', completeLabel = '完成范围' }) {
  const surface = useRef(null);
  const press = useRef(null);
  const [points, setPoints] = useState([]);
  const [cursor, setCursor] = useState(null);
  const [error, setError] = useState('');

  useMapWheelZoom(map, surface);

  useEffect(() => {
    surface.current.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    if (ready) map.getSource('polygon-draft')?.setData(draftFeatures(points, cursor));
  }, [map, ready, points, cursor]);

  useEffect(() => () => {
    if (map.getStyle()) map.getSource('polygon-draft')?.setData(EMPTY_DRAFT);
  }, [map]);

  function nearFirst(pixel) {
    if (points.length < 3) return false;
    const first = map.project(points[0]);
    return Math.hypot(first.x - pixel[0], first.y - pixel[1]) <= CLOSING_RADIUS;
  }

  function finish() {
    if (points.length < 3) return;
    try {
      const area = polygonArea(points);
      setPoints([]);
      setCursor(null);
      setError('');
      onSelect(area);
    } catch (failure) {
      setError(failure.message);
    }
  }

  function undo() {
    setPoints((previous) => previous.slice(0, -1));
    setCursor(null);
    setError('');
  }

  function begin(event) {
    if (event.button === 0 && !event.target.closest('button')) {
      press.current = { id: event.pointerId, pixel: pixelAt(event, surface.current) };
    }
  }

  function addPoint(event) {
    const start = press.current;
    press.current = null;
    if (start?.id !== event.pointerId || event.target.closest('button')) return;
    const pixel = pixelAt(event, surface.current);
    if (Math.hypot(start.pixel[0] - pixel[0], start.pixel[1] - pixel[1]) > 6) return;
    if (nearFirst(pixel)) {
      finish();
      return;
    }
    if (points.length >= MAX_POLYGON_POINTS) {
      setError('选区最多支持 1000 个边界点，请完成或撤销。');
      return;
    }
    const point = mapPoint(map, pixel);
    onBegin();
    setPoints((previous) => [...previous, point]);
    setCursor(null);
    setError('');
  }

  function handleKey(event) {
    if (event.key === 'Escape') onCancel();
    if (event.target !== surface.current) return;
    if (event.key === 'Enter') finish();
    if (event.key === 'Backspace') {
      event.preventDefault();
      undo();
    }
  }

  return (
    <div
      className="selection-surface"
      ref={surface}
      role="region"
      tabIndex={0}
      aria-label="地图多边形绘制"
      aria-describedby="polygon-instructions"
      onPointerDown={begin}
      onPointerUp={addPoint}
      onPointerCancel={() => { press.current = null; }}
      onPointerLeave={() => { press.current = null; setCursor(null); }}
      onPointerMove={(event) => {
        if (!points.length || event.pointerType === 'touch') return;
        const pixel = pixelAt(event, surface.current);
        setCursor(event.target.closest('button') ? null : nearFirst(pixel) ? points[0] : mapPoint(map, pixel));
      }}
      onKeyDown={handleKey}
    >
      <div className="polygon-tools" hidden={detailsOpen}>
        <p id="polygon-instructions" role="status">
          {error || (points.length ? `已添加 ${points.length} 个点` : instructions)}
        </p>
        <button type="button" className="button compact" onClick={undo} disabled={!points.length}>撤销一点</button>
        <button type="button" className="button button-primary compact" onClick={finish} disabled={points.length < 3}>{completeLabel}</button>
        <button type="button" className="button icon-button" aria-label="取消绘制" title="取消绘制" onClick={onCancel}>
          <XIcon size={18} weight="bold" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
