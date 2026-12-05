const gallery = document.querySelector('#photos');
const progress = document.querySelector('#progress');
const template = document.querySelector('#photo-card');
const batchUrl = window.location.pathname.replace(/\.html$/, '');
const actionLabels = {
  correct: '已确认', missed: '已纠正', unreadable: '已标为本图看不到门牌', other: '已记录问题', pending: '待复查',
  literal_only: '已确认门牌原文 · 街道后缀待核对',
};

function stored(action) {
  return Boolean(action && action !== 'pending');
}

function updateProgress(photos) {
  progress.textContent = `已复查 ${photos.filter(photo => stored(photo.action)).length} / ${photos.length} 张`;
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

  card.querySelector('.frame').textContent = `照片 ${label}`;
  card.querySelector('.angle').textContent = `${photo.fov}° 视野 · 朝向 ${photo.heading}°`;
  const map = card.querySelector('.position a');
  map.textContent = position;
  map.title = '用相机坐标打开 Google 地图';
  map.href = `https://www.google.com/maps?q=${position}`;
  const copy = card.querySelector('.copy');
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(position);
      copy.textContent = '已复制';
    } catch {
      window.getSelection()?.selectAllChildren(map);
      copy.textContent = '坐标已选中，按复制';
    }
  });

  const unavailable = card.querySelector('.image-error');
  const outline = card.querySelector('.plate-outline');
  const imageLink = card.querySelector('.photo-link');
  image.alt = `照片 ${label} 的街边门面`;
  imageLink.href = `${batchUrl}/photo/${photo.frame}`;
  imageLink.setAttribute('aria-label', `打开照片 ${label} 原尺寸`);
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
  if (correct.disabled) correct.closest('label').title = '系统没有报号。有号码时请选择漏读或读错。';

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
    let read = photo.rawObserved ? `原读 ${photo.rawObserved} · 格式推定 ${photo.observed}` : `系统读数 ${photo.observed || '—'}`;
    if (hasDetail) read = `已读 ${photo.observed} · 所属门口待核对`;
    const correction = photo.literal && photo.literal !== (photo.rawObserved || photo.observed);
    recognition.textContent = `${read}${correction ? ` · 人工门牌 ${photo.literal}` : ''}`;
    choices.value = photo.action === 'literal_only' ? 'correct' : stored(photo.action) ? photo.action : '';
    literal.value = photo.action === 'missed' ? photo.literal : '';
    note.value = photo.note || '';
    reset.hidden = !stored(photo.action);
    updateFields();
    showStatus(hasDetail && photo.action === 'correct' ? '已确认门牌读数' : actionLabels[photo.action] ?? '待复查');
  }

  async function submit(action) {
    const typed = literal.value.trim();
    const comment = note.value.trim();
    if (action === 'missed' && !typed) { literal.focus(); showStatus('请输入你看到的门牌号。', true); return; }
    if (action === 'other' && !comment) { note.focus(); showStatus('请输入遇到的问题。', true); return; }
    save.disabled = reset.disabled = true;
    showStatus('保存中…');
    try {
      const response = await fetch('/api/addresses/street-photo-review', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({batch:data.batch, frame:photo.frame, revision:photo.revision, action,
                              literal:action === 'missed' ? typed : null, note:action === 'pending' ? '' : comment}),
      });
      if (!response.ok) throw new Error('保存失败，请重试。');
      const result = await response.json();
      if (result.status === 'stale') throw new Error('这张照片在另一页已更新，请刷新后再提交。');
      if (result.status === 'invalid_number') throw new Error('门牌格式无法识别，请按照片原文输入。');
      if (result.status !== 'saved') throw new Error('保存失败，请重试。');
      Object.assign(photo, result, {note: action === 'pending' ? '' : comment});
      renderSaved();
      updateProgress(data.photos);
    } catch (error) {
      showStatus(error.message || '保存失败，请重试。', true);
    } finally {
      save.disabled = reset.disabled = false;
    }
  }

  form.addEventListener('change', updateFields);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!choices.value) { showStatus('请先选择一个判断。', true); return; }
    void submit(choices.value);
  });
  reset.addEventListener('click', () => { void submit('pending'); });
  renderSaved();
  return card;
}

async function load() {
  const response = await fetch(`${batchUrl}/data`);
  if (!response.ok) throw new Error('这批照片暂时无法打开。');
  const data = await response.json();
  document.querySelector('#street').textContent = `${data.street} · 相机坐标可复制，也可直接点开地图`;
  gallery.replaceChildren(...data.photos.map(photo => createCard(photo, data)));
  updateProgress(data.photos);
  if (/^#frame-\d+$/.test(location.hash)) document.getElementById(location.hash.slice(1))?.scrollIntoView();
}

load().catch(error => { progress.textContent = error.message; });
