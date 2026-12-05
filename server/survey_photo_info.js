export function streetDescription({ street, streetLabel }) {
  return street && streetLabel && streetLabel !== street ? `${streetLabel}（底图街名 ${street}）` : streetLabel || street || '';
}

export function householdScopeMessage(report) {
  if (report.scopeStatus === 'road_unavailable') return '当前道路目录里找不到这条街，户数暂时无法核对。仍可查看保存的选区和照片。';
  if (report.scopeStatus === 'cold_survey') {
    const count = report.counts.counted;
    return `冷启动调查只显示本地分户。${count ? `本地已划出 ${count} 户。` : '本地还没有已划出的户位。'}门牌归属结果未载入。`;
  }
  return '';
}

export function householdProgress(slot, scopeStatus) {
  const attempts = slot.attempts ?? [];
  const latest = slot.captureNotes?.[0];
  const anchors = slot.anchors ?? [];
  if (slot.status === 'gap') return { label: '待分户', text: '这段房排的分户线仍待核对。' };
  if (scopeStatus === 'cold_survey') return { label: '仅有分户记录', text: '本次冷启动调查只载入了户位轮廓。' };
  if (slot.status === 'verified') return { label: `门牌已确认 · ${slot.number}`, text: '下方实读照片已与这个户位核对。' };
  if (slot.status === 'inferred') {
    return { label: `按邻户推算 · ${slot.number}`, text: `同侧两端是 ${anchors[0]?.number} 和 ${anchors[1]?.number}，中间有 ${slot.between} 户。按户位顺序每户相差 2，推算本户为 ${slot.number}。` };
  }
  if (slot.status === 'conflict') return { label: '门牌归属有冲突', text: '已有记录的号码或归属不一致，这户的号码仍待核对。' };
  if (slot.suggestion) return { label: `待核算式 · ${slot.suggestion.number}`, text: '两端的读数还需对上户位，算式已保留。' };
  if (latest) return { label: latest.label, text: latest.text };
  const readings = [...new Set(attempts.filter(p => p.visibility === 'unassigned').flatMap(p => p.readings ?? []))];
  const wide = attempts.some(p => ['wide', 'wide_retry'].includes(p.role));
  const detail = attempts.some(p => p.role === 'detail');
  const door = attempts.some(p => p.doorVisible);
  const framing = [wide && '入口广角', detail && '放大特写'].filter(Boolean).join('和');
  const shots = attempts.length ? `已存 ${attempts.length} 张取景记录${framing ? `，包括${framing}` : ''}。` : '';
  if (readings.length) return { label: readings.length === 1 ? `拍到 ${readings[0]}，归属待核` : '拍到多个号码，归属待核',
    text: `${shots}照片中的读数为 ${readings.join('、')}，目前还无法确认属于这户。` };
  if (slot.visibility === 'streetview_missing') return { label: '街景未拍到入口', text: `${shots}已记录入口在街景中不可见。` };
  if (slot.visibility === 'service_failed') return { label: '识别服务未完成', text: `${shots}这次识别服务未能返回结果。` };
  if (slot.visibility === 'no_coverage') return { label: '查过，缺可用街景', text: '调查时没有找到这个户位的可用街景。' };
  if (detail) return { label: door ? '已拍到屋门，放大未读号' : '已拍近景，门牌未读出',
    text: `${shots}近景中没有可归户的门牌读数。` };
  if (door) return { label: '已拍到屋门，门牌未读出', text: `${shots}画面拍到了屋门，未取得清晰的门牌读数。` };
  if (attempts.length) return { label: slot.visibility === 'unreadable' ? '已拍照，门牌看不清' : '已取景，入口待辨认',
    text: `${shots}现有照片尚不足以辨认本户门牌。` };
  return { label: '尚无逐户取景记录', text: '数据库里还没有能对应到这个户位的取景记录。' };
}

export function householdNumberingNote(slot) {
  if (slot.status !== 'pending' || slot.suggestion) return '';
  if (slot.reason === 'sequence_mismatch') return '同侧两端的号码与中间实际户数对不上，这段暂缓补号。';
  const surveyed = slot.captureNotes?.length || slot.attempts?.length || ['streetview_missing', 'no_coverage'].includes(slot.visibility);
  if (surveyed && slot.reason === 'needs_anchors') return '这户已调查。等同侧两端门牌都能对应到具体户位，系统会按中间户数补号。';
  return '';
}

export function photoPage(params) {
  const first = Math.max(1, Number.parseInt(params.get('from'), 10) || 1);
  const count = Math.max(1, Math.min(20, Number.parseInt(params.get('count'), 10) || 16));
  return { first, count };
}

export function photoReader(source) {
  return { ocr: '本地 OCR', openai: 'OpenAI 视觉' }[source] ?? '照片';
}

export function evidencePhotoLabel(photo, index) {
  return { wide: '入口广角', wide_retry: '入口广角', detail: '门牌特写' }[photo.viewRole] ?? `原图 ${index + 1}`;
}

export function photoReadingText(photo) {
  const readings = photo.readings ?? [];
  const unlocated = photo.unlocatedReadings ?? [];
  const candidates = (photo.candidateReadings ?? []).filter(n => !unlocated.includes(n));
  const descriptions = [];
  if (readings.length) descriptions.push(`${photoReader(photo.readingSource)}读到 ${readings.join('、')}`);
  if (unlocated.length) descriptions.push(`${photoReader(photo.readingSource)}读到 ${unlocated.join('、')}，户位待定位`);
  if (candidates.length) descriptions.push(`${photoReader(photo.candidateSource)}候选 ${candidates.join('、')}`);
  if (photo.visionStatus === 'failed') descriptions.push('OpenAI 暂未能判断入口');
  return descriptions.join(' · ') || (photo.viewRole === 'step' ? '新机位尚未识别门牌' : '原图未读到门牌');
}

export function photoFeedbackText(photo) {
  if (photo.reviewFeedbackPhoto && (!photo.feedback || photo.feedback.action === 'pending')) {
    return `同角度复核图 · ${photoFeedbackText(photo.reviewFeedbackPhoto)}`;
  }
  const { action, literal, registry } = photo.feedback ?? {};
  if (action === 'correct') {
    const location = photo.registeredAddressId ? '地图门牌已保存' : registry?.status === 'address_already_registered'
      ? '同号已有独立记录，本张照片的户位待定位' : '户位待定位';
    return `人工确认 ${literal ?? ''} · ${location}`;
  }
  if (action === 'missed') return `人工纠正为 ${literal ?? ''}`;
  return {
    unreadable: '已标为看不到门牌', other: '已记录取景问题', streetview_missing: '街景没拍到入口 · 仅可推测',
    angle: '已推荐取景角度',
  }[action] ?? '待复核';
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
  if (!analyzedFrames) return '暂无已识别照片';
  const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
  return `${readFrames}/${analyzedFrames}（${percent.format(readFrames / analyzedFrames)}）`;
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
