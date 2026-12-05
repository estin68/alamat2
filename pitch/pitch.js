const deck = document.querySelector('.deck');
const slides = [...document.querySelectorAll('.slide')];
const slideLinks = [...document.querySelectorAll('.slide-nav a')];
const count = document.querySelector('#slide-count');
const previous = document.querySelector('#previous-slide');
const next = document.querySelector('#next-slide');
const fullscreen = document.querySelector('.fullscreen');
const deckLabel = document.querySelector('#deck-label');
const headerStartDemo = document.querySelector('#header-start-demo');

let currentSlide = 0;

function showSlideFromHash() {
  const requestedIndex = slides.findIndex((slide) => location.hash === '#' + slide.id);
  currentSlide = Math.max(0, requestedIndex);
  slides.forEach((slide, index) => {
    slide.hidden = index !== currentSlide;
    if (index === currentSlide) {
      slideLinks[index].setAttribute('aria-current', 'page');
    } else {
      slideLinks[index].removeAttribute('aria-current');
    }
  });

  const formatPage = (page) => String(page).padStart(2, '0');
  count.textContent = formatPage(currentSlide + 1) + ' / ' + formatPage(slides.length);
  previous.disabled = currentSlide === 0;
  next.disabled = currentSlide === slides.length - 1;
}

function goToSlide(index) {
  if (index >= 0 && index < slides.length && index !== currentSlide) {
    location.hash = slides[index].id;
  }
}

async function toggleFullscreen() {
  if (document.fullscreenElement) {
    await document.exitFullscreen();
  } else {
    await deck.requestFullscreen();
  }
}

function requestFullscreen() {
  toggleFullscreen().catch(() => {
    fullscreen.title = '此浏览器窗口暂时无法进入全屏';
  });
}

fullscreen.hidden = !document.fullscreenEnabled;
fullscreen.addEventListener('click', requestFullscreen);
document.addEventListener('fullscreenchange', () => {
  const label = document.fullscreenElement ? '退出全屏' : '进入全屏';
  fullscreen.setAttribute('aria-label', label);
  fullscreen.title = label + '（F）';
});

previous.addEventListener('click', () => goToSlide(currentSlide - 1));
next.addEventListener('click', () => goToSlide(currentSlide + 1));
window.addEventListener('hashchange', showSlideFromHash);

document.addEventListener('keydown', (event) => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.target.closest?.('dialog[open], input, select, textarea') || event.target.isContentEditable) return;

  switch (event.key) {
    case 'ArrowLeft':
      event.preventDefault();
      goToSlide(currentSlide - 1);
      break;
    case 'ArrowRight':
      event.preventDefault();
      goToSlide(currentSlide + 1);
      break;
    case 'Home':
      event.preventDefault();
      goToSlide(0);
      break;
    case 'End':
      event.preventDefault();
      goToSlide(slides.length - 1);
      break;
    case 'f':
    case 'F':
      if (!fullscreen.hidden) requestFullscreen();
      break;
  }
});

const steps = [...document.querySelectorAll('[data-demo-step]')];
const panels = [...document.querySelectorAll('[data-demo-panel]')];
const saveFeedback = document.querySelector('#save-feedback');
const confirmAddress = document.querySelector('#confirm-address');
const reuseAddress = document.querySelector('#reuse-address');
const reuseFeedback = document.querySelector('#reuse-feedback');
const savedOffer = document.querySelector('#saved-offer');
const addressPlaceholder = document.querySelector('#address-placeholder');
const filledAddress = document.querySelector('#filled-address');
const firstCheckout = document.querySelector('#first-checkout');
const checkoutNoEvidence = document.querySelector('#checkout-no-evidence');
const checkoutWithEvidence = document.querySelector('#checkout-with-evidence');
const checkoutGatePhoto = document.querySelector('#checkout-gate-photo');
const checkoutAddress = document.querySelector('#checkout-address');
const checkoutTitle = document.querySelector('#checkout-title');
const firstOrderSummary = document.querySelector('#first-order-summary');
const checkoutOrderNumber = document.querySelector('#checkout-order-number');
const checkoutAddressCode = document.querySelector('#checkout-address-code');
const buyerHeadline = document.querySelector('#buyer-headline');
const driverHeadline = document.querySelector('#driver-headline');
const demoEyebrow = document.querySelector('#demo-eyebrow');
const driverEmpty = document.querySelector('#driver-empty');
const qrTask = document.querySelector('#qr-task');
const deliveryCard = document.querySelector('#delivery-card');
const deliveryExpired = document.querySelector('#delivery-expired');
const placeOrder = document.querySelector('#place-order');
const shareOptions = document.querySelector('#share-options');
const handoffMode = document.querySelector('#handoff-mode');
const reuseAddressText = document.querySelector('#reuse-address-text');
const qrImage = document.querySelector('#delivery-qr-image');
const qrLink = document.querySelector('#delivery-qr-link');
const claimedDetails = document.querySelector('#claimed-details');
const deliveryFeedback = document.querySelector('#delivery-feedback');
const previewQr = document.querySelector('#preview-qr');
const retryQr = document.querySelector('#retry-qr');

