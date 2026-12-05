import { ui, evidencePhotoLabel, feedbackPhoto, householdNumberingNote, householdProgress, householdScopeMessage, photoFeedbackText, photoPage, photoReader, photoReadingText, photoReadRate, streetDescription, summarizePhotos } from './survey-photo-info.js';

const match = location.pathname.match(/^\/alamat\/survey-photo-batch\/(gs-[a-f0-9]{32})\.html$/);
const record = location.pathname.match(/^\/alamat\/survey-household\/([a-f0-9]{20})\.html$/);
const progress = document.querySelector('#progress');
const gallery = document.querySelector('#photos');
const template = document.querySelector('#photo-card');
const params = new URLSearchParams(location.search);
const { first, count } = photoPage(params);
const imageCache = new Map();
let generation = 0;

async function request(operation, extra = {}) {
  const response = await fetch('/api/addresses/investigate', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ operation, jobId: match?.[1], ...extra }),
  });
  const result = await response.json();
  if (!response.ok) {
    const message = typeof result.error === 'string' ? result.error : result.error?.message;
    throw new Error(localizeServiceMessage(message) || ui('照片暂时无法读取。', 'Couldn’t load the photo.'));
  }
  return result;
}

function cardFor(photo) {
  const card = template.content.firstElementChild.cloneNode(true);
  const role = photo.viewRole === 'wide' && photo.doorVisible === false ? ui(' · 广角尝试（未定位屋内门）', ' · wide shot (front door not located)')
    : photo.viewRole === 'wide_retry' && photo.doorVisible === false ? ui(' · 换角度广角（未定位屋内门）', ' · alternate wide shot (front door not located)')
    : photo.viewRole === 'wide' ? ui(' · 房屋入口广角', ' · wide entrance view')
    : photo.viewRole === 'wide_retry' ? ui(' · 换角度入口广角', ' · alternate wide entrance view')
    : photo.viewRole === 'detail' ? ui(' · 未读号后近景', ' · close-up after an unreadable number')
      : photo.viewRole === 'retake' ? (photo.readingSource === 'ocr' ? ui(' · 重拍 · 本地 OCR', ' · retake · local OCR') : ui(' · 重拍', ' · retake'))
        : photo.viewRole === 'step' ? ui(' · 沿街移动 · 待识别', ' · moved along street · awaiting recognition') : '';
  card.querySelector('h2').textContent = ui('照片 {0}{1}', 'Photo {0}{1}', photo.index, role);
  card.querySelector('.read').textContent = photoReadingText(photo);
  card.querySelector('.camera').textContent = ui('朝向 {0}° · 俯仰 {1}° · 视角 {2}°', 'Heading {0}° · pitch {1}° · field of view {2}°', photo.heading, photo.pitch, photo.fov);
  if (['wide', 'wide_retry'].includes(photo.viewRole) && photo.doorVisible === false) {
    const note = card.querySelector('.door-note');
    note.hidden = false;
    note.textContent = ui('这张广角尚未定位到屋内的门；需要换角度核对。', 'The front door could not be located in this wide shot. Try a different angle.');
  }
  if (photo.evidenceStatus === 'inferred_only') {
    const note = card.querySelector('.door-note');
    note.hidden = false;
    note.textContent = ui('你已标记：Google Street View 没拍到入口；这户只能保留为推测，不能当作街景实读。', 'You marked this entrance as missing from Google Street View. Its number can only be inferred.');
  }
  const feedback = card.querySelector('.feedback');
  feedback.textContent = photoFeedbackText(photo);
  feedback.dataset.reviewed = String(photo.feedback.action !== 'pending' || Boolean(photo.reviewFeedbackPhoto));
  card.querySelector('.image-link').href = photo.href;
  const review = card.querySelector('.photo-link');
  const target = feedbackPhoto(photo);
  review.href = target.href;
  if (target !== photo) review.textContent = ui('打开同角度复核图与反馈', 'Open same-angle review and feedback');
  card.querySelector('code').textContent = review.href;
  card.querySelector('img').alt = ui('照片 {0} 的街景取景', 'Street View photo {0}', photo.index);
  return card;
}

