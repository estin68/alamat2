import { useEffect, useRef, useState } from 'react';
import { attachAddressPhoto, requestAddress } from './addressApi.js';
import { pauseReason } from './addressInvestigation.js';

const JPEG = /^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i;

export function hasFacadePhoto(facade) {
  return Array.isArray(facade?.photos) && facade.photos.length > 0 && facade.photos.every((photo) =>
    JPEG.test(photo?.image) && Array.isArray(photo.box) && photo.box.length === 4 && photo.box.every(Number.isFinite));
}

export function FacadePhoto({ photo, alt, closeup = false }) {
  if (closeup && JPEG.test(photo.detail)) return <img src={photo.detail} alt={alt} />;
  const [left, top, width, height] = photo.box.map((value) => `${value * 100}%`);
  return (
    <div className="facade-image">
      <img src={photo.image} alt={alt} />
      <span className="facade-plate" style={{ left, top, width, height }} aria-hidden="true" />
    </div>
  );
}

export function FacadeCredit({ photo, source }) {
  const credit = photo.credit;
  if (credit?.provider === 'panoramax') return <>
    <a href={`https://api.panoramax.xyz/?pic=${encodeURIComponent(credit.imageId)}`}
      target="_blank" rel="noreferrer">{credit.creator} · Panoramax</a>
    {' · '}
    <a href="https://creativecommons.org/licenses/by-sa/4.0/" target="_blank" rel="noreferrer">CC BY-SA 4.0</a>
    {' · 已裁切'}
  </>;
  if (credit?.provider !== 'kartaview') return photo.source ?? source;
  return <>
    <a href={`https://kartaview.org/details/${encodeURIComponent(credit.sequence)}/${encodeURIComponent(credit.index)}`}
      target="_blank" rel="noreferrer">© Grab and KartaView Contributors</a>
    {' · '}
    <a href="https://creativecommons.org/licenses/by-sa/4.0/" target="_blank" rel="noreferrer">CC BY-SA 4.0</a>
    {' · 已裁切'}
  </>;
}

function SearchPhotoUpload({ target, onSave }) {
  const picker = useRef(null);
  const pending = useRef(null);
  const [progress, setProgress] = useState('');
  const [busy, setBusy] = useState(false);
  const [permission, setPermission] = useState('');

  useEffect(() => () => pending.current?.abort(), [target]);

  async function upload(event) {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setProgress('正在读门牌…');
    try {
      const result = await attachAddressPhoto(file, { ...target, permission }, controller.signal);
      if (controller.signal.aborted) return;
      if (result.status === 'saved' && hasFacadePhoto(result.plate)) {
        onSave(target, result.plate);
      } else if (result.status === 'different_plate') {
        setProgress(`照片读到 ${result.literal}，与本次地址不符。`);
      } else if (result.status === 'archived') {
        setProgress('这张照片已归档，请上传当前门口的照片。');
      } else if (result.status === 'gate_changed') {
        setProgress('读号期间门口位置已更新，请重新核对照片。');
      } else {
        setProgress('两轮未读到一致的门牌，请换一张更清晰的照片。');
      }
    } catch (error) {
      if (!controller.signal.aborted) setProgress(error.message);
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        if (!controller.signal.aborted) setBusy(false);
      }
    }
  }

  return (
    <>
      <label className="entrance-source">照片来源
        <select value={permission} disabled={busy} onChange={(event) => setPermission(event.target.value)}>
          <option value="">选择来源</option>
          <option value="owned">自己拍摄的原图</option>
          <option value="licensed">已获准分析和展示的原图</option>
        </select>
      </label>
      <button type="button" className="button compact" disabled={busy || !permission} onClick={() => picker.current.click()}>上传门面照</button>
      <input type="file" ref={picker} accept="image/jpeg,image/png" aria-label="选择门面照" hidden onChange={upload} />
      {progress ? <span role="status">{progress}</span> : null}
    </>
  );
}

function SurveyPhotos({ jobId, number }) {
  const [evidence, setEvidence] = useState(null);
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);
  async function load() {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setEvidence({ status: 'loading' });
    try {
      const data = await requestAddress('investigate', { operation: 'survey-evidence', jobId, number }, controller.signal);
      if (!controller.signal.aborted) setEvidence(data);
    } catch {
      if (!controller.signal.aborted) setEvidence({ status: 'unavailable' });
    } finally {
      request.current = null;
    }
  }
  if (evidence?.facade) {
    const { literal, rawLiteral, photos } = evidence.facade;
    const label = rawLiteral ? `格式推定 ${literal} · 原读 ${rawLiteral}` : literal;
    return photos.map((photo, index) => <figure key={index}>
      <FacadePhoto photo={photo} closeup alt={`机位 ${index + 1} · ${label}`} />
      <figcaption>机位 {index + 1} · {label} · {photo.capturedAt} · {photo.credit}</figcaption>
    </figure>);
  }
  return <>
    <button type="button" className="button compact" onClick={load} disabled={evidence?.status === 'loading'}>
      {evidence?.status === 'loading' ? '正在读取实证…' : '查看门牌特写'}
    </button>
    {evidence?.status === 'paused' ? <span>{pauseReason(evidence.reason)}</span>
      : evidence?.status === 'imagery_changed' ? <span>该机位的影像已更新，原证据待重新核对。</span>
      : evidence?.status === 'unavailable' ? <span>暂时无法打开该机位的门牌特写。</span> : null}
  </>;
}

