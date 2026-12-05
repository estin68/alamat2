import { ui } from './appLanguage.js';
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
  const read = Array.isArray(check.observed) ? check.observed.join(ui('、', ', ')) : check.observed;
  switch (check.status) {
    case 'pending':
    case 'queued': return read ? ui(`原推测 ${check.expected} · 首读 ${read}，正在核对门牌归属`, `Estimated ${check.expected} · First read ${read}. Checking which home it belongs to.`) : ui(`等待核实 ≈${check.expected}`, `Awaiting verification of ≈${check.expected}`);
    case 'running': return ui(`正在核实 ≈${check.expected}`, `Verifying ≈${check.expected}`);
    case 'matched': return read ? ui(`推测吻合 · 实读 ${read}`, `Estimate matched · Read ${read}`) : ui(`推测吻合 · ${check.expected}`, `Estimate matched · ${check.expected}`);
    case 'corrected': return ui(`原推测 ${check.expected} · 实读 ${read}`, `Estimated ${check.expected} · Read ${read}`);
    case 'unverified': return read ? ui(`原推测 ${check.expected} · 候选读数 ${read}，待核`, `Estimated ${check.expected} · Candidate reading ${read}, awaiting verification`) : ui(`推测 ${check.expected} · 影像未能核实`, `Estimated ${check.expected} · Unverified in the imagery`);
    case 'conflict': {
      const literals = [...new Set([...(check.evidence || []).map(view => view.literal), read].filter(Boolean))];
      return ui(`原推测 ${check.expected} · ${literals.length ? `冲突读数 ${literals.join('、')}` : '照片证据有冲突'}`, `Estimated ${check.expected} · ${literals.length ? `Conflicting readings ${literals.join(', ')}` : 'Conflicting photo evidence'}`);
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
