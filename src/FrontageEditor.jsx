import { useEffect, useEffectEvent, useState } from 'react';
import PolygonSelection from './PolygonSelection.jsx';
import { requestAddress } from './addressApi.js';

const EMPTY = { type: 'FeatureCollection', features: [] };

function drawing(kind, type, coordinates) {
  return { type: 'Feature', geometry: { type, coordinates }, properties: { kind } };
}

export default function FrontageEditor({ map, Marker, draft, onClose, onSaved, onPreviewCount }) {
  const [vertices, setVertices] = useState(draft.vertices ?? []);
  const [history, setHistory] = useState([draft.dividers ?? []]);
  const dividers = history.at(-1);
  const [points, setPoints] = useState([]);
  const [adding, setAdding] = useState(!draft.vertices);
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const ready = preview?.dividers === dividers && preview.vertices === vertices;
  const count = ready ? preview.parts.length : null;

  useEffect(() => {
    onPreviewCount(count);
    return () => onPreviewCount(null);
  }, [count, onPreviewCount]);

  const addPoint = useEffectEvent(({ lngLat }) => {
    if (adding && !saving && vertices.length) {
      setPoints((previous) => previous.length < 64 ? [...previous, [lngLat.lng, lngLat.lat]] : previous);
      setError('');
    }
  });
  useEffect(() => {
    map.on('click', addPoint);
    return () => map.off('click', addPoint);
  }, [map]);

  useEffect(() => {
    if (!dividers.length) return;
    const controller = new AbortController();
    requestAddress('frontage-partition', { operation: 'preview', vertices, dividers }, controller.signal)
      .then(({ parts }) => {
        if (!controller.signal.aborted) setPreview({ dividers, vertices, parts });
      }).catch((failure) => {
        if (!controller.signal.aborted) setError(failure.message);
      });
    return () => controller.abort();
  }, [vertices, dividers]);

  useEffect(() => {
    if (!vertices.length) return;
    const features = [drawing('outline', 'Polygon', [[...vertices, vertices[0]]]),
      ...(ready ? preview.parts.map(({ type, coordinates }) => drawing('part', type, coordinates)) : []),
      ...dividers.map((line) => drawing('divider', 'LineString', line))];
    if (points.length > 1) features.push(drawing('pending', 'LineString', points));
    for (const point of points) features.push(drawing('point', 'Point', point));
    map.getSource('frontage-edit')?.setData({ type: 'FeatureCollection', features });
  }, [map, vertices, dividers, points, ready, preview]);

  useEffect(() => () => {
    if (map.getStyle()) map.getSource('frontage-edit')?.setData(EMPTY);
  }, [map]);

  const movePoint = useEffectEvent((lineIndex, pointIndex, lngLat) => {
    const updated = dividers.map((line, index) => index === lineIndex
      ? line.map((point, i) => i === pointIndex ? [lngLat.lng, lngLat.lat] : point) : line);
    setError('');
    setHistory((previous) => [...previous, updated]);
  });
  useEffect(() => {
    if (adding || saving) return;
    const markers = dividers.flatMap((line, lineIndex) => line.map((point, pointIndex) => {
      const element = document.createElement('span');
      element.className = 'frontage-handle';
      element.title = '拖动分界点';
      const marker = new Marker({ element, draggable: true }).setLngLat(point).addTo(map);
      marker.on('dragend', () => movePoint(lineIndex, pointIndex, marker.getLngLat()));
      return marker;
    }));
    return () => markers.forEach((marker) => marker.remove());
  }, [map, Marker, dividers, adding, saving]);

  function finishLine() {
    if (points.length < 2) return;
    setHistory((previous) => [...previous, [...dividers, points]]);
    setAdding(false);
    setPoints([]);
    setError('');
  }

  function undo() {
    setError('');
    if (points.length) setPoints((previous) => previous.slice(0, -1));
    else if (adding) setAdding(false);
    else setHistory((previous) => previous.slice(0, -1));
  }

  async function save() {
    if (!ready || adding || saving) return;
    setSaving(true);
    setError('');
    try {
      await requestAddress('frontage-partition', {
        operation: 'save', id: draft.id, revision: draft.revision,
        street: draft.street, vertices, dividers,
      }, AbortSignal.timeout(12000));
      await onSaved();
    } catch (failure) {
      setError(failure.message);
    } finally {
      setSaving(false);
    }
  }

  if (!vertices.length) {
    return <PolygonSelection map={map} ready onBegin={() => {}} onSelect={(area) => setVertices(area.vertices)}
      onCancel={onClose} instructions="沿同一排房子的前缘和后缘圈出外框。" completeLabel="完成房排外框" />;
  }

  return (
    <section className="polygon-tools frontage-editor" aria-label="逐户分界编辑器">
      <p role="status">
        {error || (adding ? '沿两户共用墙线点选两端，可加折点。'
          : ready ? `预览 ${preview.parts.length} 户 · 可拖动白点调整`
            : dividers.length ? '正在试切…' : '添加一条从外框穿过房排的分界线。')}
      </p>
      {adding
        ? <button type="button" className="button compact" disabled={points.length < 2} onClick={finishLine}>完成分界线</button>
        : <button type="button" className="button compact" disabled={saving || dividers.length >= 100} onClick={() => setAdding(true)}>添加分界线</button>}
      <button type="button" className="button compact" disabled={saving || (!adding && history.length < 2)} onClick={undo}>撤销</button>
      <button type="button" className="button button-primary compact" disabled={saving || !ready || adding} onClick={save}>
        {saving ? '保存中…' : '保存分界'}
      </button>
      <button type="button" className="button compact" disabled={saving} onClick={onClose}>退出</button>
    </section>
  );
}
