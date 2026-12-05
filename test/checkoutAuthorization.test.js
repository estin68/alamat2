import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const script = await readFile(new URL('../server/checkout.v1.js', import.meta.url), 'utf8');
const hostedScript = await readFile(new URL('../server/alamat-address.js', import.meta.url), 'utf8');
const released = { status: 'released', checkoutRef: 'test-checkout', alamatCode: 'ALM-1234-5678' };
const flush = () => new Promise((resolve) => setImmediate(resolve));

class Element extends EventTarget {
  constructor(value = '') {
    super();
    this.value = value;
    this.style = {};
    this.children = [];
  }
  after(element) { this.next = element; }
  closest() { return null; }
  get willValidate() { return !this.disabled && !this.readOnly; }
  matches() { return this.disabled === true; }
  focus() {}
  setAttribute() {}
  setCustomValidity(message) { this.customValidity = message; }
  append(...elements) { this.children.push(...elements); }
  replaceChildren() { this.children = []; }
}

class Form extends Element {
  constructor(fields) {
    super();
    this.fields = fields;
  }
  hasAttribute() { return false; }
  querySelector(selector) { return this.fields[selector]; }
  querySelectorAll(selector) { return [this.querySelector(selector)]; }
  contains(element) { return Object.values(this.fields).includes(element); }
  requestSubmit() { this.submissions = (this.submissions || 0) + 1; }
}

