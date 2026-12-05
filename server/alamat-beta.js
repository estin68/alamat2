(() => {
  const get = (id) => document.getElementById(id);
  const claim = get('address-check');
  if (claim) {
    const address = get('address');
    const status = get('address-status');
    const check = get('check-address');
    const result = get('checked-address');
    const request = get('request-code');
    const entrance = get('entrance-preview');
    const example = get('example-gates');
    const nextSteps = get('address-next-steps');
    const streetName = /(?:^|[\s,])(?:jalan|jln\.?|lorong|lrg\.?|persiaran|lebuh|lingkaran|lengkok)\s+\S/i;
    let checked;
    let revision = 0;

    async function post(operation, value) {
      const response = await fetch('/v1/claim/' + operation, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ address: value, countryCode: 'MY' }),
        signal: AbortSignal.timeout(6500),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error?.message || 'Alamat is temporarily unavailable.');
      return data;
    }

    function reset() {
      revision += 1;
      checked = undefined;
      result.hidden = true;
      nextSteps.hidden = true;
      status.textContent = '';
      window.renderAlamatEntrance(entrance, null);
      example.hidden = Boolean(address.value.trim());
    }

    address.addEventListener('input', reset);
    get('edit-address').addEventListener('click', () => address.focus());

    function showNextSteps(preview, value) {
      let title = 'Review your address';
      let detail = 'Use the full address from a delivery label, including the house number, street and five-digit postcode.';
      let canEdit = true;
      if (preview.status === 'unsupported_country') {
        title = 'Use a Malaysian address';
        detail = 'Enter the address of the entrance in Malaysia you want to register.';
      } else if (preview.status === 'out_of_coverage' && streetName.test(value)) {
        title = 'This area is outside the pilot';
        detail = 'If you entered the correct address, check with the Alamat pilot team about coverage in your neighbourhood.';
        canEdit = false;
      } else if (!streetName.test(value) || preview.issues?.[0]?.field === 'street') {
        title = 'Add the exact street name';
        detail = 'Check a street sign or a recent delivery label. Enter the house number, then the Jalan or Lorong, followed by the Taman and postcode.';
      } else if (preview.issues?.[0]?.field === 'houseNumber') {
        title = 'Check the number on your gate';
        detail = 'Include any letter on the plate, such as 28A, and keep it separate from the street name.';
      } else if (preview.issues?.some(({ field }) => ['postcode', 'city', 'state', 'countryCode'].includes(field))) {
        title = 'Check the postcode and area';
        detail = 'Compare the five-digit postcode, Taman, city and state against the address on your delivery label.';
      }
      get('next-step-title').textContent = title;
      get('next-step-detail').textContent = detail;
      get('edit-address').hidden = !canEdit;
      nextSteps.hidden = false;
    }
    get('try-address').addEventListener('click', () => {
      if (request.disabled) return;
      reset();
      address.value = '28 Jalan Murni 3, Taman Seri Murni, 43000 Kajang, Selangor';
      example.hidden = true;
      address.focus();
    });

    claim.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (check.disabled || request.disabled) return;
      reset();
      const current = revision;
      const value = address.value.trim();
      check.disabled = true;
      status.textContent = 'Checking your address…';
      try {
        const preview = await post('preview', value);
        if (current !== revision) return;
        if (preview.status === 'entrance_details_needed') {
          checked = value;
          window.renderAlamatEntrance(entrance, { address: preview.address, streetOnly: true });
          status.textContent = 'Street found. We couldn’t confirm the entrance for No. ' + preview.address.houseNumber + '.';
          request.textContent = 'Add entrance details';
          result.hidden = false;
        } else if (preview.status === 'eligible' || preview.status === 'needs_review') {
          checked = value;
          window.renderAlamatEntrance(entrance, preview.entrancePreview || { address: preview.address });
          status.textContent = preview.status === 'eligible'
            ? 'This address is in the pilot. Check the details before requesting your code.'
            : 'This entrance needs a review. You can submit it for manual verification.';
          request.textContent = preview.status === 'eligible' ? 'Request my code' : 'Request an entrance review';
          result.hidden = false;
        } else {
          status.textContent = preview.status === 'out_of_coverage'
            ? 'This address is outside the current Alamat pilot area.'
            : preview.issues[0]?.message || 'Check the address and try again.';
          showNextSteps(preview, value);
        }
      } catch (error) {
        if (current === revision) status.textContent = error.message;
      } finally {
        check.disabled = false;
      }
    });

    request.addEventListener('click', async () => {
      if (!checked || address.value.trim() !== checked || request.disabled) return;
      request.disabled = true;
      address.readOnly = true;
      status.textContent = 'Submitting your request…';
      try {
        const data = await post('start', checked);
        location.assign('/alamat/address#request=' + encodeURIComponent(data.viewToken));
      } catch (error) {
        status.textContent = error.message;
        request.disabled = false;
        address.readOnly = false;
      }
    });
  }

  const settings = get('merchant-settings');
  if (settings) {
    const snippet = get('merchant-snippet');
    const status = get('copy-status');
    const escapeAttribute = (value) => value.replaceAll('&', '&amp;').replaceAll('"', '&quot;')
      .replaceAll('<', '&lt;').replaceAll('>', '&gt;');

    function updateSnippet() {
      const attributes = Array.from(new FormData(settings), ([key, value]) =>
        value.trim() && '  data-alamat-' + key + '="' + escapeAttribute(value.trim()) + '"').filter(Boolean);
      snippet.value = '<script defer src="' + location.origin + '/v1/checkout.v1.js?rev=4"\n'
        + [...attributes, '  data-alamat-autofill="true"'].join('\n') + '></script>';
      status.textContent = '';
    }

    settings.addEventListener('submit', (event) => event.preventDefault());
    settings.addEventListener('input', updateSnippet);
    get('copy-snippet').addEventListener('click', async () => {
      if (!settings.reportValidity()) return;
      try {
        await navigator.clipboard.writeText(snippet.value);
        status.textContent = 'Script copied.';
      } catch {
        snippet.focus();
        snippet.select();
        status.textContent = 'Script selected. Copy it to continue.';
      }
    });
    get('demo-shop').hidden = location.host !== '127.0.0.1:8101';
    updateSnippet();
  }
})();
