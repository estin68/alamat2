import { createHash, randomBytes } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

const optionalFields = new Set(['address', 'name', 'phone']);
const tokenPattern = /^[A-Za-z0-9_-]{43}$/;

function tokenDigest(token) {
  return createHash('sha256').update(token).digest('hex');
}

export function createDeliveryShares({ filename = ':memory:', now = Date.now } = {}) {
  const database = new DatabaseSync(filename);
  database.exec(`
    CREATE TABLE IF NOT EXISTS delivery_shares (
      digest TEXT PRIMARY KEY,
      expires_at INTEGER NOT NULL,
      claimed_at INTEGER,
      payload TEXT NOT NULL
    );
  `);

  const removeExpired = database.prepare('DELETE FROM delivery_shares WHERE expires_at <= ?');
  const insert = database.prepare('INSERT INTO delivery_shares (digest, expires_at, payload) VALUES (?, ?, ?)');
  const redeem = database.prepare(`
    DELETE FROM delivery_shares
     WHERE digest = ? AND claimed_at IS NULL AND expires_at > ?
    RETURNING payload, expires_at
  `);

  return {
    issue(order, fields, ttlMs) {
      if (!Array.isArray(fields) || fields.some((field) => !optionalFields.has(field))) {
        throw new TypeError('Unsupported delivery field');
      }
      if (!Number.isSafeInteger(ttlMs) || ttlMs < 1 || ttlMs > 60 * 60 * 1000) {
        throw new RangeError('Invalid delivery lifetime');
      }

      const payload = { orderId: order.id, handoff: order.handoff };
      if (order.handoffEn) payload.handoffEn = order.handoffEn;
      for (const field of fields) {
        if (typeof order[field] === 'string' && order[field]) payload[field] = order[field];
      }
      if (payload.name && order.nameEn) payload.nameEn = order.nameEn;

      const createdAt = now();
      const expiresAt = createdAt + ttlMs;
      const token = randomBytes(32).toString('base64url');
      removeExpired.run(createdAt);
      insert.run(tokenDigest(token), expiresAt, JSON.stringify(payload));
      return { token, expiresAt };
    },

    claim(token, { withExpiry = false } = {}) {
      if (typeof token !== 'string' || !tokenPattern.test(token)) return null;
      const timestamp = now();
      // Older databases can contain already-claimed rows. Only a live grant can be taken.
      const row = redeem.get(tokenDigest(token), timestamp);
      if (!row) return null;
      const delivery = JSON.parse(row.payload);
      return withExpiry ? { delivery, expiresAt: row.expires_at } : delivery;
    },

    close() {
      database.close();
    },
  };
}