async function loadImages(selected, cards, jobId, status, current) {
  let next = 0;
  let loaded = 0;
  const worker = async () => {
    while (next < selected.length && current === generation) {
      const index = next++;
      const photo = selected[index];
      const card = cards[index];
      const image = card.querySelector('img');
      const imageStatus = card.querySelector('.image-status');
      const imageNote = card.querySelector('.image-note');
      try {
        const sourceJob = photo.jobId ?? jobId;
        const key = sourceJob + '/' + photo.id;
        let cached = imageCache.get(key);
        if (!cached) {
          const result = await request('survey-photo', { jobId: sourceJob, photoId: photo.id });
          if (!['available', 'view_changed'].includes(result.status)
              || !/^data:image\/jpeg;base64,[a-z0-9+/]+=*$/i.test(result.image)) {
            throw new Error(ui('照片暂时无法还原', 'Couldn’t restore the photo'));
          }
          cached = { src: result.image, changed: result.status === 'view_changed' };
          imageCache.set(key, cached);
        }
        if (current !== generation) return;
        image.src = cached.src;
        imageStatus.hidden = true;
        if (cached.changed) {
          imageNote.hidden = false;
          imageNote.textContent = ui('当前同机位画面的文件与调查原图不一致；原图读数仍需单独核对。', 'The current image from this viewpoint differs from the survey original. Check the original reading separately.');
        }
      } catch (error) {
        if (current !== generation) return;
        imageStatus.textContent = error.message || ui('照片暂时无法还原', 'Couldn’t restore the photo');
      }
      loaded += 1;
      status.textContent = ui('本批照片已处理 {0} / {1} 张；点照片可调整角度并反馈。', 'Processed {0} of {1} photos. Select a photo to adjust its angle and give feedback.', loaded, selected.length);
    }
  };
  await Promise.all(Array.from({ length: Math.min(3, selected.length) }, worker));
}

async function load() {
  if (!match) { progress.textContent = ui('照片批次链接无效。', 'Invalid photo batch link.'); return; }
  const current = ++generation;
  document.querySelector('#map-link').href = `http://127.0.0.1:5173/?survey=${match[1]}&from=${first}&count=${count}`;
  document.querySelector('#map-image').href = `/alamat/survey-photo-batch/${match[1]}-map.png`;
  void loadHouseholds(current);
  progress.textContent = ui('正在整理这批照片…', 'Preparing this photo batch…');
  document.querySelector('#refresh').disabled = true;
  try {
    const batch = await request('survey-photo-batch');
    if (current !== generation) return;
    const selected = batch.photos.slice(first - 1, first - 1 + count);
    const summary = summarizePhotos(batch.photos);
    const { readings, candidates, readFrames, reviewedFrames, confirmed, corrected } = summary;
    const clues = [...readings.keys()].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    const candidateText = [...candidates].map(([literal, photo]) => ui('{0}候选 {1}', '{0} candidate: {1}', photoReader(photo.candidateSource), literal)).join(ui('、', ', '));
    const street = streetDescription(batch);
    document.title = `${street} · ${selected.length ? ui('照片 {0}–{1}', 'Photos {0}–{1}', first, first + selected.length - 1) : ui('照片批次', 'Photo batch')} · alamat`;
    document.querySelector('#batch-label').textContent = [
      ui('{0} · 共 {1} 张，{2} 张机器读到号码{3}', '{0} · {1} photos, {2} with machine-read numbers{3}', street, batch.photos.length, readFrames, clues.length ? ui('（{0}）', ' ({0})', clues.join(ui('、', ', '))) : ''),
      ui('照片读出率 {0}', 'Photo read rate {0}', photoReadRate(summary)),
      summary.fresh.analyzedFrames !== summary.analyzedFrames && ui('扣除重复画面后 {0}', 'Excluding duplicate views: {0}', photoReadRate(summary.fresh)),
      candidateText, ui('已反馈 {0} 张（确认 {1}、纠正 {2}）', 'Feedback on {0} photos ({1} confirmed, {2} corrected)', reviewedFrames, confirmed.length, corrected.length),
      ui('本页 {0}', 'This page: {0}', selected.length ? `${first}–${first + selected.length - 1}` : ui('暂无照片', 'No photos yet')),
    ].filter(Boolean).join(' · ');
    const older = document.querySelector('#older');
    older.hidden = first === 1;
    older.href = `?from=${Math.max(1, first - count)}&count=${count}`;
    const newer = document.querySelector('#newer');
    newer.hidden = first + count > batch.photos.length;
    newer.href = `?from=${first + count}&count=${count}`;
    const cards = selected.map(cardFor);
    gallery.replaceChildren(...cards);
    if (!selected.length) { progress.textContent = ui('这批暂时没有照片，请稍后刷新。', 'This batch has no photos yet. Refresh later.'); return; }
    await loadImages(selected, cards, match[1], progress, current);
  } catch (error) {
    if (current === generation) progress.textContent = error.message || ui('这批照片暂时无法读取。', 'This photo batch could not be loaded.');
  } finally {
    if (current === generation) document.querySelector('#refresh').disabled = false;
  }
}

