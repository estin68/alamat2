import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { Viewer } from '@photo-sphere-viewer/core';
import '@photo-sphere-viewer/core/index.css';

function SphereView({ url }) {
  const canvas = useRef(null);
  const viewer = useRef(null);
  const [failure, setFailure] = useState(null);
  const error = failure && (!failure.url || failure.url === url) ? failure.message : '';

  useEffect(() => {
    const container = canvas.current;
    try {
      viewer.current = new Viewer({
        container,
        navbar: ['zoom', 'move'],
        keyboard: 'always',
        loadingTxt: '正在加载全景…',
        lang: {
          zoom: '缩放', zoomIn: '放大', zoomOut: '缩小',
          moveLeft: '向左转', moveRight: '向右转', moveUp: '向上看', moveDown: '向下看',
          loadError: '全景加载失败',
        },
      });
    } catch {
      container.replaceChildren();
      setFailure({ message: '当前浏览器无法启动 360° 查看器，已显示展开图。' });
    }
    return () => {
      viewer.current?.destroy();
      viewer.current = null;
    };
  }, []);

  useEffect(() => {
    let closed = false;
    viewer.current?.setPanorama(url, { transition: false }).then((loaded) => {
      if (!closed && loaded) setFailure(null);
    }).catch(() => {
      if (!closed) setFailure({ url, message: '无法加载这张全景，请试试相邻点。' });
    });
    return () => { closed = true; };
  }, [url]);

  return (
    <>
      <div ref={canvas} className="street-panorama-canvas" role="region" aria-label="可拖动的 360° 全景" hidden={Boolean(error)} />
      {error ? <p className="street-panorama-error" role="status">{error}</p> : null}
      {error && !failure.url ? <img className="street-panorama-image" src={url} alt="街景全景展开图" /> : null}
    </>
  );
}

export default function StreetPanorama({ points, index, onSelect, onClose }) {
  const dialog = useRef(null);
  const point = points[index];
  const opposite = point.side && point.panoId
    ? points.find((photo) => photo.panoId === point.panoId && photo.side && photo.side !== point.side) : null;

  useLayoutEffect(() => {
    dialog.current.showModal();
  }, []);

  return (
    <dialog ref={dialog} className="street-panorama" aria-labelledby="street-panorama-title" onClose={onClose}>
      <header className="street-panorama-header">
        <div>
          <h2 id="street-panorama-title">{point.road || '采集街景'}</h2>
          <p>{[point.sphere ? '360° 全景' : point.side === 'left' ? '道路左侧' : point.side === 'right' ? '道路右侧' : '街景照片', point.date].filter(Boolean).join(' · ')}</p>
        </div>
        <button type="button" className="button icon-button" aria-label="关闭采集街景" onClick={() => dialog.current.close()}>
          <XIcon size={20} weight="bold" aria-hidden="true" />
        </button>
      </header>
      <div className="street-panorama-stage">
        {point.sphere ? <SphereView url={point.url} /> : <img className="street-panorama-image" src={point.url} alt={point.road || '采集街景'} />}
        <span className="street-panorama-credit">街景 © Google</span>
      </div>
      <footer className="street-panorama-footer" aria-label="街景点导航">
        <button type="button" className="button compact" disabled={index === 0} onClick={() => onSelect(points[index - 1].sequence)}>
          {point.sphere ? '上一点' : '上一张'}
        </button>
        <p role="status">{index + 1} / {points.length}</p>
        <button type="button" className="button compact" disabled={index === points.length - 1} onClick={() => onSelect(points[index + 1].sequence)}>
          {point.sphere ? '下一点' : '下一张'}
        </button>
        {opposite ? <button type="button" className="button compact" onClick={() => onSelect(opposite.sequence)}>
          {point.side === 'left' ? '看道路右侧' : '看道路左侧'}
        </button> : null}
      </footer>
    </dialog>
  );
}
