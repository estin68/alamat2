import { evidencePhotoLabel, feedbackPhoto, householdNumberingNote, householdProgress, householdScopeMessage, photoFeedbackText, photoPage, photoReader, photoReadingText, photoReadRate, streetDescription, summarizePhotos } from './survey-photo-info.js';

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
  if (!response.ok) throw new Error(typeof result.error === 'string' ? result.error
    : result.error?.message || '照片暂时无法读取。');
  return result;
}

function cardFor(photo) {
  const card = template.content.firstElementChild.cloneNode(true);
  const role = photo.viewRole === 'wide' && photo.doorVisible === false ? ' · 广角尝试（未定位屋内门）'
    : photo.viewRole === 'wide_retry' && photo.doorVisible === false ? ' · 换角度广角（未定位屋内门）'
    : photo.viewRole === 'wide' ? ' · 房屋入口广角'
    : photo.viewRole === 'wide_retry' ? ' · 换角度入口广角'
    : photo.viewRole === 'detail' ? ' · 未读号后近景'
      : photo.viewRole === 'retake' ? (photo.readingSource === 'ocr' ? ' · 重拍 · 本地 OCR' : ' · 重拍')
        : photo.viewRole === 'step' ? ' · 沿街移动 · 待识别' : '';
  card.querySelector('h2').textContent = `照片 ${photo.index}${role}`;
  card.querySelector('.read').textContent = photoReadingText(photo);
  card.querySelector('.camera').textContent = `朝向 ${photo.heading}° · 俯仰 ${photo.pitch}° · 视角 ${photo.fov}°`;
  if (['wide', 'wide_retry'].includes(photo.viewRole) && photo.doorVisible === false) {
    const note = card.querySelector('.door-note');
    note.hidden = false;
    note.textContent = '这张广角尚未定位到屋内的门；需要换角度核对。';
  }
  if (photo.evidenceStatus === 'inferred_only') {
    const note = card.querySelector('.door-note');
    note.hidden = false;
    note.textContent = '你已标记：Google Street View 没拍到入口；这户只能保留为推测，不能当作街景实读。';
  }
  const feedback = card.querySelector('.feedback');
  feedback.textContent = photoFeedbackText(photo);
  feedback.dataset.reviewed = String(photo.feedback.action !== 'pending' || Boolean(photo.reviewFeedbackPhoto));
  card.querySelector('.image-link').href = photo.href;
  const review = card.querySelector('.photo-link');
  const target = feedbackPhoto(photo);
  review.href = target.href;
  if (target !== photo) review.textContent = '打开同角度复核图与反馈';
  card.querySelector('code').textContent = review.href;
  card.querySelector('img').alt = `照片 ${photo.index} 的街景取景`;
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
            throw new Error('照片暂时无法还原');
          }
          cached = { src: result.image, changed: result.status === 'view_changed' };
          imageCache.set(key, cached);
        }
        if (current !== generation) return;
        image.src = cached.src;
        imageStatus.hidden = true;
        if (cached.changed) {
          imageNote.hidden = false;
          imageNote.textContent = '当前同机位画面的文件与调查原图不一致；原图读数仍需单独核对。';
        }
      } catch (error) {
        if (current !== generation) return;
        imageStatus.textContent = error.message || '照片暂时无法还原';
      }
      loaded += 1;
      status.textContent = `本批照片已处理 ${loaded} / ${selected.length} 张；点照片可调整角度并反馈。`;
    }
  };
  await Promise.all(Array.from({ length: Math.min(3, selected.length) }, worker));
}