async function loadHouseholds(current) {
  const panel = document.querySelector('#households');
  try {
    const report = await request('survey-households');
    const { households, counts: c, blindCheck, streetBatches, streetCounts, reviewedPlates = [], unlocatedReadings = [] } = report;
    if (current !== generation) return;
    const registry = document.querySelector('#registry-plates');
    registry.replaceChildren();
    registry.hidden = !reviewedPlates.length;
    if (reviewedPlates.length) {
      registry.append(ui('数据库已复核 {0} 个门牌号码，具体户位待核对。 ', 'The database has {0} reviewed house numbers. Their exact locations still need checking. ', reviewedPlates.length));
      for (const plate of reviewedPlates) {
        const link = document.createElement('a');
        if (!plate.reviewHref) { registry.append(plate.plateText, ' '); continue; }
        link.href = plate.reviewHref;
        link.textContent = plate.plateText;
        link.target = '_blank';
        link.rel = 'noreferrer';
        registry.append(link, ' ');
      }
    }
    const unlocated = document.querySelector('#unlocated-readings');
    unlocated.hidden = unlocatedReadings.length === 0;
    unlocated.querySelector('ul').replaceChildren(...unlocatedReadings.map((reading) => {
      const item = document.createElement('li');
      const literal = reading.literal ?? reading.number;
      item.append(ui('读数 {0}', 'Reading {0}', literal));
      for (const [index, photo] of reading.photos.entries()) {
        const link = document.createElement('a');
        link.href = photo.href;
        link.textContent = evidencePhotoLabel(photo, index);
        link.setAttribute('aria-label', ui('{0} 号 · {1}与反馈', 'Number {0} · {1} and feedback', literal, link.textContent));
        link.target = '_blank';
        link.rel = 'noreferrer';
        item.append(link);
      }
      return item;
    }));
    const scopeMessage = householdScopeMessage(report);
    panel.querySelector('summary').textContent = scopeMessage || ui('逐户结果 · 已对上门牌 {0} · 推测 {1} · 待查 {2} · 冲突 {3} · 待分户 {4} 段', 'Household results · {0} verified · {1} inferred · {2} pending · {3} conflicts · {4} sections awaiting boundaries', c.verified, c.inferred, c.pending, c.conflict, c.gap);
    document.querySelector('#audit').hidden = Boolean(scopeMessage);
    panel.querySelector('#blind-check').textContent = blindCheck.map((m) => ui('遮 {0} 户 · {1}', '{0} homes hidden · {1}', m.hidden, m.eligible
      ? ui('可测 {0} 户，给出 {1} 个号码，号码与户位都正确 {2} 个', '{0} eligible, {1} numbers predicted, {2} correctly matched to their homes', m.eligible, m.predicted, m.correct)
      : ui('连续实读样本不足', 'Too few consecutive verified readings'))).join(ui('。', '. '));
    const archive = document.querySelector('#other-batches');
    archive.hidden = !streetCounts;
    archive.querySelector('p').textContent = streetCounts ? ui('整街已有号码 {0} / {1} 户 · 实读 {2} · 推测 {3} · 另有 {4} 段待分户。', 'Street total: {0} of {1} homes numbered · {2} read directly · {3} inferred · {4} sections awaiting boundaries.', streetCounts.verified+streetCounts.inferred, streetCounts.counted, streetCounts.verified, streetCounts.inferred, streetCounts.gap) : '';
    const others = streetBatches.filter((batch) => batch.jobId !== match[1]).sort((a,b) => a.point.lng-b.point.lng || a.point.lat-b.point.lat);
    archive.querySelector('ul').replaceChildren(...others.map((batch) => {
      const row = document.createElement('li');
      const link = document.createElement('a');
      link.href = `/alamat/survey-photo-batch/${batch.jobId}.html?from=1&count=16`;
      link.textContent = ui('{0} 户 · {1} 张照片', '{0} homes · {1} photos', batch.households, batch.photos);
      row.append(link, ` · ${batch.point.lat.toFixed(5)}, ${batch.point.lng.toFixed(5)}`);
      return row;
    }));
    const rowKey = (s) => [s.street,s.rowId,s.branch,s.side,s.section].join('/');
    const rows = [...new Set(households.map(rowKey))];
    panel.querySelector('ol').replaceChildren(...households.map((s) => {
      const line = document.createElement('li');
      line.textContent = [rows.length > 1 && ui('第 {0} 排', 'Row {0}', rows.indexOf(rowKey(s))+1), s.order && ui('第 {0} 户', 'Home {0}', s.order), householdProgress(s, report.scopeStatus).label].filter(Boolean).join(' · ');
      if (s.recordHref) line.append(recordLink(s.recordHref, ui('本户调查记录与照片', 'Survey record and photos')));
      if (s.status === 'inferred') line.append(ui('（两端之间共 {0} 户）', ' ({0} homes between the two ends)', s.between));
      if (s.suggestion) line.append(ui(' · 待核算式 {0}（两端照片读到 {1}，中间 {2} 户，户位归属待核）', ' · provisional estimate {0} (end readings {1}; {2} homes between them; assignments unverified)', s.suggestion.number, s.suggestion.anchors.map((a) => a.number).join(ui(' 和 ', ' and ')), s.suggestion.between));
      for (const a of s.anchors ?? s.suggestion?.anchors ?? [s]) {
        for (const p of a.photos) {
          const link = document.createElement('a');
          link.href = p.href; link.target = '_blank'; link.rel = 'noreferrer';
          link.textContent = ui('{0} 号证据照片', 'Evidence photo for No. {0}', a.number);
          line.append(link);
        }
      }
      return line;
    }));
  } catch {
    if (current === generation) panel.querySelector('summary').textContent = ui('逐户结果暂时无法读取，点「刷新照片」重试', 'Couldn’t load household results. Select “Refresh photos” to retry.');
  }
}

