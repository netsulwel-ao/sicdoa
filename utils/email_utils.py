"""
Utilitários de email para o sistema SICDOA.
Todas as funções retornam (sucesso: bool, mensagem: str).
O envio é síncrono para que o caller saiba o resultado real.
"""
import secrets
import string
import base64
import logging
import time
import requests
from django.core.mail import EmailMultiAlternatives
from django.conf import settings

logger = logging.getLogger(__name__)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def gerar_senha_aleatoria(tamanho=8):
    """Gera uma senha aleatória com letras, números e símbolos."""
    caracteres = string.ascii_letters + string.digits + "!@#$%&*"
    return ''.join(secrets.choice(caracteres) for _ in range(tamanho))


def _url_login():
    """URL absoluta da página de início de sessão."""
    from django.urls import reverse
    base = settings.SITE_URL.rstrip('/')
    return f"{base}{reverse('login')}"  


def _url_vaga(vaga):
    """URL absoluta da página pública da vaga."""
    base = settings.SITE_URL.rstrip('/')
    return f"{base}/vaga/{vaga.link_externo}/"
    

def _url_candidatura(vaga):
    """URL absoluta do formulário de candidatura da vaga."""
    base = settings.SITE_URL.rstrip('/')
    return f"{base}/candidatar/{vaga.link_externo}/"


def _enviar_sync(assunto, texto, html, destinatarios, anexos=None):
    """
    Envia email de forma síncrona.
    Usa o provider configurado em EMAIL_PROVIDER ('smtp' | 'brevo').
    Retorna (sucesso, mensagem).
    """
    if not destinatarios:
        return False, "Nenhum destinatário definido"
    provider = getattr(settings, 'EMAIL_PROVIDER', 'smtp')
    if provider == 'brevo':
        return _enviar_brevo(assunto, texto, html, destinatarios, anexos)
    return _enviar_smtp(assunto, texto, html, destinatarios, anexos)


def _enviar_smtp(assunto, texto, html, destinatarios, anexos=None):
    """Envia via SMTP (Django) com retry em falhas de conexão."""
    prefixo = getattr(settings, 'EMAIL_SUBJECT_PREFIX', '') or ''
    if prefixo and not assunto.startswith(prefixo):
        assunto = f'{prefixo}{assunto}'

    max_tentativas = 3
    ultimo_erro = None

    for tentativa in range(1, max_tentativas + 1):
        try:
            msg = EmailMultiAlternatives(
                subject=assunto,
                body=texto,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=destinatarios if isinstance(destinatarios, list) else [destinatarios],
            )
            if html:
                msg.attach_alternative(html, "text/html")
            if anexos:
                for nome_ficheiro, conteudo, mime_type in anexos:
                    msg.attach(nome_ficheiro, conteudo, mime_type)
            msg.send(fail_silently=False)
            logger.info("Email enviado para %s — assunto: %s", destinatarios, assunto)
            return True, "Email enviado com sucesso"
        except Exception as e:  # noqa: BLE001
            ultimo_erro = e
            logger.warning(
                "Tentativa %d/%d falhou para %s: %s",
                tentativa, max_tentativas, destinatarios, str(e),
            )
            if tentativa < max_tentativas:
                time.sleep(tentativa * 2)  # backoff: 2s, 4s

    logger.error(
        "Falha definitiva ao enviar email para %s após %d tentativas: %s",
        destinatarios, max_tentativas, str(ultimo_erro),
    )
    return False, f"Falha ao enviar email: {str(ultimo_erro)}"


