import { ui } from './appLanguage.js';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { CaretLeftIcon } from '@phosphor-icons/react/dist/csr/CaretLeft';
import { CaretRightIcon } from '@phosphor-icons/react/dist/csr/CaretRight';
import { MagnifyingGlassPlusIcon } from '@phosphor-icons/react/dist/csr/MagnifyingGlassPlus';
import { MinusIcon } from '@phosphor-icons/react/dist/csr/Minus';
import { PlusIcon } from '@phosphor-icons/react/dist/csr/Plus';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import './surveyPhotoViewer.css';

const FIT = { scale: 1, x: 0, y: 0 };
const MAX_ZOOM = 8;
const STEP = 1.4;
const PAN_KEYS = { ArrowLeft: [56, 0], ArrowRight: [-56, 0], ArrowUp: [0, 56], ArrowDown: [0, -56] };
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

function zoomAt(view, factor, x = 0, y = 0) {
  const scale = clamp(view.scale * factor, 1, MAX_ZOOM);
  const ratio = scale / view.scale;
  return { scale, x: x + (view.x - x) * ratio, y: y + (view.y - y) * ratio };
}

function gesture(points) {
  const [first, second] = points.values();
  return second
    ? { x: (first.x + second.x) / 2, y: (first.y + second.y) / 2,
        distance: Math.hypot(second.x - first.x, second.y - first.y) }
    : { ...first, distance: 0 };
}

