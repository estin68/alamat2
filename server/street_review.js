import { ui } from './survey-photo-info.js';

const gallery = document.querySelector('#photos');
const progress = document.querySelector('#progress');
const template = document.querySelector('#photo-card');
const batchUrl = window.location.pathname.replace(/\.html$/, '');
const actionLabels = {
  correct: ui('已确认', 'Confirmed'), missed: ui('已纠正', 'Corrected'), unreadable: ui('已标为本图看不到门牌', 'No number visible in this photo'), other: ui('已记录问题', 'Issue recorded'), pending: ui('待复查', 'Awaiting review'),
  literal_only: ui('已确认门牌原文 · 街道后缀待核对', 'Inscription confirmed · street suffix needs review'),
};

function stored(action) {
  return Boolean(action && action !== 'pending');
}

function updateProgress(photos) {
  progress.textContent = ui('已复查 {0} / {1} 张', 'Reviewed {0} of {1} photos', photos.filter(photo => stored(photo.action)).length, photos.length);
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

  card.querySelector('.frame').textContent = ui('照片 {0}', 'Photo {0}', label);
  card.querySelector('.angle').textContent = ui('{0}° 视野 · 朝向 {1}°', '{0}° field of view · heading {1}°', photo.fov, photo.heading);
  const map = card.querySelector('.position a');
  map.textContent = position;
  map.title = ui('用相机坐标打开 Google 地图', 'Open camera coordinates in Google Maps');
  map.href = `https://www.google.com/maps?q=${position}`;
  const copy = card.querySelector('.copy');
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(position);
      copy.textContent = ui('已复制', 'Copied');
    } catch {
      window.getSelection()?.selectAllChildren(map);
      copy.textContent = ui('坐标已选中，按复制', 'Coordinates selected. Copy to clipboard.');
    }
  });

  const unavailable = card.querySelector('.image-error');
  const outline = card.querySelector('.plate-outline');
  const imageLink = card.querySelector('.photo-link');
  image.alt = ui('照片 {0} 的街边门面', 'Street frontage in photo {0}', label);
  imageLink.href = `${batchUrl}/photo/${photo.frame}`;
  imageLink.setAttribute('aria-label', ui('打开照片 {0} 原尺寸', 'Open photo {0} at full size', label));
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
  if (correct.disabled) correct.closest('label').title = ui('系统没有报号。有号码时请选择漏读或读错。', 'The system did not return a number. If you can see one, choose the missed or incorrect reading option.');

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
    let read = photo.rawObserved ? ui('原读 {0} · 格式推定 {1}', 'Original reading {0} · inferred format {1}', photo.rawObserved, photo.observed) : ui('系统读数 {0}', 'System reading {0}', photo.observed || '—');
    if (hasDetail) read = ui('已读 {0} · 所属门口待核对', 'Read {0} · entrance needs verification', photo.observed);
    const correction = photo.literal && photo.literal !== (photo.rawObserved || photo.observed);
    recognition.textContent = `${read}${correction ? ui(' · 人工门牌 {0}', ' · reviewer’s number {0}', photo.literal) : ''}`;
    choices.value = photo.action === 'literal_only' ? 'correct' : stored(photo.action) ? photo.action : '';
    literal.value = photo.action === 'missed' ? photo.literal : '';
    note.value = photo.note || '';
    reset.hidden = !stored(photo.action);
    updateFields();
    showStatus(hasDetail && photo.action === 'correct' ? ui('已确认门牌读数', 'House-number reading confirmed') : actionLabels[photo.action] ?? ui('待复查', 'Awaiting review'));
  }

  async function submit(action) {
    const typed = literal.value.trim();
    const comment = note.value.trim();
    if (action === 'missed' && !typed) { literal.focus(); showStatus(ui('请输入你看到的门牌号。', 'Enter the number you can see.'), true); return; }
    if (action === 'other' && !comment) { note.focus(); showStatus(ui('请输入遇到的问题。', 'Describe the issue.'), true); return; }
    save.disabled = reset.disabled = true;
    showStatus(ui('保存中…', 'Saving…'));
    try {
      const response = await fetch('/api/addresses/street-photo-review', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({batch:data.batch, frame:photo.frame, revision:photo.revision, action,
                              literal:action === 'missed' ? typed : null, note:action === 'pending' ? '' : comment}),
      });
      if (!response.ok) throw new Error(ui('保存失败，请重试。', 'Couldn’t save. Please try again.'));
      const result = await response.json();
      if (result.status === 'stale') throw new Error(ui('这张照片在另一页已更新，请刷新后再提交。', 'This photo was updated in another tab. Refresh before submitting.'));
      if (result.status === 'invalid_number') throw new Error(ui('门牌格式无法识别，请按照片原文输入。', 'Unrecognized house-number format. Enter it exactly as it appears in the photo.'));
      if (result.status !== 'saved') throw new Error(ui('保存失败，请重试。', 'Couldn’t save. Please try again.'));
      Object.assign(photo, result, {note: action === 'pending' ? '' : comment});
      renderSaved();
      updateProgress(data.photos);
    } catch (error) {
      showStatus(error.message || ui('保存失败，请重试。', 'Couldn’t save. Please try again.'), true);
    } finally {
      save.disabled = reset.disabled = false;
    }
  }

  form.addEventListener('change', updateFields);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!choices.value) { showStatus(ui('请先选择一个判断。', 'Select a finding first.'), true); return; }
    void submit(choices.value);
  });
  reset.addEventListener('click', () => { void submit('pending'); });
  renderSaved();
  return card;
}

async function load() {
  const response = await fetch(`${batchUrl}/data`);
  if (!response.ok) throw new Error(ui('这批照片暂时无法打开。', 'This batch of photos could not be opened.'));
  const data = await response.json();
  document.querySelector('#street').textContent = ui('{0} · 相机坐标可复制，也可直接点开地图', '{0} · Copy the camera coordinates or open them in the map.', data.street);
  gallery.replaceChildren(...data.photos.map(photo => createCard(photo, data)));
  updateProgress(data.photos);
  if (/^#frame-\d+$/.test(location.hash)) document.getElementById(location.hash.slice(1))?.scrollIntoView();
}

load().catch(error => { progress.textContent = error.message; });
