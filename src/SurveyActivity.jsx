import { useEffect, useRef, useState } from 'react';
import { PauseIcon } from '@phosphor-icons/react/dist/csr/Pause';
import { PulseIcon } from '@phosphor-icons/react/dist/csr/Pulse';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { requestAddress } from './addressApi.js';
import { pauseReason } from './addressInvestigation.js';
import { syncBrowserSurveys } from './surveyBrowserWork.js';
import './surveyActivity.css';

const ACTIVE = new Set(['queued', 'running', 'waiting']);
const STATE = { queued: '排队中', running: '调查中', waiting: '等待子任务', paused: '已暂停',
  complete: '已完成', stopped: '已停止' };
const KIND = { frontage: '沿街逐户', selection: '框选调查', street: '街道调查', address: '地址调查',
  area: '全区调查', temporary: '临时调查' };

function activity(payload, signal) {
  return requestAddress('investigate', { operation: 'survey-activity', ...payload }, signal).then((result) => {
    if (typeof result.held !== 'boolean' || !Array.isArray(result.jobs)) throw new Error('门牌服务未返回调查进度。');
    return result;
  });
}

function Job({ job, held, pending, control, deleteJobId, selectDelete }) {
  const active = ACTIVE.has(job.state);
  const unit = job.kind === 'area' ? '个已安排子任务' : '段';
  const title = [job.number, job.street || (job.kind === 'area' ? 'Taman Desa Temiang' : '门牌调查')].filter(Boolean).join(' ');
  const detail = job.progress?.replace(title + ' · ', '');
  const command = active ? (job.durable ? 'pause' : 'stop') : job.state === 'paused' ? 'resume' : null;
  const label = { pause: '暂停此项', stop: '停止此项', resume: '继续调查' }[command];
  const confirming = !active && deleteJobId === job.jobId;
  const deleting = pending?.command === 'delete' && pending.jobId === job.jobId;
  return <li className="activity-job">
    <header><span className="activity-kind">{KIND[job.kind]}</span>
      <span className="activity-state" data-state={job.state}>{STATE[job.state]}</span></header>
    <h3>{title}</h3>
    {job.total > 0 && <div className="activity-meter">
      <span>已完成 {job.done} / {job.total} {unit}</span>
      <progress value={job.done} max={job.total} aria-label={title + ' 已完成进度'} />
    </div>}
    {detail && active && <p className="activity-stage">{detail}</p>}
    {detail && job.state === 'paused' && <p className="activity-stage">上次进度 · {detail}</p>}
    {job.state === 'paused' && job.reason && job.reason !== 'user_paused' &&
      <p className="activity-stage">{pauseReason(job.reason)}</p>}
    <div className="activity-job-footer">
      <div className="activity-counts" aria-label="后台调查请求次数">
        <span title={!job.durable && job.google != null ? '浏览器先预留请求。中途离开时，实际发送次数可能更少。' : undefined}>
          Google {!job.durable && job.google != null && '最多 '}<b>{job.google ?? '未统计'}</b></span>
        <span>OpenAI <b>{job.openai}</b></span>
        {job.kind === 'area' && <span>含子任务</span>}
      </div>
      {!confirming && <div className="activity-actions">
        {command && <button type="button" className="button compact"
          disabled={!!pending || (command === 'resume' && held)}
          aria-label={label + ' · ' + title} onClick={() => control(command, job.jobId)}>
          {pending?.jobId === job.jobId ? '正在处理…' : label}</button>}
        {!active && <button type="button" className="button compact activity-delete" disabled={!!pending}
          aria-label={'删除进度 · ' + title} onClick={() => selectDelete(job.jobId)}>删除</button>}
      </div>}
    </div>
    {confirming && <div className="activity-delete-confirm" role="group" aria-label={'确认删除进度 · ' + title}>
      <p>从调查进度删除这条记录？</p>
      <div className="activity-actions">
        <button type="button" className="button compact" autoFocus disabled={!!pending}
          onClick={() => selectDelete(null)}>取消</button>
        <button type="button" className="button compact activity-delete" disabled={!!pending}
          onClick={() => control('delete', job.jobId)}>{deleting ? '正在删除…' : '确认删除'}</button>
      </div>
    </div>}
  </li>;
}

