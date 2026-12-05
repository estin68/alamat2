/* Street map and private evidence entry for gates that need a review. */
(() => {
  const get = (id) => document.getElementById(id);
  const canvas = get('entrance-map');
  const context = canvas.getContext('2d');
  const pinForm = get('entrance-map-actions');
  const photoForm = get('entrance-photo-form');
  const photoInput = get('entrance-photo');
  const pinButton = get('submit-pin');
  const pinStatus = get('pin-status');
  const mapPanel = get('entrance-map-panel');
  const extent = get('map-extent');
  let model, chosenPin, cursor, projection;
  let overview = false;
  let busy = false;

  function viewBounds() {
    return (!overview && model.focusBounds) || model.bounds;
  }

  function drawLocation(x, y, caption, verified) {
    const color = verified ? '#a2efc3' : '#95ceff';
    context.beginPath();
    context.arc(x, y, 8, 0, Math.PI * 2);
    context.fillStyle = verified ? color : '#111f27';
    context.fill();
    context.strokeStyle = '#111f27';
    context.lineWidth = 5;
    context.stroke();
    context.strokeStyle = color;
    context.lineWidth = 2;
    if (!verified) context.setLineDash([3, 2.5]);
    context.stroke();
    context.setLineDash([]);

    context.textAlign = 'center';
    context.font = '650 12px system-ui';
    const halfWidth = Math.ceil(context.measureText(caption).width / 2) + 8;
    const center = Math.max(halfWidth + 6, Math.min(x, canvas.clientWidth - halfWidth - 6));
    const labelY = y < 44 ? y + 15 : y - 37;
    context.beginPath();
    context.roundRect(center - halfWidth, labelY, halfWidth * 2, 22, 5);
    context.fillStyle = '#101d27';
    context.fill();
    context.strokeStyle = verified ? '#5b987c' : '#5c87a7';
    context.lineWidth = 1;
    context.stroke();
    context.fillStyle = color;
    context.fillText(caption, center, labelY + 15);
  }

  function draw() {
    if (!model || mapPanel.hidden) return;
    const { clientWidth: width, clientHeight: height } = canvas;
    if (!width || !height) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.scale(ratio, ratio);
    context.lineCap = 'round';
    context.lineJoin = 'round';

    const [west, south, east, north] = viewBounds();
    const mid = [(west + east) / 2, (south + north) / 2];
    const scale = Math.min((width - 20) / (east - west), (height - 20) / (north - south));
    const pixel = ([lng, lat]) => [width / 2 + (lng - mid[0]) * scale, height / 2 - (lat - mid[1]) * scale];
    projection = ([x, y]) => [mid[0] + (x - width / 2) / scale, mid[1] - (y - height / 2) / scale];
    function trace(points) {
      context.beginPath();
      const [first, ...rest] = points.map(pixel);
      context.moveTo(...first);
      for (const point of rest) context.lineTo(...point);
    }

    context.fillStyle = '#111f27';
    context.fillRect(0, 0, width, height);
    context.strokeStyle = '#1c3037';
    context.lineWidth = 1;
    for (let offset = 16; offset < Math.max(width, height); offset += 28) {
      context.beginPath();
      context.moveTo(offset, 0);
      context.lineTo(offset, height);
      context.moveTo(0, offset);
      context.lineTo(width, offset);
      context.stroke();
    }
    for (const outline of model.buildings) {
      trace(outline);
      context.closePath();
      context.fillStyle = '#294148';
      context.fill();
      context.strokeStyle = '#486268';
      context.lineWidth = 1;
      context.stroke();
    }
    for (const road of model.roads) {
      if (road.target) continue;
      trace(road.coordinates);
      context.strokeStyle = road.name ? '#3d525a' : '#2d4149';
      context.lineWidth = road.name ? 4 : 2;
      context.stroke();
    }
    for (const road of model.roads) {
      if (!road.target) continue;
      trace(road.coordinates);
      context.strokeStyle = '#244a44';
      context.lineWidth = 15;
      context.stroke();
      context.strokeStyle = '#a2efc3';
      context.lineWidth = 5;
      context.stroke();
    }

    const labels = new Map();
    for (const road of model.roads) {
      if (!road.name) continue;
      const points = road.coordinates.map(pixel);
      for (let i = 1; i < points.length; i++) {
        const [a, b] = [points[i - 1], points[i]];
        const [x, y] = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
        const length = Math.hypot(a[0] - b[0], a[1] - b[1]);
        if (x < 65 || x > width - 65 || y < 18 || y > height - 18 || length < 55) continue;
        if (!labels.has(road.name) || length > labels.get(road.name).length) {
          labels.set(road.name, { x, y, length, road });
        }
      }
    }
    const rendered = [];
    const ordered = [...labels.values()].sort((a, b) => Number(b.road.target) - Number(a.road.target) || b.length - a.length);
    for (const { x, y, road } of ordered) {
      if (rendered.some(([px, py]) => Math.abs(px - x) < 120 && Math.abs(py - y) < 21)) continue;
      rendered.push([x, y]);
      context.textAlign = 'center';
      context.font = (road.target ? '650 13px' : '500 11px') + ' system-ui';
      context.lineWidth = 5;
      context.strokeStyle = '#111f27';
      context.strokeText(road.name, x, y - 9);
      context.fillStyle = road.target ? '#c2f8d9' : '#a8bbc0';
      context.fillText(road.name, x, y - 9);
    }
    const location = model.location;
    if (location) {
      const verified = location.kind === 'verified_entrance';
      const [x, y] = pixel(location.coordinates);
      drawLocation(x, y, verified ? 'Verified gate · No. ' + location.houseNumber : 'No. ' + location.houseNumber + ' · reference', verified);
    }
    const point = cursor || chosenPin;
    if (!point || pinForm.hidden) return;
    const [x, y] = pixel(point);
    context.beginPath();
    context.arc(x, y - 9, 8, 0, Math.PI * 2);
    context.moveTo(x, y - 3);
    context.lineTo(x, y + 2);
    context.strokeStyle = '#0a171d';
    context.lineWidth = 4;
    context.stroke();
    context.fillStyle = cursor ? '#d6e3e7' : '#ffce81';
    context.fill();
    context.beginPath();
    context.arc(x, y - 9, 2.5, 0, Math.PI * 2);
    context.fillStyle = '#14242a';
    context.fill();
  }

  function placePin(point) {
    chosenPin = point;
    cursor = null;
    pinButton.disabled = false;
    pinStatus.textContent = 'Pin placed. Select another point to move it before submitting.';
    draw();
  }

  function select(method) {
    if (busy) return;
    photoForm.hidden = method !== 'photo';
    pinForm.hidden = method !== 'pin';
    get('choose-photo').setAttribute('aria-expanded', String(!photoForm.hidden));
    get('choose-pin').setAttribute('aria-expanded', String(!pinForm.hidden));
    canvas.tabIndex = pinForm.hidden ? -1 : 0;
    canvas.classList.toggle('is-picking', !pinForm.hidden);
    if (!photoForm.hidden) photoInput.focus();
    if (!pinForm.hidden) canvas.focus();
    draw();
  }

  get('choose-photo').addEventListener('click', () => select('photo'));
  get('choose-pin').addEventListener('click', () => select('pin'));
  extent.addEventListener('click', () => {
    if (busy) return;
    overview = !overview;
    cursor = null;
    extent.textContent = overview ? 'Zoom to ' + (model.location.kind === 'verified_entrance' ? 'gate' : 'reference') : 'Show whole street';
    draw();
  });
  canvas.addEventListener('click', (event) => {
    if (busy || pinForm.hidden || !projection) return;
    const rect = canvas.getBoundingClientRect();
    placePin(projection([event.clientX - rect.left, event.clientY - rect.top]));
  });
  canvas.addEventListener('keydown', (event) => {
    if (busy || pinForm.hidden || !projection) return;
    const offsets = { ArrowUp: [0, 1], ArrowDown: [0, -1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] };
    if (!Object.hasOwn(offsets, event.key) && !['Enter', ' '].includes(event.key)) return;
    event.preventDefault();
    if (!Object.hasOwn(offsets, event.key)) {
      if (cursor) placePin(cursor);
      else if (!chosenPin) pinStatus.textContent = 'Use the arrow keys to move the marker to your gate first.';
      return;
    }
    const current = cursor || chosenPin || projection([canvas.clientWidth / 2, canvas.clientHeight / 2]);
    const delta = event.shiftKey ? 0.00009 : 0.000018;
    const [west, south, east, north] = viewBounds();
    const ranges = [[west, east], [south, north]];
    cursor = current.map((position, i) =>
      Math.max(ranges[i][0], Math.min(ranges[i][1], position + offsets[event.key][i] * delta)));
    draw();
  });
  new ResizeObserver(draw).observe(canvas);

  function fileData(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result.split(',')[1]);
      reader.onerror = () => reject(new Error('We couldn’t read this photo. Choose it again.'));
      reader.readAsDataURL(file);
    });
  }

  window.alamatEntranceReview = {
    bind(submit) {
      async function send(form, evidence) {
        if (busy) return;
        const button = form.querySelector('button');
        const message = form.querySelector('.review-feedback');
        busy = button.disabled = true;
        message.textContent = 'Saving your entrance details…';
        try {
          await submit(await evidence());
          message.textContent = '';
        } catch (error) {
          message.textContent = error.message;
          message.focus();
        } finally {
          busy = button.disabled = false;
        }
      }
      photoForm.addEventListener('submit', (event) => {
        event.preventDefault();
        void send(photoForm, async () => {
          const file = photoInput.files[0];
          if (!file || file.size > 8 * 1024 * 1024) throw new Error('Choose a photo up to 8 MB.');
          return { photo: await fileData(file) };
        });
      });
      pinForm.addEventListener('submit', (event) => {
        event.preventDefault();
        if (chosenPin) {
          const [lng, lat] = chosenPin;
          void send(pinForm, () => ({ pin: { lat, lng } }));
        }
      });
    },
    show(info) {
      model = info.streetMap;
      overview = false;
      extent.hidden = !model.focusBounds;
      extent.textContent = 'Show whole street';
      const { houseNumber, street, locality, postcode, city } = info.address;
      const location = model.location;
      const verified = location?.kind === 'verified_entrance';
      const reference = location?.kind === 'street_reference';
      get('review-map-stage').textContent = verified ? 'Verified entrance' : reference ? 'Auto-focused by Alamat' : 'Street match';
      get('review-map-title').textContent = street;
      get('review-address').textContent = [houseNumber + ' ' + street, locality, [postcode, city].filter(Boolean).join(' ')].join(', ');
      const note = get('map-reference-note');
      note.hidden = !location;
      if (verified) {
        note.textContent = 'The pin marks the verified gate for No. ' + houseNumber + '.';
      } else if (reference) {
        note.textContent = location.houseNumber === houseNumber
          ? 'No. ' + houseNumber + ' is visible in street imagery. Confirm the gate position on the map.'
          : 'No. ' + location.houseNumber + ' is visible in street imagery. Use it as a reference when looking for No. ' + houseNumber + '.';
      }
      draw();
    },
  };
})();
