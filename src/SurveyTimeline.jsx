import { CheckIcon } from '@phosphor-icons/react/dist/csr/Check';
import { ArrowSquareOutIcon } from '@phosphor-icons/react/dist/csr/ArrowSquareOut';
import { latestSurveyPhoto, surveyTimeline } from './surveyTimeline.js';

export default function SurveyTimeline({ run, disconnected }) {
  const { previous, current, next, progress, detail, state } = surveyTimeline(run, disconnected);
  const photo = run.phase !== 'partition' && latestSurveyPhoto(run.houses);
  return <ol className="survey-timeline" aria-label="AI survey timeline">
    <li className="timeline-step timeline-previous">
      <span className="timeline-marker" aria-hidden="true"><CheckIcon size={13} weight="bold" /></span>
      <div><strong>Complete</strong><p>{previous}</p></div>
    </li>
    <li className="timeline-step timeline-current" data-state={state} aria-current="step">
      <span className="timeline-marker" aria-hidden="true">{state === 'complete' && <CheckIcon size={13} weight="bold" />}</span>
      <div className="timeline-action">
        <div role="status" aria-atomic="true">
          {state === 'running' && <strong className="timeline-label">In progress</strong>}
          <h2>{current}</h2>
          {detail && <p>{detail}</p>}
          {progress && <p className="timeline-count">{progress.text}</p>}
        </div>
        {progress?.total > 0 && <progress aria-label={progress.text} value={progress.done} max={progress.total} />}
        {photo && <a className="timeline-photo" href={photo.url} target="_blank" rel="noreferrer" aria-label={`View ${photo.caption} for home ${photo.order}`}>
          <img src={photo.url} alt="" loading="lazy" />
          <span><small>Latest photo · Home {photo.order} </small><b>View photo <ArrowSquareOutIcon size={13} aria-hidden="true" /></b></span>
        </a>}
      </div>
    </li>
    {next && <li className="timeline-step timeline-next">
      <span className="timeline-marker" aria-hidden="true" />
      <div><strong>Next</strong><p>{next}</p></div>
    </li>}
  </ol>;
}