export default function SurveyActivity({ onHoldChange }) {
  const [open, setOpen] = useState(() => new URLSearchParams(window.location.search).get('panel') === 'progress');
  const [data, setData] = useState(null);
  const [offline, setOffline] = useState(false);
  const [failure, setFailure] = useState('');
  const [notice, setNotice] = useState('');
  const [pending, setPending] = useState(null);
  const [deleteJobId, selectDelete] = useState(null);
  const trigger = useRef(null);
  const dialog = useRef(null);
  const controls = useRef(null);

  useEffect(() => {
    let timer, reading, changing, alive = true;
    const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('alamat-survey-control') : null;
    function display(snapshot) {
      if (!syncBrowserSurveys(snapshot)) return;
      window.dispatchEvent(new CustomEvent('alamat-survey-snapshot', { detail: snapshot }));
      onHoldChange(snapshot.held);
      setData(snapshot);
      setOffline(false);
      selectDelete(id => id && snapshot.jobs.some(job => job.jobId === id && !ACTIVE.has(job.state)) ? id : null);
    }
    function schedule(delay) {
      clearTimeout(timer);
      if (alive) timer = setTimeout(refresh, delay);
    }
    async function refresh() {
      if (!alive || changing || reading) return;
      clearTimeout(timer);
      const controller = new AbortController();
      reading = controller;
      let delay = 3000;
      try {
        const snapshot = await activity({}, AbortSignal.any([controller.signal, AbortSignal.timeout(7000)]));
        if (reading !== controller || !alive) return;
        display(snapshot);
        delay = snapshot.jobs.some((job) => ACTIVE.has(job.state)) ? 1200 : 4000;
      } catch {
        if (alive && reading === controller) setOffline(true);
      } finally {
        if (reading === controller) {
          reading = null;
          schedule(document.hidden ? 10000 : delay);
        }
      }
    }
    async function change(command, jobId) {
      if (changing) return;
      const controller = new AbortController();
      changing = controller;
      setPending({ command, jobId });
      clearTimeout(timer);
      reading?.abort();
      reading = null;
      setFailure('');
      setNotice('');
      try {
        const snapshot = await activity({ command, jobId }, AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]));
        if (!alive) return;
        display(snapshot);
        channel?.postMessage(snapshot);
        setNotice({ pause: '后台已确认暂停，进度已保留。', stop: '临时调查已停止。',
          'pause-all': '已暂停自动找门牌。', release: '已开启自动找门牌。',
          resume: '继续请求已送达。', delete: '已删除这条调查进度。' }[command]);
      } catch (error) {
        if (alive) setFailure('操作未获确认。' + ([400, 409].includes(error.status) ? error.message : '请核对后台状态后重试。'));
      } finally {
        if (alive) {
          changing = null;
          setPending(null);
          void refresh();
        }
      }
    }
    function visible() { if (!document.hidden) void refresh(); }
    if (channel) channel.onmessage = ({ data: snapshot }) => {
      reading?.abort();
      reading = null;
      if (typeof snapshot?.held === 'boolean' && Array.isArray(snapshot.jobs)) display(snapshot);
      void refresh();
    };
    controls.current = { refresh, change };
    void refresh();
    window.addEventListener('focus', visible);
    window.addEventListener('alamat-survey-change', refresh);
    document.addEventListener('visibilitychange', visible);
    return () => {
      alive = false;
      clearTimeout(timer);
      changing?.abort();
      reading?.abort();
      channel?.close();
      controls.current = null;
      window.removeEventListener('focus', visible);
      window.removeEventListener('alamat-survey-change', refresh);
      document.removeEventListener('visibilitychange', visible);
    };
  }, [onHoldChange]);

  useEffect(() => {
    if (open) {
      if (!dialog.current.open) dialog.current.showModal();
      controls.current?.refresh();
    } else if (dialog.current.open) dialog.current.close();
  }, [open]);
  const active = data?.jobs.filter((job) => ACTIVE.has(job.state)) ?? [];
  const paused = data?.jobs.filter((job) => job.state === 'paused') ?? [];
  const finished = data?.jobs.filter((job) => job.state === 'complete' || job.state === 'stopped') ?? [];
  function control(command, jobId) {
    if (!open) setOpen(true);
    void controls.current?.change(command, jobId);
  }
  const props = { held: data?.held, pending, control, deleteJobId, selectDelete };
  const toolbarStatus = offline ? '连接中断' : data?.held ? '已暂停' : active.length ? active.length + ' 项进行中' : '';
  return <div className="activity-control">
    <button ref={trigger} type="button" className="button toolbar-action activity-trigger"
      aria-label={toolbarStatus ? '调查进度，' + toolbarStatus : '调查进度'}
      aria-haspopup="dialog" aria-expanded={open} aria-controls="survey-activity"
      onClick={() => setOpen(true)}>
      <PulseIcon size={18} weight="bold" aria-hidden="true" />
      <span className="activity-trigger-label">调查进度</span>
      {offline || data?.held ? <small className="activity-state-badge" aria-hidden="true">{toolbarStatus}</small>
        : active.length > 0 && <span className="activity-active-count" title={toolbarStatus} aria-hidden="true">{active.length}</span>}
    </button>
    {active.length > 0 && !data?.held && <button type="button" className="button toolbar-action activity-quick-stop"
      aria-label="暂停全部调查" title="暂停全部调查" disabled={!!pending} onClick={() => control('pause-all')}>
      <PauseIcon size={16} weight="fill" aria-hidden="true" />
      <span>{pending?.command === 'pause-all' ? '暂停中…' : '暂停全部'}</span>
    </button>}
    <dialog id="survey-activity" ref={dialog} aria-labelledby="activity-title"
      onClose={() => { setOpen(false); selectDelete(null); trigger.current?.focus({ preventScroll: true }); }}>
      <header className="activity-heading"><h2 id="activity-title">调查进度</h2>
        <button type="button" className="button icon-button" aria-label="关闭调查进度" onClick={() => setOpen(false)}>
          <XIcon size={17} weight="bold" aria-hidden="true" /></button></header>
      <section className="activity-switch" aria-label="自动找门牌" data-held={data?.held || undefined}>
        <div><strong>{offline ? '与后台的连接中断' : !data ? '正在连接后台…' : data.held ? '自动找门牌已暂停' :
          active.length ? active.length + ' 项正在找门牌' : '当前没有进行中的调查'}</strong>
          <p>{offline ? '后台可能仍在运行。这里保留上次收到的进度。' : !data ? null : data.held ?
            '开启后，新的画框和地址搜索会自动找门牌。已暂停的任务可以逐条继续。' : active.length ?
            '暂停后会保留进度。已发出的请求可能仍会计费。' : '画框或搜索完整地址会自动找门牌。'}</p></div>
        <button type="button" className="button compact" disabled={!!pending || !data && !offline}
          onClick={() => control(data?.held && !offline ? 'release' : 'pause-all')}>
          {pending?.command === 'pause-all' ? '正在暂停…' : pending?.command === 'release' ? '正在开启…' :
            data?.held && !offline ? '开启自动找门牌' : '暂停自动找门牌'}</button>
      </section>
      {failure && <p className="activity-error" role="alert">{failure}</p>}
      {offline && <button type="button" className="button compact activity-retry"
        onClick={() => controls.current?.refresh()}>重新连接</button>}
      <p className="activity-notice" role="status">{notice}</p>
      <div className="activity-scroll">
        {active.length > 0 && <ul aria-label="进行中的任务">{active.map(job => <Job key={job.jobId} job={job} {...props} />)}</ul>}
        {paused.length > 0 && <section><h4>已暂停 <span>{paused.length}</span></h4>
          <ul aria-label="已暂停的任务">{paused.map(job => <Job key={job.jobId} job={job} {...props} />)}</ul></section>}
        {finished.length > 0 && <details className="activity-history"><summary>最近结束的任务 · {finished.length}</summary>
          <ul>{finished.map(job => <Job key={job.jobId} job={job} {...props} />)}</ul></details>}
        {data && !data.jobs.length && <p className="activity-empty">搜索地址或画框启动调查后，这里会显示进度和请求次数。</p>}
      </div>
    </dialog>
  </div>;
}
