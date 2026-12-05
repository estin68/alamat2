import { ui, confirmableLiteral, photoFeedbackText, photoReader, photoReadingText, streetDescription } from './survey-photo-info.js';

const match = location.pathname.match(/^\/alamat\/survey-photo\/(gs-[a-f0-9]{32})\/([a-f0-9]{20})\.html$/);
const status = document.querySelector('#status');
const review = document.querySelector('#photo-review');
const form = document.querySelector('#feedback-form');
const choices = form.elements.action;
const literal = form.elements.literal;
const note = form.elements.note;
const correction = document.querySelector('#correction-entry');
const feedbackStatus = document.querySelector('#feedback-status');
const reset = document.querySelector('#feedback-reset');
const save = form.querySelector('[type="submit"]');
const cameraPanel = document.querySelector('#camera-panel');
const headingOffset = document.querySelector('#heading-offset');
const pitchOffset = document.querySelector('#pitch-offset');
const fovControl = document.querySelector('#fov-control');
const previewButton = document.querySelector('#preview-angle');
const restoreButton = document.querySelector('#restore-angle');
const saveAngleButton = document.querySelector('#save-angle');
const angleStatus = document.querySelector('#angle-status');
const savedAngle = document.querySelector('#saved-angle');
const photoStage = document.querySelector('#photo-stage');
const dragHint = document.querySelector('#drag-hint');
const photoImage = document.querySelector('#photo-image');
const photoCaption = document.querySelector('#photo-caption');
const stepLeftButton = document.querySelector('#step-left');
const stepRightButton = document.querySelector('#step-right');
const stepStatus = document.querySelector('#step-status');
const zoomInButton = document.querySelector('#zoom-in');
const zoomOutButton = document.querySelector('#zoom-out');
const retakeButton = document.querySelector('#retake-photo');
const retakeStatus = document.querySelector('#retake-status');
const retakeLink = document.querySelector('#retake-link');
const inferenceNote = document.querySelector('#inference-note');
const reviewHeading = document.querySelector('#photo-review h2');
const reviewIntro = document.querySelector('#photo-review > p');
const reviewImageNote = document.querySelector('#review-image-note');
let photo;
let feedback;
let originalImage;
let originalCaption;
let viewChanged = false;
let previewedCamera;
let displayedCamera;
let dragState;
let previewBusy = false;
let retakeBusy = false;
let moveBusy = false;
let zoomTimer;
const PHOTO_HINT = ui('拖动转镜头 · 左右箭头沿街走一步 · 滚轮缩放', 'Drag to turn · use the side arrows to move along the street · scroll to zoom');

document.querySelector('#photo-url').textContent = location.href;

async function request(operation, extra = {}) {
  const response = await fetch('/api/addresses/investigate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ operation, jobId: match[1], photoId: match[2], ...extra }),
  });
  const result = await response.json();
  if (!response.ok) {
    const message = typeof result.error === 'string' ? result.error : result.error?.message;
    throw new Error(localizeServiceMessage(message) || ui('照片暂时无法读取。', 'Couldn’t load the photo.'));
  }
  return result;
}

function showFeedbackStatus(message, error = false) {
  feedbackStatus.textContent = message;
  feedbackStatus.classList.toggle('error', error);
}

function showAngleStatus(message, error = false) {
  angleStatus.textContent = message;
  angleStatus.classList.toggle('error', error);
}

function readCamera() {
  return {
    heading: Number(((photo.heading + Number(headingOffset.value) + 360) % 360).toFixed(1)),
    pitch: Number(Math.max(-42, Math.min(35, photo.pitch + Number(pitchOffset.value))).toFixed(1)),
    fov: Number(fovControl.value),
  };
}

function sameCamera(a, b) {
  return a.heading === b.heading && a.pitch === b.pitch && a.fov === b.fov;
}

function clamp(value, minimum, maximum) {
  return Math.max(minimum, Math.min(maximum, value));
}

function angleDelta(heading, origin) {
  return (heading - origin + 540) % 360 - 180;
}

function originalCamera() {
  return { heading: photo.heading, pitch: photo.pitch, fov: photo.fov };
}