function loadCheckout(redeem, now = () => 0, checkAddress, autofill = false) {
  const address = new Element('28 Jalan Murni 3, Taman Seri Murni');
  const country = new Element('MY');
  const code = new Element(released.alamatCode);
  const button = new Element();
  const shipping = {
    '#address2': new Element('Old Taman'), '#postcode': new Element('30000'),
    '#city': new Element('Ipoh'), '#state': new Element('Perak'),
  };
  for (const field of [address, country, ...Object.values(shipping)]) {
    field.tagName = 'INPUT';
    field.type = 'text';
  }
  const form = new Form({
    '#address': address, '#country': country, '#code': code, '#use': button, '#feedback': new Element(),
    ...shipping,
  });
  const events = [];
  const requests = [];
  const timers = new Map();
  let timerId = 0;
  form.addEventListener('alamat:address-authorized', (event) => events.push(event.detail));
  runInNewContext(script, {
    document: {
      currentScript: {
        src: 'https://alamat.example/v1/checkout.v1.js',
        dataset: {
          alamatSite: 'store-a', alamatForm: '#checkout', alamatAddress: '#address', alamatCountry: '#country',
          alamatCode: '#code', alamatUse: '#use', alamatFeedback: '#feedback',
          ...(autofill && {
            alamatAutofill: 'true', alamatAddress2: '#address2', alamatPostcode: '#postcode',
            alamatCity: '#city', alamatState: '#state',
          }),
        },
      },
      querySelector: () => form,
      createElement: () => new Element(),
    },
    window: { open: () => ({ location: { replace() {} }, close() {} }) },
    HTMLFormElement: Form,
    HTMLSelectElement: class extends Element {},
    URL, AbortController, AbortSignal, CustomEvent, Event, queueMicrotask,
    Date: { now },
    fetch(url, options) {
      const operation = url.pathname.split('/').at(-1);
      requests.push(operation);
      if (operation === 'check') return checkAddress(JSON.parse(options.body));
      return operation === 'redeem'
        ? redeem()
        : Response.json({ viewToken: 'view-token', checkoutToken: 'checkout-token' });
    },
    setTimeout(callback, delay) {
      const id = ++timerId;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  });

  return {
    address, country, code, form, button, events, requests,
    runTimer(delay) {
      const scheduled = [...timers.entries()].find(([, timer]) => timer.delay === delay);
      assert.ok(scheduled, 'expected a timer for ' + delay + ' ms');
      timers.delete(scheduled[0]);
      scheduled[1].callback();
    },
  };
}

test('checkout detects a single-character error while editing a new code', async () => {
  const { code, form, button, requests } = loadCheckout(() => Response.json(released));
  const mistypes = ['ALM-1235-5678-M', 'ALM-1234-5678-N'];
  for (const value of mistypes) {
    code.value = value;
    code.dispatchEvent(new Event('input'));
    assert.match(code.next.textContent, /may have been mistyped/);
    assert.equal(code.customValidity, code.next.textContent);
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    button.dispatchEvent(new Event('click', { cancelable: true }));
    assert.deepEqual(requests, []);
  }
  code.value = 'alm 1234 5678 m';
  code.dispatchEvent(new Event('input'));
  assert.equal(code.next.textContent, '');
  assert.equal(code.customValidity, '');
  button.dispatchEvent(new Event('click', { cancelable: true }));
  await flush();
  assert.deepEqual(requests, ['start', 'redeem']);
});

test('merchant polling honors Retry-After and resumes after a temporary limit', async () => {
  let attempts = 0;
  const checkout = loadCheckout(() => ++attempts === 1
    ? Response.json({ error: { code: 'rate_limited' } }, { status: 429, headers: { 'Retry-After': '10' } })
    : Response.json(released));
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  assert.deepEqual(checkout.requests, ['start', 'redeem']);
  assert.deepEqual(checkout.events, []);
  checkout.runTimer(10_000);
  await flush();
  assert.deepEqual(checkout.requests, ['start', 'redeem', 'redeem']);
  assert.deepEqual(checkout.events, [released]);
});

test('a changed shipping country cancels an in-flight result for the same code', async () => {
  const response = Promise.withResolvers();
  const checkout = loadCheckout(() => response.promise);
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  assert.deepEqual(checkout.requests, ['start', 'redeem']);
  checkout.country.value = 'SG';
  checkout.form.dispatchEvent(new Event('change'));
  response.resolve(Response.json(released));
  await flush();
  assert.deepEqual(checkout.events, []);
});

test('editing the address invalidates the code-based checkout before the next poll', async () => {
  const checkout = loadCheckout(() => Response.json({ status: 'pending' }));
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  checkout.address.value = '28A Jalan Murni 3, Taman Seri Murni';
  checkout.runTimer(3000);
  await flush();
  assert.deepEqual(checkout.requests, ['start', 'redeem']);
  assert.deepEqual(checkout.events, []);
});

test('autofill updates the configured delivery fields and publishes the completed form', async () => {
  const address = {
    houseNumber: '28', street: 'Jalan Murni 3', locality: 'Taman Seri Murni',
    postcode: '43000', city: 'Kajang', state: 'Selangor', countryCode: 'MY',
  };
  const checkout = loadCheckout(() => Response.json({ ...released, address }), undefined, undefined, true);
  const values = () => ['#address', '#address2', '#postcode', '#city', '#state'].map(
    (selector) => checkout.form.querySelector(selector).value,
  );
  let duringInput;
  checkout.address.addEventListener('input', () => { duringInput = values(); });
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  const expected = ['28 Jalan Murni 3', 'Taman Seri Murni', '43000', 'Kajang', 'Selangor'];
  assert.deepEqual(values(), expected);
  assert.deepEqual(duringInput, expected);
  assert.equal(checkout.events.length, 1);
  assert.equal(checkout.form.submissions, undefined);
});

test('autofill leaves the form intact if a configured delivery field cannot be written', async () => {
  const address = {
    houseNumber: '28', street: 'Jalan Murni 3', locality: 'Taman Seri Murni',
    postcode: '43000', city: 'Kajang', state: 'Selangor', countryCode: 'MY',
  };
  const checkout = loadCheckout(() => Response.json({ ...released, address }), undefined, undefined, true);
  checkout.form.querySelector('#state').disabled = true;
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  assert.equal(checkout.address.value, '28 Jalan Murni 3, Taman Seri Murni');
  assert.equal(checkout.form.querySelector('#postcode').value, '30000');
  assert.match(checkout.button.next.textContent, /Enter your delivery address manually/);
});

test('a response arriving after the checkout wait expires is discarded', async () => {
  let now = 0;
  const response = Promise.withResolvers();
  const checkout = loadCheckout(() => response.promise, () => now);
  checkout.button.dispatchEvent(new Event('click'));
  await flush();
  assert.deepEqual(checkout.requests, ['start', 'redeem']);
  now = 15 * 60 * 1000;
  response.resolve(Response.json(released));
  await flush();
  assert.deepEqual(checkout.events, []);
});

function loadHosted(hash, fetch) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const window = new EventTarget();
  window.location = { hash };
  runInNewContext(hostedScript, {
    document: { getElementById: get }, window, location: window.location, URLSearchParams, fetch, AbortSignal,
  });
  return { get, window };
}

