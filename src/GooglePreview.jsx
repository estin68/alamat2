import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { areaBounds, areaFeature } from './area.js';
import { GOOGLE_AUTH_ERROR, getGoogleKey, loadGoogleMaps, needsGoogleReload, saveGoogleKey, streetViewImageUrl } from './googleMaps.js';
import GoogleStreetExplorer from './GoogleStreetExplorer.jsx';
import { readStreetFrame, requestAddress } from './addressApi.js';
import { FacadeCredit, FacadePhoto, hasFacadePhoto } from './AddressEvidence.jsx';

function previewGeometry(area, point) {
  if (!area) return { center: point, diagonal: 0 };

  const [west, south, east, north] = areaBounds(area);
  const center = { lat: (south + north) / 2, lng: (west + east) / 2 };
  const width = (east - west) * 111_320 * Math.cos(center.lat * Math.PI / 180);
  const diagonal = Math.hypot(width, (north - south) * 111_320);
  const [ring] = areaFeature(area).geometry.coordinates;
  return { center, diagonal, bounds: { west, south, east, north }, path: ring.map(([lng, lat]) => ({ lat, lng })) };
}

function publicPreviewUrl(view, { lat, lng, pano, heading, pitch }) {
  if (view === '3d') {
    return 'https://goo.gle/3d-area-explorer-admin';
  }
  const url = new URL('https://www.google.com/maps/@');
  const point = `${lat},${lng}`;
  url.search = new URLSearchParams({ api: 1, map_action: 'pano', viewpoint: point,
    ...(pano && { pano }), ...(Number.isFinite(heading) && { heading }), ...(Number.isFinite(pitch) && { pitch }) });
  return url.href;
}

function PhotorealisticViewport({ geometry, apiKey, onChangeKey }) {
  const host = useRef(null);
  const [status, setStatus] = useState({ loading: true });

  useEffect(() => {
    const container = host.current;
    let cancelled = false;
    let cleanup;
    let authFailed = false;

    function authError(event) {
      authFailed = true;
      setStatus({ error: event.detail });
    }
    window.addEventListener(GOOGLE_AUTH_ERROR, authError);

    async function show() {
      const sdk = await loadGoogleMaps(apiKey);
      if (cancelled || authFailed) return;
      const { Map3DElement, Polygon3DElement } = await sdk.importLibrary('maps3d');
      if (cancelled || authFailed) return;
      const map = new Map3DElement({
        center: geometry.center,
        range: Math.max(180, geometry.diagonal * 1.6),
        tilt: 65,
        heading: 35,
        mode: 'SATELLITE',
      });
      map.append(new Polygon3DElement({
        path: geometry.path,
        altitudeMode: 'CLAMP_TO_GROUND',
        fillColor: '#9bffbd26',
        strokeColor: '#daffdf',
        strokeWidth: 4,
        drawsOccludedSegments: true,
      }));
      function renderError() {
        setStatus({ error: 'Google 实景 3D 加载失败。请检查网络、浏览器 WebGL 或密钥权限。' });
      }
      map.addEventListener('gmp-error', renderError);
      container.append(map);
      cleanup = () => map.removeEventListener('gmp-error', renderError);
      setStatus({ loading: false });
    }

    show().catch((error) => {
      if (cancelled || authFailed) return;
      setStatus({ error: error.message || 'Google 预览加载失败。' });
    });
    return () => {
      cancelled = true;
      window.removeEventListener(GOOGLE_AUTH_ERROR, authError);
      cleanup?.();
      container.replaceChildren();
    };
  }, [geometry, apiKey]);

  return (
    <div className="google-viewport">
      <div ref={host} className="google-map-host" />
      {status.loading ? <p className="google-status" role="status">正在加载 Google 影像…</p> : null}
      {status.error ? (
        <div className="google-status" role="alert">
          <p>{status.error}</p>
          <button type="button" className="button compact" onClick={onChangeKey}>检查或更换密钥</button>
        </div>
      ) : null}
    </div>
  );
}