def _enviar_brevo(assunto, texto, html, destinatarios, anexos=None):
    """Envia via API HTTP da Brevo (porta 443 — funciona em qualquer hosting)."""
    api_key = getattr(settings, 'BREVO_API_KEY', '')
    if not api_key:
        return False, "BREVO_API_KEY não configurada"

    prefixo = getattr(settings, 'EMAIL_SUBJECT_PREFIX', '') or ''
    if prefixo and not assunto.startswith(prefixo):
        assunto = f'{prefixo}{assunto}'

    to_list = [{"email": e.strip()}
               for e in (destinatarios if isinstance(destinatarios, list) else [destinatarios])]
    attachment_list = []
    if anexos:
        for nome_ficheiro, conteudo, mime_type in anexos:
            if isinstance(conteudo, str):
                conteudo = conteudo.encode()
            attachment_list.append({
                "name": nome_ficheiro,
                "content": base64.b64encode(conteudo).decode(),
                "contentType": mime_type,
            })

    payload = {
        "sender": {
            "name": getattr(settings, 'BREVO_SENDER_NAME', 'SICDOA'),
            "email": getattr(settings, 'BREVO_SENDER_EMAIL', ''),
        },
        "to": to_list,
        "subject": assunto,
        "htmlContent": html or texto,
        "textContent": texto,
    }
    if attachment_list:
        payload["attachment"] = attachment_list

    try:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            json=payload,
            headers={
                "api-key": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30,
        )
        if resp.ok:
            logger.info("Email enviado via Brevo para %s — assunto: %s", destinatarios, assunto)
            return True, "Email enviado com sucesso"
        logger.error("Brevo API %s: %s", resp.status_code, resp.text)
        return False, f"Falha ao enviar email: Brevo API error {resp.status_code}"
    except requests.RequestException as e:
        logger.error("Falha ao enviar email via Brevo: %s", str(e))
        return False, f"Falha ao enviar email: {str(e)}"


def _enviar(assunto, texto, html, destinatarios, anexos=None):
    """
    Envia email de forma não-bloqueante.
    Usa Celery quando REDIS_ENABLED=1, caso contrário usa threading.
    Retorna (sucesso, mensagem) imediatamente.
    """
    if not destinatarios:
        return False, "Nenhum destinatário definido"

    if getattr(settings, 'REDIS_ENABLED', False):
        try:
            from utils.tasks import enviar_email_task
            enviar_email_task.delay(assunto, texto, html, destinatarios, anexos=anexos)
            return True, "Email em envio"
        except Exception as e:  # noqa: BLE001
            logger.error("Falha ao enviar email via Celery: %s", str(e))
            return False, f"Falha ao enviar email: {str(e)}"

    import threading
    t = threading.Thread(
        target=_enviar_sync,
        args=(assunto, texto, html, destinatarios),
        kwargs={'anexos': anexos},
        daemon=True,
    )
    t.start()
    return True, "Email em envio"


# ─── Credenciais (HTML partilhado) ────────────────────────────────────────────

