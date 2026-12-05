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
  return new Date(timestamp * 1000).toLocaleString('zh-CN', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

export function SurveyHistory({ histories, current, starting, onChange }) {
  return <label className="result-history">
    <ClockCounterClockwiseIcon size={17} aria-hidden="true" /><span>调查记录</span>
    <CaretDownIcon size={12} aria-hidden="true" />
    <select aria-label="调查记录" value={current || ''} disabled={starting || !histories.length}
      onChange={event => { if (histories.some(entry => entry.id === event.target.value)) onChange(event.target.value); }}>
      <option value="" disabled>{histories.length ? '选择调查记录' : '暂无调查记录'}</option>
      {current && !histories.some(entry => entry.id === current) && <option value={current}>当前调查</option>}
      {histories.map(entry => <option key={entry.id} value={entry.id}>
        {surveyDate(entry.createdAt)}{entry.source === 'google' ? ' · Google' : ''}{entry.id === current ? ' · 当前调查' : ''}
      </option>)}
    </select>
  </label>;
}

export function SurveyContext({ run, status }) {
  const streets = [...new Set(run.houses.map(house => house.street?.trim()).filter(Boolean))];
  const place = streets.length > 1 ? streets[0] + ' 等 ' + streets.length + ' 条街道' : streets[0];
  return <div className="result-context">
    <span className="run-place" title={streets.join('、') || undefined}>{place || surveyDate(run.createdAt)}</span>
    <span className="run-state" data-state={run.state}><i aria-hidden="true" />{status}</span>
  </div>;
}

function BatchProgress({ batch, state }) {
  const status = predictionBatchStatus(batch, state);
  const phase = { queued: '等待开始', running: '正在检查', paused: '已暂停', failed: '已中断',
    complete: '已完成', completed: '已完成' }[status];
  const results = [[batch.matched, '户与推测吻合'], [batch.corrected, '户已更正'],
    [batch.unverified, '户仍未证实'], [batch.conflict, '户读数有冲突']]
    .filter(([value]) => value > 0).map(([value, text]) => value + ' ' + text);
  return <div className="batch-trace" aria-label="推测号码核查进度">
    <p><strong>推测号码核查{phase && ' · ' + phase}</strong><span>{batch.done} / {batch.total} 户</span></p>
    {['queued','running','paused'].includes(status) && <progress aria-label="已检查的推测号码" max={batch.total || 1} value={batch.done} />}
    {results.length > 0 && <p>{results.join('，')}。</p>}
  </div>;
}

function RunControls({ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }) {
  const done = run.state === 'completed';
  const predicted = counts.predicted + run.houses.filter(house => house.savedConfirmation
    && houseOutcome({ ...house, savedConfirmation: null }).kind === 'predicted').length;
  const mayVerify = done && !verifying && run.source === 'google' && predicted > 0;
  return <div className="run-controls">
    {active && <button type="button" disabled={busy} onClick={() => onControl('pause')}>{verifying ? '暂停核实' : '暂停调查'}</button>}
    {run.state === 'paused' && <button type="button" className="primary" disabled={busy} onClick={() => onControl('resume')}>
      {predictionBatchStatus(run.predictionVerification, run.state) === 'paused' ? '继续核实' : '继续调查'}</button>}
    {mayVerify && <button type="button" className="primary verify-estimates" disabled={busy || googlePaused || !googleReady}
      onClick={onVerify}><MagnifyingGlassIcon size={17} aria-hidden="true" />核实 {predicted} 户推测门牌</button>}
    {done && !verifying && <button type="button" disabled={busy || googlePaused} onClick={onRerun}>
      <ArrowClockwiseIcon size={16} aria-hidden="true" />{starting ? '正在启动…' : '重新调查'}</button>}
  </div>;
}

export function BoundaryEvidence({ item }) {
  const boundary = item?.gateBoundary;
  const urls = gatePhotoUrls(boundary);
  if (!urls.length) return null;
  return <div className="boundary-evidence">
    <a className="gate-reference-photo" href={urls[0]} target="_blank" rel="noreferrer">
      <img src={urls[0]} alt={item.order ? `第 ${item.order} 户的临街大门` : '选中户框的临街大门'} loading="lazy" />
      <GatePosts posts={photoGatePosts(item, urls[0])} /></a>
    <div><strong>{item.boundaryStatus === 'roof_matched' ? '大门与屋顶已配对' : '临街大门已定位'}</strong>
      {item.boundaryStatus === 'gate_only' && <p>屋顶归属待核，地图仅标大门位置。</p>}<p>{boundary.pairingCue || boundary.cue}</p>{!item.boundaryStatus && boundary.divider && <p>{boundary.divider}</p>}
      {boundary.point && <p>大门坐标 {boundary.point.lat.toFixed(7)}, {boundary.point.lng.toFixed(7)}</p>}
      {Boolean(boundary.uncertainEdges?.length) && <p>虚线表示影像中看不清的分界。</p>}
      {urls.map((url, index) => <p key={url}><a href={url} target="_blank" rel="noreferrer">
        {urls.length > 1 ? `大门原图 ${index + 1}` : '查看大门原图'} ↗</a></p>)}
    </div>
  </div>;
}

function RunProcess({ run, model, showTimeline }) {
  const { progress, usage, predictionVerification: batch } = run;
  const photos = (usage?.photo || 0) + (usage?.native_photo || 0);
  return <details className="run-process" key={showTimeline ? 'live' : 'finished'}>
    <summary><CaretRightIcon size={13} weight="bold" aria-hidden="true" />{showTimeline ? '调查详情' : '调查过程'}</summary>
    {!showTimeline && <SurveyTimeline run={run} />}
    <dl>
      {model && <div><dt>下次取景分析使用的模型</dt><dd>{model}</dd></div>}
      {progress.tiles > 0 && <div><dt>分户已分析的卫星图</dt><dd>{progress.tiles} 张</dd></div>}
      <div><dt>首轮取景已处理</dt><dd>{progress.captured} / {progress.total} 户</dd></div>
      <div><dt>门牌识别已处理</dt><dd>{progress.read} / {progress.total} 户</dd></div>
      {photos > 0 && <div><dt>取景请求</dt><dd>{photos} 次</dd></div>}
    </dl>
    {batch && <BatchProgress batch={batch} state={run.state} />}
  </details>;
}

function HouseholdRow({ house, labels, selected, onSelect }) {
  const { kind, plate, reason } = houseOutcome(house);
  const pending = house.captureDone ? '等待识别门牌' : '等待取景';
  const value = plateLabel(kind, plate);
  return <li><button className="door-row" type="button" data-kind={kind} data-house={house.id}
    aria-current={house.id === selected ? 'true' : undefined} onClick={() => onSelect(house.id)}>
    <span className="door-order">第 {house.order} 户</span>
    {value ? <strong className="door-number">{value}</strong>
      : <span className="door-reason">{labels[reason] || (kind === 'pending' ? pending : '暂无可核实的号码')}</span>}
    <span className={'outcome-label ' + kind}>{house.savedConfirmation ? '已有记录确认' : outcomeLabels[kind]}</span>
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
  return <nav className="house-switcher" aria-label="按户序切换门牌"><div className="directory-heading">
    <h2>逐户门牌</h2><small>{houses.length} 户</small></div>
    <ol ref={strip}>{houses.map(house => {
      const {kind, plate} = houseOutcome(house);
      const number = plateLabel(kind, plate);
      const status = house.savedConfirmation ? '已有记录确认' : outcomeLabels[kind];
      return <li key={house.id}><button type="button" data-kind={kind} data-house={house.id}
        ref={house.id === selected ? current : null} aria-current={house.id === selected ? 'true' : undefined}
        aria-label={[`第 ${house.order} 户`, number, status].filter(Boolean).join(' · ')}
        title={status} onClick={() => onSelect(house.id)}>
        <small>第 {house.order} 户</small><strong>{number || '—'}</strong></button></li>;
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
    return <details className="story-run"><summary>整区进度 · {progress.current} · {counts.all} 户</summary>
      {storyContext}
      {run.revisedBoundaryRun && <a href={'?survey=' + run.revisedBoundaryRun}>查看复核后的户框 ↗</a>}
      {run.state !== 'outlined' && <RunControls {...{ run, active, verifying, counts, busy, starting, googleReady, googlePaused, onControl, onVerify, onRerun }} />}
      <RunProcess run={run} model={model} showTimeline={Boolean(disconnected)} />
    </details>;
  }

  return <div className="run-results">
    {run.revisedBoundaryRun && <a className="subtle" href={'?survey=' + run.revisedBoundaryRun}>查看这个选区复核后的户框 ↗</a>}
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
    {showList && counts.all > 0 && <div className="outcome-totals" role="group" aria-label="按门牌结果筛选">
      {Object.entries(outcomeLabels).filter(([kind]) => !['pending', 'partial'].includes(kind) || counts[kind] || outcome === kind).map(([kind, label]) =>
        <button type="button" key={kind} className={'outcome-total ' + kind} aria-pressed={outcome === kind}
          aria-label={label + ' ' + counts[kind] + ' 户'} onClick={() => setOutcome(kind)}>
          <span>{kind !== 'all' && <i aria-hidden="true" />}{label}</span><strong>{counts[kind]}</strong>
        </button>)}
    </div>}
    {!showTimeline && showList && <>
      <RunControls run={run} active={active} verifying={verifying} counts={counts} busy={busy} starting={starting}
        googleReady={googleReady} googlePaused={googlePaused} onControl={onControl} onVerify={onVerify} onRerun={onRerun} />
      <RunProcess run={run} model={model} />
    </>}
    {showList && (counts.all > 0 || run.evidenceUrl) && <section className="door-directory" aria-label="逐户门牌">
      <div className="directory-heading"><h2 ref={listHeading} tabIndex={-1}>逐户门牌</h2>
        {run.evidenceUrl && <a href={run.evidenceUrl} target="_blank" rel="noreferrer">
          <ImagesIcon size={17} aria-hidden="true" />全部证据<ArrowSquareOutIcon size={13} aria-hidden="true" /></a>}
      </div>
      {counts.all > 0 && <>
        <div className="directory-tools">
          <label className="door-search"><MagnifyingGlassIcon size={17} aria-hidden="true" />
            <span className="sr-only">按户序、门牌或原因搜索</span>
            <input type="search" placeholder="搜索户序、门牌或原因" value={search} onChange={e => setSearch(e.target.value)} />
          </label>
          <button type="button" className="review-filter-toggle" aria-expanded={showReview} aria-controls="house-review-filters"
            data-active={Boolean(review)} onClick={() => setShowReview(!showReview)}><FunnelSimpleIcon size={16} aria-hidden="true" />
            {review === 'reviewed' ? '已复核' : review === 'pending' ? '待复核' : '筛选'}</button>
        </div>
        <div className="review-select" id="house-review-filters" hidden={!showReview}><label>人工复核
          <select aria-label="复核状态" value={review} onChange={e => setReview(e.target.value)}>
            <option value="">全部复核状态</option><option value="pending">待人工复核</option><option value="reviewed">已复核</option>
          </select></label></div>
        {filtered && <div className="filter-summary"><span role="status">显示 {visible.length} / {counts.all} 户</span>
          <button type="button" onClick={clearFilters}><XIcon size={12} aria-hidden="true" />清除筛选</button></div>}
        {outcome === 'predicted' && visible.length > 0 && <p className="estimate-note">≈ 表示按相邻门牌推算，仍待街景证实。</p>}
        <ul className="door-list" ref={list}>{visible.map(house =>
          <HouseholdRow key={house.id} house={house} labels={labels} selected={selected} onSelect={onSelect} />)}</ul>
        {!visible.length && <p className="empty muted">没有符合条件的住户。</p>}
      </>}
    </section>}
    {showList && run.gaps.length > 0 && <section className="gap-list" aria-label="待核对的边界">
      <h2>待核对的边界 · {run.gaps.length} 处</h2>{run.gaps.map((gap, index) => <button type="button" key={gap.id}
        aria-pressed={gap.id === selected} onClick={() => onSelect(gap.id)}>{labels[gap.issue]} {index + 1}<CaretRightIcon size={15} aria-hidden="true" /></button>)}
    </section>}
    {showList && run.state === 'completed' && !counts.all && !run.gaps.length &&
      <p className="muted empty">这个选区里没有找到可调查的临街住户。</p>}
  </div>;
}