async function loadCombined(jobs) {
  document.querySelector('#single').hidden = true;
  document.querySelector('#combined').hidden = false;
  document.title = ui('多街选区实拍与反馈 · alamat', 'Multi-street survey photos and feedback · Alamat');
  const progress = document.querySelector('#combined-progress');
  if (jobs.some(id => !/^gs-[a-f0-9]{32}$/.test(id))) {
    progress.textContent = ui('选区链接无效。', 'Invalid survey area link.');
    return;
  }
  const groups = await Promise.all(jobs.map(async (jobId, index) => {
    const section = document.querySelector('#street-group').content.firstElementChild.cloneNode(true);
    section.querySelector('h2').textContent = ui('选区 {0}', 'Survey area {0}', index + 1);
    section.querySelector('.street-map').href = `http://127.0.0.1:5173/?survey=${jobId}&from=1&count=20`;
    section.querySelector('.street-photos').href = `/alamat/survey-photo-batch/${jobId}.html?from=1&count=20`;
    document.querySelector('#street-groups').append(section);
    try {
      const [batch, report] = await Promise.all([
        request('survey-photo-batch', { jobId }), request('survey-households', { jobId }).catch(() => null),
      ]);
      const stats = summarizePhotos(batch.photos);
      section.querySelector('h2').textContent = streetDescription(batch);
      section.querySelector('.street-metrics').textContent = [
        ui('照片读出率 {0}', 'Photo read rate {0}', photoReadRate(stats)),
        stats.fresh.analyzedFrames !== stats.analyzedFrames && ui('扣除重复画面后 {0}', 'Excluding duplicate views: {0}', photoReadRate(stats.fresh)),
        report ? householdScopeMessage(report) || ui('{0} 户中，实际确认 {1} 户，按户位推算 {2} 户', 'Of {0} homes, {1} have verified numbers and {2} have numbers inferred from their positions.', report.counts.counted, report.counts.verified, report.counts.inferred)
          : ui('户位结果暂时无法读取', 'Household results could not be loaded'),
      ].filter(Boolean).join(' · ');
      if (stats.readings.size) {
        const readings = section.querySelector('.street-readings');
        readings.hidden = false;
        readings.append(ui('读到号码的原图', 'Original photos with number readings'));
        for (const [literal, photo] of stats.readings) {
          const link = document.createElement('a');
          link.textContent = ui('{0} · 照片 {1}', '{0} · photo {1}', literal, photo.index);
          link.href = photo.href;
          readings.append(link);
          const feedback = document.createElement('a');
          feedback.href = feedbackPhoto(photo).href;
          feedback.textContent = ui('{0} 反馈', 'Feedback for {0}', literal);
          readings.append(feedback);
        }
      }
      const details = section.querySelector('details');
      details.hidden = !batch.photos.length;
      details.querySelector('summary').textContent = ui('展开 {0} 张照片与单张反馈链接', 'Show {0} photos and individual feedback links', batch.photos.length);
      details.addEventListener('toggle', () => {
        if (!details.open || details.querySelector('article')) return;
        const cards = batch.photos.map(cardFor);
        details.querySelector('.grid').replaceChildren(...cards);
        void loadImages(batch.photos, cards, jobId, details.querySelector('[role="status"]'), generation);
      });
      return { stats, report };
    } catch {
      section.querySelector('.street-metrics').textContent = ui('此选区暂时无法读取，可打开照片与反馈 URL 重试。', 'Couldn’t load this area. Open its photos and feedback link to retry.');
      return null;
    }
  }));
  if (groups.some(group => !group?.report || householdScopeMessage(group.report))) {
    progress.textContent = ui('部分选区数据暂缺，以下显示已取得的结果。', 'Some areas are unavailable. Showing the results retrieved so far.');
    return;
  }
  const slots = new Map();
  let readFrames = 0, analyzedFrames = 0;
  const fresh = { readFrames: 0, analyzedFrames: 0 };
  for (const { stats, report } of groups) {
    readFrames += stats.readFrames;
    analyzedFrames += stats.analyzedFrames;
    fresh.readFrames += stats.fresh.readFrames;
    fresh.analyzedFrames += stats.fresh.analyzedFrames;
    for (const slot of report.households) {
      if (slot.countBasis) slots.set(slot.slotId, slot.status);
    }
  }
  const statuses = [...slots.values()];
  progress.textContent = [
    ui('合计读出率 {0}', 'Overall read rate {0}', photoReadRate({ readFrames, analyzedFrames })),
    fresh.analyzedFrames !== analyzedFrames && ui('扣除重复画面后 {0}', 'Excluding duplicate views: {0}', photoReadRate(fresh)),
    ui('{0} 户中，实际确认 {1} 户，按户位推算 {2} 户', 'Of {0} homes, {1} have verified numbers and {2} have numbers inferred from their positions.', slots.size, statuses.filter(s => s === 'verified').length, statuses.filter(s => s === 'inferred').length),
  ].filter(Boolean).join(' · ');
}