const checkSlide = document.querySelector('#check');
const investigationForm = document.querySelector('#investigation-form');
const houseNumber = document.querySelector('#order-house-number');
const missingPhoto = document.querySelector('#missing-photo');
const investigationSubmit = document.querySelector('#investigation-submit');
const investigationStatus = document.querySelector('#investigation-status');
const investigationContinue = document.querySelector('#investigation-continue');
const evidenceCards = [...document.querySelectorAll('.evidence-card')];

const merchantSteps = [...document.querySelectorAll('[data-merchant-step]')];
const merchantPanels = [...document.querySelectorAll('[data-merchant-panel]')];
const merchantReceipt = document.querySelector('#merchant-receipt');
const merchantOrderNumber = document.querySelector('#merchant-order-number');
const merchantAddressCode = document.querySelector('#merchant-address-code');

let demoStarted = false;
let merchantStage = 0;
let investigation = null;
let firstOrder = null;
let hasUsedAddress = false;
let deliveryShare = null;
let claimOutcome = null;
let demoRun = 0;

function focusPanelHeading(panel) {
  const heading = panel.querySelector('h3:not([hidden] h3), h2') ?? panel.querySelector('.shop-bar strong');
  heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
}

function openDemoSlide(id, panel) {
  if (location.hash === '#' + id) {
    focusPanelHeading(panel);
    return;
  }
  window.addEventListener('hashchange', () => focusPanelHeading(panel), { once: true });
  location.hash = id;
}

function renderMerchant(moveFocus = false) {
  const pluginOrder = firstOrder?.fromPlugin ? firstOrder : null;
  const panelIndex = pluginOrder ? merchantPanels.length - 1 : merchantStage;
  merchantSteps.forEach((step, index) => {
    step.toggleAttribute('data-complete', index < merchantStage);
    if (index === merchantStage) {
      step.setAttribute('aria-current', 'step');
    } else {
      step.removeAttribute('aria-current');
    }
  });
  merchantPanels.forEach((panel, index) => { panel.hidden = index !== panelIndex; });
  merchantReceipt.toggleAttribute('data-issued', pluginOrder !== null);
  merchantOrderNumber.textContent = pluginOrder?.id ?? '等待测试单';
  merchantAddressCode.textContent = pluginOrder?.code ?? '—';

  if (moveFocus) focusPanelHeading(merchantPanels[panelIndex]);
}

function renderClaim() {
  driverEmpty.hidden = deliveryShare !== null;
  qrTask.hidden = deliveryShare === null || claimOutcome !== null;
  deliveryCard.hidden = claimOutcome !== 'claimed';
  deliveryExpired.hidden = claimOutcome !== 'closed';
}

function showStep(index, moveFocus = false) {
  steps.forEach((step, stepIndex) => step.setAttribute('aria-pressed', String(stepIndex === index)));
  panels.forEach((panel, panelIndex) => { panel.hidden = panelIndex !== index; });
  buyerHeadline.hidden = index === 2;
  driverHeadline.hidden = index !== 2;
  demoEyebrow.textContent = index === 2 ? '一次性配送通行证' : '买家演示';

  const candidate = investigation?.candidates.find((item) => item.id === investigation.candidateId);
  checkoutNoEvidence.hidden = Boolean(candidate);
  checkoutWithEvidence.hidden = !candidate;
  if (candidate) {
    checkoutGatePhoto.dataset.side = candidate.id;
    checkoutGatePhoto.setAttribute('aria-label', candidate.gate + '的样例照片');
    checkoutAddress.textContent = `${candidate.number}, Jalan Murni 3`;
  }
  checkoutTitle.textContent = firstOrder ? '门口已确认，地址已保存' : '确认这是你的门';
  firstCheckout.hidden = firstOrder !== null;
  firstOrderSummary.hidden = firstOrder === null;
  checkoutOrderNumber.textContent = firstOrder?.id ?? '';
  checkoutAddressCode.textContent = firstOrder?.code ?? '';

  reuseAddress.disabled = firstOrder === null;
  reuseAddressText.textContent = firstOrder ? `${firstOrder.number}, ${firstOrder.street}` : '';
  savedOffer.hidden = hasUsedAddress;
  addressPlaceholder.hidden = hasUsedAddress;
  filledAddress.hidden = !hasUsedAddress;
  reuseFeedback.textContent = firstOrder ? '' : '先在 A 店保存地址。';
  renderClaim();

  if (moveFocus) focusPanelHeading(panels[index]);
}