def construir_email_credenciais(nome, email, senha, link_login, mensagem_intro):
    """
    Constrói o HTML (compatível com os clientes de email) do email de credenciais.

    O email e a senha ficam em caixas isoladas com 'user-select: all', para que um
    único clique selecione o valor completo e a cópia não inclua espaços indesejados.
    Usa tabelas com role="presentation" para não interferir com leitores de ecrã.
    """
    return f"""<!DOCTYPE html>
<html lang="pt">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="margin:0;padding:0;background:#eef2f7;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7;">
  <tr><td align="center" style="padding:40px 16px;">
    <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:600px;max-width:600px;background:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 6px 24px rgba(15,23,42,.08);">
      <!-- Cabeçalho -->
      <tr><td bgcolor="#137fec" style="background:#137fec;padding:36px 40px;">
        <span style="display:inline-block;background:#ffffff;color:#137fec;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;padding:5px 12px;border-radius:999px;">SICDOA · CDOA</span>
        <h1 style="margin:16px 0 0;color:#ffffff;font-size:24px;line-height:1.3;font-weight:700;">Credenciais de Acesso</h1>
        <p style="margin:8px 0 0;color:#dbeafe;font-size:14px;">A sua conta está pronta a utilizar.</p>
      </td></tr>
      <!-- Introdução -->
      <tr><td style="padding:36px 40px 0;">
        <p style="margin:0 0 14px;color:#111827;font-size:16px;font-weight:600;">Prezado(a) {nome},</p>
        <p style="margin:0;color:#64748b;font-size:14px;line-height:1.7;">{mensagem_intro}</p>
      </td></tr>
      <!-- Credenciais -->
      <tr><td style="padding:24px 40px 0;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f0f7ff;border:1px solid #cfe3fb;border-radius:14px;">
          <tr><td style="padding:22px 24px;">
            <p style="margin:0 0 16px;font-size:12px;color:#2563eb;font-weight:700;text-transform:uppercase;letter-spacing:.07em;">As suas credenciais</p>
            <p style="margin:0 0 6px;font-size:12px;color:#64748b;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Email</p>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;border:1px solid #cfe3fb;border-radius:8px;">
              <tr><td style="-webkit-user-select:all;user-select:all;padding:12px 14px;font-size:15px;color:#0f172a;word-break:break-all;">{email}</td></tr>
            </table>
            <p style="margin:16px 0 6px;font-size:12px;color:#64748b;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Senha</p>
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;border:1px solid #cfe3fb;border-radius:8px;">
              <tr><td style="-webkit-user-select:all;user-select:all;padding:12px 14px;font-size:16px;color:#0f172a;letter-spacing:.14em;font-family:'Courier New',Consolas,monospace;">{senha}</td></tr>
            </table>
            <p style="margin:14px 0 0;font-size:12px;color:#64748b;line-height:1.5;">Clique sobre o email ou a senha para selecionar o valor completo e copie (Ctrl+C) sem espaços indesejados.</p>
          </td></tr>
        </table>
      </td></tr>
      <!-- Aviso de segurança -->
      <tr><td style="padding:20px 40px 0;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;">
          <tr><td style="padding:14px 16px;font-size:13px;color:#9a3412;line-height:1.5;"><strong>Por segurança:</strong> altere a sua senha no primeiro acesso.</td></tr>
        </table>
      </td></tr>
      <!-- Botão de acesso -->
      <tr><td align="center" style="padding:28px 40px 0;">
        <table role="presentation" cellpadding="0" cellspacing="0">
          <tr><td align="center" bgcolor="#137fec" style="background:#137fec;border-radius:10px;">
            <a href="{link_login}" style="display:inline-block;padding:15px 40px;font-size:15px;font-weight:600;color:#ffffff;text-decoration:none;border-radius:10px;">Iniciar sessão no SICDOA</a>
          </td></tr>
        </table>
        <p style="margin:16px 0 0;font-size:12px;color:#94a3b8;line-height:1.6;">Se o botão não funcionar, copie este link:<br><a href="{link_login}" style="color:#137fec;word-break:break-all;">{link_login}</a></p>
      </td></tr>
      <tr><td style="height:32px;line-height:32px;font-size:0;">&nbsp;</td></tr>
      <!-- Rodapé -->
      <tr><td bgcolor="#f8fafc" style="background:#f8fafc;padding:22px 40px;border-top:1px solid #e5e7eb;">
        <p style="margin:0;color:#94a3b8;font-size:12px;line-height:1.5;">© 2026 CDOA Sistema · Câmara dos Despachantes Oficiais de Angola</p>
        <p style="margin:6px 0 0;color:#cbd5e1;font-size:11px;">Esta é uma mensagem automática, por favor não responda.</p>
      </td></tr>
    </table>
  </td></tr>
</table>
</body>
</html>"""


# ─── Colaboradores ────────────────────────────────────────────────────────────

def enviar_senha_colaborador(colaborador, senha):
    """Envia credenciais de acesso ao colaborador."""
    if not colaborador.email:
        return False, "Colaborador não possui email cadastrado"

    assunto = "As suas credenciais de acesso — SICDOA"
    link_login = _url_login()

    texto = f"""Prezado(a) {colaborador.nome},

Foram criadas as suas credenciais de acesso ao Sistema SICDOA:

  Email : {colaborador.email}
  Senha : {senha}

Inicie sessão em: {link_login}

Por favor, aceda ao sistema e altere a sua senha no primeiro login.

Atenciosamente,
Equipa SICDOA
"""

    html = construir_email_credenciais(
        nome=colaborador.nome,
        email=colaborador.email,
        senha=senha,
        link_login=link_login,
        mensagem_intro="A sua conta no Sistema SICDOA foi criada. Utilize as credenciais abaixo para aceder.",
    )
    return _enviar(assunto, texto, html, colaborador.email)



