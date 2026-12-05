import { ui } from './appLanguage.js';
import { houseOutcome } from './surveyHouseOutcomes.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';

const CAMERA_COPY = {
  metadata: house => ui(`正在为${house}找街景机位`, `Finding a Street View viewpoint for ${house}`),
  camera_preview: house => ui(`正在查看${house}的门面`, `Viewing the frontage of ${house}`),
  camera_vision: house => ui(`正在为${house}找合适的拍摄角度`, `Finding a camera angle for ${house}`),
  exterior: house => ui(`正在为${house}调整正面角度`, `Adjusting the front view of ${house}`),
  capture: house => ui(`正在拍摄${house}的街景`, `Capturing Street View imagery for ${house}`),
  geometry: house => ui(`正在定位${house}的入口`, `Locating the entrance to ${house}`),
  inspect: house => ui(`正在检查${house}的照片`, `Inspecting the photos of ${house}`),
  repair: house => ui(`正在为${house}调整镜头`, `Adjusting the camera for ${house}`),
  camera_repair: house => ui(`正在为${house}调整镜头`, `Adjusting the camera for ${house}`),
  plate_agent: house => ui(`正在找${house}的门牌`, `Looking for the number on ${house}`),
  plate: house => ui(`正在读${house}的门牌`, `Reading the number on ${house}`),
  frontage_sign: house => ui(`正在找${house}入口上的门牌`, `Looking for a house number at the entrance to ${house}`),
  plate_crop: house => ui(`正在读${house}的门牌特写`, `Reading a close-up of the number on ${house}`),
  plate_focus: house => ui(`正在放大核查${house}的门牌`, `Zooming in to check the number on ${house}`),
  plate_ownership: house => ui(`正在核对门牌是否属于${house}`, `Checking whether this number belongs to ${house}`),
  mounted_marker: house => ui(`正在确认${house}门牌的位置`, `Checking the number plate location on ${house}`),
  magnify: house => ui(`正在放大${house}的门牌`, `Magnifying the number on ${house}`),
  native: house => ui(`正在放大拍摄${house}的门牌`, `Capturing a close-up of the number on ${house}`),
  reframe: house => ui(`正在调整${house}的拍摄构图`, `Reframing the view of ${house}`),
  move: house => ui(`正在给${house}换个角度拍`, `Trying another camera angle for ${house}`),
  finish_surface: house => ui(`正在整理${house}这个入口的取景结果`, `Compiling the entrance images for ${house}`),
};

function meter(done, total, unit, verb = ui('已处理', 'Processed')) {
  return {
    text: `${verb} ${done}${total ? ' / ' + total : ''} ${unit}`,
    total,
    done,
  };
}

export function cameraStatus(run) {
  const action = run.cameraActivity?.action;
  const house = run.houses.find(item => item.id === run.cameraActivity?.houseId);
  if (!house || !action) return {};
  const label = ui(`第 ${house.order} 户`, `home ${house.order}`);
  const shots = (house.shots || []).filter(shot => (shot.outlineVersion ?? 1) === (house.outlineVersion ?? 1));
  if (action === 'photo' || action === 'native_photo') {
    const planned = shots.findLast(shot => shot.state === 'planned');
    if (planned?.role === 'detail') return { title: ui(`正在拍${label}的门牌特写`, `Taking a close-up of the number on ${label}`) };
    if (planned?.role === 'gate') return { title: ui(`正在拍${label}的院门`, `Photographing the gate of ${label}`) };
    if (planned?.role === 'door') return { title: ui(`正在拍${label}的入户门`, `Photographing the front door of ${label}`) };
    if (planned?.role === 'exterior') {
      const angle = planned.pose?.viewAngle === 'frontal' ? ui('正面照', 'front view') : ui('门面照', 'frontage photo');
      return { title: ui(`正在给${label}拍${angle}`, `Taking a ${angle} of ${label}`) };
    }
    return { title: ui(`正在给${label}拍街景照`, `Taking a Street View photo of ${label}`) };
  }
  const title = CAMERA_COPY[action]?.(label);
  const observed = shots.findLast(shot => shot.reading);
  const detail = action === 'move' && observed?.reading?.reason === 'occluded'
    ? ui('上一张照片的入口或牌面被挡住了。', 'The entrance or number plate was obscured in the previous photo.') : null;
  return title ? { title, ...(detail && { detail }) } : {};
}