async function load() {
  if (!match) { progress.textContent = '照片批次链接无效。'; return; }
  const current = ++generation;
  document.querySelector('#map-link').href = `http://127.0.0.1:5173/?survey=${match[1]}&from=${first}&count=${count}`;
  document.querySelector('#map-image').href = `/alamat/survey-photo-batch/${match[1]}-map.png`;
  void loadHouseholds(current);
  progress.textContent = '正在整理这批照片…';
  document.querySelector('#refresh').disabled = true;
  try {
    const batch = await request('survey-photo-batch');
    if (current !== generation) return;
    const selected = batch.photos.slice(first - 1, first - 1 + count);
    const summary = summarizePhotos(batch.photos);
    const { readings, candidates, readFrames, reviewedFrames, confirmed, corrected } = summary;
    const clues = [...readings.keys()].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    const candidateText = [...candidates].map(([literal, photo]) => `${photoReader(photo.candidateSource)}候选 ${literal}`).join('、');
    const street = streetDescription(batch);
    document.title = `${street} · ${selected.length ? `照片 ${first}–${first + selected.length - 1}` : '照片批次'} · alamat`;
    document.querySelector('#batch-label').textContent = [
      `${street} · 共 ${batch.photos.length} 张，${readFrames} 张机器读到号码${clues.length ? `（${clues.join('、')}）` : ''}`,
      `照片读出率 ${photoReadRate(summary)}`,
      summary.fresh.analyzedFrames !== summary.analyzedFrames && `扣除重复画面后 ${photoReadRate(summary.fresh)}`,
      candidateText, `已反馈 ${reviewedFrames} 张（确认 ${confirmed.length}、纠正 ${corrected.length}）`,
      `本页 ${selected.length ? `${first}–${first + selected.length - 1}` : '暂无照片'}`,
    ].filter(Boolean).join(' · ');
    const older = document.querySelector('#older');
    older.hidden = first === 1;
    older.href = `?from=${Math.max(1, first - count)}&count=${count}`;
    const newer = document.querySelector('#newer');
    newer.hidden = first + count > batch.photos.length;
    newer.href = `?from=${first + count}&count=${count}`;
    const cards = selected.map(cardFor);
    gallery.replaceChildren(...cards);
    if (!selected.length) { progress.textContent = '这批暂时没有照片，请稍后刷新。'; return; }
    await loadImages(selected, cards, match[1], progress, current);
  } catch (error) {
    if (current === generation) progress.textContent = error.message || '这批照片暂时无法读取。';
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
      registry.append(`数据库已复核 ${reviewedPlates.length} 个门牌号码，具体户位待核对。 `);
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
      item.append(`读数 ${literal}`);
      for (const [index, photo] of reading.photos.entries()) {
        const link = document.createElement('a');
        link.href = photo.href;
        link.textContent = evidencePhotoLabel(photo, index);
        link.setAttribute('aria-label', `${literal} 号 · ${link.textContent}与反馈`);
        link.target = '_blank';
        link.rel = 'noreferrer';
        item.append(link);
      }
      return item;
    }));
    const scopeMessage = householdScopeMessage(report);
    panel.querySelector('summary').textContent = scopeMessage || `逐户结果 · 已对上门牌 ${c.verified} · 推测 ${c.inferred} · 待查 ${c.pending} · 冲突 ${c.conflict} · 待分户 ${c.gap} 段`;
    document.querySelector('#audit').hidden = Boolean(scopeMessage);
    panel.querySelector('#blind-check').textContent = blindCheck.map((m) => `遮 ${m.hidden} 户 · ${m.eligible
      ? `可测 ${m.eligible} 户，给出 ${m.predicted} 个号码，号码与户位都正确 ${m.correct} 个`
      : '连续实读样本不足'}`).join('。');
    const archive = document.querySelector('#other-batches');
    archive.hidden = !streetCounts;
    archive.querySelector('p').textContent = streetCounts ? `整街已有号码 ${streetCounts.verified+streetCounts.inferred} / ${streetCounts.counted} 户 · 实读 ${streetCounts.verified} · 推测 ${streetCounts.inferred} · 另有 ${streetCounts.gap} 段待分户。` : '';
    const others = streetBatches.filter((batch) => batch.jobId !== match[1]).sort((a,b) => a.point.lng-b.point.lng || a.point.lat-b.point.lat);
    archive.querySelector('ul').replaceChildren(...others.map((batch) => {
      const row = document.createElement('li');
      const link = document.createElement('a');
      link.href = `/alamat/survey-photo-batch/${batch.jobId}.html?from=1&count=16`;
      link.textContent = `${batch.households} 户 · ${batch.photos} 张照片`;
      row.append(link, ` · ${batch.point.lat.toFixed(5)}, ${batch.point.lng.toFixed(5)}`);
      return row;
    }));
    const rowKey = (s) => [s.street,s.rowId,s.branch,s.side,s.section].join('/');
    const rows = [...new Set(households.map(rowKey))];
    panel.querySelector('ol').replaceChildren(...households.map((s) => {
      const line = document.createElement('li');
      line.textContent = [rows.length > 1 && `第 ${rows.indexOf(rowKey(s))+1} 排`, s.order && `第 ${s.order} 户`, householdProgress(s, report.scopeStatus).label].filter(Boolean).join(' · ');
      if (s.recordHref) line.append(recordLink(s.recordHref, '本户调查记录与照片'));
      if (s.status === 'inferred') line.append(`（两端之间共 ${s.between} 户）`);
      if (s.suggestion) line.append(` · 待核算式 ${s.suggestion.number}（两端照片读到 ${s.suggestion.anchors.map((a) => a.number).join(' 和 ')}，中间 ${s.suggestion.between} 户，户位归属待核）`);
      for (const a of s.anchors ?? s.suggestion?.anchors ?? [s]) {
        for (const p of a.photos) {
          const link = document.createElement('a');
          link.href = p.href; link.target = '_blank'; link.rel = 'noreferrer';
          link.textContent = `${a.number} 号证据照片`;
          line.append(link);
        }
      }
      return line;
    }));
  } catch {
    if (current === generation) panel.querySelector('summary').textContent = '逐户结果暂时无法读取，点「刷新照片」重试';
  }
}

