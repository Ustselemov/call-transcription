// Installed before the guest page creates a peer. Only its negotiated inbound audio is exposed.
(() => {
  const NativePeer = window.RTCPeerConnection;
  if (!NativePeer || window.__CALLRECMeetingRemoteAudio) return;
  const peers = new Set();
  window.RTCPeerConnection = new Proxy(NativePeer, {
    construct(target, args, newTarget) {
      const peer = Reflect.construct(target, args, newTarget);
      peers.add(peer);
      return peer;
    }
  });
  // An admitted guest can be alone before the site creates its first peer.
  // Initialize Chromium's RTC threads before creating the audio context in this case.
  // This local peer never acquires media, receives an offer or negotiates ICE.
  Object.defineProperty(window, '__CALLRECPrepareMeetingAudio', {value: () =>
    peers.size ? null : new NativePeer({iceServers:[]})});
  Object.defineProperty(window, '__CALLRECMeetingRemoteAudio', {value: () => {
    const tracks = new Map();
    tracks.interrupted = false;
    for (const peer of peers) {
      if (peer.signalingState === 'closed') {
        peers.delete(peer);
        continue;
      }
      for (const transceiver of peer.getTransceivers()) {
        if (!['recvonly', 'sendrecv'].includes(transceiver.currentDirection)) continue;
        const track = transceiver.receiver.track;
        // A live track can persist while ICE is disconnected. The silent
        // encoder clock alone cannot reveal that this audio was unavailable.
        if (track?.kind === 'audio' && ['disconnected','failed'].includes(peer.connectionState)) {
          tracks.interrupted = true;
          continue;
        }
        if (track?.kind === 'audio' && track.readyState === 'live' && track.enabled && !track.muted) {
          tracks.set(track.id, track);
        }
      }
    }
    return tracks;
  }});
})();
