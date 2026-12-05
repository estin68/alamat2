"use strict";

const screen = document.getElementById("screen");
const scanAction = document.getElementById("scan-action");
const scanStatus = document.getElementById("scan-status");
const scanBoard = screen.querySelector(".scanboard");
const scanImage = scanBoard.querySelector("img");
const scanResult = document.getElementById("scan-result");
const isBrowserMock = !riderBackend;
const sampleKey = "alamat.rider.demo-sample.v1";
let waybill;
let session;
let expiryTimer;
let activeClaim;

function clearClaim() {
  session?.abort();
  session = null;
  clearTimeout(expiryTimer);
  activeClaim = null;
}

function setScanAction(action, label) {
  scanAction.hidden = !action;
  scanAction.dataset.action = action;
  scanAction.textContent = label;
  scanAction.removeAttribute("aria-disabled");
}

function renderResult(state, status, content) {
  const restoreFocus = scanResult.contains(document.activeElement);
  // Preserve the scroll range when a result closes while the rider is reading it.
  scanResult.style.minBlockSize = window.scrollY ? `${scanResult.offsetHeight}px` : "";
  document.body.dataset.screen = state;
  scanStatus.textContent = status;
  scanResult.innerHTML = content;
  if (restoreFocus) {
    const heading = scanResult.querySelector(".result-title");
    if (heading) heading.tabIndex = -1;
    (heading ?? scanAction).focus({ preventScroll: true });
  }
}

function selectWaybill() {
  const params = new URLSearchParams(location.hash.slice(1));
  const shop = params.get("shop");
  const order = params.get("receipt");
  if (shop !== null || order !== null) {
    if (!Object.hasOwn(stores, shop) || !order) return null;
    const receipt = read(sessionStorage, merchantSessionKey(shop), null)?.receipt;
    if (receipt?.order !== order || !riderTokenPattern.test(receipt.token)) return null;
    return { token: receipt.token, label: `Order ${receipt.order}`, reference: receipt.order, sender: stores[shop].name };
  }
  if (!isBrowserMock) return null;

  let token = sessionStorage.getItem(sampleKey);
  if (!token || !isSamplePass(token)) {
    token = samplePassPrefix + uid();
    sessionStorage.setItem(sampleKey, token);
  }
  return { token, label: "Sample waybill", reference: "Sample pass", sender: "Alamat demo" };
}

function waybillCard({ destination = "Delivery details locked", detail = "", photoStatus = "Locked" } = {}) {
  return `<section class="waybill" aria-labelledby="waybill-title">
    <h3 class="waybill-masthead" id="waybill-title"><span>Alamat delivery waybill</span>
      <img src="waybill-design.png" alt="" width="1024" height="1536">
    </h3>
    <div class="waybill-fields">
      <dl class="waybill-meta">
        <div class="waybill-reference"><dt>Waybill ref</dt><dd>${escapeText(waybill.reference)}</dd></div>
        <div><dt>From</dt><dd>${escapeText(waybill.sender)}</dd></div>
      </dl>
      <div class="waybill-destination">
        <p class="waybill-caption">Deliver to</p>
        <h4 class="result-title">${escapeText(destination)}</h4>
        ${detail ? `<p class="waybill-directions">${escapeText(detail)}</p>` : ""}
      </div>
      <dl class="waybill-privacy">
        <div><dt>Full address</dt><dd>Hidden</dd></div>
        <div><dt>Phone number</dt><dd>Hidden</dd></div>
        <div class="waybill-photo-status"><dt>Door-front photo</dt><dd>${photoStatus}</dd></div>
      </dl>
    </div>
  </section>`;
}

function showScanner() {
  const scanLabel = isSamplePass(waybill.token) ? "Scan demo QR" : "Scan waybill QR";
  setScanAction("scan", scanLabel);
  renderResult("scan", "Ready to scan", waybillCard());
}

function startWaybillScan() {
  if (!waybill || session) return;
  clearClaim();
  scanAction.setAttribute("aria-disabled", "true");
  renderResult("scanning", "Reading the QR…", waybillCard());
  session = new AbortController();
  const { signal } = session;
  const delay = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 950;
  const timer = setTimeout(async () => {
    try {
      const token = await decodeRiderQR(scanImage, signal);
      if (signal.aborted) return;
      if (token !== waybill.token) throw new Error("Unreadable waybill QR");
      await claim(token, signal);
    } catch {
      if (!signal.aborted) showScanError("Couldn’t read the QR", "Try scanning the waybill again.");
    }
  }, delay);
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
}

