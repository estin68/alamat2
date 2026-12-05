import polygonClipping from 'polygon-clipping';
import { containsPoint } from './area.js';

// The archive numbers households from the first vertex. Survey snapshots round that
// start point to eight decimals but preserve the coordinates of the selection itself.
export function savedForSelection(preview, input) {
  if (!preview?.saved || !input) return null;
  if (preview.input === input) return preview.saved;
  const previous = preview.input;
  if (!previous?.start || !input.start || previous.start.lat.toFixed(8) !== input.start.lat.toFixed(8)
    || previous.start.lng.toFixed(8) !== input.start.lng.toFixed(8)) return null;
  return JSON.stringify(previous.selection.coordinates) === JSON.stringify(input.selection.coordinates) ? preview.saved : null;
}

function extent(item) {
  const polygons = item.geometry.type === 'MultiPolygon' ? item.geometry.coordinates : [item.geometry.coordinates];
  let west = Infinity, south = Infinity, east = -Infinity, north = -Infinity;
  for (const [outer] of polygons) for (const [lng, lat] of outer) {
    west = Math.min(west, lng);
    east = Math.max(east, lng);
    south = Math.min(south, lat);
    north = Math.max(north, lat);
  }
  return { item, west, south, east, north };
}

function ownsAnchor(owner, item) {
  return item.anchor && containsPoint([item.anchor.lng, item.anchor.lat], owner);
}

function polygonArea(rings) {
  return rings.reduce((area, ring, index) => {
    const [x, y] = ring[0];
    let twiceArea = 0;
    for (let i = 1; i < ring.length; i++) {
      const [ax, ay] = ring[i - 1], [bx, by] = ring[i];
      twiceArea += (ax - x) * (by - y) - (ay - y) * (bx - x);
    }
    return area + (index ? -1 : 1) * Math.abs(twiceArea) / 2;
  }, 0);
}

function interiorAnchor(polygon) {
  // Find a point inside the widest filled interval of a scan line, including holes.
  const heights = [...new Set(polygon.flat().map(point => point[1]))].sort((a, b) => a - b);
  const mid = Math.floor(heights.length / 2);
  const lat = (heights[mid - 1] + heights[mid]) / 2;
  const cuts = [];
  for (const ring of polygon) for (let i = 1; i < ring.length; i++) {
    const [ax, ay] = ring[i - 1], [bx, by] = ring[i];
    if ((ay > lat) !== (by > lat)) cuts.push(ax + (lat - ay) * (bx - ax) / (by - ay));
  }
  cuts.sort((a, b) => a - b);
  let widest = 0, lng = cuts[0];
  for (let i = 1; i < cuts.length; i += 2) {
    const width = cuts[i] - cuts[i - 1];
    if (width > widest) {
      widest = width;
      lng = (cuts[i - 1] + cuts[i]) / 2;
    }
  }
  return { lat, lng };
}

function subtractPolygons(entry, overlaps, precision) {
  // Survey and archive edges sometimes coincide to below a millimetre. Clip in a
  // common local integer grid so independently calculated GPS vertices snap together.
  const x = Math.round(entry.west * precision), y = Math.round(entry.south * precision);
  const snap = ([lng, lat]) => [Math.round(lng * precision) - x, Math.round(lat * precision) - y];
  const restore = ([dx, dy]) => [(dx + x) / precision, (dy + y) / precision];
  function rings({ item }) {
    const polygons = item.geometry.type === 'MultiPolygon' ? item.geometry.coordinates : [item.geometry.coordinates];
    return polygons.map(poly => poly.map(ring => ring.map(snap)));
  }
  const parts = polygonClipping.difference(rings(entry), ...overlaps.map(rings));
  return parts.map(poly => poly.map(ring => ring.map(restore)));
}

