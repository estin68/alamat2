export async function connectDeliveryVoice(token, signal, onDisconnect, onOffer) {
  const audio = new Audio();
  audio.autoplay = true;
  let microphone, peer, expiry;

  function close() {
    clearTimeout(expiry);
    signal.removeEventListener('abort', close);
    microphone?.getTracks().forEach((track) => track.stop());
    if (peer) {
      peer.onconnectionstatechange = null;
      peer.close();
    }
    audio.srcObject = null;
  }

  try {
    signal.throwIfAborted();
    microphone = await navigator.mediaDevices.getUserMedia({ audio: true });
    signal.throwIfAborted();
    peer = new RTCPeerConnection();
    signal.addEventListener('abort', close, { once: true });
    peer.ontrack = ({ streams }) => {
      audio.srcObject = streams[0];
      void audio.play().catch(() => {});
    };
    const events = peer.createDataChannel('oai-events');
    microphone.getTracks().forEach((track) => peer.addTrack(track, microphone));
    const offer = await peer.createOffer();
    await peer.setLocalDescription(offer);
    signal.throwIfAborted();
    onOffer?.();
    const response = await fetch('/api/delivery-shares/voice', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, sdp: peer.localDescription.sdp }),
      signal: AbortSignal.any([signal, AbortSignal.timeout(18_000)]),
    });
    if (response.status === 410) throw new Error('Voice pass expired');
    if (!response.ok) throw new Error('Voice service unavailable');
    const answer = await response.json();
    await peer.setRemoteDescription({ type: 'answer', sdp: answer.sdp });
    await new Promise((resolve, reject) => {
      const ready = AbortSignal.any([signal, AbortSignal.timeout(6000)]);
      const opened = () => {
        ready.removeEventListener('abort', failed);
        resolve();
      };
      const failed = () => {
        events.removeEventListener('open', opened);
        reject(ready.reason);
      };
      if (events.readyState === 'open') return opened();
      if (ready.aborted) return failed();
      events.addEventListener('open', opened, { once: true });
      ready.addEventListener('abort', failed, { once: true });
    });
    signal.throwIfAborted();
    expiry = setTimeout(() => {
      close();
      onDisconnect('本单语音已结束。', 'Voice directions for this delivery have ended.');
    }, Math.max(0, answer.expiresAt - Date.now()));
    peer.onconnectionstatechange = () => {
      if (peer.connectionState !== 'failed') return;
      close();
      onDisconnect('语音连接已断开。请查看上方交收指引。',
        'Voice directions disconnected. See the handoff instructions above.');
    };
  } catch (error) {
    close();
    throw error;
  }
}