function showClosed(state, title, message) {
  clearClaim();
  setScanAction(isBrowserMock ? "new-waybill" : "", "New demo waybill");
  renderResult(state, state === "used" ? "Already used" : "Unavailable",
    `<div class="endcard"><h3 class="result-title">${title}</h3><p>${message}</p></div>`);
}

function showScanError(title, message) {
  clearClaim();
  setScanAction("scan", "Try again");
  renderResult("error", "Scan failed", `<div class="endcard"><h3 class="result-title">${title}</h3><p>${message}</p></div>`);
}

function showUsed() {
  showClosed("used", "Waybill already used", "This QR already opened its one-time delivery pass.");
}

function showInvalid() {
  showClosed("invalid", "Waybill unavailable", "An active waybill is required to open delivery details.");
}

function showStorageError() {
  showClosed("error", "Couldn’t open the rider demo", "Allow browser storage for this site and try again.");
}

function startNewWaybill() {
  try {
    sessionStorage.removeItem(sampleKey);
    history.replaceState(null, "", location.pathname);
    restore();
  } catch {
    showStorageError();
  }
}

function mapDiagram() {
  return `<svg class="map" viewBox="0 0 360 175" role="img" aria-label="Schematic approach along Lorong Laman Contoh to gate 28A">
    <rect width="360" height="175" fill="#e6eddd"/>
    <path d="M0 140H360M105 175V0M0 60H360" fill="none" stroke="#fff" stroke-width="17"/>
    <path d="M20 140H105V60H258" fill="none" stroke="#087467" stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/>
    <circle cx="20" cy="140" r="7" fill="#123b35"/>
    <circle cx="258" cy="60" r="9" fill="#154a43" stroke="#fff" stroke-width="3"/>
    <text x="256" y="37" fill="#173c35" font-size="16" font-weight="bold">28A</text>
    <text x="116" y="87" fill="#214d3d" font-size="14">Lorong Laman Contoh</text>
  </svg>`;
}

function streetViewFigure(photo) {
  const number = escapeText(photo.houseNumber);
  return `<figure class="card street-view">
    <div class="street-view-frame is-zoomed" style="--view-x: ${-photo.centerX}%; --view-y: ${-photo.centerY}%; --view-scale: ${photo.zoom}">
      <img src=".addresses/${escapeText(photo.image)}" width="${photo.width}" height="${photo.height}"
        alt="Google Street View of house ${number}, with the number on the left gatepost">
    </div>
    <figcaption><strong>House number ${number}</strong>
      <div class="street-view-actions">${button("Show full view", "street-view", "secondary")}
        <a href="${escapeText(photo.source)}" target="_blank" rel="noopener noreferrer">Google Maps Street View</a>
      </div>
    </figcaption>
  </figure>`;
}

function toggleStreetView(control) {
  const frame = control.closest(".street-view").querySelector(".street-view-frame");
  const zoomed = frame.classList.toggle("is-zoomed");
  control.textContent = zoomed ? "Show full view" : "Zoom to number";
}

function showMockDelivery(record) {
  const { waypoint, streetView } = record;
  const gateShared = record.gateFixture && !waypoint;
  const photoShared = Boolean(waypoint && streetView);
  let destination = "Location hidden";
  let detail = "";
  let evidence = "";
  if (waypoint) {
    destination = waypoint.area;
    const coordinates = `${waypoint.latitude}, ${waypoint.longitude}`;
    const maps = new URL("https://www.google.com/maps/search/");
    maps.search = new URLSearchParams({ api: "1", query: coordinates });
    evidence = `<section class="card waypoint" aria-labelledby="waypoint-title">
      <h4 id="waypoint-title">Approved map pin</h4>
      <p>Street View waypoint for this demo</p>
      <p class="coordinates">${coordinates}</p>
      <a class="secondary" href="${escapeText(maps.href)}" target="_blank" rel="noopener noreferrer">Open pin in Google Maps</a>
    </section>`;
  } else if (gateShared) {
    destination = "Gate 28A";
    detail = "Approach from Lorong Laman Contoh.";
    evidence = `<figure class="card">${mapDiagram()}
      <figcaption><strong>Entrance map</strong>Simulated approach to the side gate</figcaption></figure>`;
  }
  const deliveryAction = gateShared ? button("Start route (simulated)", "route", "secondary") :
    record.sample && waypoint ? button("Mark as delivered", "delivered", "secondary") : "";
  setScanAction("scan", "Scan same QR again");
  renderResult("delivery", "Scan accepted", `<div class="detail-grid waybill-details">
      ${waybillCard({ destination, detail, photoStatus: photoShared ? "Shared" : "Hidden" })}
      ${photoShared ? streetViewFigure(streetView) : ""}
      ${evidence}
    </div>
    ${deliveryAction ? `<div class="actions">${deliveryAction}</div>` : ""}`);
}