function updateCameraLabels() {
  const camera = readCamera();
  const turn = Number(headingOffset.value);
  document.querySelector('#heading-value').textContent = `${camera.heading}° · ${turn < 0 ? ui('左', 'left') : turn > 0 ? ui('右', 'right') : ui('原位', 'starting position')}${turn ? ` ${Math.abs(turn)}°` : ''}`;
  document.querySelector('#pitch-value').textContent = `${camera.pitch}°`;
  document.querySelector('#fov-value').textContent = `${camera.fov}°`;
}

function setCameraControls(camera) {
  headingOffset.value = String(Math.round(angleDelta(camera.heading, photo.heading) * 2) / 2);
  pitchOffset.value = String(Math.round((camera.pitch - photo.pitch) * 2) / 2);
  fovControl.value = String(Math.round(camera.fov));
  updateCameraLabels();
}

function showOriginal() {
  if (!originalImage) return;
  photoImage.src = originalImage;
  photoCaption.textContent = !viewChanged && feedback?.action === 'correct' && feedback.literal
    ? ui('{0}。© Google Street View', '{0}. © Google Street View', photoFeedbackText({ ...photo, feedback }))
    : originalCaption;
  displayedCamera = originalCamera();
  previewedCamera = null;
  saveAngleButton.disabled = true;
  updateReviewAvailability();
}

for (const control of [headingOffset, pitchOffset, fovControl]) {
  control.addEventListener('input', () => {
    updateCameraLabels();
    previewedCamera = null;
    saveAngleButton.disabled = true;
    showAngleStatus(ui('参数已改变，点击「预览这个角度」查看照片。', 'The settings have changed. Select “Preview this angle” to see the photo.'));
  });
}

async function previewCamera(camera) {
  if (previewBusy || retakeBusy || moveBusy) return;
  if (sameCamera(camera, displayedCamera)) {
    previewedCamera = sameCamera(camera, originalCamera()) ? null : camera;
    saveAngleButton.disabled = !previewedCamera;
    showAngleStatus(ui('这个角度已经显示在照片中。', 'The photo already shows this angle.'));
    return;
  }
  if (sameCamera(camera, originalCamera())) {
    showOriginal();
    showAngleStatus(viewChanged ? ui('现在显示当前同机位照片。可继续拖动尝试其他角度。', 'Showing the current photo from this viewpoint. Drag to try another angle.')
      : ui('现在显示原照片。可继续拖动照片尝试其他角度。', 'Showing the original photo. Drag to try another angle.'));
    return;
  }
  previewBusy = true;
  updateReviewAvailability();
  previewButton.disabled = restoreButton.disabled = saveAngleButton.disabled = true;
  retakeButton.disabled = zoomInButton.disabled = zoomOutButton.disabled = true;
  stepLeftButton.disabled = stepRightButton.disabled = true;
  photoStage.classList.add('busy');
  dragHint.textContent = ui('正在更新这个角度…', 'Updating the angle…');
  for (const control of [headingOffset, pitchOffset, fovControl]) control.disabled = true;
  showAngleStatus(ui('正在从同一个街景位置取回新角度…', 'Fetching a new angle from the same Street View position…'));
  try {
    const result = await request('survey-photo-angle-preview', { camera });
    if (result.status !== 'available' || !/^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i.test(result.image)) {
      throw new Error(ui('这个角度暂时无法预览，请稍后重试。', 'This angle could not be previewed. Please try again.'));
    }
    photoImage.src = result.image;
    photoCaption.textContent = ui('角度预览 · 朝向 {0}° · 俯仰 {1}° · 视角 {2}°。这是同一机位的新取景，尚未识别门牌。© Google Street View', 'Angle preview · heading {0}° · pitch {1}° · field of view {2}°. This is a new view from the same position. Its house number has not been read. © Google Street View', result.camera.heading, result.camera.pitch, result.camera.fov);
    displayedCamera = result.camera;
    previewedCamera = result.camera;
    saveAngleButton.disabled = false;
    showAngleStatus(ui('已显示新角度。满意的话点击「保存推荐角度」。', 'Showing the new angle. Select “Save recommended angle” to keep it.'));
  } catch (error) {
    showAngleStatus(error.message || ui('这个角度暂时无法预览。', 'This angle could not be previewed.'), true);
  } finally {
    previewBusy = false;
    updateReviewAvailability();
    previewButton.disabled = restoreButton.disabled = false;
    retakeButton.disabled = zoomInButton.disabled = zoomOutButton.disabled = false;
    stepLeftButton.disabled = stepRightButton.disabled = false;
    photoStage.classList.remove('busy');
    dragHint.textContent = PHOTO_HINT;
    for (const control of [headingOffset, pitchOffset, fovControl]) control.disabled = false;
  }
}