test('opening a confirmation link in an existing Alamat popup reloads its state', () => {
  const { window } = loadHosted('#request=checkout-token', () =>
    Response.json({ status: 'pending_review', requestId: 'test-checkout' }));
  let reloads = 0;
  window.location.reload = () => { reloads++; };
  window.location.hash = '#invite=recovery-token';
  window.dispatchEvent(new Event('hashchange'));
  assert.equal(reloads, 1);
});

test('delivery instructions finish saving before approval and an interrupted save can retry', async () => {
  const first = Promise.withResolvers();
  let saves = 0;
  const { get } = loadHosted('#invite=example', (url, options) => {
    assert.equal(url, '/v1/claim/delivery-details');
    assert.equal(JSON.parse(options.body).handoffNotes, 'Use the side gate');
    return ++saves === 1 ? first.promise : Response.json({ deliveryDetails: { handoffNotes: 'Use the side gate' } });
  });
  const form = get('delivery-form');
  form.elements = [get('recognition-input'), get('handoff-input'), get('save-delivery')];
  get('handoff-input').value = 'Use the side gate';
  const submit = () => form.dispatchEvent(new Event('submit', { cancelable: true }));
  submit();
  submit();
  assert.equal(saves, 1);
  assert.ok([...form.elements, get('approve')].every((control) => control.disabled));
  first.resolve(Response.json({ error: { message: 'Interrupted' } }, { status: 503 }));
  await flush();
  assert.equal(get('delivery-status').textContent, 'Interrupted');
  assert.ok([...form.elements, get('approve')].every((control) => !control.disabled));
  submit();
  await flush();
  assert.equal(saves, 2);
  assert.equal(get('handoff-notes').textContent, 'Use the side gate');
  assert.equal(get('approve').disabled, false);
});

test('checkout withholds the manual override for an unconfirmed country', async () => {
  let issues = [{ field: 'countryCode', code: 'confirm_component', message: 'Confirm the country.' }];
  const { form } = loadCheckout(undefined, undefined, () => Response.json({ status: 'confirm', issues }));
  const feedback = form.querySelector('#feedback');
  const override = () => feedback.children.find((element) => element.textContent === 'Continue with entered address');
  const submit = () => form.dispatchEvent(new Event('submit', { cancelable: true }));
  submit();
  await flush();
  assert.equal(override(), undefined);
  assert.equal(form.submissions, undefined);

  issues = [{ field: 'city', code: 'confirm_component', message: 'Confirm the city.' }];
  submit();
  await flush();
  assert.ok(override());
  override().dispatchEvent(new Event('click'));
  assert.equal(form.submissions, 1);
});

test('checkout requires a corrected address for postcode, city and state conflicts', async (t) => {
  for (const [field, code, status] of [
    ['postcode', 'invalid_postcode', 'fix'],
    ['postcode', 'conflicting_postcode', 'fix'],
    ['city', 'postcode_locality_mismatch', 'confirm'],
    ['city', 'pilot_city_mismatch', 'fix'],
    ['state', 'pilot_state_mismatch', 'fix'],
  ]) {
    await t.test(code, async () => {
      const corrected = '28 Jalan Murni 3, 43000 Kajang, Selangor';
      const { address, form, requests } = loadCheckout(undefined, undefined, (payload) => Response.json(
        payload.address === corrected
          ? { status: 'ok', issues: [] }
          : { status, issues: [{ field, code, message: 'Correct the city, state or postcode.' }] },
      ));
      const feedback = form.querySelector('#feedback');
      const submit = () => form.dispatchEvent(new Event('submit', { cancelable: true }));
      address.value = '28 Jalan Murni 3, 43000 Ipoh, Perak';
      submit();
      await flush();
      assert.equal(feedback.children.some((element) => element.textContent === 'Continue with entered address'), false);
      assert.equal(feedback.children[0].children[0].textContent, 'Correct the city, state or postcode.');
      submit();
      await flush();
      assert.equal(form.submissions, undefined);

      address.value = corrected;
      submit();
      await flush();
      assert.equal(form.submissions, 1);
      assert.deepEqual(requests, ['check', 'check', 'check']);
    });
  }
});