document.querySelector('#refresh').addEventListener('click', () => { void load(); });
document.querySelector('#audit').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const message = document.querySelector('#audit-result');
  button.disabled = true;
  message.hidden = false;
  message.textContent = ui('正在核对独立机位的门牌和屋门…', 'Comparing house numbers and front doors from independent viewpoints…');
  try {
    const result = await request('survey-photo-batch-audit');
    if (result.status === 'ready') {
      message.textContent = result.checked
        ? ui('新核对 {0} 个视角。选区实读 {1} 户，推测 {2} 户。', 'Checked {0} new viewpoints. The area has {1} homes with verified readings and {2} with inferred numbers.', result.checked, result.counts.verified, result.counts.inferred)
        : ui('目前没有新的独立机位组合可核对。', 'No new independent viewpoints to compare.');
      await loadHouseholds(generation);
    } else {
      message.textContent = { paused: ui('调查已暂停。', 'Survey paused.'), busy: ui('正在调查或复核，请稍后再试。', 'A survey or review is running. Please try again later.'),
        unavailable: ui('取图或识别服务暂不可用。', 'Image retrieval or recognition is unavailable.') }[result.status] ?? ui('请稍后重试。', 'Please try again later.');
    }
  } catch {
    message.textContent = ui('这次复核未能完成，可重新尝试。', 'Review incomplete. Please try again.');
  } finally {
    button.disabled = false;
  }
});
function recordLink(href, label) {
  const link = document.createElement('a');
  link.href = href;
  link.textContent = label;
  return link;
}

