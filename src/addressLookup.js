import { HOUSE_NUMBER } from './addressApi.js';
import { containsPoint } from './area.js';
import { distanceBetween } from './lineGeometry.js';
import { streetName } from './addressStreetSearch.js';

const GEOCODER = 'https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/';
const TERRACE_NEIGHBOR_METERS = 11;
const normalize = (value = '') => value.normalize('NFKC').trim().toLowerCase().replace(/\s+/g, ' ');
const addressParts = (address) => address.match(/^\s*(?:no\.\s*)?([0-9]+[a-z]?)\s+(.+)/i);

export async function lookupStreetAddress(number, street, scope, signal) {
  const { postcode, locality, city, state } = scope;
  const { candidates = [] } = await geocode('findAddressCandidates', {
    SingleLine: [`${number} ${street}`, locality, `${postcode} ${city}`, state, 'Malaysia'].join(', '),
    sourceCountry: 'MYS', category: 'Point Address', maxLocations: '4',
    outFields: 'Addr_type,AddNum,StAddr,Nbrhd,District,City,Subregion,Region,Postal,Country',
  }, signal);
  return candidates.flatMap(({ attributes, location }) => {
    const [, matchedNumber, matchedStreet] = typeof attributes?.StAddr === 'string' ? addressParts(attributes.StAddr) ?? [] : [];
    const fields = [attributes?.Nbrhd, attributes?.District, attributes?.City, attributes?.Subregion].filter(Boolean);
    const point = [location?.x, location?.y];
    if (attributes?.Addr_type !== 'PointAddress' || attributes.Country !== 'MYS' || attributes.Postal !== postcode
      || matchedNumber?.toUpperCase() !== number || String(attributes.AddNum).toUpperCase() !== number
      || streetName(matchedStreet) !== streetName(street) || !point.every(Number.isFinite)
      || !fields.some((field) => normalize(field) === normalize(locality))
      || (attributes.Region && normalize(attributes.Region) !== normalize(state))) return [];
    return [{ number, point, source: 'provider' }];
  });
}

async function geocode(operation, params, signal) {
  const url = new URL(operation, GEOCODER);
  url.search = new URLSearchParams({ f: 'json', forStorage: 'false', locationType: 'rooftop', ...params });
  const response = await fetch(url, { cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]) });
  if (!response.ok) throw new Error('无法查询地址。');
  const data = await response.json();
  if (data.error && data.error.code !== 404) throw new Error('地址服务暂时无法查询。');
  return data;
}

function roofOwners(footprints, point) {
  return new Map(footprints.filter((shape) => containsPoint(point, shape)).map((shape) => [shape.id, shape]));
}

function pointAddress(record, location, selection, expectedStreet, buildingFootprints, excludedAddresses) {
  const number = typeof record?.AddNum === 'string' ? record.AddNum.trim().toUpperCase() : '';
  if (record?.Addr_type !== 'PointAddress' || !HOUSE_NUMBER.test(number)) return null;
  const point = [location?.x, location?.y];
  if (!point.every(Number.isFinite)) return null;
  if (excludedAddresses.some((shape) => (!shape.number || shape.number === number) && containsPoint(point, shape))) return null;
  let roofHouseId;
  if (!containsPoint(point, selection)) {
    const owners = roofOwners(buildingFootprints, point);
    if (owners.size !== 1) return null;
    [roofHouseId] = owners.keys();
  }

  const address = record.StAddr || record.Address;
  const parsed = typeof address === 'string' && addressParts(address);
  if (!parsed || parsed[1].toUpperCase() !== number) return null;
  const street = normalize(parsed[2]);
  if (expectedStreet && street !== expectedStreet) return null;
  const formatted = typeof record.Match_addr === 'string' ? record.Match_addr : address;
  const context = addressParts(formatted)?.[2] ?? parsed[2];
  return { number, street, address: formatted, context, point, ...(roofHouseId && { roofHouseId }) };
}

async function scan(inputs, request, signal) {
  const results = [];
  let next = 0;
  let failures = 0;
  async function worker() {
    while (next < inputs.length) {
      signal.throwIfAborted();
      const input = inputs[next++];
      try {
        results.push(...await request(input));
      } catch {
        signal.throwIfAborted();
        failures += 1;
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(inputs.length, 4) }, worker));
  return { results, failures };
}

