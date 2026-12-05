const gallery = document.querySelector('#photos');
const progress = document.querySelector('#progress');
const template = document.querySelector('#photo-card');
const batchUrl = window.location.pathname.replace(/\.html$/, '');
const actionLabels = {
  correct: 'Verified', missed: 'Corrected', unreadable: 'Marked as not visible in this photo', other: 'Issue recorded', pending: 'Needs review',
  literal_only: 'Number verified as written · Street suffix needs review',
};

function stored(action) {
  return Boolean(action && action !== 'pending');
}

function updateProgress(photos) {
  progress.textContent = `Reviewed ${photos.filter(photo => stored(photo.action)).length} / ${photos.length} photos`;
}

function createCard(photo, data) {
  const card = template.content.cloneNode(true);
  card.querySelector('article').id = `frame-${photo.frame}`;
  const label = String(photo.frame).padStart(2, '0');
  const position = `${photo.lat.toFixed(7)},${photo.lng.toFixed(7)}`;
  const form = card.querySelector('form');
  const choices = form.elements.action;
  const note = form.elements.note;
  const literal = form.elements.literal;
  const status = card.querySelector('.status');
  const reset = card.querySelector('.reset');
  const image = card.querySelector('.photo');
  const recognition = card.querySelector('.recognition');
  const save = card.querySelector('button[type="submit"]');
  const hasDetail = photo.hasDetail || Boolean(photo.contextBox);

  card.querySelector('.frame').textContent = `Photo ${label}`;
  card.querySelector('.angle').textContent = `${photo.fov}° field of view · Heading ${photo.heading}°`;
  const map = card.querySelector('.position a');
  map.textContent = position;
  map.title = 'Open the camera location in Google Maps';
  map.href = `https://www.google.com/maps?q=${position}`;
  const copy = card.querySelector('.copy');
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(position);
      copy.textContent = 'Copied';
    } catch {
      window.getSelection()?.selectAllChildren(map);
      copy.textContent = 'Coordinates selected. Press Copy.';
    }
  });

  const unavailable = card.querySelector('.image-error');
  const outline = card.querySelector('.plate-outline');
  const imageLink = card.querySelector('.photo-link');
  image.alt = `Street facade in photo ${label}`;
  imageLink.href = `${batchUrl}/photo/${photo.frame}`;
  imageLink.setAttribute('aria-label', `Open photo ${label} at full size`);
  image.addEventListener('error', () => {
    imageLink.hidden = true;
    outline.hidden = true;
    unavailable.hidden = false;
  });
  if (photo.contextBox) {
    const [left, top, right, bottom] = photo.contextBox;
    Object.assign(outline.style, {
      left: `${left / 10}%`, top: `${top / 10}%`, width: `${(right - left) / 10}%`, height: `${(bottom - top) / 10}%`,
    });
    image.addEventListener('load', () => { outline.hidden = false; });
  }
  image.src = imageLink.getAttribute('href');
  if (hasDetail) {
    const detail = card.querySelector('.plate-detail');
    const detailImage = detail.querySelector('img');
    detailImage.addEventListener('load', () => { detail.hidden = false; });
    detailImage.src = `${image.getAttribute('src')}/detail`;
  }
  if (photo.captureNote) {
    const captureNote = card.querySelector('.capture-note');
    captureNote.textContent = photo.captureNote;
    captureNote.hidden = false;
  }
  const correct = form.querySelector('[value="correct"]');
  correct.disabled = !photo.observed;
  if (correct.disabled) correct.closest('label').title = 'If you can see a number in this photo, choose Correct the reading.';

  function showStatus(message, error = false) {
    status.textContent = message;
    status.classList.toggle('error', error);
  }

  function updateFields() {
    literal.closest('label').hidden = choices.value !== 'missed';
    literal.required = choices.value === 'missed';
    note.required = choices.value === 'other';
  }

  function renderSaved() {
    let read = photo.rawObserved ? `Original reading ${photo.rawObserved} · Normalized format ${photo.observed}` : `System reading ${photo.observed || '—'}`;
    if (hasDetail) read = `Read ${photo.observed} · Entrance needs verification`;
    const correction = photo.literal && photo.literal !== (photo.rawObserved || photo.observed);
    recognition.textContent = `${read}${correction ? ` · Reviewed number ${photo.literal}` : ''}`;
    choices.value = photo.action === 'literal_only' ? 'correct' : stored(photo.action) ? photo.action : '';
    literal.value = photo.action === 'missed' ? photo.literal : '';
    note.value = photo.note || '';
    reset.hidden = !stored(photo.action);
    updateFields();
    showStatus(hasDetail && photo.action === 'correct' ? 'Number reading verified' : actionLabels[photo.action] ?? 'Needs review');
  }

  async function submit(action) {
    const typed = literal.value.trim();
    const comment = note.value.trim();
    if (action === 'missed' && !typed) { literal.focus(); showStatus('Enter the number you see.', true); return; }
    if (action === 'other' && !comment) { note.focus(); showStatus('Describe the issue.', true); return; }
    save.disabled = reset.disabled = true;
    showStatus('Saving…');
    try {
      const response = await fetch('/api/addresses/street-photo-review', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({batch:data.batch, frame:photo.frame, revision:photo.revision, action,
                              literal:action === 'missed' ? typed : null, note:action === 'pending' ? '' : comment}),
      });
      if (!response.ok) throw new Error('Could not save the review. Try again.');
      const result = await response.json();
      if (result.status === 'stale') throw new Error('Another page updated this photo. Refresh before submitting.');
      if (result.status === 'invalid_number') throw new Error('Enter the number exactly as shown in the photo.');
      if (result.status !== 'saved') throw new Error('Could not save the review. Try again.');
      Object.assign(photo, result, {note: action === 'pending' ? '' : comment});
      renderSaved();
      updateProgress(data.photos);
    } catch (error) {
      showStatus(error.message || 'Could not save the review. Try again.', true);
    } finally {
      save.disabled = reset.disabled = false;
    }
  }

  form.addEventListener('change', updateFields);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!choices.value) { showStatus('Select a review result first.', true); return; }
    void submit(choices.value);
  });
  reset.addEventListener('click', () => { void submit('pending'); });
  renderSaved();
  return card;
}

async function load() {
  const response = await fetch(`${batchUrl}/data`);
  if (!response.ok) throw new Error('These photos could not be loaded.');
  const data = await response.json();
  document.querySelector('#street').textContent = `${data.street} · Copy the camera coordinates or open the map`;
  gallery.replaceChildren(...data.photos.map(photo => createCard(photo, data)));
  updateProgress(data.photos);
  if (/^#frame-\d+$/.test(location.hash)) document.getElementById(location.hash.slice(1))?.scrollIntoView();
}

load().catch(error => { progress.textContent = error.message; });
