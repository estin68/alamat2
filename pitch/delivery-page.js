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
  ask.textContent = '语音问路';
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
    title.textContent = delivery ? '配送 ' + delivery.orderId : '通行证已失效';
    if (delivery) {
      renderDeliveryDetails(details, delivery);
      voiceToken = delivery.voiceToken;
      voice.hidden = !voiceToken || !navigator.mediaDevices?.getUserMedia;
    }
    note.textContent = delivery
      ? '本次领取已用掉这张通行证。'
      : '这张 QR 已被领取或超过有效时间。';
    title.focus();
  } catch {
    if (stillCurrent()) {
      errorMessage.textContent = '暂时无法连接 Alamat，请重试。';
      action.disabled = false;
    }
  }
});

function finishVoice(message, canRetry = false) {
  voiceRequest = undefined;
  ask.textContent = '语音问路';
  ask.disabled = !canRetry;
  voiceStatus.textContent = message;
}

function stopVoice() {
  if (!voiceRequest) return;
  voiceRequest.abort();
  finishVoice('已关闭语音。', Boolean(voiceToken));
}

window.addEventListener('pagehide', stopVoice);
ask.addEventListener('click', async () => {
  if (voiceRequest) return stopVoice();
  if (!voiceToken) return;
  const request = new AbortController();
  voiceRequest = request;
  ask.textContent = '取消连接';
  voiceStatus.textContent = '正在连接语音…';
  try {
    await connectDeliveryVoice(voiceToken, request.signal, finishVoice, () => { voiceToken = undefined; });
    if (request.signal.aborted) return;
    ask.textContent = '结束语音';
    voiceStatus.textContent = '可以问「这扇门怎么认？」';
  } catch (error) {
    if (request.signal.aborted) return;
    if (error.name === 'NotAllowedError') {
      finishVoice('请允许使用麦克风后重试。交收指引也在上方。', true);
    } else {
      finishVoice('语音暂不可用。请查看上方交收指引。');
    }
  }
});