async function loadCombined(jobs) {
  document.querySelector('#single').hidden = true;
  document.querySelector('#combined').hidden = false;
  document.title = '多街选区实拍与反馈 · alamat';
  const progress = document.querySelector('#combined-progress');
  if (jobs.some(id => !/^gs-[a-f0-9]{32}$/.test(id))) {
    progress.textContent = '选区链接无效。';
    return;
  }
  const groups = await Promise.all(jobs.map(async (jobId, index) => {
    const section = document.querySelector('#street-group').content.firstElementChild.cloneNode(true);
    section.querySelector('h2').textContent = `选区 ${index + 1}`;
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
        `照片读出率 ${photoReadRate(stats)}`,
        stats.fresh.analyzedFrames !== stats.analyzedFrames && `扣除重复画面后 ${photoReadRate(stats.fresh)}`,
        report ? householdScopeMessage(report) || `${report.counts.counted} 户中，实际确认 ${report.counts.verified} 户，按户位推算 ${report.counts.inferred} 户`
          : '户位结果暂时无法读取',
      ].filter(Boolean).join(' · ');
      if (stats.readings.size) {
        const readings = section.querySelector('.street-readings');
        readings.hidden = false;
        readings.append('读到号码的原图');
        for (const [literal, photo] of stats.readings) {
          const link = document.createElement('a');
          link.textContent = `${literal} · 照片 ${photo.index}`;
          link.href = photo.href;
          readings.append(link);
          const feedback = document.createElement('a');
          feedback.href = feedbackPhoto(photo).href;
          feedback.textContent = `${literal} 反馈`;
          readings.append(feedback);
        }
      }
      const details = section.querySelector('details');
      details.hidden = !batch.photos.length;
      details.querySelector('summary').textContent = `展开 ${batch.photos.length} 张照片与单张反馈链接`;
      details.addEventListener('toggle', () => {
        if (!details.open || details.querySelector('article')) return;
        const cards = batch.photos.map(cardFor);
        details.querySelector('.grid').replaceChildren(...cards);
        void loadImages(batch.photos, cards, jobId, details.querySelector('[role="status"]'), generation);
      });
      return { stats, report };
    } catch {
      section.querySelector('.street-metrics').textContent = '此选区暂时无法读取，可打开照片与反馈 URL 重试。';
      return null;
    }
  }));
  if (groups.some(group => !group?.report || householdScopeMessage(group.report))) {
    progress.textContent = '部分选区数据暂缺，以下显示已取得的结果。';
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
    `合计读出率 ${photoReadRate({ readFrames, analyzedFrames })}`,
    fresh.analyzedFrames !== analyzedFrames && `扣除重复画面后 ${photoReadRate(fresh)}`,
    `${slots.size} 户中，实际确认 ${statuses.filter(s => s === 'verified').length} 户，按户位推算 ${statuses.filter(s => s === 'inferred').length} 户`,
  ].filter(Boolean).join(' · ');
}

