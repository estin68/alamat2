import { ui, getLanguage } from './appLanguage.js';
import { useEffect, useRef, useState } from 'react';
import { ArrowClockwiseIcon } from '@phosphor-icons/react/dist/csr/ArrowClockwise';
import { ArrowSquareOutIcon } from '@phosphor-icons/react/dist/csr/ArrowSquareOut';
import { CaretDownIcon } from '@phosphor-icons/react/dist/csr/CaretDown';
import { CaretRightIcon } from '@phosphor-icons/react/dist/csr/CaretRight';
import { ClockCounterClockwiseIcon } from '@phosphor-icons/react/dist/csr/ClockCounterClockwise';
import { FunnelSimpleIcon } from '@phosphor-icons/react/dist/csr/FunnelSimple';
import { ImagesIcon } from '@phosphor-icons/react/dist/csr/Images';
import { MagnifyingGlassIcon } from '@phosphor-icons/react/dist/csr/MagnifyingGlass';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { countOutcomes, filterHouses, houseOutcome, outcomeLabels, plateLabel } from './surveyHouseOutcomes.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';
import { gatePhotoUrls, photoGatePosts } from './surveyHouseEvidence.js';
import { surveyTimeline } from './surveyTimeline.js';
import SurveyTimeline from './SurveyTimeline.jsx';
import { GatePosts } from './SurveyPhotoViewer.jsx';

