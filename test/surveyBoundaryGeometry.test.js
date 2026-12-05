import test from 'node:test';
import assert from 'node:assert/strict';
import { boundaryStrokes } from '../src/surveyBoundaryGeometry.js';

const geometry = { type: 'Polygon', coordinates: [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]] };
const lengths = (lines) => boundaryStrokes(geometry, lines)
  .filter(stroke => stroke.dashed)
  .map(stroke => stroke.path.map(({ lng, lat }) => [lng, lat]));

test('uncertain evidence only dashes the covered portion of a longer straight edge', () => {
  assert.deepEqual(lengths([[[0.5, 0], [1.5, 0]]]), [[[0.5, 0], [1.5, 0]]]);
});

test('an uncertain segment crossing the midpoint does not dash a confirmed boundary', () => {
  assert.deepEqual(lengths([[[1, -1], [1, 1]]]), []);
});

test('overlapping and reversed evidence clips to the boundary and keeps dashed corners joined', () => {
  assert.deepEqual(lengths([[[2.5, 0], [0.5, 0]], [[0, 0], [1.5, 0]], [[2, 0], [2, 3]]]),
    [[[0, 0], [1.5, 0], [2, 0], [2, 2]]]);
});
