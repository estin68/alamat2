import { useState } from 'react';
import { BuildingsIcon } from '@phosphor-icons/react/dist/csr/Buildings';
import { CameraIcon } from '@phosphor-icons/react/dist/csr/Camera';
import { CubeIcon } from '@phosphor-icons/react/dist/csr/Cube';
import { GlobeHemisphereEastIcon } from '@phosphor-icons/react/dist/csr/GlobeHemisphereEast';
import { MountainsIcon } from '@phosphor-icons/react/dist/csr/Mountains';
import { alephCommand, captureFile, dashboardUrl } from './aleph.js';

const SOURCES = [
  { id: 'streetview', name: 'Google 街景', detail: '360° 全景或道路左右侧', Icon: CameraIcon },
  { id: 'satellite', name: 'Google 卫星图', detail: '按选区裁剪的 PNG 和 GeoTIFF', Icon: GlobeHemisphereEastIcon },
  { id: 'osm', name: 'OSM 建筑与道路', detail: '地图叠加与 map.osm', Icon: BuildingsIcon },
  { id: 'terrain', name: '地形高程', detail: '地形阴影、立体地形和 GeoTIFF', Icon: MountainsIcon },
  { id: 'mesh', name: 'Google Earth 3D', detail: '可旋转的实景模型和 GLB', Icon: CubeIcon },
];
export const DEFAULT_SOURCES = SOURCES.map(({ id }) => id);

function Setup({ area, busy, capturing, sources, onSources, streetMode, onStreetMode, onStart, onImagery }) {
  const [copyStatus, setCopyStatus] = useState('');
  const command = area && sources.length ? alephCommand(area, sources, streetMode) : '';

  async function copyCommand() {
    try {
      await navigator.clipboard.writeText(command);
      setCopyStatus('已复制采集命令。');
    } catch {
      setCopyStatus('请从命令框手动复制。');
    }
  }

  return (
    <>
      <div className="aleph-panel-body">
        <div className="capture-source-heading">
          <h3 id="capture-sources-title">采集内容</h3>
          <button type="button" className="text-button" disabled={capturing} onClick={() => {
            onSources(['streetview']);
            onStreetMode('sphere');
            setCopyStatus('');
          }}>只选街景</button>
        </div>
        <fieldset className="aleph-sources" disabled={capturing} aria-labelledby="capture-sources-title">
          {SOURCES.map(({ id, name, detail, Icon }) => (
            <label key={id} className="aleph-source-row">
              <Icon size={20} aria-hidden="true" />
              <span><strong>{name}</strong><small id={`aleph-detail-${id}`}>{detail}</small></span>
              <input type="checkbox" checked={sources.includes(id)} aria-label={name} aria-describedby={`aleph-detail-${id}`}
                onChange={(event) => {
                  const checked = event.target.checked;
                  onSources(DEFAULT_SOURCES.filter((source) => source === id ? checked : sources.includes(source)));
                  setCopyStatus('');
                }} />
            </label>
          ))}
        </fieldset>
        {area && sources.includes('streetview') ? (
          <label className="aleph-street-mode">
            街景拍摄方式
            <select value={streetMode} disabled={capturing} onChange={(event) => { onStreetMode(event.target.value); setCopyStatus(''); }}>
              <option value="sphere">360° 全景</option>
              <option value="sides">道路左右侧</option>
            </select>
          </label>
        ) : null}
        <details className="capture-advanced">
          <summary>高级选项</summary>
          <button type="button" className="button compact" onClick={() => onImagery('3d')}>在线实景 3D</button>
          {command ? (
            <details className="area-command">
              <summary>采集命令</summary>
              {sources.includes('streetview') ? <p>终端命令按原选区采集。只圈房屋时，可用「开始采集」匹配相邻道路。</p> : null}
              <textarea aria-label="采集命令" value={command} rows={3} readOnly spellCheck={false} onFocus={(event) => event.target.select()} />
              <button type="button" className="button compact" onClick={copyCommand}>复制采集命令</button>
              {copyStatus ? <p className="copy-status" role="status">{copyStatus}</p> : null}
            </details>
          ) : null}
        </details>
      </div>
      {area ? (
        <footer className="aleph-panel-footer">
          <button type="button" className="button button-primary" onClick={() => onStart(sources, streetMode)}
            disabled={busy || capturing || !sources.length}>
            {capturing ? '正在采集…' : sources.length ? `开始采集 · ${sources.length} 项` : '请选择采集内容'}
          </button>
        </footer>
      ) : null}
    </>
  );
}

function Download({ capture, file, children }) {
  return capture.files?.[file] ? (
    <a className="button compact" href={captureFile(capture.captureId, file)} download={file}>{children}</a>
  ) : null;
}

