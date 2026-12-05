import { CheckIcon } from '@phosphor-icons/react/dist/csr/Check';
import { ArrowSquareOutIcon } from '@phosphor-icons/react/dist/csr/ArrowSquareOut';
import { latestSurveyPhoto, surveyTimeline } from './surveyTimeline.js';

export default function SurveyTimeline({ run, disconnected }) {
  const { previous, current, next, progress, detail, state } = surveyTimeline(run, disconnected);
  const photo = run.phase !== 'partition' && latestSurveyPhoto(run.houses);
  return <ol className="survey-timeline" aria-label="AI 调查时间线">
    <li className="timeline-step timeline-previous">
      <span className="timeline-marker" aria-hidden="true"><CheckIcon size={13} weight="bold" /></span>
      <div><strong>已完成</strong><p>{previous}</p></div>
    </li>
    <li className="timeline-step timeline-current" data-state={state} aria-current="step">
      <span className="timeline-marker" aria-hidden="true">{state === 'complete' && <CheckIcon size={13} weight="bold" />}</span>
      <div className="timeline-action">
        <div role="status" aria-atomic="true">
          {state === 'running' && <strong className="timeline-label">进行中</strong>}
          <h2>{current}</h2>
          {detail && <p>{detail}</p>}
          {progress && <p className="timeline-count">{progress.text}</p>}
        </div>
        {progress?.total > 0 && <progress aria-label={progress.text} value={progress.done} max={progress.total} />}
        {photo && <a className="timeline-photo" href={photo.url} target="_blank" rel="noreferrer" aria-label={`查看第 ${photo.order} 户的${photo.caption}`}>
          <img src={photo.url} alt="" loading="lazy" />
          <span><small>最近保存 · 第 {photo.order} 户</small><b>查看这张照片 <ArrowSquareOutIcon size={13} aria-hidden="true" /></b></span>
        </a>}
      </div>
    </li>
    {next && <li className="timeline-step timeline-next">
      <span className="timeline-marker" aria-hidden="true" />
      <div><strong>下一步</strong><p>{next}</p></div>
    </li>}
  </ol>;
}
