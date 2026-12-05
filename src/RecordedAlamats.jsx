import { useEffect, useRef, useState } from 'react';
import { requestAddress } from './addressApi.js';
import SurveyPhotoPreview, { GatePosts, SurveyPhotoViewer } from './SurveyPhotoViewer.jsx';
import { savedHousePhotos } from './surveyHouseEvidence.js';
import { outcomeLabels, plateLabel } from './surveyHouseOutcomes.js';

const kinds = ['confirmed', 'predicted', 'partial', 'registered'];
export const recordedLabels = { ...outcomeLabels, registered: 'Address registry', outline: 'No number' };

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
  return <aside className="survey-panel saved-alamats" id="saved-alamats" aria-label="Saved Alamat records">
    <div className="panel-heading"><h1>Saved Alamat records</h1><button type="button" className="subtle" onClick={onClose}>Back to survey</button></div>
    {error ? <div role="alert" className="service-message error">{error} <button type="button" onClick={retry}>Retry</button></div>
      : records === null ? <p role="status">Loading home outlines and numbers…</p>
      : !records.length ? <p role="status">No home outlines or numbers have been saved yet.</p>
      : <>
        <div className="saved-counts"><p className="saved-total"><strong>{records.filter(record => record.geometry).length}</strong> home outlines</p>
          <p className="saved-total"><strong>{numbered.length}</strong> numbered locations</p></div>
        {outlinesOnly > 0 && <p className="outline-key"><i aria-hidden="true" />{outlinesOnly} home outlines without a number</p>}
        {selected ? <RecordedEvidence key={selected.id} record={selected} request={request}
          onBack={onFitAll} onOpenHouse={onOpenHouse} /> : kinds.map(kind => {
          const group = numbered.filter(record => record.kind === kind);
          return group.length > 0 && <section className={'saved-group ' + kind} key={kind} aria-label={recordedLabels[kind]}>
            <h2>{recordedLabels[kind]} <span>{group.length} homes</span></h2>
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
      if (!house) throw new Error('No evidence was found for this home.');
      return savedHousePhotos(house);
    });
    if (record.addressId) {
      jobs.push(requestAddress('saved-entrance', { addressId: record.addressId }, controller.signal)
        .then(data => {
          const localPhoto = /^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i;
          return [[data.facade?.image, 'Registry facade photo'], [data.facade?.detail, 'Registry number close-up']]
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
  return <section className="saved-detail" aria-label="Selected Alamat record">
    <div className="saved-evidence-heading">
      <h2 ref={heading} tabIndex={-1}>{plateLabel(record.kind, record.plate) || 'No number'}</h2>
      <button type="button" onClick={onBack}>Back to house numbers</button>
    </div>
    <p>{[record.plate ? recordedLabels[record.kind] : (record.runId ? 'Saved home outline' : 'Archived home outline'), record.street,
      record.order && `Home ${record.order} in the original survey`, record.frontageReview && 'Street-facing boundary needs review',
      !record.geometry && 'Saved entrance location'].filter(Boolean).join(' · ')}</p>
    {record.runId && <button type="button" onClick={() => onOpenHouse(record)}>View this home's survey</button>}
    {!evidence ? <p role="status">Loading saved photos…</p> : <>
      {evidence.failed && <div role="status" className="saved-evidence-error">
        {photos.length ? 'Some photos are unavailable.' : 'The photos for this home could not be loaded.'}
        <button type="button" onClick={() => { setEvidence(null); setRetry(value => value + 1); }}>Retry</button>
      </div>}
      {!photos.length && !evidence.failed && <p role="status">There are no photos for this record.</p>}
      {photos.length > 0 && <section className="saved-evidence" aria-label="All evidence photos">
        <h3>Evidence photos <small>{photos.length} </small></h3>
        <div className="evidence-pair">{photos.map(photo =>
          <figure key={photo.src}>
            <SurveyPhotoPreview src={photo.src} label={`Enlarge ${photo.title}`} onOpen={setPreviewSrc}>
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