function showSimulatedRoute() {
  if (!activeClaim?.gateFixture) return;
  // Keep the same claim's expiry and revocation watch while replacing its view.
  renderResult("route", "Scan accepted", `<div class="page-heading"><span class="eyebrow">Simulated route</span>
    <h3 class="result-title">Route to gate 28A</h3></div>
    <div class="detail-grid"><figure class="card">${mapDiagram()}<figcaption>Fictional route diagram</figcaption></figure>
      <ol class="card steps"><li>Turn onto <strong>Lorong Laman Contoh</strong>.</li>
        <li>Stop at the side gate marked <strong>28A</strong>.</li></ol></div>
    ${activeClaim.sample ? `<div class="actions">${button("Mark as delivered", "delivered")}</div>` : ""}`);
}

function finishDemoDelivery() {
  if (!activeClaim?.sample || !["route", "delivery"].includes(document.body.dataset.screen)) return;
  const { key } = activeClaim;
  try {
    const record = read(localStorage, key, null);
    if (record?.status !== "used" || !(record.expiresAt > Date.now())) {
      showInvalid();
      return;
    }
    localStorage.setItem(key, JSON.stringify({ status: "delivered", expiresAt: record.expiresAt }));
  } catch {
    showInvalid();
    return;
  }
  clearClaim();
  renderResult("delivered", "Delivered", `<div class="endcard">
    <h3 class="result-title">Order delivered</h3><p>The sample order is complete. Its pass has been used.</p></div>`);
}

function showBackendDelivery(result) {
  setScanAction("scan", "Scan same QR again");
  renderResult("delivery", "Scan accepted", '<div class="page-heading"><h3 class="result-title">Delivery details</h3></div>');
  const heading = scanResult.querySelector(".page-heading");
  if (result.gateLabel) heading.querySelector(".result-title").textContent = result.gateLabel;
  if (result.approach) {
    const directions = document.createElement("p");
    directions.textContent = result.approach;
    heading.append(directions);
  }
  if (/^data:image\/(jpeg|webp|png);base64,[A-Za-z0-9+/]+=*$/.test(result.photoDataUrl)) {
    const img = document.createElement("img");
    img.className = "gatephoto approved-photo";
    img.alt = "Approved door-front photo";
    img.src = result.photoDataUrl;
    heading.after(img);
  }
  const { latitude, longitude } = result.verifiedEntrance || {};
  if (Number.isFinite(latitude) && Math.abs(latitude) <= 90 &&
      Number.isFinite(longitude) && Math.abs(longitude) <= 180) {
    const pin = document.createElement("p");
    const label = document.createElement("strong");
    label.textContent = "Verified entrance pin";
    pin.append(label, document.createElement("br"), `Latitude ${latitude} · Longitude ${longitude}`);
    heading.append(pin);
    const maps = new URL("https://www.google.com/maps/dir/");
    maps.search = new URLSearchParams({ api: "1", destination: latitude + "," + longitude, dir_action: "navigate" });
    const link = document.createElement("a");
    link.className = "primary";
    link.href = maps.href;
    link.rel = "noreferrer noopener";
    link.textContent = "Start route in Google Maps";
    const actions = document.createElement("div");
    actions.className = "actions";
    actions.append(link);
    scanResult.append(actions);
    const notice = document.createElement("p");
    notice.textContent = "Starting the route shares this entrance with Google Maps.";
    heading.append(notice);
  }
}