function surveyDate(timestamp) {
  if (!timestamp) return '';
  return new Date(timestamp * 1000).toLocaleString(getLanguage(), {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

export function SurveyHistory({ histories, current, starting, onChange }) {
  return <label className="result-history">
    <ClockCounterClockwiseIcon size={17} aria-hidden="true" /><span>{ui('调查记录', 'Survey history')}</span>
    <CaretDownIcon size={12} aria-hidden="true" />
    <select aria-label={ui('调查记录', 'Survey history')} value={current || ''} disabled={starting || !histories.length}
      onChange={event => { if (histories.some(entry => entry.id === event.target.value)) onChange(event.target.value); }}>
      <option value="" disabled>{histories.length ? ui('选择调查记录', 'Select a survey') : ui('暂无调查记录', 'No surveys yet')}</option>
      {current && !histories.some(entry => entry.id === current) && <option value={current}>{ui('当前调查', 'Current survey')}</option>}
      {histories.map(entry => <option key={entry.id} value={entry.id}>
        {surveyDate(entry.createdAt)}{entry.source === 'google' ? ' · Google' : ''}{entry.id === current ? ui(' · 当前调查', ' · Current survey') : ''}
      </option>)}
    </select>
  </label>;
}

export function SurveyContext({ run, status }) {
  const streets = [...new Set(run.houses.map(house => house.street?.trim()).filter(Boolean))];
  const place = streets.length > 1 ? ui(`${streets[0]} 等 ${streets.length} 条街道`, `${streets[0]} · ${streets.length} streets total`) : streets[0];
  return <div className="result-context">
    <span className="run-place" title={streets.join(ui('、', ', ')) || undefined}>{place || surveyDate(run.createdAt)}</span>
    <span className="run-state" data-state={run.state}><i aria-hidden="true" />{status}</span>
  </div>;
}

function BatchProgress({ batch, state }) {
  const status = predictionBatchStatus(batch, state);
  const phase = { queued: ui('等待开始', 'Queued'), running: ui('正在检查', 'Checking'), paused: ui('已暂停', 'Paused'), failed: ui('已中断', 'Interrupted'),
    complete: ui('已完成', 'Complete'), completed: ui('已完成', 'Complete') }[status];
  const results = [[batch.matched, ui('户与推测吻合', 'matched the estimate')], [batch.corrected, ui('户已更正', 'corrected')],
    [batch.unverified, ui('户仍未证实', 'still unverified')], [batch.conflict, ui('户读数有冲突', 'with conflicting readings')]]
    .filter(([value]) => value > 0).map(([value, text]) => value + ' ' + text);
  return <div className="batch-trace" aria-label={ui('推测号码核查进度', 'Estimated house number verification progress')}>
    <p><strong>{ui('推测号码核查', 'Verify estimated house numbers')}{phase && ' · ' + phase}</strong><span>{ui(`${batch.done} / ${batch.total} 户`, `${batch.done} / ${batch.total} homes`)}</span></p>
    {['queued','running','paused'].includes(status) && <progress aria-label={ui('已检查的推测号码', 'Estimated house numbers checked')} max={batch.total || 1} value={batch.done} />}
    {results.length > 0 && <p>{results.join(ui('，', ', '))}{ui('。', '.')}</p>}
  </div>;
}

function RunControls({ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }) {
  const done = run.state === 'completed';
  const predicted = counts.predicted + run.houses.filter(house => house.savedConfirmation
    && houseOutcome({ ...house, savedConfirmation: null }).kind === 'predicted').length;
  const mayVerify = done && !verifying && run.source === 'google' && predicted > 0;
  return <div className="run-controls">
    {active && <button type="button" disabled={busy} onClick={() => onControl('pause')}>{verifying ? ui('暂停核实', 'Pause verification') : ui('暂停调查', 'Pause survey')}</button>}
    {run.state === 'paused' && <button type="button" className="primary" disabled={busy} onClick={() => onControl('resume')}>
      {predictionBatchStatus(run.predictionVerification, run.state) === 'paused' ? ui('继续核实', 'Resume verification') : ui('继续调查', 'Resume survey')}</button>}
    {mayVerify && <button type="button" className="primary verify-estimates" disabled={busy || googlePaused || !googleReady}
      onClick={onVerify}><MagnifyingGlassIcon size={17} aria-hidden="true" />{ui(`核实 ${predicted} 户推测门牌`, `Verify estimated numbers for ${predicted} homes`)}</button>}
    {done && !verifying && <button type="button" disabled={busy || googlePaused} onClick={onRerun}>
      <ArrowClockwiseIcon size={16} aria-hidden="true" />{starting ? ui('正在启动…', 'Starting…') : ui('重新调查', 'Run survey again')}</button>}
  </div>;
}

export function BoundaryEvidence({ item }) {
  const boundary = item?.gateBoundary;
  const urls = gatePhotoUrls(boundary);
  if (!urls.length) return null;
  return <div className="boundary-evidence">
    <a className="gate-reference-photo" href={urls[0]} target="_blank" rel="noreferrer">
      <img src={urls[0]} alt={item.order ? ui(`第 ${item.order} 户的临街大门`, `Street-facing gate of home ${item.order}`) : ui('选中户框的临街大门', 'Street-facing gate of the selected home')} loading="lazy" />
      <GatePosts posts={photoGatePosts(item, urls[0])} /></a>
    <div><strong>{item.boundaryStatus === 'roof_matched' ? ui('大门与屋顶已配对', 'Gate matched to roof') : ui('临街大门已定位', 'Street-facing gate located')}</strong>
      {item.boundaryStatus === 'gate_only' && <p>{ui('屋顶归属待核，地图仅标大门位置。', 'Roof ownership needs review. Only the gate is marked on the map.')}</p>}<p>{boundary.pairingCue || boundary.cue}</p>{!item.boundaryStatus && boundary.divider && <p>{boundary.divider}</p>}
      {boundary.point && <p>{ui('大门坐标 ', 'Gate coordinates ')}{boundary.point.lat.toFixed(7)}, {boundary.point.lng.toFixed(7)}</p>}
      {Boolean(boundary.uncertainEdges?.length) && <p>{ui('虚线表示影像中看不清的分界。', 'Dashed lines mark boundaries that are unclear in the imagery.')}</p>}
      {urls.map((url, index) => <p key={url}><a href={url} target="_blank" rel="noreferrer">
        {urls.length > 1 ? ui(`大门原图 ${index + 1}`, `Original gate photo ${index + 1}`) : ui('查看大门原图', 'View original gate photo')} ↗</a></p>)}
    </div>
  </div>;
}

function RunProcess({ run, model, showTimeline }) {
  const { progress, usage, predictionVerification: batch } = run;
  const photos = (usage?.photo || 0) + (usage?.native_photo || 0);
  return <details className="run-process" key={showTimeline ? 'live' : 'finished'}>
    <summary><CaretRightIcon size={13} weight="bold" aria-hidden="true" />{showTimeline ? ui('调查详情', 'Survey details') : ui('调查过程', 'Survey process')}</summary>
    {!showTimeline && <SurveyTimeline run={run} />}
    <dl>
      {model && <div><dt>{ui('下次取景分析使用的模型', 'Model for the next image analysis')}</dt><dd>{model}</dd></div>}
      {progress.tiles > 0 && <div><dt>{ui('分户已分析的卫星图', 'Satellite images analysed for home boundaries')}</dt><dd>{ui(`${progress.tiles} 张`, `${progress.tiles}`)}</dd></div>}
      <div><dt>{ui('首轮取景已处理', 'First-pass captures processed')}</dt><dd>{ui(`${progress.captured} / ${progress.total} 户`, `${progress.captured} / ${progress.total} homes`)}</dd></div>
      <div><dt>{ui('门牌识别已处理', 'House number readings processed')}</dt><dd>{ui(`${progress.read} / ${progress.total} 户`, `${progress.read} / ${progress.total} homes`)}</dd></div>
      {photos > 0 && <div><dt>{ui('取景请求', 'Image requests')}</dt><dd>{ui(`${photos} 次`, `${photos}`)}</dd></div>}
    </dl>
    {batch && <BatchProgress batch={batch} state={run.state} />}
  </details>;
}

function HouseholdRow({ house, labels, selected, onSelect }) {
  const { kind, plate, reason } = houseOutcome(house);
  const pending = house.captureDone ? ui('等待识别门牌', 'Awaiting house number reading') : ui('等待取景', 'Awaiting image');
  const value = plateLabel(kind, plate);
  return <li><button className="door-row" type="button" data-kind={kind} data-house={house.id}
    aria-current={house.id === selected ? 'true' : undefined} onClick={() => onSelect(house.id)}>
    <span className="door-order">{ui(`第 ${house.order} 户`, `Home ${house.order}`)}</span>
    {value ? <strong className="door-number">{value}</strong>
      : <span className="door-reason">{labels[reason] || (kind === 'pending' ? pending : ui('暂无可核实的号码', 'No verifiable number yet'))}</span>}
    <span className={'outcome-label ' + kind}>{house.savedConfirmation ? ui('已有记录确认', 'Confirmed in a saved record') : outcomeLabels[kind]}</span>
    <CaretRightIcon className="door-link" size={15} aria-hidden="true" />
  </button></li>;
}

export function HouseSwitcher({ houses, selected, onSelect }) {
  const current = useRef(null);
  const strip = useRef(null);
  useEffect(() => {
    if (!current.current || !strip.current) return;
    const container = strip.current.getBoundingClientRect();
    const item = current.current.getBoundingClientRect();
    if (item.bottom > container.bottom) strip.current.scrollTop += item.bottom - container.bottom;
    if (item.top < container.top) strip.current.scrollTop -= container.top - item.top;
  }, [selected]);
  return <nav className="house-switcher" aria-label={ui('按户序切换门牌', 'Select a home by survey order')}><div className="directory-heading">
    <h2>{ui('逐户门牌', 'House numbers')}</h2><small>{ui(`${houses.length} 户`, `Homes · ${houses.length}`)}</small></div>
    <ol ref={strip}>{houses.map(house => {
      const {kind, plate} = houseOutcome(house);
      const number = plateLabel(kind, plate);
      const status = house.savedConfirmation ? ui('已有记录确认', 'Confirmed in a saved record') : outcomeLabels[kind];
      return <li key={house.id}><button type="button" data-kind={kind} data-house={house.id}
        ref={house.id === selected ? current : null} aria-current={house.id === selected ? 'true' : undefined}
        aria-label={[ui(`第 ${house.order} 户`, `Home ${house.order}`), number, status].filter(Boolean).join(' · ')}
        title={status} onClick={() => onSelect(house.id)}>
        <small>{ui(`第 ${house.order} 户`, `Home ${house.order}`)}</small><strong>{number || '—'}</strong></button></li>;
    })}</ol>
  </nav>;
}

export default function HouseSurveyResults({ run, model, selected, selectedBoundary, merging, active, verifying, busy, starting,
  googleReady, googlePaused, labels, disconnected, showTimeline, storyContext, onControl, onVerify, onRerun, onSelect }) {
  const [outcome, setOutcome] = useState('all');
  const [review, setReview] = useState('');
  const [search, setSearch] = useState('');
  const [showReview, setShowReview] = useState(false);
  const lastSelection = useRef(null);
  const list = useRef(null);
  const listHeading = useRef(null);
  const showList = !selected || merging;
  const counts = countOutcomes(run.houses);
  const visible = filterHouses(run.houses, { outcome, review, search }, labels);
  const filtered = outcome !== 'all' || review !== '' || search.trim() !== '';

  useEffect(() => {
    if (selected) { lastSelection.current = selected; return; }
    if (!lastSelection.current) return;
    const previous = Array.from(list.current?.querySelectorAll('[data-house]') || [])
      .find(button => button.dataset.house === lastSelection.current);
    (previous || listHeading.current)?.focus({ preventScroll: true });
    lastSelection.current = null;
  }, [selected]);

  function clearFilters() {
    setOutcome('all');
    setReview('');
    setSearch('');
  }

  if (!showList && storyContext) {
    const progress = surveyTimeline(run, disconnected);
    return <details className="story-run"><summary>{ui(`整区进度 · ${progress.current} · ${counts.all} 户`, `Area progress · ${progress.current} · Homes: ${counts.all}`)}</summary>
      {storyContext}
      {run.revisedBoundaryRun && <a href={'?survey=' + run.revisedBoundaryRun}>{ui('查看复核后的户框 ↗', 'View reviewed home boundaries ↗')}</a>}
      {run.state !== 'outlined' && <RunControls {...{ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }} />}
      <RunProcess run={run} model={model} showTimeline={Boolean(disconnected)} />
    </details>;
  }

  return <div className="run-results">
    {run.revisedBoundaryRun && <a className="subtle" href={'?survey=' + run.revisedBoundaryRun}>{ui('查看这个选区复核后的户框 ↗', 'View reviewed home boundaries for this area ↗')}</a>}
    {!showList && counts.all > 0 && <HouseSwitcher houses={run.houses} selected={selected} onSelect={onSelect} />}
    {showTimeline && <>
      <SurveyTimeline run={run} disconnected={disconnected} />
      <div className="timeline-controls">
        <RunControls {...{ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }} />
        <RunProcess run={run} model={model} showTimeline />
      </div>
      {selectedBoundary?.gateBoundary && <BoundaryEvidence item={selectedBoundary} />}
      {selectedBoundary?.issue && <p className="muted">{selectedBoundary.reason || labels[selectedBoundary.issue]}</p>}
    </>}
    {showList && counts.all > 0 && <div className="outcome-totals" role="group" aria-label={ui('按门牌结果筛选', 'Filter by house number outcome')}>
      {Object.entries(outcomeLabels).filter(([kind]) => !['pending', 'partial'].includes(kind) || counts[kind] || outcome === kind).map(([kind, label]) =>
        <button type="button" key={kind} className={'outcome-total ' + kind} aria-pressed={outcome === kind}
          aria-label={ui(`${label} ${counts[kind]} 户`, `${label}: ${counts[kind]}`)} onClick={() => setOutcome(kind)}>
          <span>{kind !== 'all' && <i aria-hidden="true" />}{label}</span><strong>{counts[kind]}</strong>
        </button>)}
    </div>}
    {!showTimeline && showList && <>
      <RunControls run={run} active={active} verifying={verifying} counts={counts} busy={busy} starting={starting}
        googleReady={googleReady} googlePaused={googlePaused} onControl={onControl} onVerify={onVerify} onRerun={onRerun} />
      <RunProcess run={run} model={model} />
    </>}
    {showList && (counts.all > 0 || run.evidenceUrl) && <section className="door-directory" aria-label={ui('逐户门牌', 'House numbers')}>
      <div className="directory-heading"><h2 ref={listHeading} tabIndex={-1}>{ui('逐户门牌', 'House numbers')}</h2>
        {run.evidenceUrl && <a href={run.evidenceUrl} target="_blank" rel="noreferrer">
          <ImagesIcon size={17} aria-hidden="true" />{ui('全部证据', 'All evidence')}<ArrowSquareOutIcon size={13} aria-hidden="true" /></a>}
      </div>
      {counts.all > 0 && <>
        <div className="directory-tools">
          <label className="door-search"><MagnifyingGlassIcon size={17} aria-hidden="true" />
            <span className="sr-only">{ui('按户序、门牌或原因搜索', 'Search by survey order, house number or reason')}</span>
            <input type="search" placeholder={ui('搜索户序、门牌或原因', 'Search order, number or reason')} value={search} onChange={e => setSearch(e.target.value)} />
          </label>
          <button type="button" className="review-filter-toggle" aria-expanded={showReview} aria-controls="house-review-filters"
            data-active={Boolean(review)} onClick={() => setShowReview(!showReview)}><FunnelSimpleIcon size={16} aria-hidden="true" />
            {review === 'reviewed' ? ui('已复核', 'Reviewed') : review === 'pending' ? ui('待复核', 'Awaiting review') : ui('筛选', 'Filter')}</button>
        </div>
        <div className="review-select" id="house-review-filters" hidden={!showReview}><label>{ui('人工复核', 'Manual review')}<select aria-label={ui('复核状态', 'Review status')} value={review} onChange={e => setReview(e.target.value)}>
            <option value="">{ui('全部复核状态', 'All review statuses')}</option><option value="pending">{ui('待人工复核', 'Awaiting manual review')}</option><option value="reviewed">{ui('已复核', 'Reviewed')}</option>
          </select></label></div>
        {filtered && <div className="filter-summary"><span role="status">{ui(`显示 ${visible.length} / ${counts.all} 户`, `Showing ${visible.length} / ${counts.all} homes`)}</span>
          <button type="button" onClick={clearFilters}><XIcon size={12} aria-hidden="true" />{ui('清除筛选', 'Clear filters')}</button></div>}
        {outcome === 'predicted' && visible.length > 0 && <p className="estimate-note">{ui('≈ 表示按相邻门牌推算，仍待街景证实。', '≈ marks an estimate based on neighbouring house numbers. It still needs Street View verification.')}</p>}
        <ul className="door-list" ref={list}>{visible.map(house =>
          <HouseholdRow key={house.id} house={house} labels={labels} selected={selected} onSelect={onSelect} />)}</ul>
        {!visible.length && <p className="empty muted">{ui('没有符合条件的住户。', 'No homes match these filters.')}</p>}
      </>}
    </section>}
    {showList && run.gaps.length > 0 && <section className="gap-list" aria-label={ui('待核对的边界', 'Boundaries awaiting review')}>
      <h2>{ui(`待核对的边界 · ${run.gaps.length} 处`, `Boundaries awaiting review · ${run.gaps.length}`)}</h2>{run.gaps.map((gap, index) => <button type="button" key={gap.id}
        aria-pressed={gap.id === selected} onClick={() => onSelect(gap.id)}>{labels[gap.issue]} {index + 1}<CaretRightIcon size={15} aria-hidden="true" /></button>)}
    </section>}
    {showList && run.state === 'completed' && !counts.all && !run.gaps.length &&
      <p className="muted empty">{ui('这个选区里没有找到可调查的临街住户。', 'No street-facing homes were found in this area.')}</p>}
  </div>;
}
