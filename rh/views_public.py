from django.shortcuts import render, get_object_or_404
from django.http import HttpResponse, Http404
from django.core import signing
from .models import Vaga, Candidatura

_CANDIDATURA_PDF_SALT = 'candidatura-banca-comprovante'


def candidatura_externa_view(request, link_uuid):
    """Formulário público de candidatura via link único"""
    try:
        vaga = Vaga.objects.get(link_externo=link_uuid, estado='Aberta')
    except Vaga.DoesNotExist:
        raise Http404("Vaga não encontrada ou encerrada")

    if request.method == 'POST':
        nome = request.POST.get('nome', '').strip()
        email = request.POST.get('email', '').strip()

        if not nome or not email:
            return render(request, 'rh/public/candidatura_form.html', {
                'vaga': vaga,
                'erro': 'Nome e email são obrigatórios.',
                'form_data': request.POST,
            })

        # Verificar email duplicado
        if vaga.candidaturas.filter(email=email).exists():
            return render(request, 'rh/public/candidatura_form.html', {
                'vaga': vaga,
                'erro': 'Já existe uma candidatura com este email para esta vaga.',
                'form_data': request.POST,
            })

        candidatura = Candidatura.objects.create(
            vaga=vaga,
            nome=nome,
            email=email,
            telefone=request.POST.get('telefone', '').strip(),
            carta_motivacao=request.POST.get('carta_motivacao', '').strip(),
        )

        # Anexar CV se enviado
        if 'cv' in request.FILES:
            candidatura.cv = request.FILES['cv']
            candidatura.save()

        pdf_token = signing.dumps({'c': candidatura.pk}, salt=_CANDIDATURA_PDF_SALT)
        return render(request, 'rh/public/candidatura_sucesso.html', {
            'vaga': vaga,
            'candidatura': candidatura,
            'pdf_token': pdf_token,
        })

    return render(request, 'rh/public/candidatura_form.html', {
        'vaga': vaga,
    })


def vaga_publica_view(request, link_uuid):
    """Visualização pública da vaga"""
    try:
        vaga = Vaga.objects.get(link_externo=link_uuid, estado='Aberta')
    except Vaga.DoesNotExist:
        raise Http404("Vaga não encontrada ou encerrada")

    return render(request, 'rh/public/vaga_detalhe.html', {
        'vaga': vaga,
    })


