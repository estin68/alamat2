import { useEffect, useState } from 'react';
import AddressEvidence from './AddressEvidence.jsx';
import { requestAddress } from './addressApi.js';

export default function SavedAddresses({ records, reviewedPlates, loading, error, selected, onSelect, onRetry, onStreet }) {
  if (loading) return <p className="workspace-message" role="status">正在读取已存门牌…</p>;
  if (error) {
    return (
      <div className="saved-address-status">
        <p role="alert">{error}</p>
        <button type="button" className="button compact" onClick={onRetry}>重试</button>
      </div>
    );
  }
  if (!records.length && !reviewedPlates.length) {
    return <p className="workspace-message">还没有已确认的门牌。</p>;
  }
  const hasEstimates = reviewedPlates.some(({ frontageEstimate }) => frontageEstimate);
  const hasUnlocated = reviewedPlates.some(({ frontageEstimate }) => !frontageEstimate);
  return (
    <div className="saved-addresses">
      {selected ? (
        <div className="saved-address-detail">
          <strong>{selected.plateText ?? selected.houseNumber} {selected.street}</strong>
          <span>{selected.postcode} · {selected.locality}</span>
          {selected.entrance ? <>
            {!selected.footprint ? <span>已存门口坐标 · 暂无对应建筑轮廓</span> : null}
            <SavedEntrance key={selected.id} address={selected} onStreet={onStreet} />
          </> : <ReviewedPhoto key={selected.id} address={selected} />}
        </div>
      ) : null}
      {records.length > 0 ? (
        <section>
          <p className="saved-address-count" role="status">{records.length} 户门口已核对</p>
          <SavedAddressList label="门口已核对" entries={records} selected={selected} onSelect={onSelect} />
        </section>
      ) : null}
      {reviewedPlates.length > 0 ? (
        <section>
          <p className="saved-address-count" role="status">{reviewedPlates.length} 个门牌已从照片确认</p>
          <p className="saved-address-hint">
            {hasEstimates ? '蓝色标记是临街位置估算，入口待核对。' : null}
            {hasUnlocated ? '待定位的门牌可以点开看照片。' : null}
          </p>
          <SavedAddressList label="照片已确认的门牌" entries={reviewedPlates} selected={selected} onSelect={onSelect} />
        </section>
      ) : null}
    </div>
  );
}

function SavedAddressList({ label, entries, selected, onSelect }) {
  return (
    <ul aria-label={label}>
      {entries.map((record) => (
        <li key={record.id}>
          <button type="button" aria-pressed={selected?.id === record.id} onClick={() => onSelect(record.id, true)}>
            <strong>{record.plateText ?? record.houseNumber}</strong>
            <span>{record.street}</span>
            {!record.entrance && !record.frontageEstimate && <small className="saved-address-unlocated">待定位</small>}
          </button>
        </li>
      ))}
    </ul>
  );
}

function ReviewedPhoto({ address }) {
  const estimate = address.frontageEstimate?.source;
  const position = estimate === 'outline' ? '门面前缘估算 · 入口待核对'
    : estimate === 'street_side' ? '靠街一侧估算 · 入口待核对' : '门牌已从照片确认 · 位置待定位';
  return <>
    <span>{position}</span>
    {address.reviewHref && <a href={address.reviewHref} target="_blank" rel="noreferrer">查看原复核记录与反馈</a>}
    <ReviewImage review={address} />
  </>;
}

function ReviewImage({ review, lazy = false }) {
  const [unavailable, setUnavailable] = useState(false);
  if (!review.photoUrl || unavailable) return <span>复核照片暂不可用。</span>;
  return (
    <a className="saved-review-photo" href={review.photoUrl} target="_blank" rel="noreferrer" title="放大复核照片">
      <img alt={`${review.plateText ?? review.houseNumber} 的复核照片`} src={review.photoUrl}
        loading={lazy ? 'lazy' : undefined} decoding="async" onError={() => setUnavailable(true)} />
    </a>
  );
}

function SavedEntrance({ address, onStreet }) {
  const [details, setDetails] = useState();
  useEffect(() => {
    const controller = new AbortController();
    requestAddress('saved-entrance', { addressId: address.id }, controller.signal)
      .then(setDetails)
      .catch((error) => {
        if (!controller.signal.aborted) setDetails({ error: error.message });
      });
    return () => controller.abort();
  }, [address.id]);
  const saved = details?.status === 'saved' ? details : null;
  const { facade, approachStreet, viewpoint } = saved ?? address;
  return (
    <>
      <AddressEvidence result={{ houseNumber: address.houseNumber, point: address.entrance, verified: true,
        footprint: address.footprint, facade, approachStreet, viewpoint: viewpoint ?? facade?.viewpoint,
        surveyJob: (saved?.surveyProof ?? address.surveyProof)?.jobId }} onOpen={onStreet} />
      {address.plateReview ? (
        <details className="saved-review-photo">
          <summary>查看门牌复核照片</summary>
          <ReviewImage review={address.plateReview} lazy />
        </details>
      ) : null}
      {details?.error ? <span role="status">{details.error}</span> : null}
    </>
  );
}