document.querySelector('#refresh').addEventListener('click', () => { void load(); });
document.querySelector('#audit').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const message = document.querySelector('#audit-result');
  button.disabled = true;
  message.hidden = false;
  message.textContent = '正在核对独立机位的门牌和屋门…';
  try {
    const result = await request('survey-photo-batch-audit');
    if (result.status === 'ready') {
      message.textContent = result.checked
        ? `新核对 ${result.checked} 个视角。选区实读 ${result.counts.verified} 户，推测 ${result.counts.inferred} 户。`
        : '目前没有新的独立机位组合可核对。';
      await loadHouseholds(generation);
    } else {
      message.textContent = { paused: '调查已暂停。', busy: '正在调查或复核，请稍后再试。',
        unavailable: '取图或识别服务暂不可用。' }[result.status] ?? '请稍后重试。';
    }
  } catch {
    message.textContent = '这次复核未能完成，可重新尝试。';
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
      label.textContent = '数据库中没有这个户位的调查记录。';
      return;
    }
    const slot = saved.household;
    const progress = householdProgress(slot);
    const title = `${streetDescription(saved)} · ${slot.order ? `第 ${slot.order} 户` : '待分户范围'}`;
    document.title = title + ' · 逐户调查记录';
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
    if (saved.archived) notes.append('这是分户线调整前的存档。');
    const pictures = new Map();
    function add(photo, description) {
      if (photo.href && !pictures.has(photo.href)) pictures.set(photo.href, { ...photo, id: photo.photoId, description });
    }
    for (const note of slot.captureNotes ?? []) {
      const entry = document.createElement('p');
      if (note.text !== progress.text) entry.append(note.text, document.createElement('br'));
      entry.append(recordLink('http://127.0.0.1:5173' + note.reportPath, `${note.date} · ${note.label} · 取景对照`));
      notes.append(entry);
      for (const photo of note.photos) add(photo, photo.label);
    }
    for (const photo of slot.photos ?? []) add(photo, '本户门牌依据');
    for (const anchor of slot.anchors ?? slot.suggestion?.anchors ?? []) {
      for (const photo of anchor.photos) add(photo, `邻户 ${anchor.number} 号 · 补号依据`);
    }
    for (const photo of slot.attempts ?? []) {
      const role = { wide: '入口广角', wide_retry: '换角度广角', detail: '放大特写' }[photo.role] ?? '沿街取景';
      add(photo, [role, photo.readings?.length && `读数 ${photo.readings.join('、')}`].filter(Boolean).join(' · '));
    }
    const selected = [...pictures.values()];
    if (!selected.length) return;
    const cards = selected.map(photo => {
      const card = template.content.firstElementChild.cloneNode(true);
      card.querySelector('h2').textContent = [photo.description, photo.index && `照片 ${photo.index}`].filter(Boolean).join(' · ');
      card.querySelector('.image-wrap').hidden = true;
      card.querySelector('.image-link').href = photo.href;
      card.querySelector('img').alt = photo.description;
      const feedback = card.querySelector('.photo-link');
      feedback.href = photo.feedbackHref || photo.href + '#photo-review';
      feedback.textContent = '填写反馈';
      feedback.before(recordLink(photo.href, '打开原照片'));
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
    label.textContent = '本户调查记录暂时无法读取，请刷新重试。';
  }
}

if (record) {
  void loadHouseholdRecord(record[1]);
} else if (match && params.has('also')) {
  void loadCombined([...new Set([match[1], ...params.getAll('also')])]);
} else {
  void load();
}