async function loadHouseholdRecord(slotId) {
  document.querySelector('#single').hidden = true;
  document.querySelector('#household-record').hidden = false;
  const label = document.querySelector('#record-label');
  try {
    const saved = await request('survey-household-record', { slotId });
    if (saved.status !== 'available') {
      label.textContent = ui('数据库中没有这个户位的调查记录。', 'No survey record exists for this home.');
      return;
    }
    const slot = saved.household;
    const progress = householdProgress(slot);
    const title = `${streetDescription(saved)} · ${slot.order ? ui('第 {0} 户', 'Home {0}', slot.order) : ui('待分户范围', 'Area awaiting household boundaries')}`;
    document.title = title + ui(' · 逐户调查记录', ' · Household survey record');
    document.querySelector('#record-title').textContent = title;
    label.textContent = progress.label;
    document.querySelector('#record-description').textContent = progress.text;
    const notes = document.querySelector('#record-notes');
    const numbering = householdNumberingNote(slot);
    if (numbering) {
      const next = document.createElement('p');
      next.textContent = numbering;
      notes.append(next);
    }
    if (saved.archived) notes.append(ui('这是分户线调整前的存档。', 'This record predates the household boundary change.'));
    const pictures = new Map();
    function add(photo, description) {
      if (photo.href && !pictures.has(photo.href)) pictures.set(photo.href, { ...photo, id: photo.photoId, description });
    }
    for (const note of slot.captureNotes ?? []) {
      const entry = document.createElement('p');
      if (note.text !== progress.text) entry.append(note.text, document.createElement('br'));
      entry.append(recordLink('http://127.0.0.1:5173' + note.reportPath, ui('{0} · {1} · 取景对照', '{0} · {1} · compare views', note.date, note.label)));
      notes.append(entry);
      for (const photo of note.photos) add(photo, photo.label);
    }
    for (const photo of slot.photos ?? []) add(photo, ui('本户门牌依据', 'House-number evidence for this home'));
    for (const anchor of slot.anchors ?? slot.suggestion?.anchors ?? []) {
      for (const photo of anchor.photos) add(photo, ui('邻户 {0} 号 · 补号依据', 'Neighbour No. {0} · evidence for the inferred number', anchor.number));
    }
    for (const photo of slot.attempts ?? []) {
      const role = { wide: ui('入口广角', 'wide entrance view'), wide_retry: ui('换角度广角', 'Alternate wide view'), detail: ui('放大特写', 'close-up') }[photo.role] ?? ui('沿街取景', 'Street-level view');
      add(photo, [role, photo.readings?.length && ui('读数 {0}', 'Reading {0}', photo.readings.join(ui('、', ', ')))].filter(Boolean).join(' · '));
    }
    const selected = [...pictures.values()];
    if (!selected.length) return;
    const cards = selected.map(photo => {
      const card = template.content.firstElementChild.cloneNode(true);
      card.querySelector('h2').textContent = [photo.description, photo.index && ui('照片 {0}', 'Photo {0}', photo.index)].filter(Boolean).join(' · ');
      card.querySelector('.image-wrap').hidden = true;
      card.querySelector('.image-link').href = photo.href;
      card.querySelector('img').alt = photo.description;
      const feedback = card.querySelector('.photo-link');
      feedback.href = photo.feedbackHref || photo.href + '#photo-review';
      feedback.textContent = ui('填写反馈', 'Give feedback');
      feedback.before(recordLink(photo.href, ui('打开原照片', 'Open original photo')));
      card.querySelector('code').textContent = photo.href;
      return card;
    });
    document.querySelector('#record-photos').replaceChildren(...cards);
    const show = document.querySelector('#show-record-photos');
    show.hidden = false;
    show.addEventListener('click', () => {
      show.hidden = true;
      for (const card of cards) card.querySelector('.image-wrap').hidden = false;
      void loadImages(selected, cards, null, document.querySelector('#record-progress'), generation);
    }, { once: true });
  } catch {
    label.textContent = ui('本户调查记录暂时无法读取，请刷新重试。', 'Couldn’t load this household’s survey record. Refresh to retry.');
  }
}

if (record) {
  void loadHouseholdRecord(record[1]);
} else if (match && params.has('also')) {
  void loadCombined([...new Set([match[1], ...params.getAll('also')])]);
} else {
  void load();
}
import { localizeServiceMessage } from './survey-messages.js';