function missingRowNumbers(addresses, houseCount, checkRowEnds) {
  if (addresses.some(({ number, ambiguous }) => ambiguous || !/^\d+$/.test(number))) return [];
  const values = new Set(addresses.map(({ number }) => Number(number)));
  const first = Math.min(...values);
  const last = Math.max(...values);
  // Check a single missing even/odd address by exact directory lookup in a short row.
  if (values.size === 2 && last - first === 4 && houseCount >= 3) return [String(first + 2)];
  if (values.size < 3 || (last - first) / 2 + 1 > houseCount + (checkRowEnds ? 2 : 0)) return [];
  if ([...values].some((value) => (value - first) % 2)
    || [...values].filter((value) => values.has(value + 2)).length < 2) return [];

  const missing = [];
  for (let value = first + 2; value < last; value += 2) {
    if (!values.has(value)) missing.push(String(value));
  }
  if (checkRowEnds && values.size >= Math.ceil(houseCount * 0.6)) {
    if (first > 2) missing.push(String(first - 2));
    if (last <= 99_999_997) missing.push(String(last + 2));
  }
  return missing;
}

export async function lookupAreaAddresses({
  positions, footprints, neighborAnchors = new Map(footprints.map(({ id, anchor }) => [id, anchor])),
  excludedAddresses = [], selection, street, bounds, referenceNumbers = [], checkRowEnds = false, signal,
}) {
  const expectedStreet = normalize(street);
  const buildingFootprints = footprints.filter(({ estimated }) => !estimated);
  const { results, failures } = await scan(positions, async ([lng, lat]) => {
    const data = await geocode('reverseGeocode', { location: `${lng},${lat}`, featureTypes: 'PointAddress' }, signal);
    const match = pointAddress(data.address, data.location, selection, expectedStreet, buildingFootprints, excludedAddresses);
    return match ? [match] : [];
  }, signal);
  if (failures && failures === positions.length) throw new Error('地址服务暂时无法查询。请重试。');

  const unique = new Map();
  function collect(match) {
    const key = `${match.street}\n${match.number}`;
    const previous = unique.get(key);
    if (!previous) unique.set(key, match);
    else if (distanceBetween(previous.point, match.point) > 1
      || (previous.roofHouseId && match.roofHouseId && previous.roofHouseId !== match.roofHouseId)) previous.ambiguous = true;
  }
  results.forEach(collect);

  let followupFailures = 0;
  if (expectedStreet && results.length) {
    const gaps = missingRowNumbers([...unique.values()], positions.length, checkRowEnds);
    const missing = [...new Set([...referenceNumbers, ...gaps])].filter((number) => !unique.has(`${expectedStreet}\n${number}`));
    const context = results[0].context;
    const followup = await scan(missing, async (number) => {
      const data = await geocode('findAddressCandidates', {
        SingleLine: `${number} ${context}`, searchExtent: bounds.join(','), category: 'Point Address', maxLocations: '3',
        outFields: 'Addr_type,AddNum,StAddr,Match_addr',
      }, signal);
      return (data.candidates ?? []).map(({ attributes, location }) =>
        pointAddress(attributes, location, selection, expectedStreet, buildingFootprints, excludedAddresses))
        .filter((match) => match?.number === number);
    }, signal);
    followup.results.forEach(collect);
    followupFailures = followup.failures;
  }

  const addresses = [...unique.values()].sort((a, b) => a.number.localeCompare(b.number, undefined, { numeric: true }));
  const byNumber = new Map();
  const matchesByHouse = new Map();
  const nearby = [...neighborAnchors];
  for (const match of addresses) {
    if (match.ambiguous) continue;
    if (expectedStreet) byNumber.set(match.number, match);
    const owners = roofOwners(buildingFootprints, match.point);
    if (owners.size !== 1) continue;
    const [[id, roof]] = owners;
    const anchor = neighborAnchors.get(id) ?? roof.anchor;
    // A pin can land inside a neighbor's roof on a terrace, even for mapped outlines.
    if (anchor && nearby.some(([other, point]) => other !== id && point
      && distanceBetween(anchor, point) <= TERRACE_NEIGHBOR_METERS)) continue;
    const matches = matchesByHouse.get(id) ?? [];
    matchesByHouse.set(id, [...matches, match]);
  }

  const byHouse = new Map();
  for (const [id, matches] of matchesByHouse) {
    if (matches.length === 1) byHouse.set(id, matches[0]);
  }
  return { byHouse, byNumber, addresses, failures: failures + followupFailures };
}