previewButton.addEventListener('click', () => {
  void previewCamera(readCamera());
});

function cameraFromDrag(base, dx, dy) {
  const width = photoStage.clientWidth || 700;
  const scale = base.fov * 1.5 / width;
  const heading = Math.round(clamp(angleDelta(base.heading, photo.heading) - dx * scale, -60, 60) * 2) / 2;
  const pitch = Math.round(clamp(base.pitch - photo.pitch + dy * scale,
    Math.max(-25, -42 - photo.pitch), Math.min(25, 35 - photo.pitch)) * 2) / 2;
  return {
    heading: Number(((photo.heading + heading + 360) % 360).toFixed(1)),
    pitch: Number(clamp(photo.pitch + pitch, -42, 35).toFixed(1)),
    fov: base.fov,
  };
}

function endDrag(event, cancelled = false) {
  if (!dragState || event.pointerId !== dragState.pointerId) return;
  const active = dragState;
  dragState = null;
  if (photoStage.hasPointerCapture(event.pointerId)) photoStage.releasePointerCapture(event.pointerId);
  photoStage.classList.remove('dragging');
  photoImage.style.transform = '';
  dragHint.textContent = PHOTO_HINT;
  updateReviewAvailability();
  if (!active.moved || cancelled) {
    if (cancelled && active.moved) setCameraControls(active.initialControls);
    return;
  }
  const camera = cameraFromDrag(active.camera, event.clientX - active.x, event.clientY - active.y);
  setCameraControls(camera);
  previewedCamera = null;
  saveAngleButton.disabled = true;
  void previewCamera(readCamera());
}

photoStage.addEventListener('pointerdown', (event) => {
  if (!photo || previewBusy || retakeBusy || moveBusy || dragState || event.target.closest('button')
      || (event.pointerType === 'mouse' && event.button !== 0)) return;
  event.preventDefault();
  dragState = { pointerId: event.pointerId, x: event.clientX, y: event.clientY,
    camera: displayedCamera, initialControls: readCamera(), moved: false };
  photoStage.setPointerCapture(event.pointerId);
  photoStage.classList.add('dragging');
});

photoStage.addEventListener('pointermove', (event) => {
  if (!dragState || event.pointerId !== dragState.pointerId) return;
  const dx = event.clientX - dragState.x;
  const dy = event.clientY - dragState.y;
  if (Math.hypot(dx, dy) < 8 && !dragState.moved) return;
  dragState.moved = true;
  updateReviewAvailability();
  const camera = cameraFromDrag(dragState.camera, dx, dy);
  setCameraControls(camera);
  previewedCamera = null;
  saveAngleButton.disabled = true;
  photoImage.style.transform = `translate3d(${clamp(dx * .35, -35, 35)}px, ${clamp(dy * .35, -35, 35)}px, 0) scale(1.12)`;
  dragHint.textContent = ui('松手预览 · 朝向 {0}° · 俯仰 {1}°', 'Release to preview · heading {0}° · pitch {1}°', camera.heading, camera.pitch);
});

photoStage.addEventListener('pointerup', (event) => endDrag(event));
photoStage.addEventListener('pointercancel', (event) => endDrag(event, true));

function zoomOnPhoto(direction) {
  if (!photo || previewBusy || retakeBusy || moveBusy) return;
  const camera = readCamera();
  const fov = Math.round(clamp(camera.fov * (direction > 0 ? .82 : 1.22), 8, 90));
  if (fov === camera.fov) return;
  setCameraControls({ ...camera, fov });
  previewedCamera = null;
  saveAngleButton.disabled = true;
  clearTimeout(zoomTimer);
  showAngleStatus(ui('正在调整照片里的缩放…', 'Adjusting zoom…'));
  zoomTimer = setTimeout(() => { void previewCamera(readCamera()); }, 240);
}

zoomInButton.addEventListener('click', () => zoomOnPhoto(1));
zoomOutButton.addEventListener('click', () => zoomOnPhoto(-1));
photoStage.addEventListener('wheel', (event) => {
  if (event.target.closest('button')) return;
  event.preventDefault();
  zoomOnPhoto(event.deltaY < 0 ? 1 : -1);
}, { passive: false });

