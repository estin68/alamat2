import { claimDeliveryShare, renderDeliveryDetails } from './delivery-client.js';
import { connectDeliveryVoice } from './delivery-voice.js';

const action = document.querySelector('#receiver-claim');
const ready = document.querySelector('#receiver-ready');
const result = document.querySelector('#receiver-result');
const title = document.querySelector('#receiver-title');
const details = document.querySelector('#receiver-details');
const note = document.querySelector('#receiver-note');
const errorMessage = document.querySelector('#receiver-error');
const voice = document.querySelector('#receiver-voice');
const ask = document.querySelector('#receiver-ask');
const voiceStatus = document.querySelector('#receiver-voice-status');
let voiceToken;
let voiceRequest;
let currentFragment;
let revision = 0;

function updateLink() {
  if (location.hash === currentFragment) return;
  currentFragment = location.hash;
  revision += 1;
  voiceRequest?.abort();
  voiceRequest = undefined;
  voiceToken = undefined;
  voice.hidden = true;
  ask.disabled = false;
  ask.textContent = 'Ask for directions';
  voiceStatus.textContent = '';
  details.replaceChildren();
  title.textContent = '';
  note.textContent = '';
  errorMessage.textContent = '';
  result.hidden = true;
  ready.hidden = false;
  action.disabled = false;
}

window.addEventListener('hashchange', updateLink);
updateLink();

action.addEventListener('click', async () => {
  updateLink();
  const fragment = currentFragment;
  const requestRevision = revision;
  const stillCurrent = () => requestRevision === revision && fragment === location.hash;
  action.disabled = true;
  errorMessage.textContent = '';
  try {
    const delivery = await claimDeliveryShare(fragment.slice(1));
    if (!stillCurrent()) return;
    ready.hidden = true;
    result.hidden = false;
    title.textContent = delivery ? 'Delivery ' + delivery.orderId : 'Delivery pass expired';
    if (delivery) {
      renderDeliveryDetails(details, delivery);
      voiceToken = delivery.voiceToken;
      voice.hidden = !voiceToken || !navigator.mediaDevices?.getUserMedia;
    }
    note.textContent = delivery
      ? 'You have redeemed this delivery pass.'
      : 'This QR code has already been redeemed or has expired.';
    title.focus();
  } catch {
    if (stillCurrent()) {
      errorMessage.textContent = 'Could not connect to Alamat. Try again.';
      action.disabled = false;
    }
  }
});

function finishVoice(message, canRetry = false) {
  voiceRequest = undefined;
  ask.textContent = 'Ask for directions';
  ask.disabled = !canRetry;
  voiceStatus.textContent = message;
}

function stopVoice() {
  if (!voiceRequest) return;
  voiceRequest.abort();
  finishVoice('Voice session closed.', Boolean(voiceToken));
}

window.addEventListener('pagehide', stopVoice);
ask.addEventListener('click', async () => {
  if (voiceRequest) return stopVoice();
  if (!voiceToken) return;
  const request = new AbortController();
  voiceRequest = request;
  ask.textContent = 'Cancel connection';
  voiceStatus.textContent = 'Connecting to the voice guide…';
  try {
    await connectDeliveryVoice(voiceToken, request.signal, finishVoice, () => { voiceToken = undefined; });
    if (request.signal.aborted) return;
    ask.textContent = 'End voice session';
    voiceStatus.textContent = 'Try asking, “How do I recognize the gate?”';
  } catch (error) {
    if (request.signal.aborted) return;
    if (error.name === 'NotAllowedError') {
      finishVoice('Allow microphone access and try again. The handoff instructions are above.', true);
    } else {
      finishVoice('Voice is unavailable. See the handoff instructions above.');
    }
  }
});
