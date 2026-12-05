const GAP = 4;
const LANE_HEIGHT = 25;

// Fit each badge as close as possible to its house. Pixel coordinates keep the gaps
// legible at every map zoom. The caller draws a leader for any displaced badge.
export function placeSurveyLabels(labels, width, height) {
  const placements = new Map();
  const occupied = [];
  const top = 14, bottom = height - 25;

  function nearestX(x, y, radius) {
    let left = radius + GAP;
    const right = width - radius - GAP;
    let nearest = null;
    function consider(end) {
      if (left > end) return;
      const candidate = Math.max(left, Math.min(end, x));
      if (nearest === null || Math.abs(candidate - x) < Math.abs(nearest - x)) nearest = candidate;
    }
    for (const box of occupied) {
      if (Math.abs(y - box.y) >= LANE_HEIGHT) continue;
      consider(Math.min(right, box.left - radius - GAP));
      left = Math.max(left, box.right + radius + GAP);
      if (left > right) break;
    }
    consider(right);
    return nearest;
  }

  // Put addresses down before survey-order dots. Keep street order within each group.
  const ordered = [...labels].sort((a, b) => Number(b.address) - Number(a.address) ||
    (!a.address && Number(Boolean(b.selected)) - Number(Boolean(a.selected))));
  for (const { id, x, y, radius, address, selected } of ordered) {
    if (x < 0 || y < 0 || x > width || y > height || bottom < top) continue;
    const baseY = Math.max(top, Math.min(bottom, y));
    let best = null, shortest = Infinity;
    for (let lane = 0; lane * LANE_HEIGHT <= bottom - top + LANE_HEIGHT; lane++) {
      if (lane && (!address && !selected || (lane * LANE_HEIGHT) ** 2 > shortest)) break;
      for (const dy of lane ? [-lane * LANE_HEIGHT, lane * LANE_HEIGHT] : [0]) {
        const cy = Math.max(top, Math.min(bottom, baseY + dy));
        const cx = nearestX(x, cy, radius);
        if (cx === null || (!address && !selected && Math.abs(cx - x) > 1)) continue;
        // A displaced badge needs a visible leader outside its rectangle.
        if (Math.hypot(cx - x, cy - y) > 1 && Math.abs(cx - x) < radius + GAP && Math.abs(cy - y) < 15) continue;
        const distance = (cx - x) ** 2 + (cy - y) ** 2;
        if (distance < shortest) {
          shortest = distance;
          best = { x: cx, y: cy };
        }
      }
    }
    if (!best) continue;
    placements.set(id, best);
    const box = { left: best.x - radius, right: best.x + radius, y: best.y };
    const index = occupied.findIndex(other => other.left > box.left);
    occupied.splice(index < 0 ? occupied.length : index, 0, box);
  }
  return placements;
}
