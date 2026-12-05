import { randomBytes } from 'node:crypto';

const street = 'Jalan Murni 3';
const area = 'Taman Seri Murni · 43000';
const sites = [
  {
    id: 'west', gate: '红棕色铁门',
    approach: '沿街找深绿铁门旁的红棕色铁门，在门外交收。',
    approachEn: 'Look for the reddish-brown metal gate next to the dark green one. Meet outside the reddish-brown gate.',
  },
  {
    id: 'east', gate: '深绿色铁门',
    approach: '沿街找红棕色铁门旁的深绿色铁门，在门外交收。',
    approachEn: 'Look for the dark green metal gate next to the reddish-brown one. Meet outside the dark green gate.',
  },
];
const retention = 30 * 60 * 1000;

export function compareHouseNumbers(number, readings) {
  const candidates = sites.map(({ id, gate }, index) => {
    const { source, number: observed } = readings[index];
    const status = source === 'missing' ? 'missing' : observed === null ? 'unreadable'
      : observed === number ? 'matching' : 'conflict';
    return { id, gate, number: observed, status };
  });
  const matches = candidates.filter((candidate) => candidate.status === 'matching');
  const resolved = candidates.every(({ status }) => status === 'matching' || status === 'conflict');
  const candidateId = resolved && matches.length === 1 ? matches[0].id : null;

  return {
    candidates,
    candidateId,
    status: candidateId ? 'candidate' : 'review',
  };
}

export function createPitchAddressEvidence({ now = Date.now } = {}) {
  const investigations = new Map();
  const addresses = new Map();

  function currentRecord(records, id) {
    const record = records.get(id);
    if (!record) return null;
    if (record.expiresAt <= now()) {
      records.delete(id);
      return null;
    }
    return record;
  }

  function newRef() {
    return randomBytes(24).toString('base64url');
  }

  return {
    investigate(number, readings) {
      for (const records of [investigations, addresses]) {
        for (const [id, record] of records) {
          if (record.expiresAt <= now()) records.delete(id);
        }
      }

      const result = compareHouseNumbers(number, readings);
      if (!result.candidateId) return { ...result, evidenceId: null };
      const evidenceId = newRef();
      investigations.set(evidenceId, {
        candidateId: result.candidateId, number, expiresAt: now() + retention,
      });
      return { ...result, evidenceId };
    },

    confirm(evidenceId, candidateId) {
      const investigation = currentRecord(investigations, evidenceId);
      if (!investigation || investigation.candidateId !== candidateId) return null;
      if (investigation.savedAddress) return investigation.savedAddress;

      const ref = newRef();
      const address = {
        ref, code: 'ALM-' + randomBytes(3).toString('hex').toUpperCase(),
        number: investigation.number, street, area,
      };
      addresses.set(ref, { address, site: sites.find((site) => site.id === candidateId), expiresAt: now() + retention });
      investigation.savedAddress = address;
      return address;
    },

    delivery(ref, mode) {
      const record = currentRecord(addresses, ref);
      if (!record || !['door', 'meeting'].includes(mode)) return null;
      const { address, site } = record;
      return {
        address: `${address.number}, ${address.street}, ${address.area}`,
        handoff: mode === 'door'
          ? `${street}。${site.approach}`
          : `${street} 路口，住户到路口交收。`,
        handoffEn: mode === 'door'
          ? `${street}. ${site.approachEn}`
          : `Meet the resident at the junction on ${street}.`,
      };
    },
  };
}
