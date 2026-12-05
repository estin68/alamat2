import test from 'node:test';
import assert from 'node:assert/strict';
import { placeSurveyLabels } from '../src/houseSurveyLabels.js';

function checkVisibleRow(width, height, pointFor) {
  const row = Array.from({ length: 18 }, (_, i) => ({
    id: String(i + 1), ...pointFor(i), address: true, radius: [0, 3, 7, 9, 15].includes(i) ? 15 : 18,
  }));
  const layout = placeSurveyLabels(row, width, height);
  assert.equal(layout.size, row.length);
  assert.deepEqual(placeSurveyLabels(row, width, height), layout);
  assert.ok(row.some(home => layout.get(home.id).x !== home.x || layout.get(home.id).y !== home.y));
  for (const [index, home] of row.entries()) {
    const position = layout.get(home.id);
    assert.ok(position.x >= home.radius && position.x <= width - home.radius);
    assert.ok(position.y >= 11 && position.y <= height - 11);
    for (const earlier of row.slice(0, index)) {
      const other = layout.get(earlier.id);
      assert.ok(Math.abs(other.x - position.x) >= home.radius + earlier.radius ||
        Math.abs(other.y - position.y) >= 22, `${home.id} and ${earlier.id} overlap`);
    }
  }
}

test('all 18 plate badges visible in a close frontage view and narrow map overview', () => {
  checkVisibleRow(720, 520, i => ({ x: 60 + i * 35, y: 220 + i * 6 }));
  checkVisibleRow(300, 330, i => ({ x: 21 + i * 15, y: 126 + i * 2 }));
  checkVisibleRow(320, 380, i => ({ x: 130, y: 19 + i * 20 }));
  checkVisibleRow(320, 330, i => ({ x: 3 + i * 1.1, y: 5 + i * 1.2 }));
});

test('plain house order dots yield to known plates and offscreen houses stay offscreen', () => {
  const dot = { id: 'order', x: 100, y: 30, radius: 11, address: false };
  const plate = { ...dot, address: true, radius: 16, id: 'plate' };
  const outside = { ...plate, x: -10, id: 'outside' };
  const layout = placeSurveyLabels([dot, outside, plate], 300, 300);
  assert.deepEqual([...layout], [['plate', { x: 100, y: 30 }]]);
});