async function moveOneStep(direction) {
  if (!photo || previewBusy || retakeBusy || moveBusy) return;
  clearTimeout(zoomTimer);
  moveBusy = true;
  for (const control of [headingOffset, pitchOffset, fovControl, previewButton, restoreButton,
    saveAngleButton, zoomInButton, zoomOutButton, retakeButton, stepLeftButton, stepRightButton]) control.disabled = true;
  photoStage.classList.add('busy');
  stepStatus.classList.remove('error');
  stepStatus.textContent = ui('正在沿街向{0}找下一张真实街景…', 'Looking {0} along the street for the next Street View photo…', direction === 'left' ? ui('左', 'left') : ui('右', 'right'));
  try {
    const result = await request('survey-photo-step', { direction, camera: readCamera() });
    if (result.status === 'no_next_view') throw new Error(ui('这一侧没有找到下一张可用街景，请试另一侧。', 'No further Street View photo was found in this direction. Try the other direction.'));
    if (result.status !== 'moved' || !/^http:\/\/127\.0\.0\.1:\d+\/alamat\/survey-photo\/gs-[a-f0-9]{32}\/[a-f0-9]{20}\.html$/.test(result.href)) {
      throw new Error(result.status === 'paused' ? ui('街景请求额度已满，请稍后重试。', 'The Street View request limit was reached. Please try again later.') : ui('暂时不能移动到下一张街景。', 'Couldn’t move to the next Street View photo.'));
    }
    stepStatus.textContent = ui('已找到沿街的下一张照片，正在打开固定 URL…', 'Found the next photo along the street. Opening its saved link…');
    location.assign(result.href);
  } catch (error) {
    stepStatus.classList.add('error');
    stepStatus.textContent = error.message || ui('暂时不能移动到下一张街景。', 'Couldn’t move to the next Street View photo.');
  } finally {
    moveBusy = false;
    for (const control of [headingOffset, pitchOffset, fovControl, previewButton, restoreButton,
      zoomInButton, zoomOutButton, retakeButton, stepLeftButton, stepRightButton]) control.disabled = false;
    saveAngleButton.disabled = !previewedCamera;
    photoStage.classList.remove('busy');
  }
}

stepLeftButton.addEventListener('click', () => { void moveOneStep('left'); });
stepRightButton.addEventListener('click', () => { void moveOneStep('right'); });

retakeButton.addEventListener('click', async () => {
  if (!photo || previewBusy || retakeBusy || moveBusy) return;
  clearTimeout(zoomTimer);
  retakeBusy = true;
  retakeButton.disabled = zoomInButton.disabled = zoomOutButton.disabled = true;
  stepLeftButton.disabled = stepRightButton.disabled = true;
  previewButton.disabled = restoreButton.disabled = saveAngleButton.disabled = true;
  photoStage.classList.add('busy');
  retakeStatus.classList.remove('error');
  retakeStatus.textContent = ui('正在按图上角度重拍，并交给 OpenAI 判断屋内门与门牌…', 'Retaking this view and asking OpenAI to identify the front door and house number…');
  try {
    const camera = readCamera();
    const result = await request('survey-photo-retake', { camera,
      forFeedback: viewChanged && sameCamera(camera, originalCamera()) });
    if (result.status !== 'saved' || !/^http:\/\/127\.0\.0\.1:\d+\/alamat\/survey-photo\/gs-[a-f0-9]{32}\/[a-f0-9]{20}\.html$/.test(result.href)) {
      throw new Error(result.status === 'paused' ? ui('当前照片请求额度已满，请稍后重试。', 'The photo request limit was reached. Please try again later.')
        : result.status === 'vision_failed' ? ui('OpenAI 暂时无法判断这张照片，请重试。', 'OpenAI could not assess this photo. Please try again.')
          : ui('重拍未完成，请稍后重试。', 'The retake did not finish. Please try again later.'));
    }
    retakeLink.href = result.href;
    retakeLink.textContent = ui('新照片 URL：{0}', 'New photo URL: {0}', result.href);
    retakeLink.hidden = false;
    retakeStatus.textContent = ui('{0}。正在打开新照片供你反馈。', '{0}. Opening the new photo for feedback.', photoReadingText(result.photo));
    location.assign(result.href);
  } catch (error) {
    retakeStatus.classList.add('error');
    retakeStatus.textContent = error.message || ui('重拍未完成，请重试。', 'The retake did not finish. Please try again.');
  } finally {
    retakeBusy = false;
    retakeButton.disabled = zoomInButton.disabled = zoomOutButton.disabled = false;
    stepLeftButton.disabled = stepRightButton.disabled = false;
    previewButton.disabled = restoreButton.disabled = false;
    saveAngleButton.disabled = !previewedCamera;
    photoStage.classList.remove('busy');
  }
});

