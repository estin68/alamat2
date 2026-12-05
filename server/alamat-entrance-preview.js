/* First-party entrance preview, shared by the homepage and resident pages. */
window.renderAlamatEntrance = function (panel, preview) {
  panel.replaceChildren();
  panel.hidden = !preview?.address;
  if (panel.hidden) return;

  const { houseNumber, street, locality, postcode } = preview.address;
  const title = document.createElement('h2');
  title.textContent = preview.streetOnly ? street : 'Entrance ' + houseNumber;
  const address = document.createElement('p');
  address.textContent = [houseNumber + ' ' + street, locality, postcode].join(', ');
  const note = document.createElement('p');
  note.className = 'entrance-note';
  note.textContent = preview.note || (preview.streetOnly
    ? 'Upload a clear photo of the gate and house number, or mark the entrance on the map.'
    : 'No entrance photo available for preview.');
  panel.append(title, address, note);

  const url = preview.image?.url;
  if (preview.image?.kind !== 'photo' || !/^\/v1\/claim\/entrance-media\/[A-Za-z0-9_-]{1,80}$/.test(url)) return;

  const photo = document.createElement('img');
  photo.alt = 'Verified entrance at ' + houseNumber + ' ' + street;
  photo.hidden = true;
  note.textContent = 'Loading entrance photo…';
  photo.addEventListener('load', () => {
    if (!panel.contains(photo)) return;
    photo.hidden = false;
    note.textContent = 'Verified entrance photo';
  });
  photo.addEventListener('error', () => {
    if (!panel.contains(photo)) return;
    photo.remove();
    note.textContent = 'No entrance photo available for preview.';
  });
  panel.prepend(photo);
  photo.src = url;
};
