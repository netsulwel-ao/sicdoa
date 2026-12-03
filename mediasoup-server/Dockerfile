# mediasoup SFU — SICDOA (WebRTC)
FROM node:20-bullseye

WORKDIR /app

# Dependências de sistema necessárias para compilar o mediasoup-worker
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 make g++ \
    && rm -rf /var/lib/apt/lists/*

COPY package.json ./
RUN npm install --omit=dev

COPY server.js ./

# Sinalização (TCP) e média RTP (UDP)
EXPOSE 4443/tcp
EXPOSE 40000-40100/udp

ENV PORT=4443 \
    MEDIASOUP_WS_PATH=/ws \
    MEDIASOUP_LISTEN_IP=0.0.0.0

CMD ["node", "server.js"]