restoreButton.addEventListener('click', () => {
  setCameraControls(originalCamera());
  showOriginal();
  showAngleStatus(viewChanged ? ui('已恢复当前同机位照片和起始参数。', 'Restored the current photo from this viewpoint and its starting settings.') : ui('已恢复原照片和原始参数。', 'Restored the original photo and its settings.'));
});

saveAngleButton.addEventListener('click', () => {
  if (!previewedCamera) return;
  const action = feedback.action === 'pending' ? 'angle' : feedback.action;
  void saveFeedback(action, previewedCamera, true);
});

function updateFields() {
  correction.hidden = choices.value !== 'missed';
  literal.required = choices.value === 'missed';
  note.required = choices.value === 'other';
  inferenceNote.hidden = choices.value !== 'streetview_missing';
}

function updateReviewAvailability() {
  const original = originalImage && !viewChanged && !previewBusy && !dragState?.moved
    && displayedCamera && sameCamera(displayedCamera, originalCamera());
  for (const choice of choices) {
    if (choice.value === 'other') continue;
    choice.disabled = !original || (choice.value === 'correct' && !confirmableLiteral(photo));
  }
  reviewImageNote.hidden = Boolean(original);
  reviewImageNote.textContent = viewChanged ? ui('原图已更新。可记录取景问题，或重拍后在新照片上判断门牌。', 'The original image has changed. Record a framing issue or retake it to review the new image.')
    : !originalImage ? ui('载入原图后可以判断门牌。已保存的反馈仍可查看或撤回。', 'Load the original photo to review its number. Saved feedback can still be viewed or withdrawn.')
      : ui('要判断原照片的门牌，请点「看原图并重置」。要判断这个角度，请点「重拍并识别」。', 'Select “Show original and reset” to review the original number, or “Retake and read” to review this angle.');
}

function renderFeedback() {
  for (const choice of choices) choice.checked = false;
  if (feedback.action !== 'pending' && feedback.action !== 'angle') choices.value = feedback.action;
  literal.value = feedback.action === 'missed' ? feedback.literal || '' : '';
  note.value = feedback.note || '';
  reset.hidden = feedback.action === 'pending';
  updateFields();
  showFeedbackStatus(photoFeedbackText({ ...photo, feedback }));
  if (photo?.viewRole === 'retake') {
    reviewIntro.textContent = feedback.action === 'correct' && feedback.literal
      ? ui('照片上的 {0} 已由你确认。可调整角度、修改反馈或撤回。', 'You confirmed {0} in this photo. You can adjust the angle, edit your feedback, or withdraw it.', feedback.literal)
      : photo.unlocatedReadings?.length
        ? ui('照片读到 {0}，请核对号码属于哪一户。', 'The photo shows {0}. Check which home it belongs to.', photo.unlocatedReadings.join(ui('、', ', ')))
        : photo.candidateReadings?.length
          ? ui('请确认{0}候选号是否属于这户，也可继续调整角度并重拍。', 'Check whether the candidate from {0} belongs to this home. You can also adjust the angle and retake the photo.', photoReader(photo.candidateSource))
          : ui('请根据这张新照片判断候选读数，也可继续在图上调整角度并重拍。', 'Review the candidate reading in this new photo, or adjust the angle and retake it.');
    retakeStatus.textContent = feedback.action === 'correct' && feedback.literal
      ? ui('已保存为固定照片 URL。{0}。', 'Saved as a permanent photo link. {0}.', photoFeedbackText({ ...photo, feedback }))
      : ui('已保存为固定照片 URL。{0}。', 'Saved as a permanent photo link. {0}.', photoReadingText(photo));
  }
  if (photo) {
    const details = document.querySelector('#photo-details');
    details.replaceChildren();
    for (const label of [ui('朝向 {0}°', 'Heading {0}°', photo.heading), ui('俯仰 {0}°', 'Pitch {0}°', photo.pitch), ui('视角 {0}°', 'Field of view {0}°', photo.fov),
      photoReadingText(photo),
      photo.capturedAt ? ui('街景影像 {0}', 'Street View imagery {0}', photo.capturedAt) : null]) {
      if (!label) continue;
      const item = document.createElement('span');
      item.textContent = label;
      details.append(item);
    }
    if (displayedCamera && sameCamera(displayedCamera, originalCamera())) showOriginal();
  }
  updateReviewAvailability();
  savedAngle.hidden = !feedback.camera;
  if (feedback.camera) {
    savedAngle.textContent = ui('已保存推荐角度：朝向 {0}° · 俯仰 {1}° · 视角 {2}°', 'Saved recommended angle: heading {0}° · pitch {1}° · field of view {2}°', feedback.camera.heading, feedback.camera.pitch, feedback.camera.fov);
  }
}

