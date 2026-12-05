/* First-party page for both website claims and checkout consent. */
(() => {
  const get = (id) => document.getElementById(id);
  const form = get('address-form');
  const status = get('status');
  const copyStatus = get('copy-status');
  const params = new URLSearchParams(location.hash.slice(1));
  let viewToken = params.get('request');
  const invite = params.get('invite');

  // A resident may open the invite in the existing checkout popup.
  window.addEventListener('hashchange', () => window.location.reload());

  async function post(operation, body) {
    const response = await fetch('/v1/claim/' + operation, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(operation === 'entrance-evidence' ? 25000 : 8000),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error?.message || 'Alamat is temporarily unavailable.');
    return data;
  }

  function setView(value) {
    viewToken = value;
    history.replaceState(null, '', '#request=' + encodeURIComponent(value));
  }

  function displayIssues(issues = []) {
    const list = get('issues');
    list.replaceChildren();
    list.hidden = !issues.length;
    for (const issue of issues) {
      const item = document.createElement('li');
      item.textContent = issue.message;
      list.append(item);
    }
  }

  function setStage(stage, title, accent, description) {
    const label = get('claim-stage');
    label.textContent = stage;
    label.hidden = !stage;
    get('claim-title').textContent = title;
    get('claim-accent').textContent = accent;
    status.textContent = description;
    copyStatus.textContent = '';
  }

  function showForm() {
    setStage('', 'Request your', 'Alamat Code.', 'Enter the Malaysian address for your entrance.');
    form.hidden = false;
  }

  function showDelivery(details = {}) {
    get('recognition-hint').textContent = details.recognitionHint || '';
    get('recognition-row').hidden = !details.recognitionHint;
    get('handoff-notes').textContent = details.handoffNotes || '';
    get('handoff-row').hidden = !details.handoffNotes;
    get('recognition-input').value = details.residentRecognitionHint || '';
    get('recognition-input').placeholder = details.recognitionHint || 'e.g. Blue gate beside the white pillar';
    get('handoff-input').value = details.handoffNotes || '';
  }

  function show(info) {
    form.hidden = true;
    get('confirm-panel').hidden = true;
    get('request-id').textContent = info.requestId || '';
    get('request-reference').hidden = info.status !== 'pending_review';
    get('verified').hidden = !['ready', 'approved'].includes(info.status);
    const preview = info.entrancePreview;
    const needsDetails = info.status === 'entrance_details_needed';
    const locatedEntrance = info.streetMap?.location?.kind === 'verified_entrance';
    const hasMap = needsDetails || locatedEntrance;
    const hasEvidence = Boolean(info.entranceEvidence);
    if (window.renderAlamatEntrance) {
      window.renderAlamatEntrance(get('entrance-preview'), hasEvidence ? { address: info.address, streetOnly: true,
        note: 'Entrance details submitted for review.' } : locatedEntrance ? null : preview);
      get('example-gates').hidden = Boolean(preview) || hasMap || hasEvidence;
    }
    get('entrance-review').hidden = !needsDetails;
    get('entrance-map-panel').hidden = !hasMap;
    get('claim-heading').closest('main').classList.toggle('has-entrance-review', hasMap);
    if (hasMap) window.alamatEntranceReview.show(info);
    if (needsDetails) {
      const house = 'No. ' + info.address.houseNumber;
      const reference = info.streetMap.location?.houseNumber;
      const description = reference
        ? 'Alamat found the street and focused the map near a numbered reference. Confirm the gate for ' + house + '.'
        : 'Alamat found ' + info.address.street + '. Help us match ' + house + ' to the right gate.';
      setStage('Entrance needs confirmation', 'Confirm your', 'entrance.', description);
      return;
    }
    if (info.status === 'pending_review') {
      if (info.merchantName) {
        setStage('Checkout request', 'Waiting for', 'resident approval.',
          'Only the verified resident can share the address. If you need help, give this reference to the Alamat pilot team.');
      } else if (hasEvidence) {
        setStage('Entrance details received', 'Awaiting', 'entrance review.',
          (info.entranceEvidence === 'photo' ? 'Your photo' : 'Your entrance pin') +
          ' was saved for the Alamat pilot team. Keep this reference to follow up.');
      } else {
        setStage('Application received', 'Awaiting', 'verification.',
          'Share your request reference with the Alamat pilot team. Open your confirmation link once they have verified your entrance.');
      }
      return;
    }
    get('alamat-code').textContent = info.alamatCode;
    const { houseNumber, street, locality, postcode } = info.address;
    get('approved-address').textContent = [houseNumber + ' ' + street, locality, postcode].join(', ');
    get('gate').textContent = info.entrance.lat + ', ' + info.entrance.lng;
    get('approach').textContent = info.approachStreet;
    showDelivery(info.deliveryDetails);
    get('delivery-edit').hidden = info.status !== 'ready';
    get('merchant').textContent = info.merchantName ? 'Share these details with ' + info.merchantName + '?' : '';
    get('merchant').hidden = !info.merchantName || info.status === 'approved';
    get('approve').hidden = !info.merchantName || info.status !== 'ready';
    if (info.status === 'approved') {
      setStage('Checkout approved', 'Address', 'shared.', 'You can return to checkout.');
    } else if (info.merchantName) {
      setStage('Checkout request', 'Review this', 'checkout.', 'Check which shop will receive your delivery details.');
    } else {
      setStage('Entrance verified', 'Your Alamat', 'Code is ready.',
        'Use this code at participating shops and approve each delivery share when you check out.');
    }
  }

  async function render() {
    show(await post('status', { viewToken }));
  }

  async function action(button, work) {
    button.disabled = true;
    try {
      await work();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  window.alamatEntranceReview?.bind(async (evidence) => {
    show(await post('entrance-evidence', { viewToken, ...evidence }));
    const heading = get('claim-heading');
    heading.tabIndex = -1;
    heading.focus();
  });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    void action(form.querySelector('button'), async () => {
      const request = await post('start', { address: get('address').value });
      setView(request.viewToken);
      displayIssues(request.issues);
      await render();
    });
  });
  get('confirm').addEventListener('click', (event) => {
    void action(event.currentTarget, async () => {
      const claim = await post('confirm', { invite });
      setView(claim.viewToken);
      await render();
    });
  });
  get('approve').addEventListener('click', (event) => {
    void action(event.currentTarget, async () => {
      await post('approve', { viewToken });
      await render();
    });
  });
  get('delivery-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const message = get('delivery-status');
    const controls = [...event.currentTarget.elements, get('approve')];
    if (controls.some((control) => control.disabled)) return;
    // Keep the resident's edits and the merchant's approval on the same saved instructions.
    for (const control of controls) control.disabled = true;
    message.textContent = 'Saving…';
    post('delivery-details', {
      recognitionHint: get('recognition-input').value,
      handoffNotes: get('handoff-input').value,
    }).then(({ deliveryDetails }) => {
      showDelivery(deliveryDetails);
      message.textContent = 'Delivery details saved.';
    }).catch((error) => {
      message.textContent = error.message;
    }).finally(() => {
      for (const control of controls) control.disabled = false;
    });
  });
  function copyOnClick(buttonId, valueId, message) {
    get(buttonId).addEventListener('click', async () => {
      const value = get(valueId);
      try {
        await navigator.clipboard.writeText(value.textContent);
        copyStatus.textContent = message;
      } catch {
        const selection = window.getSelection();
        const range = document.createRange();
        range.selectNodeContents(value);
        selection.removeAllRanges();
        selection.addRange(range);
        copyStatus.textContent = 'Text selected. Copy it to continue.';
      }
    });
  }
  copyOnClick('copy-reference', 'request-id', 'Request reference copied.');
  copyOnClick('copy-code', 'alamat-code', 'Code copied.');

  if (invite) {
    setStage('Pilot invitation', 'Confirm your', 'entrance.',
      'Confirm this invitation to see the Alamat Code for your verified entrance.');
    get('confirm-panel').hidden = false;
  } else if (viewToken) {
    render().catch((error) => setStage('', 'Request', 'unavailable.', error.message));
  } else {
    post('status', {}).then((info) => {
      if (info.status === 'ready') show(info);
      else showForm();
    }).catch(showForm);
  }
})();
