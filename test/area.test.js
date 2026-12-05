import assert from 'node:assert/strict';
import test from 'node:test';
import { areaFeature, areaFromCapture, boundsFromCorners, containsPoint, convexAreaCovers, polygonArea } from '../src/area.js';

test('rejects rectangles below the capture service minimum size', () => {
  assert.throws(() => boundsFromCorners(
    { lng: 101.934, lat: 2.7605 }, { lng: 101.9345, lat: 2.760504 },
  ), /at least 1 metre/);
});

test('rejects rectangles spanning more than half the globe', () => {
  assert.throws(() => boundsFromCorners({ lng: -170, lat: 2 }, { lng: 20, lat: 3 }), /antimeridian/);
});

test('rejects malformed polygon coordinates', () => {
  assert.throws(() => polygonArea([[101.93], [101.94], [101.95]]), /valid boundary points/);
});

test('retains click order and the first point when closing a concave six-point survey boundary', () => {
  const corners = [[101.93400112, 2.7605], [101.935, 2.7605], [101.935, 2.7608],
    [101.9345, 2.7608], [101.9345, 2.761], [101.934, 2.761]];
  const outline = areaFeature(polygonArea(corners, { preservePrecision: true }));
  assert.deepEqual(outline.geometry.coordinates[0], [...corners, corners[0]]);
  assert.equal(containsPoint([101.9348, 2.7609], outline), false);
  assert.throws(() => polygonArea([corners[0], corners[2], corners[1], corners[5]], { preservePrecision: true }), /boundary lines cross/);
});

test('reopening a stored survey preserves the exact polygon used to identify its next batch', () => {
  const vertices = [[101.93381987047277, 2.760538677867782], [101.93382114851316, 2.760575670839265],
    [101.93402926582779, 2.760829219322648], [101.93407117673772, 2.7605250163358517]];
  const restored = polygonArea(vertices, { preservePrecision: true });
  assert.deepEqual(areaFeature(restored).geometry.coordinates, [[...vertices, vertices[0]]]);
  assert.notDeepEqual(polygonArea(vertices).vertices, restored.vertices);
});

test('restores a saved rectangle whose final vertex closes the ring', () => {
  assert.deepEqual(areaFromCapture([
    [101.934, 2.7604], [101.9342, 2.7604], [101.9342, 2.7606], [101.934, 2.7606], [101.934, 2.7604],
  ]), { type: 'rectangle', bounds: [101.934, 2.7604, 101.9342, 2.7606] });
});

test('keeps a frontage point affected by rounding on the selection edge', () => {
  const selection = areaFeature({ type: 'rectangle', bounds: [101.934, 0, 101.9342, 0.0001] });
  assert.equal(containsPoint([101.9341, -6.776e-21], selection), true);
  assert.equal(containsPoint([101.9341, -0.000001], selection), false);
});

test('reuses a row only within a containing convex selection', () => {
  const narrow = { type: 'rectangle', bounds: [101.9342, 2.7607, 101.9348, 2.7608] };
  const wide = { type: 'rectangle', bounds: [101.934, 2.7606, 101.935, 2.7609] };
  const diagonal = polygonArea([[101.934, 2.761], [101.9352, 2.7607],
    [101.9351, 2.7605], [101.9339, 2.7608]]);
  const inside = polygonArea([[101.9342, 2.7609], [101.9348, 2.76075],
    [101.93475, 2.76065], [101.93415, 2.7608]]);
  const notched = polygonArea([[101.934, 2.7606], [101.935, 2.7606], [101.935, 2.7609],
    [101.9346, 2.7609], [101.9345, 2.76072], [101.9344, 2.7609], [101.934, 2.7609]]);
  assert.equal(convexAreaCovers(wide, narrow), true);
  assert.equal(convexAreaCovers(diagonal, inside), true);
  assert.equal(convexAreaCovers(narrow, wide), false);
  assert.equal(convexAreaCovers(notched, narrow), false);
});
