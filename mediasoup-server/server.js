/*
 * SICDOA — SFU mediasoup (WebRTC) para o streaming das assembleias.
 *
 * Serviço Node.js auto-hospedado que substitui o LiveKit.
 * Recebe a sinalização WebRTC por WebSocket (autenticada por JWT HS256,
 * assinado pelo Django com o segredo partilhado WEBRTC_JWT_SECRET) e faz
 * o encaminhamento (SFU) do áudio/vídeo entre os participantes.
 *
 *   Browser  <--- WebSocket (sinalização) --->  este serviço
 *   Browser  <======= RTP/SRTP (média) =======>  mediasoup (UDP)
 */
'use strict';

const os = require('os');
const http = require('http');
const url = require('url');
require('dotenv').config();
const jwt = require('jsonwebtoken');
const { WebSocketServer } = require('ws');
const mediasoup = require('mediasoup');

// ── Configuração (variáveis de ambiente) ───────────────────────────────
const PORT = parseInt(process.env.PORT || '4443', 10);
const JWT_SECRET = process.env.WEBRTC_JWT_SECRET || '';
const LISTEN_IP = process.env.MEDIASOUP_LISTEN_IP || '0.0.0.0';
const ANNOUNCED_IP = process.env.MEDIASOUP_ANNOUNCED_IP || '';
const RTC_MIN_PORT = parseInt(process.env.RTC_MIN_PORT || '40000', 10);
const RTC_MAX_PORT = parseInt(process.env.RTC_MAX_PORT || '40100', 10);
const WS_PATH = process.env.MEDIASOUP_WS_PATH || '/ws';
const NUM_WORKERS = parseInt(process.env.MEDIASOUP_NUM_WORKERS || '0', 10) ||
  Math.max(1, Math.min(os.cpus().length, 4));

if (!JWT_SECRET) {
  console.error('[FATAL] WEBRTC_JWT_SECRET não definido. O serviço não pode validar tokens.');
  process.exit(1);
}

// Em produção, MEDIASOUP_ANNOUNCED_IP tem de ser o IP público do VPS.
// 127.0.0.1 / vazio só funciona quando cliente e servidor estão na mesma máquina.
if (!ANNOUNCED_IP || ANNOUNCED_IP === '127.0.0.1' || ANNOUNCED_IP === 'localhost') {
  console.warn(
    '[AVISO] MEDIASOUP_ANNOUNCED_IP=' + (ANNOUNCED_IP || '(vazio)') +
    ' — só funciona em desenvolvimento local. Em produção use o IP público do servidor.'
  );
}

// ── Codecs do router ───────────────────────────────────────────────────
// VP8 primeiro (preferido em Chrome/Firefox/Edge); H264 como alternativa
// para Safari/iOS. O mediasoup-client negoceia pelo primeiro codec comum.
const MEDIA_CODECS = [
  { kind: 'audio', mimeType: 'audio/opus', clockRate: 48000, channels: 2 },
  {
    kind: 'video', mimeType: 'video/VP8', clockRate: 90000,
    parameters: { 'x-google-start-bitrate': 1000 },
  },
  {
    kind: 'video', mimeType: 'video/H264', clockRate: 90000,
    parameters: {
      'packetization-mode': 1,
      'profile-level-id': '42e01f',
      'level-asymmetry-allowed': 1,
      'x-google-start-bitrate': 1000,
    },
  },
];
const WEBRTC_TRANSPORT_OPTIONS = {
  listenInfos: [
    {
      protocol: 'udp',
      ip: LISTEN_IP,
      announcedAddress: ANNOUNCED_IP || undefined,
      portRange: { min: RTC_MIN_PORT, max: RTC_MAX_PORT },
    },
    {
      protocol: 'tcp',
      ip: LISTEN_IP,
      announcedAddress: ANNOUNCED_IP || undefined,
      portRange: { min: RTC_MIN_PORT, max: RTC_MAX_PORT },
    },
  ],
  enableUdp: true,
  enableTcp: true,
  preferUdp: true,
  initialAvailableOutgoingBitrate: 1000000,
};