export function latestSurveyPhoto(houses) {
  let latest;
  for (const house of houses) {
    for (const shot of house.shots || []) {
      if (!shot.photoUrl || !shot.sha256 || shot.reading?.reason === 'wrong_house' ||
          (shot.outlineVersion ?? 1) !== (house.outlineVersion ?? 1)) continue;
      if (latest && (shot.capturedAt || 0) <= (latest.shot.capturedAt || 0)) continue;
      latest = { order: house.order, shot };
    }
  }
  if (!latest) return null;
  const { order, shot } = latest;
  const zoom = shot.reading?.zoom;
  const crop = zoom?.photoUrl && zoom.sourceDigest === shot.sha256 ? zoom.photoUrl : null;
  return { order, url: crop || shot.photoUrl, caption: crop ? ui('门牌特写', 'House number close-up') : ui(`第 ${shot.attempt} 张街景照`, `Street View photo ${shot.attempt}`) };
}

export function surveyTimeline(run, disconnected = false) {
  const p = run.progress;
  const batch = run.predictionVerification;
  const batchState = predictionBatchStatus(batch, run.state);
  const verifying = ['queued', 'running', 'paused', 'failed'].includes(batchState);
  let current, previous, next, progress, detail;
  let state = 'running';

  if (verifying) {
    previous = ui('已按同一排的门牌顺序推算候选号码。', 'Candidate numbers were estimated from the number sequence on the same row.');
    current = ui('正在用街景核实推测门牌', 'Checking estimated numbers against Street View');
    next = ui('核对后更新地图上的门牌状态。', 'Update the house numbers on the map after verification.');
    progress = meter(batch.done, batch.total, ui('户', 'homes'), ui('已检查', 'Checked'));
  } else if (run.state === 'outlined') {
    previous = ui('已检查选区内的卫星图和可用街景。', 'Satellite images and available Street View imagery have been checked.');
    current = p.total ? ui(`已画出 ${p.total} 个户框`, `Home boundaries drawn: ${p.total}`) : ui('分户完成', 'Home boundaries ready');
    detail = p.total ? ui('户框已就绪，等待开始拍照。', 'The home boundaries are ready for photography.') : ui('这个选区里暂无可拍摄的户框。', 'No home boundaries are available to photograph in this area.');
    if (run.roofSummary) {
      const { paired, roofOnly, gateOnly } = run.roofSummary;
      current = ui(`${paired} 个屋顶已对上大门`, `Roofs matched to gates: ${paired}`);
      detail = ui(`虚线候选屋顶 ${roofOnly} 个，仅定位大门 ${gateOnly} 个。点大门可看街景依据。`, `Candidate roofs (dashed): ${roofOnly}. Gates with no matched roof: ${gateOnly}. Select a gate to see the Street View evidence.`);
    }
    state = 'complete';
  } else if (run.phase === 'partition') {
    const { segments, total } = run.partition || {};
    previous = ui('已选定要调查的范围。', 'The survey area has been selected.');
    current = ui('正在从卫星图找房子', 'Finding homes in satellite imagery');
    detail = ui('先找临街房屋，再用街景核对每户的入口。', 'Find street-facing homes, then check each entrance in Street View.');
    progress = meter(p.tiles, total, ui('张卫星图', 'satellite images'), ui('已查看', 'Viewed'));
    next = ui('沿街核对每户的大门。', 'Check the gate of each home along the street.');
    if (segments || (total && p.tiles >= total)) {
      previous = ui(`已看完选区内的 ${p.tiles} 张卫星图。`, `Satellite images reviewed in this area: ${p.tiles}.`);
      current = segments?.done < segments?.total ? ui('正在沿街数大门', 'Counting gates along the street') : ui('正在整理临街户框', 'Preparing street-facing home boundaries');
      detail = segments ? ui('核实临街入口后，户框会出现在地图上。', 'Home boundaries will appear on the map once the street-facing entrances are verified.') : ui('正在找出要用街景核对的路段。', 'Finding street segments to check in Street View.');
      progress = segments ? meter(segments.done, segments.total, ui('个街段', 'street segments'), ui('已核对', 'Checked')) : null;
      if (Number.isInteger(run.partition?.roofReviews)) {
        current = ui('正在把屋顶和街景大门逐一配对', 'Matching each roof to a gate in Street View');
        detail = run.partition.roofReviews ? ui(`已完成 ${run.partition.roofReviews} 次街景复查。`, `Street View rechecks completed: ${run.partition.roofReviews}.`) : ui('正在核对门柱和通向屋顶的车道。', 'Checking the gateposts and the driveway leading to the roof.');
        progress = null;
      }
      next = run.previewOnly ? ui('户框就绪后，可以开始逐户拍照。', 'Once the boundaries are ready, you can start photographing homes.') : ui('户框就绪后，开始逐户拍照。', 'Photography starts once the boundaries are ready.');
    }
  } else if (run.phase === 'capture') {
    previous = ui(`已画出 ${p.total} 个户框。`, `Home boundaries drawn: ${p.total}.`);
    current = ui('正在逐户拍门面', 'Photographing each home’s frontage');
    progress = meter(p.captured, p.total, ui('户', 'homes'), ui('首轮已处理', 'Processed on first pass:'));
    next = ui('用街景照片查找门牌。', 'Look for house numbers in the Street View photos.');
  } else if (run.phase === 'read') {
    const first = run.readRound === 1;
    previous = first || !run.readRound ? ui('已完成首轮街景取景。', 'First-pass Street View photos are ready.') : ui('已检查首轮门面照。', 'The first-pass frontage photos have been checked.');
    current = first ? ui('正在从门面照找门牌', 'Looking for numbers in the frontage photos') : ui('正在读门牌并补拍', 'Reading house numbers and taking follow-up photos');
    progress = meter(first ? p.gateRead : p.read, p.total, ui('户', 'homes'), ui('已检查', 'Checked'));
    next = first ? ui('换角度核查还没读清的门牌。', 'Check unclear numbers from another angle.') : ui('整理证据，有足够线索时标出推测门牌。', 'Compile the evidence and mark estimated house numbers where enough clues are available.');
  } else if (run.phase === 'report') {
    previous = ui(`已处理 ${p.read} 户的门牌证据。`, `Homes with house number evidence processed: ${p.read}.`);
    current = ui('正在整理调查证据', 'Compiling survey evidence');
    next = ui('在地图上查看逐户结果。', 'View results for each home on the map.');
  } else {
    const confirmed = run.houses.filter(house => houseOutcome(house).kind === 'confirmed').length;
    previous = ui(`已处理 ${p.read} / ${p.total} 户。`, `Processed ${p.read} / ${p.total} homes.`);
    current = ui('调查完成', 'Survey complete');
    detail = ui(`${confirmed} 户已确认门牌。`, `Homes with confirmed house numbers: ${confirmed}.`);
    state = 'complete';
  }

  const paused = run.state === 'paused' || verifying && batchState === 'paused';
  const failed = run.state === 'failed' || verifying && batchState === 'failed';
  if (disconnected) {
    state = 'waiting';
    current = ui('正在重新连接', 'Reconnecting');
    detail = ui('这里保留上次收到的进度。', 'Showing the last progress update.');
  } else if (paused || failed || run.state === 'cancelled' || run.problem?.retryAt) {
    state = 'waiting';
    current = paused ? ui('调查已暂停', 'Survey paused') : failed ? ui('调查已中断', 'Survey interrupted') : run.state === 'cancelled' ? ui('调查已取消', 'Survey cancelled') : ui('正在等待重试', 'Waiting to retry');
    detail = paused ? ui('继续后会接着上次的进度。', 'The survey will resume from its saved progress.') : ui('已保存上次的调查进度。', 'The latest survey progress has been saved.');
    next = null;
  } else if (run.state === 'queued' || verifying && batchState === 'queued') {
    state = 'waiting';
    current = ui('等待后台开始调查', 'Waiting for the survey service to start');
    detail = null;
  } else if (run.state === 'running' && !verifying && ['capture', 'read'].includes(run.phase)) {
    const camera = cameraStatus(run);
    current = camera.title || current;
    detail = camera.detail || detail;
  }

  return { previous, current, next, progress, detail, state };
}
