/* ═══════════════════════════════════════════════════════════════
   ASSEMBLEIA_RECORDING.JS — Gravação do streaming (WebRTC Recording)

   - O anfitrião/mesa grava a reunião no browser (MediaRecorder).
   - Vídeo: composição (grelha) dos vídeos visíveis num <canvas>.
   - Áudio: mixagem (Web Audio) das vozes dos participantes.
   - Upload direto para o Cloudinary via assinatura gerada no servidor.
   - Despachantes podem depois ver e descarregar a gravação.
   ═══════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var DATA = window.MEET_DATA || {};
  var PK = DATA.assembleia_id || 0;
  var PODE_GRAVAR = !!DATA.pode_gravar;
  var RECORDING_ENABLED = !!DATA.recording_enabled;
  var CSRF = (document.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';

  var state = {
    rec: null,
    chunks: [],
    upload: null,
    startedAt: 0,
    canvas: null,
    ctx: null,
    raf: null,
    stream: null,
    timer: null,
    gravando: false,
  };

  // Promessa resolvida quando a gravação termina (upload concluído).
  var paradoResolve = null;

  // ── Toast minimalista (não depende de outros módulos) ───────
  function toast(msg, cor) {
    var el = document.createElement('div');
    el.style.cssText =
      'position:fixed;top:18px;left:50%;transform:translateX(-50%);z-index:9999;' +
      'background:' + (cor || '#334155') + ';color:#fff;padding:10px 18px;border-radius:10px;' +
      'font-size:13px;font-weight:600;box-shadow:0 6px 24px rgba(0,0,0,0.35);max-width:90vw;';
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(function () { el.style.transition = 'opacity .4s'; el.style.opacity = '0'; }, 3200);
    setTimeout(function () { el.remove(); }, 3700);
  }

  function fmtDuracao(seg) {
    if (!seg && seg !== 0) return '—';
    var m = Math.floor(seg / 60), s = seg % 60;
    return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }
  function fmtTamanho(bytes) {
    if (!bytes) return '—';
    var mb = bytes / (1024 * 1024);
    return mb >= 1024 ? (mb / 1024).toFixed(2) + ' GB' : mb.toFixed(1) + ' MB';
  }

  // ── Composição de vídeo (canvas) ────────────────────────────
  function drawCover(ctx, v, x, y, w, h) {
    var vw = v.videoWidth, vh = v.videoHeight;
    if (!vw || !vh) return;
    var scale = Math.max(w / vw, h / vh);
    var dw = vw * scale, dh = vh * scale;
    var dx = x + (w - dw) / 2, dy = y + (h - dh) / 2;
    ctx.save();
    ctx.beginPath(); ctx.rect(x, y, w, h); ctx.clip();
    try { ctx.drawImage(v, dx, dy, dw, dh); } catch (e) { /* ignore */ }
    ctx.restore();
  }

  function drawFrameOnce() {
    if (!state.canvas) return;
    var ctx = state.ctx;
    var W = state.canvas.width, H = state.canvas.height;
    ctx.fillStyle = '#0f1117';
    ctx.fillRect(0, 0, W, H);

    var nodes = document.querySelectorAll('#app-root video');
    var list = [];
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i].videoWidth > 0 && nodes[i].style.display !== 'none' && list.indexOf(nodes[i]) === -1) {
        list.push(nodes[i]);
      }
    }
    var n = list.length;
    if (!n) return;
    var cols = Math.ceil(Math.sqrt(n));
    var rows = Math.ceil(n / cols);
    var cw = Math.floor(W / cols);
    var ch = Math.floor(H / rows);
    for (var k = 0; k < n; k++) {
      drawCover(ctx, list[k], (k % cols) * cw, Math.floor(k / cols) * ch, cw, ch);
    }
  }

  // Loop de composição próprio (não usa requestAnimationFrame): o rAF é
  // suspenso quando o separador fica em segundo plano, o que congelava o
  // vídeo gravado. Com setTimeout a composição continua a ser redesenhada
  // (o browser reduz o ritmo, mas não a zero).
  function loopDraw() {
    if (!state.canvas) return;
    drawFrameOnce();
    state.raf = setTimeout(loopDraw, 40);
  }

  function buildStream() {
    var canvas = document.createElement('canvas');
    canvas.width = 1280;
    canvas.height = 720;
    state.canvas = canvas;
    state.ctx = canvas.getContext('2d');
    loopDraw();

    var stream = canvas.captureStream(25);

    // Áudio: mix produzido pelo adaptador WebRTC (vozes de todos + microfone local)
    var room = window.LivekitClient && window.LivekitClient.__room;
    if (room) {
      if (!room.recordingAudioTrack && room._ensureAudioGraph) room._ensureAudioGraph();
      if (room.recordingAudioTrack) {
        try { stream.addTrack(room.recordingAudioTrack); } catch (e) { /* ignore */ }
      }
    }
    state.stream = stream;
    return stream;
  }

  function stopCanvas() {
    if (state.raf) { clearTimeout(state.raf); state.raf = null; }
    if (state.stream) {
      try { state.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { /* ignore */ }
      state.stream = null;
    }
    state.canvas = null;
    state.ctx = null;
  }

  function pickMime() {
    var opts = [
      'video/webm;codecs=vp8,opus',
      'video/webm;codecs=vp9,opus',
      'video/webm',
    ];
    for (var i = 0; i < opts.length; i++) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported(opts[i])) return opts[i];
    }
    return '';
  }

  // ── Botão de gravação ───────────────────────────────────────
  function updateBtn() {
    var btn = document.getElementById('btn-record');
    if (!btn) return;
    var icon = btn.querySelector('i');
    var label = btn.querySelector('span');
    if (state.gravando) {
      btn.classList.add('meet-btn-danger');
      if (icon) icon.className = 'fas fa-stop-circle';
      if (label) label.textContent = 'Parar';
      btn.title = 'Parar gravação';
    } else {
      btn.classList.remove('meet-btn-danger');
      if (icon) icon.className = 'fas fa-circle';
      if (label) label.textContent = 'Gravar';
      btn.title = 'Iniciar gravação';
    }
  }

  function startTimer() {
    stopTimer();
    var el = document.getElementById('record-timer');
    state.timer = setInterval(function () {
      var s = Math.round((Date.now() - state.startedAt) / 1000);
      if (el) { el.classList.remove('hidden'); el.textContent = fmtDuracao(s); }
    }, 1000);
  }
  function stopTimer() {
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    var el = document.getElementById('record-timer');
    if (el) { el.classList.add('hidden'); el.textContent = ''; }
  }

  async function iniciar() {
    if (!RECORDING_ENABLED) { toast('Gravação não está configurada.', '#ef4444'); return; }
    if (!PODE_GRAVAR) { toast('Sem permissão para gravar.', '#ef4444'); return; }
    if (state.rec) return;
    if (!window.MediaRecorder || !HTMLCanvasElement.prototype.captureStream) {
      toast('Este browser não suporta gravação.', '#ef4444');
      return;
    }

    var btn = document.getElementById('btn-record');
    if (btn) btn.disabled = true;

    // Cria o gravador ANTES de avisar o servidor: evita deixar a assembleia
    // marcada como 'Gravando' quando o browser não consegue gravar.
    var stream = buildStream();
    var mime = pickMime();
    try {
      state.rec = mime
        ? new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 2500000, audioBitsPerSecond: 128000 })
        : new MediaRecorder(stream);
    } catch (e) {
      try { state.rec = new MediaRecorder(stream); } catch (e2) {
        toast('Não foi possível iniciar o gravador.', '#ef4444');
        stopCanvas();
        if (btn) btn.disabled = false;
        return;
      }
    }

    var data;
    try {
      var r = await fetch('/governanca/api/recording/iniciar/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': CSRF },
        body: JSON.stringify({ assembleia_id: PK }),
      });
      data = await r.json();
    } catch (e) {
      toast('Erro de ligação ao servidor.', '#ef4444');
      state.rec = null; stopCanvas();
      if (btn) btn.disabled = false;
      return;
    }
    if (data.status !== 'ok') {
      toast(data.message || 'Não foi possível iniciar a gravação.', '#ef4444');
      state.rec = null; stopCanvas();
      if (btn) btn.disabled = false;
      return;
    }
    state.upload = {
      url: data.upload_url,
      apiKey: data.api_key,
      timestamp: data.timestamp,
      signature: data.signature,
      folder: data.folder,
      publicId: data.public_id,
    };
    state.chunks = [];

    state.rec.ondataavailable = function (e) { if (e.data && e.data.size) state.chunks.push(e.data); };
    state.rec.onstop = finalizar;
    state.rec.start(2000);

    state.startedAt = Date.now();
    state.gravando = true;
    if (btn) btn.disabled = false;
    updateBtn();
    startTimer();
    toast('Gravação iniciada', '#dc2626');
  }

  function parar() {
    if (!state.rec || state.rec.state === 'inactive') return;
    try { state.rec.stop(); } catch (e) { /* ignore */ }
  }

  function estaGravando() {
    return !!state.gravando;
  }

  // Para a gravação e devolve uma promessa que só resolve quando o envio ao
  // armazenamento termina (usado ao encerrar a assembleia).
  function pararEEnviar() {
    return new Promise(function (resolve) {
      if (!state.gravando || !state.rec || state.rec.state === 'inactive') {
        resolve();
        return;
      }
      paradoResolve = resolve;
      toast('A finalizar e enviar a gravação...', '#334155');
      parar();
      // Salvaguarda: não bloquear indefinidamente se o upload falhar.
      setTimeout(function () {
        var r = paradoResolve;
        paradoResolve = null;
        if (r) r();
      }, 180000);
    });
  }

  async function finalizar() {
    try {
      await _finalizar();
    } finally {
      // Liberta quem estiver à espera do fim da gravação (ex.: encerrar assembleia)
      var r = paradoResolve;
      paradoResolve = null;
      if (r) r();
    }
  }

  async function _finalizar() {
    var duracao = Math.round((Date.now() - state.startedAt) / 1000);
    var type = (state.rec && state.rec.mimeType) || 'video/webm';
    var blob = new Blob(state.chunks, { type: type });
    state.rec = null;
    state.gravando = false;
    updateBtn();
    stopTimer();
    stopCanvas();

    if (!blob.size) {
      toast('Gravação vazia — nada para guardar.', '#f59e0b');
      fetch('/governanca/api/recording/concluir/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': CSRF },
        body: JSON.stringify({ assembleia_id: PK, erro: true }),
      }).catch(function () {});
      return;
    }

    toast('A enviar gravação para o armazenamento...', '#334155');
    try {
      var form = new FormData();
      form.append('file', blob, 'gravacao.webm');
      form.append('api_key', state.upload.apiKey);
      form.append('timestamp', String(state.upload.timestamp));
      form.append('signature', state.upload.signature);
      form.append('folder', state.upload.folder);
      form.append('public_id', state.upload.publicId);

      var resp = await fetch(state.upload.url, { method: 'POST', body: form });
      var upData = await resp.json().catch(function () { return {}; });
      if (!resp.ok || upData.error) {
        throw new Error((upData.error && upData.error.message) || ('HTTP ' + resp.status));
      }

      await fetch('/governanca/api/recording/concluir/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': CSRF },
        body: JSON.stringify({
          assembleia_id: PK,
          duracao: duracao,
          tamanho: upData.bytes || blob.size,
          public_id: upData.public_id,
          url: upData.secure_url,
        }),
      });
      toast('Gravação guardada e disponível para consulta.', '#16a34a');
    } catch (e) {
      await fetch('/governanca/api/recording/concluir/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': CSRF },
        body: JSON.stringify({ assembleia_id: PK, erro: true, duracao: duracao, tamanho: blob.size }),
      }).catch(function () {});
      toast('Falha ao enviar a gravação: ' + e.message, '#ef4444');
    }
  }

  // ── Modal de gravações (ver/descarregar) ────────────────────
  function injectStyles() {
    if (document.getElementById('rec-styles')) return;
    var css = document.createElement('style');
    css.id = 'rec-styles';
    css.textContent = [
      '.rec-card{border:1px solid rgba(255,255,255,.1);border-radius:14px;padding:14px;',
      'background:linear-gradient(135deg,rgba(99,102,241,.12),rgba(139,92,246,.06));}',
      '.rec-head{display:flex;gap:12px;align-items:flex-start;}',
      '.rec-thumb{width:44px;height:44px;border-radius:12px;flex:0 0 auto;display:flex;',
      'align-items:center;justify-content:center;font-size:18px;color:#fff;',
      'background:linear-gradient(135deg,#6366f1,#8b5cf6);box-shadow:0 6px 16px rgba(99,102,241,.4);}',
      '.rec-title{display:flex;align-items:center;justify-content:space-between;gap:10px;}',
      '.rec-meta{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;}',
      '.rec-chip{display:inline-flex;align-items:center;gap:5px;font-size:11px;color:#c7d2fe;',
      'background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.08);padding:3px 9px;border-radius:999px;}',
      '.rec-chip i{font-size:10px;opacity:.85;}',
      '.rec-actions{display:flex;gap:8px;margin-top:12px;}',
      '.rec-act{flex:1;display:inline-flex;align-items:center;justify-content:center;gap:7px;',
      'padding:10px 14px;border-radius:11px;font-size:12.5px;font-weight:600;cursor:pointer;',
      'border:1px solid transparent;transition:transform .15s,box-shadow .15s;font-family:inherit;}',
      '.rec-act:hover{transform:translateY(-1px);}',
      '.rec-act-primary{background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;box-shadow:0 6px 18px rgba(99,102,241,.35);}',
      '.rec-act-ghost{background:rgba(255,255,255,.06);color:#e2e8f0;border-color:rgba(255,255,255,.12);}',
      '.rec-act-ghost:hover{background:rgba(255,255,255,.12);}',
      '.rec-act-danger{background:rgba(239,68,68,.12);color:#fca5a5;border-color:rgba(239,68,68,.3);}',
      '.rec-act-danger:hover{background:rgba(239,68,68,.2);}',
      '.rec-processing{display:flex;align-items:center;justify-content:center;gap:8px;margin-top:12px;',
      'font-size:12px;color:#94a3b8;}',
      '@keyframes rec-pulse{0%,100%{opacity:1;}50%{opacity:.55;}}',
    ].join('');
    document.head.appendChild(css);
  }

  function msg(txt, cor) {
    return '<div style="text-align:center;padding:30px 14px;color:' + (cor || '#94a3b8') + ';font-size:13px;line-height:1.5;">' + txt + '</div>';
  }

  function statusBadge(status) {
    var cores = {
      'Gravando': '#dc2626', 'Processando': '#f59e0b',
      'Disponivel': '#16a34a', 'Erro': '#ef4444',
    };
    var c = cores[status] || '#64748b';
    var anim = status === 'Gravando' ? 'animation:rec-pulse 1.4s ease-in-out infinite;' : '';
    return '<span style="display:inline-flex;align-items:center;gap:5px;background:' + c + ';color:#fff;' +
      'padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;' + anim + '">' +
      '<span style="width:6px;height:6px;border-radius:50%;background:#fff;opacity:.9;"></span>' + (status || '—') + '</span>';
  }

  function fmtData(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    var p = function (n) { return (n < 10 ? '0' : '') + n; };
    return p(d.getDate()) + '/' + p(d.getMonth() + 1) + '/' + d.getFullYear() + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }

  function renderItem(g) {
    var disponivel = g.status === 'Disponivel';
    var data = fmtData(g.concluida_em || g.iniciada_em);

    var meta = ['<span class="rec-chip"><i class="fas fa-clock"></i>' + fmtDuracao(g.duracao) + '</span>'];
    if (g.tamanho) meta.push('<span class="rec-chip"><i class="fas fa-database"></i>' + fmtTamanho(g.tamanho) + '</span>');
    if (data) meta.push('<span class="rec-chip"><i class="fas fa-calendar-day"></i>' + data + '</span>');

    var acoes = disponivel
      ? '<div class="rec-actions">' +
          '<button id="rec-ver" class="rec-act rec-act-primary"><i class="fas fa-play"></i> Ver</button>' +
          '<button id="rec-baixar" class="rec-act rec-act-ghost"><i class="fas fa-download"></i> Baixar</button>' +
        '</div>'
      : '<div class="rec-processing"><i class="fas fa-spinner fa-spin"></i> A gravação ainda está a ser processada.</div>';

    var apagar = '';
    if (PODE_GRAVAR && g.status !== 'Gravando') {
      apagar = '<div class="rec-actions"><button id="rec-apagar" class="rec-act rec-act-danger">' +
        '<i class="fas fa-trash"></i> Apagar gravação</button></div>';
    }

    return '' +
      '<div class="rec-card">' +
        '<div class="rec-head">' +
          '<div class="rec-thumb"><i class="fas fa-video"></i></div>' +
          '<div style="flex:1;min-width:0;">' +
            '<div class="rec-title">' +
              '<span style="font-size:13px;font-weight:700;color:#e2e8f0;">Gravação da assembleia</span>' +
              statusBadge(g.status) +
            '</div>' +
            '<div class="rec-meta">' + meta.join('') + '</div>' +
          '</div>' +
        '</div>' +
        acoes +
        apagar +
      '</div>';
  }

  async function apagarGravacao() {
    var pergunta = 'Tem a certeza que deseja apagar esta gravação? Esta ação é irreversível.';
    var ok;
    if (typeof window.showConfirm === 'function') {
      ok = await window.showConfirm('Apagar gravação', pergunta, 'Apagar', 'danger');
    } else {
      ok = window.confirm(pergunta);
    }
    if (!ok) return;
    fetch('/governanca/api/assembleia/' + PK + '/recording/apagar/', {
      method: 'POST',
      headers: { 'X-CSRFToken': CSRF },
    })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.status !== 'ok') { toast(data.message || 'Não foi possível apagar.', '#ef4444'); return; }
        toast('Gravação apagada.', '#16a34a');
        carregarLista();
      })
      .catch(function () { toast('Erro de ligação.', '#ef4444'); });
  }

  function abrirUrl(download) {
    fetch('/governanca/api/assembleia/' + PK + '/recording/download/' + (download ? '?download=1' : ''))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.status !== 'ok') { toast(data.message || 'Gravação indisponível.', '#ef4444'); return; }
        if (download) {
          var a = document.createElement('a');
          a.href = data.url;
          a.download = '';
          document.body.appendChild(a);
          a.click();
          a.remove();
        } else {
          window.open(data.url, '_blank');
        }
      })
      .catch(function () { toast('Erro de ligação.', '#ef4444'); });
  }

  function carregarLista() {
    var body = document.getElementById('recordings-body');
    if (!body) return;
    body.innerHTML = msg('<i class="fas fa-spinner fa-spin"></i> A carregar...');
    fetch('/governanca/api/assembleia/' + PK + '/recording/listar/')
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data.recording_enabled) { body.innerHTML = msg('<i class="fas fa-video-slash" style="font-size:22px;display:block;margin-bottom:8px;opacity:.5;"></i>A gravação não está configurada.'); return; }
        var g = data.gravacao;
        if (!g) { body.innerHTML = msg('<i class="fas fa-photo-film" style="font-size:22px;display:block;margin-bottom:8px;opacity:.5;"></i>Ainda não existem gravações para esta assembleia.'); return; }
        body.innerHTML = renderItem(g);
        var v = document.getElementById('rec-ver');
        var b = document.getElementById('rec-baixar');
        var d = document.getElementById('rec-apagar');
        if (v) v.addEventListener('click', function () { abrirUrl(false); });
        if (b) b.addEventListener('click', function () { abrirUrl(true); });
        if (d) d.addEventListener('click', apagarGravacao);
      })
      .catch(function () { body.innerHTML = msg('Erro ao carregar as gravações.'); });
  }

  function abrirModal() {
    var modal = document.getElementById('recordings-modal');
    if (!modal) return;
    modal.style.display = 'flex';
    carregarLista();
  }
  function fecharModal() {
    var modal = document.getElementById('recordings-modal');
    if (modal) modal.style.display = 'none';
  }

  // ── Integração ──────────────────────────────────────────────
  function bind() {
    if (RECORDING_ENABLED) injectStyles();
    var recBtn = document.getElementById('btn-record');
    if (recBtn) {
      recBtn.addEventListener('click', function () {
        if (state.gravando) parar(); else iniciar();
      });
    }
    var listBtn = document.getElementById('btn-recordings');
    if (listBtn) listBtn.addEventListener('click', abrirModal);

    var modal = document.getElementById('recordings-modal');
    if (modal) {
      modal.addEventListener('click', function (e) {
        if (e.target === modal) fecharModal();
      });
      modal.querySelectorAll('[data-close-recordings]').forEach(function (b) {
        b.addEventListener('click', fecharModal);
      });
    }

    // Avisar antes de sair com uma gravação em curso
    window.addEventListener('beforeunload', function (e) {
      if (state.gravando) { e.preventDefault(); e.returnValue = ''; }
    });
  }

  window.MEET_REC = {
    onEstado: function (status) {
      // Atualização em tempo real vinda por WebSocket
      var modal = document.getElementById('recordings-modal');
      if (modal && modal.style.display !== 'none') carregarLista();
    },
    iniciar: iniciar,
    parar: parar,
    estaGravando: estaGravando,
    pararEEnviar: pararEEnviar,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bind);
  } else {
    bind();
  }
})();
