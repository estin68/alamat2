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
  return postJson('/api/delivery-shares', { addressRef, handoffMode, fields });
}

export function claimDeliveryShare(token) {
  return postJson('/api/delivery-shares/claim', { token });
}

export function renderDeliveryDetails(container, delivery) {
  const rows = [['Handoff instructions', delivery.handoff], ['Full address', delivery.address],
    ['Recipient name', delivery.name], ['Phone number', delivery.phone]];
  container.replaceChildren();
  for (const [label, value] of rows) {
    if (!value) continue;
    const row = document.createElement('div');
    const term = document.createElement('dt');
    const detail = document.createElement('dd');
    term.textContent = label;
    detail.textContent = value;
    row.append(term, detail);
    container.append(row);
  }
}