function uncovered(entry, coverage) {
  const { item, west, south, east, north } = entry;
  const overlaps = coverage.filter(other => other.west < east && west < other.east && other.south < north && south < other.north);
  if (!overlaps.length) return item;
  const anchorCovered = overlaps.some(other => ownsAnchor(other.item, item));
  let parts;
  try {
    parts = subtractPolygons(entry, overlaps, 1e8);
  } catch {
    try {
      parts = subtractPolygons(entry, overlaps, 1e7);
    } catch {
      // A malformed lower layer must not take down the map or override a checked gate.
      return item.historical && !anchorCovered ? item : null;
    }
  }
  if (!parts.length) return null;
  const geometry = parts.length === 1 ? { type: 'Polygon', coordinates: parts[0] } : { type: 'MultiPolygon', coordinates: parts };
  if (!anchorCovered) return { ...item, geometry };
  const polygons = item.geometry.type === 'MultiPolygon' ? item.geometry.coordinates : [item.geometry.coordinates];
  const sizes = parts.map(polygonArea);
  const remaining = sizes.reduce((a, b) => a + b, 0);
  // Covering an edge-mounted archive pin alone must not retire a whole corner house.
  if (remaining <= polygons.reduce((sum, poly) => sum + polygonArea(poly), 0) / 2) return null;
  return { ...item, geometry, anchor: interiorAnchor(parts[sizes.indexOf(Math.max(...sizes))]) };
}

function mergeOutlines(saved, current, scanning) {
  if (!saved?.houses.length && !saved?.gaps.length) return current;
  const archived = item => ({ ...item, historical: true, preview: true });
  if (!current.length) return [...saved.gaps, ...saved.houses].map(archived);
  const checked = [], candidates = [];
  for (const item of current) {
    if (!item.geometry) continue;
    (item.issue || item.provisional ? candidates : checked).push(extent(item));
  }
  const oldHomes = saved.houses.map(archived);
  const remaining = oldHomes.map(home => uncovered(extent(home), checked)).filter(Boolean);
  const covered = [...checked, ...remaining.map(extent)];
  const pending = candidates.map(entry => uncovered(entry, covered)).filter(Boolean);
  const occupied = [...covered, ...pending.map(extent)];
  const gaps = saved.gaps.map(gap => uncovered(extent(archived(gap)), occupied)).filter(Boolean);
  const remainingIds = new Set(remaining.map(home => home.id));
  const checkedOrders = new Map();
  if (scanning && oldHomes.length) {
    // Partial-census ordinals are local to the finished segments. Borrow a previous
    // ordinal only for an unambiguous one-to-one replacement, including at shared edges.
    for (const home of oldHomes) {
      if (remainingIds.has(home.id)) continue;
      const owners = checked.filter(({ item }) => ownsAnchor(item, home) || ownsAnchor(home, item));
      for (const { item } of owners) {
        const unique = owners.length === 1 && !checkedOrders.has(item.id);
        checkedOrders.set(item.id, unique ? home.order : null);
      }
    }
  }
  const confirmed = checked.map(({ item }) => scanning && oldHomes.length
    ? { ...item, order: checkedOrders.get(item.id) ?? null } : item);
  return [...gaps, ...pending, ...remaining, ...confirmed, ...current.filter(item => !item.geometry)];
}

// Confirmed addresses can come from a different run or from a registered entrance point.
export function selectionConfirmations(records, selection, runId) {
  if (!selection) return [];
  return (records || []).filter(record => ['confirmed', 'registered'].includes(record.kind) && record.plate
    && (!runId || record.runId !== runId) && ownsAnchor({ geometry: selection }, record)).map(record => ({
      id: 'known:' + record.id, houseId: record.houseId, recordRun: record.runId, order: record.order,
      anchor: record.anchor, gatePoint: record.gatePoint, geometry: record.geometry, street: record.street, confirmedPlate: record.plate,
      historical: true, preview: true,
    }));
}

function polygons(geometry) {
  return geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
}

function area(parts) {
  return parts.reduce((sum, poly) => sum + polygonArea(poly), 0);
}

function gatesNear(a, b) {
  if (!a || !b) return false;
  const north = (a.lat - b.lat) * 111320;
  const east = (a.lng - b.lng) * 111320 * Math.cos((a.lat + b.lat) * Math.PI / 360);
  return Math.hypot(north, east) <= 4;
}

function sameHome(a, b) {
  if (a.street && b.street && a.street.trim().toLowerCase() !== b.street.trim().toLowerCase()) return false;
  if (!a.geometry || !b.geometry) {
    if (!a.geometry && !b.geometry) return a.anchor?.lng === b.anchor?.lng && a.anchor?.lat === b.anchor?.lat;
    return a.geometry ? ownsAnchor(a, b) : ownsAnchor(b, a);
  }
  const gateMatch = gatesNear(a.gatePoint, b.gatePoint);
  if (!gateMatch && !(ownsAnchor(a, b) && ownsAnchor(b, a))) return false;
  const left = polygons(a.geometry), right = polygons(b.geometry);
  // A split or merged frame can contain a shared pin. Require a majority of BOTH footprints.
  try {
    const overlap = area(polygonClipping.intersection(left, right));
    // A new frontage strip can cover only the curb end of the same documented home.
    if (gateMatch && overlap > 0.65 * Math.min(area(left), area(right))) return true;
    return overlap > 0.6 * Math.max(area(left), area(right));
  } catch {
    return false;
  }
}

