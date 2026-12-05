import { useEffect, useRef, useState } from 'react';
import AddressEvidence from './AddressEvidence.jsx';
import { requestAddress } from './addressApi.js';
import { investigateAddress, pauseReason, pauseSurveyJob } from './addressInvestigation.js';
import { useSurveyResume } from './useSurveyResume.js';

const DOOR_STATUS = {
  reused: '已存门口', verified: '已核对门口', inferred: '推定', read: '已读 · 入口待核对',
  paired: '双视角已读 · 待完成调查', conflict: '门牌或位置有冲突',
};
const REASONS = {
  ambiguous_street: '门口靠近另一条路，所属街道待核对。',
  needs_same_gate: '两张图还无法确认是同一扇门。',
  needs_gate_location: '门牌能读清，实际入口位置仍待核对。',
  needs_views: '还需要另一个拍摄位置的门口证据。',
  needs_parallax: '两个拍摄位置的交会角不足，入口仍待定位。',
  needs_third_camera: '建筑边界有歧义，需要第三个独立机位。',
  literal_conflict: '两个机位读到的门牌原文不一致。',
  registry_conflict: '实读入口与正式地址库的位置冲突。',
  conflict: '同一门牌的读数或入口证据有冲突。',
  unnamed_street: '需要先核对门前街名。',
  scan_incomplete: '门口周边还有影像需要核对。',
  outside_boundary: '读到的门牌位于红线外。',
};

function SurveyDetails({ report, payload, number, onStreet }) {
  const [door, setDoor] = useState(null);
  const [review, setReview] = useState(null);
  const [error, setError] = useState('');
  const { street, strategy, cold, segment } = payload;
  useEffect(() => {
    if (report.sourceEngine === 'google_survey') {
      setDoor(null);
      return;
    }
    const controller = new AbortController();
    requestAddress('investigate', { operation: 'survey-evidence', street, strategy, cold, number, segment }, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setDoor(result.door); }).catch((error) => {
        if (!controller.signal.aborted) setError(error.message);
      });
    return () => controller.abort();
  }, [street, strategy, cold, segment, number, report.sourceEngine]);
  const row = report.doors.find((item) => item.number === number);
  const point = row?.point;
  if (!row) return null;
  return (
    <div className="survey-evidence">
      {row.neighbors ? <p>同侧 {row.neighbors.join('、')} 号之间只找到一个可对应的入口。</p> : null}
      {REASONS[row.reason] ? <p>{REASONS[row.reason]}</p> : null}
      {row.outlineStatus === 'pending' ? <p>门口经三个机位核对，建筑边界待核对。</p> : null}
      {row.evidence?.length ? <p>{row.evidence.length} 个独立机位读到 {row.literal}</p> : null}
      {row.rawLiteral ? <p>原读 {row.rawLiteral} · 按街道格式推定 {row.observedLiteral ?? row.literal}</p>
        : row.observedLiteral ? <p>本轮实读 {row.observedLiteral}{row.cameras ? ` · ${row.cameras} 个机位` : ''}</p> : null}
      {error ? <p role="alert">{error}</p> : null}
      {door?.facade || (point || row.viewpoint) && row.status !== 'inferred' ? <AddressEvidence
        result={{ houseNumber: number, point, facade: door?.facade,
          viewpoint: row.viewpoint ?? door?.viewpoint,
          surveyJob: row.evidence?.length || row.reading ? report.jobId : row.surveyProof?.jobId,
          observedLiteral: row.observedLiteral ?? row.literal,
          rawLiteral: row.rawLiteral,
          verified: ['verified', 'reused'].includes(row.status) && !report.cold, approachStreet: door?.approachStreet }}
        onOpen={onStreet} /> : null}
      {report.reviewable && row.addressId && row.evidence?.length ? <div>
        <p>{review === true ? '独立复核通过' : review === false ? '已记录错户' : '对照两个机位与入口后复核'}</p>
        {[['同一门口', true], ['错户', false]].map(([label, passed]) => <button type="button" className="button compact" key={label}
          onClick={async () => {
            try {
              await requestAddress('investigate', { operation: 'survey-review', jobId: report.jobId, addressId: row.addressId, passed }, AbortSignal.timeout(10000));
              setReview(passed);
            } catch (e) { setError(e.message); }
          }}>{label}</button>)}
      </div> : null}
    </div>
  );
}

