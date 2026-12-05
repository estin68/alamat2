import { useEffect, useRef, useState } from 'react';
import { CrosshairSimpleIcon } from '@phosphor-icons/react/dist/csr/CrosshairSimple';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { boundsFromCorners } from './area.js';
import { useMapWheelZoom } from './useMapWheelZoom.js';

const INSTRUCTIONS = '按住拖动，松开完成框选';
const MIN_SIZE = 5;

function pointerPosition(event, surface) {
  const rect = surface.getBoundingClientRect();
  return [
    Math.max(0, Math.min(rect.width, event.clientX - rect.left)),
    Math.max(0, Math.min(rect.height, event.clientY - rect.top)),
  ];
}

export default function AreaSelection({ map, detailsOpen, onBegin, onSelect, onCancel }) {
  const surface = useRef(null);
  const start = useRef(null);
  const [draft, setDraft] = useState(null);
  const [message, setMessage] = useState(INSTRUCTIONS);

  useMapWheelZoom(map, surface, start);

  useEffect(() => {
    surface.current.focus({ preventScroll: true });
    return () => {
      start.current?.listeners.abort();
      start.current = null;
    };
  }, []);

  function begin(event) {
    if (event.button !== 0 || start.current || event.target.closest('button')) return;
    event.preventDefault();
    map.stop();
    const listeners = new AbortController();
    start.current = {
      id: event.pointerId,
      pointerType: event.pointerType,
      corner: pointerPosition(event, surface.current),
      dragging: false,
      listeners,
    };

    const options = { capture: true, signal: listeners.signal };
    window.addEventListener('pointermove', move, options);
    window.addEventListener('pointerup', finishPointer, options);
    window.addEventListener('pointercancel', cancelPointer, options);
    window.addEventListener('mouseup', finishMouse, options);
    window.addEventListener('blur', cancelGesture, { signal: listeners.signal });

    try {
      surface.current.setPointerCapture(event.pointerId);
    } catch {
      // Window listeners still track the gesture when capture is unavailable.
    }
  }

  function move(event) {
    const gesture = start.current;
    if (gesture?.id !== event.pointerId) return;
    const [x1, y1] = gesture.corner;
    const [x2, y2] = pointerPosition(event, surface.current);
    const width = Math.abs(x2 - x1);
    const height = Math.abs(y2 - y1);
    if (!gesture.dragging) {
      if (Math.max(width, height) < MIN_SIZE) return;
      gesture.dragging = true;
      setMessage(INSTRUCTIONS);
      onBegin();
    }
    setDraft({
      box: { left: Math.min(x1, x2), top: Math.min(y1, y2), width, height },
      cursor: { left: x2, top: y2 },
    });
  }

  function finishPointer(event) {
    if (start.current?.id === event.pointerId) finish(event);
  }

  function finishMouse(event) {
    if (start.current?.pointerType === 'mouse' && event.button === 0) finish(event);
  }

  function finish(event) {
    const gesture = start.current;
    const first = gesture.corner;
    const second = pointerPosition(event, surface.current);
    clearGesture();
    if (Math.abs(first[0] - second[0]) < MIN_SIZE || Math.abs(first[1] - second[1]) < MIN_SIZE) {
      if (gesture.dragging) setMessage('选区太小，请拖出一个更大的矩形。');
      return;
    }
    try {
      const bounds = boundsFromCorners(map.unproject(first), map.unproject(second));
      setMessage(INSTRUCTIONS);
      onSelect({ type: 'rectangle', bounds });
    } catch (error) {
      setMessage(error.message);
    }
  }

  function clearGesture() {
    start.current?.listeners.abort();
    start.current = null;
    setDraft(null);
  }

  function cancelPointer(event) {
    if (start.current?.id === event.pointerId) cancelGesture();
  }

  function cancelGesture() {
    clearGesture();
    setMessage(INSTRUCTIONS);
  }

  return (
    <div
      className="selection-surface"
      ref={surface}
      role="region"
      tabIndex={0}
      aria-label="地图框选区域"
      aria-describedby="selection-instructions"
      onPointerDown={begin}
      onKeyDown={(event) => { if (event.key === 'Escape') onCancel(); }}
    >
      <div className="selection-instructions" hidden={detailsOpen}>
        <p id="selection-instructions" role="status">{message}</p>
        <button type="button" className="button icon-button" aria-label="取消框选" title="取消框选 (Esc)" onClick={onCancel}>
          <XIcon size={16} weight="bold" aria-hidden="true" />
        </button>
      </div>
      {draft ? (
        <>
          <div className="selection-draft" aria-hidden="true" style={draft.box} />
          <CrosshairSimpleIcon size={30} weight="bold" className="selection-cursor" aria-hidden="true" style={draft.cursor} />
        </>
      ) : null}
    </div>
  );
}
