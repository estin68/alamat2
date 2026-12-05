/* Alamat Address Checker v1. Embed on a standard HTML checkout form. */
(() => {
  const script = document.currentScript;
  const config = script?.dataset;
  if (!config?.alamatSite || !config.alamatForm || !config.alamatAddress) return;

  const form = document.querySelector(config.alamatForm);
  if (!(form instanceof HTMLFormElement) || form.hasAttribute('data-alamat-attached')) return;
  const addressInputs = [...form.querySelectorAll(config.alamatAddress)];
  if (!addressInputs.length) return;
  const autofill = config.alamatAutofill === 'true';
  const address2 = autofill && config.alamatAddress2 ? form.querySelector(config.alamatAddress2) : null;
  const fields = {
    postcode: config.alamatPostcode && form.querySelector(config.alamatPostcode),
    city: config.alamatCity && form.querySelector(config.alamatCity),
    state: config.alamatState && form.querySelector(config.alamatState),
    countryCode: config.alamatCountry && form.querySelector(config.alamatCountry),
  };
  const addressLines = [...new Set([...addressInputs, address2].filter(Boolean))];
  const inputs = new Set([...addressLines, ...Object.values(fields).filter(Boolean)]);
  const feedback = (config.alamatFeedback && form.querySelector(config.alamatFeedback))
    || form.appendChild(document.createElement('div'));
  feedback.setAttribute('role', 'status');
  feedback.setAttribute('aria-live', 'polite');
  form.setAttribute('data-alamat-attached', '');
  const endpoint = new URL('checkout/' + encodeURIComponent(config.alamatSite) + '/check', script.src);
  let useAlamat = config.alamatUse && form.querySelector(config.alamatUse);
  let codeInput = config.alamatCode && form.querySelector(config.alamatCode);
  if (autofill && (!codeInput || !useAlamat)) {
    const widget = document.createElement('div');
    widget.className = 'alamat-checkout';
    if (!codeInput) {
      const label = document.createElement('label');
      label.textContent = 'Alamat Code (optional)';
      codeInput = document.createElement('input');
      codeInput.type = 'text';
      codeInput.autocomplete = 'off';
      codeInput.spellcheck = false;
      codeInput.autocapitalize = 'characters';
      codeInput.maxLength = 24;
      label.append(codeInput);
      widget.append(label);
    }
    if (!useAlamat) {
      useAlamat = document.createElement('button');
      useAlamat.type = 'button';
      useAlamat.textContent = 'Use Alamat';
      widget.append(useAlamat);
    }
    const first = addressInputs[0];
    (first.closest('label') || first).before(widget);
  }
  const blockingIssues = new Set([
    'unsupported_country', 'country_unverified', 'invalid_postcode', 'conflicting_postcode',
    'postcode_locality_mismatch', 'pilot_city_mismatch', 'pilot_state_mismatch',
  ]);

  let timer;
  let pending;
  let lastQuick;
  let resuming = false;
  let applyingAddress = false;
  let resetSharing;
  let pendingReset;

  function finishReset() {
    if (!pendingReset || pendingReset.eventPhase !== Event.NONE) return;
    const didReset = !pendingReset.defaultPrevented;
    pendingReset = undefined;
    if (didReset) {
      cancelPending();
      lastQuick = undefined;
      feedback.replaceChildren();
    }
    resetSharing?.(didReset);
  }

  form.addEventListener('reset', (event) => {
    // Native validation can run immediately after form.reset(), before the next microtask.
    if (useAlamat) codeInput?.setCustomValidity('');
    pendingReset = event;
    queueMicrotask(finishReset);
  });
  for (const type of ['submit', 'input', 'change', 'click', 'focusout']) {
    form.addEventListener(type, finishReset, true);
  }

  function outsideMalaysia(data) {
    return data.countryCode && data.countryCode.toUpperCase() !== 'MY';
  }

  function countryRestriction() {
    return {
      status: 'fix', source: 'local',
      issues: [{
        field: 'countryCode', code: 'unsupported_country',
        message: 'Alamat supports Malaysian addresses only.',
      }],
    };
  }

  function payload() {
    const address = addressLines.map((input) => input.value.trim()).filter(Boolean).join(', ');
    const result = { address };
    for (const [key, input] of Object.entries(fields)) {
      if (input?.value.trim()) result[key] = input.value.trim();
    }
    return result;
  }

  function missingRequiredAddressLine() {
    return addressLines.some((input) => input.required && input.willValidate && !input.value.trim());
  }

  function fillAddress(address) {
    const { houseNumber, street, locality, postcode, city, state, countryCode } = address || {};
    if (countryCode !== 'MY' || !houseNumber || !street || !locality || !/^\d{5}$/.test(postcode)
        || addressInputs.length !== 1 || !fields.postcode || (config.alamatAddress2 && !address2)) return false;
    const line1 = houseNumber + ' ' + street;
    const mapped = [[addressInputs[0], address2 ? line1 : line1 + ', ' + locality], [fields.postcode, postcode]];
    if (address2) mapped.push([address2, locality]);
    for (const [attribute, key, value] of [
      ['alamatCity', 'city', city], ['alamatState', 'state', state], ['alamatCountry', 'countryCode', countryCode],
    ]) {
      if (config[attribute]) mapped.push([fields[key], value]);
    }
    const changes = new Map();
    for (const [input, value] of mapped) {
      if (!input || !form.contains(input) || !value || input.matches(':disabled') || input.readOnly
          || changes.has(input) || input === codeInput) return false;
      if (input instanceof HTMLSelectElement) {
        if (input.multiple) return false;
        const labels = value === 'MY' && input === fields.countryCode ? ['my', 'malaysia'] : [value.toLowerCase()];
        const options = [...input.options].filter((option) => !option.matches(':disabled') &&
          (labels.includes(option.value.trim().toLowerCase()) || labels.includes(option.label.trim().toLowerCase())));
        if (options.length !== 1 || !options[0].value) return false;
        changes.set(input, options[0].value);
      } else {
        if (!['textarea', 'text', 'search', 'tel', 'hidden'].includes(
          input.tagName === 'TEXTAREA' ? 'textarea' : input.tagName === 'INPUT' ? input.type : ''
        ) || (input.maxLength >= 0 && value.length > input.maxLength)
          || (input.type === 'hidden' && (input !== fields.countryCode || input.value !== value))) return false;
        changes.set(input, value);
      }
    }
    const editedFields = [...changes].filter(([input, value]) => input.value !== value);
    cancelPending();
    lastQuick = undefined;
    feedback.replaceChildren();
    applyingAddress = true;
    try {
      for (const [input, value] of editedFields) input.value = value;
      for (const [input] of editedFields) {
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
      }
    } finally {
      applyingAddress = false;
    }
    return true;
  }

  if (useAlamat) {
    const shareFeedback = document.createElement('p');
    shareFeedback.setAttribute('role', 'status');
    const deliveryCard = document.createElement('section');
    deliveryCard.hidden = true;
    deliveryCard.setAttribute('aria-label', 'Delivery entrance');
    useAlamat.after(shareFeedback, deliveryCard);
    const codeFeedback = codeInput && document.createElement('p');
    const alphabet = '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    const codePattern = new RegExp('^ALM[- ]?([' + alphabet + ']{4})[- ]?([' + alphabet + ']{4})(?:[- ]?([' + alphabet + ']))?$');
    let activeCheckout;
    resetSharing = (didReset) => {
      if (didReset) {
        activeCheckout = undefined;
        clearDelivery();
        shareFeedback.textContent = '';
      }
      validateCode();
    };
    if (autofill) {
      const manualButton = document.createElement('button');
      manualButton.type = 'button';
      manualButton.textContent = 'Enter address manually';
      shareFeedback.after(manualButton);
      manualButton.addEventListener('click', () => {
        codeInput.value = '';
        resetSharing(true);
        addressInputs[0].focus();
      });
    }

    function validateCode(complete = false) {
      if (!codeInput) return true;
      const value = codeInput.value.trim();
      const match = /^[\x00-\x7F]*$/.test(value) && codePattern.exec(value.toUpperCase());
      let message = '';
      if (match?.[3]) {
        // The server uses the same odd weights modulo the alphabet size.
        const characters = match[1] + match[2];
        let sum = 0;
        for (let index = 0; index < characters.length; index++) {
          sum += (2 * index + 1) * alphabet.indexOf(characters[index]);
        }
        if (match[3] !== alphabet[sum % alphabet.length]) {
          message = 'Check the Alamat Code. A character may have been mistyped.';
        }
      } else if (value && !match && (complete || value.replace(/[- ]/g, '').length >= 11)) {
        message = 'Enter a valid Alamat Code.';
      }
      codeFeedback.textContent = message;
      codeInput.setCustomValidity(message);
      return !message;
    }

    if (codeInput) {
      codeFeedback.setAttribute('role', 'status');
      const codeLabel = codeInput.closest('label');
      (codeLabel || codeInput).after(codeFeedback);
      codeInput.addEventListener('input', () => validateCode());
      codeInput.addEventListener('change', () => validateCode(true));
      form.addEventListener('submit', (event) => {
        if (!validateCode(true)) {
          event.preventDefault();
          event.stopImmediatePropagation();
        }
      }, true);
      validateCode();
    }

    function checkoutInput() {
      const code = codeInput?.value.trim();
      const current = payload();
      return code ? { code } : current.address ? current : {};
    }

    function checkoutSignature() {
      return JSON.stringify([payload(), codeInput?.value.trim() || '']);
    }

    let sharedSignature;
    function clearDelivery() {
      sharedSignature = undefined;
      deliveryCard.replaceChildren();
      deliveryCard.hidden = true;
    }

    function showDelivery(result) {
      const { entrance, approachStreet, deliveryDetails } = result;
      if (!Number.isFinite(entrance?.lat) || !Number.isFinite(entrance?.lng)) return;
      const navigation = document.createElement('a');
      const query = new URLSearchParams({ api: '1', destination: entrance.lat + ',' + entrance.lng });
      navigation.href = 'https://www.google.com/maps/dir/?' + query;
      navigation.target = '_blank';
      navigation.rel = 'noopener noreferrer';
      navigation.textContent = 'Navigate to the delivery entrance';
      const details = document.createElement('dl');
      for (const [label, value] of [
        ['Approach street', approachStreet],
        ['How to spot the entrance', deliveryDetails?.recognitionHint],
        ['Delivery instructions', deliveryDetails?.handoffNotes],
      ]) {
        if (!value) continue;
        const term = document.createElement('dt');
        term.textContent = label;
        const definition = document.createElement('dd');
        definition.textContent = value;
        details.append(term, definition);
      }
      deliveryCard.replaceChildren(navigation, details);
      deliveryCard.hidden = false;
      sharedSignature = checkoutSignature();
    }

    function invalidateChangedCheckout() {
      if (sharedSignature && checkoutSignature() !== sharedSignature) clearDelivery();
      if (activeCheckout && checkoutSignature() !== activeCheckout.signature) {
        activeCheckout = undefined;
        shareFeedback.textContent = 'Delivery details changed. Open Alamat again to share an address.';
      }
    }

    form.addEventListener('input', invalidateChangedCheckout);
    form.addEventListener('change', invalidateChangedCheckout);

    async function checkoutRequest(operation, body) {
      const response = await fetch(new URL('alamat/' + operation, endpoint), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'omit',
        signal: AbortSignal.timeout(5000),
        body: JSON.stringify(body),
      });
      if (operation === 'redeem' && response.status === 429) {
        const seconds = Number(response.headers.get('Retry-After'));
        return { status: 'rate_limited', delay: Number.isFinite(seconds) && seconds > 0 ? seconds * 1000 : 0 };
      }
      const result = await response.json();
      if (!response.ok) throw new Error(result.error?.message || 'Alamat checkout unavailable');
      return result;
    }

    useAlamat.addEventListener('click', (event) => {
      event.preventDefault();
      if (outsideMalaysia(payload())) {
        shareFeedback.textContent = 'Alamat supports Malaysian addresses only.';
        return;
      }
      if (!validateCode(true)) return;
      if (autofill && !codeInput.value.trim()) {
        shareFeedback.textContent = 'Enter your Alamat Code to request this address.';
        codeInput.focus();
        return;
      }
      const popup = window.open('about:blank', '_blank');
      if (!popup) {
        shareFeedback.textContent = 'Allow pop-ups to open Alamat.';
        return;
      }
      clearDelivery();
      popup.opener = null;
      const input = checkoutInput();
      const attempt = { signature: checkoutSignature() };
      activeCheckout = attempt;
      shareFeedback.textContent = 'Confirm the address in the Alamat window.';

      async function waitForApproval() {
        const isCurrent = () => {
          finishReset();
          if (activeCheckout !== attempt) return false;
          invalidateChangedCheckout();
          return activeCheckout === attempt && !outsideMalaysia(payload());
        };
        let navigated = false;
        try {
          const checkout = await checkoutRequest('start', input);
          if (!isCurrent()) {
            popup.close();
            return;
          }
          const addressPage = new URL('/alamat/address', endpoint);
          addressPage.hash = 'request=' + encodeURIComponent(checkout.viewToken);
          popup.location.replace(addressPage.href);
          navigated = true;
          const end = Date.now() + 15 * 60 * 1000;
          let interval = 3000;
          while (isCurrent() && Date.now() < end) {
            const result = await checkoutRequest('redeem', { checkoutToken: checkout.checkoutToken });
            if (!isCurrent() || Date.now() >= end) break;
            if (result.status === 'released') {
              activeCheckout = undefined;
              shareFeedback.textContent = autofill
                ? (fillAddress(result.address) ? 'Address filled. Review your delivery details to continue.'
                  : 'Address authorized. Enter your delivery address manually to continue.')
                : 'Alamat address shared for this checkout.';
              showDelivery(result);
              form.dispatchEvent(new CustomEvent('alamat:address-authorized', { detail: result }));
              return;
            }
            interval = result.status === 'rate_limited' ? Math.min(interval * 2, 30000) : 3000;
            const wait = Math.min(Math.max(interval, result.delay || 0), Math.max(0, end - Date.now()));
            await new Promise((resolve) => setTimeout(resolve, wait));
          }
        } catch (error) {
          if (!navigated) popup.close();
          if (isCurrent()) {
            activeCheckout = undefined;
            shareFeedback.textContent = error.message;
            return;
          }
        }
        if (isCurrent()) {
          activeCheckout = undefined;
          shareFeedback.textContent = autofill
            ? 'Alamat could not receive confirmation in time. Try another code or enter your address manually.'
            : 'Alamat is awaiting confirmation.';
        }
      }

      void waitForApproval();
    });
  }

  function cancelPending() {
    clearTimeout(timer);
    pending?.controller.abort();
    pending = undefined;
  }

  function resume(submitter) {
    resuming = true;
    try {
      form.requestSubmit(submitter?.form === form ? submitter : undefined);
    } finally {
      resuming = false;
    }
  }

  function show(result, useAddress) {
    feedback.replaceChildren();
    if (result.issues.length) {
      const list = document.createElement('ul');
      for (const issue of result.issues) {
        const item = document.createElement('li');
        item.textContent = issue.message;
        list.append(item);
      }
      feedback.append(list);
    } else if (result.status === 'unverified') {
      feedback.textContent = 'Alamat could not verify this address.';
    } else if (result.status === 'ok') {
      feedback.textContent = result.source === 'google' ? 'Postal address checked.' : 'No obvious address issues.';
    }
    if (result.suggestedAddress) {
      const suggestion = document.createElement('p');
      suggestion.textContent = 'Suggested address: ' + result.suggestedAddress;
      feedback.append(suggestion);
    }
    if (result.source === 'google') {
      const attribution = document.createElement('small');
      attribution.textContent = 'Google Maps';
      attribution.setAttribute('translate', 'no');
      attribution.style.cssText = 'display:block;margin:8px 0;font:500 12px/1.4 Roboto, sans-serif';
      feedback.append(attribution);
    }
    if (useAddress) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = 'Continue with entered address';
      button.addEventListener('click', useAddress, { once: true });
      feedback.append(button);
    }
  }

  async function check(mode, submitter, data = payload()) {
    clearTimeout(timer);
    const key = JSON.stringify(data);
    if (outsideMalaysia(data)) {
      cancelPending();
      show(countryRestriction());
      return;
    }
    if (!data.address || (mode === 'submit' && missingRequiredAddressLine())) {
      if (mode === 'submit') {
        cancelPending();
        show({ status: 'fix', issues: [{ message: 'Enter a delivery address.' }] });
      }
      return;
    }
    if (mode === 'quick' && lastQuick === key) return;
    if (pending?.key === key && (mode === 'quick' || pending.mode === 'submit')) return;
    cancelPending();
    if (mode === 'submit') feedback.replaceChildren();
    const controller = new AbortController();
    const request = { key, mode, controller };
    pending = request;
    let result;
    let timedOut = false;
    let unavailable = false;
    const timeout = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, mode === 'submit' ? 3200 : 1800);
    try {
      const response = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'omit',
        signal: controller.signal,
        body: JSON.stringify({ ...data, mode }),
      });
      if (!response.ok) throw new Error('Address check unavailable');
      result = await response.json();
      if (!Array.isArray(result?.issues) || !['ok', 'fix', 'confirm', 'unverified'].includes(result.status)) {
        throw new Error('Invalid address check response');
      }
    } catch {
      if (!controller.signal.aborted || timedOut) {
        unavailable = true;
        result = {
          status: 'unverified', source: 'local',
          issues: [{ message: 'Address check is temporarily unavailable.' }],
        };
      }
    } finally {
      clearTimeout(timeout);
    }
    finishReset();
    if (pending !== request) return;
    pending = undefined;
    if (!result || key !== JSON.stringify(payload())) return;
    const checkoutBlocked = unavailable || result.issues.some(({ field, code }) =>
      field === 'countryCode' || blockingIssues.has(code));
    const review = mode === 'submit' && ['fix', 'confirm'].includes(result.status);
    show(result, review && !checkoutBlocked ? () => {
      if (key === JSON.stringify(payload())) resume(submitter);
    } : undefined);
    form.dispatchEvent(new CustomEvent('alamat:address-check', { detail: result }));
    lastQuick = unavailable ? undefined : key;
    if (mode === 'submit' && !review && !checkoutBlocked && key === JSON.stringify(payload())) resume(submitter);
  }

  function edited(event) {
    if (applyingAddress || !inputs.has(event.target)) return;
    cancelPending();
    lastQuick = undefined;
    feedback.replaceChildren();
    if (event.inputType === 'insertFromPaste') void check('quick');
    else timer = setTimeout(() => void check('quick'), 400);
  }

  form.addEventListener('input', edited);
  form.addEventListener('change', (event) => {
    if (inputs.has(event.target) && event.target instanceof HTMLSelectElement) edited(event);
  });
  form.addEventListener('focusout', (event) => {
    if (inputs.has(event.target)) void check('quick');
  });
  form.addEventListener('submit', (event) => {
    const data = payload();
    if (resuming || event.defaultPrevented) return;
    if (!data.address && !outsideMalaysia(data) && !autofill && !missingRequiredAddressLine()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    void check('submit', event.submitter, data);
  }, true);
})();
