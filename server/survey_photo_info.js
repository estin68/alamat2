import { getLanguage, ui as chooseText } from './app-language.js';

export function ui(chinese, english, ...values) {
  const message = chooseText(chinese, english);
  return message.replace(/\{(\d+)\}/g, (_, index) => values[index]);
}

export function streetDescription({ street, streetLabel }) {
  return street && streetLabel && streetLabel !== street ? ui('{0}（底图街名 {1}）', '{0} (basemap street: {1})', streetLabel, street) : streetLabel || street || '';
}

export function householdScopeMessage(report) {
  if (report.scopeStatus === 'road_unavailable') return ui('当前道路目录里找不到这条街，户数暂时无法核对。仍可查看保存的选区和照片。', 'This street is missing from the road directory, so the household count is unavailable. You can still view the saved area and photos.');
  if (report.scopeStatus === 'cold_survey') {
    const count = report.counts.counted;
    return ui('冷启动调查只显示本地分户。{0}门牌归属结果未载入。', 'This survey started with local outlines only. {0} House-number assignments are unavailable.', count ? ui('本地已划出 {0} 户。', 'The local survey outlines {0} homes.', count) : ui('本地还没有已划出的户位。', 'No household outlines have been saved locally.'));
  }
  return '';
}

export function householdProgress(slot, scopeStatus) {
  const attempts = slot.attempts ?? [];
  const latest = slot.captureNotes?.[0];
  const anchors = slot.anchors ?? [];
  if (slot.status === 'gap') return { label: ui('待分户', 'Boundaries pending'), text: ui('这段房排的分户线仍待核对。', 'The household boundaries in this row still need review.') };
  if (scopeStatus === 'cold_survey') return { label: ui('仅有分户记录', 'Outline only'), text: ui('本次冷启动调查只载入了户位轮廓。', 'Only household outlines were loaded for this survey.') };
  if (slot.status === 'verified') return { label: ui('门牌已确认 · {0}', 'House number confirmed · {0}', slot.number), text: ui('下方实读照片已与这个户位核对。', 'The photos below show the number verified for this home.') };
  if (slot.status === 'inferred') {
    return { label: ui('按邻户推算 · {0}', 'Inferred from neighbours · {0}', slot.number), text: ui('同侧两端是 {0} 和 {1}，中间有 {2} 户。按户位顺序每户相差 2，推算本户为 {3}。', 'The verified numbers on this side are {0} and {1}, with {2} homes between them. Counting by twos gives {3} for this home.', anchors[0]?.number, anchors[1]?.number, slot.between, slot.number) };
  }
  if (slot.status === 'conflict') return { label: ui('门牌归属有冲突', 'Conflicting house-number records'), text: ui('已有记录的号码或归属不一致，这户的号码仍待核对。', 'The recorded numbers or their assigned homes disagree. This number needs review.') };
  if (slot.suggestion) return { label: ui('待核算式 · {0}', 'Provisional estimate · {0}', slot.suggestion.number), text: ui('两端的读数还需对上户位，算式已保留。', 'The calculation is saved. Both end readings still need to be matched to their homes.') };
  if (latest) return { label: latest.label, text: latest.text };
  const readings = [...new Set(attempts.filter(p => p.visibility === 'unassigned').flatMap(p => p.readings ?? []))];
  const wide = attempts.some(p => ['wide', 'wide_retry'].includes(p.role));
  const detail = attempts.some(p => p.role === 'detail');
  const door = attempts.some(p => p.doorVisible);
  const framing = [wide && ui('入口广角', 'wide entrance view'), detail && ui('放大特写', 'close-up')].filter(Boolean).join(ui('和', ' and '));
  const shots = attempts.length ? ui('已存 {0} 张取景记录{1}。', 'Saved {0} views{1}. ', attempts.length, framing ? ui('，包括{0}', ', including {0}', framing) : '') : '';
  if (readings.length) return { label: readings.length === 1 ? ui('拍到 {0}，归属待核', 'Photographed {0} · home unverified', readings[0]) : ui('拍到多个号码，归属待核', 'Multiple numbers photographed · homes unverified'),
    text: ui('{0}照片中的读数为 {1}，目前还无法确认属于这户。', '{0}The photos show {1}. Their link to this home is unverified.', shots, readings.join(ui('、', ', '))) };
  if (slot.visibility === 'streetview_missing') return { label: ui('街景未拍到入口', 'Entrance missing from Street View'), text: ui('{0}已记录入口在街景中不可见。', '{0}The entrance was recorded as outside Street View coverage.', shots) };
  if (slot.visibility === 'service_failed') return { label: ui('识别服务未完成', 'Recognition incomplete'), text: ui('{0}这次识别服务未能返回结果。', '{0}The recognition service did not return a result.', shots) };
  if (slot.visibility === 'no_coverage') return { label: ui('查过，缺可用街景', 'Checked · no Street View coverage'), text: ui('调查时没有找到这个户位的可用街景。', 'The survey found no usable Street View imagery for this home.') };
  if (detail) return { label: door ? ui('已拍到屋门，放大未读号', 'Door photographed · number unreadable in close-up') : ui('已拍近景，门牌未读出', 'Close-up photographed · number unreadable'),
    text: ui('{0}近景中没有可归户的门牌读数。', '{0}No house number could be matched to this home in the close-up.', shots) };
  if (door) return { label: ui('已拍到屋门，门牌未读出', 'Door photographed · number unreadable'), text: ui('{0}画面拍到了屋门，未取得清晰的门牌读数。', '{0}The door is visible, but the house number is unclear.', shots) };
  if (attempts.length) return { label: slot.visibility === 'unreadable' ? ui('已拍照，门牌看不清', 'Photographed · number illegible') : ui('已取景，入口待辨认', 'Photographed · entrance unidentified'),
    text: ui('{0}现有照片尚不足以辨认本户门牌。', '{0}The available photos do not establish this home’s number.', shots) };
  return { label: ui('尚无逐户取景记录', 'No household photos on record'), text: ui('数据库里还没有能对应到这个户位的取景记录。', 'The database has no views linked to this home.') };
}