async function saveFeedback(action, camera = previewedCamera || feedback.camera, useSavedFields = false) {
  if (!useSavedFields && form.querySelector(`[name="action"][value="${action}"]`)?.disabled) {
    showFeedbackStatus(reviewImageNote.textContent || ui('请根据原照片判断门牌。', 'Review the number in the original photo.'), true);
    return;
  }
  const typed = useSavedFields ? feedback.literal || '' : literal.value.trim();
  const comment = useSavedFields ? feedback.note || '' : note.value.trim();
  if (action === 'missed' && !typed) {
    literal.focus();
    showFeedbackStatus(ui('请输入你看到的门牌号。', 'Enter the number you can see.'), true);
    return;
  }
  if (action === 'other' && !comment) {
    note.focus();
    showFeedbackStatus(ui('请输入遇到的问题或希望调整的取景。', 'Describe the issue or the framing change you would like.'), true);
    return;
  }
  save.disabled = reset.disabled = saveAngleButton.disabled = true;
  let saved = false;
  showFeedbackStatus(ui('保存中…', 'Saving…'));
  try {
    const result = await request('survey-photo-feedback', {
      revision: feedback.revision, action, literal: action === 'missed' ? typed : null,
      note: action === 'pending' ? '' : comment, camera: action === 'pending' ? null : camera,
    });
    if (result.status === 'stale') throw new Error(ui('这张照片在另一页已更新，请刷新后再提交。', 'This photo was updated in another tab. Refresh before submitting.'));
    if (result.status === 'invalid_number') throw new Error(ui('门牌格式无法识别，请按照片原文输入。', 'Unrecognized house-number format. Enter it exactly as it appears in the photo.'));
    if (result.status !== 'saved') throw new Error(ui('保存失败，请重试。', 'Couldn’t save. Please try again.'));
    feedback = result;
    if (result.registry) photo.registeredAddressId = result.registry.status === 'registered' ? result.registry.addressId : null;
    saved = true;
    renderFeedback();
    if (action === 'pending') {
      setCameraControls(originalCamera());
      showOriginal();
      showAngleStatus(ui('反馈和推荐角度已撤回。', 'Feedback and the recommended angle were withdrawn.'));
    } else if (camera) {
      saveAngleButton.disabled = true;
      showAngleStatus(ui('推荐角度已保存；重开这个 URL 仍能看到参数。', 'Recommended angle saved. The settings will be available when you reopen this link.'));
    }
  } catch (error) {
    showFeedbackStatus(error.message || ui('保存失败，请重试。', 'Couldn’t save. Please try again.'), true);
  } finally {
    save.disabled = reset.disabled = false;
    saveAngleButton.disabled = saved || !previewedCamera;
  }
}

form.addEventListener('change', updateFields);
form.addEventListener('submit', (event) => {
  event.preventDefault();
  if (!choices.value) {
    showFeedbackStatus(ui('请先选择一个判断。', 'Select a finding first.'), true);
    return;
  }
  void saveFeedback(choices.value);
});
reset.addEventListener('click', () => { void saveFeedback('pending'); });

