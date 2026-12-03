/* ═══════════════════════════════════════════════════════════════
   WEBRTC-MEET.JS — Adaptador WebRTC (SFU mediasoup) compatível com
   a API do LiveKit consumida em sala_assembleia.js.

   Substitui o LiveKit mantendo a mesma superfície pública
   (window.LivekitClient = { Room, RoomEvent, ... }) para não obrigar
   a reescrever toda a lógica de UI (grelha, tiles, PiP, moderação).

   Sinalização: WebSocket (JSON) para o serviço mediasoup.
   Média: RTP/SRTP (UDP/TCP) via mediasoup-client.
   ═══════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var MSC = window.mediasoupClient;
  if (!MSC) {
    console.error('[WebRTC] mediasoup-client não está carregado — verifique o <script>.');
    return;
  }

  // ── Constantes de eventos (nomes idênticos aos do LiveKit) ──
  var RoomEvent = {
    TrackSubscribed: 'trackSubscribed',
    TrackUnsubscribed: 'trackUnsubscribed',
    ParticipantConnected: 'participantConnected',
    ParticipantDisconnected: 'participantDisconnected',
    ActiveSpeakersChanged: 'activeSpeakersChanged',
    Disconnected: 'disconnected',
    Reconnecting: 'reconnecting',
    Reconnected: 'reconnected',
    TrackMuted: 'trackMuted',
    TrackUnmuted: 'trackUnmuted',
    ConnectionQualityChanged: 'connectionQualityChanged',
  };
  var ParticipantEvent = {
    TrackPublished: 'trackPublished',
    TrackUnpublished: 'trackUnpublished',
    IsSpeakingChanged: 'isSpeakingChanged',
  };
  var VideoPresets = {
    h720: { resolution: { width: 1280, height: 720, frameRate: 30 } },
  };

  // ── Utilitários ─────────────────────────────────────────────
  function decodeJwt(token) {
    try {
      var parts = String(token).split('.');
      if (parts.length < 2) return {};
      var b64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
      while (b64.length % 4) b64 += '=';
      return JSON.parse(decodeURIComponent(escape(atob(b64))));
    } catch (e) {
      return {};
    }
  }

  // Extensões RTP a remover das capacidades do router antes do device.load().
  // O Safari atribui "urn:3gpp:video-orientation" a um id no seu offer e recusa
  // reatribuir esse id (ex.: a transport-wide-cc) na resposta — erro
  // "RTP extension ID reassignment not supported". Remover a extensão evita a
  // colisão. Recomendado pela documentação do mediasoup (Tricks).
  var UNSUPPORTED_HEADER_EXTS = { 'urn:3gpp:video-orientation': true };
  function filterRouterCaps(caps) {
    if (!caps || !caps.headerExtensions) return caps;
    return Object.assign({}, caps, {
      headerExtensions: caps.headerExtensions.filter(function (e) {
        return !UNSUPPORTED_HEADER_EXTS[e.uri];
      }),
    });
  }

  function Emitter() { this._handlers = {}; }
  Emitter.prototype.on = function (evt, fn) {
    (this._handlers[evt] = this._handlers[evt] || []).push(fn);
    return this;
  };
  Emitter.prototype.off = function (evt, fn) {
    var a = this._handlers[evt];
    if (a) { var i = a.indexOf(fn); if (i >= 0) a.splice(i, 1); }
    return this;
  };
  Emitter.prototype.emit = function (evt) {
    var a = this._handlers[evt];
    if (!a || !a.length) return;
    var args = Array.prototype.slice.call(arguments, 1);
    a.slice().forEach(function (fn) {
      try { fn.apply(null, args); } catch (e) { console.error('[WebRTC] handler "' + evt + '":', e); }
    });
  };

  // ── Track (attach/detach) ───────────────────────────────────
  function makeTrack(mediaStreamTrack, kind, source) {
    return {
      kind: kind,
      source: source || 'unknown',
      mediaStreamTrack: mediaStreamTrack,
      _stream: null,
      _el: null,
      attach: function () {
        if (!this._stream) this._stream = new MediaStream([mediaStreamTrack]);
        var el = document.createElement(kind === 'audio' ? 'audio' : 'video');
        el.setAttribute('playsinline', '');
        el.setAttribute('autoplay', '');
        el.srcObject = this._stream;
        if (kind === 'video') { el.muted = true; el.style.objectFit = 'cover'; }
        this._el = el;
        try { var p = el.play(); if (p && p.catch) p.catch(function () {}); } catch (e) { /* ignore */ }
        return el;
      },
      detach: function () {
        try { if (this._el) this._el.srcObject = null; } catch (e) { /* ignore */ }
        this._el = null;
      },
    };
  }

  function makePublication(track, kind, source, isLocal, producer) {
    return {
      kind: kind,
      source: source,
      track: track,
      isLocal: !!isLocal,
      isMuted: false,
      _producer: producer || null,
      setMuted: function (m) {
        this.isMuted = !!m;
        if (producer && producer.track) {
          try { producer.track.enabled = !m; } catch (e) { /* ignore */ }
        }
        return Promise.resolve();
      },
    };
  }

  // ── Ligação de sinalização ──────────────────────────────────
  var RESPONSE_ACTIONS = {
    routerRtpCapabilities: 'routerRtpCapabilities',
    webRtcTransportCreated: 'webRtcTransportCreated',
    webRtcTransportConnected: 'webRtcTransportConnected',
    produced: 'produced',
    consumed: 'consumed',
    producers: 'producers',
    peers: 'peers',
    error: 'error',
  };

  function SignalingConn(ws, room) {
    this.ws = ws;
    this.room = room;
    this.pending = [];
  }
  SignalingConn.prototype.send = function (msg) {
    if (this.ws.readyState === this.ws.OPEN) this.ws.send(JSON.stringify(msg));
  };
  SignalingConn.prototype.request = function (action, payload, expects) {
    var self = this;
    return new Promise(function (resolve, reject) {
      self.pending.push({ expects: expects, resolve: resolve, reject: reject });
      self.ws.send(JSON.stringify(Object.assign({ action: action }, payload || {})));
    });
  };
  SignalingConn.prototype.handleMessage = function (msg) {
    var expects = RESPONSE_ACTIONS[msg.action];
    if (expects === 'error') {
      // Corresponder o erro ao pedido certo (evita rejeitar um pedido alheio).
      var idx = -1;
      var want = msg.requestAction ? RESPONSE_ACTIONS[msg.requestAction] : null;
      if (want) {
        for (var k = 0; k < this.pending.length; k++) {
          if (this.pending[k].expects === want) { idx = k; break; }
        }
      }
      if (idx === -1 && this.pending.length) idx = 0;
      var p0 = idx >= 0 ? this.pending.splice(idx, 1)[0] : null;
      if (p0) p0.reject(new Error(msg.message || 'Erro de sinalização'));
      else this.room._onSignal(msg);
      return;
    }
    if (expects) {
      for (var i = 0; i < this.pending.length; i++) {
        if (this.pending[i].expects === expects) {
          var p = this.pending.splice(i, 1)[0];
          p.resolve(msg);
          return;
        }
      }
    }
    this.room._onSignal(msg);
  };
  SignalingConn.prototype.onClose = function () {
    while (this.pending.length) this.pending.shift().reject(new Error('Ligação de sinalização encerrada.'));
  };

  // ── Participantes ───────────────────────────────────────────
  function RemoteParticipant(room, identity, peerId) {
    Emitter.call(this);
    this._room = room;
    this.identity = identity;
    this.name = identity;
    this.sid = peerId;
    this.isLocal = false;
    this.isMicrophoneEnabled = true;
    this.isCameraEnabled = false;
    this.videoTracks = [];
    this.audioTracks = [];
    this.trackPublications = [];
  }
  RemoteParticipant.prototype = Object.create(Emitter.prototype);
  RemoteParticipant.prototype._addPublication = function (pub) {
    this.trackPublications.push(pub);
    if (pub.kind === 'video') { this.videoTracks.push(pub); this.isCameraEnabled = true; }
    else if (pub.kind === 'audio') { this.audioTracks.push(pub); this.isMicrophoneEnabled = true; }
  };
  RemoteParticipant.prototype._removePublication = function (pub) {
    var i;
    i = this.trackPublications.indexOf(pub); if (i >= 0) this.trackPublications.splice(i, 1);
    i = this.videoTracks.indexOf(pub); if (i >= 0) this.videoTracks.splice(i, 1);
    i = this.audioTracks.indexOf(pub); if (i >= 0) this.audioTracks.splice(i, 1);
    if (pub.kind === 'video' && !this.videoTracks.length) this.isCameraEnabled = false;
  };

  function LocalParticipant(room, identity, peerId) {
    Emitter.call(this);
    this._room = room;
    this.identity = identity;
    this.name = identity;
    this.sid = peerId;
    this.isLocal = true;
    this.isMicrophoneEnabled = false;
    this.isCameraEnabled = false;
    this.isScreenShareEnabled = false;
    this.videoTracks = [];
    this.audioTracks = [];
    this.trackPublications = [];
    this._micProducer = null; this._micTrack = null; this._micStream = null; this._micPub = null;
    this._camProducer = null; this._camTrack = null; this._camStream = null; this._camPub = null;
    this._screenProducer = null; this._screenStream = null; this._screenPub = null;
  }
  LocalParticipant.prototype = Object.create(Emitter.prototype);
  LocalParticipant.prototype._addPub = function (pub) {
    this.trackPublications.push(pub);
    if (pub.kind === 'video') this.videoTracks.push(pub);
    else if (pub.kind === 'audio') this.audioTracks.push(pub);
  };
  LocalParticipant.prototype._removePub = function (pub) {
    var i;
    i = this.trackPublications.indexOf(pub); if (i >= 0) this.trackPublications.splice(i, 1);
    i = this.videoTracks.indexOf(pub); if (i >= 0) this.videoTracks.splice(i, 1);
    i = this.audioTracks.indexOf(pub); if (i >= 0) this.audioTracks.splice(i, 1);
  };

  LocalParticipant.prototype.setCameraEnabled = async function (enabled) {
    var room = this._room;
    if (enabled && room._canPublish === false) return undefined;
    if (!enabled) {
      if (this._camProducer && !this._camProducer.closed) room._pauseProducer(this._camProducer.id);
      if (this._camPub) { this._removePub(this._camPub); this.emit(ParticipantEvent.TrackUnpublished, this._camPub); this._camPub = null; }
      this.isCameraEnabled = false;
      return undefined;
    }
    if (!room._sendTransport) throw new Error('Sala ainda não está ligada.');
    if (this._camProducer && !this._camProducer.closed && this._camTrack) {
      room._resumeProducer(this._camProducer.id);
    } else {
      var stream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30 } },
        audio: false,
      });
      this._camStream = stream;
      this._camTrack = stream.getVideoTracks()[0];
      this._camProducer = await room._sendTransport.produce({
        track: this._camTrack, appData: { source: 'camera' },
      });
    }
    var track = makeTrack(this._camTrack, 'video', 'camera');
    var pub = makePublication(track, 'video', 'camera', true, this._camProducer);
    this._camPub = pub;
    this._addPub(pub);
    this.isCameraEnabled = true;
    this.emit(ParticipantEvent.TrackPublished, pub);
    return pub;
  };

  LocalParticipant.prototype.setMicrophoneEnabled = async function (enabled) {
    var room = this._room;
    if (enabled && room._canPublish === false) return undefined;
    if (!enabled) {
      if (this._micProducer && !this._micProducer.closed) room._pauseProducer(this._micProducer.id);
      if (this._micPub) { this._removePub(this._micPub); this.emit(ParticipantEvent.TrackUnpublished, this._micPub); this._micPub = null; }
      this.isMicrophoneEnabled = false;
      return undefined;
    }
    if (!room._sendTransport) throw new Error('Sala ainda não está ligada.');
    if (this._micProducer && !this._micProducer.closed && this._micTrack) {
      room._resumeProducer(this._micProducer.id);
    } else {
      var stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        video: false,
      });
      this._micStream = stream;
      this._micTrack = stream.getAudioTracks()[0];
      this._micProducer = await room._sendTransport.produce({
        track: this._micTrack, appData: { source: 'microphone' },
      });
      room._routeAudioToRecording(this._micTrack);
    }
    var track = makeTrack(this._micTrack, 'audio', 'microphone');
    var pub = makePublication(track, 'audio', 'microphone', true, this._micProducer);
    this._micPub = pub;
    this._addPub(pub);
    this.isMicrophoneEnabled = true;
    this.emit(ParticipantEvent.TrackPublished, pub);
    return pub;
  };

  LocalParticipant.prototype.setScreenShareEnabled = async function (enabled) {
    var room = this._room;
    if (enabled && room._canPublish === false) return undefined;
    if (!enabled) {
      if (this._screenProducer && !this._screenProducer.closed) { try { this._screenProducer.close(); } catch (e) { /* ignore */ } }
      if (this._screenStream) { this._screenStream.getTracks().forEach(function (t) { try { t.stop(); } catch (e) { /* ignore */ } }); }
      this._screenProducer = null; this._screenStream = null; this._screenPub = null;
      this.isScreenShareEnabled = false;
      return undefined;
    }
    if (!room._sendTransport) throw new Error('Sala ainda não está ligada.');
    var stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
    this._screenStream = stream;
    var mst = stream.getVideoTracks()[0];
    var self = this;
    mst.addEventListener('ended', function () {
      if (self.isScreenShareEnabled) self.setScreenShareEnabled(false).catch(function () {});
    });
    this._screenProducer = await room._sendTransport.produce({
      track: mst, appData: { source: 'screen' },
    });
    var track = makeTrack(mst, 'video', 'screen');
    var pub = makePublication(track, 'video', 'screen', true, this._screenProducer);
    this._screenPub = pub;
    this.isScreenShareEnabled = true;
    return pub;
  };

  LocalParticipant.prototype._closeAll = function () {
    ['_camStream', '_micStream', '_screenStream'].forEach(function (k) {
      var s = this[k];
      if (s) { try { s.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { /* ignore */ } }
    }, this);
  };

  // ── Room ────────────────────────────────────────────────────
  function Room(options) {
    Emitter.call(this);
    this.options = options || {};
    this.localParticipant = null;
    this.remoteParticipants = new Map();
    this.state = 'disconnected';
    this._conn = null;
    this._device = null;
    this._sendTransport = null;
    this._recvTransport = null;
    this._selfId = null;
    this._peers = {};
    this._peerNames = {};
    this._pubsByProducer = {};
    this._pendingProducers = [];
    this._consumedProducers = {};
    this._ready = false;
    this._speakers = {};
    this._speakerTimer = null;
    this._audioCtx = null;
    this._audioDest = null;
    this.recordingAudioTrack = null;
    this._closing = false;
    this._url = '';
    this._token = '';
    this._reconnectTimer = null;
    this._reconnectAttempts = 0;
    this._maxReconnectAttempts = 12;
    window.LivekitClient.__room = this;
  }
  Room.prototype = Object.create(Emitter.prototype);

  Room.prototype.connect = async function (url, token) {
    var self = this;
    if (!url) throw new Error('URL de sinalização WebRTC não configurada (WEBRTC_SIGNALING_URL).');
    this._url = url;
    this._token = token;
    this._closing = false;
    var payload = decodeJwt(token);
    this._selfId = payload.sub != null ? String(payload.sub) : '';
    this._canPublish = payload.canPublish !== false;
    var selfName = payload.name || payload.sub || 'Eu';
    this._peerNames[this._selfId] = selfName;

    this.localParticipant = new LocalParticipant(this, selfName, this._selfId);

    await this._openSocket(url, token);

    var caps = await this._conn.request('getRouterRtpCapabilities', {}, 'routerRtpCapabilities');
    this._device = new MSC.Device();
    await this._device.load({ routerRtpCapabilities: filterRouterCaps(caps.rtpCapabilities) });

    this._sendTransport = await this._createTransport(true);
    this._recvTransport = await this._createTransport(false);

    this._ready = true;

    var res = await this._conn.request('getProducers', {}, 'producers');
    (res.producers || []).forEach(function (p) { self._consume(p); });
    var pend = this._pendingProducers;
    this._pendingProducers = [];
    pend.forEach(function (p) { self._consume(p); });

    this.state = 'connected';
    return this;
  };

  Room.prototype._openSocket = function (url, token) {
    var self = this;
    return new Promise(function (resolve, reject) {
      var full = String(url);
      if (full.indexOf('ws://') !== 0 && full.indexOf('wss://') !== 0) {
        full = full.replace(/^http/, 'ws');
      }
      full += (full.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(token);

      var ws;
      try { ws = new WebSocket(full); } catch (e) { return reject(e); }
      var settled = false;

      ws.onopen = function () { settled = true; resolve(); };
      ws.onerror = function () {
        if (!settled) { settled = true; reject(new Error('Não foi possível ligar ao servidor de média.')); }
      };
      ws.onclose = function () {
        if (!settled) { settled = true; reject(new Error('Ligação de sinalização encerrada.')); return; }
        if (self._conn) self._conn.onClose();
        if (self._closing) {
          self.state = 'disconnected';
          self.emit(RoomEvent.Disconnected);
          return;
        }
        // Queda inesperada da sinalização: tenta religar mantendo a sessão
        // (as tracks locais continuam vivas e são republicadas ao religar).
        self.state = 'reconnecting';
        self.emit(RoomEvent.Reconnecting, self._reconnectAttempts);
        self._scheduleReconnect();
      };
      ws.onmessage = function (ev) {
        var msg;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        if (self._conn) self._conn.handleMessage(msg);
      };

      self._conn = new SignalingConn(ws, self);
    });
  };

  Room.prototype._createTransport = async function (isSend) {
    var self = this;
    var res = await this._conn.request('createWebRtcTransport', {}, 'webRtcTransportCreated');
    var params = {
      id: res.transportId,
      iceParameters: res.iceParameters,
      iceCandidates: res.iceCandidates,
      dtlsParameters: res.dtlsParameters,
    };
    var transport = isSend
      ? this._device.createSendTransport(params)
      : this._device.createRecvTransport(params);

    transport.on('connect', function (data, callback, errback) {
      self._conn.request('connectWebRtcTransport', {
        transportId: transport.id,
        dtlsParameters: data.dtlsParameters,
      }, 'webRtcTransportConnected').then(function () { callback(); }).catch(errback);
    });

    if (isSend) {
      transport.on('produce', function (data, callback, errback) {
        self._conn.request('produce', {
          transportId: transport.id,
          kind: data.kind,
          rtpParameters: data.rtpParameters,
          appData: data.appData,
        }, 'produced').then(function (r) { callback({ id: r.producerId }); }).catch(errback);
      });
    }

    transport.on('connectionstatechange', function (state) {
      if (state === 'failed') { try { transport.close(); } catch (e) { /* ignore */ } }
    });

    return transport;
  };

  Room.prototype._onSignal = function (msg) {
    switch (msg.action) {
      case 'peerJoined':
        this._addPeer(msg.peerId, msg.peerName);
        break;
      case 'peerLeft':
        this._removePeer(msg.peerId);
        break;
      case 'newProducer':
        if (!this._ready) this._pendingProducers.push(msg);
        else this._consume(msg);
        break;
      case 'producerClosed':
        this._onProducerClosed(msg.producerId);
        break;
      case 'activeSpeaker':
        this._onActiveSpeaker(msg);
        break;
      default:
        break;
    }
  };

  Room.prototype._addPeer = function (peerId, peerName) {
    peerId = String(peerId);
    if (peerId === this._selfId || this._peers[peerId]) return;
    this._peerNames[peerId] = peerName;
    var p = new RemoteParticipant(this, peerName || peerId, peerId);
    this._peers[peerId] = p;
    this.remoteParticipants.set(p.identity, p);
    this.emit(RoomEvent.ParticipantConnected, p);
  };

  Room.prototype._removePeer = function (peerId) {
    peerId = String(peerId);
    var p = this._peers[peerId];
    if (!p) return;
    delete this._peers[peerId];
    this.remoteParticipants.delete(p.identity);
    this.emit(RoomEvent.ParticipantDisconnected, p);
  };

  Room.prototype._consume = async function (info) {
    var self = this;
    var peerId = String(info.peerId);
    if (peerId === this._selfId) return;
    if (!this._recvTransport) { this._pendingProducers.push(info); return; }

    // Dedupe: ignorar se este produtor já está a ser/foi consumido.
    var pid = info.producerId;
    if (this._consumedProducers[pid]) return;
    this._consumedProducers[pid] = 'pending';

    var peer = this._peers[peerId];
    if (!peer) { this._addPeer(peerId, info.peerName); peer = this._peers[peerId]; }
    if (!peer) { delete this._consumedProducers[pid]; return; }

    var r;
    try {
      r = await this._conn.request('consume', {
        transportId: this._recvTransport.id,
        producerId: info.producerId,
        rtpCapabilities: this._device.rtpCapabilities,
      }, 'consumed');
    } catch (e) {
      console.warn('[WebRTC] Falha a consumir produtor', info.producerId, e);
      delete this._consumedProducers[pid];
      return;
    }

    var consumer;
    try {
      consumer = await this._recvTransport.consume({
        id: r.consumerId,
        producerId: r.producerId,
        kind: r.kind,
        rtpParameters: r.rtpParameters,
      });
    } catch (e) {
      console.warn('[WebRTC] Falha ao criar consumidor', e);
      delete this._consumedProducers[pid];
      return;
    }
    this._conn.send({ action: 'resumeConsumer', consumerId: r.consumerId });

    var appData = r.appData || info.appData || {};
    var source = appData.source || 'camera';
    var track = makeTrack(consumer.track, r.kind, source);
    var pub = makePublication(track, r.kind, source, false, consumer);
    peer._addPublication(pub);
    this._pubsByProducer[r.producerId] = { peer: peer, pub: pub };
    this._consumedProducers[pid] = true;

    if (r.kind === 'audio') {
      this._attachRemoteAudio(track);
    }
    this.emit(RoomEvent.TrackSubscribed, track, pub, peer);
  };

  Room.prototype._attachRemoteAudio = function (track) {
    var el = track.attach();
    el.style.display = 'none';
    document.body.appendChild(el);
    this._routeAudioToRecording(track.mediaStreamTrack);
  };

  Room.prototype._ensureAudioGraph = function () {
    if (this._audioCtx) return;
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try {
      this._audioCtx = new AC();
      this._audioDest = this._audioCtx.createMediaStreamDestination();
      this.recordingAudioTrack = this._audioDest.stream.getAudioTracks()[0];
    } catch (e) { this._audioCtx = null; }
  };

  Room.prototype._routeAudioToRecording = function (mst) {
    if (!mst) return;
    this._ensureAudioGraph();
    if (!this._audioCtx || !this._audioDest) return;
    try {
      var src = this._audioCtx.createMediaStreamSource(new MediaStream([mst]));
      src.connect(this._audioDest);
    } catch (e) { /* ignore */ }
  };

  Room.prototype._onProducerClosed = function (producerId) {
    delete this._consumedProducers[producerId];
    var rec = this._pubsByProducer[producerId];
    if (!rec) return;
    delete this._pubsByProducer[producerId];
    try { if (rec.pub._producer) rec.pub._producer.close(); } catch (e) { /* ignore */ }
    rec.peer._removePublication(rec.pub);
    this.emit(RoomEvent.TrackUnsubscribed, rec.pub.track, rec.pub, rec.peer);
  };

  Room.prototype._onActiveSpeaker = function (msg) {
    var self = this;
    var peerId = String(msg.peerId);
    var level = Math.max(0, Math.min(1, (Number(msg.volume) + 100) / 100));
    this._speakers[peerId] = {
      identity: this._peerNames[peerId] || peerId,
      isLocal: peerId === this._selfId,
      audioLevel: level,
      ts: Date.now(),
    };
    if (this._speakerTimer) return;
    this._speakerTimer = setTimeout(function () {
      self._speakerTimer = null;
      var now = Date.now();
      var list = [];
      Object.keys(self._speakers).forEach(function (id) {
        var s = self._speakers[id];
        if (now - s.ts < 1500) list.push({ identity: s.identity, isLocal: s.isLocal, audioLevel: s.audioLevel });
        else delete self._speakers[id];
      });
      self.emit(RoomEvent.ActiveSpeakersChanged, list);
    }, 250);
  };

  Room.prototype._pauseProducer = function (id) { this._conn && this._conn.send({ action: 'pauseProducer', producerId: id }); };
  Room.prototype._resumeProducer = function (id) { this._conn && this._conn.send({ action: 'resumeProducer', producerId: id }); };

  // ── Reconexão automática da sinalização ─────────────────────
  Room.prototype._scheduleReconnect = function () {
    var self = this;
    if (this._closing || this._reconnectTimer) return;
    this._reconnectAttempts += 1;
    if (this._reconnectAttempts > this._maxReconnectAttempts) {
      this.state = 'disconnected';
      this.emit(RoomEvent.Disconnected);
      return;
    }
    // Backoff exponencial (1s, 1.6s, 2.6s … máx. 15s).
    var delay = Math.min(15000, 1000 * Math.pow(1.6, this._reconnectAttempts - 1));
    this._reconnectTimer = setTimeout(function () {
      self._reconnectTimer = null;
      self._rejoin()
        .then(function () { self._reconnectAttempts = 0; })
        .catch(function (e) {
          console.warn('[WebRTC] Reconexão falhou:', e);
          self._scheduleReconnect();
        });
    }, delay);
  };

  // Remove as tracks remotas antigas antes de religar. Emite TrackUnsubscribed
  // para a UI largar o <video> morto (senão ficaria congelado, pois a UI só
  // cria um novo <video> se ainda não existir nenhum no tile).
  Room.prototype._teardownRemote = function () {
    var self = this;
    Object.keys(this._pubsByProducer).forEach(function (pid) {
      var rec = self._pubsByProducer[pid];
      try {
        var el = rec.pub.track._el;
        if (rec.pub.kind === 'audio' && el && el.parentNode) el.parentNode.removeChild(el);
        rec.pub.track.detach();
      } catch (e) { /* ignore */ }
      self.emit(RoomEvent.TrackUnsubscribed, rec.pub.track, rec.pub, rec.peer);
    });
  };

  Room.prototype._rejoin = async function () {
    var self = this;
    try { if (this._sendTransport) this._sendTransport.close(); } catch (e) { /* ignore */ }
    try { if (this._recvTransport) this._recvTransport.close(); } catch (e) { /* ignore */ }
    this._teardownRemote();
    this._sendTransport = null;
    this._recvTransport = null;
    this._peers = {};
    this.remoteParticipants.clear();
    this._pubsByProducer = {};
    this._pendingProducers = [];
    this._consumedProducers = {};
    this._ready = false;

    await this._openSocket(this._url, this._token);

    var caps = await this._conn.request('getRouterRtpCapabilities', {}, 'routerRtpCapabilities');
    this._device = new MSC.Device();
    await this._device.load({ routerRtpCapabilities: filterRouterCaps(caps.rtpCapabilities) });

    this._sendTransport = await this._createTransport(true);
    this._recvTransport = await this._createTransport(false);
    this._ready = true;

    await this._reproduceLocal();

    var res = await this._conn.request('getProducers', {}, 'producers');
    (res.producers || []).forEach(function (p) { self._consume(p); });
    var pend = this._pendingProducers;
    this._pendingProducers = [];
    pend.forEach(function (p) { self._consume(p); });

    this.state = 'connected';
    this.emit(RoomEvent.Reconnected);
  };

  // Republica as tracks locais que estavam ativas. As MediaStreamTracks
  // sobrevivem à queda da sinalização, por isso não é preciso voltar a pedir
  // permissões nem reiniciar câmara/microfone.
  Room.prototype._reproduceLocal = async function () {
    var lp = this.localParticipant;
    if (!lp || !this._sendTransport) return;
    if (lp.isCameraEnabled && lp._camTrack && lp._camTrack.readyState === 'live') {
      lp._camProducer = await this._sendTransport.produce({ track: lp._camTrack, appData: { source: 'camera' } });
      if (lp._camPub) lp._camPub._producer = lp._camProducer;
    }
    if (lp.isMicrophoneEnabled && lp._micTrack && lp._micTrack.readyState === 'live') {
      lp._micProducer = await this._sendTransport.produce({ track: lp._micTrack, appData: { source: 'microphone' } });
      if (lp._micPub) lp._micPub._producer = lp._micProducer;
      this._routeAudioToRecording(lp._micTrack);
    }
    var st = lp._screenStream && lp._screenStream.getVideoTracks()[0];
    if (lp.isScreenShareEnabled && st && st.readyState === 'live') {
      lp._screenProducer = await this._sendTransport.produce({ track: st, appData: { source: 'screen' } });
      if (lp._screenPub) lp._screenPub._producer = lp._screenProducer;
    }
  };

  Room.prototype.disconnect = function () {
    this._closing = true;
    if (this._reconnectTimer) { clearTimeout(this._reconnectTimer); this._reconnectTimer = null; }
    this._teardownRemote();
    this._pubsByProducer = {};
    this._consumedProducers = {};
    this._pendingProducers = [];
    try { if (this._conn) { this._conn.send({ action: 'leave' }); this._conn.ws.close(); } } catch (e) { /* ignore */ }
    if (this.localParticipant) this.localParticipant._closeAll();
    if (this._audioCtx) { try { this._audioCtx.close(); } catch (e) { /* ignore */ } this._audioCtx = null; }
    this.state = 'disconnected';
  };

  // ── Expor (mesma forma do LiveKit) ──────────────────────────
  window.LivekitClient = {
    Room: Room,
    RoomEvent: RoomEvent,
    ParticipantEvent: ParticipantEvent,
    VideoPresets: VideoPresets,
    Track: {
      Kind: { Audio: 'audio', Video: 'video', Unknown: 'unknown' },
      Source: { Camera: 'camera', Microphone: 'microphone', ScreenShare: 'screen' },
    },
    __room: null,
  };
})();