def _gerar_pdf_candidatura_banca(candidatura):
    """Gera a ficha/comprovativo de candidatura (banca) em PDF — layout oficial preto/cinza.
    Retorna um BytesIO com o PDF gerado em memoria."""
    import io
    import os
    import qrcode as _qr
    from django.utils import timezone
    from django.utils.html import escape as _esc
    from utils.format_kz import fmt_kz
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    )
    from reportlab.platypus.flowables import HRFlowable
    try:
        from reportlab.platypus import Image as RLImage
    except ImportError:
        RLImage = None

    vaga = candidatura.vaga
    banca = vaga.banca

    PAGE_W, PAGE_H = A4
    MARGIN = 1.6 * cm
    W = PAGE_W - 2 * MARGIN

    COR_PRETO = colors.HexColor('#111827')
    COR_CINZA = colors.HexColor('#6b7280')
    COR_CINZA_ESCURO = colors.HexColor('#374151')
    COR_LINHA = colors.HexColor('#d1d5db')
    COR_FUNDO = colors.HexColor('#f3f4f6')

    def st(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=9, textColor=COR_PRETO, leading=12)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    def _safe(text):
        if text is None:
            return '—'
        text = str(text).strip()
        return _esc(text) if text else '—'

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=1.4 * cm, bottomMargin=1.7 * cm,
        title=f'Ficha de Candidatura - {vaga.titulo}',
        author=(banca.nome if banca else 'SICDOA'),
    )

    story = []

    # ── Cabeçalho institucional (identidade da banca) ──
    nome_banca = _safe(banca.nome) if banca else 'BANCA'
    col_logo = Paragraph('', st('e', fontSize=1))
    if banca and banca.logo and RLImage:
        try:
            _logo_path = banca.logo.path
            if os.path.exists(_logo_path):
                col_logo = RLImage(_logo_path, width=2.4 * cm, height=1.7 * cm, kind='proportional')
        except Exception:
            col_logo = Paragraph('', st('e', fontSize=1))

    info_linhas = [f'<font size="11"><b>{nome_banca}</b></font>']
    if banca and banca.nif:
        info_linhas.append(f'<font size="8" color="#6b7280">NIF: {_safe(banca.nif)}</font>')
    morada = banca.endereco if banca else ''
    if morada:
        info_linhas.append(f'<font size="8" color="#6b7280">Endereço: {_safe(morada)}</font>')
    elif banca:
        loc = ', '.join([p for p in [banca.municipio, banca.provincia] if p])
        if loc:
            info_linhas.append(f'<font size="8" color="#6b7280">Localização: {_safe(loc)}</font>')
    contactos = []
    if banca and banca.telefone:
        contactos.append(f'Tel: {_safe(banca.telefone)}')
    if banca and banca.email:
        contactos.append(f'Email: {_safe(banca.email)}')
    if contactos:
        info_linhas.append(f'<font size="8" color="#6b7280">{"  ·  ".join(contactos)}</font>')
    inst_par = Paragraph('<br/>'.join(info_linhas), st('inst', fontSize=9, leading=12))

    header = Table([[col_logo, inst_par]], colWidths=[3.0 * cm, W - 3.0 * cm])
    header.setStyle(TableStyle([
        ('VALIGN', (0, 0), (0, 0), 'MIDDLE'),
        ('VALIGN', (1, 0), (1, 0), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(header)
    story.append(Spacer(1, 0.35 * cm))
    story.append(HRFlowable(width='100%', thickness=0.8, color=COR_PRETO, spaceAfter=0))

    # ── Título ──
    story.append(Spacer(1, 0.6 * cm))
    story.append(Paragraph('FICHA DE CANDIDATURA',
                           st('titulo', fontSize=15, leading=18, alignment=TA_CENTER, fontName='Helvetica-Bold')))
    story.append(Spacer(1, 0.12 * cm))
    story.append(Paragraph('Recrutamento',
                           st('sub', fontSize=9, alignment=TA_CENTER, textColor=COR_CINZA)))

    def secao(titulo):
        story.append(Spacer(1, 0.55 * cm))
        story.append(Paragraph(titulo.upper(),
                               st('sec', fontSize=9, fontName='Helvetica-Bold', textColor=COR_PRETO)))
        story.append(Spacer(1, 0.1 * cm))
        story.append(HRFlowable(width='100%', thickness=0.5, color=COR_LINHA, spaceAfter=0))
        story.append(Spacer(1, 0.22 * cm))

    def kv_table(rows):
        data = [[Paragraph(k, st('k', fontSize=8.5, textColor=COR_CINZA)),
                 Paragraph(v, st('v', fontSize=9.5))] for k, v in rows]
        t = Table(data, colWidths=[W * 0.34, W * 0.66])
        t.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 3.5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3.5),
            ('LINEBELOW', (0, 0), (-1, -2), 0.4, COR_LINHA),
        ]))
        story.append(t)

    # ── 1. Vaga ──
    secao('1. Identificação da vaga')
    vaga_rows = [('Título da vaga', _safe(vaga.titulo))]
    if vaga.departamento:
        vaga_rows.append(('Departamento', _safe(vaga.departamento)))
    if vaga.filial:
        vaga_rows.append(('Filial', _safe(vaga.filial.provincia)))
    vaga_rows.append(('Número de vagas', _safe(vaga.vagas_numero)))
    vaga_rows.append(('Estado', _safe(vaga.get_estado_display())))
    if vaga.salario_min or vaga.salario_max:
        sal = ''
        if vaga.salario_min:
            sal += fmt_kz(vaga.salario_min)
        if vaga.salario_min and vaga.salario_max:
            sal += ' - '
        if vaga.salario_max:
            sal += fmt_kz(vaga.salario_max)
        vaga_rows.append(('Remuneração', f'{sal} Kz'))
    if vaga.data_encerramento:
        vaga_rows.append(('Data de encerramento', vaga.data_encerramento.strftime('%d/%m/%Y')))
    kv_table(vaga_rows)

    # ── 2. Candidato ──
    secao('2. Dados do candidato')
    kv_table([
        ('Nome completo', _safe(candidatura.nome)),
        ('Email', _safe(candidatura.email)),
        ('Telefone', _safe(candidatura.telefone)),
    ])

    # ── 3. Documentos ──
    secao('3. Documentos anexados')
    cv_nome = candidatura.cv.name.split('/')[-1] if candidatura.cv else ''
    kv_table([('Currículo', _safe(cv_nome))])

    # ── 4. Carta de motivação (opcional) ──
    if candidatura.carta_motivacao:
        secao('4. Carta de motivação')
        carta_txt = _esc(candidatura.carta_motivacao).replace('\n', '<br/>')
        story.append(Paragraph(carta_txt, st('carta', fontSize=9, leading=12.5)))

    # ── Nota / comprovativo ──
    criado = timezone.localtime(candidatura.criado_em)
    story.append(Spacer(1, 0.7 * cm))
    nota_txt = (
        f'Candidatura registada em <b>{criado.strftime("%d/%m/%Y às %H:%M")}</b> '
        f'com a referência <b>#{candidatura.pk}</b>. Este documento é gerado automaticamente '
        f'pelo SICDOA e serve como comprovativo da submissão da candidatura.'
    )
    nota = Table([[Paragraph(nota_txt, st('nota', fontSize=8.5, textColor=COR_CINZA_ESCURO, leading=11))]],
                 colWidths=[W])
    nota.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), COR_FUNDO),
        ('BOX', (0, 0), (-1, -1), 0.5, COR_LINHA),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(nota)

    # ── QR de verificação + assinatura ──
    story.append(Spacer(1, 1.1 * cm))
    qr_data = (
        '=== COMPROVATIVO DE CANDIDATURA ===\n'
        f'Referencia: #{candidatura.pk}\n'
        f'Banca: {banca.nome if banca else "-"}\n'
        f'Vaga: {vaga.titulo}\n'
        f'Candidato: {candidatura.nome}\n'
        f'Data: {criado.strftime("%d/%m/%Y %H:%M")}\n'
    )
    try:
        _qr_buf = io.BytesIO()
        _qr_obj = _qr.QRCode(version=1, box_size=8, border=2)
        _qr_obj.add_data(qr_data)
        _qr_obj.make(fit=True)
        _qr_obj.make_image(fill_color='black', back_color='white').save(_qr_buf, format='PNG')
        _qr_buf.seek(0)
        qr_img = RLImage(_qr_buf, width=2.2 * cm, height=2.2 * cm) if RLImage else Paragraph('', st('e', fontSize=1))
    except Exception:
        qr_img = Paragraph('', st('e', fontSize=1))

    assin_par = Paragraph(
        '__________________________________<br/>'
        '<font size="8" color="#6b7280">Assinatura do responsável de recrutamento</font>',
        st('assin', fontSize=9, alignment=TA_RIGHT, leading=12)
    )
    rodape = Table([[qr_img, assin_par]], colWidths=[2.6 * cm, W - 2.6 * cm])
    rodape.setStyle(TableStyle([
        ('VALIGN', (0, 0), (0, 0), 'BOTTOM'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('VALIGN', (1, 0), (1, 0), 'BOTTOM'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(rodape)

    def _rodape_pagina(canvas, d):
        canvas.saveState()
        canvas.setStrokeColor(COR_LINHA)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN, 1.35 * cm, PAGE_W - MARGIN, 1.35 * cm)
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(COR_CINZA)
        canvas.drawString(MARGIN, 1.05 * cm, f'SICDOA · Comprovativo de candidatura #{candidatura.pk}')
        canvas.drawRightString(PAGE_W - MARGIN, 1.05 * cm, f'Página {d.page}')
        canvas.restoreState()

    doc.build(story, onFirstPage=_rodape_pagina, onLaterPages=_rodape_pagina)
    buffer.seek(0)
    return buffer


def candidatura_pdf_view(request, token):
    """Download publico do comprovativo de candidatura (banca) — token assinado, sem login."""
    try:
        data = signing.loads(token, salt=_CANDIDATURA_PDF_SALT, max_age=60 * 60 * 24 * 60)
        pk = data.get('c')
    except Exception:
        raise Http404('Link inválido ou expirado.')
    candidatura = get_object_or_404(Candidatura, pk=pk)
    buffer = _gerar_pdf_candidatura_banca(candidatura)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="ficha_candidatura_{candidatura.pk}.pdf"'
    return response