function StreetPlateDetail({ reading, camera }) {
  return <figure>
    <img className="street-plate-detail" src={reading.detail} alt={camera ? `机位 ${camera} 的门牌特写` : '本次街景读到的门牌特写'} />
    <figcaption>{camera ? `机位 ${camera} · ` : ''}<strong>实读 {reading.literal}</strong>
      {!camera && ' · 入口待核对'}</figcaption>
    <small>影像 © Google · 门牌局部</small>
  </figure>;
}

function StreetFrameEvidence({ url, street, expected, onUnavailable }) {
  const [result, setResult] = useState(null);
  useEffect(() => {
    const controller = new AbortController();
    readStreetFrame(url, street, controller.signal)
      .then((reading) => {
        if (controller.signal.aborted) return;
        if (reading.status === 'frame_unavailable' || reading.status === 'frame_failed') onUnavailable(url);
        else setResult(reading);
      })
      .catch((error) => { if (!controller.signal.aborted) setResult({ error: error.message }); });
    return () => controller.abort();
  }, [url, street, onUnavailable]);

  const match = result?.status === 'read' && result.number === expected && result.detail?.startsWith('data:image/jpeg;base64,');
  const message = !result ? '正在本机放大门面并复读数字…'
    : result.error || (result.status === 'unavailable' ? '本机读号模型暂不可用。'
      : result.status === 'ambiguous' ? '这张图里有多个可能的门牌，门口待核对。'
      : result.status === 'read' ? '照片读数与搜索的门牌不符。'
      : '这张门面照没有读到清楚且一致的门牌。');
  return (
    <div className="facade-evidence static-street-view" aria-live="polite">
      {match ? <StreetPlateDetail reading={result} /> : <p role="status">{message}</p>}
    </div>
  );
}

function FacadeEvidence({ facade, approachStreet, verified }) {
  const [index, setIndex] = useState(0);
  const [closeup, setCloseup] = useState(true);
  const photo = facade.photos[index];
  return (
    <div className="facade-evidence">
      <figure>
        <div className={closeup && photo.detail ? 'facade-closeup' : undefined}>
          <FacadePhoto photo={photo} alt={`门牌照片，拍摄视角 ${index + 1}`} closeup={closeup} />
        </div>
        <figcaption><FacadeCredit photo={photo} source={facade.source} />{photo.capturedAt ? (
          <> · <time dateTime={photo.capturedAt}>{photo.capturedAt.slice(0, 10)}</time></>
        ) : null}</figcaption>
      </figure>
      <div className="facade-view-controls" aria-label="门牌影像视角" role="group">
        {facade.photos.length > 1 ? facade.photos.map((_, photoIndex) => (
          <button type="button" className="button compact" aria-pressed={photoIndex === index}
            key={photoIndex} onClick={() => setIndex(photoIndex)}>视角 {photoIndex + 1}</button>
        )) : null}
        {photo.detail ? <button type="button" className="button compact"
          onClick={() => setCloseup(!closeup)}>{closeup ? '查看门面上下文' : '放大门牌'}</button> : null}
        {verified && approachStreet ? <span>进路 {approachStreet}</span> : null}
      </div>
    </div>
  );
}

