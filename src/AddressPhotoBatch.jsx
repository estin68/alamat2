import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { pairHousePhotos, readHousePhoto, validatePhoto } from './addressApi.js';
import PhotoNumberEvidence from './PhotoNumberEvidence.jsx';

function PhotoThumbnail({ file }) {
  const preview = useRef(null);
  useEffect(() => {
    const url = URL.createObjectURL(file);
    preview.current.src = url;
    return () => URL.revokeObjectURL(url);
  }, [file]);
  return <img ref={preview} alt="" loading="lazy" />;
}

export default function AddressPhotoBatch({ houses, onRead, onClose }) {
  const dialog = useRef(null);
  const fileInput = useRef(null);
  const pending = useRef(null);
  const [files, setFiles] = useState([]);
  const [reverse, setReverse] = useState(false);
  const [results, setResults] = useState(new Map());
  const [reading, setReading] = useState(false);
  const [error, setError] = useState('');
  const pairs = pairHousePhotos(houses, files, reverse);
  const unread = pairs.filter(({ house }) => !house.number && !results.has(house.id));
  const failed = pairs.filter(({ house }) => results.get(house.id)?.error);
  const countMismatch = files.length > 0 && files.length !== houses.length;
  const completed = pairs.length > 0 && !unread.length && !failed.length && !reading;

  useLayoutEffect(() => {
    dialog.current.showModal();
    return () => pending.current?.abort();
  }, []);

  function importFiles(event) {
    const chosen = Array.from(event.target.files);
    event.target.value = '';
    if (!chosen.length) return;
    setFiles([]);
    setResults(new Map());
    setError('');
    try {
      chosen.forEach(validatePhoto);
      setFiles(chosen);
    } catch (problem) {
      setError(problem.message);
    }
  }

  async function readPairs(queue) {
    if (pending.current || !queue.length) return;
    const controller = new AbortController();
    pending.current = controller;
    setReading(true);
    try {
      for (const { house, file } of queue) {
        let result;
        try {
          result = await readHousePhoto(file, controller.signal);
          if (controller.signal.aborted) return;
          onRead(house.id, result, file.name);
        } catch (problem) {
          if (controller.signal.aborted) return;
          result = { error: problem.message };
        }
        setResults((previous) => new Map(previous).set(house.id, result));
      }
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setReading(false);
    }
  }

  return (
    <dialog ref={dialog} className="address-batch-dialog" aria-labelledby="address-batch-title"
      onCancel={() => pending.current?.abort()}
      onClose={() => {
        pending.current?.abort();
        onClose();
      }}>
      <h2 id="address-batch-title">批量读门牌</h2>
      <p>选择沿路顺序拍摄、可用于读号的每户一张门面照。照片按文件名排列。</p>
      <button type="button" className="button address-photo-picker" disabled={reading}
        onClick={() => fileInput.current.click()}>{files.length ? '重新选择照片' : `选择 ${houses.length} 张门面照`}</button>
      <input ref={fileInput} type="file" accept="image/jpeg,image/png" multiple hidden onChange={importFiles} />
      {error ? <p className="address-error" role="alert">{error}</p> : null}
      {countMismatch ? (
        <p className="address-error" role="alert">当前 {houses.length} 户，选了 {files.length} 张。请补齐整排照片后重选，或逐户上传已有照片。</p>
      ) : null}
      {pairs.length ? (
        <>
          <div className="address-batch-bar">
            <p role="status">{results.size ? `已处理 ${results.size} 张` : `已配对 ${pairs.length} 张。请核对照片和户位。`}</p>
            <button type="button" className="button compact" disabled={reading || results.size > 0}
              onClick={() => setReverse((value) => !value)}>反向配对</button>
          </div>
          <ol className="address-batch-list">
            {pairs.map(({ house, file }, index) => {
              const result = results.get(house.id);
              const candidate = result?.number;
              const status = house.number ? `已确认 ${house.number}`
                : result?.error ? '读号失败'
                  : candidate ? `候选 ${candidate} · 待核对`
                    : result?.candidates.length ? '有号码线索 · 待核对' : result ? '未读到' : '待读取';
              return (
                <li key={house.id}>
                  <PhotoThumbnail file={file} />
                  <span>第 {index + 1} 户<small title={file.name}>{file.name}</small></span>
                  <span className={result?.error ? 'address-error' : undefined} title={result?.error}>{status}</span>
                  <PhotoNumberEvidence candidates={result?.candidates} />
                </li>
              );
            })}
          </ol>
        </>
      ) : null}
      {failed.length ? <p className="address-error" role="status">{failed.length} 户读号失败。{results.get(failed[0].house.id).error}</p> : null}
      <div className="dialog-actions">
        <button type="button" className={completed ? 'button button-primary' : 'button'} onClick={() => {
          pending.current?.abort();
          dialog.current.close();
        }}>{reading ? '停止读号' : completed ? '完成' : '关闭'}</button>
        {!reading && failed.length ? (
          <button type="button" className="button" onClick={() => void readPairs(failed)}>重试失败的 {failed.length} 户</button>
        ) : null}
        {reading || unread.length > 0 ? (
          <button type="button" className="button button-primary" disabled={reading}
            onClick={() => void readPairs(unread)}>{reading ? '正在读号…' : '按此配对读号'}</button>
        ) : null}
      </div>
    </dialog>
  );
}
