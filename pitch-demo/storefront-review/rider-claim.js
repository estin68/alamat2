"use strict";

const riderMockPrefix = "alamat.rider.mock.v1.";
const riderTokenPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const samplePassPrefix = "alamat-demo:";
const riderBackend = window.alamatRiderBackend;

function isSamplePass(token) {
  return token.startsWith(samplePassPrefix) && riderTokenPattern.test(token.slice(samplePassPrefix.length));
}

function isUsedRiderRecord(record) {
  return Number.isSafeInteger(record?.expiresAt) && (record.status === "used" || record.status === "delivered");
}

function consumeRiderRecord(key, signal, sample) {
  if (signal.aborted) return null;
  let record;
  try {
    const stored = localStorage.getItem(key);
    // A portable sample describes only a fictional order. Merchant UUIDs require prior issuance.
    record = stored === null && sample
      ? { status: "issued", expiresAt: Date.now() + 30 * 60 * 1000, gateFixture: true, photoAllowed: false }
      : JSON.parse(stored);
  } catch (error) {
    if (error instanceof SyntaxError) return null;
    throw error;
  }
  if (isUsedRiderRecord(record)) return { status: "used" };
  if (record?.status !== "issued" || !Number.isSafeInteger(record.expiresAt) ||
      record.expiresAt <= Date.now() || typeof record.gateFixture !== "boolean" ||
      typeof record.photoAllowed !== "boolean") return null;

  const { expiresAt, gateFixture, photoAllowed } = record;
  const waypoint = normalizeDemoWaypoint(record.waypoint);
  if (record.waypoint != null && !waypoint) return null;
  const streetView = waypoint && photoAllowed ? normalizeDemoStreetView(record.streetView) : null;
  if (record.streetView != null && !streetView) return null;
  localStorage.setItem(key, JSON.stringify({ status: "used", expiresAt }));
  return { status: "claimed", expiresAt, gateFixture, photoAllowed, sample, waypoint, streetView };
}

// An exclusive read/write transaction serializes fallback claimants in browsers
// without Web Locks. The lock database never stores a token or delivery field.
function claimWithBrowserTransaction(key, signal, sample) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open("alamat.rider.mock.lock", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("lock");
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      const transaction = db.transaction("lock", "readwrite");
      let result;
      transaction.oncomplete = () => { db.close(); resolve(result); };
      transaction.onabort = () => { db.close(); reject(transaction.error); };
      transaction.objectStore("lock").get(0).onsuccess = () => {
        try {
          result = consumeRiderRecord(key, signal, sample);
        } catch (error) {
          transaction.abort();
          reject(error);
        }
      };
    };
  });
}

async function claimRiderPass(token, signal) {
  if (signal.aborted) return null;
  const sample = !riderBackend && isSamplePass(token);
  if (!sample && !riderTokenPattern.test(token)) return null;
  // A first-party script may supply this adapter when the team connects Backend.
  // It must authenticate the rider and return only approved fields on success.
  // A claimed reply may carry gateLabel, approach, photoDataUrl and
  // verifiedEntrance: {latitude, longitude}. A refusal carries only its status.
  if (riderBackend) return riderBackend.claim(token, { signal });

  const key = riderMockPrefix + token;
  if (navigator.locks) {
    return navigator.locks.request(key, { signal }, () => consumeRiderRecord(key, signal, sample));
  }
  return claimWithBrowserTransaction(key, signal, sample);
}