function resetDeliveryDemo() {
  demoRun += 1;
  hasUsedAddress = false;
  deliveryShare = null;
  claimOutcome = null;
  claimedDetails.replaceChildren();
  deliveryFeedback.textContent = '';
  confirmAddress.disabled = false;
  placeOrder.disabled = false;
  shareOptions.disabled = false;
  previewQr.disabled = false;
  retryQr.disabled = false;
  shareOptions.querySelectorAll('input:checked').forEach((input) => { input.checked = false; });
  handoffMode.value = 'door';
  qrImage.removeAttribute('src');
  qrLink.removeAttribute('href');
}

function clearAddressRun() {
  investigation = null;
  firstOrder = null;
  saveFeedback.textContent = '';
  resetDeliveryDemo();
  renderMerchant();
  showStep(0);
}

function renderEvidence(message) {
  investigationContinue.hidden = !investigation?.evidenceId;
  investigationSubmit.toggleAttribute('data-secondary', Boolean(investigation?.evidenceId));
  investigationStatus.textContent = message;
  const decisionLabels = {
    matching: '与订单相符，待住户确认',
    conflict: '与订单不符，排除',
    missing: '缺少照片',
    unreadable: '未能可靠读号',
  };
  evidenceCards.forEach((card, index) => {
    const candidate = investigation?.candidates[index];
    card.dataset.state = candidate?.status ?? 'idle';
    card.querySelector('[data-reading]').textContent = candidate
      ? candidate.number ? '读到 ' + candidate.number : '无可用读数'
      : '等待读取';
    card.querySelector('[data-decision]').textContent = candidate ? decisionLabels[candidate.status]
      : index === 0 ? '红棕色铁门' : '深绿色铁门';
  });
}

window.addEventListener('alamat:opening-evidence', ({ detail }) => {
  clearAddressRun();
  investigationForm.reset();
  investigation = detail;
  renderEvidence('找到唯一匹配候选。请住户确认门口。');
  openDemoSlide('check', checkSlide);
});

document.querySelectorAll('[data-start-demo]').forEach((button) => {
  button.addEventListener('click', () => {
    demoStarted = true;
    deckLabel.textContent = '完整演示';
    headerStartDemo.textContent = '从头重演';
    merchantStage = 0;
    investigationForm.reset();
    clearAddressRun();
    renderEvidence('Jalan Murni 3 · Taman Seri Murni');
    openDemoSlide('check', checkSlide);
  });
});

steps.forEach((step, index) => step.addEventListener('click', () => showStep(index)));

document.querySelectorAll('[data-merchant-next]').forEach((button) => {
  button.addEventListener('click', () => {
    merchantStage += 1;
    renderMerchant(true);
  });
});

document.querySelector('#merchant-open-checkout').addEventListener('click', () => {
  clearAddressRun();
  renderEvidence('Jalan Murni 3 · Taman Seri Murni');
  openDemoSlide('check', checkSlide);
});

document.querySelector('#merchant-continue').addEventListener('click', () => {
  showStep(0);
  openDemoSlide('demo', panels[0]);
});

document.querySelector('#continue-to-store-b').addEventListener('click', () => showStep(1, true));

investigationForm.addEventListener('input', () => {
  if (!investigation) return;
  clearAddressRun();
  renderEvidence('条件有变，重新运行核对。');
});

investigationForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAddressRun();
  const run = demoRun;
  const number = houseNumber.value.trim().toUpperCase();
  const coverage = missingPhoto.checked ? 'missing' : 'full';
  [houseNumber, missingPhoto, investigationSubmit].forEach((input) => { input.disabled = true; });
  renderEvidence('正在读取照片里的门牌…');
  try {
    const { investigateAddress } = await import('./delivery-client.js');
    const result = await investigateAddress(number, coverage);
    if (run !== demoRun) return;
    investigation = result;
    renderEvidence(result.evidenceId ? '找到唯一匹配候选。请住户确认门口。'
      : '证据不足，需要人工复核。暂未生成可保存地址。');
  } catch {
    if (run === demoRun) renderEvidence('读号服务暂时不可用，请重试。');
  } finally {
    [houseNumber, missingPhoto, investigationSubmit].forEach((input) => { input.disabled = false; });
  }
});

investigationContinue.addEventListener('click', () => {
  showStep(0);
  openDemoSlide('demo', panels[0]);
});

confirmAddress.addEventListener('click', async () => {
  if (!investigation?.evidenceId) return;
  const run = demoRun;
  const { evidenceId, candidateId } = investigation;
  confirmAddress.disabled = true;
  saveFeedback.textContent = '正在保存已确认地址…';
  try {
    const { confirmAddressEvidence } = await import('./delivery-client.js');
    const address = await confirmAddressEvidence(evidenceId, candidateId);
    if (run !== demoRun) return;
    firstOrder = { ...address, id: 'A1001', fromPlugin: merchantStage === merchantSteps.length };
    saveFeedback.textContent = '';
    resetDeliveryDemo();
    renderMerchant();
    showStep(0);
    document.querySelector('#continue-to-store-b').focus({ preventScroll: true });
  } catch {
    if (run === demoRun) {
      saveFeedback.textContent = '地址未能保存，可返回重新核对。';
      confirmAddress.disabled = false;
    }
  }
});

placeOrder.addEventListener('click', async () => {
  if (!firstOrder) return;
  const run = demoRun;
  const fields = [...shareOptions.querySelectorAll('input:checked')].map((input) => input.value);
  placeOrder.disabled = true;
  shareOptions.disabled = true;
  reuseFeedback.textContent = '正在签发一次性 QR…';
  try {
    const { issueDeliveryShare } = await import('./delivery-client.js');
    if (run !== demoRun) return;
    const share = await issueDeliveryShare(firstOrder.ref, handoffMode.value, fields);
    if (run !== demoRun) return;
    deliveryShare = share;
    claimOutcome = null;
    claimedDetails.replaceChildren();
    deliveryFeedback.textContent = '';
    qrImage.src = share.qrImage;
    qrLink.href = share.claimUrl;
    showStep(2, true);
  } catch (problem) {
    if (run !== demoRun) return;
    if (problem.code === 'address_confirmation_required') {
      const number = firstOrder.number;
      clearAddressRun();
      investigationForm.reset();
      houseNumber.value = number;
      renderEvidence('已确认地址已过期，请重新核对门牌。');
      openDemoSlide('check', checkSlide);
    } else {
      reuseFeedback.textContent = '暂时无法签发 QR，请重试。';
    }
  } finally {
    if (run === demoRun && !deliveryShare) {
      placeOrder.disabled = false;
      shareOptions.disabled = false;
    }
  }
});

reuseAddress.addEventListener('click', () => {
  hasUsedAddress = true;
  showStep(1);
  reuseFeedback.textContent = '已从 Alamat 带入地址。';
  document.querySelector('#place-order').focus({ preventScroll: true });
});

async function showClaim(event) {
  const run = demoRun;
  const token = deliveryShare?.token;
  if (!token) return;
  const action = event.currentTarget;
  action.disabled = true;
  deliveryFeedback.textContent = '';
  try {
    const { claimDeliveryShare, renderDeliveryDetails } = await import('./delivery-client.js');
    if (run !== demoRun) return;
    const delivery = await claimDeliveryShare(token);
    if (run !== demoRun) return;
    claimOutcome = delivery ? 'claimed' : 'closed';
    claimedDetails.replaceChildren();
    if (delivery) renderDeliveryDetails(claimedDetails, delivery);
    renderClaim();
    if (!delivery && demoStarted) deckLabel.textContent = '完整演示已完成';
    if (!panels[2].hidden) focusPanelHeading(delivery ? deliveryCard : deliveryExpired);
  } catch {
    if (run === demoRun) deliveryFeedback.textContent = '暂时无法领取，请重试。';
  } finally {
    if (run === demoRun) action.disabled = false;
  }
}

previewQr.addEventListener('click', showClaim);
retryQr.addEventListener('click', showClaim);

showSlideFromHash();
renderMerchant();
showStep(0);
document.documentElement.classList.add('enhanced');
