import { houseOutcome } from './surveyHouseOutcomes.js';
import { predictionBatchStatus } from './surveyPredictionVerification.js';

const CAMERA_COPY = {
  metadata: house => `正在为${house}找街景机位`,
  camera_preview: house => `正在查看${house}的门面`,
  camera_vision: house => `正在为${house}找合适的拍摄角度`,
  exterior: house => `正在为${house}调整正面角度`,
  capture: house => `正在拍摄${house}的街景`,
  geometry: house => `正在定位${house}的入口`,
  inspect: house => `正在检查${house}的照片`,
  repair: house => `正在为${house}调整镜头`,
  camera_repair: house => `正在为${house}调整镜头`,
  plate_agent: house => `正在找${house}的门牌`,
  plate: house => `正在读${house}的门牌`,
  frontage_sign: house => `正在找${house}入口上的门牌`,
  plate_crop: house => `正在读${house}的门牌特写`,
  plate_focus: house => `正在放大核查${house}的门牌`,
  plate_ownership: house => `正在核对门牌是否属于${house}`,
  mounted_marker: house => `正在确认${house}门牌的位置`,
  magnify: house => `正在放大${house}的门牌`,
  native: house => `正在放大拍摄${house}的门牌`,
  reframe: house => `正在调整${house}的拍摄构图`,
  move: house => `正在给${house}换个角度拍`,
  finish_surface: house => `正在整理${house}这个入口的取景结果`,
};

function meter(done, total, unit, verb = '已处理') {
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
  const label = `第 ${house.order} 户`;
  const shots = (house.shots || []).filter(shot => (shot.outlineVersion ?? 1) === (house.outlineVersion ?? 1));
  if (action === 'photo' || action === 'native_photo') {
    const planned = shots.findLast(shot => shot.state === 'planned');
    if (planned?.role === 'detail') return { title: `正在拍${label}的门牌特写` };
    if (planned?.role === 'gate') return { title: `正在拍${label}的院门` };
    if (planned?.role === 'door') return { title: `正在拍${label}的入户门` };
    if (planned?.role === 'exterior') {
      const angle = planned.pose?.viewAngle === 'frontal' ? '正面照' : '门面照';
      return { title: `正在给${label}拍${angle}` };
    }
    return { title: `正在给${label}拍街景照` };
  }
  const title = CAMERA_COPY[action]?.(label);
  const observed = shots.findLast(shot => shot.reading);
  const detail = action === 'move' && observed?.reading?.reason === 'occluded'
    ? '上一张照片的入口或牌面被挡住了。' : null;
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
  return { order, url: crop || shot.photoUrl, caption: crop ? '门牌特写' : `第 ${shot.attempt} 张街景照` };
}

export function surveyTimeline(run, disconnected = false) {
  const p = run.progress;
  const batch = run.predictionVerification;
  const batchState = predictionBatchStatus(batch, run.state);
  const verifying = ['queued', 'running', 'paused', 'failed'].includes(batchState);
  let current, previous, next, progress, detail;
  let state = 'running';

  if (verifying) {
    previous = '已按同一排的门牌顺序推算候选号码。';
    current = '正在用街景核实推测门牌';
    next = '核对后更新地图上的门牌状态。';
    progress = meter(batch.done, batch.total, '户', '已检查');
  } else if (run.state === 'outlined') {
    previous = '已检查选区内的卫星图和可用街景。';
    current = p.total ? `已画出 ${p.total} 个户框` : '分户完成';
    detail = p.total ? '户框已就绪，等待开始拍照。' : '这个选区里暂无可拍摄的户框。';
    if (run.roofSummary) {
      const { paired, roofOnly, gateOnly } = run.roofSummary;
      current = `${paired} 个屋顶已对上大门`;
      detail = `虚线候选屋顶 ${roofOnly} 个，仅定位大门 ${gateOnly} 个。点大门可看街景依据。`;
    }
    state = 'complete';
  } else if (run.phase === 'partition') {
    const { segments, total } = run.partition || {};
    previous = '已选定要调查的范围。';
    current = '正在从卫星图找房子';
    detail = '先找临街房屋，再用街景核对每户的入口。';
    progress = meter(p.tiles, total, '张卫星图', '已查看');
    next = '沿街核对每户的大门。';
    if (segments || (total && p.tiles >= total)) {
      previous = `已看完选区内的 ${p.tiles} 张卫星图。`;
      current = segments?.done < segments?.total ? '正在沿街数大门' : '正在整理临街户框';
      detail = segments ? '核实临街入口后，户框会出现在地图上。' : '正在找出要用街景核对的路段。';
      progress = segments ? meter(segments.done, segments.total, '个街段', '已核对') : null;
      if (Number.isInteger(run.partition?.roofReviews)) {
        current = '正在把屋顶和街景大门逐一配对';
        detail = run.partition.roofReviews ? `已完成 ${run.partition.roofReviews} 次街景复查。` : '正在核对门柱和通向屋顶的车道。';
        progress = null;
      }
      next = run.previewOnly ? '户框就绪后，可以开始逐户拍照。' : '户框就绪后，开始逐户拍照。';
    }
  } else if (run.phase === 'capture') {
    previous = `已画出 ${p.total} 个户框。`;
    current = '正在逐户拍门面';
    progress = meter(p.captured, p.total, '户', '首轮已处理');
    next = '用街景照片查找门牌。';
  } else if (run.phase === 'read') {
    const first = run.readRound === 1;
    previous = first || !run.readRound ? '已完成首轮街景取景。' : '已检查首轮门面照。';
    current = first ? '正在从门面照找门牌' : '正在读门牌并补拍';
    progress = meter(first ? p.gateRead : p.read, p.total, '户', '已检查');
    next = first ? '换角度核查还没读清的门牌。' : '整理证据，有足够线索时标出推测门牌。';
  } else if (run.phase === 'report') {
    previous = `已处理 ${p.read} 户的门牌证据。`;
    current = '正在整理调查证据';
    next = '在地图上查看逐户结果。';
  } else {
    const confirmed = run.houses.filter(house => houseOutcome(house).kind === 'confirmed').length;
    previous = `已处理 ${p.read} / ${p.total} 户。`;
    current = '调查完成';
    detail = `${confirmed} 户已确认门牌。`;
    state = 'complete';
  }

  const paused = run.state === 'paused' || verifying && batchState === 'paused';
  const failed = run.state === 'failed' || verifying && batchState === 'failed';
  if (disconnected) {
    state = 'waiting';
    current = '正在重新连接';
    detail = '这里保留上次收到的进度。';
  } else if (paused || failed || run.state === 'cancelled' || run.problem?.retryAt) {
    state = 'waiting';
    current = paused ? '调查已暂停' : failed ? '调查已中断' : run.state === 'cancelled' ? '调查已取消' : '正在等待重试';
    detail = paused ? '继续后会接着上次的进度。' : '已保存上次的调查进度。';
    next = null;
  } else if (run.state === 'queued' || verifying && batchState === 'queued') {
    state = 'waiting';
    current = '等待后台开始调查';
    detail = null;
  } else if (run.state === 'running' && !verifying && ['capture', 'read'].includes(run.phase)) {
    const camera = cameraStatus(run);
    current = camera.title || current;
    detail = camera.detail || detail;
  }

  return { previous, current, next, progress, detail, state };
}