// Reuse a witnessed row only as a whole. Mixing individual larger polygons from
// different surveys can leave two homes claiming the same ground at a shared wall.
function restoreWitnessedLayout(current, layouts, selection) {
  const homes = current.filter(item => !item.issue && !item.provisional && item.geometry);
  if (!homes.length || !selection || homes.some(item => !item.gatePoint || item.editedOutline)) return current;
  for (const layout of layouts) {
    if (layout.length !== homes.length || layout.some(home => home.uncertainEdges?.length)) continue;
    const pairs = new Map();
    for (const home of homes) {
      const matches = layout.filter(old => gatesNear(home.gatePoint, old.gatePoint) && sameHome(home, old));
      if (matches.length === 1) pairs.set(home, matches[0]);
    }
    if (pairs.size !== homes.length || new Set(pairs.values()).size !== homes.length) continue;
    const replacements = new Map();
    let liveArea = 0, savedArea = 0;
    try {
      for (const [home, old] of pairs) {
        const parts = polygonClipping.intersection(polygons(old.geometry), polygons(selection));
        if (!parts.length) break;
        const geometry = parts.length === 1 ? { type: 'Polygon', coordinates: parts[0] } : { type: 'MultiPolygon', coordinates: parts };
        if (!ownsAnchor({ geometry }, old)) break;
        savedArea += area(parts);
        liveArea += area(polygons(home.geometry));
        replacements.set(home, { ...home, geometry, anchor: old.anchor, uncertainEdges: old.uncertainEdges,
          savedOutlineRun: old.runId || null });
      }
    } catch { continue; }
    if (replacements.size === homes.length && liveArea < savedArea * 0.8) {
      const covered = [...replacements.values()].map(extent);
      return current.map(item => replacements.get(item) || (item.issue && item.geometry ? uncovered(extent(item), covered) : item)).filter(Boolean);
    }
  }
  return current;
}

export function mergeBoundaryLayers(saved, current, scanning, { settled = false, confirmations = [], layouts = [], selection = null } = {}) {
  const archived = (saved?.houses || []).filter(item => item.confirmedPlate)
    .map(item => ({ ...item, historical: true, preview: true }));
  const outlines = saved && !settled ? { ...saved, houses: saved.houses.filter(item => !item.confirmedPlate) } : null;
  const measured = current.some(item => ['roof_matched', 'gate_only', 'roof_candidate'].includes(item.boundaryStatus));
  const geometry = settled && !measured && layouts.length ? restoreWitnessedLayout(current, layouts, selection) : current;
  const layers = mergeOutlines(outlines, geometry, scanning);
  const records = [...confirmations, ...archived];
  if (!records.length) return layers;
  const homes = layers.filter(item => !item.issue && !item.provisional && !item.roofReference && item.geometry && item.anchor);
  const matches = new Map();
  const separate = [];
  for (const record of records) {
    const owners = homes.filter(home => sameHome(home, record));
    if (owners.length === 1) {
      const group = matches.get(owners[0]) || [];
      group.push(record);
      matches.set(owners[0], group);
    } else {
      separate.push(record);
    }
  }
  const resolved = layers.map(home => {
    const group = matches.get(home);
    if (!group || home.blockStoredPlate) return home;
    if (home.confirmedPlate) {
      // Keep a contradictory independent observation attached to its own evidence.
      separate.push(...group.filter(record => record.confirmedPlate !== home.confirmedPlate && record.houseId !== home.id));
      return home;
    }
    if (!group.every(record => record.confirmedPlate === group[0].confirmedPlate)) {
      separate.push(...group);
      return home;
    }
    return { ...home, confirmedPlate: group[0].confirmedPlate, visiblePrefix: null, predictedPlate: null, savedConfirmation: group[0] };
  });
  // Multiple surveys can document the same number at the same gate.
  const pins = [];
  for (const record of separate) {
    if (!pins.some(pin => pin.confirmedPlate === record.confirmedPlate && sameHome(pin, record))) pins.push(record);
  }
  return [...resolved, ...pins];
}
