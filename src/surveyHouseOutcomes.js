import { ui } from './appLanguage.js';
import { predictionCheckText } from './surveyPredictionVerification.js';

export const outcomeLabels = {
  all: ui('全部', 'All'),
  confirmed: ui('已确认', 'Confirmed'),
  partial: ui('部分读清', 'Partially legible'),
  predicted: ui('仅推测', 'Estimated'),
  unresolved: ui('暂无号码', 'No number'),
  pending: ui('待识别', 'Pending'),
};

export const unreadableReviewReasons = ['not_visible', 'unreadable', 'occluded', 'ambiguous', 'wrong_house',
  'no_image', 'no_station', 'no_coverage', 'possible_no_plate', 'incomplete_views'];

export function defaultUnreadableReason(reason) {
  if (reason === 'partial_plate') return 'unreadable';
  return unreadableReviewReasons.includes(reason) ? reason : 'not_visible';
}

export function houseOutcome(house) {
  const effective = house.effective;
  const reason = effective?.reason ?? house.result?.reason;
  // A saved human decision overrides the original camera reading, even when it clears the number.
  const plate = effective ? effective.plate : reason === 'confirmed' ? house.result?.plate : null;
  if (plate && (reason === 'confirmed' || (!reason && effective?.plateStatus === 'confirmed'))) {
    return { kind: 'confirmed', plate: String(plate), reason };
  }
  if (house.savedConfirmation?.confirmedPlate) {
    return { kind: 'confirmed', plate: String(house.savedConfirmation.confirmedPlate), reason: 'saved_confirmation' };
  }
  const partial = effective ? effective.visiblePrefix :
    house.result?.ownershipVerified && house.result?.readsAgreed && house.result?.visiblePrefix;
  if (reason === 'partial_plate' && partial) return { kind: 'partial', plate: String(partial), reason };
  const estimate = house.result?.prediction?.plate;
  const lastPlateDecision = house.reviews?.findLast(review => review.action !== 'located');
  if (estimate && (lastPlateDecision?.action ?? effective?.reviewStatus) !== 'rejected') {
    return { kind: 'predicted', plate: String(estimate), reason };
  }
  const complete = effective?.plateStatus === 'unresolved' || house.readDone;
  return { kind: complete ? 'unresolved' : 'pending', plate: null, reason };
}

export function plateLabel(kind, plate) {
  if (!plate) return null;
  if (kind === 'partial') return plate + '…';
  if (kind === 'predicted') return '≈' + plate;
  return plate;
}

export function countOutcomes(houses) {
  const counts = { all: houses.length, confirmed: 0, partial: 0, predicted: 0, unresolved: 0, pending: 0 };
  for (const house of houses) counts[houseOutcome(house).kind] += 1;
  return counts;
}

export function filterHouses(houses, { outcome, review, search }, reasons) {
  const term = search.trim().normalize('NFKC').toLowerCase();
  const order = /^第\s*(\d+)\s*户$/.exec(term) ?? /^home\s+(\d+)$/.exec(term);
  return houses.filter(house => {
    const { kind, plate, reason } = houseOutcome(house);
    if (outcome !== 'all' && kind !== outcome) return false;
    const reviewed = (house.effective?.reviewStatus ?? house.reviews?.at(-1)?.action ?? 'pending') !== 'pending';
    if ((review === 'reviewed' && !reviewed) || (review === 'pending' && reviewed)) return false;
    if (!term) return true;
    if (order) return house.order === Number(order[1]);
    const searchText = [house.order, plate, outcomeLabels[kind], reasons[reason], predictionCheckText(house.predictionVerification)];
    return searchText.join(' ').normalize('NFKC').toLowerCase().includes(term);
  });
}