function expireAt(expiresAt) {
  if (!Number.isFinite(expiresAt)) return;
  const remaining = expiresAt - Date.now();
  if (remaining <= 0) showInvalid();
  else expiryTimer = setTimeout(() => expireAt(expiresAt), Math.min(remaining, 2147483647));
}

async function claim(token, signal) {
  // Remember the attempt alongside the receipt reference so reloads restore the closed pass.
  history.replaceState({ riderAttempted: true }, "");
  scanStatus.textContent = "Checking the waybill…";
  try {
    let result = await claimRiderPass(token, signal);
    if (signal.aborted) return;
    if (result?.status === "used") {
      showUsed();
      return;
    }
    if (result?.status !== "claimed" || (result.expiresAt != null && result.expiresAt <= Date.now())) {
      showInvalid();
      return;
    }
    if (isBrowserMock) {
      if (result.sample) {
        const temiang = await loadTemiangRiderDemo(signal);
        if (signal.aborted) return;
        if (temiang) result = { ...result, ...temiang, gateFixture: false };
      }
      showMockDelivery(result);
      activeClaim = { key: riderMockPrefix + token, gateFixture: result.gateFixture && !result.waypoint, sample: result.sample };
    } else {
      showBackendDelivery(result);
    }
    session = null;
    expireAt(result.expiresAt);
  } catch {
    if (signal.aborted) return;
    showScanError("Couldn’t check the pass",
      isBrowserMock ? "Allow browser storage for this site and try again." : "Check your connection and try again.");
  }
}

screen.addEventListener("click", event => {
  const control = event.target.closest("button");
  if (control?.getAttribute("aria-disabled") === "true") return;
  switch (control?.dataset.action) {
    case "scan": startWaybillScan(); break;
    case "new-waybill": startNewWaybill(); break;
    case "delivered": finishDemoDelivery(); break;
    case "route": showSimulatedRoute(); break;
    case "street-view": toggleStreetView(control); break;
  }
});
scanResult.addEventListener("error", event => {
  if (!event.target.matches?.("img")) return;
  const figure = event.target.closest("figure");
  if (figure?.matches(".street-view")) {
    const frame = figure.querySelector(".street-view-frame");
    frame.classList.remove("is-zoomed");
    frame.textContent = "Street View photo unavailable.";
    figure.querySelector('[data-action="street-view"]').hidden = true;
  } else {
    (figure || event.target).remove();
  }
}, true);

function restore() {
  clearClaim();
  scanResult.style.minBlockSize = "";
  scanResult.replaceChildren();
  waybill = null;
  scanBoard.hidden = true;
  scanImage.removeAttribute("src");
  try {
    const source = selectWaybill();
    if (!source) {
      showClosed("invalid", "Waybill unavailable", "Open the rider demo from the receipt in the tab where the order was placed.");
      return;
    }
    if (typeof qrcode !== "function" || typeof jsQR !== "function") {
      setScanAction("", "");
      renderResult("error", "Unavailable", '<div class="endcard"><h3 class="result-title">Scanner unavailable</h3><p>Reload the page to load the QR scanner.</p></div>');
      return;
    }
    const qr = qrcode(0, "M");
    qr.addData(source.token, "Byte");
    qr.make();
    waybill = source;
    scanImage.src = qr.createDataURL(6, 24);
    scanBoard.querySelector("figcaption").textContent = waybill.label;
    scanBoard.hidden = false;
    if (history.state?.riderAttempted && isBrowserMock &&
        isUsedRiderRecord(read(localStorage, riderMockPrefix + waybill.token, null))) {
      showUsed();
    } else {
      showScanner();
    }
  } catch {
    showStorageError();
  }
}
window.addEventListener("pagehide", () => {
  clearClaim();
  scanResult.replaceChildren();
});
window.addEventListener("pageshow", event => { if (event.persisted) restore(); });
window.addEventListener("popstate", restore);
window.addEventListener("hashchange", restore);
window.addEventListener("storage", event => {
  if (activeClaim && (event.key === activeClaim.key || event.key === null)) showInvalid();
});
if (!isBrowserMock) document.getElementById("provider-label").textContent = "Rider delivery";
restore();