// ── Estado global ──────────────────────────────────────────────────────
let workers = [];
let nextWorkerIdx = 0;
const rooms = new Map(); // roomName -> { router, peers: Map<peerId, Peer>, audioObserver }

function log(...args) {
  console.log(new Date().toISOString(), ...args);
}

// ── Workers ────────────────────────────────────────────────────────────
async function createWorkers() {
  for (let i = 0; i < NUM_WORKERS; i++) {
    const worker = await mediasoup.createWorker({
      logLevel: 'warn',
      rtcMinPort: RTC_MIN_PORT,
      rtcMaxPort: RTC_MAX_PORT,
    });
    worker.on('died', (error) => {
      console.error('[FATAL] mediasoup worker morreu:', error);
      setTimeout(() => process.exit(1), 2000);
    });
    workers.push(worker);
    log(`worker #${worker.pid} criado`);
  }
}

// ── Salas ──────────────────────────────────────────────────────────────
async function getOrCreateRoom(roomName) {
  if (rooms.has(roomName)) return rooms.get(roomName);

  const worker = workers[nextWorkerIdx % workers.length];
  nextWorkerIdx++;

  const router = await worker.createRouter({ mediaCodecs: MEDIA_CODECS });

  // Observador de nível de áudio → deteta quem está a falar (active speaker).
  const audioObserver = await router.createAudioLevelObserver({
    maxEntries: 1,
    threshold: -65,
    interval: 500,
  });
  audioObserver.on('volumes', (volumes) => {
    for (const { producer, volume } of volumes) {
      const peer = findPeerByProducer(roomName, producer.id);
      if (peer) broadcast(roomName, { action: 'activeSpeaker', peerId: peer.id, volume });
    }
  });

  const room = { router, peers: new Map(), audioObserver };
  rooms.set(roomName, room);
  log(`sala criada: ${roomName}`);
  return room;
}

function findPeerByProducer(roomName, producerId) {
  const room = rooms.get(roomName);
  if (!room) return null;
  for (const peer of room.peers.values()) {
    if (peer.producers.has(producerId)) return peer;
  }
  return null;
}

function broadcast(roomName, message, excludePeerId = null) {
  const room = rooms.get(roomName);
  if (!room) return;
  const payload = JSON.stringify(message);
  for (const peer of room.peers.values()) {
    if (peer.id === excludePeerId) continue;
    if (peer.ws.readyState === peer.ws.OPEN) peer.ws.send(payload);
  }
}

// ── Peer ───────────────────────────────────────────────────────────────
class Peer {
  constructor(ws, { id, name, roomName, canPublish }) {
    this.ws = ws;
    this.id = id;
    this.name = name;
    this.roomName = roomName;
    this.canPublish = canPublish !== false;
    this.transports = new Map(); // transportId -> transport
    this.producers = new Map();  // producerId  -> producer
    this.consumers = new Map();  // consumerId  -> consumer
  }

  send(message) {
    if (this.ws.readyState === this.ws.OPEN) this.ws.send(JSON.stringify(message));
  }

  close() {
    for (const consumer of this.consumers.values()) { try { consumer.close(); } catch (e) { /* ignore */ } }
    for (const producer of this.producers.values()) {
      try { producer.close(); } catch (e) { /* ignore */ }
      broadcast(this.roomName, { action: 'producerClosed', producerId: producer.id }, this.id);
    }
    for (const transport of this.transports.values()) { try { transport.close(); } catch (e) { /* ignore */ } }
    this.consumers.clear();
    this.producers.clear();
    this.transports.clear();
  }
}