async function load() {
  const result = await request('survey-photo');
  photo = result.photo;
  if (photo) {
    feedback = photo.feedback;
    const candidates = photo.candidateReadings || [];
    const scope = [streetDescription(photo), ui('照片 {0}', 'Photo {0}', photo.index)].filter(Boolean).join(' · ');
    document.title = `${scope} · ${photoReadingText(photo)} · alamat`;
    document.querySelector('#photo-label').textContent = `${scope}${photo.viewRole === 'review' ? ui(' · 同角度反馈复核图', ' · same-angle review') : photo.viewRole === 'retake' ? ui(' · 你重拍的角度', ' · your retake')
      : photo.viewRole === 'step' ? ui(' · 沿街移动一步', ' · one step along the street') : ''}`;
    if (photo.batchHref) {
      const batchLink = document.querySelector('#batch-link');
      batchLink.href = photo.batchHref;
      batchLink.hidden = false;
    }
    if (!photo.readings.length && candidates.length === 1) {
      form.querySelector('[value="correct"]').closest('label').lastChild.textContent = photo.unlocatedReadings?.includes(candidates[0])
        ? ui('确认照片上的 {0} 属于这户', 'Confirm that {0} in the photo belongs to this home', candidates[0]) : ui('确认照片上的候选号 {0}', 'Confirm candidate number {0} in the photo', candidates[0]);
    }
    renderFeedback();
    setCameraControls(feedback.camera || originalCamera());
    review.hidden = false;
  }
  if (!['available', 'view_changed'].includes(result.status)
      || !/^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i.test(result.image)) {
    status.textContent = result.status === 'imagery_changed' ? ui('原机位当前无法提供可复核的照片。', 'The original viewpoint could not provide a photo for review.')
      : result.status === 'paused' ? ui('照片请求已达到本地调查额度，请稍后重试。', 'The local survey photo request limit was reached. Please try again later.') : ui('这张照片暂时无法读取。', 'This photo could not be loaded.');
    return;
  }
  viewChanged = result.status === 'view_changed';
  originalImage = result.image;
  originalCaption = viewChanged
    ? ui('当前同机位画面的文件与调查原图不一致；原图读数不能用它直接确认。© Google Street View', 'Today’s image from this viewpoint differs from the survey original. It cannot confirm the original reading. © Google Street View')
    : photo.viewRole === 'step'
      ? ui('这是沿街移动后的真实街景广角，尚未交给 OpenAI 识别；选好角度后按「重拍并识别」。© Google Street View', 'This wide view is from a new position along the street. After framing it, select “Retake and read” to run recognition. © Google Street View')
      : ui('{0}。© Google Street View', '{0}. © Google Street View', photoReadingText(photo));
  if (viewChanged) {
    reviewHeading.textContent = ui('原照片反馈', 'Original photo feedback');
    if (photo.reviewPhoto) {
      retakeLink.href = photo.reviewPhoto.href;
      retakeLink.textContent = ui('打开同角度复核图，直接填写门牌反馈', 'Open the same-angle review photo and give feedback');
      retakeLink.hidden = false;
    }
    reviewIntro.textContent = ui('上方显示同一机位的新画面。可拖动照片推荐角度。', 'Showing a new image from the same viewpoint. Drag to suggest an angle.');
    restoreButton.textContent = ui('回到起始角度', 'Return to starting angle');
  } else if (photo.viewRole === 'retake') {
    reviewHeading.textContent = ui('重拍照片的门牌反馈', 'House-number feedback on the retake');
  } else if (photo.viewRole === 'step') {
    reviewHeading.textContent = ui('移动后照片的门牌反馈', 'House-number feedback on the new viewpoint');
    reviewIntro.textContent = ui('这是未识别的沿街新机位；可继续拖动、缩放或再走一步，再按「重拍并识别」。', 'This new viewpoint has not been analysed. Drag, zoom or move along the street, then select “Retake and read”.');
    stepStatus.textContent = ui('已沿街移动一步。当前照片有固定 URL，但尚未调用 OpenAI。', 'Moved one step along the street. This photo has a permanent link. OpenAI has not analysed it yet.');
  }
  showOriginal();
  document.querySelector('#photo-figure').hidden = false;
  cameraPanel.hidden = false;
  showAngleStatus(feedback.camera ? ui('已载入保存的参数。点「预览这个角度」查看，或直接拖动照片。', 'Loaded the saved settings. Select “Preview this angle” or drag the photo.')
    : ui('照片两侧可沿街移动一步；拖动转镜头，滚轮缩放，选好后按「重拍并识别」。', 'Use the side arrows to move, drag to turn and scroll to zoom. Select “Retake and read” when ready.'));
  status.hidden = true;
}

if (!match) {
  status.textContent = ui('照片链接无效。', 'Invalid photo link.');
} else {
  load().catch((error) => { status.textContent = error.message || ui('照片暂时无法读取。', 'Couldn’t load the photo.'); });
}
import { localizeServiceMessage } from './survey-messages.js';
