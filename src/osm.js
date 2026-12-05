export async function readOsm(text, name, isSample = false) {
  const document = new DOMParser().parseFromString(text, 'application/xml');
  if (document.documentElement.localName !== 'osm' || document.querySelector('parsererror')) {
    throw new Error('请选择有效的 map.osm 文件。');
  }

  const { default: convert } = await import('osmtogeojson');
  const converted = convert(document);
  const features = [];
  let buildings = 0;
  let roads = 0;
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];

  for (const feature of converted.features) {
    const { geometry, properties } = feature;
    if (!geometry) continue;
    const { type, coordinates } = geometry;
    let kind;
    let positions;

    if (properties.building && (type === 'Polygon' || type === 'MultiPolygon')) {
      kind = 'building';
      positions = coordinates.flat(type === 'Polygon' ? 1 : 2);
      buildings += 1;
    } else if (properties.highway && (type === 'LineString' || type === 'MultiLineString')) {
      kind = 'road';
      positions = type === 'LineString' ? coordinates : coordinates.flat(1);
      roads += 1;
    } else {
      continue;
    }

    for (const [lng, lat] of positions) {
      bounds[0] = Math.min(bounds[0], lng);
      bounds[1] = Math.min(bounds[1], lat);
      bounds[2] = Math.max(bounds[2], lng);
      bounds[3] = Math.max(bounds[3], lat);
    }

    features.push({
      type: 'Feature',
      geometry,
      properties: { kind },
    });
  }

  if (!features.length || !bounds.every(Number.isFinite)) {
    throw new Error('这个文件中没有可显示的 OSM 建筑或道路。');
  }

  return {
    name,
    isSample,
    bounds,
    buildings,
    roads,
    collection: { type: 'FeatureCollection', features },
  };
}