export function SurveyPhotoViewer({ photos, index, src, onSelect, onClose }) {
  const currentPhoto = photos[index];
  const cropped = currentPhoto.crop === src;
  const title = cropped ? ui(`${currentPhoto.title} · 门牌特写`, `${currentPhoto.title} · House number close-up`) : currentPhoto.title;
  const hasGroup = photos.length > 1;
  const titleId = useId();
  const helpId = useId();
  const dialog = useRef(null);
  const stage = useRef(null);
  const photo = useRef(null);
  const pointers = useRef(new Map());
  const [view, setView] = useState(FIT);
  const [status, setStatus] = useState('loading');
  const ready = status === 'ready';

  const adjust = useCallback(operation => {
    if (!stage.current || !photo.current) return;
    const { clientWidth: width, clientHeight: height } = stage.current;
    const { naturalWidth, naturalHeight } = photo.current;
    if (!width || !height || !naturalWidth || !naturalHeight) return;
    const fit = Math.min(width / naturalWidth, height / naturalHeight);
    setView(previous => {
      const next = operation(previous);
      const limitX = Math.max(0, (naturalWidth * fit * next.scale - width) / 2);
      const limitY = Math.max(0, (naturalHeight * fit * next.scale - height) / 2);
      return { ...next, x: clamp(next.x, -limitX, limitX), y: clamp(next.y, -limitY, limitY) };
    });
  }, []);

  useLayoutEffect(() => {
    if (!dialog.current.open) dialog.current.showModal();
  }, []);

  useEffect(() => {
    const viewport = stage.current;
    function wheel(event) {
      event.preventDefault();
      if (!event.deltaY) return;
      const { left, top, width, height } = viewport.getBoundingClientRect();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? height : 1;
      const factor = Math.exp(-clamp(event.deltaY * unit, -240, 240) / 320);
      adjust(previous => zoomAt(previous, factor, event.clientX - left - width / 2, event.clientY - top - height / 2));
    }
    const resize = new ResizeObserver(() => adjust(previous => previous));
    resize.observe(viewport);
    viewport.addEventListener('wheel', wheel, { passive: false });
    return () => {
      resize.disconnect();
      viewport.removeEventListener('wheel', wheel);
    };
  }, [adjust]);

  function startGesture(event) {
    if (!ready || event.button !== 0 || pointers.current.size >= 2) return;
    pointers.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function moveGesture(event) {
    const active = pointers.current;
    if (!active.has(event.pointerId)) return;
    const before = gesture(active);
    active.set(event.pointerId, { x: event.clientX, y: event.clientY });
    const after = gesture(active);
    const { left, top, width, height } = event.currentTarget.getBoundingClientRect();
    adjust(previous => {
      const next = before.distance > 0
        ? zoomAt(previous, after.distance / before.distance, before.x - left - width / 2, before.y - top - height / 2)
        : previous;
      return { ...next, x: next.x + after.x - before.x, y: next.y + after.y - before.y };
    });
  }

  function endGesture(event) {
    pointers.current.delete(event.pointerId);
  }

  function show(nextSrc) {
    if (!nextSrc) return;
    pointers.current.clear();
    setView(FIT);
    setStatus('loading');
    onSelect(nextSrc);
  }

  function navigate(direction) {
    show(photos[index + direction]?.src);
  }

  function handleKey(event) {
    if (event.key === 'Escape') {
      event.stopPropagation();
      return;
    }
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (hasGroup && !event.shiftKey && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
      event.preventDefault();
      event.stopPropagation();
      navigate(event.key === 'ArrowLeft' ? -1 : 1);
      return;
    }
    if (!ready) return;
    const pan = PAN_KEYS[event.key];
    if (pan) adjust(previous => ({ ...previous, x: previous.x + pan[0], y: previous.y + pan[1] }));
    else if (event.key === '+' || event.key === '=') adjust(previous => zoomAt(previous, STEP));
    else if (event.key === '-') adjust(previous => zoomAt(previous, 1 / STEP));
    else if (event.key === '0') setView(FIT);
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  return <dialog ref={dialog} className="survey-photo-dialog" aria-labelledby={titleId} aria-describedby={helpId}
    onKeyDown={handleKey} onClose={onClose}>
    <header className="survey-photo-toolbar">
      <div className="survey-photo-caption">
        <h2 id={titleId}>{title}</h2>
        {hasGroup && <span className="survey-photo-count" aria-live="polite">{index + 1} / {photos.length}</span>}
      </div>
      <div className="survey-photo-controls" role="group" aria-label={ui('照片缩放', 'Photo zoom')}>
        <button type="button" aria-label={ui('缩小照片', 'Zoom out of photo')} title={ui('缩小', 'Zoom out')} disabled={!ready || view.scale <= 1}
          onClick={() => adjust(previous => zoomAt(previous, 1 / STEP))}><MinusIcon size={18} aria-hidden="true" /></button>
        <span className="survey-photo-scale">{Math.round(view.scale * 100)}%</span>
        <button type="button" aria-label={ui('放大照片', 'Zoom in on photo')} title={ui('放大', 'Zoom in')} disabled={!ready || view.scale >= MAX_ZOOM}
          onClick={() => adjust(previous => zoomAt(previous, STEP))}><PlusIcon size={18} aria-hidden="true" /></button>
        <button type="button" className="survey-photo-fit" disabled={!ready || view.scale === 1}
          onClick={() => setView(FIT)}>{ui('适应窗口', 'Fit to window')}</button>
      </div>
      <button type="button" className="survey-photo-close" autoFocus aria-label={ui('关闭照片', 'Close photo')}
        onClick={() => dialog.current.close()}><XIcon size={20} aria-hidden="true" /></button>
    </header>
    <div className="survey-photo-body">
      <div ref={stage} className="survey-photo-stage" data-zoomed={view.scale > 1} aria-label={ui('照片画面', 'Photo view')} role="group"
        onPointerDown={startGesture} onPointerMove={moveGesture} onPointerUp={endGesture}
        onPointerCancel={endGesture} onLostPointerCapture={endGesture}>
        <img key={src} ref={photo} src={src} alt={title} draggable={false} hidden={!ready}
          onLoad={() => setStatus('ready')} onError={() => setStatus('error')}
          style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }} />
        {ready && !cropped && <GatePosts posts={currentPhoto.posts}
          style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }} />}
        {!ready && <p role="status">{status === 'error' ? ui('照片无法加载', 'Could not load photo') : ui('正在加载原图…', 'Loading original…')}</p>}
      </div>
      {hasGroup && <>
        <button type="button" className="survey-photo-nav previous" aria-label={ui('上一张', 'Previous photo')} title={ui('上一张', 'Previous photo')}
          aria-keyshortcuts="ArrowLeft" aria-disabled={index === 0} onClick={() => navigate(-1)}>
          <CaretLeftIcon size={22} weight="bold" aria-hidden="true" />
        </button>
        <button type="button" className="survey-photo-nav next" aria-label={ui('下一张', 'Next photo')} title={ui('下一张', 'Next photo')}
          aria-keyshortcuts="ArrowRight" aria-disabled={index === photos.length - 1} onClick={() => navigate(1)}>
          <CaretRightIcon size={22} weight="bold" aria-hidden="true" />
        </button>
      </>}
    </div>
    <footer className="survey-photo-footer">
      <p id={helpId}><span className="photo-help-pointer">{ui('滚轮缩放 · 拖动查看', 'Scroll to zoom · Drag to pan')}{hasGroup && ui(' · ← → 切换照片', ' · ← → to change photos')}</span>
        <span className="photo-help-touch">{ui('双指缩放 · 滑动查看', 'Pinch to zoom · Swipe to pan')}</span></p>
      <div className="survey-photo-files">
        {currentPhoto.crop && <button type="button" className="subtle"
          onClick={() => show(cropped ? currentPhoto.src : currentPhoto.crop)}>
          {cropped ? ui('看拍摄原图', 'View original photo') : ui('看门牌特写', 'View house number close-up')}
        </button>}
        <a href={currentPhoto.original || currentPhoto.src} target="_blank" rel="noreferrer">{ui('打开原图 ↗', 'Open original ↗')}</a>
      </div>
    </footer>
  </dialog>;
}

export function GatePosts({ posts, style }) {
  if (!posts) return null;
  const [[x1, y1], [x2, y2]] = posts;
  const bracket = `M ${x1} ${y1 - 30} V ${y1} L ${x2} ${y2} V ${y2 - 30}`;
  return <svg className="survey-gate-posts" viewBox="0 0 1000 1000" style={style} aria-label={ui('本户两根门柱之间的入口', 'Entrance between this home’s gateposts')} role="img">
    <path d={bracket} fill="none" stroke="#17382f" strokeWidth="11" />
    <path d={bracket} fill="none" stroke="#76ffd1" strokeWidth="6" />
  </svg>;
}

export default function SurveyPhotoPreview({ src, label, onOpen, square = false, children }) {
  return <button type="button" className="shot-frame survey-photo-preview" aria-label={label}
    aria-haspopup="dialog" onClick={() => onOpen(src)}>
    <img src={src} alt="" loading="lazy" width={square ? 640 : undefined} height={square ? 640 : undefined} />
    {children}
    <span className="survey-photo-badge" aria-hidden="true"><MagnifyingGlassPlusIcon size={15} />{ui('放大', 'Zoom in')}</span>
  </button>;
}
