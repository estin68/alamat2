import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';
import { ArrowUpIcon } from '@phosphor-icons/react/dist/csr/ArrowUp';
import { GOOGLE_AUTH_ERROR, loadGoogleMaps } from './googleMaps.js';
import { distanceBetween, isOnFrontage, projectOnPath } from './lineGeometry.js';
import { streetPreviewSearch } from './doorSearch.js';
import { attachStreetHouses } from './streetHouseOverlays.js';

const DIRECTIONS = ['北', '东北', '东', '东南', '南', '西南', '西', '西北'];
const NEARBY_ROAD_METERS = 35;
const REVIEWED_CAMERA_RADIUS = 12;
const COVERAGE_PADDING = 24;
const NUMBER_STATUS_GROUPS = [
  { key: 'confirmed', states: ['confirmed'], label: '已确认', symbol: '✓' },
  { key: 'inferred', states: ['inferred'], label: '按序推算', symbol: '≈' },
  { key: 'pending', states: ['photo', 'review', 'directory'], label: '待核对' },
  { key: 'missing', states: ['empty', 'unreadable'], label: '未录入' },
];

const asLatLng = ([lng, lat]) => ({ lat, lng });
const doorViewpoint = (house) => house?.streetEntrance?.viewpoint ?? house?.suggestedViewpoint;

function samePoint(first, second) {
  return first === second || (first?.[0] === second?.[0] && first?.[1] === second?.[1]);
}

function directionLabel(heading) {
  return DIRECTIONS[((Math.round(heading / 45) % 8) + 8) % 8];
}

function linkLabel({ description, heading }) {
  if (!Number.isFinite(heading)) return description || '沿道路前进';
  const direction = directionLabel(heading);
  return description ? `${description} · 向${direction}` : `向${direction}`;
}

