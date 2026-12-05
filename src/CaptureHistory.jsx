import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { dashboardUrl, listCaptures } from './aleph.js';

const SOURCE_LABELS = {
  osm: 'OSM',
  terrain: '地形',
  streetview: '街景',
  satellite: '卫星',
  mesh: '3D 模型',
};
const STATE_LABELS = {
  complete: '已完成',
  running: '采集中',
  stopped: '已停止',
  interrupted: '已中断',
  failed: '采集失败',
  unreadable: '无法读取',
};
const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' });

function recordSummary(record) {
  const sources = Object.keys(record.stages ?? {}).map((id) => SOURCE_LABELS[id] ?? id);
  const [south, west, north, east] = record.bounds ?? [];
  if ([south, west, north, east].every(Number.isFinite)) {
    sources.push(`${((south + north) / 2).toFixed(4)}, ${((west + east) / 2).toFixed(4)}`);
  }
  return sources.join(' · ');
}

export default function CaptureHistory({ onLoad, onClose }) {
  const dialog = useRef(null);
  const [records, setRecords] = useState(null);
  const [error, setError] = useState('');

  useLayoutEffect(() => {
    dialog.current.showModal();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    listCaptures(controller.signal).then((result) => {
      if (!controller.signal.aborted) setRecords(result);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message || '无法读取 alamat 采集记录。');
    });
    return () => controller.abort();
  }, []);

  function open(record) {
    try {
      onLoad(record);
      dialog.current.close();
    } catch (failure) {
      setError(failure.message || '无法打开这条采集记录。');
    }
  }

  return (
    <dialog ref={dialog} className="capture-history" aria-labelledby="capture-history-title" onClose={onClose}>
      <header className="area-heading">
        <h2 id="capture-history-title">alamat 采集记录</h2>
        <button type="button" className="button icon-button" aria-label="关闭采集记录" onClick={() => dialog.current.close()}>
          <XIcon size={18} weight="bold" aria-hidden="true" />
        </button>
      </header>
      {error ? <p role="alert">{error}</p> : null}
      {!records && !error ? <p role="status">正在读取采集记录…</p> : null}
      {records?.length === 0 ? <p>还没有采集记录。</p> : null}
      {records?.length ? (
        <ul className="capture-history-list">
          {records.map((record) => {
            const time = Date.parse(record.started_at);
            return (
              <li key={record.id}>
                <button type="button" disabled={!record.polygon} onClick={() => open(record)}>
                  <span><strong>{Number.isFinite(time) ? dateFormat.format(time) : '采集记录'}</strong><small>{recordSummary(record)}</small></span>
                  <span>{STATE_LABELS[record.state] ?? record.state}</span>
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}
      <a className="aleph-dashboard-link" href={dashboardUrl} target="_blank" rel="noreferrer">打开采集控制台 ↗</a>
    </dialog>
  );
}
