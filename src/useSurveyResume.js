import { useEffect, useEffectEvent } from 'react';

// Only follow the job already displayed by this view. The callback polls its ID.
export function useSurveyResume(jobId, follow) {
  const onResume = useEffectEvent(follow);
  useEffect(() => {
    if (!jobId) return;
    let followedVersion = null;
    function update({ detail }) {
      if (detail.hiddenPausedJobIds?.includes(jobId)) return;
      const job = detail.jobs.find(row => row.jobId === jobId);
      if (detail.held || job?.state === 'paused') {
        followedVersion = null;
        return;
      }
      const version = detail.version ?? 0;
      if (followedVersion === version) return;
      // All paused jobs are listed. A completed job may already have left the recent six.
      if (job ? ['queued', 'waiting', 'running', 'complete'].includes(job.state) : jobId.startsWith('gs-')) {
        followedVersion = version;
        onResume(jobId);
      }
    }
    window.addEventListener('alamat-survey-snapshot', update);
    return () => window.removeEventListener('alamat-survey-snapshot', update);
  }, [jobId]);
}