export function householdNumberingNote(slot) {
  if (slot.status !== 'pending' || slot.suggestion) return '';
  if (slot.reason === 'sequence_mismatch') return ui('同侧两端的号码与中间实际户数对不上，这段暂缓补号。', 'The two verified numbers do not fit the number of homes between them. Numbering is pending.');
  const surveyed = slot.captureNotes?.length || slot.attempts?.length || ['streetview_missing', 'no_coverage'].includes(slot.visibility);
  if (surveyed && slot.reason === 'needs_anchors') return ui('这户已调查。等同侧两端门牌都能对应到具体户位，系统会按中间户数补号。', 'This home has been surveyed. Its number can be estimated once both end readings are matched to homes on the same side.');
  return '';
}

export function photoPage(params) {
  const first = Math.max(1, Number.parseInt(params.get('from'), 10) || 1);
  const count = Math.max(1, Math.min(20, Number.parseInt(params.get('count'), 10) || 16));
  return { first, count };
}

export function photoReader(source) {
  return { ocr: ui('本地 OCR', 'Local OCR'), openai: ui('OpenAI 视觉', 'OpenAI vision') }[source] ?? ui('照片', 'Photo');
}

export function evidencePhotoLabel(photo, index) {
  return { wide: ui('入口广角', 'wide entrance view'), wide_retry: ui('入口广角', 'wide entrance view'), detail: ui('门牌特写', 'House-number close-up') }[photo.viewRole] ?? ui('原图 {0}', 'Original photo {0}', index + 1);
}

export function photoReadingText(photo) {
  const readings = photo.readings ?? [];
  const unlocated = photo.unlocatedReadings ?? [];
  const candidates = (photo.candidateReadings ?? []).filter(n => !unlocated.includes(n));
  const descriptions = [];
  if (readings.length) descriptions.push(ui('{0}读到 {1}', '{0} read {1}', photoReader(photo.readingSource), readings.join(ui('、', ', '))));
  if (unlocated.length) descriptions.push(ui('{0}读到 {1}，户位待定位', '{0} read {1} · home not yet located', photoReader(photo.readingSource), unlocated.join(ui('、', ', '))));
  if (candidates.length) descriptions.push(ui('{0}候选 {1}', '{0} candidate: {1}', photoReader(photo.candidateSource), candidates.join(ui('、', ', '))));
  if (photo.visionStatus === 'failed') descriptions.push(ui('OpenAI 暂未能判断入口', 'OpenAI could not identify the entrance'));
  return descriptions.join(' · ') || (photo.viewRole === 'step' ? ui('新机位尚未识别门牌', 'New viewpoint · number not yet read') : ui('原图未读到门牌', 'No number read from the original photo'));
}

