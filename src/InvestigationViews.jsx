const END_REASONS = {
  no_coverage: '此段未取得可读的街景覆盖。', timeout: '单次街景检查超时。',
  budget: '本轮达到沿街检查上限，保留已查的线索。', unavailable: '街景读号暂不可用。',
  frame_failed: '街景图片或读号服务暂未响应。', complete: '本轮沿街检查已结束。',
  vision_failed: 'OpenAI Vision 暂未完成读号。', vision_disabled: '本机未开启演示盲读。',
};

export default function InvestigationViews({ views = [], stopReason, elapsedMs, usage }) {
  if (!views.length && !END_REASONS[stopReason]) return null;
  return (
    <details>
      <summary>已查视角（{views.length}）</summary>
      <ol>
        {views.map(({ view, readings, enlarged, status, reader, viewImage, detail, unconfirmed, heading, optical, camera, conflict }) => (
          <li key={view}>
            {readings.length ? `实物读数 ${readings.join('、')}` : END_REASONS[status] ??
              (status === 'duplicate' ? '该视角已查过' : '未读到可归属的实物门牌')}
            {enlarged ? ' · 已尝试放大复读' : ''}
            {reader === 'openai' ? ' · OpenAI Vision' : ''}
            {camera ? ` · 机位 ${camera}` : ''}
            {optical ? ' · 同一机位两次光学取景读数一致' : ''}
            {unconfirmed ? ` · 初读 ${unconfirmed} 未经复核` : ''}
            {conflict ? ' · 复读冲突' : ''}
            {viewImage?.startsWith('data:image/jpeg;base64,') ? <details>
              <summary>查看取景{Number.isFinite(heading) ? ` · 朝向 ${heading}°` : ''}</summary>
              <img src={viewImage} alt="本轮街景取景" style={{ width: '100%' }} />
              {detail?.startsWith('data:image/jpeg;base64,') ? <img src={detail}
                alt={readings.length ? `机位 ${camera} 的门牌特写` : `机位 ${camera} 的门牌特写 · 待核对`} style={{ maxWidth: '100%' }} /> : null}
            </details> : null}
          </li>
        ))}
      </ol>
      {END_REASONS[stopReason] ? <p>{END_REASONS[stopReason]}</p> : null}
      {Number.isFinite(elapsedMs) ? <p>用时 {(elapsedMs / 1000).toFixed(1)} 秒{usage
        ? ` · Agent ${usage.requests} 次请求，${usage.inputTokens} 输入 / ${usage.outputTokens} 输出 token` : ''}</p> : null}
    </details>
  );
}