export default function GooglePreview({ area, point, view, streetRow, addressView, onClose }) {
  const dialog = useRef(null);
  const [key, setKey] = useState(getGoogleKey);
  const [editing, setEditing] = useState(!key);
  const [streetLocation, setStreetLocation] = useState(null);
  const [reloadNeeded, setReloadNeeded] = useState(false);
  const targets = addressView?.streetTargets;
  const [savedCamera, setSavedCamera] = useState(addressView?.viewpoint);
  const previewRow = useMemo(() => {
    if (streetRow || !targets?.length) return streetRow;
    const suggested = targets.find(({ id }) => id === savedCamera?.frontageId);
    const houses = suggested ? targets.map((target) => target === suggested
      ? { ...target, suggestedViewpoint: savedCamera } : target) : targets;
    return { id: suggested?.id ?? (savedCamera ? null : targets[0].id), houses,
      footprints: targets.map(({ footprint }) => footprint) };
  }, [streetRow, targets, savedCamera]);
  const [houseId, setHouseId] = useState(previewRow?.id);
  const geometry = useMemo(() => {
    const center = point ?? addressView?.displayPoint ?? savedCamera?.point;
    if (area || !addressView?.bounds) return previewGeometry(area, center);
    const [west, south, east, north] = addressView.bounds;
    return { center, diagonal: 0, bounds: { west, south, east, north } };
  }, [area, point, addressView?.bounds, addressView?.displayPoint, savedCamera?.point]);
  const houseIndex = previewRow?.houses.findIndex(({ id }) => id === houseId) ?? -1;
  const house = previewRow?.houses[houseIndex];
  const comparingCandidates = !streetRow && Boolean(targets?.length);
  const addressTarget = useMemo(() => {
    if (!addressView || comparingCandidates) return null;
    const { verified, houseNumber, reviewedTarget, streetReview, streetRead, entranceEstimate } = addressView;
    const location = verified ? addressView.point
      : entranceEstimate?.point ?? reviewedTarget?.point ?? addressView.displayPoint ?? addressView.inferredPoint ?? addressView.point;
    const camera = addressView.viewpoint?.point;
    if (!location || (!verified && camera && location.lng === camera.lng && location.lat === camera.lat)) return null;
    return {
      point: location, houseNumber: addressView.observedLiteral ?? houseNumber, verified, frontagePath: addressView.frontagePath,
      footprint: reviewedTarget?.footprint ?? addressView.footprint,
      badge: verified ? '门口' : addressView.directoryClue ? '地图地址点' : addressView.rawLiteral ? '格式推定'
        : addressView.displayPoint ? '实读位置估算'
        : addressView.inferredRange ? '推定位置' : entranceEstimate ? '入口估算' : reviewedTarget ? '候选建筑'
        : streetRead ? '实读视角' : streetReview ? '核对视角' : '候选位置',
    };
  }, [addressView, comparingCandidates]);
  const showsFacade = hasFacadePhoto(addressView?.facade);
  const [displayProof, setDisplayProof] = useState(!addressView?.preferStreet);
  const [preferStatic, setPreferStatic] = useState(Boolean(addressView?.preferStreet));
  const [failedStaticUrl, setFailedStaticUrl] = useState(null);
  const street = addressView?.photoTarget?.street;
  const staticUrl = view === 'street' && street && addressView.suggestedView && savedCamera?.frontageId && !showsFacade
    ? streetViewImageUrl(savedCamera, key) : null;
  const staticFailed = Boolean(staticUrl && failedStaticUrl === staticUrl);
  const displayStatic = Boolean(staticUrl && preferStatic && !staticFailed);
  const reviewedStreet = addressView?.streetReview;
  const streetRead = addressView?.streetRead;
  const addressViewLabel = addressView?.verified ? ' · 已核对门口'
    : addressView?.directoryClue ? ' · 地图地址点附近，实物门牌待核对'
    : addressView?.rawLiteral ? ` · 原图读到 ${addressView.rawLiteral}，门牌格式待核对`
    : addressView?.surveyJob && addressView.cameras === 1 ? ' · 单机位实读，待第二个机位核对同一扇门'
    : addressView?.surveyJob && addressView?.observedLiteral ? ' · 门牌实读视角，入口待核对'
    : addressView?.inferredRange ? ` · 推定，同侧 ${addressView.inferredRange.join(' 和 ')} 号之间`
      : streetRead ? ' · 街景实读门牌' : reviewedStreet ? ' · 街景已核对门牌'
      : displayStatic ? ' · 门面读号' : addressView?.suggestedView ? ' · 建议街景，实物门牌待核对'
        : savedCamera ? ' · 已对照门面' : showsFacade ? ' · 门牌照片，位置待核对'
    : addressView?.estimated ? ' · 候选街段，门牌待核对' : '街景';
  const title = addressView ? `${addressView.observedLiteral ?? addressView.houseNumber} 号${addressViewLabel}`
    : house ? '逐户街景' : view === 'street' ? '在线街景' : '在线实景 3D';
  const target = house?.roadPoint ?? house?.coordinates;
  const recordedCamera = savedCamera && { ...savedCamera.point, pano: savedCamera.pano, heading: savedCamera.heading, pitch: savedCamera.pitch };
  const previewLocation = displayStatic ? recordedCamera : streetLocation;
  const publicLink = publicPreviewUrl(view, previewLocation ?? (target ? { lng: target[0], lat: target[1] }
    : recordedCamera ?? addressTarget?.point ?? geometry.center));

  useLayoutEffect(() => {
    dialog.current.showModal();
  }, []);

  function apply(event) {
    event.preventDefault();
    const input = new FormData(event.currentTarget).get('google-maps-key').trim();
    saveGoogleKey(input);
    setKey(input);
    setReloadNeeded(needsGoogleReload(input));
    setEditing(false);
  }

  function selectHouse(nextId) {
    setPreferStatic(false);
    if (!nextId || nextId === houseId) return;
    setStreetLocation(null);
    setHouseId(nextId);
    previewRow.onSelect?.(nextId);
  }

  async function savePhotoView(viewpoint) {
    const result = await requestAddress('address-photo-view', {
      ...addressView.photoTarget, literal: addressView.facade.literal, photoId: addressView.facade.photoId, viewpoint,
    }, AbortSignal.timeout(8000));
    if (result.status !== 'saved') {
      throw new Error(result.status === 'outside_street' ? '拍摄点不在该地址的街道附近。' : '照片证据已改变，请重新搜这个地址。');
    }
    setHouseId(null);
    setSavedCamera(result.viewpoint);
    addressView.onPhotoViewSaved?.(result.viewpoint);
  }

  return (
    <dialog ref={dialog} className="google-preview" aria-labelledby="google-preview-title" onClose={onClose}>
      <header className="google-preview-header">
        <h2 id="google-preview-title">{title}</h2>
        {comparingCandidates ? (
          <div className="street-house-nav" role="group" aria-label="候选建筑">
            {savedCamera && !savedCamera.frontageId ? <button type="button" className="button compact" aria-pressed={!houseId}
              onClick={() => setHouseId(null)}>{addressView?.suggestedView ? '建议视角' : '照片视角'}</button> : null}
            {previewRow.houses.map(({ id, badge }) => (
              <button type="button" className="button compact" aria-pressed={houseId === id}
                key={id} onClick={() => selectHouse(id)}>候选 {badge}</button>
            ))}
          </div>
        ) : house ? (
          <div className="street-house-nav" role="group" aria-label="切换户位">
            <button type="button" className="button compact" disabled={houseIndex === 0}
              onClick={() => selectHouse(streetRow.houses[houseIndex - 1]?.id)}>上一户</button>
            <span aria-live="polite">第 {houseIndex + 1} / {streetRow.houses.length} 户</span>
            <button type="button" className="button compact" disabled={houseIndex === streetRow.houses.length - 1}
              onClick={() => selectHouse(streetRow.houses[houseIndex + 1]?.id)}>下一户</button>
          </div>
        ) : null}
        {showsFacade || streetRead ? <button type="button" className="button compact" onClick={() => setDisplayProof(!displayProof)}>
          {displayProof ? '看在线街景' : '看门牌证据'}
        </button> : null}
        {staticUrl && !staticFailed && !editing && !reloadNeeded ? <button type="button" className="button compact" onClick={() => {
          if (!displayStatic) selectHouse(savedCamera.frontageId);
          setPreferStatic(!displayStatic);
        }}>{displayStatic ? '看 360° 街景' : '查看门牌实读'}</button> : null}
        <button type="button" className="button icon-button" aria-label="关闭影像预览" onClick={() => dialog.current.close()}>
          <XIcon size={20} weight="bold" aria-hidden="true" />
        </button>
      </header>
      {showsFacade && displayProof ? (
        <FacadeEvidence facade={addressView.facade} verified={addressView.verified} approachStreet={addressView.approachStreet} />
      ) : streetRead && displayProof ? (
        <div className="facade-evidence static-street-view">
          <StreetPlateDetail reading={streetRead} camera={addressView.corroboratingRead ? 1 : null} />
          {addressView.corroboratingRead ? <StreetPlateDetail reading={addressView.corroboratingRead} camera={2} /> : null}
        </div>
      ) : editing ? (
        <form className="google-key-form" onSubmit={apply}>
          <h3>连接 Google Maps</h3>
          <label>
            Google Maps 浏览器 API key
            <input name="google-maps-key" type="password" required pattern="[A-Za-z0-9_\-]{20,100}" spellCheck={false} autoComplete="off" />
          </label>
          <p>使用已启用 Maps JavaScript API、允许此网址的浏览器 key。输入的 key 保存在当前标签页。</p>
          <a className="aleph-dashboard-link" href={publicLink} target="_blank" rel="noreferrer">
            {view === '3d' ? '打开 Google 官方 3D 演示 ↗' : '先在 Google Maps 查看选区 ↗'}
          </a>
          <div className="dialog-actions">
            {key ? <button type="button" className="button" onClick={() => setEditing(false)}>取消</button> : null}
            <button type="submit" className="button button-primary">打开预览</button>
          </div>
        </form>
      ) : reloadNeeded ? (
        <div className="google-key-form">
          <p>密钥已保存。重新加载页面后再打开预览。</p>
          <button type="button" className="button compact" onClick={() => window.location.reload()}>重新加载</button>
        </div>
      ) : (
        <>
          {displayStatic ? (
            <StreetFrameEvidence key={staticUrl} url={staticUrl} street={street}
              expected={addressView.houseNumber} onUnavailable={setFailedStaticUrl} />
          ) : view === 'street' ? (
            <GoogleStreetExplorer geometry={geometry} apiKey={key} house={house} streetRow={previewRow}
              initialViewpoint={savedCamera}
              suggestedView={addressView?.suggestedView}
              candidateMode={comparingCandidates}
              photoLabel={streetRead?.literal ?? (showsFacade && !reviewedStreet ? addressView.facade.literal : null)}
              reviewedStreet={Boolean(reviewedStreet)}
              onSavePhotoView={showsFacade && addressView?.photoTarget && addressView.facade.photoId
                && !addressView.facade.photos[0].credit ? savePhotoView : undefined}
              addressTarget={addressTarget}
              onHouseSelect={selectHouse} onLocationChange={setStreetLocation} onChangeKey={() => setEditing(true)} />
          ) : (
            <PhotorealisticViewport geometry={geometry} apiKey={key} onChangeKey={() => setEditing(true)} />
          )}
          {view === 'street' ? (
            <footer className="google-preview-note">
              {staticFailed ? <span role="status">静态门面暂时无法读取，已打开 360° 街景。</span> : null}
              <a href={publicLink} target="_blank" rel="noreferrer">在 Google Maps 打开街景 ↗</a>
              {displayStatic ? <>
                <a href="https://maps.google.com/help/terms_maps/" target="_blank" rel="noreferrer">Google 条款</a>
                <a href="https://policies.google.com/privacy" target="_blank" rel="noreferrer">Google 隐私政策</a>
              </> : null}
            </footer>
          ) : null}
        </>
      )}
    </dialog>
  );
}