test('checkout blocks submission when the address server cannot confirm the current country', async () => {
  const response = ({ mode }) => mode === 'quick'
    ? Response.json({ status: 'ok', issues: [] })
    : new Response(null, { status: 503 });
  const { address, form, requests } = loadCheckout(undefined, undefined, response);
  const blur = new Event('focusout');
  Object.defineProperty(blur, 'target', { value: address });
  form.dispatchEvent(blur);
  await flush();
  form.dispatchEvent(new Event('submit', { cancelable: true }));
  await flush();
  assert.deepEqual(requests, ['check', 'check']);
  assert.equal(form.submissions, undefined);
  assert.equal(form.querySelector('#feedback').children[0].children[0].textContent,
    'Address check is temporarily unavailable.');
});

test('checkout requires the active shipping fields and permits an optional empty form', () => {
  for (const [autofill, required, address2, blocked, disabled = false] of [
    [true, false, '', true], [true, true, 'Taman Seri Murni', true], [false, true, '', true],
    [false, false, '', false], [false, true, '', false, true],
  ]) {
    const { address, form, requests } = loadCheckout(undefined, undefined, undefined, autofill);
    address.value = '  ';
    address.required = required;
    address.disabled = disabled;
    form.querySelector('#address2').value = address2;
    const event = new Event('submit', { cancelable: true });
    form.dispatchEvent(event);
    assert.equal(event.defaultPrevented, blocked);
    if (blocked) assert.equal(form.querySelector('#feedback').children[0].children[0].textContent, 'Enter a delivery address.');
    assert.deepEqual(requests, []);
  }
});

test('a form reset clears code validity and discards any outstanding authorization', async () => {
  const reply = Promise.withResolvers();
  const { button, code, form, events } = loadCheckout(() => reply.promise);
  button.dispatchEvent(new Event('click'));
  await flush();
  code.value = 'mistyped-code';
  code.dispatchEvent(new Event('change'));
  assert.ok(code.customValidity);
  form.dispatchEvent(new Event('reset'));
  code.value = released.alamatCode;
  reply.resolve(Response.json(released));
  await flush();
  assert.equal(code.customValidity, '');
  assert.deepEqual(events, []);
});

test('submitting in the same turn as a reset validates the restored form exactly once', async () => {
  const { code, form, requests } = loadCheckout(undefined, undefined, () => Response.json({ status: 'ok', issues: [] }));
  code.value = 'mistyped-code';
  code.dispatchEvent(new Event('change'));
  assert.ok(code.customValidity);
  form.dispatchEvent(new Event('reset'));
  code.value = '';
  assert.equal(code.customValidity, '');
  form.dispatchEvent(new Event('submit', { cancelable: true }));
  await flush();
  assert.deepEqual(requests, ['check']);
  assert.equal(form.submissions, 1);
});

test('a quick check can retry the same address after a temporary outage', async () => {
  let attempts = 0;
  const { address, form, requests } = loadCheckout(undefined, undefined, () => ++attempts === 1
    ? new Response(null, { status: 503 }) : Response.json({ status: 'ok', issues: [] }));
  const blur = new Event('focusout');
  Object.defineProperty(blur, 'target', { value: address });
  for (let attempt = 0; attempt < 3; attempt++) {
    form.dispatchEvent(blur);
    await flush();
  }
  assert.deepEqual(requests, ['check', 'check']);
});

test('a merchant updating the form programmatically can submit the new address during a slow check', async () => {
  const slow = Promise.withResolvers();
  const replacement = '28A Jalan Murni 3, Taman Seri Murni';
  const { address, form, requests } = loadCheckout(undefined, undefined, (data) =>
    data.address === replacement ? Response.json({ status: 'ok', issues: [] }) : slow.promise);
  const submit = () => form.dispatchEvent(new Event('submit', { cancelable: true }));
  submit();
  address.value = replacement;
  submit();
  await flush();
  assert.deepEqual(requests, ['check', 'check']);
  assert.equal(form.submissions, 1);
  slow.resolve(Response.json({ status: 'ok', issues: [] }));
  await flush();
  assert.equal(form.submissions, 1);
});