function Comparison({ reports }) {
  if (!reports) return null;
  if (reports[0].inputSignature !== reports[1].inputSignature) return <p>两轮取景不同，无法直接比较首户核对速度。</p>;
  if (!reports[0].availableFrames) return <p>冷启动两轮都缺原图，暂时无法比较起点速度。</p>;
  return (
    <table className="survey-comparison">
      <caption>相同原图 · 冷启动对照</caption>
      <thead><tr><th>起点</th><th>首户用时</th><th>调用／核对户</th></tr></thead>
      <tbody>{reports.map(({ strategy, counts, usage }) => <tr key={strategy}>
        <th scope="row">{strategy === 'landmark' ? '地标' : '路口'}</th>
        <td>{usage.firstVerified ? `${(usage.firstVerified.elapsedMs / 1000).toFixed(1)} 秒` : '未核对到'}</td>
        <td>{counts.newVerified ? ((usage.openaiVisionRequests + usage.openaiAgentRequests) / counts.newVerified).toFixed(1) : '—'}</td>
      </tr>)}</tbody>
    </table>
  );
}

export default function StreetSurvey({ map, Marker, onStreet, onOverlay }) {
  const [catalog, setCatalog] = useState(null);
  const [street, setStreet] = useState('');
  const [scope, setScope] = useState('street');
  const [report, setReport] = useState(null);
  const [comparison, setComparison] = useState(null);
  const [neighborhood, setNeighborhood] = useState(null);
  const [number, setNumber] = useState(null);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [running, setRunning] = useState(false);
  const [paused, setPaused] = useState(null);
  useSurveyResume(paused, jobId => { void watch(jobId, 'poll'); });
  const [pauseFailure, setPauseFailure] = useState(null);
  const runRef = useRef(null);
  const lookupRef = useRef(null);
  const loadRef = useRef(null);
  const busy = running || !catalog || Boolean(pauseFailure);
  const segment = scope === 'pilot' ? catalog?.pilotSegments?.[street] : undefined;
  const payload = { street: report?.street ?? street, strategy: report?.strategy ?? 'landmark',
    cold: report?.cold ?? false, segment: report?.segment };
  const areaTotals = neighborhood?.reduce((total, item) => ({
    read: total.read + item.counts.read,
    verified: total.verified + item.counts.newVerified,
    reused: total.reused + item.counts.reused,
    gaps: total.gaps + item.counts.unknownSides,
    frames: total.frames + item.completedFrames,
    available: total.available + item.availableFrames,
    google: total.google + item.usage.googleStaticRequests + item.usage.googlePanoramaRequests,
    vision: total.vision + item.usage.openaiVisionRequests,
    agent: total.agent + item.usage.openaiAgentRequests,
  }), { read: 0, verified: 0, reused: 0, gaps: 0, frames: 0, available: 0, google: 0, vision: 0, agent: 0 });

  function showStreet(nextStreet, streets) {
    const item = streets.find(({ id }) => id === nextStreet);
    if (!item) return;
    setStreet(nextStreet);
    setScope('street');
    setNumber(null);
    setPaused(null);
    map.fitBounds(item.bounds, { padding: { top: 80, right: 75, bottom: 120, left: 75 },
      maxZoom: 18.8, duration: 350, bearing: 0, pitch: 0 });
  }

  async function load() {
    loadRef.current?.abort();
    const controller = new AbortController();
    loadRef.current = controller;
    setError('');
    try {
      const result = await requestAddress('investigate', { operation: 'survey-catalog' }, controller.signal);
      if (controller.signal.aborted) return;
      setCatalog(result);
      const active = result.activeJobs?.find((item) => item.spec.kind === 'area') ?? result.activeJobs?.[0];
      showStreet(active?.spec.street ?? result.streets[0].id, result.streets);
      if (active?.spec.span) setScope('pilot');
      if (active) void watch(active.jobId, 'poll');
    } catch (error) {
      if (!controller.signal.aborted) setError(error.message);
    }
  }

  useEffect(() => {
    void load();
    return () => {
      loadRef.current?.abort();
      runRef.current?.abort();
      lookupRef.current?.abort();
    };
  }, [map]);

  useEffect(() => {
    if (!street || running) return;
    const controller = new AbortController();
    lookupRef.current = controller;
    requestAddress('investigate', { operation: 'survey-progress', street, segment }, controller.signal)
      .then(({ report, state, jobId, reason }) => {
        if (!controller.signal.aborted && !runRef.current) {
          setReport(report ?? null);
          if (state === 'paused') { setPaused(jobId); setError(pauseReason(reason)); }
        }
      }).catch((error) => {
        if (!controller.signal.aborted) setError(error.message);
      });
    return () => controller.abort();
  }, [street, segment]);

  useEffect(() => {
    if (!report) return undefined;
    onOverlay({ type: 'FeatureCollection', features: report.coverage.map((cell) => ({
      type: 'Feature', geometry: { type: 'LineString', coordinates: cell.coordinates },
      properties: { count: Object.values(cell.sides).filter((side) => side === 'inspected').length },
    })) });
    const markers = [];
    function mark(point, text, state, click) {
      const element = document.createElement(click ? 'button' : 'span');
      element.className = 'survey-marker';
      element.dataset.state = state;
      element.textContent = text;
      if (click) {
        element.type = 'button';
        element.addEventListener('click', (event) => {
          event.stopPropagation();
          click();
        });
      }
      markers.push(new Marker({ element, anchor: 'center' }).setLngLat(point).addTo(map));
    }
    for (const row of report.doors) {
      if (row.point && row.status !== 'conflict') mark(row.point, row.literal ?? row.number,
        row.number === number ? 'selected' : report.cold && row.status === 'verified' ? 'paired' : row.status,
        () => setNumber(row.number));
    }
    for (const start of Object.values(report.starts)) {
      if (start.kind === 'landmark') mark(start.point, start.label, 'landmark');
    }
    return () => {
      markers.forEach((marker) => marker.remove());
      onOverlay(null);
    };
  }, [map, Marker, number, report, onOverlay]);

  async function scan(street, strategy, cold, signal, segment) {
    const result = await investigateAddress({ operation: 'survey', street, strategy, cold, segment }, signal, setMessage);
    if (result.status === 'paused' || signal.reason === 'explicit-pause') { showResult(result); return null; }
    signal.throwIfAborted();
    if (!result.report) throw new Error('调查未完成，可以继续。');
    setReport(result.report);
    return result.report;
  }

  function showResult(result) {
    if (result.report) setReport(result.report);
    if (result.reports) setNeighborhood(result.reports);
    if (result.status === 'paused') {
      setPaused(result.jobId);
      setError(pauseReason(result.reason));
    }
  }

  function showFailure(error, controller) {
    if (error && Object.hasOwn(error, 'pauseJobId')) {
      setPauseFailure({ jobId: error.pauseJobId });
      setError(error.message);
    } else if (!controller.signal.aborted) setError(error.message);
  }

  async function watch(jobId, operation) {
    if (runRef.current) return;
    const controller = new AbortController();
    runRef.current = controller;
    setRunning(true);
    setError('');
    setPaused(null);
    try {
      const result = operation === 'pause' ? await pauseSurveyJob(jobId) :
        await investigateAddress({ operation, jobId }, controller.signal, setMessage);
      if (!controller.signal.aborted || controller.signal.reason === 'explicit-pause') {
        setPauseFailure(null);
        showResult(result);
      }
    } catch (error) {
      showFailure(error, controller);
    } finally {
      runRef.current = null;
      setRunning(false);
      setMessage('');
    }
  }

  async function run(mode) {
    if (runRef.current || !street) return;
    const controller = new AbortController();
    runRef.current = controller;
    setPaused(null);
    lookupRef.current?.abort();
    setError('');
    setMessage('正在查找影像…');
    setRunning(true);
    setComparison(null);
    setNumber(null);
    setReport(null);
    if (mode === 'area') setNeighborhood([]);
    try {
      if (mode === 'compare') {
        const landmark = await scan(street, 'landmark', true, controller.signal);
        if (!landmark || !landmark.inputSignature) return;
        const junction = await scan(street, 'junction', true, controller.signal);
        if (junction) setComparison([landmark, junction]);
      } else if (mode === 'area') {
        const result = await investigateAddress({ operation: 'survey-area' }, controller.signal,
          (progress, _views, _entrances, completed) => {
            setMessage(progress);
            if (completed) setNeighborhood(completed);
          });
        if (result.status === 'paused' || controller.signal.reason === 'explicit-pause') { showResult(result); return; }
        if (result.status !== 'survey_area') throw new Error('全区调查暂未完成，可以继续。');
        setNeighborhood(result.reports);
        const selected = await requestAddress('investigate', { operation: 'survey-progress', street }, controller.signal);
        if (!controller.signal.aborted) setReport(selected.report);
      } else {
        await scan(street, 'landmark', false, controller.signal, segment);
      }
    } catch (error) {
      showFailure(error, controller);
    } finally {
      runRef.current = null;
      setMessage('');
      setRunning(false);
    }
  }

  return (
    <div className="street-survey">
      {catalog ? <>
        <label>红线内街道 · {catalog.postcode}
          <select value={street} disabled={busy} onChange={(event) => {
            setReport(null);
            setComparison(null);
            setError('');
            showStreet(event.target.value, catalog.streets);
          }}>
            {catalog.streets.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </label>
        {catalog.pilotSegments?.[street] ? <label>调查范围
          <select value={scope} disabled={busy} onChange={(event) => {
            setScope(event.target.value);
            setNumber(null);
            setReport(null);
            setComparison(null);
            setError('');
            setPaused(null);
          }}>
            <option value="street">整条街</option>
            <option value="pilot">44 米试跑 · 两侧</option>
          </select>
        </label> : null}
        <div className="card-actions">
          <button type="button" className="button compact primary" disabled={busy} onClick={() => run('street')}>调查两侧</button>
          {paused ? <button type="button" className="button compact" disabled={busy} onClick={() => watch(paused, 'resume')}>继续调查</button> : null}
          {!segment ? <button type="button" className="button compact" disabled={busy} onClick={() => run('area')}>调查整个 Taman</button> : null}
          {pauseFailure && (pauseFailure.jobId ? <button type="button" className="button compact" disabled={running}
            onClick={() => watch(pauseFailure.jobId, 'pause')}>重试暂停</button> :
            <a className="button compact" href="?panel=progress">查看调查进度</a>)}
          {running && !pauseFailure ? <button type="button" className="button compact" onClick={() => {
            setMessage('已请求暂停，进度会保留。');
            runRef.current?.abort('explicit-pause');
          }}>暂停</button> : null}
        </div>
        {!segment ? <button type="button" className="text-button" disabled={busy} onClick={() => run('compare')}>冷启动对照地标与路口</button> : null}
      </> : !error ? <p role="status">正在读取街道清单…</p> :
        <button type="button" className="button compact" onClick={load}>重试</button>}
      {message ? <p role="status">{message}</p> : null}
      {error ? <p role="alert">{error}</p> : null}
      {neighborhood ? <details>
        <summary>全区进度 · {neighborhood.length} / {catalog.streets.length} 条街道及路段</summary>
        <p>{catalog.outlineCount} 个候选轮廓 · 实读 {areaTotals.read} · 新增核对 {areaTotals.verified} · 复用 {areaTotals.reused} · 待覆盖 {areaTotals.gaps} 侧段</p>
        <p>影像已查 {areaTotals.frames}/{areaTotals.available} · Google {areaTotals.google} 次 · OpenAI 视觉 {areaTotals.vision} 次 · Agent {areaTotals.agent} 次</p>
        <ul>{neighborhood.map((item) => <li key={item.id}>
          {item.name} · 新增 {item.counts.newVerified} · 未覆盖 {item.counts.unknownSides} 侧段
          {item.state === 'no_image' ? ' · 缺图' : ` · 影像 ${item.completedFrames}/${item.availableFrames}`}
          {item.failedFrames ? ` · ${item.failedFrames} 张待重试` : ''}
          {item.sources?.length ? ` · ${item.sources.join('、')}` : ''}
        </li>)}</ul>
      </details> : null}
      {comparison ? <Comparison reports={comparison} /> : null}
      {report ? <>
        <p className="survey-totals" role="status">{report.outlines} 个候选轮廓 · {report.counts.identifiedFrontages} 个门面已定位 · 实读 {report.counts.read} 户</p>
        <p>{report.cold ? '试跑核对' : '新增核对'} {report.counts.newVerified} · 复用 {report.counts.reused} · 推定 {report.counts.inferred} · 待核对 {report.counts.pending}</p>
        <p>{report.completedFrames ?? report.frames.length} / {report.availableFrames} 张可用影像已查 · {report.counts.unknownSides} 个分侧路段待覆盖
          {report.state === 'no_image' ? ' · 这条街没有可用于读号的原图' : ''}
          {report.failedFrames ? ` · ${report.failedFrames} 张需要重试` : ''}</p>
        <p>Google 取图 {report.usage.googleStaticRequests} · 元数据 {report.usage.googlePanoramaRequests} ·
          OpenAI 视觉 {report.usage.openaiVisionRequests} · Agent {report.usage.openaiAgentRequests} · {(report.usage.elapsedMs / 1000).toFixed(1)} 秒</p>
        {report.budget ? <p>本轮累计 Google {report.budget.google}/{report.budget.limit} · OpenAI {report.budget.openai}/{report.budget.limit}</p> : null}
        {report.sources?.length ? <p>影像来源 · {report.sources.join('、')}</p> : null}
        {report.viewsNeedingFollowUp?.unreadable || report.viewsNeedingFollowUp?.conflict ? <p>
          门牌看不清 {report.viewsNeedingFollowUp.unreadable} 个视角 · 读数冲突 {report.viewsNeedingFollowUp.conflict} 个视角
        </p> : null}
        <details>
          <summary>两侧起点与影像缺口</summary>
          {report.bySide ? <p>{['1', '-1'].map((side) => {
            const counts = report.bySide[side];
            return `${side === '1' ? '左侧' : '右侧'}已查 ${counts.inspected}/${report.coverage.length} 段、实读 ${counts.read} 户、核对 ${counts.newVerified} 户`;
          }).join(' · ')}</p> : null}
          {Object.entries(report.starts).reverse().map(([side, start]) => <p key={side}>
            {side === '1' ? '左侧' : '右侧'} · {start.kind === 'known' ? `已存门口 ${start.label} 号`
              : start.kind === 'landmark' ? start.label : start.candidate ? `路口起步 · 候选地标 ${start.candidate} 待核对` : '路口起步'}
          </p>)}
          <ul>{report.coverage.filter(({ sides }) => Object.values(sides).some((value) => value !== 'inspected')).map((cell) =>
            <li key={cell.id}>
              <button type="button" className="text-button" onClick={() => map.panTo(cell.coordinates[Math.floor(cell.coordinates.length / 2)])}>
                路段 {cell.id}
              </button>
              {' · '}{cell.sides['1'] === 'inspected' ? '左侧已查' : cell.sides['1'] === 'no_image' ? '左侧缺图' : '左侧待读'}
              {' · '}{cell.sides['-1'] === 'inspected' ? '右侧已查' : cell.sides['-1'] === 'no_image' ? '右侧缺图' : '右侧待读'}
            </li>)}</ul>
        </details>
        <ul className="survey-doors" aria-label="沿街门牌">
          {report.doors.map((row) => <li key={row.number}>
            <button type="button" className="button compact" aria-pressed={number === row.number} onClick={() => setNumber(row.number)}>
              <strong>{row.literal ?? row.number}</strong><span>{row.rawLiteral && row.status === 'read' ? '格式推定 · 待核对'
                : report.cold && row.status === 'verified' ? '测试核对' : DOOR_STATUS[row.status]}</span>
            </button>
            {number === row.number ? <SurveyDetails key={`${payload.street}:${payload.strategy}:${payload.cold}:${payload.segment?.startMeters}:${number}`}
              report={report} payload={payload} number={number} onStreet={onStreet} /> : null}
          </li>)}
        </ul>
      </> : null}
    </div>
  );
}
