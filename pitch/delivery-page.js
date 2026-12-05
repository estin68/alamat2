import { claimDeliveryShare, renderDeliveryDetails } from './delivery-client.js';
import { connectDeliveryVoice } from './delivery-voice.js';
import { initializeLanguage, setText } from './language.js';

initializeLanguage();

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
  setText(ask, '语音问路', 'Ask for directions');
  setText(voiceStatus, '');
  details.replaceChildren();
  setText(title, '');
  setText(note, '');
  setText(errorMessage, '');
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
  setText(errorMessage, '');
  try {
    const delivery = await claimDeliveryShare(fragment.slice(1));
    if (!stillCurrent()) return;
    ready.hidden = true;
    result.hidden = false;
    if (delivery) {
      setText(title, '配送 ' + delivery.orderId, 'Delivery ' + delivery.orderId);
      renderDeliveryDetails(details, delivery);
      voiceToken = delivery.voiceToken;
      voice.hidden = !voiceToken || !navigator.mediaDevices?.getUserMedia;
      setText(note, '本次领取已用掉这张通行证。', 'Claiming these details used up this delivery pass.');
    } else {
      setText(title, '通行证已失效', 'Delivery pass no longer valid');
      setText(note, '这张 QR 已被领取或超过有效时间。', 'This QR code has already been claimed or has expired.');
    }
    title.focus();
  } catch {
    if (stillCurrent()) {
      setText(errorMessage, '暂时无法连接 Alamat，请重试。', 'Couldn’t connect to Alamat. Please try again.');
      action.disabled = false;
    }
  }
});

function finishVoice(message, messageEn, canRetry = false) {
  voiceRequest = undefined;
  setText(ask, '语音问路', 'Ask for directions');
  ask.disabled = !canRetry;
  setText(voiceStatus, message, messageEn);
}

function stopVoice() {
  if (!voiceRequest) return;
  voiceRequest.abort();
  finishVoice('已关闭语音。', 'Voice directions ended.', Boolean(voiceToken));
}

window.addEventListener('pagehide', stopVoice);
ask.addEventListener('click', async () => {
  if (voiceRequest) return stopVoice();
  if (!voiceToken) return;
  const request = new AbortController();
  voiceRequest = request;
  setText(ask, '取消连接', 'Cancel');
  setText(voiceStatus, '正在连接语音…', 'Connecting to voice directions…');
  try {
    await connectDeliveryVoice(voiceToken, request.signal, finishVoice, () => { voiceToken = undefined; });
    if (request.signal.aborted) return;
    setText(ask, '结束语音', 'End voice directions');
    setText(voiceStatus, '可以问「这扇门怎么认？」', 'Try asking, “How do I recognize the gate?”');
  } catch (error) {
    if (request.signal.aborted) return;
    if (error.name === 'NotAllowedError') {
      finishVoice('请允许使用麦克风后重试。交收指引也在上方。',
        'Allow microphone access and try again. You can also read the handoff instructions above.', true);
    } else {
      finishVoice('语音暂不可用。请查看上方交收指引。',
        'Voice directions are unavailable. See the handoff instructions above.');
    }
  }
});