// ── Handlers de sinalização ────────────────────────────────────────────
async function handleMessage(peer, msg) {
  const action = msg.action;
  const room = rooms.get(peer.roomName);

  switch (action) {
    case 'getRouterRtpCapabilities':
      peer.send({ action: 'routerRtpCapabilities', rtpCapabilities: room.router.rtpCapabilities });
      break;

    case 'createWebRtcTransport': {
      const transport = await room.router.createWebRtcTransport({
        ...WEBRTC_TRANSPORT_OPTIONS,
        appData: { peerId: peer.id },
      });
      peer.transports.set(transport.id, transport);
      transport.on('dtlsstatechange', (state) => {
        if (state === 'closed') transport.close();
      });
      peer.send({
        action: 'webRtcTransportCreated',
        transportId: transport.id,
        iceParameters: transport.iceParameters,
        iceCandidates: transport.iceCandidates,
        dtlsParameters: transport.dtlsParameters,
      });
      break;
    }

    case 'connectWebRtcTransport': {
      const transport = peer.transports.get(msg.transportId);
      if (transport) await transport.connect({ dtlsParameters: msg.dtlsParameters });
      peer.send({ action: 'webRtcTransportConnected', transportId: msg.transportId });
      break;
    }

    case 'produce': {
      if (!peer.canPublish) {
        peer.send({ action: 'error', requestAction: action, message: 'Sem permissão para publicar média.' });
        break;
      }
      const transport = peer.transports.get(msg.transportId);
      if (!transport) { peer.send({ action: 'error', requestAction: action, message: 'Transport inválido.' }); break; }
      const producer = await transport.produce({
        kind: msg.kind,
        rtpParameters: msg.rtpParameters,
        appData: { ...(msg.appData || {}), peerId: peer.id, peerName: peer.name },
      });
      peer.producers.set(producer.id, producer);

      if (producer.kind === 'audio') {
        try { await room.audioObserver.addProducer({ producerId: producer.id }); } catch (e) { /* ignore */ }
      }
      producer.on('transportclose', () => {
        peer.producers.delete(producer.id);
        broadcast(peer.roomName, { action: 'producerClosed', producerId: producer.id }, peer.id);
      });

      peer.send({ action: 'produced', producerId: producer.id });
      broadcast(peer.roomName, {
        action: 'newProducer',
        producerId: producer.id,
        kind: producer.kind,
        peerId: peer.id,
        peerName: peer.name,
        appData: producer.appData,
      }, peer.id);
      break;
    }

    case 'consume': {
      const transport = peer.transports.get(msg.transportId);
      if (!transport) { peer.send({ action: 'error', requestAction: action, message: 'Transport inválido.' }); break; }
      if (!room.router.canConsume({ producerId: msg.producerId, rtpCapabilities: msg.rtpCapabilities })) {
        peer.send({ action: 'error', requestAction: action, message: 'Não é possível consumir este produtor.' });
        break;
      }
      const producerPeer = findPeerByProducer(peer.roomName, msg.producerId);
      const consumer = await transport.consume({
        producerId: msg.producerId,
        rtpCapabilities: msg.rtpCapabilities,
        paused: true,
      });
      peer.consumers.set(consumer.id, consumer);
      consumer.on('transportclose', () => peer.consumers.delete(consumer.id));
      consumer.on('producerclose', () => {
        peer.consumers.delete(consumer.id);
        peer.send({ action: 'consumerClosed', consumerId: consumer.id });
      });
      peer.send({
        action: 'consumed',
        consumerId: consumer.id,
        producerId: msg.producerId,
        kind: consumer.kind,
        rtpParameters: consumer.rtpParameters,
        peerId: producerPeer ? producerPeer.id : null,
        peerName: producerPeer ? producerPeer.name : null,
        appData: producerPeer && producerPeer.producers.get(msg.producerId)
          ? producerPeer.producers.get(msg.producerId).appData : {},
      });
      break;
    }

    case 'resumeConsumer': {
      const consumer = peer.consumers.get(msg.consumerId);
      if (consumer) await consumer.resume();
      break;
    }

    case 'pauseProducer': {
      const producer = peer.producers.get(msg.producerId);
      if (producer) await producer.pause();
      break;
    }

    case 'resumeProducer': {
      const producer = peer.producers.get(msg.producerId);
      if (producer) await producer.resume();
      break;
    }

    case 'closeProducer': {
      const producer = peer.producers.get(msg.producerId);
      if (producer) {
        peer.producers.delete(msg.producerId);
        producer.close();
        broadcast(peer.roomName, { action: 'producerClosed', producerId: msg.producerId }, peer.id);
      }
      break;
    }

    case 'getProducers': {
      const list = [];
      for (const other of room.peers.values()) {
        if (other.id === peer.id) continue;
        for (const producer of other.producers.values()) {
          list.push({
            producerId: producer.id,
            kind: producer.kind,
            peerId: other.id,
            peerName: other.name,
            appData: producer.appData,
          });
        }
      }
      peer.send({ action: 'producers', producers: list });
      break;
    }

    case 'getPeers': {
      const peers = [];
      for (const other of room.peers.values()) {
        if (other.id === peer.id) continue;
        peers.push({ peerId: other.id, peerName: other.name });
      }
      peer.send({ action: 'peers', peers });
      break;
    }

    case 'leave':
      peer.ws.close();
      break;

    default:
      peer.send({ action: 'error', requestAction: action, message: `Ação desconhecida: ${action}` });
  }
}

