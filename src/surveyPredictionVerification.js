export function predictionBatchStatus(batch, runState) {
  const status = batch?.status || batch?.state;
  if (['running', 'queued'].includes(status) && ['queued', 'paused', 'failed'].includes(runState)) return runState;
  return status;
}

export function checkingPredictions(batch, runState) {
  return ['queued', 'running'].includes(predictionBatchStatus(batch, runState));
}

export function predictionCheckText(check) {
  if (!check) return '';
  const read = Array.isArray(check.observed) ? check.observed.join(', ') : check.observed;
  switch (check.status) {
    case 'pending':
    case 'queued': return read ? `Estimate ${check.expected} · First reading ${read} · Checking which entrance the number belongs to` : `Awaiting verification of ≈${check.expected}`;
    case 'running': return `Verifying ≈${check.expected}`;
    case 'matched': return read ? `Estimate matched · Read ${read}` : `Estimate matched · ${check.expected}`;
    case 'corrected': return `Estimate ${check.expected} · Read ${read}`;
    case 'unverified': return read ? `Estimate ${check.expected} · Possible reading ${read} still needs verification` : `Estimate ${check.expected} · No confirmation in the imagery`;
    case 'conflict': {
      const literals = [...new Set([...(check.evidence || []).map(view => view.literal), read].filter(Boolean))];
      return `Estimate ${check.expected} · ${literals.length ? `Conflicting readings ${literals.join(', ')}` : 'The photos give conflicting evidence'}`;
    }
    default: return '';
  }
}

export function predictionEvidence(house) {
  const check = house.predictionVerification;
  if (!check) return [];
  const attempt = check.bestAttempt || check.attempt;
  const proofs = [...(check.evidence || [])];
  if (attempt && !proofs.some(proof => proof.attempt === attempt)) proofs.push({ attempt });
  if (check.lastAttempt && !proofs.some(proof => proof.attempt === check.lastAttempt)) {
    proofs.push({ attempt: check.lastAttempt });
  }
  return proofs.flatMap(proof => {
    const shot = house.shots.find(view => view.attempt === proof.attempt &&
      (!proof.sourceDigest || view.sha256 === proof.sourceDigest));
    if (!shot?.photoUrl) return [];
    return [{ attempt: shot.attempt, original: shot.photoUrl, crop: proof.zoomUrl,
      literal: proof.literal, box: proof.box }];
  });
}