export default function AddressEvidence({ result, searching, onOpen, onSave }) {
  const { facade, verified, point, photoTarget, suggestedView, streetReview, streetRead, corroboratingRead,
    inferredRange, neighborReadings = [] } = result;
  const hasPhoto = hasFacadePhoto(facade);
  const title = hasPhoto ? verified ? '实物门牌证据' : '门牌照片 · 位置待核对'
    : corroboratingRead ? `实读 ${streetRead.literal} · 两个街景视角已对准`
      : result.rawLiteral && !verified ? `格式推定 ${result.observedLiteral} · 原读 ${result.rawLiteral}`
      : result.surveyJob ? verified ? '已核对门口 · 可查看实证' : `实读 ${result.observedLiteral ?? result.houseNumber} · 门口待核对`
      : verified ? '已核对门口 · 暂无门牌照片'
      : streetRead ? `实读 ${streetRead.literal} · 入口待核对`
        : inferredRange ? `推定 ${result.houseNumber} · 同侧 ${inferredRange.join(' 和 ')} 号之间`
          : searching ? '正在查找门牌照片' : '实物门牌待核对';
  const appearance = facade?.appearance;
  const hint = appearance?.recognitionHintZh ?? appearance?.recognitionHint ?? streetReview?.description
    ?? [appearance?.wallColor, appearance?.doorStyle, appearance?.plateLocation, ...(appearance?.features ?? [])].filter(Boolean).join(' · ');
  const photo = hasPhoto ? facade.photos[0] : null;
  const recorded = photo?.capturedAt ?? facade?.receivedAt;
  return (
    <details className="entrance-profile">
      <summary>
        <span><strong>{hasPhoto || verified || streetReview ? '怎么认门' : '核对门牌'}</strong><span>{hint || title}</span></span>
        {photo ? <img src={photo.image} alt="临街门面" loading="lazy" /> : null}
      </summary>
      <section className="search-evidence" aria-label="门牌证据" data-state={hasPhoto || verified ? 'evidence' : 'pending'}>
        {result.surveyJob ? <SurveyPhotos key={`${result.surveyJob}:${result.houseNumber}`} jobId={result.surveyJob} number={result.houseNumber} /> : null}
        {photo && facade.literal ? <strong>{`${facade.literal} · ${title}`}</strong> : null}
        {result.viewpoint && !suggestedView && !streetReview && !streetRead ? <span>街景视角已对照</span> : null}
        {streetRead ? <button type="button" className="search-proof-photo" aria-label={corroboratingRead ? '看两个门牌视角' : '放大实读门牌'} onClick={() => onOpen(result)}>
          <img src={streetRead.detail} alt={`街景实读 ${streetRead.literal}`} />
        </button> : null}
        {neighborReadings.map(({ literal, detail }) => <figure key={literal}>
          <img src={detail} alt={`邻户门牌 ${literal}`} loading="lazy" />
          <figcaption>{literal} · 影像 © Google</figcaption>
        </figure>)}
        {appearance?.storeys ? <span>{appearance.storeys} 层</span> : null}
        {photo ? (
          <button type="button" className="search-proof-photo" aria-label="放大门牌照片" onClick={() => onOpen(result)}>
            <FacadePhoto photo={photo} alt="照片中的门牌局部" closeup />
          </button>
        ) : null}
        {photo ? <span className="search-proof-meta"><span><FacadeCredit photo={photo} source={facade.source} /></span>{recorded ? (
          <> · {photo.capturedAt ? '拍摄' : '上传'} <time dateTime={recorded}>{recorded.slice(0, 10)}</time></>
        ) : null}</span> : null}
        {result.approachStreet ? <span>进路 {result.approachStreet}</span> : null}
        {point ? (
          <button type="button" className="button compact" onClick={() => onOpen({ ...result, preferStreet: true })}>
            {suggestedView ? '打开建议的街景' : result.viewpoint ? '查看同一门面的街景' : verified ? '查看门口附近街景' : '查看候选街景'}
          </button>
        ) : null}
        {!searching && photoTarget && onSave ? <SearchPhotoUpload key={photoTarget.address} target={photoTarget} onSave={onSave} /> : null}
      </section>
    </details>
  );
}