export default function GoogleStreetExplorer({ geometry, apiKey, house, streetRow, initialViewpoint, suggestedView, reviewedStreet, addressTarget, candidateMode, photoLabel, onSavePhotoView, onHouseSelect, onLocationChange, onChangeKey }) {
  const mapHost = useRef(null);
  const panoramaHost = useRef(null);
  const goToPano = useRef(null);
  const lookAtTarget = useRef(null);
  const goToHouse = useRef(null);
  const updateHouseOverlays = useRef(null);
  const readViewpoint = useRef(null);
  const showEntranceDraft = useRef(null);
  const initialHouse = useEffectEvent(() => house);
  const initialStreetRow = useEffectEvent(() => streetRow);
  const pickHouse = useEffectEvent((id) => {
    if (house?.id === id) goToHouse.current?.(house, true);
    else onHouseSelect(id);
  });
  const [status, setStatus] = useState({ message: '正在加载街景覆盖…', loading: true });
  const [current, setCurrent] = useState(null);
  const [heading, setHeading] = useState(null);
  const [links, setLinks] = useState([]);
  const [entranceDraft, setEntranceDraft] = useState(null);
  const [savingEntrance, setSavingEntrance] = useState(false);
  const [cameraSave, setCameraSave] = useState(null);
  const entranceSavePending = useRef(false);
  const pickEntrance = useEffectEvent((point, inside) => {
    if (!entranceDraft) return false;
    if (entranceSavePending.current) return true;
    setEntranceDraft(inside
      ? { ...entranceDraft, coordinates: [point.lng, point.lat], error: '' }
      : { ...entranceDraft, error: '请点选区内的实际门口。' });
    return true;
  });

  useEffect(() => {
    const mapContainer = mapHost.current;
    const panoramaContainer = panoramaHost.current;
    let closed = false;
    let authFailed = false;
    let request = 0;
    let viewer;
    let activeHouse;
    let visible = false;
    let manualLookup = false;
    let pendingAim;
    let camera;
    let previousHeading;
    let overlayAddressVisible;
    let disposeMap;
    const listeners = [];

    function clearCamera() {
      previousHeading = undefined;
      camera?.setGeometry(null);
      setLinks([]);
      setCurrent(null);
      setHeading(null);
      onLocationChange(null);
    }

    function authError(event) {
      authFailed = true;
      visible = false;
      viewer?.setVisible(false);
      clearCamera();
      setStatus({ message: event.detail, setupError: true });
    }
    window.addEventListener(GOOGLE_AUTH_ERROR, authError);

    async function show() {
      const sdk = await loadGoogleMaps(apiKey);
      if (closed || authFailed) return;
      const [{ Map: GoogleMap, Polygon, Data, OverlayView }, street, { poly, spherical }, { LatLngBounds, SymbolPath }] = await Promise.all([
        sdk.importLibrary('maps'), sdk.importLibrary('streetView'), sdk.importLibrary('geometry'),
        sdk.importLibrary('core'),
      ]);
      if (closed || authFailed) return;

      const map = new GoogleMap(mapContainer, {
        center: geometry.center, zoom: initialViewpoint || addressTarget ? 19 : 17, maxZoom: 21, isFractionalZoomEnabled: true,
        heading: 0, tilt: 0, headingInteractionEnabled: false, tiltInteractionEnabled: false,
        mapTypeControl: false, streetViewControl: false, fullscreenControl: false, clickableIcons: false,
      });
      const boundary = geometry.path ? new Polygon({
        paths: geometry.path, strokeColor: '#075b46', strokeWeight: 2,
        fillOpacity: 0, clickable: false, map,
      }) : null;
      const boundaryPath = geometry.path?.map(({ lng, lat }) => [lng, lat]);
      const coverage = new street.StreetViewCoverageLayer();
      coverage.setMap(map);
      let row;
      let houses;
      updateHouseOverlays.current = (next) => {
        const focusedHouseId = houses?.focusedHouse();
        houses?.remove();
        row = next;
        houses = row?.houses.length
          ? attachStreetHouses(map, { Data, OverlayView }, row, (id) => pickHouse(id), focusedHouseId) : null;
        houses?.select(activeHouse?.id);
      };
      updateHouseOverlays.current(initialStreetRow());
      const addressOverlay = addressTarget ? attachStreetHouses(map, { Data, OverlayView }, {
        houses: [{
          id: 'searched-address',
          coordinates: [addressTarget.point.lng, addressTarget.point.lat],
          badge: `${addressTarget.houseNumber} · ${addressTarget.badge}`,
          label: `${addressTarget.houseNumber} 号`,
          statusLabel: addressTarget.verified ? '已核对门口' : `${addressTarget.badge} · 门口位置待核对`,
          state: addressTarget.verified ? 'confirmed' : 'review',
          offset: addressTarget.verified ? 'below' : 'above',
          addressTarget: true,
        }],
        footprints: addressTarget.footprint ? [{
          type: 'Feature', geometry: addressTarget.footprint,
          properties: { houseId: 'searched-address', estimated: !addressTarget.verified, addressTarget: true },
        }] : [],
      }, () => lookAtTarget.current?.()) : null;
      camera = map.data.add({});
      const draftPin = map.data.add({});
      const cameraStyle = { strokeColor: '#fff', strokeWeight: 2, fillColor: '#075b46', fillOpacity: 1 };
      map.data.setStyle({
        icon: { path: SymbolPath.CIRCLE, scale: 6, ...cameraStyle },
        clickable: false,
      });
      map.data.overrideStyle(draftPin, {
        icon: { path: SymbolPath.CIRCLE, scale: 7, ...cameraStyle, fillColor: '#a96c16' }, zIndex: 2,
      });
      showEntranceDraft.current = (draft) => {
        map.setMapTypeId(draft ? 'satellite' : 'roadmap');
        draftPin.setGeometry(draft?.coordinates ? asLatLng(draft.coordinates) : null);
      };
      if (geometry.bounds || addressTarget?.footprint) {
        const framing = new LatLngBounds(geometry.bounds);
        if (addressTarget?.footprint) {
          const shape = addressTarget.footprint;
          const polygons = shape.type === 'MultiPolygon' ? shape.coordinates : [shape.coordinates];
          for (const [outer] of polygons) for (const coordinate of outer) framing.extend(asLatLng(coordinate));
        }
        if (addressTarget) framing.extend(addressTarget.point);
        if (initialViewpoint) framing.extend(initialViewpoint.point);
        map.fitBounds(framing, COVERAGE_PADDING);
      }

      let restoredView;
      function preferredView(pano) {
        const viewpoint = activeHouse ? doorViewpoint(activeHouse) : initialViewpoint;
        return pano && (viewpoint?.pano === pano || (restoredView?.viewpoint === viewpoint && restoredView?.pano === pano))
          ? viewpoint : null;
      }

      function targetPov(point, pano) {
        const saved = preferredView(pano);
        if (Number.isFinite(saved?.heading)) return { heading: saved.heading, pitch: saved.pitch };
        let target;
        if (activeHouse) {
          target = asLatLng(activeHouse.coordinates);
        } else if (addressTarget) {
          target = addressTarget.point;
        } else if (boundary) {
          const nearby = projectOnPath([point.lng, point.lat], boundaryPath);
          target = !nearby || nearby.distance < 1 || poly.containsLocation(point, boundary)
            ? geometry.center : asLatLng(nearby.coordinates);
        } else {
          return undefined;
        }
        const heading = spherical.computeHeading(point, target);
        return { heading: (heading + 360) % 360, pitch: 0 };
      }

      function aimAtPanorama() {
        if (!visible || pendingAim) return;
        const location = viewer?.getLocation();
        const point = location?.latLng?.toJSON();
        const pov = point && targetPov(point, location.pano);
        if (pov) viewer.setPov(pov);
        const saved = preferredView(location?.pano);
        if (Number.isFinite(saved?.zoom)) viewer.setZoom(saved.zoom);
      }

      lookAtTarget.current = () => {
        if (doorViewpoint(activeHouse)) goToHouse.current?.(activeHouse, true);
        else if (!activeHouse && initialViewpoint) openViewpoint(initialViewpoint);
        else if (!activeHouse && addressTarget && !visible) openAddressTarget();
        else aimAtPanorama();
      };

      readViewpoint.current = () => {
        if (!visible || pendingAim || viewer?.getStatus() !== street.StreetViewStatus.OK) return null;
        const location = viewer.getLocation();
        if (!location?.pano || location.pano !== viewer.getPano()) return null;
        const point = location.latLng?.toJSON();
        const { heading, pitch } = viewer.getPov();
        const zoom = viewer.getZoom();
        return point && [heading, pitch, zoom].every(Number.isFinite)
          ? { pano: location.pano, point, heading: ((heading % 360) + 360) % 360, pitch, zoom } : null;
      };

      function updateHeading() {
        if (!visible || pendingAim) return;
        const { heading: value, pitch } = viewer.getPov() ?? {};
        if (!Number.isFinite(value)) return;
        const location = viewer.getLocation();
        const point = location?.latLng?.toJSON();
        if (point) onLocationChange({ ...point, pano: location.pano, heading: value, pitch });
        const degrees = ((Math.round(value) % 360) + 360) % 360;
        if (degrees === previousHeading) return;
        previousHeading = degrees;
        map.data.overrideStyle(camera, {
          icon: { path: SymbolPath.FORWARD_CLOSED_ARROW, scale: 5, rotation: degrees, ...cameraStyle },
        });
        setHeading(degrees);
      }

      function updateLocation() {
        if (!visible && !pendingAim) return false;
        const location = viewer.getLocation();
        const point = location?.latLng?.toJSON();
        if (!point || (pendingAim && (pendingAim !== location.pano || viewer.getStatus() !== street.StreetViewStatus.OK))) return false;
        const opened = Boolean(pendingAim);
        pendingAim = null;
        if (!visible) return false;
        if (opened) aimAtPanorama();
        camera.setGeometry(point);
        updateHeading();
        const bounds = map.getBounds();
        if (activeHouse && geometry.bounds && (!bounds?.contains(point) || !bounds.contains(asLatLng(activeHouse.coordinates)))) {
          const framing = new LatLngBounds(geometry.bounds);
          framing.extend(point);
          map.fitBounds(framing, COVERAGE_PADDING);
        } else if (!bounds?.contains(point)) {
          map.panTo(point);
        }
        const sameFacade = Boolean(photoLabel && initialViewpoint?.pano === location.pano && !activeHouse);
        if (overlayAddressVisible !== !sameFacade) {
          overlayAddressVisible = !sameFacade;
          viewer.setOptions({ addressControl: overlayAddressVisible });
        }
        setCurrent({ name: location.description, point, sameFacade });
        if (opened) {
          updateLinks();
          setStatus({});
        }
        return true;
      }

      function updateLinks() {
        if (!visible || pendingAim) return;
        setLinks([...new Map((viewer.getLinks() ?? [])
          .filter((link) => link.pano && link.pano !== viewer.getPano())
          .map((link) => [link.pano, link])).values()]);
      }

      function showPano(pano, point) {
        visible = true;
        if (viewer) {
          if (pendingAim || viewer.getLocation()?.pano !== pano || viewer.getStatus() !== street.StreetViewStatus.OK) {
            clearCamera();
            setStatus({ message: '正在打开街景…', loading: true });
            pendingAim = pano;
            viewer.setPano(pano);
          } else {
            pendingAim = null;
            aimAtPanorama();
            updateLocation();
            updateLinks();
            setStatus({});
          }
          viewer.setVisible(true);
          return;
        }
        setStatus({ message: '正在打开街景…', loading: true });
        pendingAim = pano;
        const pov = point ? targetPov(point, pano) : undefined;
        const saved = preferredView(pano);
        overlayAddressVisible = !(photoLabel && initialViewpoint?.pano === pano && !activeHouse);
        viewer = new street.StreetViewPanorama(panoramaContainer, {
          pano, visible: true, addressControl: overlayAddressVisible, fullscreenControl: true, motionTracking: false,
          ...(pov ? { pov } : {}),
          ...(saved ? { zoom: saved.zoom } : {}),
        });
        listeners.push(
          viewer.addListener('position_changed', updateLocation),
          viewer.addListener('pov_changed', updateHeading),
          viewer.addListener('links_changed', updateLinks),
          viewer.addListener('status_changed', () => {
            if (authFailed) return;
            if (viewer.getStatus() === street.StreetViewStatus.OK) {
              updateLocation();
            } else if (!pendingAim || viewer.getPano() === pendingAim) {
              pendingAim = null;
              if (visible) unavailable(activeHouse?.streetEntrance?.viewpoint?.pano === viewer.getPano()
                ? '已核对的门口街景暂时无法打开。可以点蓝线浏览附近。'
                : '街景加载失败，请点地图上的另一处蓝线。');
            }
          }),
        );
        updateLocation();
      }

      const service = new street.StreetViewService();
      function unavailable(message) {
        visible = false;
        manualLookup = false;
        viewer?.setVisible(false);
        clearCamera();
        setStatus({ message });
      }

      async function findNearby(point, radius, { roadPoint, frontagePath, manual = false, viewpoint } = {}) {
        const latestRequest = ++request;
        visible = false;
        manualLookup = manual;
        clearCamera();
        setStatus({ message: '正在查找附近街景…', loading: true });
        try {
          const { data } = await service.getPanorama({ location: point, radius, preference: 'nearest' });
          if (closed || authFailed || latestRequest !== request) return;
          manualLookup = false;
          const location = data.location.latLng?.toJSON();
          if (viewpoint) {
            if (!location || distanceBetween([location.lng, location.lat], [point.lng, point.lat]) > radius) {
              unavailable('已核对的拍摄点暂不可用。可以点蓝线查看附近街景。');
              return;
            }
            restoredView = { viewpoint, pano: data.location.pano };
          }
          if (roadPoint && (!location || !isOnFrontage([location.lng, location.lat], roadPoint, frontagePath))) {
            unavailable('这户门前没有合适的街景拍摄点。可点地图上的门前蓝线。');
            return;
          }
          showPano(data.location.pano, location);
        } catch (error) {
          if (closed || authFailed || latestRequest !== request) return;
          const noStreet = /ZERO_RESULTS|not found|no panorama/i.test(`${error.code ?? ''} ${error.message ?? ''}`);
          unavailable(viewpoint ? '已核对的拍摄点暂不可用。可以点蓝线查看附近街景。'
            : noStreet ? '这里没有找到街景。试点地图上的另一处蓝线。' : '街景查询失败，请再点一次蓝线。');
        }
      }

      function openViewpoint(viewpoint) {
        if (viewpoint.pano) {
          request += 1;
          manualLookup = false;
          showPano(viewpoint.pano, viewpoint.point);
        } else {
          void findNearby(viewpoint.point, REVIEWED_CAMERA_RADIUS, { viewpoint });
        }
      }

      function openAddressTarget() {
        const search = streetPreviewSearch(addressTarget, geometry);
        if (!search) {
          unavailable('地址点离这条街较远，暂时无法确定门前的拍摄点。');
          return;
        }
        void findNearby(search.location, search.radius, search);
      }
      goToHouse.current = (target, reopen = false) => {
        if (authFailed) return;
        const previous = activeHouse;
        activeHouse = target;
        houses?.select(target?.id);
        const sameTarget = previous?.id === target?.id;
        const samePosition = samePoint(previous?.coordinates, target?.coordinates)
          && samePoint(previous?.roadPoint, target?.roadPoint) && previous?.frontagePath === target?.frontagePath;
        if (!sameTarget) setEntranceDraft(null);
        if (!reopen && sameTarget && previous?.streetEntrance === target?.streetEntrance
          && previous?.suggestedViewpoint === target?.suggestedViewpoint
          && (visible || manualLookup || samePosition)) return;
        if (!target) {
          if (previous && initialViewpoint) openViewpoint(initialViewpoint);
          else if (previous) openAddressTarget();
          return;
        }
        const bounds = map.getBounds();
        const position = asLatLng(target.coordinates);
        if (bounds && !bounds.contains(position)) map.panTo(position);
        const viewpoint = doorViewpoint(target);
        if (viewpoint) {
          openViewpoint(viewpoint);
          return;
        }
        const frontagePath = target.frontagePath ?? row?.frontagePath;
        if (!target.roadPoint || !frontagePath) {
          request += 1;
          unavailable('请在小地图上点这户门前的蓝线，街景会朝向这户。');
          return;
        }
        void findNearby(asLatLng(target.roadPoint), 25, { roadPoint: target.roadPoint, frontagePath });
      };

      listeners.push(map.addListener('click', ({ latLng }) => {
        if (authFailed || !latLng) return;
        const point = latLng.toJSON();
        const inside = boundary && poly.containsLocation(latLng, boundary);
        if (pickEntrance(point, inside)) return;
        const nearby = boundaryPath && projectOnPath([point.lng, point.lat], boundaryPath);
        if (!boundary || inside || nearby?.distance <= NEARBY_ROAD_METERS) {
          void findNearby(point, 25, { manual: true });
        } else {
          request += 1;
          const message = '请点击选区附近的蓝线。';
          if (!visible || pendingAim) unavailable(message);
          else setStatus({ message });
        }
      }));
      goToPano.current = (pano) => {
        if (authFailed || !visible || pendingAim) return;
        request += 1;
        showPano(pano);
      };
      disposeMap = () => {
        map.data.remove(camera);
        map.data.remove(draftPin);
        coverage.setMap(null);
        boundary?.setMap(null);
        houses?.remove();
        addressOverlay?.remove();
        sdk.event.clearInstanceListeners(map);
        if (viewer) sdk.event.clearInstanceListeners(viewer);
      };
      const target = initialHouse();
      if (target) goToHouse.current(target);
      else if (initialViewpoint) openViewpoint(initialViewpoint);
      else openAddressTarget();
    }

    show().catch((error) => {
      if (!closed && !authFailed) setStatus({ message: error.message || 'Google 街景加载失败。', setupError: true });
    });
    return () => {
      closed = true;
      window.removeEventListener(GOOGLE_AUTH_ERROR, authError);
      goToPano.current = null;
      lookAtTarget.current = null;
      goToHouse.current = null;
      updateHouseOverlays.current = null;
      readViewpoint.current = null;
      showEntranceDraft.current = null;
      listeners.forEach((listener) => listener.remove());
      viewer?.setVisible(false);
      disposeMap?.();
      mapContainer.replaceChildren();
      panoramaContainer.replaceChildren();
    };
  }, [apiKey, geometry, initialViewpoint, addressTarget, onLocationChange, photoLabel]);

  useLayoutEffect(() => {
    updateHouseOverlays.current?.(streetRow);
  }, [streetRow]);

  useLayoutEffect(() => {
    goToHouse.current?.(house);
  }, [house]);

  useLayoutEffect(() => {
    showEntranceDraft.current?.(entranceDraft);
  }, [entranceDraft]);

  function beginEntranceReview() {
    const viewpoint = readViewpoint.current?.();
    if (viewpoint) setEntranceDraft({ pano: viewpoint.pano, coordinates: house?.streetEntrance?.coordinates });
  }

  async function savePhotoView() {
    const viewpoint = readViewpoint.current?.();
    if (!viewpoint || cameraSave?.busy) return;
    setCameraSave({ busy: true });
    try {
      await onSavePhotoView(viewpoint);
      setCameraSave({ message: '已保存这个门面的街景视角。' });
    } catch (error) {
      setCameraSave({ message: error.message });
    }
  }

  async function saveEntrance(event) {
    event.preventDefault();
    if (entranceSavePending.current || !entranceDraft?.coordinates) return;
    const number = new FormData(event.currentTarget).get('door-number').trim().toUpperCase();
    const viewpoint = readViewpoint.current?.();
    if (viewpoint?.pano !== entranceDraft.pano) {
      setEntranceDraft({ ...entranceDraft, error: '拍摄点已切换。请回到能看清门牌的街景后重新核对。' });
      return;
    }
    entranceSavePending.current = true;
    setSavingEntrance(true);
    try {
      const error = await streetRow.onVerifyEntrance(house.id, number, entranceDraft.coordinates, viewpoint);
      setEntranceDraft((previous) => previous === entranceDraft ? (error ? { ...previous, error } : null) : previous);
    } catch {
      setEntranceDraft((previous) => previous === entranceDraft ? { ...previous, error: '保存门口失败，请重试。' } : previous);
    } finally {
      entranceSavePending.current = false;
      setSavingEntrance(false);
    }
  }

  const savedDirection = initialViewpoint && heading !== null
    ? Math.abs((heading - initialViewpoint.heading + 540) % 360 - 180) <= 25 : false;
  const houseStatuses = !candidateMode && streetRow?.houses.length ? NUMBER_STATUS_GROUPS.map((group) => ({
    ...group, count: streetRow.houses.filter(({ state }) => group.states.includes(state)).length,
  })).filter(({ count }) => count > 0) : [];

  return (
    <div className="street-explorer">
      <aside className="street-explorer-sidebar" aria-label="街景点浏览">
        <div className="street-explorer-heading">
          {houseStatuses.length ? (
            <ul className="street-number-summary" aria-label="选区门牌状态">
              {houseStatuses.map(({ key, count, label, symbol }) => (
                <li key={key} data-status={key}>
                  {symbol ? <span aria-hidden="true">{symbol}</span> : null}
                  <strong>{count}</strong><span>户{label}</span>
                </li>
              ))}
            </ul>
          ) : <h3>街景覆盖</h3>}
          <p>{candidateMode ? '切换候选建筑可查看正对它的街景。'
            : houseStatuses.length ? '点门牌看街景，点蓝线换拍摄点。'
            : geometry.path ? '点选区附近的蓝线换街景点。' : '点地图上的蓝线换街景点。'}</p>
        </div>
        <div className="street-coverage-map" data-address-target={addressTarget ? true : undefined}>
          <div ref={mapHost} className="street-coverage-canvas" role="region" aria-label="街景覆盖地图"
            data-picking-entrance={entranceDraft ? true : undefined} />
          <div className="street-compass" role="group" aria-label="地图指南针，北在上方">
            <div className="street-compass-rose" aria-hidden="true">
              <span>北</span><span>西</span><span>东</span><span>南</span>
              {heading !== null ? <ArrowUpIcon weight="bold" size={19} style={{ transform: `rotate(${heading}deg)` }} /> : null}
            </div>
            {heading !== null ? <p className="street-compass-heading">朝{directionLabel(heading)} {heading}°</p> : null}
          </div>
        </div>
        <section className="street-explorer-points" aria-labelledby={entranceDraft ? undefined : 'street-points-title'}
          aria-label={entranceDraft ? '门口与门牌核对' : undefined}>
          {house || addressTarget ? <p className="street-target"
            data-verified={(house ? house.streetEntrance : addressTarget.verified) ? true : undefined} aria-live="polite">
            <strong>{house?.label ?? `${addressTarget.houseNumber} 号`}</strong>
            <span>{house ? (house.state === 'inferred' ? '按门牌顺序推算' : house.statusLabel)
              : addressTarget.verified ? '已核对门口' : '门口位置待核对'}</span>
          </p> : null}
          {current ? <p className="street-current" aria-live="polite">
            {current.sameFacade ? (savedDirection ? `${photoLabel} · 与门牌照片一致` : `${photoLabel} · 可回到照片视角`) : `拍摄点 · ${current.name || `${current.point.lat.toFixed(5)}, ${current.point.lng.toFixed(5)}`}`}
          </p> : null}
          {entranceDraft && house ? (
            <form className="street-entrance-form" onSubmit={saveEntrance}>
              <p role="status">{entranceDraft.coordinates
                ? entranceDraft.coordinates === house.streetEntrance?.coordinates
                  ? '沿用上次核对的门口。可在卫星图上重新选点。' : '已选门口。请输入街景里看清的实物门牌。'
                : '在卫星图上点这户实际的门口。'}</p>
              <label>实物门牌<input name="door-number" required maxLength={9} autoComplete="off" disabled={savingEntrance} /></label>
              {entranceDraft.error ? <p className="address-error" role="alert">{entranceDraft.error}</p> : null}
              <div className="street-entrance-actions">
                <button type="submit" className="button compact button-primary" disabled={!entranceDraft.coordinates || savingEntrance}>
                  {savingEntrance ? '正在保存…' : '确认门牌和门口'}
                </button>
                <button type="button" className="button compact" disabled={savingEntrance} onClick={() => setEntranceDraft(null)}>取消</button>
              </div>
            </form>
          ) : (
            <>
              {current && (house || geometry.path || initialViewpoint || addressTarget) ? <div className="street-entrance-actions street-face-selection">
                <button type="button" className="button compact" onClick={() => lookAtTarget.current?.()}>
                  {house?.streetEntrance ? '回到已核对门口' : house ? (candidateMode ? '朝向当前建筑' : '朝向这户')
                    : initialViewpoint ? (suggestedView ? '回到建议视角' : reviewedStreet || !initialViewpoint.pano ? '回到已核对街景' : '回到照片视角')
                      : addressTarget?.verified ? '朝向已核对门口' : addressTarget ? '朝向地址点' : '朝向选区'}
                </button>
                {onSavePhotoView && !current.sameFacade ? (
                  <button type="button" className="button compact" disabled={cameraSave?.busy} onClick={savePhotoView}>
                    {cameraSave?.busy ? '保存中…' : '保存与照片一致的视角'}
                  </button>
                ) : null}
                {house && streetRow?.onVerifyEntrance && geometry.path ? (
                  <button type="button" className="button compact" onClick={beginEntranceReview}>
                    {house.streetEntrance ? '重新核对' : '核对实物门牌'}
                  </button>
                ) : null}
              </div> : null}
              {cameraSave?.message ? <p role="status">{cameraSave.message}</p> : null}
              <h3 id="street-points-title">相邻街景点</h3>
              {links.length ? (
                <ul>
                  {links.map((link) => (
                    <li key={link.pano}>
                      <button type="button" className="button compact" onClick={() => goToPano.current?.(link.pano)}>{linkLabel(link)}</button>
                    </li>
                  ))}
                </ul>
              ) : <p>{current ? '当前暂无相邻点。' : '打开街景后显示可前往的相邻点。'}</p>}
            </>
          )}
        </section>
      </aside>
      <div className="google-viewport">
        <div ref={panoramaHost} className="google-map-host" data-loading={status.loading || undefined} role="region" aria-label="Google 街景全景" />
        {status.message ? (
          <div className="google-status" role={status.setupError ? 'alert' : 'status'}>
            <p>{status.message}</p>
            {status.setupError ? <button type="button" className="button compact" onClick={onChangeKey}>检查或更换密钥</button> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
