import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createDeliveryShares } from '../server/deliveryShares.js';

const order = {
  id: 'B1042',
  handoff: 'Meeting point',
  address: 'No. 28',
  name: 'Resident',
  phone: 'Test phone',
};

test('shares only opted-in fields and consumes the same token on the first claim', (t) => {
  const shares = createDeliveryShares();
  t.after(() => shares.close());

  const { token } = shares.issue(order, ['address'], 60_000);
  assert.deepEqual(shares.claim(token), { orderId: 'B1042', handoff: 'Meeting point', address: 'No. 28' });
  assert.equal(shares.claim(token), null);
});

test('a delivery with no optional fields exposes only the handoff and order reference', (t) => {
  const shares = createDeliveryShares();
  t.after(() => shares.close());

  const { token } = shares.issue(order, [], 60_000);
  assert.deepEqual(shares.claim(token), { orderId: 'B1042', handoff: 'Meeting point' });
  assert.throws(() => shares.issue(order, ['internalNotes'], 60_000), TypeError);
});

test('shares both handoff translations and releases a translated demo name only when opted in', (t) => {
  const shares = createDeliveryShares();
  t.after(() => shares.close());
  const bilingual = { ...order, handoff: '交收点', handoffEn: 'Meeting point', name: '示例姓名', nameEn: 'Demo name' };
  const required = { orderId: order.id, handoff: bilingual.handoff, handoffEn: bilingual.handoffEn };

  const restricted = shares.issue(bilingual, ['phone'], 60_000);
  assert.deepEqual(shares.claim(restricted.token), { ...required, phone: order.phone });
  const withName = shares.issue(bilingual, ['name'], 60_000);
  assert.deepEqual(shares.claim(withName.token), { ...required, name: bilingual.name, nameEn: bilingual.nameEn });
});

test('unused delivery tokens stop working at expiry', (t) => {
  let time = 1000;
  const shares = createDeliveryShares({ now: () => time });
  t.after(() => shares.close());

  const { token } = shares.issue(order, ['name', 'phone'], 20);
  assert.equal(shares.claim('wrong token'), null);
  time = 1020;
  assert.equal(shares.claim(token), null);
});

test('redeeming a persisted share removes its payload and keeps legacy claimed tokens spent', () => {
  const directory = mkdtempSync(join(tmpdir(), 'alamat-shares-'));
  const filename = join(directory, 'shares.sqlite3');
  const shares = createDeliveryShares({ filename, now: () => 1000 });
  const db = new DatabaseSync(filename);
  try {
    const old = shares.issue(order, ['phone'], 1000);
    db.exec('UPDATE delivery_shares SET claimed_at = 1000');
    assert.equal(shares.claim(old.token), null);
    const fresh = shares.issue(order, ['address'], 2000);
    assert.deepEqual(shares.claim(fresh.token, { withExpiry: true }), {
      expiresAt: 3000, delivery: { orderId: 'B1042', handoff: 'Meeting point', address: 'No. 28' },
    });
    assert.equal(db.prepare('SELECT COUNT(*) AS n FROM delivery_shares WHERE expires_at = 3000').get().n, 0);
    assert.equal(shares.claim(fresh.token), null);
  } finally {
    db.close();
    shares.close();
    rmSync(directory, { recursive: true });
  }
});
