import { useEffect, useRef, useState } from 'react';
import { requestAddress } from './addressApi.js';
import SurveyPhotoPreview, { GatePosts, SurveyPhotoViewer } from './SurveyPhotoViewer.jsx';
import { savedHousePhotos } from './surveyHouseEvidence.js';
import { outcomeLabels, plateLabel } from './surveyHouseOutcomes.js';

const kinds = ['confirmed', 'predicted', 'partial', 'registered'];
export const recordedLabels = { ...outcomeLabels, registered: '地址库登记', outline: '暂无门牌' };

export function useRecordedAlamats(scope, request) {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    setData(null);
    setError('');
    if (!scope) return;
    const controller = new AbortController();
    const query = scope === 'selection' ? '?confirmed=1' : typeof scope === 'string' && scope.startsWith('hs-') ? '?forSurvey=' + encodeURIComponent(scope) : '';
    request('/recorded-addresses' + query, undefined, controller.signal).then(result => {
      if (!controller.signal.aborted) setData({ scope, records: [...result.records, ...(result.outlines ?? [])], layouts: result.referenceLayouts });
    }).catch(err => {
      if (!controller.signal.aborted) setError(err.message);
    });
    return () => controller.abort();
  }, [scope, attempt, request]);
  const loaded = data && data.scope === scope ? data : null;
  return { records: loaded?.records ?? null, layouts: loaded?.layouts ?? null,
    error, retry: () => setAttempt(value => value + 1) };
}

export default function RecordedAlamats({ records, error, retry, request, selectedId, onSelect, onFitAll, onClose, onOpenHouse }) {
  const selected = records?.find(record => record.id === selectedId);
  const numbered = records?.filter(record => record.plate) ?? [];
  const outlinesOnly = records?.filter(record => record.kind === 'outline').length ?? 0;
  return <aside className="survey-panel saved-alamats" id="saved-alamats" aria-label="已记录的 Alamat">
    <div className="panel-heading"><h1>已记录的 Alamat</h1><button type="button" className="subtle" onClick={onClose}>返回调查</button></div>
    {error ? <div role="alert" className="service-message error">{error} <button type="button" onClick={retry}>重试</button></div>
      : records === null ? <p role="status">正在读取户框和门牌…</p>
      : !records.length ? <p role="status">还没有已保存的户框或门牌位置。</p>
      : <>
        <div className="saved-counts"><p className="saved-total"><strong>{records.filter(record => record.geometry).length}</strong> 个户框</p>
          <p className="saved-total"><strong>{numbered.length}</strong> 个门牌位置</p></div>
        {outlinesOnly > 0 && <p className="outline-key"><i aria-hidden="true" />{outlinesOnly} 个户框暂无门牌</p>}
        {selected ? <RecordedEvidence key={selected.id} record={selected} request={request}
          onBack={onFitAll} onOpenHouse={onOpenHouse} /> : kinds.map(kind => {
          const group = numbered.filter(record => record.kind === kind);
          return group.length > 0 && <section className={'saved-group ' + kind} key={kind} aria-label={recordedLabels[kind]}>
            <h2>{recordedLabels[kind]} <span>{group.length} 户</span></h2>
            <div>{group.map(record => <button type="button" key={record.id} aria-pressed={record.id === selectedId}
              title={[record.street, recordedLabels[kind], plateLabel(kind, record.plate)].filter(Boolean).join(' · ')}
              onClick={() => onSelect(record.id)}>{plateLabel(kind, record.plate)}</button>)}</div>
          </section>;
        })}
      </>}
  </aside>;
}

function RecordedEvidence({ record, request, onBack, onOpenHouse }) {
  const [evidence, setEvidence] = useState(null);
  const [retry, setRetry] = useState(0);
  const [previewSrc, setPreviewSrc] = useState(null);
  const heading = useRef(null);
  useEffect(() => { heading.current?.focus({ preventScroll: true }); }, []);

  useEffect(() => {
    const controller = new AbortController();
    const sources = record.evidenceHouses ?? (record.runId ? [record] : []);
    const jobs = sources.map(async source => {
      const query = new URLSearchParams({ order: source.order });
      const data = await request(`/${source.runId}/houses?${query}`, undefined, controller.signal);
      const house = data.houses.find(item => item.id === source.houseId);
      if (!house) throw new Error('找不到这户的证据。');
      return savedHousePhotos(house);
    });
    if (record.addressId) {
      jobs.push(requestAddress('saved-entrance', { addressId: record.addressId }, controller.signal)
        .then(data => {
          const localPhoto = /^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i;
          return [[data.facade?.image, '登记门面原图'], [data.facade?.detail, '登记门牌特写']]
            .filter(([src]) => src && localPhoto.test(src)).map(([src, title]) => ({ src, title, original: localPhoto.test(data.facade?.image) ? data.facade.image : undefined }));
        }));
    }
    Promise.allSettled(jobs).then(results => {
      if (controller.signal.aborted) return;
      const photos = new Map();
      for (const result of results) {
        if (result.status === 'fulfilled') for (const photo of result.value) {
          if (!photos.has(photo.src)) photos.set(photo.src, photo);
        }
      }
      setEvidence({ photos: [...photos.values()], failed: results.some(result => result.status === 'rejected') });
    });
    return () => controller.abort();
  }, [record, request, retry]);

  const photos = evidence?.photos ?? [];
  const index = photos.findIndex(photo => photo.src === previewSrc);
  return <section className="saved-detail" aria-label="选中的 Alamat">
    <div className="saved-evidence-heading">
      <h2 ref={heading} tabIndex={-1}>{plateLabel(record.kind, record.plate) || '暂无门牌'}</h2>
      <button type="button" onClick={onBack}>返回门牌列表</button>
    </div>
    <p>{[record.plate ? recordedLabels[record.kind] : (record.runId ? '已保存户框' : '历史分户记录'), record.street,
      record.order && `原调查第 ${record.order} 户`, record.frontageReview && '临街边界待复核',
      !record.geometry && '已记录入口点'].filter(Boolean).join(' · ')}</p>
    {record.runId && <button type="button" onClick={() => onOpenHouse(record)}>查看这户调查</button>}
    {!evidence ? <p role="status">正在读取已保存的照片…</p> : <>
      {evidence.failed && <div role="status" className="saved-evidence-error">
        {photos.length ? '部分照片暂不可用。' : '暂时无法读取这户的照片。'}
        <button type="button" onClick={() => { setEvidence(null); setRetry(value => value + 1); }}>重试</button>
      </div>}
      {!photos.length && !evidence.failed && <p role="status">这条记录暂无可查看的照片。</p>}
      {photos.length > 0 && <section className="saved-evidence" aria-label="全部证据照片">
        <h3>证据照片 <small>{photos.length} 张</small></h3>
        <div className="evidence-pair">{photos.map(photo =>
          <figure key={photo.src}>
            <SurveyPhotoPreview src={photo.src} label={`放大${photo.title}`} onOpen={setPreviewSrc}>
              <GatePosts posts={photo.posts} />
            </SurveyPhotoPreview>
            <figcaption>{photo.title}</figcaption>
          </figure>)}</div>
      </section>}
    </>}
    {index >= 0 && <SurveyPhotoViewer photos={photos} index={index} src={previewSrc} onSelect={setPreviewSrc}
      onClose={() => setPreviewSrc(null)} />}
  </section>;
}