def enviar_convocatoria_entrevista(entrevista):
    """Envia convocatória de entrevista ao candidato."""
    cand = entrevista.candidatura
    if not cand.email:
        return False, "Candidato não possui email"

    data_fmt = entrevista.data_hora.strftime("%d/%m/%Y às %H:%M")
    tipo_label = dict([
        ('Presencial', 'Presencial'),
        ('Online', 'Online / Videochamada'),
        ('Telefonica', 'Telefónica'),
    ]).get(entrevista.tipo, entrevista.tipo)

    local_info = entrevista.local_link or "A confirmar"
    entrevistador_info = entrevista.entrevistador or "A confirmar"
    link_vaga = _url_vaga(cand.vaga)

    assunto = f"Convocatória para Entrevista — {cand.vaga.titulo}"
    texto = f"""Prezado(a) {cand.nome},

Temos o prazer de o(a) convidar para uma entrevista referente à vaga "{cand.vaga.titulo}".

Detalhes da entrevista:
  Data e Hora  : {data_fmt}
  Tipo         : {tipo_label}
  Local / Link : {local_info}
  Entrevistador: {entrevistador_info}

Ver detalhes da vaga: {link_vaga}

Por favor, confirme a sua presença respondendo a este email.

Atenciosamente,
Equipa de Recrutamento — SICDOA
"""
    html = f"""
<!DOCTYPE html><html lang="pt">
<head><link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css"></head>
<body style="margin:0;padding:0;background:#f6f7f8;font-family:'Segoe UI',Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0">
  <tr><td align="center" style="padding:40px 20px;">
    <table width="560" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,.08);">
      <tr><td style="background:linear-gradient(135deg,#137fec,#0ea5e9);padding:32px 40px;">
        <h1 style="margin:0;color:#fff;font-size:22px;font-weight:700;">CDOA Sistema</h1>
        <p style="margin:6px 0 0;color:rgba(255,255,255,.85);font-size:14px;">Convocatória para Entrevista</p>
      </td></tr>
      <tr><td style="padding:36px 40px;">
        <p style="margin:0 0 16px;color:#374151;font-size:15px;">Prezado(a) <strong>{cand.nome}</strong>,</p>
        <p style="margin:0 0 24px;color:#6b7280;font-size:14px;line-height:1.6;">
          Temos o prazer de o(a) convidar para uma entrevista referente à vaga <strong>{cand.vaga.titulo}</strong>.
        </p>
        <table width="100%" cellpadding="0" cellspacing="0" style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;margin-bottom:24px;">
          <tr><td style="padding:20px 24px;">
            <p style="margin:0 0 14px;font-size:13px;color:#1d4ed8;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Detalhes da Entrevista</p>
            <table cellpadding="0" cellspacing="0">
              <tr><td style="padding:4px 0;font-size:14px;color:#6b7280;width:130px;"><i class="fa-regular fa-calendar" style="margin-right:6px;"></i> Data e Hora</td><td style="padding:4px 0;font-size:14px;color:#111827;font-weight:600;">{data_fmt}</td></tr>
              <tr><td style="padding:4px 0;font-size:14px;color:#6b7280;"><i class="fas fa-bullseye" style="margin-right:6px;"></i> Tipo</td><td style="padding:4px 0;font-size:14px;color:#111827;">{tipo_label}</td></tr>
              <tr><td style="padding:4px 0;font-size:14px;color:#6b7280;"><i class="fas fa-map-marker-alt" style="margin-right:6px;"></i> Local / Link</td><td style="padding:4px 0;font-size:14px;color:#111827;">{local_info}</td></tr>
              <tr><td style="padding:4px 0;font-size:14px;color:#6b7280;"><i class="fas fa-user" style="margin-right:6px;"></i> Entrevistador</td><td style="padding:4px 0;font-size:14px;color:#111827;">{entrevistador_info}</td></tr>
            </table>
          </td></tr>
        </table>
        <p style="margin:0 0 16px;color:#6b7280;font-size:13px;">Por favor, confirme a sua presença respondendo a este email.</p>
        <table width="100%" cellpadding="0" cellspacing="0">
          <tr><td align="center">
            <a href="{link_vaga}" style="display:inline-block;background:#137fec;color:#ffffff;text-decoration:none;font-size:14px;font-weight:600;padding:12px 28px;border-radius:10px;">
              Ver detalhes da vaga
            </a>
          </td></tr>
        </table>
      </td></tr>
      <tr><td style="background:#f9fafb;padding:20px 40px;border-top:1px solid #e5e7eb;">
        <p style="margin:0;color:#9ca3af;font-size:12px;">© 2026 CDOA Sistema · Câmara dos Despachantes Oficiais de Angola</p>
      </td></tr>
    </table>
  </td></tr>
</table>
</body></html>
"""
    return _enviar(assunto, texto, html, cand.email)


