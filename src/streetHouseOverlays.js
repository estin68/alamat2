export function attachStreetHouses(map, { Data, OverlayView }, { houses, footprints }, onSelect, restoreFocusId) {
  const roofs = new Data({ map });
  roofs.addGeoJson({ type: 'FeatureCollection', features: footprints });
  const confirmedHouseIds = new Set(houses.filter(({ state }) => state === 'confirmed').map(({ id }) => id));

  const labels = document.createElement('div');
  labels.className = 'street-house-labels';
  const markers = houses.map(({ coordinates: [lng, lat], id, badge, label, state, statusLabel, streetEntrance, offset, addressTarget }, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'street-house-marker';
    button.textContent = badge;
    button.dataset.state = state;
    button.title = `${label} · ${statusLabel}`;
    button.setAttribute('aria-label', button.title);
    if (addressTarget) button.dataset.addressTarget = 'true';
    if (streetEntrance) {
      button.dataset.entrance = 'true';
      button.dataset.offset = 'below';
    } else if (offset) {
      button.dataset.offset = offset;
    } else if (houses.length >= 8) {
      button.dataset.offset = index % 2 ? 'below' : 'above';
    }
    button.addEventListener('click', () => onSelect(id));
    OverlayView.preventMapHitsFrom(button);
    labels.append(button);
    return { id, button, position: { lat, lng } };
  });

  const layer = new OverlayView();
  layer.onAdd = () => layer.getPanes().overlayMouseTarget.append(labels);
  layer.draw = () => {
    const projection = layer.getProjection();
    const bounds = map.getBounds();
    for (const { button, position } of markers) {
      const pixel = bounds?.contains(position) ? projection.fromLatLngToDivPixel(position) : null;
      button.hidden = !pixel;
      if (pixel) {
        button.style.left = `${pixel.x}px`;
        button.style.top = `${pixel.y}px`;
      }
    }
    if (restoreFocusId) {
      const marker = markers.find(({ id }) => id === restoreFocusId);
      if (marker && !marker.button.hidden && document.activeElement === document.body) marker.button.focus({ preventScroll: true });
      restoreFocusId = null;
    }
  };
  layer.onRemove = () => labels.remove();

  function select(id) {
    for (const marker of markers) marker.button.setAttribute('aria-pressed', String(marker.id === id));
    roofs.setStyle((feature) => {
      const houseId = feature.getProperty('houseId');
      const active = houseId === id;
      const confirmed = confirmedHouseIds.has(houseId);
      const addressTarget = feature.getProperty('addressTarget');
      const color = confirmed ? '#137346' : feature.getProperty('estimated') ? '#9d6228' : '#12674f';
      return {
        clickable: false, zIndex: active ? 2 : 1,
        strokeColor: active ? '#a96c16' : color, strokeWeight: active ? 3 : confirmed || addressTarget ? 2 : 1,
        fillColor: confirmed ? '#27a965' : active ? '#ffc75c' : color,
        fillOpacity: confirmed ? 0.6 : active ? 0.42 : addressTarget ? 0.24 : 0.14,
      };
    });
  }

  select();
  layer.setMap(map);
  return {
    select,
    focusedHouse() {
      return markers.find(({ button }) => button === document.activeElement)?.id;
    },
    remove() {
      layer.setMap(null);
      roofs.setMap(null);
    },
  };
}
