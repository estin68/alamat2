import { getLanguage, setText } from './language.js';

async function postJson(path, input) {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  if (response.status === 410) return null;
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    const problem = new Error('Delivery service unavailable');
    problem.code = failure?.error;
    throw problem;
  }
  return response.json();
}

export function investigateAddress(number, coverage) {
  return postJson('/api/address-evidence', { number, coverage });
}

export function confirmAddressEvidence(evidenceId, candidateId) {
  return postJson('/api/address-evidence/confirm', { evidenceId, candidateId });
}

export function issueDeliveryShare(addressRef, handoffMode, fields) {
  return postJson('/api/delivery-shares', { addressRef, handoffMode, fields, lang: getLanguage() });
}

export function claimDeliveryShare(token) {
  return postJson('/api/delivery-shares/claim', { token });
}

export function renderDeliveryDetails(container, delivery) {
  const rows = [
    ['交收指引', 'Handoff instructions', delivery.handoff, delivery.handoffEn],
    ['完整地址', 'Full address', delivery.address],
    ['收件人姓名', 'Recipient name', delivery.name, delivery.nameEn],
    ['联系电话', 'Phone number', delivery.phone],
  ];
  container.replaceChildren();
  for (const [label, labelEn, value, valueEn] of rows) {
    if (!value) continue;
    const row = document.createElement('div');
    const term = document.createElement('dt');
    const detail = document.createElement('dd');
    row.append(term, detail);
    container.append(row);
    setText(term, label, labelEn);
    setText(detail, value, valueEn);
  }
}