function Results({ capture, capturing, onStop, onReconnect, layerShown, layerReady, onOsm, showSatellite, onSatellite, terrainMode, onTerrain, onStreet, onMesh }) {
  if (!capture) {
    return (
      <div className="aleph-panel-body aleph-empty-results">
        <p>还没有采集结果。</p>
      </div>
    );
  }

  const streetCount = capture.streetview?.points.length ?? 0;
  const frontage = capture.stages?.streetview?.frontage;
  const emptyStreet = {
    ambiguous: '附近有多条相近的道路。可用「在线街景」点选要查看的道路。',
    none: '没有匹配到可采集的道路。可用「在线街景」查看附近道路。',
  }[frontage?.status] ?? '本次没有采集到街景。可用底部「在线街景」查看附近道路。';
  const files = capture.files ?? {};
  const available = {
    streetview: streetCount > 0,
    satellite: Boolean(capture.satellite || files['satellite.png'] || files['satellite.tif']),
    osm: Boolean(files['map.osm']),
    terrain: Boolean(capture.terrain || files['terrain.tif']),
    mesh: Boolean(files['mesh.glb']),
  };
  const actions = {
    streetview: streetCount ? (
      <button type="button" className="button compact" onClick={onStreet}>查看街景 · {streetCount} 张</button>
    ) : null,
    satellite: <>
      {capture.satellite ? <button type="button" className="button compact" aria-pressed={showSatellite} onClick={onSatellite}>
        {showSatellite ? '隐藏叠加影像' : '叠加采集影像'}
      </button> : null}
      <Download capture={capture} file="satellite.png">下载 PNG</Download>
      <Download capture={capture} file="satellite.tif">下载 GeoTIFF</Download>
    </>,
    osm: <>
      {layerReady ? <button type="button" className="button compact" aria-pressed={layerShown} onClick={onOsm}>
        {layerShown ? '隐藏建筑和道路' : '显示建筑和道路'}
      </button> : null}
      <Download capture={capture} file="map.osm">下载 map.osm</Download>
    </>,
    terrain: <>
      {capture.terrain ? <>
        <button type="button" className="button compact" aria-pressed={terrainMode === 'hillshade'} onClick={() => onTerrain('hillshade')}>地形阴影</button>
        <button type="button" className="button compact" aria-pressed={terrainMode === 'relief'} onClick={() => onTerrain('relief')}>立体地形</button>
      </> : null}
      <Download capture={capture} file="terrain.tif">下载地形 GeoTIFF</Download>
    </>,
    mesh: <>
      <button type="button" className="button compact" onClick={onMesh}>查看 3D 模型</button>
      <Download capture={capture} file="mesh.glb">下载 GLB</Download>
    </>,
  };

  return (
    <div className="aleph-panel-body">
      <div className="capture-status">
        <div className="aleph-result-summary">
          <p role={capture.state === 'failed' ? 'alert' : 'status'}>{capture.message}</p>
          {capture.captureId && !capturing ? (
            <a className="aleph-dashboard-link" href={`${dashboardUrl}/#/capture/${encodeURIComponent(capture.captureId)}`}
              target="_blank" rel="noreferrer">采集控制台 ↗</a>
          ) : null}
        </div>
        {capture.overlayError ? <p role="status">{capture.overlayError}</p> : null}
        {capture.streetview?.error ? <p role="alert">{capture.streetview.error}</p> : null}
        {capture.stopError ? <p role="alert">{capture.stopError}</p> : null}
        {capture.jobId ? <button type="button" className="button compact" onClick={onStop}>停止采集</button> : null}
        {capture.canReconnect ? <button type="button" className="button compact" onClick={onReconnect}>重新连接采集</button> : null}
      </div>
      {!capturing && capture.captureId && capture.stages ? (
        <ul className="aleph-results-list">
          {SOURCES.filter(({ id }) => capture.stages[id] || available[id]).map(({ id, name, Icon }) => (
            <li key={id} className="aleph-source-row">
              <Icon size={20} aria-hidden="true" />
              <div>
                <strong>{name}</strong>
                {id === 'streetview' && frontage?.status === 'matched' ? <small>匹配道路 · {frontage.name || '选区旁的道路'}</small> : null}
                {available[id] ? <div className="area-options aleph-result-actions">{actions[id]}</div>
                  : <small>{id === 'streetview' ? emptyStreet : '没有可查看的结果'}</small>}
              </div>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export default function CaptureTools({ tab, onTab, setup, results }) {
  const showResults = results.capturing || tab === 'results';
  return (
    <section className="capture-content" aria-label="采集工具">
      {!results.capturing && results.capture ? (
        <div className="capture-navigation">
          <button type="button" className="text-button" onClick={() => onTab(showResults ? 'setup' : 'results')}>
            {showResults ? '返回采集设置' : '查看上次结果'}
          </button>
        </div>
      ) : null}
      {showResults ? <Results {...results} /> : setup.area ? (
        <Setup {...setup} />
      ) : <p className="workspace-message">先在地图上框选要采集的范围。</p>}
    </section>
  );
}
