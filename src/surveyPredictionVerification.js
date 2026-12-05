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
  const read = Array.isArray(check.observed) ? check.observed.join('、') : check.observed;
  switch (check.status) {
    case 'pending':
    case 'queued': return read ? `原推测 ${check.expected} · 首读 ${read}，正在核对门牌归属` : `等待核实 ≈${check.expected}`;
    case 'running': return `正在核实 ≈${check.expected}`;
    case 'matched': return read ? `推测吻合 · 实读 ${read}` : `推测吻合 · ${check.expected}`;
    case 'corrected': return `原推测 ${check.expected} · 实读 ${read}`;
    case 'unverified': return read ? `原推测 ${check.expected} · 候选读数 ${read}，待核` : `推测 ${check.expected} · 影像未能核实`;
    case 'conflict': {
      const literals = [...new Set([...(check.evidence || []).map(view => view.literal), read].filter(Boolean))];
      return `原推测 ${check.expected} · ${literals.length ? `冲突读数 ${literals.join('、')}` : '照片证据有冲突'}`;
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