// ── Servidor HTTP + WebSocket ──────────────────────────────────────────
async function main() {
  await createWorkers();

  const httpServer = http.createServer((req, res) => {
    if (req.url === '/health') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        status: 'ok',
        workers: workers.length,
        rooms: rooms.size,
        uptime: process.uptime(),
      }));
      return;
    }
    res.writeHead(404);
    res.end('Not found');
  });

  const wss = new WebSocketServer({ server: httpServer, path: WS_PATH });

  wss.on('connection', async (ws, req) => {
    let payload;
    try {
      const token = url.parse(req.url, true).query.token || '';
      payload = jwt.verify(token, JWT_SECRET, { algorithms: ['HS256'] });
    } catch (e) {
      ws.close(4001, 'Token inválido');
      return;
    }

    const roomName = payload.room;
    if (!roomName) { ws.close(4002, 'Sala inválida'); return; }

    const room = await getOrCreateRoom(roomName);
    const peer = new Peer(ws, {
      id: payload.sub,
      name: payload.name || payload.sub,
      roomName,
      canPublish: payload.canPublish,
    });
    room.peers.set(peer.id, peer);
    log(`peer ligado: ${peer.name} (${peer.id}) → ${roomName} [${room.peers.size}]`);

    // Notificar os restantes e informar o recém-chegado de quem já cá está.
    broadcast(roomName, { action: 'peerJoined', peerId: peer.id, peerName: peer.name }, peer.id);
    for (const other of room.peers.values()) {
      if (other.id !== peer.id) {
        peer.send({ action: 'peerJoined', peerId: other.id, peerName: other.name });
      }
    }

    ws.on('message', async (raw) => {
      let msg;
      try { msg = JSON.parse(raw.toString()); } catch (e) { return; }
      try {
        await handleMessage(peer, msg);
      } catch (err) {
        console.error(`[erro sinalização] peer=${peer.id} action=${msg.action}:`, err.message);
        peer.send({ action: 'error', requestAction: msg.action, message: err.message });
      }
    });

    ws.on('close', () => {
      peer.close();
      room.peers.delete(peer.id);
      broadcast(roomName, { action: 'peerLeft', peerId: peer.id });
      log(`peer saiu: ${peer.name} (${peer.id}) → ${roomName} [${room.peers.size}]`);
      if (room.peers.size === 0) {
        try { room.router.close(); } catch (e) { /* ignore */ }
        rooms.delete(roomName);
        log(`sala encerrada: ${roomName}`);
      }
    });
  });

  httpServer.listen(PORT, LISTEN_IP, () => {
    log(`mediasoup SFU a escutar em ${LISTEN_IP}:${PORT} (ws path: ${WS_PATH})`);
    log(`RTP UDP range: ${RTC_MIN_PORT}-${RTC_MAX_PORT} | announced IP: ${ANNOUNCED_IP || '(auto)'}`);
  });

  process.on('SIGTERM', () => { log('SIGTERM — a encerrar...'); process.exit(0); });
  process.on('SIGINT', () => { log('SIGINT — a encerrar...'); process.exit(0); });
}

main().catch((err) => {
  console.error('Falha ao iniciar o SFU:', err);
  process.exit(1);
});