def enviar_resultado_candidatura(candidatura):
    """Envia email de aprovação ou rejeição ao candidato."""
    if not candidatura.email:
        return False, "Candidato não possui email"

    aprovado = candidatura.estado == 'Aprovado'
    link_vaga = _url_vaga(candidatura.vaga)
    assunto = f"{'Aprovação' if aprovado else 'Resultado'} da sua candidatura — {candidatura.vaga.titulo}"

    if aprovado:
        texto = f"""Prezado(a) {candidatura.nome},

Temos o prazer de informar que a sua candidatura para a vaga "{candidatura.vaga.titulo}" foi APROVADA.

Entraremos em contacto brevemente para os próximos passos do processo de integração.

Ver detalhes da vaga: {link_vaga}

Parabéns e bem-vindo(a) à equipa!

Atenciosamente,
Equipa de Recrutamento — SICDOA
"""
        cor_header = "linear-gradient(135deg,#16a34a,#15803d)"
        icone = '<i class="fas fa-check-circle"></i>'
        titulo_header = "Candidatura Aprovada"
        corpo_html = f"""
        <p style="margin:0 0 16px;color:#374151;font-size:15px;">Prezado(a) <strong>{candidatura.nome}</strong>,</p>
        <p style="margin:0 0 20px;color:#6b7280;font-size:14px;line-height:1.6;">
          Temos o prazer de informar que a sua candidatura para a vaga <strong>{candidatura.vaga.titulo}</strong> foi <strong style="color:#16a34a;">APROVADA</strong>.
        </p>
        <div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;padding:20px 24px;margin-bottom:24px;">
          <p style="margin:0;font-size:14px;color:#15803d;"><i class="fas fa-trophy" style="margin-right:6px;color:#15803d;"></i> Parabéns! Entraremos em contacto brevemente para os próximos passos do processo de integração.</p>
        </div>
        <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:8px;">
          <tr><td align="center">
            <a href="{link_vaga}" style="display:inline-block;background:#16a34a;color:#ffffff;text-decoration:none;font-size:14px;font-weight:600;padding:12px 28px;border-radius:10px;">
              Ver detalhes da vaga
            </a>
          </td></tr>
        </table>
"""
    else:
        texto = f"""Prezado(a) {candidatura.nome},

Agradecemos o seu interesse na vaga "{candidatura.vaga.titulo}".

Após análise cuidadosa do seu perfil, informamos que não foi possível avançar com a sua candidatura neste momento.

Guardamos o seu perfil para futuras oportunidades.

Atenciosamente,
Equipa de Recrutamento — SICDOA
"""
        cor_header = "linear-gradient(135deg,#6b7280,#4b5563)"
        icone = '<i class="fas fa-clipboard-list"></i>'
        titulo_header = "Resultado da Candidatura"
        corpo_html = f"""
        <p style="margin:0 0 16px;color:#374151;font-size:15px;">Prezado(a) <strong>{candidatura.nome}</strong>,</p>
        <p style="margin:0 0 20px;color:#6b7280;font-size:14px;line-height:1.6;">
          Agradecemos o seu interesse na vaga <strong>{candidatura.vaga.titulo}</strong>. Após análise cuidadosa, informamos que não foi possível avançar com a sua candidatura neste momento.
        </p>
        <div style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:10px;padding:20px 24px;margin-bottom:24px;">
          <p style="margin:0;font-size:14px;color:#6b7280;">O seu perfil ficará guardado para futuras oportunidades.</p>
        </div>
"""

    html = f"""
<!DOCTYPE html><html lang="pt">
<head><link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css"></head>
<body style="margin:0;padding:0;background:#f6f7f8;font-family:'Segoe UI',Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0">
  <tr><td align="center" style="padding:40px 20px;">
    <table width="560" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 4px 20px rgba(0,0,0,.08);">
      <tr><td style="background:{cor_header};padding:32px 40px;">
        <h1 style="margin:0;color:#fff;font-size:22px;font-weight:700;">CDOA Sistema</h1>
        <p style="margin:6px 0 0;color:rgba(255,255,255,.85);font-size:14px;">{icone} {titulo_header}</p>
      </td></tr>
      <tr><td style="padding:36px 40px;">{corpo_html}</td></tr>
      <tr><td style="background:#f9fafb;padding:20px 40px;border-top:1px solid #e5e7eb;">
        <p style="margin:0;color:#9ca3af;font-size:12px;">© 2026 CDOA Sistema · Câmara dos Despachantes Oficiais de Angola</p>
      </td></tr>
    </table>
  </td></tr>
</table>
</body></html>
"""
    return _enviar(assunto, texto, html, candidatura.email)
