function providerMessage(imagery) {
  const { provider, status, records, images } = imagery;
  if (status === 'download_unavailable') return `${provider} 找到 ${records} 张沿街照片的记录，原图暂时取不到。`;
  if (status === 'provider_unavailable') return `${provider} 暂时无法查询，尚未确认影像覆盖。`;
  if (status === 'no_coverage') return `${provider} 未返回这段路的可用照片。`;
  if (status === 'available') return `已从 ${provider} 取得 ${images} 张公开授权照片。`;
  return '';
}

export function publicImageryMessage(imagery) {
  if (!imagery) return '';
  return [imagery, imagery.fallback].filter(Boolean).map(providerMessage).filter(Boolean).join(' ');
}