export function photoFeedbackText(photo) {
  if (photo.reviewFeedbackPhoto && (!photo.feedback || photo.feedback.action === 'pending')) {
    return ui('同角度复核图 · {0}', 'Review photo from the same angle · {0}', photoFeedbackText(photo.reviewFeedbackPhoto));
  }
  const { action, literal, registry } = photo.feedback ?? {};
  if (action === 'correct') {
    const location = photo.registeredAddressId ? ui('地图门牌已保存', 'House number saved to the map') : registry?.status === 'address_already_registered'
      ? ui('同号已有独立记录，本张照片的户位待定位', 'A separate record already has this number. The home in this photo is still unlocated.') : ui('户位待定位', 'Home not yet located');
    return ui('人工确认 {0} · {1}', 'Reviewer confirmed {0} · {1}', literal ?? '', location);
  }
  if (action === 'missed') return ui('人工纠正为 {0}', 'Reviewer corrected the number to {0}', literal ?? '');
  return {
    unreadable: ui('已标为看不到门牌', 'Marked as having no visible number'), other: ui('已记录取景问题', 'Framing issue recorded'), streetview_missing: ui('街景没拍到入口 · 仅可推测', 'Entrance missing from Street View · inference only'),
    angle: ui('已推荐取景角度', 'Recommended angle saved'),
  }[action] ?? ui('待复核', 'Awaiting review');
}

export function summarizePhotos(photos) {
  const readings = new Map();
  const candidates = new Map();
  const confirmed = [];
  const corrected = [];
  let readFrames = 0;
  let analyzedFrames = 0;
  const fresh = { readFrames: 0, analyzedFrames: 0 };
  let reviewedFrames = 0;
  for (const photo of photos) {
    const unlocated = photo.unlocatedReadings ?? [];
    const observed = [...(photo.readings ?? []), ...unlocated];
    if (photo.viewRole !== 'step') {
      analyzedFrames++;
      if (observed.length) readFrames++;
      if (!photo.repeatedImage) {
        fresh.analyzedFrames++;
        if (observed.length) fresh.readFrames++;
      }
    }
    for (const literal of observed) {
      if (!readings.has(literal)) readings.set(literal, photo);
    }
    for (const literal of photo.candidateReadings ?? []) {
      if (!unlocated.includes(literal) && !candidates.has(literal)) candidates.set(literal, photo);
    }
    const reviewed = photo.feedback?.action && photo.feedback.action !== 'pending' ? photo : photo.reviewFeedbackPhoto ?? photo;
    const action = reviewed.feedback?.action;
    if (action && action !== 'pending') reviewedFrames++;
    if (action === 'correct') confirmed.push(reviewed);
    if (action === 'missed') corrected.push(reviewed);
  }
  return { readings, candidates, confirmed, corrected, readFrames, analyzedFrames, fresh, reviewedFrames };
}

export function photoReadRate({ readFrames, analyzedFrames }) {
  if (!analyzedFrames) return ui('暂无已识别照片', 'No analysed photos yet');
  const percent = new Intl.NumberFormat(getLanguage(), { style: 'percent', maximumFractionDigits: 2 });
  return ui('{0}/{1}（{2}）', '{0}/{1} ({2})', readFrames, analyzedFrames, percent.format(readFrames / analyzedFrames));
}

export function confirmableLiteral(photo) {
  const numbers = photo?.readings?.length ? photo.readings : photo?.candidateReadings;
  return numbers?.length === 1 ? numbers[0] : null;
}

export function feedbackPhoto(photo) {
  if (photo.reviewFeedbackPhoto) return photo.reviewFeedbackPhoto;
  const copy = photo.reviewPhoto;
  return copy && (confirmableLiteral(copy) || !confirmableLiteral(photo)) ? copy : photo;
}
