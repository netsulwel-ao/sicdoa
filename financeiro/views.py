import json
import io
import logging
import html as _html_mod
from decimal import Decimal
from django.core.serializers.json import DjangoJSONEncoder
from django.views.generic import ListView, CreateView, DetailView, UpdateView, TemplateView
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.contrib.messages.views import SuccessMessageMixin
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from django.db import models as db_models, transaction
from django.db.models import Q, Count, Prefetch, Sum, Value
from django.views.decorators.http import require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt

from django.conf import settings

from users.auth_decorators import requer_sessao_ativa
from users.permissoes import _is_admin_ou_acesso_total
from clientes.models import Cliente
from aduaneiro.models import DeclaracaoUnica
from .models import (
    FacturaCliente, ReciboCliente, NotaCredito, NotaDebito,
    FacturaRecibo, HistoricoFinanceiro, registrar_historico,
    RequisicaoFundo, RequisicaoFundoLinha, FaturaEletronica,
    ConfiguracaoAGT, SerieFaturaEletronica,
)
from .forms import (
    FacturaClienteForm, ReciboClienteForm, ReciboClienteUpdateForm,
    NotaCreditoForm, NotaDebitoForm, FacturaReciboForm,
    RequisicaoFundoForm, RequisicaoFundoLinhaForm, FaturaEletronicaForm,
    ConfiguracaoAGTForm, SerieFaturaEletronicaForm,
)
from . import agt_service
from . import agt_callbacks
from utils.format_kz import fmt_kz

logger = logging.getLogger(__name__)


def parse_valor_monetario(valor_str):
    """
    Parse flexível para valores monetários.
    Suporta: 2000000, 2.000.000, 2,000000, 2000000.00, 2.000.000,00, etc.
    Levanta ValueError se o valor não puder ser parseado.
    """
    valor_str = valor_str.strip().replace(' ', '')
    
    if not valor_str:
        raise ValueError('Valor monetário vazio')
    
    # Se tem vírgula, é formato europeu (1.234.567,89)
    if ',' in valor_str:
        valor_str = valor_str.replace('.', '').replace(',', '.')
    # Se tem ponto, precisa validar se é separador de milhar ou decimal
    elif '.' in valor_str:
        partes = valor_str.split('.')
        if len(partes) > 2:
            valor_str = valor_str.replace('.', '')
        elif len(partes) == 2 and len(partes[1]) == 3:
            valor_str = valor_str.replace('.', '')
    
    resultado = Decimal(valor_str)
    if resultado < 0:
        raise ValueError('Valor monetário negativo')
    return resultado


def _safe(text):
    """Escapa caracteres HTML/XML especiais para prevenir XSS em PDFs e emails."""
    if not text:
        return ''
    return _html_mod.escape(str(text))


# ── Fatura Final: que linhas ficam na fatura vs Nota de Débito ────────────
# A Fatura Final contém APENAS Honorários/Licenciamento/Inerentes.
# Todas as restantes despesas vão para Nota(s) de Débito.
TIPOS_FATURA_FINAL = frozenset({'Honorários', 'Licenciamento', 'Inerentes'})

DESP_TAXAS_FATURA = frozenset({'Direitos Aduaneiros', 'Taxa Administrativa', 'Inspeção Sanitária',
                               'Multas e Desdobramento', 'Multas'})
DESP_EMOL_FATURA = frozenset({'JUP', 'Factura de Exportação', 'Emissão DAR'})


def _linha_na_fatura_final(linha):
    """True se a linha da RF deve ficar na Fatura Final."""
    tc = (linha.tipo_custo or '').strip()
    dt = (linha.despesa_tipo or '').strip()
    if tc == 'Honorários do Despachante' or dt.startswith('Honorário'):
        return True
    return dt in TIPOS_FATURA_FINAL


def _mapear_linhas_fatura_final(linhas, taxa_iva='14'):
    """Classifica as linhas da Fatura Final nos campos da FacturaCliente.

    Retorna (honorarios, taxas, emolumentos, operacionais, iva, retencao, total).
    A retenção incide sobre Honorários + Inerentes + Licenciamento.
    """
    honorarios = Decimal('0')
    taxas_aduaneiras = Decimal('0')
    emolumentos = Decimal('0')
    despesas_operacionais = Decimal('0')

    for linha in linhas:
        valor = linha.valor or Decimal('0')
        if not valor:
            continue
        tc = (linha.tipo_custo or '').strip()
        dt = (linha.despesa_tipo or '').strip()
        if tc == 'Honorários do Despachante' or dt.startswith('Honorário'):
            honorarios += valor
        elif tc == 'Impostos e Taxas Aduaneiras (AGT)':
            taxas_aduaneiras += valor
        elif tc == 'Despesas Portuárias e Terminais':
            emolumentos += valor
        elif tc in ('Logística e Transporte', 'Outros') or not tc:
            if dt in DESP_TAXAS_FATURA:
                taxas_aduaneiras += valor
            elif dt in DESP_EMOL_FATURA:
                emolumentos += valor
            else:
                despesas_operacionais += valor
        else:
            despesas_operacionais += valor

    try:
        retencao_pct = Decimal(taxa_iva or '14') / Decimal('100')
    except Exception:
        retencao_pct = Decimal('14') / Decimal('100')
    base_retencao = sum(
        (linha.valor or 0) for linha in linhas
        if (linha.tipo_custo or '').strip() == 'Honorários do Despachante'
        or (linha.despesa_tipo or '').strip() in ('Inerentes', 'Licenciamento')
    )
    retencao = (base_retencao * retencao_pct).quantize(Decimal('0.01'))

    subtotal = honorarios + taxas_aduaneiras + emolumentos + despesas_operacionais
    iva = Decimal('0.00')
    return honorarios, taxas_aduaneiras, emolumentos, despesas_operacionais, iva, retencao, subtotal + retencao


def _carregar_assinatura(usuario_id):
    """Carrega a assinatura digital de um utilizador e retorna um ReportLab Image ou None."""
    if not usuario_id:
        return None
    try:
        from users.models import Usuario
        usuario = Usuario.objects.get(id=usuario_id)
        raw = getattr(usuario, 'assinatura', '') or ''
        if raw.startswith('data:image/png;base64,'):
            import base64 as _b64
            from reportlab.platypus import Image as RLImage
            from io import BytesIO
            img_data = _b64.b64decode(raw.split(',', 1)[1])
            img_buf = BytesIO(img_data)
            return RLImage(img_buf, width=3*cm, height=0.6*cm)
    except Exception:
        pass
    return None


def _user_tem_acesso_total(request):
    """True APENAS para papel=Administrador. Despachantes NUNCA têm acesso total cross-tenant."""
    papel = request.session.get('usuario', {}).get('papel', '')
    return papel in ('Administrador', 'Super Administrador')


def _is_colaborador_institucional(request):
    """True para Colaborador Institucional — acesso global nos relatórios."""
    papel = request.session.get('usuario', {}).get('papel', '')
    return papel == 'Colaborador Institucional'


def _tem_acesso_global(request):
    """True se o utilizador deve ver dados globais (admin ou Colaborador Institucional)."""
    return _user_tem_acesso_total(request) or _is_colaborador_institucional(request)


def _tem_escopo_filial(perm_set, filial_id=None):
    """True se o user está escopeado a uma filial (por filial_id ou permissão)."""
    if filial_id:
        return True
    return any(p in (perm_set or set()) for p in ('gerir_filial', 'gerir_financeiro', 'gerir_financeiro_filial',))


def _pode_escrever(request):
    """True se o user pode escrever no módulo financeiro (não é apenas auditor)."""
    papel = request.session.get('usuario', {}).get('papel', '')
    # Administradores são apenas visualizadores no módulo financeiro
    if papel in ('Administrador', 'Super Administrador'):
        return False
    if papel == 'Despachante Oficial':
        return True
    from users.permissoes import usuario_tem_permissao, _is_admin_ou_acesso_total
    if _is_admin_ou_acesso_total(request):
        return False
    # Colaboradores Institucionais com permissões de escrita específicas NÃO são apenas auditores
    if papel == 'Colaborador Institucional':
        if usuario_tem_permissao(request, 'gerir_financeiro') or \
           usuario_tem_permissao(request, 'gerir_financeiro_filial'):
            return True
    # Colaboradores da banca (tipo_usuario == 'colaborador') com permissão de escrita
    if request.session.get('tipo_usuario') == 'colaborador':
        if usuario_tem_permissao(request, 'gerir_financeiro') or \
           usuario_tem_permissao(request, 'gerir_financeiro_filial'):
            return True
    # Apenas acesso_auditoria (sem permissões de escrita) → apenas leitura
    if usuario_tem_permissao(request, 'acesso_auditoria'):
        return False
    return False


def requer_escrita_financeira(view_func):
    """Decorator: bloqueia acesso de escrita a auditores."""
    def wrapper(request, *args, **kwargs):
        if not _pode_escrever(request):
            messages.error(request, 'Operação não permitida. Auditores têm acesso apenas de leitura.')
            referer = request.META.get('HTTP_REFERER')
            if referer:
                return redirect(referer)
            return redirect('financeiro:requisicao_lista')
        return view_func(request, *args, **kwargs)
    return wrapper


def safe_pdf(view_func):
    """Decorator que captura erros em PDF views e retorna 500 amigável."""
    def wrapper(request, *args, **kwargs):
        try:
            return view_func(request, *args, **kwargs)
        except Exception:
            logger.exception("Erro ao gerar PDF")
            return HttpResponse(
                '<html><body><h3>Erro ao gerar PDF</h3>'
                '<p>Ocorreu um erro interno. Tente novamente ou contacte o suporte.</p>'
                '<a href="javascript:history.back()">Voltar</a></body></html>',
                status=500, content_type='text/html',
            )
    return wrapper


def _base_context(request):
    """Contexto comum com os dados do utilizador e respetivas permissões."""
    usuario = request.session.get('usuario')
    from users.permissoes import get_usuario_permissoes
    return {
        'usuario': usuario,
        'papel': (usuario or {}).get('papel', ''),
        'nome': (usuario or {}).get('nome', ''),
        'user_permissoes': get_usuario_permissoes(request),
        'pode_escrever': _pode_escrever(request),
    }


class BaseContextMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(_base_context(self.request))
        return context

    def _resolve_usuario_id(self):
        """Retorna o usuario_id efectivo para filtragem de dados."""
        banca_usuario_id = self.request.session.get('banca_usuario_id')
        if banca_usuario_id:
            return banca_usuario_id
        return self.request.session.get('usuario_id')

    def _get_user_cliente_filter(self):
        if _tem_acesso_global(self.request):
            return {}
        from users.permissoes import get_usuario_permissoes
        perm_set = get_usuario_permissoes(self.request)
        banca_id = self.request.session.get('banca_id')
        if not banca_id:
            usuario_id = self._resolve_usuario_id()
            if not usuario_id:
                return {}
            return {'cliente__usuario_id': usuario_id}
        filtro = {'banca_id': banca_id}
        filial_id = self.request.session.get('colaborador_filial_id')
        if _tem_escopo_filial(perm_set, filial_id) and filial_id:
            filtro['filial_id'] = filial_id
        return filtro

    def _get_user_filter_direct(self):
        if _tem_acesso_global(self.request):
            return {}
        from users.permissoes import get_usuario_permissoes
        perm_set = get_usuario_permissoes(self.request)
        banca_id = self.request.session.get('banca_id')
        if not banca_id:
            usuario_id = self._resolve_usuario_id()
            if not usuario_id:
                return {}
            return {'banca__usuario_id': usuario_id}
        filtro = {'banca_id': banca_id}
        filial_id = self.request.session.get('colaborador_filial_id')
        if _tem_escopo_filial(perm_set, filial_id) and filial_id:
            filtro['filial_id'] = filial_id
        return filtro


# ─── Requisições de Fundos ─────────────────────────────────────────────────

@method_decorator(requer_sessao_ativa, name='dispatch')
class RequisicaoFundoListView(BaseContextMixin, ListView):
    model = RequisicaoFundo
    template_name = 'financeiro/requisicao_fundo_lista.html'
    context_object_name = 'requisicoes'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'processo_aduaneiro')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_requisicao__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'requisicoes'
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class RequisicaoFundoCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
    model = RequisicaoFundo
    form_class = RequisicaoFundoForm
    template_name = 'financeiro/requisicao_fundo_form.html'
    success_message = "Requisição de Fundos criada com sucesso!"

    def get_success_url(self):
        return reverse('financeiro:requisicao_detalhe', kwargs={'pk': self.object.pk})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def form_valid(self, form):
        form.instance.criado_por_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.criado_por_nome = usuario_data.get('nome', '')
        banca_id = self.request.session.get('banca_id')
        filial_id = self.request.session.get('colaborador_filial_id')
        if not banca_id:
            from rh.models import Colaborador as _Col
            tipo = self.request.session.get('tipo_usuario', '')
            if tipo == 'colaborador':
                cid = self.request.session.get('colaborador_id')
                col = _Col.objects.select_related('banca', 'filial').filter(pk=cid).first()
            else:
                uid = self.request.session.get('usuario_id')
                col = _Col.objects.select_related('banca', 'filial').filter(usuario_id=uid).first()
            if col and col.banca_id:
                banca_id = col.banca_id
                self.request.session['banca_id'] = banca_id
                if col.filial_id and not filial_id:
                    filial_id = col.filial_id
                    self.request.session['colaborador_filial_id'] = filial_id
        if not banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('Não é possível criar requisições sem uma Banca registada.')
        form.instance.banca_id = banca_id
        form.instance.filial_id = filial_id
        if banca_id and form.instance.cliente and form.instance.cliente.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
        if banca_id and form.instance.processo_aduaneiro and getattr(form.instance.processo_aduaneiro, 'banca_id', None) and form.instance.processo_aduaneiro.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('O processo aduaneiro seleccionado não pertence à sua banca.')
        response = super().form_valid(form)
        self._salvar_custos(self.object)
        self.object._recalcular_totais()
        self.object._gerar_assinatura_digital()
        self.object.save(update_fields=[
            'subtotal_geral', 'iva_honorarios', 'retencao', 'total_geral',
            'assinatura_digital',
        ])
        registrar_historico(
            'Requisicao', self.object.pk, self.object.numero_requisicao, 'Criada',
            estado_novo='Pendente', valor=self.object.total_geral,
            utilizador_id=self.object.criado_por_id, utilizador_nome=self.object.criado_por_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response

    def _salvar_custos(self, requisicao):
        import re
        prefix = 'custo_'
        custo_indices = set()
        for key in self.request.POST:
            m = re.match(rf'^{prefix}(\d+)_descricao$', key)
            if m:
                custo_indices.add(int(m.group(1)))
        for i in sorted(custo_indices):
            descricao = self.request.POST.get(f'{prefix}{i}_descricao', '').strip()
            if not descricao:
                continue
            documentada = self.request.POST.get(f'{prefix}{i}_documentada') == 'true'
            despesa_tipo = self.request.POST.get(f'{prefix}{i}_despesa_tipo', '').strip()
            valor_raw = self.request.POST.get(f'{prefix}{i}_valor', '0').strip()
            
            logger.debug(f"CUSTO DEBUG [CREATE]: descricao={descricao}, valor_raw='{valor_raw}'")
            
            try:
                valor = parse_valor_monetario(valor_raw)
            except ValueError:
                logger.warning("CUSTO DEBUG [CREATE]: valor inválido '%s', ignorando", valor_raw)
                continue
            
            logger.debug(f"CUSTO DEBUG [CREATE]: valor_raw='{valor_raw}' => valor={valor}")
            
            # Honorários do Despachante: mínimo 45.000 KZ
            if despesa_tipo == 'Honorários' and valor < Decimal('45000'):
                valor = Decimal('45000')
            
            documento = self.request.FILES.get(f'{prefix}{i}_documento_justificativo')
            tipo_custo = 'Honorários do Despachante' if despesa_tipo == 'Honorários' else 'Outras Despesas'
            linha = RequisicaoFundoLinha(
                requisicao=requisicao,
                tipo_custo=tipo_custo,
                descricao=descricao,
                documentada=documentada,
                despesa_tipo=despesa_tipo if despesa_tipo else None,
                valor=valor,
                ordem=requisicao.linhas.count() + 1
            )
            if documento:
                linha.documento_justificativo = documento
            linha.save()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Nova Requisição de Fundos"
        context['requisicao'] = context.get('object') or self.object
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'requisicoes'
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
class RequisicaoFundoDetailView(BaseContextMixin, DetailView):
    model = RequisicaoFundo
    template_name = 'financeiro/requisicao_fundo_detalhe.html'
    context_object_name = 'requisicao'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'processo_aduaneiro', 'banca')
        qs = qs.prefetch_related(
            Prefetch('linhas', queryset=RequisicaoFundoLinha.objects.order_by('ordem'),
                     to_attr='linhas_ordenadas'),
            'facturas',
        )
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'requisicoes'
        all_linhas = self.object.linhas_ordenadas
        context['linhas'] = all_linhas
        linhas_doc = [l for l in all_linhas if l.documentada]
        linhas_nao_doc = [l for l in all_linhas if not l.documentada]
        context['linhas_documentadas'] = linhas_doc
        context['linhas_nao_documentadas'] = linhas_nao_doc
        context['subtotal_documentadas'] = sum((l.valor or 0) for l in linhas_doc)
        context['subtotal_nao_documentadas'] = sum((l.valor or 0) for l in linhas_nao_doc)
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='Requisicao', documento_id=self.object.pk
        )[:20]

        # Verificar se já existe Factura-Recibo associada (via FacturaCliente)
        facturas = self.object.facturas.all()
        context['tem_factura_recibo'] = FacturaRecibo.objects.filter(factura__in=facturas).exists()

        # Notas de Crédito geradas automaticamente para esta requisição
        # (motivos exactos novo + legado — evita colisão entre RF-2026/001 e RF-2026/0010)
        context['notas_credito_rf'] = NotaCredito.objects.filter(
            cliente_id=self.object.cliente_id,
            motivo__in=_motivos_nc_requisicao(self.object.numero_requisicao),
        ).order_by('-data_criacao')

        # Formulário inline para adicionar custos
        context['custo_form'] = RequisicaoFundoLinhaForm()
        context['despesas_documentadas'] = RequisicaoFundoLinha.DESPESAS_DOCUMENTADAS
        context['despesas_nao_documentadas'] = RequisicaoFundoLinha.DESPESAS_NAODOCUMENTADAS
        context['despesas_documentadas_json'] = json.dumps(RequisicaoFundoLinha.DESPESAS_DOCUMENTADAS)
        context['despesas_nao_documentadas_json'] = json.dumps(RequisicaoFundoLinha.DESPESAS_NAODOCUMENTADAS)
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class RequisicaoFundoUpdateView(BaseContextMixin, SuccessMessageMixin, UpdateView):
    model = RequisicaoFundo
    form_class = RequisicaoFundoForm
    template_name = 'financeiro/requisicao_fundo_form.html'
    success_message = "Requisição de Fundos actualizada com sucesso!"

    def get_success_url(self):
        return reverse('financeiro:requisicao_detalhe', kwargs={'pk': self.object.pk})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_queryset(self):
        qs = super().get_queryset()
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs
    
    def get_form(self, form_class=None):
        """Bloqueia edição de requisições em estado final (Aceite/Rejeitada)"""
        form = super().get_form(form_class)
        
        # Bloquear edição se requisição foi aceite ou rejeitada
        if self.object and self.object.estado in ('Aceite', 'Rejeitada'):
            for field in form.fields:
                form.fields[field].disabled = True
                form.fields[field].widget.attrs['readonly'] = True
        
        return form
    
    def form_valid(self, form):
        # Verificar se requisição está em estado editável
        if self.object.estado in ('Aceite', 'Rejeitada'):
            from django.contrib import messages
            messages.error(self.request, 
                f"Não é possível editar uma requisição em estado {self.object.get_estado_display()}")
            return self.form_invalid(form)
        
        response = super().form_valid(form)
        self.object.linhas.all().delete()
        self._salvar_custos(self.object)
        self.object._recalcular_totais()
        self.object._gerar_assinatura_digital()
        self.object.save(update_fields=[
            'subtotal_geral', 'iva_honorarios', 'retencao', 'total_geral',
            'assinatura_digital',
        ])


    def _salvar_custos(self, requisicao):
        import re
        prefix = 'custo_'
        custo_indices = set()
        for key in self.request.POST:
            m = re.match(rf'^{prefix}(\d+)_descricao$', key)
            if m:
                custo_indices.add(int(m.group(1)))
        for i in sorted(custo_indices):
            descricao = self.request.POST.get(f'{prefix}{i}_descricao', '').strip()
            if not descricao:
                continue
            documentada = self.request.POST.get(f'{prefix}{i}_documentada') == 'true'
            despesa_tipo = self.request.POST.get(f'{prefix}{i}_despesa_tipo', '').strip()
            valor_raw = self.request.POST.get(f'{prefix}{i}_valor', '0').strip()
            
            logger.debug(f"CUSTO DEBUG [UPDATE]: descricao={descricao}, valor_raw='{valor_raw}'")
            
            try:
                valor = parse_valor_monetario(valor_raw)
            except ValueError:
                logger.warning("CUSTO DEBUG [UPDATE]: valor inválido '%s', ignorando", valor_raw)
                continue
            
            logger.debug(f"CUSTO DEBUG [UPDATE]: valor_raw='{valor_raw}' => valor={valor}")
            
            # Honorários do Despachante: mínimo 45.000 KZ
            if despesa_tipo == 'Honorários' and valor < Decimal('45000'):
                valor = Decimal('45000')
            
            documento = self.request.FILES.get(f'{prefix}{i}_documento_justificativo')
            tipo_custo = 'Honorários do Despachante' if despesa_tipo == 'Honorários' else 'Outras Despesas'
            linha = RequisicaoFundoLinha(
                requisicao=requisicao,
                tipo_custo=tipo_custo,
                descricao=descricao,
                documentada=documentada,
                despesa_tipo=despesa_tipo if despesa_tipo else None,
                valor=valor,
                ordem=requisicao.linhas.count() + 1
            )
            if documento:
                linha.documento_justificativo = documento
            linha.save()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Editar Requisição de Fundos"
        context['requisicao'] = context.get('object') or self.object
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'requisicoes'
        context['bloqueado'] = self.object and self.object.estado != 'Pendente'
        return context


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_requisicao(request, pk):
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    if requisicao.estado == 'Anulada':
        messages.error(request, 'Esta requisição já está anulada.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    if requisicao.facturas.exists():
        messages.error(request, 'Não é possível anular uma requisição que já possui Factura Final associada.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = requisicao.estado
        requisicao.estado = 'Anulada'
        requisicao.save(update_fields=['estado'])
        
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Requisicao', requisicao.pk, requisicao.numero_requisicao, 'Anulada',
            estado_anterior=estado_anterior, estado_novo='Anulada',
            valor=requisicao.total_geral,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=requisicao.cliente.nome,
            banca_id=requisicao.banca_id, filial_id=requisicao.filial_id,
        )
        messages.success(request, f'Requisição {requisicao.numero_requisicao} anulada com sucesso.')
    
    return redirect('financeiro:requisicao_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
@require_POST
def eliminar_requisicao(request, pk):
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    if requisicao.facturas.exists():
        messages.error(request, 'Não é possível eliminar uma requisição que já possui Factura Final associada.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    numero = requisicao.numero_requisicao
    requisicao.delete()
    messages.success(request, f'Requisição {numero} eliminada com sucesso.')
    return redirect('financeiro:requisicao_lista')


def _motivo_nc_aceite(numero_requisicao):
    """Motivo exacto da NC gerada automaticamente ao aceitar a RF (valor total)."""
    return f'Nota de Crédito referente à Requisição {numero_requisicao}'


def _motivos_nc_requisicao(numero_requisicao):
    """Motivos aceites na pesquisa da NC da RF (novo + legado da fase da retenção)."""
    return [
        _motivo_nc_aceite(numero_requisicao),
        f'Retenção na fonte (IR) referente à Requisição {numero_requisicao}',
    ]


@requer_sessao_ativa
@require_POST
@requer_escrita_financeira
def aceitar_requisicao(request, pk):
    """Marca a Requisição de Fundos como Aceite e gera Nota de Crédito do valor total"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    if requisicao.estado != 'Pendente':
        messages.error(request, 'Apenas requisições Pendentes podem ser aceites.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    if request.method == 'POST':
        estado_anterior = requisicao.estado
        with transaction.atomic():
            requisicao.estado = 'Aceite'
            requisicao.save(update_fields=['estado'])

            # Gerar Nota de Crédito automática do VALOR TOTAL da RF.
            # Nessa altura a NC não ajusta valores de factura (ainda não há
            # Factura Final associada); apenas credita a conta corrente
            # do cliente (save() da NC com estado='Aprovada' actualiza o saldo
            # e a NC aparece na conta corrente via _movimentacoes_cliente).
            # Transacção atómica: se a NC falhar, o aceite é revertido (sem RF Aceite órfã).
            nc_gerada = False
            if requisicao.total_geral and requisicao.total_geral > 0:
                motivo_nc = _motivo_nc_aceite(requisicao.numero_requisicao)
                ja_existe = NotaCredito.objects.filter(
                    cliente_id=requisicao.cliente_id,
                    motivo__in=_motivos_nc_requisicao(requisicao.numero_requisicao),
                ).exists()
                if not ja_existe:
                    factura_relacionada = requisicao.facturas.first()

                    nota_credito = NotaCredito(
                        cliente=requisicao.cliente,
                        factura_relacionada=factura_relacionada,
                        valor_creditado=requisicao.total_geral,
                        motivo=motivo_nc,
                        data=timezone.now().date(),
                        estado='Aprovada',  # Aprovada diretamente para impacto imediato na conta corrente
                        utilizador_criador_id=request.session.get('usuario_id'),
                        utilizador_criador_nome=request.session.get('usuario', {}).get('nome', ''),
                        utilizador_aprovador_id=request.session.get('usuario_id'),
                        utilizador_aprovador_nome=request.session.get('usuario', {}).get('nome', ''),
                        data_aprovacao=timezone.now(),
                        banca_id=requisicao.banca_id,
                        filial_id=requisicao.filial_id,
                    )
                    nota_credito.save()
                    nc_gerada = True
        
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Requisicao', requisicao.pk, requisicao.numero_requisicao, 'Aceite pelo cliente',
            estado_anterior=estado_anterior, estado_novo='Aceite',
            valor=requisicao.total_geral,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=requisicao.cliente.nome,
            banca_id=requisicao.banca_id, filial_id=requisicao.filial_id,
        )
        if nc_gerada:
            messages.success(request, f'Requisição {requisicao.numero_requisicao} aceite com sucesso. Nota de Crédito gerada automaticamente.')
        else:
            messages.success(request, f'Requisição {requisicao.numero_requisicao} aceite com sucesso.')
    
    return redirect('financeiro:requisicao_detalhe', pk=pk)


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def rejeitar_requisicao(request, pk):
    """Marca a Requisição de Fundos como Rejeitada pelo cliente"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    if requisicao.estado != 'Pendente':
        messages.error(request, 'Apenas requisições Pendentes podem ser rejeitadas.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    if request.method == 'POST':
        estado_anterior = requisicao.estado
        requisicao.estado = 'Rejeitada'
        requisicao.save(update_fields=['estado'])
        
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Requisicao', requisicao.pk, requisicao.numero_requisicao, 'Rejeitada pelo cliente',
            estado_anterior=estado_anterior, estado_novo='Rejeitada',
            valor=requisicao.total_geral,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=requisicao.cliente.nome,
            banca_id=requisicao.banca_id, filial_id=requisicao.filial_id,
        )
        messages.success(request, f'Requisição {requisicao.numero_requisicao} rejeitada.')
    
    return redirect('financeiro:requisicao_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
def adicionar_linha_requisicao(request, pk):
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest'
    
    if requisicao.estado in ('Anulada', 'Aceite', 'Rejeitada'):
        if is_ajax:
            return JsonResponse({'success': False, 'error': 'Não é possível adicionar linhas a uma requisição neste estado.'})
        messages.error(request, 'Não é possível adicionar linhas a uma requisição neste estado.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    if request.method != 'POST':
        if is_ajax:
            return JsonResponse({'success': False, 'error': 'Método não permitido.'})
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    form = RequisicaoFundoLinhaForm(request.POST, request.FILES)
    if form.is_valid():
        ajustado = getattr(form, '_valor_auto_corrigido', False)
        linha = form.save(commit=False)
        linha.requisicao = requisicao
        linha.ordem = requisicao.linhas.count() + 1
        linha.save()

        requisicao._recalcular_totais()
        requisicao.save(update_fields=['subtotal_geral', 'iva_honorarios', 'retencao', 'total_geral'])

        if is_ajax:
            doc_linhas = requisicao.linhas.filter(documentada=True)
            nao_doc_linhas = requisicao.linhas.filter(documentada=False)
            return JsonResponse({
                'success': True,
                'message': 'Linha adicionada com sucesso.',
                'auto_ajustado': ajustado,
                'linha': {
                    'id': linha.id,
                    'despesa_tipo': linha.despesa_tipo,
                    'descricao': linha.descricao,
                    'documentada': linha.documentada,
                    'valor': float(linha.valor),
                    'has_documento': bool(linha.documento_justificativo),
                    'documento_url': linha.documento_justificativo.url if linha.documento_justificativo else None,
                },
                'totais': {
                    'subtotal_geral': float(requisicao.subtotal_geral),
                    'iva_honorarios': float(requisicao.iva_honorarios),
                    'retencao': float(requisicao.retencao),
                    'total_geral': float(requisicao.total_geral),
                    'subtotal_documentadas': float(sum((l.valor or 0) for l in doc_linhas)),
                    'subtotal_nao_documentadas': float(sum((l.valor or 0) for l in nao_doc_linhas)),
                }
            })

        if ajustado:
            messages.info(request, 'O valor mínimo para Honorários do Despachante é 45.000 KZ — o valor foi ajustado automaticamente.')
        messages.success(request, 'Linha adicionada com sucesso.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    if is_ajax:
        erros = []
        for field, msgs in form.errors.items():
            for msg in msgs:
                erros.append(f'{field}: {msg}')
        return JsonResponse({'success': False, 'errors': erros})

    for error in form.errors.values():
        for msg in error:
            messages.error(request, msg)
    return redirect('financeiro:requisicao_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
def editar_linha_requisicao(request, pk, linha_id):
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    linha = get_object_or_404(RequisicaoFundoLinha, pk=linha_id, requisicao=requisicao)
    
    if requisicao.estado in ('Aceite', 'Rejeitada'):
        messages.error(request, 'Não é possível editar linhas de uma requisição neste estado.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    if request.method != 'POST':
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    form = RequisicaoFundoLinhaForm(request.POST, request.FILES, instance=linha)
    if form.is_valid():
        if getattr(form, '_valor_auto_corrigido', False):
            messages.info(request, 'O valor mínimo para Honorários do Despachante é 45.000 KZ — o valor foi ajustado automaticamente.')
        form.save()
        messages.success(request, 'Linha actualizada com sucesso.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    for error in form.errors.values():
        for msg in error:
            messages.error(request, msg)
    return redirect('financeiro:requisicao_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
@require_POST
def eliminar_linha_requisicao(request, pk, linha_id):
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    linha = get_object_or_404(RequisicaoFundoLinha, pk=linha_id, requisicao=requisicao)
    
    if requisicao.estado in ('Aceite', 'Rejeitada'):
        messages.error(request, 'Não é possível eliminar linhas de uma requisição neste estado.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    linha.delete()
    
    # Recalcular totais
    requisicao._recalcular_totais()
    requisicao.save(update_fields=['subtotal_geral', 'iva_honorarios', 'retencao', 'total_geral'])
    
    messages.success(request, 'Linha removida com sucesso.')
    return redirect('financeiro:requisicao_detalhe', pk=pk)

"""
View requisicao_pdf — layout reestruturado (estilo FactPlus/NETSULWEL)
usando exclusivamente os campos que já existiam na função original.

Dependência nova: qrcode
    pip install qrcode[pil]

Se preferires não gerar QR code real, substitui o bloco "QR CODE" por um
Paragraph vazio, como estava na versão anterior.
"""
import io
from datetime import datetime
from decimal import Decimal

import qrcode
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.flowables import HRFlowable

from users.models import Usuario


# ──────────────────────────────────────────────────────────────────────────
# Conversão de valores para extenso (Kwanzas)
# ──────────────────────────────────────────────────────────────────────────
_UNIDADES = ['zero', 'um', 'dois', 'três', 'quatro', 'cinco', 'seis', 'sete', 'oito', 'nove']
_DEZ_A_DEZENOVE = ['dez', 'onze', 'doze', 'treze', 'catorze', 'quinze',
                    'dezasseis', 'dezassete', 'dezoito', 'dezanove']
_DEZENAS = ['', 'dez', 'vinte', 'trinta', 'quarenta', 'cinquenta',
            'sessenta', 'setenta', 'oitenta', 'noventa']
_CENTENAS = ['', 'cento', 'duzentos', 'trezentos', 'quatrocentos', 'quinhentos',
             'seiscentos', 'setecentos', 'oitocentos', 'novecentos']


def _grupo_3_digitos(n):
    """Converte um número de 0 a 999 para texto por extenso."""
    if n == 0:
        return ''
    centena = n // 100
    resto = n % 100
    partes = []
    if centena > 0:
        partes.append('cem' if n == 100 else _CENTENAS[centena])
    if resto > 0:
        if partes:
            partes.append('e')
        if resto < 10:
            partes.append(_UNIDADES[resto])
        elif resto < 20:
            partes.append(_DEZ_A_DEZENOVE[resto - 10])
        else:
            dezena, unidade = resto // 10, resto % 10
            if unidade == 0:
                partes.append(_DEZENAS[dezena])
            else:
                partes.append(f'{_DEZENAS[dezena]} e {_UNIDADES[unidade]}')
    return ' '.join(partes)


def _extenso_inteiro(n):
    if n == 0:
        return 'zero'
    escalas = [
        (1_000_000_000, 'mil milhões', 'mil milhões'),
        (1_000_000, 'milhão', 'milhões'),
        (1_000, 'mil', 'mil'),
    ]
    partes = []
    resto = n
    for valor_escala, singular, plural in escalas:
        qtd, resto = divmod(resto, valor_escala)
        if qtd > 0:
            if valor_escala == 1_000 and qtd == 1:
                partes.append('mil')
            else:
                nome = singular if qtd == 1 else plural
                partes.append(f'{_grupo_3_digitos(qtd)} {nome}')
    if resto > 0:
        partes.append(_grupo_3_digitos(resto))

    if not partes:
        return 'zero'
    if len(partes) == 1:
        return partes[0]

    ultimo_grupo = n % 1000
    usa_e = ultimo_grupo == 0 or ultimo_grupo < 100 or ultimo_grupo % 100 == 0
    if usa_e and ultimo_grupo > 0:
        return ', '.join(partes[:-1]) + ' e ' + partes[-1]
    return ', '.join(partes)


def valor_por_extenso(valor):
    """Ex.: 3499.80 -> 'Três mil e quatrocentos e noventa e nove kwanzas
    e oitenta cêntimos'"""
    valor = Decimal(valor).quantize(Decimal('0.01'))
    inteiro = int(valor)
    centavos = int((valor - inteiro) * 100)

    texto_inteiro = _extenso_inteiro(inteiro)
    moeda = 'kwanza' if inteiro == 1 else 'kwanzas'
    texto = f'{texto_inteiro} {moeda}'
    if centavos > 0:
        texto_centavos = _grupo_3_digitos(centavos)
        cent_label = 'cêntimo' if centavos == 1 else 'cêntimos'
        texto += f' e {texto_centavos} {cent_label}'
    return texto[:1].upper() + texto[1:]


# ──────────────────────────────────────────────────────────────────────────
# VIEW
# ──────────────────────────────────────────────────────────────────────────
@safe_pdf
@requer_sessao_ativa
def requisicao_pdf(request, pk):
    """Gera PDF da Requisição de Fundos com layout idêntico ao da Factura Final."""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    buffer = io.BytesIO()

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, Image as RLImage
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
    from datetime import datetime
    from users.models import Usuario

    PAGE_W, PAGE_H = A4
    MARGIN = 0.8 * cm
    W = PAGE_W - 2 * MARGIN

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=0.4 * cm, bottomMargin=1.0 * cm,
        title=f"Requisição de Fundos {requisicao.numero_requisicao}",
    )

    COR_PRETO    = colors.HexColor('#0f172a')
    COR_CINZA    = colors.HexColor('#64748b')
    COR_CLARO    = colors.HexColor('#f1f5f9')
    COR_BORDA    = colors.HexColor('#cbd5e1')
    COR_HEADER   = colors.white
    COR_PRIMARIO = colors.HexColor('#0f172a')
    COR_VERMELHO = colors.white
    COR_BRANCO   = colors.white
    COR_VERDE    = colors.HexColor('#059669')
    COR_CINZA_CLARO = colors.HexColor('#f1f5f9')

    def st(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=9, textColor=COR_PRETO, leading=11)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    s_normal   = st('normal')
    s_small    = st('small', fontSize=7, textColor=COR_CINZA, leading=9)
    s_bold     = st('bold', fontName='Helvetica-Bold')
    s_right    = st('right', alignment=TA_RIGHT)
    s_center   = st('center', alignment=TA_CENTER)
    s_th       = st('th', fontName='Helvetica-Bold', fontSize=7, textColor=COR_PRIMARIO, alignment=TA_CENTER, leading=9)
    s_td       = st('td', fontSize=8, leading=10)
    s_td_right = st('td_r', fontSize=8, leading=10, alignment=TA_RIGHT)
    s_td_cent  = st('td_c', fontSize=8, leading=10, alignment=TA_CENTER)

    banca   = requisicao.banca
    cliente = requisicao.cliente
    processo = requisicao.processo_aduaneiro

    responsavel_nome = 'DESPACHANTE OFICIAL'
    responsavel_nif = '—'
    responsavel_cedula = '—'
    responsavel_telefone = '—'
    responsavel_email = '—'
    if banca:
        try:
            usuario_banca = Usuario.objects.get(id=banca.usuario_id)
            responsavel_nome = _safe((usuario_banca.nome or 'DESPACHANTE OFICIAL')).upper()
            responsavel_nif = _safe(usuario_banca.nif) or '—'
            responsavel_cedula = _safe(usuario_banca.cedula) or '—'
            responsavel_telefone = _safe(usuario_banca.telefone) or '—'
            responsavel_email = _safe(usuario_banca.email) or '—'
        except Exception:
            responsavel_nome = 'DESPACHANTE OFICIAL'

    story = []

    agora = datetime.now()
    nif_txt = banca.nif if banca else 'N/D'
    nome_txt = _safe(banca.nome) if banca else 'Despachante Oficial'
    cdoa = _safe(banca.licenca_cdoa) if banca else '—'
    endereco = _safe(banca.endereco) if banca else '—'
    telefone = _safe(banca.telefone) if banca else '—'
    email_b = _safe(banca.email) if banca else '—'

    logo_path = None
    if banca and hasattr(banca, 'logo') and banca.logo:
        try:
            logo_path = banca.logo.path
        except Exception:
            logo_path = None

    col_logo = Paragraph('', s_small)
    if logo_path:
        try:
            col_logo = RLImage(logo_path, width=2.2 * cm, height=1.6 * cm)
        except Exception:
            col_logo = Paragraph('', s_small)

    top_line = Table([[
        col_logo, ''
    ]], colWidths=[W - 1.9 * cm, 1.9 * cm])
    top_line.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))

    despachante_info = (
        f'<font size="7" color="{COR_VERDE.hexval()}"><b>DESPACHANTE: {responsavel_nome}</b></font><br/>'
        f'<font size="6.5" color="#64748b">NIF: {responsavel_nif}</font><br/>'
        f'<font size="6.5" color="#64748b">Cédula CDOA: {responsavel_cedula}</font><br/>'
        f'<font size="6.5" color="#64748b">Tel: {responsavel_telefone} &nbsp;|&nbsp; Email: {responsavel_email}</font>'
    )

    data_emissao_f = requisicao.data_emissao.strftime('%d/%m/%Y') if requisicao.data_emissao else '—'
    data_validade_f = requisicao.data_validade.strftime('%d/%m/%Y') if requisicao.data_validade else '—'

    doc_info = (
        f'<font size="7" color="#475569"><b>Dados do Documento</b></font><br/>'
        f'<font size="6.5" color="#64748b"><b>Tipo:</b> Requisição de Fundos</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Nº:</b> {requisicao.numero_requisicao}</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Emissão:</b> {data_emissao_f}</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Validade:</b> {data_validade_f}</font>'
    )

    header_body = Table([[
        Paragraph(despachante_info, st('desp_info', fontSize=6.5, leading=9)),
        Paragraph(doc_info, st('doc_info', fontSize=6.5, leading=9, alignment=TA_RIGHT)),
    ]], colWidths=[W * 0.55, W * 0.45])
    header_body.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(header_body)
    story.append(Spacer(1, 0.06 * cm))

    story.append(Paragraph(
        f'<font size="6" color="#94a3b8"><b>{nome_txt} - HASH</b> &nbsp;|&nbsp; Processado por programa válido nº35/AGT/2019</font>',
        st('hash_line', fontSize=6)
    ))
    story.append(Spacer(1, 0.06 * cm))
    story.append(HRFlowable(width=W, thickness=0.5, color=COR_BORDA))
    story.append(Spacer(1, 0.06 * cm))

    t_num = Table([[
        Paragraph(f'<b>REQUISIÇÃO DE FUNDOS — {requisicao.numero_requisicao}</b>',
                  st('num_rf', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO)),
    ]], colWidths=[W])
    t_num.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), COR_HEADER),
        ('TOPPADDING',    (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING',   (0, 0), (-1, -1), 8),
        ('RIGHTPADDING',  (0, 0), (-1, -1), 8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(t_num)
    story.append(Spacer(1, 0.06 * cm))

    cli_nome  = _safe(cliente.nome) if cliente else '—'
    cli_nif   = _safe(cliente.nif) if cliente else '—'
    cli_end   = _safe(cliente.localizacao) if cliente else '—'
    cli_tel   = _safe(cliente.telefone) if cliente else '—'
    cli_email = _safe(cliente.email) if cliente else '—'
    cli_contacto = requisicao.pessoa_contacto or '—'

    cliente_rows = [
        [Paragraph('<b>Dados do Cliente (Importador/Exportador)</b>',
                   st('sec_h', fontName='Helvetica-Bold', fontSize=7.5, textColor=COR_PRIMARIO)), '', ''],
        [Paragraph('<font size="7"><b>Nome/Firma:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_nome}</font>', st('cl')),
         Paragraph('<font size="7"><b>NIF:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_nif}</font>', st('cl'))],
        [Paragraph('<font size="7"><b>Endereço:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_end}</font>', st('cl')),
         Paragraph('<font size="7"><b>Contacto:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_contacto}</font>', st('cl'))],
        [Paragraph('<font size="7"><b>Tel:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_tel}</font>', st('cl')),
         Paragraph('<font size="7"><b>Email:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_email}</font>', st('cl'))],
    ]
    t_cliente = Table(cliente_rows, colWidths=[W * 0.12, W * 0.38, W * 0.10, W * 0.40])
    t_cliente.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR', (0, 0), (-1, 0), COR_PRIMARIO),
        ('SPAN', (0, 0), (-1, 0)),
        ('GRID', (0, 0), (-1, -1), 0.4, COR_BORDA),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('ROWBACKGROUNDS', (1, 1), (-1, -1), [colors.white, COR_CINZA_CLARO]),
    ]))
    story.append(t_cliente)
    story.append(Spacer(1, 0.1 * cm))

    ref_processo = processo.id if processo else '—'
    nr_du = processo.numero_du if processo else '—'
    bl_awb = requisicao.numero_bl_awb or '—'
    transporte = requisicao.meio_transporte or (processo.meio_transporte if processo else '—')
    transporte = transporte or '—'
    origem = requisicao.origem or (
        (getattr(processo, 'pais_origem', '') or '') + ' / ' + (getattr(processo, 'porto_embarque', '') or '')
    )
    origem = origem.strip(' /') or '—'
    destino = requisicao.destino or (getattr(processo, 'porto_desembarque', '') or '—')
    merc = requisicao.mercadoria_descricao or (processo.descricao_mercadoria if processo else '—')
    v_cif_proc = fmt_kz(requisicao.valor_cif) if requisicao.valor_cif else ''
    if not v_cif_proc and processo and processo.valor_cif:
        v_cif_proc = fmt_kz(processo.valor_cif)

    valor_aduaneiro = ''
    if processo and processo.total_geral:
        valor_aduaneiro = fmt_kz(processo.total_geral)

    processo_rows = [
        [Paragraph('<b>Referências do Processo Aduaneiro (Carga)</b>',
                   st('sec_h', fontName='Helvetica-Bold', fontSize=7.5, textColor=COR_PRIMARIO)), '', ''],
        [Paragraph('<font size="7"><b>Ref. Interna:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{ref_processo}</font>', st('pr')),
         Paragraph('<font size="7"><b>Número de DU:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{nr_du}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Documento Transporte:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{bl_awb or "—"}</font>', st('pr')),
         Paragraph('<font size="7"><b>Navio/Voo:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{transporte}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Origem:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{origem}</font>', st('pr')),
         Paragraph('<font size="7"><b>Destino:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{destino}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Mercadoria:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{merc}</font>', st('pr')),
         Paragraph('<font size="7"><b>Valor CIF:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{v_cif_proc or "—"}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Valor Aduaneiro:</b></font>', st('pr', fontName='Helvetica-Bold')),
         Paragraph(f'<font size="7">{valor_aduaneiro or "—"} KZ</font>', st('pr')),
         Paragraph('', st('pr')), Paragraph('', st('pr'))],
    ]
    t_processo = Table(processo_rows, colWidths=[W * 0.18, W * 0.32, W * 0.13, W * 0.37])
    t_processo.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR', (0, 0), (-1, 0), COR_PRIMARIO),
        ('SPAN', (0, 0), (-1, 0)),
        ('GRID', (0, 0), (-1, -1), 0.4, COR_BORDA),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('ROWBACKGROUNDS', (1, 1), (-1, -1), [colors.white, COR_CINZA_CLARO]),
    ]))
    story.append(t_processo)
    story.append(Spacer(1, 0.1 * cm))

    nr_du_qr = processo.numero_du if processo else '—'
    merc_qr = (requisicao.mercadoria_descricao or '')[:60] or '—'

    taxa_iva_pct = Decimal(str(requisicao.taxa_iva or '14'))
    _taxa_str = str(taxa_iva_pct)
    if '.' in _taxa_str:
        _taxa_str = _taxa_str.rstrip('0').rstrip('.')
    taxa_iva_rotulo = _taxa_str

    # ── Totais do sumário (calculados aqui para alimentar QR + tabela) ──
    # REGRA: Total do documento = Mercadorias (CIF) + Serviços
    # (Honorários+Licenciamento+Inerentes) + restantes despesas + Retenção.
    v_cif_doc = Decimal('0')
    if requisicao.valor_cif:
        v_cif_doc = requisicao.valor_cif
    elif processo and processo.valor_cif:
        v_cif_doc = processo.valor_cif

    _t_taxas = Decimal('0')
    _t_emol = Decimal('0')
    _t_oper = Decimal('0')
    _t_honor = Decimal('0')
    _t_outros = Decimal('0')
    _t_ine = Decimal('0')
    _t_lic = Decimal('0')
    for _linha in requisicao.linhas.all():
        _v = _linha.valor or Decimal('0')
        if not _v or _v <= 0:
            continue
        _tc = (_linha.tipo_custo or '').strip()
        _dt = (_linha.despesa_tipo or '').strip()
        if _tc == 'Honorários do Despachante' or _dt.startswith('Honorário'):
            _t_honor += _v
        elif _dt == 'Inerentes':
            _t_ine += _v
        elif _dt == 'Licenciamento':
            _t_lic += _v
        elif _tc == 'Impostos e Taxas Aduaneiras (AGT)':
            _t_taxas += _v
        elif _tc == 'Despesas Portuárias e Terminais':
            _t_emol += _v
        elif _tc in ('Logística e Transporte', 'Outros') or not _tc:
            _t_oper += _v
        else:
            _t_outros += _v
    _t_servicos = _t_honor + _t_ine + _t_lic
    _t_ret = requisicao.retencao or Decimal('0')
    total_documento = (v_cif_doc + _t_servicos + _t_taxas + _t_emol + _t_oper + _t_outros + _t_ret).quantize(Decimal('0.01'))

    qr_data = (
        f"=== REQUISIÇÃO DE FUNDOS ===\n"
        f"Nº: {requisicao.numero_requisicao}\n"
        f"Data: {data_emissao_f}\n"
        f"Validade: {data_validade_f}\n"
        f"Estado: {requisicao.estado}\n"
        f"\n--- CLIENTE ---\n"
        f"Nome: {cli_nome}\n"
        f"NIF: {cli_nif}\n"
        f"\n--- PROCESSO ---\n"
        f"DU: {nr_du_qr}\n"
        f"Mercadoria: {merc_qr}\n"
        f"Origem: {origem}\n"
        f"Destino: {destino}\n"
        f"Transporte: {transporte}\n"
        f"Valor CIF: {v_cif_proc or '—'} KZ\n"
        f"\n--- VALORES ---\n"
        f"Mercadorias (CIF): {fmt_kz(v_cif_doc)} KZ\n"
        f"Serviços: {fmt_kz(_t_servicos)} KZ\n"
        f"Outras despesas: {fmt_kz(_t_taxas + _t_emol + _t_oper + _t_outros)} KZ\n"
        f"Retenção ({taxa_iva_pct}%): {fmt_kz(_t_ret)} KZ\n"
        f"TOTAL: {fmt_kz(total_documento)} KZ\n"
        f"\n--- DESPACHANTE ---\n"
        f"Nome: {responsavel_nome}\n"
        f"NIF: {responsavel_nif}\n"
        f"Cédula: {responsavel_cedula}\n"
    )
    import qrcode as _qr
    _qr_buf = io.BytesIO()
    _qr_obj = _qr.QRCode(version=1, box_size=10, border=2)
    _qr_obj.add_data(qr_data)
    _qr_obj.make(fit=True)
    _qr_obj.make_image(fill_color="black", back_color="white").save(_qr_buf, format='PNG')
    _qr_buf.seek(0)
    qr_flowable = RLImage(_qr_buf, width=1.9 * cm, height=1.9 * cm)

    top_line = Table([[
        col_logo, qr_flowable
    ]], colWidths=[W - 1.9 * cm, 1.9 * cm])
    top_line.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.insert(0, Spacer(1, 0.15 * cm))
    story.insert(0, top_line)

    story.append(Paragraph('<b>Original</b>', st('orig', fontSize=10, fontName='Helvetica-Bold', alignment=TA_CENTER,
                                                  textColor=COR_PRIMARIO)))
    story.append(Spacer(1, 0.15 * cm))

    ITENS_HEADER = [
        Paragraph('Ref.', s_th),
        Paragraph('Descrição', s_th),
        Paragraph('Tipo', s_th),
        Paragraph('Valor (KZ)', s_th),
    ]
    cw = [1.2*cm, W - 1.2*cm - 4.0*cm - 3.0*cm, 4.0*cm, 3.0*cm]

    ITENS = [ITENS_HEADER]
    total_geral_itens = Decimal('0')

    despesas_doc = requisicao.linhas.filter(documentada=True)
    for idx, linha in enumerate(despesas_doc, start=1):
        v = linha.valor or Decimal('0')
        if not v or v <= 0:
            continue
        ITENS.append([
            Paragraph(f'EP{idx:02d}', s_td_cent),
            Paragraph(linha.despesa_tipo or 'Despesa', s_td),
            Paragraph('Despesa (documentada)', s_td),
            Paragraph(fmt_kz(v), s_td_right),
        ])
        total_geral_itens += v

    despesas_nao_doc = requisicao.linhas.filter(documentada=False)
    for idx, linha in enumerate(despesas_nao_doc, start=1):
        v = linha.valor or Decimal('0')
        if not v or v <= 0:
            continue
        ITENS.append([
            Paragraph(f'DE{idx:02d}', s_td_cent),
            Paragraph(linha.despesa_tipo or 'Despesa', s_td),
            Paragraph('Despesa (não documentada)', s_td),
            Paragraph(fmt_kz(v), s_td_right),
        ])
        total_geral_itens += v

    while len(ITENS) < 6:
        ITENS.append(['', '', '', ''])

    t_itens = Table(ITENS, colWidths=cw, repeatRows=1)
    t_itens.setStyle(TableStyle([
        ('BACKGROUND',    (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR',     (0, 0), (-1, 0), COR_PRIMARIO),
        ('FONTNAME',      (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',      (0, 0), (-1, 0), 7),
        ('ALIGN',         (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN',        (0, 0), (-1, 0), 'MIDDLE'),
        ('TOPPADDING',    (0, 0), (-1, 0), 4),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 4),
        ('FONTNAME',      (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE',      (0, 1), (-1, -1), 8),
        ('GRID',          (0, 0), (-1, -1), 0.3, COR_BORDA),
        ('ROWBACKGROUNDS',(0, 1), (-1, -1), [colors.white, COR_CLARO]),
        ('VALIGN',        (0, 1), (-1, -1), 'MIDDLE'),
        ('TOPPADDING',    (0, 1), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('LEFTPADDING',   (0, 0), (-1, -1), 5),
        ('RIGHTPADDING',  (0, 0), (-1, -1), 5),
    ]))
    story.append(t_itens)
    story.append(Spacer(1, 0.08 * cm))

    nota_box = Table([[
        Paragraph('<font size="7" color="#475569"><i>Bens foram colocados à disposição do adquirente a data do documento</i></font>',
                  s_small)
    ]], colWidths=[W])
    nota_box.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), COR_CLARO),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('BOX', (0, 0), (-1, -1), 0.3, COR_BORDA),
    ]))
    story.append(nota_box)
    story.append(Spacer(1, 0.1 * cm))

    # Reutiliza os totais pré-calculados (os mesmos do QR).
    taxas_total = _t_taxas
    emol_total = _t_emol
    oper_total = _t_oper
    honor_total = _t_honor
    outros_total = _t_outros
    ine_total = _t_ine
    lic_total = _t_lic
    # Serviços = Honorários + Licenciamento + Inerentes (regra da Fatura Final)
    servicos_total = _t_servicos

    v_cif_val = v_cif_doc

    s_lbl = st('sum_lbl', fontSize=8, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_lbl_b = st('sum_lbl_b', fontSize=8, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_val = st('sum_val', fontSize=8, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    s_val_b = st('sum_val_b', fontSize=8, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    s_tot_lbl = st('sum_tot_lbl', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_tot_val = st('sum_tot_val', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    # Etiqueta mais compacta para caber numa só linha
    s_lbl_serv = st('sum_lbl_serv', fontSize=7, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_LEFT, leading=9)

    sum_rows = [
        [Paragraph('<b>Sumário</b>', st('sum_h', fontSize=9, fontName='Helvetica-Bold', textColor=COR_PRIMARIO)),
         '', ''],
        [Paragraph('Mercadorias', s_lbl),
         Paragraph(f'({fmt_kz(v_cif_val)} CIF)', st('sum_det', fontSize=7, textColor=COR_CINZA, alignment=TA_LEFT)),
         Paragraph(fmt_kz(v_cif_val) if v_cif_val > 0 else '0,00', s_val)],
        [Paragraph('Serviços (Honorários, Licenciamento, Inerentes)', s_lbl_serv),
         '',
         Paragraph(fmt_kz(servicos_total), s_val)],
    ]
    if taxas_total > 0:
        sum_rows.append(
            [Paragraph('Impostos e Taxas (AGT)', s_lbl),
             '',
             Paragraph(fmt_kz(taxas_total), s_val)])
    if emol_total > 0:
        sum_rows.append(
            [Paragraph('Despesas Portuárias e Terminais', s_lbl),
             '',
             Paragraph(fmt_kz(emol_total), s_val)])
    if oper_total + outros_total > 0:
        sum_rows.append(
            [Paragraph('Outras Despesas', s_lbl),
             '',
             Paragraph(fmt_kz(oper_total + outros_total), s_val)])
    sum_rows.append(
        [Paragraph(f'Retenção ({taxa_iva_rotulo}%)', s_lbl),
         Paragraph('s/ honorários, inerentes e licenciamento', st('sum_det3', fontSize=7, textColor=COR_CINZA, alignment=TA_LEFT)),
         Paragraph(fmt_kz(requisicao.retencao) if requisicao.retencao and requisicao.retencao > 0 else '0,00', s_val)],
    )
    sum_rows.append(['', '', ''])
    sum_rows.append([
        Paragraph('<b>Total (AKZ):</b>', s_tot_lbl),
        '',
        Paragraph(f'<b>{fmt_kz(total_documento)}</b>', s_tot_val),
    ])

    cw_sum = [W * 0.32, W * 0.33, W * 0.32]
    t_sum = Table(sum_rows, colWidths=cw_sum)
    t_sum.setStyle(TableStyle([
        ('SPAN',          (0, 0), (-1, 0)),
        ('BACKGROUND',    (0, 0), (-1, 0), COR_HEADER),
        ('TOPPADDING',    (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 5),
        ('LEFTPADDING',   (0, 0), (-1, 0), 6),
        ('GRID',          (0, 1), (-1, -3), 0.3, COR_BORDA),
        ('ROWBACKGROUNDS', (0, 1), (-1, -3), [COR_BRANCO, COR_CINZA_CLARO]),
        ('LINEABOVE',     (0, -1), (-1, -1), 1.5, COR_PRIMARIO),
        ('BACKGROUND',    (0, -1), (-1, -1), COR_CLARO),
        ('FONTSIZE',      (0, 0), (-1, -1), 8),
        ('TOPPADDING',    (0, 1), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('LEFTPADDING',   (0, 1), (-1, -1), 6),
        ('RIGHTPADDING',  (0, 1), (-1, -1), 6),
        ('VALIGN',        (0, 0), (-1, -1), 'MIDDLE'),
    ]))

    story.append(t_sum)
    story.append(Spacer(1, 0.08 * cm))

    _ass_img_rf = _carregar_assinatura(banca.usuario_id if banca else None)
    if _ass_img_rf:
        t_ass = Table([[
            '',
            Table([
                [_ass_img_rf],
                [Paragraph('<font size="7.5"><b>Assinatura do Despachante</b></font>',
                            st('ass', fontSize=7.5, alignment=TA_CENTER, fontName='Helvetica-Bold'))],
                [Spacer(1, 0.08*cm)],
                [Paragraph(f'<font size="7.5"><b>Operador:</b> {requisicao.criado_por_nome or "—"}</font>',
                            st('op', fontSize=7.5, alignment=TA_CENTER))],
            ], colWidths=[4.5*cm]),
        ]], colWidths=[W - 4.5*cm, 4.5*cm])
    else:
        t_ass = Table([[
            '',
            Table([
                [HRFlowable(width=4.5*cm, thickness=0.5, color=COR_BORDA)],
                [Paragraph('<font size="7.5"><b>Assinatura do Despachante</b></font>',
                            st('ass', fontSize=7.5, alignment=TA_CENTER, fontName='Helvetica-Bold'))],
                [Spacer(1, 0.15*cm)],
                [HRFlowable(width=4.5*cm, thickness=0.5, color=COR_BORDA)],
                [Paragraph(f'<font size="7.5"><b>Operador:</b> {requisicao.criado_por_nome or "—"}</font>',
                            st('op', fontSize=7.5, alignment=TA_CENTER))],
            ], colWidths=[4.5*cm]),
        ]], colWidths=[W - 4.5*cm, 4.5*cm])
    t_ass.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('ALIGN',  (1, 0), (1, 0),  'CENTER'),
    ]))
    story.append(t_ass)

    bancos_pdf = []
    if banca:
        try:
            bancos_pdf = json.loads(banca.dados_bancarios_json or '[]')
        except (json.JSONDecodeError, ValueError):
            bancos_pdf = []
        if not isinstance(bancos_pdf, list):
            bancos_pdf = []

    has_bank_data = False
    if bancos_pdf:
        has_bank_data = any(b.get('banco') for b in bancos_pdf if isinstance(b, dict))
    elif banca:
        has_bank_data = bool(banca.banco or banca.numero_conta or banca.iban)

    if has_bank_data or (banca and banca.instrucoes_pagamento):
        story.append(Spacer(1, 0.06 * cm))
        story.append(HRFlowable(width=W, thickness=0.3, color=COR_BORDA))
        story.append(Spacer(1, 0.04 * cm))

        story.append(Paragraph(
            '<font size="5.5" color="#1e293b"><b>Dados Bancários</b></font>',
            st('bank_title', fontSize=5.5)
        ))

        if bancos_pdf:
            bank_lines = []
            for i, b in enumerate(bancos_pdf):
                if not isinstance(b, dict) or not b.get('banco'):
                    continue
                iban = b.get('iban', '—')
                bank_lines.append(
                    f'<font size="5" color="#475569">'
                    f'<b>{i + 1}.</b> <b>{b["banco"]}</b> IBAN: <font name="Courier">{iban}</font>'
                    f'</font>'
                )
            story.append(Paragraph(
                ' &nbsp;&nbsp; '.join(bank_lines),
                st('bank_all', fontSize=5, leading=7, leftIndent=8)
            ))
        elif banca:
            parts = []
            if banca.banco:
                parts.append(f'<b>Banco:</b> {banca.banco}')
            if banca.iban:
                parts.append(f'<b>IBAN:</b> <font name="Courier">{banca.iban}</font>')
            if banca.numero_conta:
                parts.append(f'<b>Conta:</b> {banca.numero_conta}')
            if parts:
                story.append(Paragraph(
                    f'<font size="5" color="#475569">{" &nbsp;|&nbsp; ".join(parts)}</font>',
                    st('bank_foot', fontSize=5, leading=6.5, leftIndent=8)
                ))

        if banca and banca.instrucoes_pagamento:
            texto_pagamento = banca.instrucoes_pagamento.replace('\n', ' ').replace('\r', '')
            story.append(Paragraph(
                f'<font size="5" color="#64748b"><i>{texto_pagamento}</i></font>',
                st('bank_inst', fontSize=5, leading=6.5, leftIndent=8)
            ))

    doc.build(story)
    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Requisicao_{requisicao.numero_requisicao}.pdf"'
    return response


@safe_pdf
@requer_sessao_ativa
def requisicao_nota_credito_pdf(request, pk):
    """Gera PDF da Nota de Crédito associada à Requisição de Fundos"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    # Buscar a Nota de Crédito criada automaticamente ao aceitar a RF
    # (motivos exactos novo + legado — evita colisão entre RF-2026/001 e RF-2026/0010)
    nota_credito = NotaCredito.objects.filter(
        cliente=requisicao.cliente,
        motivo__in=_motivos_nc_requisicao(requisicao.numero_requisicao)
    ).order_by('-data_criacao').first()
    
    if not nota_credito:
        messages.error(request, 'Não existe Nota de Crédito associada a esta Requisição.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    # Reutilizar a lógica existente de nota_credito_pdf
    return nota_credito_pdf(request, nota_credito.pk)


@require_POST
@requer_sessao_ativa
def requisicao_enviar_email(request, pk):
    """Envia a Requisição de Fundos por email com PDF anexado (novo design)"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    cliente = requisicao.cliente
    
    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar

        # Gerar PDF usando a nova função
        buffer = io.BytesIO()
        
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, Image as RLImage
        from reportlab.platypus.flowables import HRFlowable
        from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
        
        doc = SimpleDocTemplate(
            buffer, pagesize=A4,
            leftMargin=0.8*cm, rightMargin=0.8*cm,
            topMargin=0.8*cm, bottomMargin=1.5*cm,
            title=f"Requisição de Fundos {requisicao.numero_requisicao}",
        )
        W = A4[0] - 1.6*cm
        
        # ─── Cores ──────────────────────────────────────────────────────────────
        cor_cabecalho = colors.HexColor('#0f172a')
        cor_primaria = colors.HexColor('#137fec')
        cor_cinza_claro = colors.HexColor('#f1f5f9')
        cor_borda = colors.HexColor('#cbd5e1')
        cor_linha_par = colors.HexColor('#f8fafc')
        
        # ─── Estilos ────────────────────────────────────────────────────────────
        s_small = ParagraphStyle('small', fontSize=8, fontName='Helvetica', textColor=colors.HexColor('#64748b'), leading=10)
        
        story = []
        
        # ─── CABEÇALHO ───────────────────────────────────────────────────────────
        banca = requisicao.banca
        logo_path = None
        if banca and hasattr(banca, 'logo') and banca.logo:
            logo_path = banca.logo.path
        
        col1 = []
        if logo_path:
            try:
                img = RLImage(logo_path, width=2.2*cm, height=1.5*cm)
                col1.append(img)
            except Exception:
                col1.append(Paragraph('', s_small))
        else:
            col1.append(Paragraph('', s_small))
        
        col2_text = f"""<b>{banca.nome if banca else 'Banca'}</b><br/>
<font size="7">NIF: {banca.nif if banca and hasattr(banca, 'nif') else 'N/D'}<br/>
Licença CDOA: {banca.licenca_cdoa if banca and hasattr(banca, 'licenca_cdoa') and banca.licenca_cdoa else 'N/D'}<br/>
{banca.endereco if banca and hasattr(banca, 'endereco') else ''}<br/>
Tel: {banca.telefone if banca and hasattr(banca, 'telefone') else 'N/D'}<br/>
Email: {banca.email if banca and hasattr(banca, 'email') else 'N/D'}</font>"""
        col2 = [Paragraph(col2_text, ParagraphStyle('banca_info', fontSize=10, fontName='Helvetica', textColor=cor_cabecalho, leading=12))]
        
        col3_text = f"""<b>REQUISIÇÃO DE FUNDOS</b><br/>
<font size="8">Nº: {requisicao.numero_requisicao}<br/>
Data: {requisicao.data_emissao.strftime('%d/%m/%Y')}<br/>
Validade: {requisicao.data_validade.strftime('%d/%m/%Y')}</font>"""
        col3 = [Paragraph(col3_text, ParagraphStyle('doc_info', fontSize=10, fontName='Helvetica-Bold', textColor=cor_primaria, leading=12, alignment=TA_RIGHT))]
        
        t_cabecalho = Table([[col1, col2, col3]], colWidths=[2.5*cm, W/2 - 1.25*cm, W/2 - 1.25*cm])
        t_cabecalho.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
        ]))
        story.append(t_cabecalho)
        story.append(Spacer(1, 0.3*cm))
        
        # ─── TABELA DE CUSTOS ────────────────────────────────────────────────────
        story.append(Paragraph('<b>DISCRIMINAÇÃO DE CUSTOS</b>', ParagraphStyle('tab_titulo', fontSize=10, fontName='Helvetica-Bold', textColor=cor_primaria, spaceAfter=6)))
        
        linhas_tabela = [['Item', 'Descrição', 'Tipo', 'Doc.', 'Valor (KZ)']]
        
        for idx, linha in enumerate(requisicao.linhas.all().order_by('ordem'), 1):
            desc = linha.descricao[:40] + ('...' if len(linha.descricao) > 40 else '')
            doc_label = 'Sim' if linha.documentada else 'Não'
            linhas_tabela.append([
            str(idx), desc, linha.despesa_tipo or '—', doc_label, fmt_kz(linha.valor or 0)
            ])
        
        if len(linhas_tabela) == 1:
            linhas_tabela.append(['', 'Sem custos adicionados', '', '', '0,00 KZ'])
        
        col_widths = [0.8*cm, W/2 - 0.4*cm, 2.5*cm, 1.2*cm, 2.2*cm]
        t_custos = Table(linhas_tabela, colWidths=col_widths)
        t_custos.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), cor_primaria),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('VALIGN', (0, 0), (-1, 0), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, 0), 6),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, cor_linha_par]),
            ('GRID', (0, 0), (-1, -1), 0.4, cor_borda),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (3, 1), (3, -1), 'CENTER'),
            ('ALIGN', (4, 1), (4, -1), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        story.append(t_custos)
        story.append(Spacer(1, 0.4*cm))
        
        # ─── TOTAL ──────────────────────────────────────────────────────────────
        t_total = Table([
            ['TOTAL GERAL A PAGAR', fmt_kz(requisicao.total_geral or 0)]
        ], colWidths=[W - 3*cm, 3*cm])
        t_total.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), cor_cabecalho),
            ('TEXTCOLOR', (0, 0), (-1, -1), colors.white),
            ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 11),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 8),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ]))
        story.append(t_total)
        
        doc.build(story)
        buffer.seek(0)
        
        anexos = [(f'Requisicao_{requisicao.numero_requisicao}.pdf', buffer.read(), 'application/pdf')]
        
        assunto = f"Requisição de Fundos {requisicao.numero_requisicao} – SICDOA"
        
        texto = f"""Prezado(a) {cliente.nome},

Segue em anexo a Requisição de Fundos referente ao seu processo aduaneiro.

Detalhes da Requisição:
  Número: {requisicao.numero_requisicao}
  Data de Emissão: {requisicao.data_emissao.strftime('%d/%m/%Y')}
  Data de Validade: {requisicao.data_validade.strftime('%d/%m/%Y')}
  Processo Aduaneiro: {requisicao.processo_aduaneiro.numero_du if requisicao.processo_aduaneiro else 'N/D'}
  
Totalizações:
  Subtotal Geral: {fmt_kz(requisicao.subtotal_geral)} KZ
  Retenção ({requisicao.taxa_iva}% Honorários, Inerentes e Licenciamento): {fmt_kz(requisicao.retencao)} KZ
  Total Geral a Pagar: {fmt_kz(requisicao.total_geral)} KZ

Esta Requisição de Fundos é equivalente a uma Fatura Proforma e não é documento contabilístico final, estando sujeita a alterações conforme a execução do despacho.

Agradecemos a sua atenção.

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Requisição de Fundos</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Segue em anexo a Requisição de Fundos referente ao seu processo aduaneiro.</p>
            
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número:</td>
                    <td style="padding: 10px;">{requisicao.numero_requisicao}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data de Emissão:</td>
                    <td style="padding: 10px;">{requisicao.data_emissao.strftime('%d/%m/%Y')}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data de Validade:</td>
                    <td style="padding: 10px;">{requisicao.data_validade.strftime('%d/%m/%Y')}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Processo Aduaneiro:</td>
                    <td style="padding: 10px;">{requisicao.processo_aduaneiro.numero_du if requisicao.processo_aduaneiro else 'N/D'}</td>
                </tr>
            </table>

            <h3 style="color: #0f172a; margin-top: 20px;">Totalizações:</h3>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; color: #475569;">Subtotal Geral:</td>
                    <td style="padding: 10px; text-align: right;">{fmt_kz(requisicao.subtotal_geral)} KZ</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; color: #475569;">Retenção ({requisicao.taxa_iva}% Honorários, Inerentes e Licenciamento):</td>
                    <td style="padding: 10px; text-align: right;">{fmt_kz(requisicao.retencao)} KZ</td>
                </tr>
                <tr style="border-bottom: 2px solid #137fec;">
                    <td style="padding: 12px; font-weight: bold; color: #0f172a;">Total Geral a Pagar:</td>
                    <td style="padding: 12px; text-align: right; font-weight: bold; color: #137fec; font-size: 16px;">{fmt_kz(requisicao.total_geral)} KZ</td>
                </tr>
            </table>

            <div style="margin-top: 20px; padding: 15px; background-color: #fef3c7; border-left: 4px solid #f59e0b; border-radius: 4px;">
                <p style="margin: 0; color: #92400e; font-size: 12px;">
                    <strong>Nota:</strong> Esta Requisição de Fundos é equivalente a uma Fatura Proforma e não é documento contabilístico final, estando sujeita a alterações conforme as diretrizes da AGT.
                </p>
            </div>

            <p style="margin-top: 25px;">Agradecemos a sua atenção.</p>
            <p>Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Requisição {requisicao.numero_requisicao} enviada por e-mail para {cliente.email} com sucesso.')
        
        # Registrar ação no histórico
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Requisicao', requisicao.pk, requisicao.numero_requisicao, 'Email Enviado',
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=requisicao.cliente.nome,
            banca_id=requisicao.banca_id, filial_id=requisicao.filial_id,
        )
    except Exception as e:
        logger.exception(f"Erro ao enviar email da requisição {requisicao.pk}")
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:requisicao_detalhe', pk=pk)


# ─── Facturas a partir de Requisições de Fundos ────────────────────────────────

@requer_sessao_ativa
@requer_escrita_financeira
def criar_factura_de_requisicao(request, pk):
    """Cria uma Factura Final a partir de uma Requisição de Fundos (Fatura Pró-forma)"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)
    
    # Verificar se já existe factura para esta requisição
    if requisicao.facturas.exists():
        messages.warning(request, 'Já existe uma Factura associada a esta Requisição.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    if requisicao.estado != 'Aceite':
        messages.error(request, 'Apenas requisições Aceites pelo cliente podem gerar Factura Final.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)
    
    def _pertence_fatura_final(linha):
        return _linha_na_fatura_final(linha)

    def _mapear_linhas(linhas_qs):
        return _mapear_linhas_fatura_final(linhas_qs, requisicao.taxa_iva)
    
    def _numero_extenso(num):
        """Converte número para extenso em português (até 999 milhões)"""
        if num == 0:
            return 'zero kwanzas'
        unidades = ['', 'um', 'dois', 'três', 'quatro', 'cinco', 'seis', 'sete', 'oito', 'nove']
        dezenas = ['', '', 'vinte', 'trinta', 'quarenta', 'cinquenta', 'sessenta', 'setenta', 'oitenta', 'noventa']
        teens = ['dez', 'onze', 'doze', 'treze', 'catorze', 'quinze', 'dezasseis', 'dezassete', 'dezoito', 'dezanove']
        centenas = ['', 'cento', 'duzentos', 'trezentos', 'quatrocentos', 'quinhentos', 'seiscentos', 'setecentos', 'oitocentos', 'novecentos']
        def ate_999(n):
            if n == 0: return ''
            if n < 10: return unidades[n]
            if n < 20: return teens[n - 10]
            if n < 100:
                d, u = divmod(n, 10)
                return dezenas[d] + (' e ' + unidades[u] if u else '')
            c, r = divmod(n, 100)
            if c == 1 and r == 0: return 'cem'
            return centenas[c] + (' e ' + ate_999(r) if r else '')
        try:
            total = int(num)
            if total == 0: return 'zero kwanzas'
            if total >= 1_000_000:
                m, r = divmod(total, 1_000_000)
                txt = ('um milhão' if m == 1 else ate_999(m) + ' milhões')
                if r: txt += ' e ' + ate_999(r)
                return (txt + ' kwanzas').capitalize()
            if total >= 1000:
                m, r = divmod(total, 1000)
                txt = 'mil' if m == 1 else ate_999(m) + ' mil'
                if r: txt += ' e ' + ate_999(r)
                return (txt + ' kwanzas').capitalize()
            return (ate_999(total) + ' kwanzas').capitalize()
        except Exception:
            return f'{num} kwanzas'
    
    def _dividir_linhas(todas):
        linhas_fatura = [l for l in todas if _pertence_fatura_final(l)]
        linhas_nd = [l for l in todas if not _pertence_fatura_final(l)]
        total_nd = sum((l.valor or Decimal('0')) for l in linhas_nd)
        return linhas_fatura, linhas_nd, total_nd

    if request.method == 'POST':
        todas = list(requisicao.linhas.all())
        linhas_fatura, linhas_nd, total_nd = _dividir_linhas(todas)
        honorarios, taxas_aduaneiras, emolumentos, despesas_operacionais, iva, retencao, _ = _mapear_linhas(linhas_fatura)
        
        factura = FacturaCliente(
            cliente=requisicao.cliente,
            processo_aduaneiro=requisicao.processo_aduaneiro,
            honorarios_despachante=honorarios,
            taxas_aduaneiras=taxas_aduaneiras,
            emolumentos=emolumentos,
            despesas_operacionais=despesas_operacionais,
            iva=iva,
            retencao=retencao,
            data_vencimento=requisicao.data_validade,
            descricao=f'Factura Final referente a Requisição de Fundos {requisicao.numero_requisicao}',
            criado_por_id=request.session.get('usuario_id'),
            criado_por_nome=request.session.get('usuario', {}).get('nome', ''),
            banca_id=requisicao.banca_id,
            filial_id=requisicao.filial_id,
            requisicao_fundo=requisicao,
        )
        factura.save()
        
        # Registrar no histórico
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'FacturaCliente', factura.pk, factura.numero_factura, 'Criada de Requisição',
            valor=factura.valor_total,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=factura.cliente.nome,
            banca_id=factura.banca_id, filial_id=factura.filial_id,
        )
        
        messages.success(request, f'Factura {factura.numero_factura} criada com sucesso a partir da Requisição.')

        # ── Nota de Débito automática com as despesas fora da Fatura Final ──
        # Fatura Final contém APENAS Honorários/Licenciamento/Inerentes.
        # Todas as restantes despesas vão para uma Nota de Débito separada.
        # A ND é criada SEM factura_relacionada para não somar 2x ao total da fatura
        # (o save() de NotaDebito soma ajuste_nota_debito à fatura vinculada).
        nota_debito = None
        if total_nd and total_nd > 0:
            usuario_data = request.session.get('usuario', {})
            usuario_id = request.session.get('usuario_id')
            tipos_nd = sorted({(l.despesa_tipo or l.get_tipo_custo_display()) for l in linhas_nd})
            detalhe = ', '.join(tipos_nd[:8])
            if len(tipos_nd) > 8:
                detalhe += f' (+{len(tipos_nd) - 8})'
            nota_debito = NotaDebito(
                cliente=requisicao.cliente,
                banca_id=requisicao.banca_id,
                filial_id=requisicao.filial_id,
                valor=total_nd,
                motivo=(
                    f'Despesas excluídas da Fatura Final {factura.numero_factura} '
                    f'(RF {requisicao.numero_requisicao}): {detalhe}'
                )[:255],
                data=timezone.now().date(),
                estado='Aprovada',
                utilizador_criador_id=usuario_id,
                utilizador_criador_nome=usuario_data.get('nome', ''),
                utilizador_aprovador_id=usuario_id,
                utilizador_aprovador_nome=usuario_data.get('nome', ''),
                data_aprovacao=timezone.now(),
            )
            nota_debito.save()
            registrar_historico(
                'NotaDebito', nota_debito.pk, nota_debito.numero_nota, 'Criada de Requisição (split Fatura Final)',
                valor=nota_debito.valor,
                utilizador_id=usuario_id, utilizador_nome=usuario_data.get('nome', ''),
                cliente_nome=requisicao.cliente.nome,
                banca_id=requisicao.banca_id, filial_id=requisicao.filial_id,
            )
            messages.success(
                request,
                f'Nota de Débito {nota_debito.numero_nota} gerada com {len(linhas_nd)} despesa(s) '
                f'({fmt_kz(total_nd)} KZ).'
            )
        return redirect('financeiro:factura_detalhe', pk=factura.pk)

    # GET - mostrar confirmação
    todas = list(requisicao.linhas.all())
    linhas_fatura, linhas_nd, total_nd = _dividir_linhas(todas)
    honorarios, taxas_aduaneiras, emolumentos, despesas_operacionais, iva, retencao, valor_total = _mapear_linhas(linhas_fatura)
    
    # Calcular próximo número de factura
    ano = timezone.now().year
    ultimo = FacturaCliente.objects.filter(numero_factura__startswith=f'FT-{ano}-').order_by('-numero_factura').first()
    prox_seq = 1
    if ultimo and ultimo.numero_factura:
        try:
            prox_seq = int(ultimo.numero_factura.split('-')[-1]) + 1
        except ValueError:
            pass
    proximo_numero_factura = f'FT-{ano}-{prox_seq:04d}'
    
    context = {
        'requisicao': requisicao,
        'proximo_numero_factura': proximo_numero_factura,
        'honorarios': fmt_kz(honorarios),
        'taxas_aduaneiras': fmt_kz(taxas_aduaneiras),
        'emolumentos': fmt_kz(emolumentos),
        'despesas_operacionais': fmt_kz(despesas_operacionais),
        'iva': fmt_kz(iva),
        'retencao': fmt_kz(retencao),
        'valor_total': fmt_kz(valor_total),
        'valor_total_extenso': _numero_extenso(int(valor_total)),
        'linhas': requisicao.linhas.all(),
        'linhas_fatura': linhas_fatura,
        'linhas_nd': linhas_nd,
        'total_nd': fmt_kz(total_nd),
        'total_nd_raw': total_nd,
        'active_menu': 'Financeiro',
        'active_sub': 'requisicoes',
    }
    if request.session.get('usuario'):
        context['usuario'] = request.session['usuario']
        context['papel'] = request.session['usuario'].get('papel', '')
        context['nome'] = request.session['usuario'].get('nome', '')
    
    return render(request, 'financeiro/criar_factura_de_requisicao.html', context)


@requer_sessao_ativa
@requer_escrita_financeira
def requisicao_criar_factura_recibo(request, pk):
    """Cria uma Factura-Recibo a partir de uma Requisição de Fundos"""
    requisicao = _get_object_or_404_com_scope(request, RequisicaoFundo, pk)

    if requisicao.estado != 'Aceite':
        messages.error(request, 'Apenas requisições Aceites podem gerar Factura-Recibo.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    factura = requisicao.facturas.first()

    if not factura:
        messages.error(request, 'A Requisição não possui uma Factura Final associada. Crie a Factura Final primeiro.')
        return redirect('financeiro:requisicao_detalhe', pk=pk)

    if request.method == 'POST':
        forma_pagamento = request.POST.get('forma_pagamento', '').strip()
        data_str = request.POST.get('data', '').strip()

        erros = []
        if not forma_pagamento:
            erros.append('Selecione a forma de pagamento.')
        if not data_str:
            erros.append('Informe a data.')

        if erros:
            for e in erros:
                messages.error(request, e)
        else:
            from datetime import datetime as dt
            data = dt.strptime(data_str, '%Y-%m-%d').date()

            if data > timezone.now().date():
                messages.error(request, 'A data não pode estar no futuro.')
            else:
                recibo = FacturaRecibo(
                    banca=requisicao.banca,
                    filial=requisicao.filial,
                    cliente=requisicao.cliente,
                    factura=factura,
                    requisicao_fundo=requisicao,
                    valor=requisicao.total_geral,
                    forma_pagamento=forma_pagamento,
                    data=data,
                    estado='Paga',
                    utilizador_responsavel_id=request.session.get('usuario_id'),
                    utilizador_responsavel_nome=request.session.get('usuario', {}).get('nome', ''),
                )
                recibo.save()

                registrar_historico(
                    'FacturaRecibo', recibo.pk, recibo.numero_factura_recibo, 'Criada de Requisição',
                    valor=recibo.valor,
                    utilizador_id=recibo.utilizador_responsavel_id,
                    utilizador_nome=recibo.utilizador_responsavel_nome,
                    cliente_nome=recibo.cliente.nome,
                    banca_id=recibo.banca_id,
                    filial_id=recibo.filial_id,
                )

                messages.success(request, f'Factura-Recibo {recibo.numero_factura_recibo} emitida com sucesso.')
                return redirect('financeiro:factura_recibo_detalhe', pk=recibo.pk)

    context = {
        'requisicao': requisicao,
        'factura': factura,
        'hoje': timezone.now().strftime('%Y-%m-%d'),
        'active_menu': 'Financeiro',
        'active_sub': 'requisicoes',
    }
    if request.session.get('usuario'):
        context['usuario'] = request.session['usuario']
        context['papel'] = request.session['usuario'].get('papel', '')
        context['nome'] = request.session['usuario'].get('nome', '')
    return render(request, 'financeiro/criar_factura_recibo_de_requisicao.html', context)


# ═══ Notas Home ═════════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class NotasHomeView(BaseContextMixin, TemplateView):
    template_name = 'financeiro/notas_home.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas'
        return context


# ═══ Facturas Home ══════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class FacturasHomeView(BaseContextMixin, TemplateView):
    template_name = 'financeiro/facturas_home.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas'
        return context


# ═══ DU â†’ Factura Consolidation ════════════════════════════════════════════

@requer_sessao_ativa
def du_custos_json(request, pk):
    if _tem_acesso_global(request):
        du = get_object_or_404(DeclaracaoUnica, pk=pk, status='Aprovada')
    else:
        banca_id = request.session.get('banca_id')
        if banca_id:
            du = get_object_or_404(DeclaracaoUnica, pk=pk, status='Aprovada', banca_id=banca_id)
        else:
            usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
            du = get_object_or_404(DeclaracaoUnica, pk=pk, status='Aprovada', despachante_id=usuario_id)
    taxas = Decimal(str(du.total_impostos or 0))
    emolumentos = Decimal(str(du.total_emgead or 0))
    iva_val = Decimal(str(du.iva or 0))
    base = taxas + emolumentos
    honorarios = (base * Decimal('0.05')).quantize(Decimal('0.01'))
    despesas = (base * Decimal('0.02')).quantize(Decimal('0.01'))
    total_encargos = base + honorarios + despesas + iva_val
    data = {
        'taxas_aduaneiras': float(taxas),
        'emolumentos': float(emolumentos),
        'iva': float(iva_val),
        'honorarios_despachante': float(honorarios),
        'despesas_operacionais': float(despesas),
        'outros_encargos': 0,
        'total_estimado': float(total_encargos),
    }
    return JsonResponse(data)


# ═══ Fatura Eletronica ══════════════════════════════════════════════════════════


@method_decorator(requer_sessao_ativa, name='dispatch')
class FaturaEletronicaListView(BaseContextMixin, ListView):
    model = FaturaEletronica
    template_name = 'financeiro/fatura_eletronica_lista.html'
    context_object_name = 'faturas_eletronicas'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related(
            'cliente', 'banca', 'filial', 'requisicao_fundo', 'factura_cliente'
        )
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = (self.request.GET.get('busca') or '').strip()
        if busca:
            qs = qs.filter(
                Q(numero_fatura__icontains=busca)
                | Q(cliente__nome__icontains=busca)
                | Q(cliente__nif__icontains=busca)
            )
        estado = (self.request.GET.get('estado') or '').strip()
        if estado:
            qs = qs.filter(estado=estado)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['estado_filtro'] = self.request.GET.get('estado', '')
        context['estados'] = FaturaEletronica.ESTADOS
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica'
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
class FaturaEletronicaCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
    model = FaturaEletronica
    form_class = FaturaEletronicaForm
    template_name = 'financeiro/fatura_eletronica_form.html'
    success_message = "Fatura Eletrónica criada com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_success_url(self):
        return reverse('financeiro:fatura_eletronica_detalhe', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        request = self.request
        banca_id = request.session.get('banca_id')
        filial_id = request.session.get('colaborador_filial_id')

        # Resolve a banca do utilizador quando a sessão ainda não a tem.
        if not banca_id:
            from rh.models import Colaborador as _Col
            if request.session.get('tipo_usuario') == 'colaborador':
                col = _Col.objects.filter(pk=request.session.get('colaborador_id')).first()
            else:
                col = _Col.objects.filter(usuario_id=request.session.get('usuario_id')).first()
            if col and col.banca_id:
                banca_id = col.banca_id
                request.session['banca_id'] = banca_id
                if col.filial_id and not filial_id:
                    filial_id = col.filial_id
                    request.session['colaborador_filial_id'] = filial_id

        if not banca_id:
            messages.error(request, 'Não é possível emitir faturas eletrónicas sem uma Banca associada.')
            return self.form_invalid(form)

        form.instance.banca_id = banca_id
        form.instance.filial_id = filial_id
        form.instance.criado_por_id = request.session.get('usuario_id')
        form.instance.criado_por_nome = (request.session.get('usuario') or {}).get('nome', '')

        response = super().form_valid(form)

        # O total é sempre derivado do documento de origem.
        total = self.object.calcular_total()
        if total != self.object.total_geral:
            self.object.total_geral = total
            self.object.save(update_fields=['total_geral'])

        registrar_historico(
            'FaturaEletronica', self.object.pk, self.object.numero_fatura, 'Criada',
            estado_novo='Rascunho', valor=self.object.total_geral,
            utilizador_id=self.object.criado_por_id,
            utilizador_nome=self.object.criado_por_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica'
        context['callback_url_padrao'] = getattr(settings, 'AGT_CALLBACK_URL', '') or ''
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
class FaturaEletronicaDetailView(BaseContextMixin, DetailView):
    model = FaturaEletronica
    template_name = 'financeiro/fatura_eletronica_detalhe.html'
    context_object_name = 'fatura_eletronica'

    def get_queryset(self):
        qs = super().get_queryset().select_related(
            'cliente', 'banca', 'filial', 'requisicao_fundo', 'factura_cliente'
        )
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica'
        context['estados'] = FaturaEletronica.ESTADOS
        context['tipos_documento'] = FaturaEletronica.TIPO_DOCUMENTO
        context['callback_url_agt'] = (
            self.object.callback_url
            or getattr(settings, 'AGT_CALLBACK_URL', '')
            or self.request.build_absolute_uri(reverse('fatura_eletronica_callback_agt'))
        )
        context['callbacks_agt'] = (
            self.object.callbacks_agt.order_by('-recebido_em')[:5]
        )
        return context


# ═══ Dashboard Fatura Eletrónica ═════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class FaturaEletronicaDashboardView(BaseContextMixin, TemplateView):
    """Dashboard de acompanhamento da Faturação Eletrónica da AGT.

    Apresenta contadores por estado (emitidas, pendentes, aprovadas,
    rejeitadas, canceladas) e o valor total de cada categoria, servindo
    de ponto de partida para gestão e acompanhamento dos documentos
    validados pela AGT.
    """
    template_name = 'financeiro/fatura_eletronica_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = FaturaEletronica.objects.all()
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)

        from django.db.models import Count, Sum

        por_estado = (
            qs.values('estado')
            .annotate(total=Count('id'), valor=Sum('total_geral'))
            .order_by('estado')
        )
        mapa = {e[0]: {'label': e[1], 'total': 0, 'valor': Decimal('0.00')} for e in FaturaEletronica.ESTADOS}
        for item in por_estado:
            mapa[item['estado']] = {
                'label': dict(FaturaEletronica.ESTADOS).get(item['estado'], item['estado']),
                'total': item['total'],
                'valor': item['valor'] or Decimal('0.00'),
            }

        context['dashboard'] = mapa
        context['total_geral'] = sum((m['valor'] for m in mapa.values()), Decimal('0.00'))
        context['total_documentos'] = sum((m['total'] for m in mapa.values()))
        context['faturas_eletronicas'] = qs.select_related('cliente').order_by('-data_emissao')[:10]
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica'
        return context


@requer_sessao_ativa
def fatura_eletronica_dashboard_json(request):
    """Endpoint JSON com contadores por estado para o dashboard da fatura eletrónica."""
    qs = FaturaEletronica.objects.all()
    # Reutiliza a mesma lógica de escopo de cliente/banca da ListView.
    try:
        from users.permissoes import get_usuario_permissoes
        banca_usuario_id = request.session.get('banca_usuario_id')
        if banca_usuario_id:
            usuario_id = banca_usuario_id
        else:
            usuario_id = request.session.get('usuario_id')
        perm_set = get_usuario_permissoes(request)
        banca_id = request.session.get('banca_id')
        if not banca_id:
            if usuario_id:
                qs = qs.filter(cliente__usuario_id=usuario_id)
        else:
            qs = qs.filter(banca_id=banca_id)
            filial_id = request.session.get('colaborador_filial_id')
            from users.permissoes import _tem_escopo_filial
            if _tem_escopo_filial(perm_set, filial_id) and filial_id:
                qs = qs.filter(filial_id=filial_id)
    except Exception:
        pass

    por_estado = (
        qs.values('estado')
        .annotate(total=Count('id'), valor=Sum('total_geral'))
        .order_by('estado')
    )
    dados = {}
    for item in por_estado:
        dados[item['estado']] = {
            'label': dict(FaturaEletronica.ESTADOS).get(item['estado'], item['estado']),
            'total': item['total'],
            'valor': float(item['valor'] or 0),
        }
    return JsonResponse({'por_estado': dados, 'total': qs.count()})


def _mapear_estado_agt(valor):
    """Normaliza os estados devolvidos pela AGT para o ciclo de vida local."""
    return agt_service.mapear_estado(valor)


@requer_sessao_ativa
@require_POST
def fatura_eletronica_enviar_agt(request, pk):
    """Coloca o documento na fila de submissão à AGT.

    O envio efectivo é feito em segundo plano pelo comando ``enviar_faturas_agt``
    (agendado no APScheduler), para não bloquear o pedido HTTP. A AGT confirma o
    processamento de forma assíncrona no callback público
    (`fatura_eletronica_callback_agt`).
    """
    fatura = _get_object_or_404_com_scope(request, FaturaEletronica, pk)

    if fatura.estado != 'Rascunho':
        messages.error(request, f'A fatura eletrónica já está em estado {fatura.get_estado_display()}.')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    config = ConfiguracaoAGT.obter(fatura.banca_id)
    if config is None or not config.configurada:
        messages.error(
            request,
            'A integração AGT não está configurada (NIF, nº de certificação do software '
            'e chaves de assinatura). Configure em Fatura Eletrónica → Configuração AGT.',
        )
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    if agt_service.resolver_serie(fatura) is None:
        messages.error(
            request,
            'Não existe uma série AGT comunicada para este tipo de documento. '
            'Crie e comunique uma série em Fatura Eletrónica → Séries.',
        )
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    callback_url = (fatura.callback_url or config.get_callback_url()).strip()
    if not callback_url:
        messages.error(request, 'Configure o Callback URL antes de enviar para a AGT.')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)
    if not callback_url.lower().startswith('https://'):
        messages.error(request, 'O Callback URL deve usar HTTPS.')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    if not fatura.total_geral:
        fatura.total_geral = fatura.calcular_total()
    else:
        total_atual = fatura.calcular_total()
        if total_atual:
            fatura.total_geral = total_atual
    if not fatura.total_geral:
        messages.error(request, 'O documento não tem valor associado. Verifique a origem selecionada.')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    fatura.callback_url = callback_url
    fatura.estado = 'Em Fila'
    fatura.tentativas_envio = 0
    fatura.save(update_fields=['callback_url', 'estado', 'tentativas_envio', 'total_geral'])

    registrar_historico(
        'FaturaEletronica', fatura.pk, fatura.numero_fatura, 'Adicionada à fila de envio',
        estado_anterior='Rascunho', estado_novo='Em Fila',
        valor=fatura.total_geral,
        utilizador_id=request.session.get('usuario_id'),
        utilizador_nome=(request.session.get('usuario') or {}).get('nome', ''),
        cliente_nome=fatura.cliente.nome,
        banca_id=fatura.banca_id, filial_id=fatura.filial_id,
    )
    messages.success(
        request,
        'Documento adicionado à fila de envio à AGT. O estado é atualizado '
        'automaticamente após o registo e validação.',
    )
    return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)


@requer_sessao_ativa
@require_POST
def fatura_eletronica_cancelar(request, pk):
    """Cancela um documento eletrónico ainda não aprovado pela AGT."""
    fatura = _get_object_or_404_com_scope(request, FaturaEletronica, pk)
    estado_anterior = fatura.estado

    if estado_anterior == 'Cancelada':
        messages.error(request, 'A fatura eletrónica já está cancelada.')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    # Enquanto está na AGT (ou já aprovada) não pode ser cancelada localmente.
    if estado_anterior not in ('Rascunho', 'Rejeitada AGT'):
        messages.error(
            request,
            'Só é possível cancelar documentos em Rascunho ou rejeitados pela AGT.',
        )
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    motivo = (request.POST.get('motivo') or '').strip()
    fatura.estado = 'Cancelada'
    if motivo:
        prefixo = f'{fatura.observacoes}\n' if fatura.observacoes else ''
        fatura.observacoes = f'{prefixo}Cancelamento: {motivo}'[:5000]
    fatura.save(update_fields=['estado', 'observacoes'])

    registrar_historico(
        'FaturaEletronica', fatura.pk, fatura.numero_fatura, 'Cancelada',
        estado_anterior=estado_anterior, estado_novo='Cancelada',
        valor=fatura.total_geral,
        utilizador_id=request.session.get('usuario_id'),
        utilizador_nome=(request.session.get('usuario') or {}).get('nome', ''),
        cliente_nome=fatura.cliente.nome,
        banca_id=fatura.banca_id, filial_id=fatura.filial_id,
    )
    messages.success(request, 'Fatura eletrónica cancelada.')
    return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)


@requer_sessao_ativa
def fatura_eletronica_pdf(request, pk):
    """Gera PDF da Fatura Eletrónica validada pela AGT.

    Só está disponível quando o estado é 'Aprovada AGT' (download condicional).
    """
    fatura = _get_object_or_404_com_scope(request, FaturaEletronica, pk)

    if fatura.estado != 'Aprovada AGT':
        messages.error(
            request,
            'O PDF da fatura eletrónica só pode ser gerado após a validação pela AGT '
            '(estado: Aprovada AGT).'
        )
        return redirect('financeiro:fatura_eletronica_detalhe', pk=pk)

    buffer = io.BytesIO()

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import (
        Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT

    PAGE_W, PAGE_H = A4
    MARGIN = 1.2 * cm
    W = PAGE_W - 2 * MARGIN

    COR_PRETO = colors.HexColor('#0f172a')
    COR_CINZA = colors.HexColor('#64748b')
    COR_CLARO = colors.HexColor('#f1f5f9')
    COR_BORDA = colors.HexColor('#cbd5e1')
    COR_PRIMARIO = colors.HexColor('#0f172a')
    COR_VERDE = colors.HexColor('#059669')

    def st(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=9, textColor=COR_PRETO, leading=12)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    s_titulo = st('titulo', fontName='Helvetica-Bold', fontSize=16, textColor=COR_PRIMARIO, alignment=TA_CENTER, leading=20)
    s_subtitulo = st('subtitulo', fontSize=10, textColor=COR_CINZA, alignment=TA_CENTER, leading=13)
    s_normal = st('normal')
    s_bold = st('bold', fontName='Helvetica-Bold')
    s_right = st('right', alignment=TA_RIGHT)
    s_center = st('center', alignment=TA_CENTER)
    s_th = st('th', fontName='Helvetica-Bold', fontSize=8, textColor=colors.white, alignment=TA_CENTER, leading=10)
    s_td = st('td', fontSize=8, leading=10)
    s_td_right = st('td_r', fontSize=8, leading=10, alignment=TA_RIGHT)

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=1.0 * cm, bottomMargin=1.2 * cm,
        title=f'Fatura Eletronica {fatura.numero_fatura}',
        author='SICDOA',
    )

    elementos = []

    # ── Cabeçalho ───────────────────────────────────────────────────────────────
    elementos.append(Paragraph('FATURA ELETRÓNICA — AGT', s_titulo))
    elementos.append(Paragraph('Documento fiscal validado pela Administração Geral Tributária (AGT)', s_subtitulo))
    elementos.append(Spacer(1, 0.4 * cm))
    elementos.append(HRFlowable(width='100%', thickness=1.2, color=COR_PRIMARIO))
    elementos.append(Spacer(1, 0.4 * cm))

    # ── Dados do documento ──────────────────────────────────────────────────────
    dados = [
        ['Número da Fatura', fatura.numero_fatura],
        ['Tipo de Documento', fatura.get_tipo_documento_display()],
        ['Estado', 'Aprovada AGT'],
        ['Cliente', fatura.cliente.nome],
        ['NIF do Cliente', fatura.cliente.nif or '—'],
        ['Total', f'{fatura.total_geral:,.2f} KZ'.replace(',', 'X').replace('.', ',').replace('X', '.')],
        ['Data de Emissão', fatura.data_emissao.strftime('%d/%m/%Y %H:%M')],
        ['Enviada à AGT em', fatura.data_envio_agt.strftime('%d/%m/%Y %H:%M') if fatura.data_envio_agt else '—'],
        ['Request ID AGT', fatura.request_id or '—'],
        ['Banca', fatura.banca.nome if fatura.banca else '—'],
        ['Filial', fatura.filial.provincia if fatura.filial else '—'],
        ['Criado por', fatura.criado_por_nome or '—'],
    ]

    tabela = Table(
        [[Paragraph(f'<b>{k}</b>', s_td), Paragraph(v, s_td)] for k, v in dados],
        colWidths=[5.2 * cm, W - 5.2 * cm],
    )
    tabela.setStyle(TableStyle([
        ('GRID', (0, 0), (-1, -1), 0.5, COR_BORDA),
        ('BACKGROUND', (0, 0), (0, -1), COR_CLARO),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]))
    elementos.append(tabela)
    elementos.append(Spacer(1, 0.5 * cm))

    # ── Resposta da AGT ─────────────────────────────────────────────────────────
    if fatura.resposta_agt:
        elementos.append(Paragraph('Resposta da AGT', s_bold))
        elementos.append(Spacer(1, 0.15 * cm))
        elementos.append(Paragraph(str(fatura.resposta_agt)[:2000], s_normal))
        elementos.append(Spacer(1, 0.4 * cm))

    # ── Observações ─────────────────────────────────────────────────────────────
    if fatura.observacoes:
        elementos.append(Paragraph('Observações', s_bold))
        elementos.append(Spacer(1, 0.15 * cm))
        elementos.append(Paragraph(fatura.observacoes, s_normal))
        elementos.append(Spacer(1, 0.4 * cm))

    # ── Rodapé ──────────────────────────────────────────────────────────────────
    elementos.append(HRFlowable(width='100%', thickness=0.8, color=COR_BORDA))
    elementos.append(Spacer(1, 0.2 * cm))
    elementos.append(Paragraph(
        f'Gerado pelo SICDOA em {datetime.now().strftime("%d/%m/%Y %H:%M")} '
        f'| Documento validado pela AGT — Request ID: {fatura.request_id or "—"}',
        st('rodape', fontSize=7, textColor=COR_CINZA, alignment=TA_CENTER, leading=9),
    ))

    doc.build(elementos)
    buffer.seek(0)

    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="fatura_eletronica_{fatura.numero_fatura}.pdf"'
    return response


@requer_sessao_ativa
def fatura_eletronica_estados_json(request):
    """Endpoint JSON para short polling do frontend.

    Retorna a lista de faturas com pk, estado, resposta_agt e observacoes,
    permitindo que o frontend atualize as linhas da tabela sem recarregar a página.
    """
    qs = FaturaEletronica.objects.all()
    # Reutiliza a mesma lógica de escopo de cliente/banca da ListView.
    try:
        from users.permissoes import get_usuario_permissoes, _tem_escopo_filial
        banca_usuario_id = request.session.get('banca_usuario_id')
        usuario_id = banca_usuario_id if banca_usuario_id else request.session.get('usuario_id')
        perm_set = get_usuario_permissoes(request)
        banca_id = request.session.get('banca_id')
        if not banca_id:
            if usuario_id:
                qs = qs.filter(cliente__usuario_id=usuario_id)
        else:
            qs = qs.filter(banca_id=banca_id)
            filial_id = request.session.get('colaborador_filial_id')
            if _tem_escopo_filial(perm_set, filial_id) and filial_id:
                qs = qs.filter(filial_id=filial_id)
    except Exception:
        pass

    dados = list(
        qs.values('pk', 'numero_fatura', 'estado', 'resposta_agt', 'observacoes',
                  'total_geral', 'request_id', 'document_no')
    )
    # Converte Decimal para string para serialização JSON.
    for item in dados:
        if item.get('total_geral') is not None:
            item['total_geral'] = str(item['total_geral'])
    return JsonResponse({'faturas': dados})


def _obter_ip_cliente(request):
    """Devolve o IP de origem, respeitando proxies reversos."""
    encaminhado = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if encaminhado:
        return encaminhado.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR') or None


@csrf_exempt
@require_POST
def fatura_eletronica_callback_agt(request):
    """Webhook público para a AGT confirmar o processamento assíncrono.

    Não exige sessão porque a AGT invoca este endpoint servidor-a-servidor.
    A assinatura é validada por ordem de preferência:
      1. JWS RS256 no cabeçalho `X-AGT-Signature` (ou campo `jwsSignature`),
         verificada com a chave pública da AGT configurada;
      2. HMAC-SHA256 (`settings.AGT_CALLBACK_SECRET`) como compatibilidade.

    O payload bruto é guardado numa fila persistente (`CallbackAGT`) antes de
    qualquer alteração de estado. Por omissão o evento é processado de imediato
    (resposta rápida), ficando disponível para reprocessamento pelo comando
    `processar_callbacks_agt` caso algo falhe.
    """
    raw = request.body or b''

    data = None
    if raw:
        try:
            data = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            data = None
    if data is None and request.POST:
        data = request.POST.dict()
    if not isinstance(data, dict) or not data:
        logger.warning('Callback AGT rejeitado: payload inválido.')
        return JsonResponse(
            {'status': 'error', 'message': 'Payload inválido.'}, status=400
        )

    request_id, document_no = agt_callbacks.extrair_identificadores(data)
    fatura = None
    if request_id:
        fatura = FaturaEletronica.objects.filter(request_id=request_id).first()
    if fatura is None and document_no:
        fatura = (
            FaturaEletronica.objects.filter(document_no=document_no).order_by('-pk').first()
            or FaturaEletronica.objects.filter(numero_fatura=document_no).order_by('-pk').first()
        )

    config = ConfiguracaoAGT.obter(fatura.banca_id if fatura else None)
    secret = (getattr(settings, 'AGT_CALLBACK_SECRET', '') or '').strip()
    if config is None and not secret:
        return JsonResponse(
            {'status': 'error',
             'message': 'Integração AGT não configurada para validar o callback.'},
            status=401,
        )

    assinatura = (
        request.headers.get('X-AGT-Signature')
        or request.headers.get('X-Signature')
        or ''
    )
    try:
        payload_validado = agt_service.verificar_assinatura_callback(
            assinatura, data, config, secret, corpo_bruto=raw,
        )
    except agt_service.AGTErro as exc:
        logger.warning('Callback AGT rejeitado: %s', exc)
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=401)

    # Quando a AGT assina o próprio evento em JWS, o payload autenticado é a
    # fonte de verdade (o corpo pode transportar apenas o envelope).
    if (
        isinstance(payload_validado, dict) and payload_validado
        and payload_validado is not data
        and any(k in payload_validado for k in (
            'requestID', 'request_id', 'requestId', 'documentNo',
            'status', 'estado', 'state',
        ))
    ):
        data = payload_validado

    evento, _criado = agt_callbacks.registar_evento(
        raw, data,
        headers=dict(request.headers),
        ip=_obter_ip_cliente(request),
        assinatura_valida=True,
    )

    if not getattr(settings, 'AGT_CALLBACK_PROCESSAR_IMEDIATO', True):
        return JsonResponse(
            {'status': 'accepted', 'evento_id': evento.pk}, status=202
        )

    try:
        resultado = agt_callbacks.processar_evento(evento)
    except Exception:  # noqa: BLE001 - a AGT deve receber 500 para reenviar
        logger.exception('Falha ao processar callback AGT #%s', evento.pk)
        return JsonResponse(
            {'status': 'error', 'message': 'Erro interno ao processar o callback.'},
            status=500,
        )

    if not resultado.get('ok'):
        return JsonResponse(
            {'status': 'error', 'message': resultado.get('motivo') or 'Erro.'},
            status=404,
        )

    return JsonResponse({
        'status': 'ok',
        'duplicado': resultado.get('duplicado', False),
        'numero_fatura': resultado.get('numero_fatura', ''),
        'estado': resultado.get('estado', ''),
    })


@requer_sessao_ativa
@require_POST
def fatura_eletronica_consultar_estado(request, pk):
    """Consulta manualmente o estado do documento na AGT (obterEstado).

    Serve de reconciliação quando o callback da AGT não chega: atualiza o
    estado local (ex.: 'Enviada AGT' -> 'Aprovada AGT' / 'Rejeitada AGT').
    """
    fatura = get_object_or_404(FaturaEletronica, pk=pk)

    try:
        resultado = agt_service.reconciliar_fatura(fatura)
    except agt_service.AGTErro as exc:
        messages.error(request, f'Erro ao consultar a AGT: {exc}')
        return redirect('financeiro:fatura_eletronica_detalhe', pk=fatura.pk)

    if not resultado.get('ok'):
        messages.warning(request, resultado.get('motivo') or 'Não foi possível consultar o estado.')
    elif resultado.get('alterado'):
        messages.success(request, f'Estado atualizado: {resultado.get("estado")}.')
    else:
        messages.info(request, resultado.get('motivo') or 'Estado confirmado sem alterações.')

    return redirect('financeiro:fatura_eletronica_detalhe', pk=fatura.pk)


# ═══ Configuração AGT ═════════════════════════════════════════════════════════

def _resolver_banca_id(request):
    """Resolve a banca do utilizador, preenchendo a sessão quando possível."""
    banca_id = request.session.get('banca_id')
    if banca_id:
        return banca_id
    from rh.models import Colaborador as _Col
    if request.session.get('tipo_usuario') == 'colaborador':
        col = _Col.objects.filter(pk=request.session.get('colaborador_id')).first()
    else:
        col = _Col.objects.filter(usuario_id=request.session.get('usuario_id')).first()
    if col and col.banca_id:
        request.session['banca_id'] = col.banca_id
        if col.filial_id and not request.session.get('colaborador_filial_id'):
            request.session['colaborador_filial_id'] = col.filial_id
        return col.banca_id
    return None


@requer_sessao_ativa
def fatura_eletronica_configuracao(request):
    """Edita a configuração global da integração AGT.

    A configuração é única para todo o sistema e só pode ser alterada por
    Administradores e Super Administradores.
    """
    if not _user_tem_acesso_total(request):
        messages.error(
            request,
            'Apenas o Administrador ou Super Administrador pode configurar a integração AGT.',
        )
        return redirect('financeiro:fatura_eletronica_lista')

    config = (
        ConfiguracaoAGT.objects.filter(banca__isnull=True)
        .order_by('-atualizado_em').first()
    )

    if request.method == 'POST':
        form = ConfiguracaoAGTForm(request.POST, instance=config, request=request)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.banca_id = None
            obj.save()
            messages.success(request, 'Configuração AGT guardada com sucesso.')
            return redirect('financeiro:fatura_eletronica_configuracao')
        messages.error(request, 'Corrija os erros assinalados no formulário.')
    else:
        form = ConfiguracaoAGTForm(instance=config, request=request)

    context = _base_context(request)
    context.update({
        'form': form,
        'config': config,
        'configurada': bool(config and config.configurada),
        'callback_url_publica': request.build_absolute_uri(
            reverse('fatura_eletronica_callback_agt')
        ),
        'active_menu': 'Financeiro',
        'active_sub': 'fatura_eletronica_config',
        # Esta página é a exceção no módulo financeiro: só o Administrador/
        # Super Administrador acede e tem de poder gravar a configuração.
        'pode_escrever': True,
    })
    return render(request, 'financeiro/fatura_eletronica_configuracao.html', context)


# ═══ Séries de Fatura Eletrónica ═════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class SerieFaturaEletronicaListView(BaseContextMixin, ListView):
    model = SerieFaturaEletronica
    template_name = 'financeiro/serie_fatura_eletronica_lista.html'
    context_object_name = 'series'
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().select_related('banca')
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            qs = qs.filter(db_models.Q(banca_id=banca_id) | db_models.Q(banca__isnull=True))
        return qs.order_by('-ano', 'tipo_documento', 'referencia')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica_series'
        context['tipos_documento'] = SerieFaturaEletronica.TIPOS_DOCUMENTO
        return context


class _SerieFaturaEletronicaFormMixin(BaseContextMixin):
    model = SerieFaturaEletronica
    form_class = SerieFaturaEletronicaForm
    template_name = 'financeiro/serie_fatura_eletronica_form.html'
    success_url = reverse_lazy('financeiro:serie_fatura_eletronica_lista')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['request'] = self.request
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'fatura_eletronica_series'
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
class SerieFaturaEletronicaCreateView(_SerieFaturaEletronicaFormMixin, CreateView):
    def form_valid(self, form):
        banca_id = _resolver_banca_id(self.request)
        if banca_id:
            form.instance.banca_id = banca_id
        form.instance.estado = 'Rascunho'
        messages.success(
            self.request,
            'Série criada. Comunique-a à AGT para obter o código fiscal autorizado.',
        )
        return super().form_valid(form)


@method_decorator(requer_sessao_ativa, name='dispatch')
class SerieFaturaEletronicaUpdateView(_SerieFaturaEletronicaFormMixin, UpdateView):
    def form_valid(self, form):
        messages.success(self.request, 'Série atualizada com sucesso.')
        return super().form_valid(form)


@requer_sessao_ativa
@require_POST
def serie_fatura_eletronica_comunicar(request, pk):
    """Comunica a série à AGT (serviço solicitarSerie) e guarda o código fiscal."""
    serie = get_object_or_404(SerieFaturaEletronica, pk=pk)

    if serie.estado == 'Comunicada':
        messages.error(request, 'Esta série já está comunicada à AGT.')
        return redirect('financeiro:serie_fatura_eletronica_lista')

    config = ConfiguracaoAGT.obter(serie.banca_id or request.session.get('banca_id'))
    if config is None or not config.configurada:
        messages.error(
            request,
            'A integração AGT não está configurada (NIF, certificação do software e chaves).',
        )
        return redirect('financeiro:fatura_eletronica_configuracao')

    try:
        resultado = agt_service.solicitar_serie(serie, config)
    except agt_service.AGTErro as exc:
        serie.estado = 'Rejeitada'
        serie.erro_comunicacao = str(exc)[:5000]
        serie.save(update_fields=['estado', 'erro_comunicacao'])
        messages.error(request, f'Erro de comunicação com a AGT: {exc}')
        return redirect('financeiro:serie_fatura_eletronica_lista')

    if resultado.get('ok'):
        serie.codigo_fiscal = resultado.get('codigo_fiscal') or serie.codigo_fiscal
        if resultado.get('primeiro_numero'):
            serie.numero_inicial = int(resultado['primeiro_numero'])
        serie.numero_final = resultado.get('ultimo_numero') or serie.numero_final
        serie.estado = 'Comunicada'
        serie.data_comunicacao = timezone.now()
        serie.erro_comunicacao = ''
        serie.save(update_fields=[
            'codigo_fiscal', 'numero_inicial', 'numero_final',
            'estado', 'data_comunicacao', 'erro_comunicacao',
        ])
        messages.success(
            request,
            f'Série comunicada à AGT. Código atribuído: {serie.codigo_fiscal}.',
        )
    else:
        serie.estado = 'Rejeitada'
        serie.erro_comunicacao = json.dumps(
            resultado.get('erros') or resultado.get('resposta'), ensure_ascii=False
        )[:5000]
        serie.save(update_fields=['estado', 'erro_comunicacao'])
        messages.error(
            request,
            'A AGT rejeitou a comunicação da série. Consulte os erros na lista.',
        )

    return redirect('financeiro:serie_fatura_eletronica_lista')


@requer_sessao_ativa
@require_POST
def serie_fatura_eletronica_eliminar(request, pk):
    """Elimina uma série em Rascunho ou Rejeitada."""
    serie = get_object_or_404(SerieFaturaEletronica, pk=pk)
    if serie.estado == 'Comunicada':
        messages.error(request, 'Não é possível eliminar uma série já comunicada à AGT.')
        return redirect('financeiro:serie_fatura_eletronica_lista')
    serie.delete()
    messages.success(request, 'Série eliminada.')
    return redirect('financeiro:serie_fatura_eletronica_lista')


def _get_object_or_404_com_scope(request, model, pk, scope_field='cliente__usuario_id'):
    base = {'pk': pk}
    banca_id = request.session.get('banca_id')
    if banca_id:
        base['banca_id'] = banca_id
        filial_id = request.session.get('colaborador_filial_id')
        if filial_id and hasattr(model, 'filial_id'):
            from users.permissoes import get_usuario_permissoes
            perm_set = get_usuario_permissoes(request)
            if _tem_escopo_filial(perm_set, filial_id):
                base['filial_id'] = filial_id
    if _tem_acesso_global(request):
        return get_object_or_404(model, **base)
    usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
    if not usuario_id:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Sessão inválida.')
    base[scope_field] = usuario_id
    return get_object_or_404(model, **base)




# ═══ Facturas Finais ═════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class FacturaClienteListView(BaseContextMixin, ListView):
    model = FacturaCliente
    template_name = 'financeiro/factura_lista.html'
    context_object_name = 'facturas'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_factura__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_finais'
        base_qs = self.get_queryset()
        agg = base_qs.aggregate(
            total_valor=Sum('valor_total'),
            total_pago=Sum('valor_pago'),
            total_pendente=Sum(
                db_models.Case(
                    db_models.When(estado='Pendente', then='valor_total'),
                    default=Value(0),
                    output_field=db_models.DecimalField(),
                )
            ),
        )
        context['total_facturado'] = agg['total_valor'] or Decimal('0')
        context['total_recebido'] = agg['total_pago'] or Decimal('0')
        context['total_pendente'] = (agg['total_pendente'] or Decimal('0'))
        total_valor = context['total_facturado']
        context['percent_recebido'] = round((context['total_recebido'] / total_valor * 100), 1) if total_valor else 0
        context['total_facturas'] = base_qs.count()
        context['total_pago_count'] = base_qs.filter(estado='Paga').count()
        context['total_pendente_count'] = base_qs.filter(estado='Pendente').count()
        return context

# ELIMINADO: Criacão standalone substituída pela criacão a partir da Requisição de Fundo
# @method_decorator(requer_sessao_ativa, name='dispatch')
# @method_decorator(requer_escrita_financeira, name='dispatch')
# class FacturaClienteCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
#     model = FacturaCliente
#     form_class = FacturaClienteForm
#     template_name = 'financeiro/factura_form.html'
#     success_url = reverse_lazy('financeiro:factura_lista')
#     success_message = "Factura Final criada com sucesso!"
# 
#     def form_valid(self, form):
#         form.instance.criado_por_id = self.request.session.get('usuario_id')
#         usuario_data = self.request.session.get('usuario', {})
#         form.instance.criado_por_nome = usuario_data.get('nome', '')
#         form.instance.banca_id = self.request.session.get('banca_id') or getattr(form.instance.cliente, 'banca_id', None)
#         form.instance.filial_id = self.request.session.get('colaborador_filial_id')
#         response = super().form_valid(form)
#         registrar_historico(
#             'Factura', self.object.pk, self.object.numero_factura, 'Criada',
#             estado_novo=self.object.estado, valor=self.object.valor_total,
#             utilizador_id=self.object.criado_por_id, utilizador_nome=self.object.criado_por_nome,
#             cliente_nome=self.object.cliente.nome,
#             banca_id=self.object.banca_id, filial_id=self.object.filial_id,
#         )
#         return response
# 
#     def get_context_data(self, **kwargs):
#         context = super().get_context_data(**kwargs)
#         context['titulo'] = "Nova Factura Final"
#         context['active_menu'] = 'Financeiro'
#         context['active_sub'] = 'facturas_finais'
#         clientes_qs = Cliente.objects.filter(ativo=True)
#         filtro_cliente = self._get_user_filter_direct()
#         if filtro_cliente:
#             clientes_qs = clientes_qs.filter(**filtro_cliente)
#         context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
#         processos_qs = DeclaracaoUnica.objects.filter(status='Aprovada')
#         context['processos_json'] = json.dumps(list(processos_qs.values('id', 'nif_declarante', 'numero_du')))
#         return context

@method_decorator(requer_sessao_ativa, name='dispatch')
class FacturaClienteDetailView(BaseContextMixin, DetailView):
    model = FacturaCliente
    template_name = 'financeiro/factura_detalhe.html'
    context_object_name = 'factura'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'processo_aduaneiro', 'requisicao_fundo')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_finais'
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='Factura', documento_id=self.object.pk
        )[:20]

        f = self.object
        context['saldo_restante'] = f.valor_total - f.valor_pago
        if f.valor_total and f.valor_total > 0:
            context['pago_percent'] = min(100, int((f.valor_pago or 0) / f.valor_total * 100))
        else:
            context['pago_percent'] = 0

        from datetime import date as _date
        hoje = _date.today()
        if f.data_vencimento:
            context['dias_restantes'] = (f.data_vencimento - hoje).days
        else:
            context['dias_restantes'] = 0

        # Taxa retenção dinâmica (da Requisição vinculada ou 14%)
        taxa_iva_pct = '14'
        if f.requisicao_fundo_id:
            try:
                _rf_iva = RequisicaoFundo.objects.filter(pk=f.requisicao_fundo_id).values_list('taxa_iva', flat=True).first()
                if _rf_iva:
                    taxa_iva_pct = _rf_iva
            except Exception:
                pass
        context['taxa_iva_pct'] = taxa_iva_pct

        # Notas de Débito geradas a partir desta factura (standalone, via motivo)
        context['notas_debito_ft'] = NotaDebito.objects.filter(
            cliente_id=f.cliente_id,
            motivo__contains=f.numero_factura,
        ).order_by('-data_criacao')

        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class FacturaClienteUpdateView(BaseContextMixin, SuccessMessageMixin, UpdateView):
    model = FacturaCliente
    form_class = FacturaClienteForm
    template_name = 'financeiro/factura_form.html'
    success_message = "Factura Final actualizada com sucesso!"

    def get_queryset(self):
        qs = super().get_queryset()
        # Apenas facturas "Pendente" podem ser editadas.
        qs = qs.filter(estado='Pendente')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def get_success_url(self):
        return reverse('financeiro:factura_detalhe', kwargs={'pk': self.object.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Editar Factura Final"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_finais'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        processos_qs = DeclaracaoUnica.objects.all()
        filtro_du = self._get_user_filter_direct()
        if filtro_du:
            processos_qs = processos_qs.filter(**filtro_du)
        context['processos_json'] = json.dumps(list(processos_qs.values('id', 'nif_declarante', 'numero_du')))

        # ── Gestão de custos por linha (facturas geradas de Requisição) ──
        # A Fatura Final contém apenas Honorários/Licenciamento/Inerentes;
        # cada linha pode ser corrigida e é possível adicionar novos custos.
        rf = self.object.requisicao_fundo
        context['gerir_linhas'] = False
        if rf is not None:
            linhas = list(rf.linhas.all().order_by('ordem'))
            linhas_fatura = [l for l in linhas if _linha_na_fatura_final(l)]
            linhas_nd = [l for l in linhas if not _linha_na_fatura_final(l)]
            context['gerir_linhas'] = True
            context['requisicao'] = rf
            context['linhas_fatura'] = linhas_fatura
            context['linhas_nd'] = linhas_nd
            context['taxa_retencao'] = rf.taxa_iva or '14'
            context['notas_debito_ft'] = NotaDebito.objects.filter(
                cliente_id=self.object.cliente_id,
                motivo__contains=self.object.numero_factura,
            ).order_by('-data_criacao')
            tipos_nd = []
            for _grupo in (RequisicaoFundoLinha.DESPESAS_DOCUMENTADAS,
                           RequisicaoFundoLinha.DESPESAS_NAODOCUMENTADAS):
                for _v, _l in _grupo:
                    if _v not in TIPOS_FATURA_FINAL and _v not in tipos_nd:
                        tipos_nd.append(_v)
            context['tipos_fatura'] = sorted(TIPOS_FATURA_FINAL)
            context['tipos_nd'] = tipos_nd
            context['despesas_doc_json'] = json.dumps([v for v, _l in RequisicaoFundoLinha.DESPESAS_DOCUMENTADAS])
            context['despesas_naodoc_json'] = json.dumps([v for v, _l in RequisicaoFundoLinha.DESPESAS_NAODOCUMENTADAS])
        return context

    def _processar_linhas_custos(self, factura):
        """Aplica correções/adições/remoções de custos vindas do editor por linhas.

        REGRA: na edição NÃO se emite Nota de Crédito nem Nota de Débito.
        O aceite da requisição equivale ao pagamento do valor pedido; ao editar,
        todos os custos (novos ou corrigidos) recalculam o total da factura e
        o valor já pago opera sobre o novo total (a diferença aparece no Saldo).
        As linhas já faturadas via Nota de Débito ficam de fora (só leitura).

        Retorna (ok, erros).
        """
        from .models import RequisicaoFundoLinha
        rf = factura.requisicao_fundo
        if rf is None:
            return True, []
        erros = []
        post = self.request.POST

        # 1) Linhas existentes da fatura: corrigir valor/descrição ou remover
        for linha in list(rf.linhas.all()):
            if not _linha_na_fatura_final(linha):
                continue
            prefixo = f'linha_{linha.pk}_'
            if prefixo + 'valor' not in post and prefixo + 'remover' not in post:
                continue
            if post.get(prefixo + 'remover') == '1':
                linha.delete()
                continue
            try:
                novo_valor = parse_valor_monetario(post.get(prefixo + 'valor', ''))
            except ValueError:
                erros.append(f'Linha "{linha.descricao}": valor inválido.')
                continue
            nova_desc = (post.get(prefixo + 'descricao') or '').strip() or linha.descricao
            if nova_desc != linha.descricao or novo_valor != linha.valor:
                linha.descricao = nova_desc
                linha.valor = novo_valor
                linha.save()

        # 2) Novos custos (qualquer tipo): entram na factura, sem ND/NC
        novas = []
        for i in range(40):
            tipo = (post.get(f'nova_{i}_tipo') or '').strip()
            if not tipo:
                continue
            raw_valor = (post.get(f'nova_{i}_valor') or '').strip()
            if not raw_valor:
                continue
            try:
                valor = parse_valor_monetario(raw_valor)
            except ValueError:
                erros.append(f'Novo custo "{tipo}": valor inválido.')
                continue
            if valor <= 0:
                continue
            desc = (post.get(f'nova_{i}_descricao') or '').strip() or tipo
            documentada = (post.get(f'nova_{i}_documentada') or 'false') == 'true'
            if documentada and not self.request.FILES.get(f'nova_{i}_documento'):
                erros.append(f'Novo custo "{tipo}": anexe o comprovativo (despesa documentada).')
                continue
            nova_linha = RequisicaoFundoLinha(
                requisicao=rf,
                tipo_custo='Honorários do Despachante' if tipo == 'Honorários' else 'Outras Despesas',
                descricao=desc[:255],
                documentada=documentada,
                despesa_tipo=tipo,
                valor=valor,
                ordem=(rf.linhas.count() + 1),
            )
            _doc_file = self.request.FILES.get(f'nova_{i}_documento')
            if _doc_file:
                nova_linha.documento_justificativo = _doc_file
            nova_linha.save()
            novas.append(nova_linha)

        # 3) Recalcular factura: linhas da fatura + TODAS as novas
        # (linhas já faturadas via Nota de Débito ficam de fora).
        linhas_base = [l for l in rf.linhas.all() if _linha_na_fatura_final(l) or l in novas]
        (hon, tax, emo, ope, iva, ret, _tot) = _mapear_linhas_fatura_final(linhas_base, rf.taxa_iva)
        factura.honorarios_despachante = hon
        factura.taxas_aduaneiras = tax
        factura.emolumentos = emo
        factura.despesas_operacionais = ope
        factura.iva = iva
        factura.retencao = ret

        if novas:
            messages.success(
                self.request,
                f'{len(novas)} novo(s) custo(s) adicionado(s) ({fmt_kz(sum((l.valor or Decimal("0")) for l in novas))} KZ) — total recalculado.',
            )
        return (len(erros) == 0), erros

    def form_valid(self, form):
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            if form.instance.cliente and form.instance.cliente.banca_id != banca_id:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
            if form.instance.processo_aduaneiro and getattr(form.instance.processo_aduaneiro, 'banca_id', None) and form.instance.processo_aduaneiro.banca_id != banca_id:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied('O processo aduaneiro seleccionado não pertence à sua banca.')
        # Gestão por linhas sobrepõe-se aos totais agregados do formulário
        if self.request.POST.get('gerir_linhas') == '1' and form.instance.requisicao_fundo_id:
            form.instance.requisicao_fundo = RequisicaoFundo.objects.get(pk=form.instance.requisicao_fundo_id)
            ok, erros = self._processar_linhas_custos(form.instance)
            if not ok:
                for e in erros:
                    messages.error(self.request, e)
                return self.form_invalid(form)
        form.instance.banca_id = banca_id or getattr(form.instance.cliente, 'banca_id', None)
        form.instance.filial_id = self.request.session.get('colaborador_filial_id')
        response = super().form_valid(form)
        registrar_historico(
            'Factura', self.object.pk, self.object.numero_factura, 'Editada',
            estado_novo=self.object.estado, valor=self.object.valor_total,
            utilizador_id=self.request.session.get('usuario_id'),
            utilizador_nome=self.request.session.get('usuario', {}).get('nome', ''),
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_factura(request, pk):
    factura = _get_object_or_404_com_scope(request, FacturaCliente, pk)
    if factura.estado in ('Cancelada', 'Paga'):
        messages.error(request, 'Apenas facturas com estado "Pendente" ou "Parcialmente Paga" podem ser canceladas.')
        return redirect('financeiro:factura_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = factura.estado
        factura.estado = 'Cancelada'
        factura.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Factura', factura.pk, factura.numero_factura, 'Cancelada',
            estado_anterior=estado_anterior, estado_novo='Cancelada', valor=factura.valor_total,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=factura.cliente.nome,
            banca_id=factura.banca_id, filial_id=factura.filial_id,
        )
        messages.success(request, f'Factura {factura.numero_factura} cancelada com sucesso.')
    return redirect('financeiro:factura_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
@require_POST
def eliminar_factura(request, pk):
    factura = _get_object_or_404_com_scope(request, FacturaCliente, pk)
    
    if factura.recibos.exists():
        messages.error(request, 'Não é possível eliminar uma factura que já possui recibos associados.')
        return redirect('financeiro:factura_detalhe', pk=pk)
    
    numero = factura.numero_factura
    factura.delete()
    messages.success(request, f'Factura {numero} eliminada com sucesso.')
    return redirect('financeiro:factura_lista')


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def factura_enviar_email(request, pk):
    factura = _get_object_or_404_com_scope(request, FacturaCliente, pk)
    cliente = factura.cliente

    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:factura_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar
        from django.test import RequestFactory

        _rf = RequestFactory()
        _internal_req = _rf.get(f'/financeiro/facturas/{pk}/pdf/')
        _internal_req.session = request.session
        _internal_req.user = request.user
        _pdf_response = factura_pdf(_internal_req, pk)
        anexos = [(f'Factura_{factura.numero_factura}.pdf', _pdf_response.content, 'application/pdf')]

        assunto = f"Factura Final {factura.numero_factura} – SICDOA"

        texto = f"""Prezado(a) {cliente.nome},

Segue em anexo a Factura Final referente à prestação de serviços de despacho.

Detalhes:
  Número: {factura.numero_factura}
  Valor Total: {fmt_kz(factura.valor_total)} KZ
  Valor Pago: {fmt_kz(factura.valor_pago)} KZ
  Estado: {factura.estado}
  Data de Vencimento: {factura.data_vencimento.strftime('%d/%m/%Y')}

Agradecemos a sua preferência.

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Factura Final</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Segue em anexo a Factura Final com os seguintes detalhes:</p>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número:</td>
                    <td style="padding: 10px;">{factura.numero_factura}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Total:</td>
                    <td style="padding: 10px; font-weight: bold; color: #137fec;">{fmt_kz(factura.valor_total)} KZ</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Pago:</td>
                    <td style="padding: 10px;">{fmt_kz(factura.valor_pago)} KZ</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Estado:</td>
                    <td style="padding: 10px;">{factura.estado}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Vencimento:</td>
                    <td style="padding: 10px;">{factura.data_vencimento.strftime('%d/%m/%Y')}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Processo:</td>
                    <td style="padding: 10px;">{factura.processo_aduaneiro.numero_du if factura.processo_aduaneiro else 'N/D'}</td>
                </tr>
            </table>
            <p style="margin-top: 25px;">Agradecemos a sua preferência.</p>
            <p>Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Factura {factura.numero_factura} enviada por e-mail para {cliente.email} com sucesso.')
    except Exception as e:
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:factura_detalhe', pk=pk)


# ═══ Gestão de Recibos ═══════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class ReciboClienteListView(BaseContextMixin, ListView):
    model = ReciboCliente
    template_name = 'financeiro/recibo_lista.html'
    context_object_name = 'recibos'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_recibo__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'recibos'
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class ReciboClienteCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
    model = ReciboCliente
    form_class = ReciboClienteForm
    template_name = 'financeiro/recibo_form.html'
    success_url = reverse_lazy('financeiro:recibo_lista')
    success_message = "Recibo emitido com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def form_valid(self, form):
        form.instance.utilizador_responsavel_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_responsavel_nome = usuario_data.get('nome', '')
        banca_id = self.request.session.get('banca_id')
        form.instance.banca_id = banca_id or getattr(form.instance.cliente, 'banca_id', None)
        form.instance.filial_id = self.request.session.get('colaborador_filial_id')
        if banca_id and form.instance.cliente and form.instance.cliente.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
        if banca_id and form.instance.factura and getattr(form.instance.factura, 'banca_id', None) and form.instance.factura.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('A factura selecionada não pertence à sua banca.')
        response = super().form_valid(form)
        registrar_historico(
            'Recibo', self.object.pk, self.object.numero_recibo, 'Criado',
            estado_novo='Pago', valor=self.object.valor_recebido,
            utilizador_id=self.object.utilizador_responsavel_id, utilizador_nome=self.object.utilizador_responsavel_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Novo Recibo de Cliente"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'recibos'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.all()
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total', 'valor_pago')), cls=DjangoJSONEncoder)
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
class ReciboClienteDetailView(BaseContextMixin, DetailView):
    model = ReciboCliente
    template_name = 'financeiro/recibo_detalhe.html'
    context_object_name = 'recibo'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'recibos'
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='Recibo', documento_id=self.object.pk
        )[:20]
        return context


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_recibo(request, pk):
    recibo = _get_object_or_404_com_scope(request, ReciboCliente, pk)
    if recibo.estado == 'Cancelado':
        messages.error(request, 'Este recibo já está cancelado.')
        return redirect('financeiro:recibo_detalhe', pk=pk)

    if not _pode_escrever(request):
        messages.error(request, 'Não tem permissão para cancelar recibos.')
        return redirect('financeiro:recibo_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = recibo.estado
        recibo.estado = 'Cancelado'
        recibo.save(update_fields=['estado'])
        
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'Recibo', recibo.pk, recibo.numero_recibo, 'Cancelado',
            estado_anterior=estado_anterior or 'Ativo', estado_novo='Cancelado',
            valor=recibo.valor_recebido,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=recibo.cliente.nome,
            banca_id=recibo.banca_id, filial_id=recibo.filial_id,
        )
        messages.success(request, f'Recibo {recibo.numero_recibo} cancelado com sucesso.')
    return redirect('financeiro:recibo_detalhe', pk=pk)


@requer_escrita_financeira
@requer_sessao_ativa
@require_POST
def editar_recibo(request, pk):
    from .forms import ReciboClienteUpdateForm
    recibo = _get_object_or_404_com_scope(request, ReciboCliente, pk)
    if not recibo.editavel:
        messages.error(request, 'Este recibo não pode ser editado.')
        return redirect('financeiro:recibo_detalhe', pk=pk)

    if not _pode_escrever(request):
        messages.error(request, 'Não tem permissão para editar recibos.')
        return redirect('financeiro:recibo_detalhe', pk=pk)

    if request.method == 'POST':
        form = ReciboClienteUpdateForm(request.POST, instance=recibo)
        if form.is_valid():
            form.save()
            messages.success(request, f'Recibo {recibo.numero_recibo} atualizado com sucesso.')
            return redirect('financeiro:recibo_detalhe', pk=pk)
    else:
        form = ReciboClienteUpdateForm(instance=recibo)

    context = {
        'form': form,
        'recibo': recibo,
        'titulo': f'Editar Recibo {recibo.numero_recibo}',
        'active_menu': 'Financeiro',
        'active_sub': 'recibos',
    }
    if request.session.get('usuario'):
        context['usuario'] = request.session['usuario']
        context['papel'] = request.session['usuario'].get('papel', '')
        context['nome'] = request.session['usuario'].get('nome', '')
    return render(request, 'financeiro/recibo_form.html', context)


# ═══ Notas de Crédito ════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class NotaCreditoListView(BaseContextMixin, ListView):
    model = NotaCredito
    template_name = 'financeiro/nota_credito_lista.html'
    context_object_name = 'notas'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura_relacionada')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_nota__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_credito'
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class NotaCreditoCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
    model = NotaCredito
    form_class = NotaCreditoForm
    template_name = 'financeiro/nota_credito_form.html'
    success_url = reverse_lazy('financeiro:nota_credito_lista')
    success_message = "Nota de Crédito emitida com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def form_valid(self, form):
        usuario_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_criador_id = usuario_id
        form.instance.utilizador_criador_nome = usuario_data.get('nome', '')
        banca_id = self.request.session.get('banca_id')
        form.instance.banca_id = banca_id or getattr(form.instance.cliente, 'banca_id', None)
        form.instance.filial_id = self.request.session.get('colaborador_filial_id')
        if banca_id and form.instance.cliente and form.instance.cliente.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
        if banca_id and form.instance.factura_relacionada and getattr(form.instance.factura_relacionada, 'banca_id', None) and form.instance.factura_relacionada.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('A factura selecionada não pertence à sua banca.')
        form.instance.estado = 'Aprovada'
        form.instance.utilizador_aprovador_id = usuario_id
        form.instance.utilizador_aprovador_nome = usuario_data.get('nome', '')
        form.instance.data_aprovacao = timezone.now()
        response = super().form_valid(form)
        if self.object.cliente.email:
            _email_nota = {
                'nota_numero': self.object.numero_nota,
                'cliente_nome': self.object.cliente.nome,
                'valor': fmt_kz(self.object.valor_creditado),
                'motivo': self.object.motivo,
                'email': self.object.cliente.email,
            }
            import threading
            def _enviar_async():
                try:
                    from utils.email_utils import _enviar
                    _enviar(
                        f"Nota de Crédito {_email_nota['nota_numero']} emitida – SICDOA",
                        f"Prezado(a) {_email_nota['cliente_nome']},\n\n"
                        f"Foi emitida uma Nota de Crédito no valor de {_email_nota['valor']} Kz.\n"
                        f"Motivo: {_email_nota['motivo']}\n\n"
                        f"Atenciosamente,\nEquipa SICDOA",
                        '', _email_nota['email']
                    )
                except Exception:
                    logger.exception("Falha ao enviar email de Nota de Crédito %s", _email_nota['nota_numero'])
            threading.Thread(target=_enviar_async, daemon=True).start()
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Nova Nota de Crédito"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_credito'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.all()
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total')), cls=DjangoJSONEncoder)
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
class NotaCreditoDetailView(BaseContextMixin, DetailView):
    model = NotaCredito
    template_name = 'financeiro/nota_credito_detalhe.html'
    context_object_name = 'nota'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura_relacionada')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_credito'
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='NotaCredito', documento_id=self.object.pk
        )[:20]
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class NotaCreditoUpdateView(BaseContextMixin, SuccessMessageMixin, UpdateView):
    model = NotaCredito
    form_class = NotaCreditoForm
    template_name = 'financeiro/nota_credito_form.html'
    success_message = "Nota de Crédito actualizada com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def get_success_url(self):
        return reverse('financeiro:nota_credito_detalhe', kwargs={'pk': self.object.pk})

    def get_queryset(self):
        qs = super().get_queryset()
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs.filter(estado='Pendente')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Editar Nota de Crédito"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_credito'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.all()
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total')), cls=DjangoJSONEncoder)
        return context

    def form_valid(self, form):
        form.instance.utilizador_criador_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_criador_nome = usuario_data.get('nome', '')
        response = super().form_valid(form)
        registrar_historico(
            'NotaCredito', self.object.pk, self.object.numero_nota, 'Editada',
            estado_novo=self.object.estado, valor=self.object.valor_creditado,
            utilizador_id=self.object.utilizador_criador_id, utilizador_nome=self.object.utilizador_criador_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def aprovar_nota_credito(request, pk):
    usuario_id = request.session.get('usuario_id')
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    pode_aprovar = _tem_acesso_global(request)
    if nota.utilizador_criador_id == usuario_id:
        pode_aprovar = False
    if not pode_aprovar:
        messages.error(request, 'Não tem permissão para aprovar esta nota de crédito.')
        return redirect('financeiro:nota_credito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Aprovada'
        nota.utilizador_aprovador_id = usuario_id
        usuario_data = request.session.get('usuario', {})
        nota.utilizador_aprovador_nome = usuario_data.get('nome', '')
        nota.data_aprovacao = timezone.now()
        nota.save()
        registrar_historico(
            'NotaCredito', nota.pk, nota.numero_nota, 'Aprovada',
            estado_anterior=estado_anterior, estado_novo='Aprovada', valor=nota.valor_creditado,
            utilizador_id=nota.utilizador_aprovador_id, utilizador_nome=nota.utilizador_aprovador_nome,
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.success(request, f'Nota de Crédito {nota.numero_nota} aprovada e creditada na conta corrente do cliente.')

        # Envio automático de email ao cliente
        if nota.cliente.email:
            try:
                from utils.email_utils import _enviar
                assunto = f"Nota de Crédito {nota.numero_nota} aprovada – SICDOA"
                texto = (
                    f"Prezado(a) {nota.cliente.nome},\n\n"
                    f"A Nota de Crédito {nota.numero_nota} foi aprovada no valor de {fmt_kz(nota.valor_creditado)} Kz.\n"
                    f"Motivo: {nota.motivo}\n\n"
                    f"Atenciosamente,\nEquipa SICDOA"
                )
                _enviar(assunto, texto, '', nota.cliente.email)
            except Exception:
                logger.exception("Falha ao enviar email de aprovação de Nota de Crédito %s", nota.numero_nota)
    return redirect('financeiro:nota_credito_detalhe', pk=pk)

@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def rejeitar_nota_credito(request, pk):
    usuario_id = request.session.get('usuario_id')
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    pode_rejeitar = (
        _tem_acesso_global(request) or
        nota.utilizador_criador_id == usuario_id
    )
    if not pode_rejeitar:
        messages.error(request, 'Não tem permissão para rejeitar esta nota de crédito.')
        return redirect('financeiro:nota_credito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Rejeitada'
        nota.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'NotaCredito', nota.pk, nota.numero_nota, 'Rejeitada',
            estado_anterior=estado_anterior, estado_novo='Rejeitada', valor=nota.valor_creditado,
            utilizador_id=usuario_id, utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.warning(request, f'Nota de Crédito {nota.numero_nota} rejeitada.')
    return redirect('financeiro:nota_credito_detalhe', pk=pk)


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_nota_credito(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    if nota.estado not in ('Pendente', 'Aprovada'):
        messages.error(request, 'Apenas notas de crédito pendentes ou aprovadas podem ser canceladas.')
        return redirect('financeiro:nota_credito_detalhe', pk=pk)

    usuario_id = request.session.get('usuario_id')
    papel = request.session.get('usuario', {}).get('papel', '')
    pode_cancelar = (
        _tem_acesso_global(request) or
        nota.utilizador_criador_id == usuario_id
    )
    if not pode_cancelar:
        messages.error(request, 'Apenas o criador ou o Administrador podem cancelar esta nota de crédito.')
        return redirect('financeiro:nota_credito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Cancelada'
        nota.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'NotaCredito', nota.pk, nota.numero_nota, 'Cancelada',
            estado_anterior=estado_anterior, estado_novo='Cancelada', valor=nota.valor_creditado,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.success(request, f'Nota de Crédito {nota.numero_nota} cancelada com sucesso.')
    return redirect('financeiro:nota_credito_detalhe', pk=pk)


# ═══ Notas de Débito ═════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class NotaDebitoListView(BaseContextMixin, ListView):
    model = NotaDebito
    template_name = 'financeiro/nota_debito_lista.html'
    context_object_name = 'notas'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura_relacionada')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_nota__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_debito'
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class NotaDebitoCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
    model = NotaDebito
    form_class = NotaDebitoForm
    template_name = 'financeiro/nota_debito_form.html'
    success_url = reverse_lazy('financeiro:nota_debito_lista')
    success_message = "Nota de Débito emitida com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def form_valid(self, form):
        usuario_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_criador_id = usuario_id
        form.instance.utilizador_criador_nome = usuario_data.get('nome', '')
        banca_id = self.request.session.get('banca_id')
        form.instance.banca_id = banca_id or getattr(form.instance.cliente, 'banca_id', None)
        form.instance.filial_id = self.request.session.get('colaborador_filial_id')
        if banca_id and form.instance.cliente and form.instance.cliente.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
        if banca_id and form.instance.factura_relacionada and getattr(form.instance.factura_relacionada, 'banca_id', None) and form.instance.factura_relacionada.banca_id != banca_id:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied('A factura selecionada não pertence à sua banca.')
        form.instance.estado = 'Aprovada'
        form.instance.utilizador_aprovador_id = usuario_id
        form.instance.utilizador_aprovador_nome = usuario_data.get('nome', '')
        form.instance.data_aprovacao = timezone.now()
        response = super().form_valid(form)
        if self.object.cliente.email:
            _email_nd = {
                'nota_numero': self.object.numero_nota,
                'cliente_nome': self.object.cliente.nome,
                'valor': fmt_kz(self.object.valor),
                'motivo': self.object.motivo,
                'email': self.object.cliente.email,
            }
            import threading
            def _enviar_async():
                try:
                    from utils.email_utils import _enviar
                    _enviar(
                        f"Nota de Débito {_email_nd['nota_numero']} emitida – SICDOA",
                        f"Prezado(a) {_email_nd['cliente_nome']},\n\n"
                        f"Foi emitida uma Nota de Débito no valor de {_email_nd['valor']} Kz.\n"
                        f"Motivo: {_email_nd['motivo']}\n\n"
                        f"Atenciosamente,\nEquipa SICDOA",
                        '', _email_nd['email']
                    )
                except Exception:
                    logger.exception("Falha ao enviar email de Nota de Débito %s", _email_nd['nota_numero'])
            threading.Thread(target=_enviar_async, daemon=True).start()
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Nova Nota de Débito"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_debito'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.all()
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total')), cls=DjangoJSONEncoder)
        return context

@method_decorator(requer_sessao_ativa, name='dispatch')
class NotaDebitoDetailView(BaseContextMixin, DetailView):
    model = NotaDebito
    template_name = 'financeiro/nota_debito_detalhe.html'
    context_object_name = 'nota'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura_relacionada')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_debito'
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='NotaDebito', documento_id=self.object.pk
        )[:20]
        return context


@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class NotaDebitoUpdateView(BaseContextMixin, SuccessMessageMixin, UpdateView):
    model = NotaDebito
    form_class = NotaDebitoForm
    template_name = 'financeiro/nota_debito_form.html'
    success_message = "Nota de Débito actualizada com sucesso!"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def get_success_url(self):
        return reverse('financeiro:nota_debito_detalhe', kwargs={'pk': self.object.pk})

    def get_queryset(self):
        qs = super().get_queryset()
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs.filter(estado='Pendente')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Editar Nota de Débito"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'notas_debito'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.all()
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total')), cls=DjangoJSONEncoder)
        return context

    def form_valid(self, form):
        form.instance.utilizador_criador_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_criador_nome = usuario_data.get('nome', '')
        response = super().form_valid(form)
        registrar_historico(
            'NotaDebito', self.object.pk, self.object.numero_nota, 'Editada',
            estado_novo=self.object.estado, valor=self.object.valor,
            utilizador_id=self.object.utilizador_criador_id, utilizador_nome=self.object.utilizador_criador_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def aprovar_nota_debito(request, pk):
    usuario_id = request.session.get('usuario_id')
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    pode_aprovar = _tem_acesso_global(request)
    if nota.utilizador_criador_id == usuario_id:
        pode_aprovar = False
    if not pode_aprovar:
        messages.error(request, 'Não tem permissão para aprovar esta nota de débito.')
        return redirect('financeiro:nota_debito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Aprovada'
        nota.utilizador_aprovador_id = usuario_id
        usuario_data = request.session.get('usuario', {})
        nota.utilizador_aprovador_nome = usuario_data.get('nome', '')
        nota.data_aprovacao = timezone.now()
        nota.save()
        registrar_historico(
            'NotaDebito', nota.pk, nota.numero_nota, 'Aprovada',
            estado_anterior=estado_anterior, estado_novo='Aprovada', valor=nota.valor,
            utilizador_id=nota.utilizador_aprovador_id, utilizador_nome=nota.utilizador_aprovador_nome,
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.success(request, f'Nota de Débito {nota.numero_nota} aprovada e debitada na conta corrente do cliente.')

        # Envio automático de email ao cliente
        if nota.cliente.email:
            try:
                from utils.email_utils import _enviar
                assunto = f"Nota de Débito {nota.numero_nota} aprovada – SICDOA"
                texto = (
                    f"Prezado(a) {nota.cliente.nome},\n\n"
                    f"A Nota de Débito {nota.numero_nota} foi aprovada no valor de {fmt_kz(nota.valor)} Kz.\n"
                    f"Motivo: {nota.motivo}\n\n"
                    f"Atenciosamente,\nEquipa SICDOA"
                )
                _enviar(assunto, texto, '', nota.cliente.email)
            except Exception:
                logger.exception("Falha ao enviar email de aprovação de Nota de Débito %s", nota.numero_nota)
    return redirect('financeiro:nota_debito_detalhe', pk=pk)


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def rejeitar_nota_debito(request, pk):
    usuario_id = request.session.get('usuario_id')
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    pode_rejeitar = (
        _tem_acesso_global(request) or
        nota.utilizador_criador_id == usuario_id
    )
    if not pode_rejeitar:
        messages.error(request, 'Não tem permissão para rejeitar esta nota de débito.')
        return redirect('financeiro:nota_debito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Rejeitada'
        nota.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'NotaDebito', nota.pk, nota.numero_nota, 'Rejeitada',
            estado_anterior=estado_anterior, estado_novo='Rejeitada', valor=nota.valor,
            utilizador_id=usuario_id, utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.warning(request, f'Nota de Débito {nota.numero_nota} rejeitada.')
    return redirect('financeiro:nota_debito_detalhe', pk=pk)


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_nota_debito(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    if nota.estado not in ('Pendente', 'Aprovada'):
        messages.error(request, 'Apenas notas de débito pendentes ou aprovadas podem ser canceladas.')
        return redirect('financeiro:nota_debito_detalhe', pk=pk)

    usuario_id = request.session.get('usuario_id')
    papel = request.session.get('usuario', {}).get('papel', '')
    pode_cancelar = (
        _tem_acesso_global(request) or
        nota.utilizador_criador_id == usuario_id
    )
    if not pode_cancelar:
        messages.error(request, 'Apenas o criador ou o Administrador podem cancelar esta nota de débito.')
        return redirect('financeiro:nota_debito_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = nota.estado
        nota.estado = 'Cancelada'
        nota.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'NotaDebito', nota.pk, nota.numero_nota, 'Cancelada',
            estado_anterior=estado_anterior, estado_novo='Cancelada', valor=nota.valor,
            utilizador_id=usuario_id, utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=nota.cliente.nome,
            banca_id=nota.banca_id, filial_id=nota.filial_id,
        )
        messages.success(request, f'Nota de Débito {nota.numero_nota} cancelada com sucesso.')
    return redirect('financeiro:nota_debito_detalhe', pk=pk)


@requer_sessao_ativa
@requer_escrita_financeira
def eliminar_nota_debito(request, pk):
    if request.method != 'POST':
        return redirect('financeiro:nota_debito_lista')
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    if nota.estado not in ('Pendente', 'Aprovada'):
        messages.error(request, 'Apenas notas de débito pendentes ou aprovadas podem ser eliminadas.')
        return redirect('financeiro:nota_debito_lista')
    numero = nota.numero_nota
    with transaction.atomic():
        if nota.estado == 'Aprovada' and nota.factura_relacionada_id:
            valor_nd = nota.valor or Decimal('0')
            FacturaCliente.objects.filter(pk=nota.factura_relacionada_id).update(
                ajuste_nota_debito=db_models.F('ajuste_nota_debito') - valor_nd,
                valor_total=db_models.F('valor_total') - valor_nd,
            )
            cliente = Cliente.objects.select_for_update().get(pk=nota.cliente.pk)
            cliente.saldo_conta_corrente += valor_nd
            cliente.save(update_fields=['saldo_conta_corrente'])
    nota.delete()
    messages.success(request, f'Nota de Débito {numero} eliminada com sucesso.')
    return redirect('financeiro:nota_debito_lista')


@requer_sessao_ativa
@requer_escrita_financeira
def eliminar_nota_credito(request, pk):
    if request.method != 'POST':
        return redirect('financeiro:nota_credito_lista')
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    if nota.estado not in ('Pendente', 'Aprovada'):
        messages.error(request, 'Apenas notas de crédito pendentes ou aprovadas podem ser eliminadas.')
        return redirect('financeiro:nota_credito_lista')
    numero = nota.numero_nota
    with transaction.atomic():
        if nota.estado == 'Aprovada' and nota.factura_relacionada_id:
            valor_nc = nota.valor_creditado or Decimal('0')
            FacturaCliente.objects.filter(pk=nota.factura_relacionada_id).update(
                ajuste_nota_credito=db_models.F('ajuste_nota_credito') - valor_nc,
                valor_total=db_models.F('valor_total') + valor_nc,
            )
            cliente = Cliente.objects.select_for_update().get(pk=nota.cliente.pk)
            cliente.saldo_conta_corrente -= valor_nc
            cliente.save(update_fields=['saldo_conta_corrente'])
    nota.delete()
    messages.success(request, f'Nota de Crédito {numero} eliminada com sucesso.')
    return redirect('financeiro:nota_credito_lista')


# ═══ Facturas-Recibo ═════════════════════════════════════════════════════════

@method_decorator(requer_sessao_ativa, name='dispatch')
class FacturaReciboListView(BaseContextMixin, ListView):
    model = FacturaRecibo
    template_name = 'financeiro/factura_recibo_lista.html'
    context_object_name = 'facturas_recibo'
    paginate_by = 10

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        busca = self.request.GET.get('busca')
        if busca:
            qs = qs.filter(numero_factura_recibo__icontains=busca) | qs.filter(cliente__nome__icontains=busca)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['busca'] = self.request.GET.get('busca', '')
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_recibo'
        return context

# ELIMINADO: Criacão standalone substituída pela criacão a partir da Requisição de Fundo
# @method_decorator(requer_sessao_ativa, name='dispatch')
# @method_decorator(requer_escrita_financeira, name='dispatch')
# class FacturaReciboCreateView(BaseContextMixin, SuccessMessageMixin, CreateView):
#     model = FacturaRecibo
#     form_class = FacturaReciboForm
#     template_name = 'financeiro/factura_recibo_form.html'
#     success_url = reverse_lazy('financeiro:factura_recibo_lista')
#     success_message = "Factura-Recibo emitida com sucesso!"
# 
#     def form_valid(self, form):
#         form.instance.utilizador_responsavel_id = self.request.session.get('usuario_id')
#         usuario_data = self.request.session.get('usuario', {})
#         form.instance.utilizador_responsavel_nome = usuario_data.get('nome', '')
#         form.instance.banca_id = self.request.session.get('banca_id') or getattr(form.instance.cliente, 'banca_id', None)
#         form.instance.filial_id = self.request.session.get('colaborador_filial_id')
#         response = super().form_valid(form)
#         registrar_historico(
#             'FacturaRecibo', self.object.pk, self.object.numero_factura_recibo, 'Criada',
#             estado_novo='Paga', valor=self.object.valor,
#             utilizador_id=self.object.utilizador_responsavel_id, utilizador_nome=self.object.utilizador_responsavel_nome,
#             cliente_nome=self.object.cliente.nome,
#             banca_id=self.object.banca_id, filial_id=self.object.filial_id,
#         )
#         return response
# 
#     def get_context_data(self, **kwargs):
#         context = super().get_context_data(**kwargs)
#         context['titulo'] = "Nova Factura-Recibo"
#         context['active_menu'] = 'Financeiro'
#         context['active_sub'] = 'facturas_recibo'
#         clientes_qs = Cliente.objects.filter(ativo=True)
#         filtro_cliente = self._get_user_filter_direct()
#         if filtro_cliente:
#             clientes_qs = clientes_qs.filter(**filtro_cliente)
#         context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
#         facturas_qs = FacturaCliente.objects.filter(estado__in=['Pendente', 'Parcialmente Paga'])
#         filtro_factura = self._get_user_cliente_filter()
#         if filtro_factura:
#             facturas_qs = facturas_qs.filter(**filtro_factura)
#         context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total', 'valor_pago')), cls=DjangoJSONEncoder)
#         return context

@method_decorator(requer_sessao_ativa, name='dispatch')
@method_decorator(requer_escrita_financeira, name='dispatch')
class FacturaReciboUpdateView(BaseContextMixin, SuccessMessageMixin, UpdateView):
    model = FacturaRecibo
    form_class = FacturaReciboForm
    template_name = 'financeiro/factura_recibo_form.html'
    success_message = "Factura-Recibo actualizada com sucesso!"

    def get_success_url(self):
        return reverse('financeiro:factura_recibo_detalhe', kwargs={'pk': self.object.pk})

    def get_queryset(self):
        qs = super().get_queryset()
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs.exclude(estado='Cancelada')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            kwargs['banca_id'] = banca_id
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['titulo'] = "Editar Factura-Recibo"
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_recibo'
        clientes_qs = Cliente.objects.filter(ativo=True)
        filtro_cliente = self._get_user_filter_direct()
        if filtro_cliente:
            clientes_qs = clientes_qs.filter(**filtro_cliente)
        context['clientes_json'] = json.dumps(list(clientes_qs.values('id', 'nif', 'nome')))
        facturas_qs = FacturaCliente.objects.filter(estado__in=['Pendente', 'Parcialmente Paga'])
        filtro_factura = self._get_user_cliente_filter()
        if filtro_factura:
            facturas_qs = facturas_qs.filter(**filtro_factura)
        context['facturas_json'] = json.dumps(list(facturas_qs.values('id', 'cliente_id', 'numero_factura', 'valor_total', 'valor_pago')), cls=DjangoJSONEncoder)
        return context

    def form_valid(self, form):
        banca_id = self.request.session.get('banca_id')
        if banca_id:
            if form.instance.cliente and form.instance.cliente.banca_id != banca_id:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied('O cliente seleccionado não pertence à sua banca.')
            if form.instance.factura and getattr(form.instance.factura, 'banca_id', None) and form.instance.factura.banca_id != banca_id:
                from django.core.exceptions import PermissionDenied
                raise PermissionDenied('A factura selecionada não pertence à sua banca.')
        form.instance.utilizador_responsavel_id = self.request.session.get('usuario_id')
        usuario_data = self.request.session.get('usuario', {})
        form.instance.utilizador_responsavel_nome = usuario_data.get('nome', '')
        response = super().form_valid(form)
        registrar_historico(
            'FacturaRecibo', self.object.pk, self.object.numero_factura_recibo, 'Editada',
            estado_novo=self.object.estado, valor=self.object.valor,
            utilizador_id=self.object.utilizador_responsavel_id, utilizador_nome=self.object.utilizador_responsavel_nome,
            cliente_nome=self.object.cliente.nome,
            banca_id=self.object.banca_id, filial_id=self.object.filial_id,
        )
        return response


@method_decorator(requer_sessao_ativa, name='dispatch')
class FacturaReciboDetailView(BaseContextMixin, DetailView):
    model = FacturaRecibo
    template_name = 'financeiro/factura_recibo_detalhe.html'
    context_object_name = 'factura_recibo'

    def get_queryset(self):
        qs = super().get_queryset().select_related('cliente', 'factura')
        filtro = self._get_user_cliente_filter()
        if filtro:
            qs = qs.filter(**filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_menu'] = 'Financeiro'
        context['active_sub'] = 'facturas_recibo'
        context['historico'] = HistoricoFinanceiro.objects.filter(
            tipo_documento='FacturaRecibo', documento_id=self.object.pk
        )[:20]
        return context

@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def cancelar_factura_recibo(request, pk):
    fr = _get_object_or_404_com_scope(request, FacturaRecibo, pk)
    if fr.estado != 'Paga':
        messages.error(request, 'Apenas facturas-recibo com estado "Paga" podem ser canceladas.')
        return redirect('financeiro:factura_recibo_detalhe', pk=pk)

    if request.method == 'POST':
        estado_anterior = fr.estado
        fr.estado = 'Cancelada'
        fr.save()
        usuario_data = request.session.get('usuario', {})
        registrar_historico(
            'FacturaRecibo', fr.pk, fr.numero_factura_recibo, 'Cancelada',
            estado_anterior=estado_anterior, estado_novo='Cancelada', valor=fr.valor,
            utilizador_id=request.session.get('usuario_id'), utilizador_nome=usuario_data.get('nome', ''),
            cliente_nome=fr.cliente.nome,
            banca_id=fr.banca_id, filial_id=fr.filial_id,
        )
        messages.success(request, f'Factura-Recibo {fr.numero_factura_recibo} cancelada com sucesso.')
    return redirect('financeiro:factura_recibo_detalhe', pk=pk)


# ═══ Geração de PDFs ═════════════════════════════════════════════════════════

def _gerar_qr_code_flowable(dados_texto, size=1.8*cm):
    import qrcode as _qr
    from reportlab.platypus import Image as RLImage
    _qr_buf = io.BytesIO()
    _qr_obj = _qr.QRCode(version=1, box_size=10, border=2)
    _qr_obj.add_data(dados_texto)
    _qr_obj.make(fit=True)
    _qr_obj.make_image(fill_color='black', back_color='white').save(_qr_buf, format='PNG')
    _qr_buf.seek(0)
    return RLImage(_qr_buf, width=size, height=size)

def _construir_pdf_base(buffer, titulo, subtitulo, info_geral, dados_kv, tabela_colunas, tabela_linhas, total_geral, qr_flowable=None):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from reportlab.platypus.flowables import HRFlowable

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=1.2*cm, rightMargin=1.2*cm,
        topMargin=0.8*cm, bottomMargin=1.0*cm,
        title=titulo,
    )
    W = A4[0] - 2.4*cm

    cor_cdoa = colors.HexColor('#1a3a5c')
    cor_cdoa_gold = colors.HexColor('#c9a84c')
    cor_primaria = colors.HexColor('#137fec')
    cor_cabecalho = colors.HexColor('#0f172a')
    cor_borda = colors.HexColor('#e2e8f0')
    cor_label_bg = colors.HexColor('#f1f5f9')
    cor_linha_par = colors.HexColor('#f8fafc')

    s_titulo = ParagraphStyle('titulo', fontSize=18, fontName='Helvetica-Bold', textColor=cor_cabecalho, spaceAfter=2)
    s_subtitulo = ParagraphStyle('subtitulo', fontSize=9, fontName='Helvetica', textColor=colors.HexColor('#64748b'))
    s_normal = ParagraphStyle('normal', fontSize=9, fontName='Helvetica', textColor=cor_cabecalho, leading=12)
    s_bold = ParagraphStyle('bold', fontSize=9, fontName='Helvetica-Bold', textColor=cor_cabecalho, leading=12)
    s_small = ParagraphStyle('small', fontSize=8, fontName='Helvetica', textColor=colors.HexColor('#64748b'), leading=10)
    s_assinatura = ParagraphStyle('assinatura', fontSize=8, fontName='Helvetica', textColor=colors.HexColor('#475569'), leading=11)

    story = []

    # Cabeçalho CDOA + QR Code
    if qr_flowable:
        cdoa_header = Table([
            [
                Paragraph('<font color="white"><b>REPÚBLICA DE ANGOLA</b><br/><font size="8">CÂMARA DOS DESPACHANTES OFICIAIS ADUANEIROS (CDOA)</font></font>',
                           ParagraphStyle('cdoa_top', fontSize=11, fontName='Helvetica-Bold', alignment=0, leading=14)),
                qr_flowable
            ]
        ], colWidths=[W - 2.0*cm, 2.0*cm])
    else:
        cdoa_header = Table([
            [
                Paragraph('<font color="white"><b>REPÚBLICA DE ANGOLA</b><br/><font size="8">CÂMARA DOS DESPACHANTES OFICIAIS ADUANEIROS (CDOA)</font></font>',
                           ParagraphStyle('cdoa_top', fontSize=11, fontName='Helvetica-Bold', alignment=0, leading=14)),
                Paragraph(f'<font color="{cor_cdoa_gold}"><b>{info_geral}</b></font>',
                           ParagraphStyle('cdoa_right', fontSize=10, fontName='Helvetica-Bold', alignment=2))
            ]
        ], colWidths=[W - 5.5*cm, 5.5*cm])
    cdoa_header.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), cor_cdoa),
        ('LEFTPADDING', (0, 0), (-1, -1), 12),
        ('RIGHTPADDING', (0, 0), (-1, -1), 12),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
    ]))
    story.append(cdoa_header)
    story.append(Spacer(1, 0.3*cm))

    # Título do documento
    story.append(Paragraph(titulo.upper(), ParagraphStyle('doc_titulo', fontSize=16, fontName='Helvetica-Bold', textColor=cor_cdoa, spaceAfter=2)))
    story.append(Paragraph(subtitulo, s_subtitulo))
    story.append(HRFlowable(width=W, thickness=1.5, color=cor_cdoa_gold, spaceAfter=6))

    # Tabela KV
    rows = []
    for k, v in dados_kv:
        rows.append([Paragraph(str(k), s_small), Paragraph(str(v) if v else 'N/D', s_normal)])
    t_kv = Table(rows, colWidths=[5.0*cm, W - 5.0*cm])
    t_kv.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), cor_label_bg),
        ('GRID', (0, 0), (-1, -1), 0.4, cor_borda),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('ROWBACKGROUNDS', (1, 0), (1, -1), [colors.white, cor_linha_par]),
    ]))
    story.append(t_kv)
    story.append(Spacer(1, 0.3*cm))

    # Tabela de Detalhes
    if tabela_colunas and tabela_linhas:
        story.append(Paragraph("<b>DETALHE DOS CUSTOS / VALORES</b>", ParagraphStyle('det', fontSize=9, fontName='Helvetica-Bold', textColor=cor_cabecalho, spaceAfter=4)))
        t_data = [tabela_colunas]
        for row in tabela_linhas:
            t_data.append([Paragraph(str(cell), s_normal) for cell in row])
        
        t_det = Table(t_data, colWidths=[W - 3.5*cm, 3.5*cm])
        t_det.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), cor_cabecalho),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('GRID', (0, 0), (-1, -1), 0.4, cor_borda),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, cor_linha_par]),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
        ]))
        story.append(t_det)
        story.append(Spacer(1, 0.25*cm))

    # Total Geral
    t_tot = Table([[
        Paragraph('<b>TOTAL</b>', ParagraphStyle('tp', fontSize=10, fontName='Helvetica-Bold', textColor=cor_cabecalho)),
        Paragraph(f'<b>{fmt_kz(total_geral)} KZ</b>', ParagraphStyle('tv', fontSize=10, fontName='Helvetica-Bold', textColor=cor_cabecalho, alignment=2)),
    ]], colWidths=[W - 3.5*cm, 3.5*cm])
    t_tot.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), cor_label_bg),
        ('LINEABOVE', (0, 0), (-1, 0), 1.5, cor_cabecalho),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(t_tot)

    # Assinatura
    story.append(Spacer(1, 0.8*cm))
    _ass_img = _carregar_assinatura(banca.usuario_id if banca else None)
    if _ass_img:
        story.append(_ass_img)
        story.append(Spacer(1, 0.1*cm))
        story.append(Paragraph('Assinatura do Despachante', ParagraphStyle('ass', fontSize=8, fontName='Helvetica', alignment=1)))
    else:
        story.append(HRFlowable(width=6*cm, thickness=0.5, color=colors.HexColor('#94a3b8'), hAlign='CENTER'))
        story.append(Paragraph('Assinatura do Despachante', ParagraphStyle('ass', fontSize=8, fontName='Helvetica', alignment=1)))

    doc.build(story)


def _construir_pdf_documento(
    buffer, titulo, subtitulo, banca, cliente,
    numero_doc, data_emissao, data_validade=None,
    dados_doc_header=None, dados_doc_valores=None,
    tabela_colunas=None, tabela_linhas=None,
    sumario_linhas=None, total_geral=0,
    nota_texto=None, qr_flowable=None,
):
    """Constrói PDF no mesmo padrão visual da Requisição de Fundos:
    Logo+QR, Empresa/Cliente lado a lado, título, dados do documento,
    tabela de itens, sumário, assinatura e rodapé."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
    from datetime import datetime
    from users.models import Usuario

    PAGE_W, PAGE_H = A4
    MARGIN = 0.7 * cm
    W = PAGE_W - 2 * MARGIN

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=0.5 * cm, bottomMargin=1.0 * cm,
        title=titulo,
    )

    COR_PRIMARIO = colors.HexColor('#0f172a')
    COR_SECUNDARIO = colors.white
    COR_CINZA = colors.HexColor('#64748b')
    COR_CINZA_CLARO = colors.HexColor('#f1f5f9')
    COR_BORDA = colors.HexColor('#cbd5e1')
    COR_BRANCO = colors.white
    COR_HEADER = colors.white

    def st(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=9, textColor=COR_PRIMARIO, leading=11)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    agora = datetime.now()

    nif_txt = banca.nif if banca else 'N/D'
    nome_txt = _safe(banca.nome) if banca else 'Despachante Oficial'
    cdoa = _safe(banca.licenca_cdoa) if banca else '—'
    endereco = _safe(banca.endereco) if banca else '—'
    telefone = _safe(banca.telefone) if banca else '—'
    email_b = _safe(banca.email) if banca else '—'

    # Despachante responsável
    responsavel_nome = 'DESPACHANTE OFICIAL'
    responsavel_nif = '—'
    responsavel_cedula = '—'
    responsavel_telefone = '—'
    responsavel_email = '—'
    if banca:
        try:
            usuario_banca = Usuario.objects.get(id=banca.usuario_id)
            responsavel_nome = _safe((usuario_banca.nome or 'DESPACHANTE OFICIAL')).upper()
            responsavel_nif = _safe(usuario_banca.nif) or '—'
            responsavel_cedula = _safe(usuario_banca.cedula) or '—'
            responsavel_telefone = _safe(usuario_banca.telefone) or '—'
            responsavel_email = _safe(usuario_banca.email) or '—'
        except Exception:
            pass

    story = []

    # LOGO + QR CODE
    logo_path = None
    if banca and hasattr(banca, 'logo') and banca.logo:
        try:
            logo_path = banca.logo.path
        except Exception:
            pass

    col_logo = Paragraph('', st('empty', fontSize=1))
    if logo_path:
        try:
            col_logo = RLImage(logo_path, width=2.4 * cm, height=1.7 * cm)
        except Exception:
            pass

    qr_cell = qr_flowable if qr_flowable else Paragraph('', st('empty', fontSize=1))
    top_line = Table([[col_logo, qr_cell]], colWidths=[W - 1.9 * cm, 1.9 * cm])
    top_line.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.append(top_line)
    story.append(Spacer(1, 0.15 * cm))

    # EMPRESA (esq) + CLIENTE (dir)
    cli_nome = _safe(cliente.nome) if cliente else '—'
    cli_nif = _safe(cliente.nif) if cliente else '—'
    cli_end = _safe(getattr(cliente, 'localizacao', '')) or '—'
    empresa_info = (
        f'<font size="9"><b>{nome_txt}</b></font><br/>'
        f'<font size="7.5" color="#334155">Residência: {endereco}</font><br/>'
        f'<font size="7.5" color="#334155">Tel: {telefone}</font><br/>'
        f'<font size="7.5" color="#334155">Email: {email_b}</font><br/>'
        f'<font size="7.5" color="#334155">NIF: {nif_txt} &nbsp;|&nbsp; Licença CDOA: {cdoa}</font>'
    )
    cliente_info = (
        f'<font size="7.5">Exmo.(s) Sr(s)</font><br/>'
        f'<font size="9"><b>{cli_nome}</b></font><br/>'
        f'<font size="7.5" color="#334155">{cli_end}</font><br/>'
        f'<font size="7.5" color="#334155">NIF: {cli_nif}</font>'
    )
    header_body = Table([[
        Paragraph(empresa_info, st('empresa_info', fontSize=7.5, leading=10)),
        Paragraph(cliente_info, st('cliente_info', fontSize=7.5, leading=10)),
    ]], colWidths=[W * 0.55, W * 0.45])
    header_body.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(header_body)
    story.append(Spacer(1, 0.35 * cm))

    # TÍTULO
    story.append(Paragraph('<font size="7.5">Original</font>', st('original', fontSize=7.5)))
    story.append(Paragraph(
        f'<font size="12"><b>{titulo}</b></font>',
        st('titulo', fontSize=12)
    ))
    if subtitulo:
        story.append(Paragraph(f'<font size="8" color="#64748b">{subtitulo}</font>', st('subtitulo', fontSize=8)))
    story.append(Spacer(1, 0.2 * cm))

    # DADOS DO DOCUMENTO (linha)
    if dados_doc_header and dados_doc_valores:
        ncols = len(dados_doc_header)
        t_dados = Table([dados_doc_header, dados_doc_valores], colWidths=[W / ncols] * ncols)
        t_dados.setStyle(TableStyle([
            ('LINEABOVE', (0, 0), (-1, 0), 0.5, COR_CINZA),
            ('LINEBELOW', (0, 0), (-1, 0), 0.5, COR_CINZA),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(t_dados)
        story.append(Spacer(1, 0.3 * cm))

    # TABELA DE ITENS
    if tabela_colunas and tabela_linhas:
        itens_header = [
            Paragraph(f'<b>{c}</b>', st('ih', fontSize=7.5, textColor=COR_PRIMARIO))
            for c in tabela_colunas
        ]
        itens_rows = [itens_header]
        for row in tabela_linhas:
            itens_rows.append([Paragraph(str(cell), st('ic', fontSize=7)) for cell in row])

        ncols = len(tabela_colunas)
        col_w = W / ncols
        t_itens = Table(itens_rows, colWidths=[col_w] * ncols)
        t_itens.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
            ('LINEBELOW', (0, 0), (-1, 0), 0.5, COR_BORDA),
            ('LINEBELOW', (0, 1), (-1, -1), 0.3, colors.HexColor('#e2e2e2')),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ('LEFTPADDING', (0, 0), (-1, -1), 4),
            ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ]))
        story.append(t_itens)
        story.append(Spacer(1, 0.2 * cm))

    # SUMÁRIO (direita)
    if sumario_linhas is not None:
        sumario_rows = [
            [Paragraph('<b>Sumário</b>', st('sum_h', fontSize=8, fontName='Helvetica-Bold', textColor=COR_PRIMARIO))],
            [Spacer(1, 0.15 * cm)],
        ]
        for label, val in sumario_linhas:
            sumario_rows.append([
                Paragraph(f'<font size="7">{label}: <b>{val}</b></font>',
                          st('sum_l', fontSize=7, leading=10))
            ])
        sumario_rows.append([Spacer(1, 0.15 * cm)])
        sumario_rows.append([
            Paragraph(f'<font size="10" color="#0f172a"><b>Total: {fmt_kz(total_geral)} KZ</b></font>',
                      st('sum_total', fontSize=10, leading=12))
        ])
        valor_ext = valor_por_extenso(total_geral)
        sumario_rows.append([Spacer(1, 0.1 * cm)])
        sumario_rows.append([
            Paragraph(f'<font size="6.5" color="#64748b"><i>{valor_ext}</i></font>',
                      st('sum_ext', fontSize=6.5, leading=8))
        ])
        t_sumario = Table(sumario_rows, colWidths=[W * 0.35], hAlign='LEFT')
        t_sumario.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, 0), COR_HEADER),
            ('TOPPADDING', (0, 0), (0, 0), 5),
            ('BOTTOMPADDING', (0, 0), (0, 0), 5),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
            ('TOPPADDING', (0, 1), (-1, -1), 1),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 1),
        ]))
        story.append(t_sumario)
        story.append(Spacer(1, 0.2 * cm))

    # NOTA
    if nota_texto:
        nota_box = Table([[
            Paragraph('<b>Nota</b>', st('nota_h', fontSize=7.5, textColor=COR_PRIMARIO)),
        ]], colWidths=[W])
        nota_box.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), COR_SECUNDARIO),
            ('TOPPADDING', (0, 0), (-1, 0), 4),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 4),
            ('LEFTPADDING', (0, 0), (-1, 0), 6),
        ]))
        story.append(nota_box)
        story.append(Paragraph(nota_texto, st('nota_txt', fontSize=7, textColor=COR_SECUNDARIO)))
        story.append(Spacer(1, 0.15 * cm))

    # DESPACHANTE RESPONSÁVEL
    story.append(HRFlowable(width=W, thickness=0.5, color=COR_BORDA))
    story.append(Spacer(1, 0.15 * cm))
    desp_box = Table([[
        Paragraph('<b>Despachante Responsável</b>', st('desp_h', fontSize=7.5, textColor=COR_PRIMARIO)),
    ]], colWidths=[W])
    desp_box.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
        ('TOPPADDING', (0, 0), (-1, 0), 4),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 4),
        ('LEFTPADDING', (0, 0), (-1, 0), 6),
    ]))
    story.append(desp_box)
    story.append(Spacer(1, 0.1 * cm))
    story.append(Paragraph(
        f'{responsavel_nome} &nbsp;|&nbsp; NIF: {responsavel_nif} &nbsp;|&nbsp; '
        f'Cédula CDOA: {responsavel_cedula}',
        st('desp_l1', fontSize=7.5, textColor=COR_PRIMARIO)
    ))
    story.append(Paragraph(
        f'Tel: {responsavel_telefone} &nbsp;|&nbsp; Email: {responsavel_email}',
        st('desp_l2', fontSize=7, textColor=COR_CINZA)
    ))
    story.append(Spacer(1, 0.15 * cm))

    # ASSINATURA DO DESPACHANTE
    _ass_img_construir = _carregar_assinatura(banca.usuario_id if banca else None)
    if _ass_img_construir:
        story.append(HRFlowable(width=W, thickness=0.5, color=COR_BORDA))
        story.append(Spacer(1, 0.1 * cm))
        _ass_tbl = Table([[_ass_img_construir, ''],
                          [Paragraph('<font size="7"><b>Assinatura do Despachante</b></font>',
                                     st('ass_desp_label', fontSize=7, alignment=TA_CENTER)),
                           Paragraph(f'<font size="7"><b>{responsavel_nome}</b></font>',
                                     st('ass_desp_nome', fontSize=7, alignment=TA_CENTER))]],
                         colWidths=[W/2, W/2])
        _ass_tbl.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ]))
        story.append(_ass_tbl)
        story.append(Spacer(1, 0.15 * cm))

    # ASSINATURA DO CLIENTE
    story.append(HRFlowable(width=W, thickness=0.5, color=COR_BORDA))
    story.append(Spacer(1, 0.1 * cm))
    ass_data = [
        [Paragraph('<b>Recebido por:</b>', st('ass_lab', fontSize=8)),
         Paragraph('', st('ass_spc', fontSize=8))],
        [Spacer(1, 0.2 * cm), Spacer(1, 0.2 * cm)],
        [HRFlowable(width=5.5 * cm, thickness=0.8, color=COR_CINZA),
         HRFlowable(width=5.5 * cm, thickness=0.8, color=COR_CINZA)],
        [Paragraph('<font size="7.5"><b>Data:</b> _____/_____/______</font>', st('ass_data', fontSize=7.5)),
         Paragraph('<font size="7.5"><b>O Cliente</b></font>', st('ass_cli', fontSize=7.5, alignment=TA_CENTER))],
        [Paragraph('', st('ass_spc', fontSize=3)),
         Paragraph(f'<font size="7"><b>{cli_nome}</b></font>',
                   st('ass_nome', fontSize=7, fontName='Helvetica-Bold', alignment=TA_CENTER))],
    ]
    assinatura = Table(ass_data, colWidths=[W / 2, W / 2])
    assinatura.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('ALIGN', (0, 0), (0, -1), 'LEFT'),
        ('ALIGN', (1, 0), (1, -1), 'CENTER'),
        ('TOPPADDING', (0, 0), (-1, -1), 1),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(assinatura)
    story.append(Spacer(1, 0.15 * cm))

    # RODAPÉ
    story.append(HRFlowable(width=W, thickness=0.5, color=colors.HexColor('#e2e2e2')))
    story.append(Spacer(1, 0.1 * cm))
    story.append(Paragraph(
        f'<font size="6" color="#94a3b8"><b>{nome_txt} - HASH</b> &nbsp;|&nbsp; '
        f'Processado por programa válido nº35/AGT/2019<br/>'
        f'Pág. 1 / 1 &nbsp;&nbsp; {agora.strftime("%H:%M:%S")} &nbsp;&nbsp; {agora.strftime("%d/%m/%Y")}</font>',
        st('footer', fontSize=6)
    ))

    doc.build(story)


@safe_pdf
@requer_sessao_ativa
def factura_pdf(request, pk):
    """Gera PDF da Factura Final no layout oficial angolano (fiel ao modelo FACTURA FT)."""
    factura = _get_object_or_404_com_scope(request, FacturaCliente, pk)
    buffer = io.BytesIO()

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, Image as RLImage
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT
    from datetime import datetime
    from users.models import Usuario

    PAGE_W, PAGE_H = A4
    MARGIN = 0.8 * cm
    W = PAGE_W - 2 * MARGIN

    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=0.4 * cm, bottomMargin=1.0 * cm,
        title=f"Factura {factura.numero_factura}",
    )

    # ── Cores ─────────────────────────────────────────────────────────────────
    COR_PRETO    = colors.HexColor('#0f172a')
    COR_CINZA    = colors.HexColor('#64748b')
    COR_CLARO    = colors.HexColor('#f1f5f9')
    COR_BORDA    = colors.HexColor('#cbd5e1')
    COR_HEADER   = colors.white
    COR_PRIMARIO = colors.HexColor('#0f172a')
    COR_VERMELHO = colors.white
    COR_BRANCO   = colors.white
    COR_VERDE    = colors.HexColor('#059669')
    COR_CINZA_CLARO = colors.HexColor('#f1f5f9')

    # ── Estilos ────────────────────────────────────────────────────────────────
    def st(name, **kw):
        defaults = dict(fontName='Helvetica', fontSize=9, textColor=COR_PRETO, leading=11)
        defaults.update(kw)
        return ParagraphStyle(name, **defaults)

    s_normal   = st('normal')
    s_small    = st('small', fontSize=7, textColor=COR_CINZA, leading=9)
    s_bold     = st('bold', fontName='Helvetica-Bold')
    s_right    = st('right', alignment=TA_RIGHT)
    s_center   = st('center', alignment=TA_CENTER)
    s_th       = st('th', fontName='Helvetica-Bold', fontSize=7, textColor=COR_PRIMARIO, alignment=TA_CENTER, leading=9)
    s_td       = st('td', fontSize=8, leading=10)
    s_td_right = st('td_r', fontSize=8, leading=10, alignment=TA_RIGHT)
    s_td_cent  = st('td_c', fontSize=8, leading=10, alignment=TA_CENTER)

    banca   = factura.banca
    cliente = factura.cliente
    processo = factura.processo_aduaneiro

    # Buscar dados do despachante responsável (dono da banca)
    responsavel_nome = 'DESPACHANTE OFICIAL'
    responsavel_nif = '—'
    responsavel_cedula = '—'
    responsavel_telefone = '—'
    responsavel_email = '—'
    if banca:
        try:
            usuario_banca = Usuario.objects.get(id=banca.usuario_id)
            responsavel_nome = _safe((usuario_banca.nome or 'DESPACHANTE OFICIAL')).upper()
            responsavel_nif = _safe(usuario_banca.nif) or '—'
            responsavel_cedula = _safe(usuario_banca.cedula) or '—'
            responsavel_telefone = _safe(usuario_banca.telefone) or '—'
            responsavel_email = _safe(usuario_banca.email) or '—'
        except Exception:
            responsavel_nome = 'DESPACHANTE OFICIAL'

    story = []

    # ──────────────────────────────────────────────────────────────────────────
    # HEADER: Logo + Pág (linha 1) | Despachante + Dados Documento (linha 2)
    # ──────────────────────────────────────────────────────────────────────────
    agora = datetime.now()
    nif_txt = banca.nif if banca else 'N/D'
    nome_txt = _safe(banca.nome) if banca else 'Despachante Oficial'
    cdoa = _safe(banca.licenca_cdoa) if banca else '—'
    endereco = _safe(banca.endereco) if banca else '—'
    telefone = _safe(banca.telefone) if banca else '—'
    email_b = _safe(banca.email) if banca else '—'

    logo_path = None
    if banca and hasattr(banca, 'logo') and banca.logo:
        try:
            logo_path = banca.logo.path
        except Exception:
            logo_path = None

    col_logo = Paragraph('', s_small)
    if logo_path:
        try:
            col_logo = RLImage(logo_path, width=2.2 * cm, height=1.6 * cm)
        except Exception:
            col_logo = Paragraph('', s_small)

    # Linha 1: Logo (esquerda) — QR Code será adicionado depois
    top_line = Table([[
        col_logo, ''
    ]], colWidths=[W - 1.9 * cm, 1.9 * cm])
    top_line.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))

    # Linha 2: Identificação do Despachante (esquerda) + Dados do Documento (direita)
    despachante_info = (
        f'<font size="7" color="{COR_VERDE.hexval()}"><b>DESPACHANTE: {responsavel_nome}</b></font><br/>'
        f'<font size="6.5" color="#64748b">NIF: {responsavel_nif}</font><br/>'
        f'<font size="6.5" color="#64748b">Cédula CDOA: {responsavel_cedula}</font><br/>'
        f'<font size="6.5" color="#64748b">Tel: {responsavel_telefone} &nbsp;|&nbsp; Email: {responsavel_email}</font>'
    )

    data_emissao_f = factura.data_emissao.strftime('%d/%m/%Y') if factura.data_emissao else '—'
    data_venc = factura.data_vencimento.strftime('%d/%m/%Y') if factura.data_vencimento else '—'

    doc_info = (
        f'<font size="7" color="#475569"><b>Dados do Documento</b></font><br/>'
        f'<font size="6.5" color="#64748b"><b>Tipo:</b> Factura Final</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Nº:</b> {factura.numero_factura}</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Emissão:</b> {data_emissao_f}</font><br/>'
        f'<font size="6.5" color="#64748b"><b>Vencimento:</b> {data_venc}</font>'
    )

    header_body = Table([[
        Paragraph(despachante_info, st('desp_info', fontSize=6.5, leading=9)),
        Paragraph(doc_info, st('doc_info', fontSize=6.5, leading=9, alignment=TA_RIGHT)),
    ]], colWidths=[W * 0.55, W * 0.45])
    header_body.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(header_body)
    story.append(Spacer(1, 0.06 * cm))

    # HASH e versão do sistema
    story.append(Paragraph(
        f'<font size="6" color="#94a3b8"><b>{nome_txt} - HASH</b> &nbsp;|&nbsp; Processado por programa válido nº35/AGT/2019</font>',
        st('hash_line', fontSize=6)
    ))
    story.append(Spacer(1, 0.06 * cm))
    story.append(HRFlowable(width=W, thickness=0.5, color=COR_BORDA))
    story.append(Spacer(1, 0.06 * cm))

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 3 — Barra do número da fatura
    # ══════════════════════════════════════════════════════════════════════════
    t_num = Table([[
        Paragraph(f'<b>FACTURA FT — {factura.numero_factura}</b>',
                  st('num_ft', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO)),
    ]], colWidths=[W])
    t_num.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), COR_HEADER),
        ('TOPPADDING',    (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING',   (0, 0), (-1, -1), 8),
        ('RIGHTPADDING',  (0, 0), (-1, -1), 8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(t_num)
    story.append(Spacer(1, 0.06 * cm))

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 4 — Dados do Cliente + Referências do Processo Aduaneiro
    # ══════════════════════════════════════════════════════════════════════════
    # ── Dados do Cliente ────────────────────────────────────────────────────
    cli_nome  = _safe(cliente.nome) if cliente else '—'
    cli_nif   = _safe(cliente.nif) if cliente else '—'
    cli_end   = _safe(cliente.localizacao) if cliente else '—'
    cli_tel   = _safe(cliente.telefone) if cliente else '—'
    cli_email = _safe(cliente.email) if cliente else '—'
    cli_contacto = getattr(factura.requisicao_fundo, 'pessoa_contacto', '—') if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo else '—'

    cliente_rows = [
        [Paragraph('<b>Dados do Cliente (Importador/Exportador)</b>',
                   st('sec_h', fontName='Helvetica-Bold', fontSize=7.5, textColor=COR_PRIMARIO)), '', ''],
        [Paragraph('<font size="7"><b>Nome/Firma:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_nome}</font>', st('cl')),
         Paragraph('<font size="7"><b>NIF:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_nif}</font>', st('cl'))],
        [Paragraph('<font size="7"><b>Endereço:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_end}</font>', st('cl')),
         Paragraph('<font size="7"><b>Contacto:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_contacto}</font>', st('cl'))],
        [Paragraph('<font size="7"><b>Tel:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_tel}</font>', st('cl')),
         Paragraph('<font size="7"><b>Email:</b></font>', st('cl')),
         Paragraph(f'<font size="7">{cli_email}</font>', st('cl'))],
    ]
    t_cliente = Table(cliente_rows, colWidths=[W * 0.12, W * 0.38, W * 0.10, W * 0.40])
    t_cliente.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR', (0, 0), (-1, 0), COR_PRIMARIO),
        ('SPAN', (0, 0), (-1, 0)),
        ('GRID', (0, 0), (-1, -1), 0.4, COR_BORDA),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('ROWBACKGROUNDS', (1, 1), (-1, -1), [colors.white, COR_CINZA_CLARO]),
    ]))
    story.append(t_cliente)
    story.append(Spacer(1, 0.1 * cm))

    # ── Referências do Processo Aduaneiro (Carga) ──────────────────────────
    ref_processo = processo.id if processo else '—'
    nr_du = processo.numero_du if processo else '—'
    bl_awb = getattr(factura.requisicao_fundo, 'numero_bl_awb', '') if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo else ''
    transporte = getattr(factura.requisicao_fundo, 'meio_transporte', '') if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo else (processo.meio_transporte if processo else '—')
    transporte = transporte or '—'
    origem = getattr(getattr(factura, 'requisicao_fundo', None), 'origem', '') or (getattr(processo, 'pais_origem', '') or '') + ' / ' + (getattr(processo, 'porto_embarque', '') or '')
    origem = origem.strip(' /') or '—'
    destino = getattr(getattr(factura, 'requisicao_fundo', None), 'destino', '') or (getattr(processo, 'porto_desembarque', '') or '—')
    merc = getattr(getattr(factura, 'requisicao_fundo', None), 'mercadoria_descricao', '') or (processo.descricao_mercadoria if processo else '—')
    peso_bruto = ''
    peso_liq = ''
    cbm = ''
    volumes = ''
    v_cif_proc = ''
    if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo:
        rf = factura.requisicao_fundo
        peso_bruto = f"{rf.peso_bruto_kg:.2f} Kg" if rf.peso_bruto_kg else ''
        peso_liq = f"{rf.peso_liquido_kg:.2f} Kg" if rf.peso_liquido_kg else ''
        cbm = f"{rf.cbm_metros_cubicos:.3f}" if rf.cbm_metros_cubicos else ''
        volumes = rf.quantidade_volumes or ''
        v_cif_proc = fmt_kz(rf.valor_cif) if rf.valor_cif else ''
    if not peso_bruto and processo and hasattr(processo, 'peso_bruto') and processo.peso_bruto:
        peso_bruto = f"{processo.peso_bruto:.2f} Kg"
    if not peso_liq and processo and hasattr(processo, 'peso_liquido') and processo.peso_liquido:
        peso_liq = f"{processo.peso_liquido:.2f} Kg"
    if not v_cif_proc and processo and processo.valor_cif:
        v_cif_proc = fmt_kz(processo.valor_cif)

    # Valor Aduaneiro = total geral do processo aduaneiro
    valor_aduaneiro = ''
    if processo and processo.total_geral:
        valor_aduaneiro = fmt_kz(processo.total_geral)

    processo_rows = [
        [Paragraph('<b>Referências do Processo Aduaneiro (Carga)</b>',
                   st('sec_h', fontName='Helvetica-Bold', fontSize=7.5, textColor=COR_PRIMARIO)), '', ''],
        [Paragraph('<font size="7"><b>Ref. Interna:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{ref_processo}</font>', st('pr')),
         Paragraph('<font size="7"><b>Número de DU:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{nr_du}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Documento Transporte:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{bl_awb or "—"}</font>', st('pr')),
         Paragraph('<font size="7"><b>Navio/Voo:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{transporte}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Origem:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{origem}</font>', st('pr')),
         Paragraph('<font size="7"><b>Destino:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{destino}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Mercadoria:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{merc}</font>', st('pr')),
         Paragraph('<font size="7"><b>Valor CIF:</b></font>', st('pr')),
         Paragraph(f'<font size="7">{v_cif_proc or "—"}</font>', st('pr'))],
        [Paragraph('<font size="7"><b>Valor Aduaneiro:</b></font>', st('pr', fontName='Helvetica-Bold')),
         Paragraph(f'<font size="7">{valor_aduaneiro or "—"} KZ</font>', st('pr')),
         Paragraph('', st('pr')), Paragraph('', st('pr'))],
    ]
    t_processo = Table(processo_rows, colWidths=[W * 0.18, W * 0.32, W * 0.13, W * 0.37])
    t_processo.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR', (0, 0), (-1, 0), COR_PRIMARIO),
        ('SPAN', (0, 0), (-1, 0)),
        ('GRID', (0, 0), (-1, -1), 0.4, COR_BORDA),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('ROWBACKGROUNDS', (1, 1), (-1, -1), [colors.white, COR_CINZA_CLARO]),
    ]))
    story.append(t_processo)
    story.append(Spacer(1, 0.1 * cm))

    # QR Code da Factura (após todas as variáveis estarem definidas)
    nr_du_qr = processo.numero_du if processo else '—'
    merc_qr = (getattr(getattr(factura, 'requisicao_fundo', None), 'mercadoria_descricao', '') or '')[:60] or '—'

    # Taxa retenção para QR code e resumo
    factura_iva_pct = Decimal('14')
    if factura.requisicao_fundo_id:
        try:
            _rf_iva = RequisicaoFundo.objects.filter(pk=factura.requisicao_fundo_id).values_list('taxa_iva', flat=True).first()
            if _rf_iva:
                factura_iva_pct = Decimal(_rf_iva)
        except Exception:
            pass
    _fact_taxa_str = str(factura_iva_pct)
    if '.' in _fact_taxa_str:
        _fact_taxa_str = _fact_taxa_str.rstrip('0').rstrip('.')
    factura_iva_rotulo = _fact_taxa_str

    qr_data = (
        f"=== FACTURA FINAL ===\n"
        f"Nº: {factura.numero_factura}\n"
        f"Data: {data_emissao_f}\n"
        f"Vencimento: {data_venc}\n"
        f"Estado: {factura.estado}\n"
        f"\n--- CLIENTE ---\n"
        f"Nome: {cli_nome}\n"
        f"NIF: {cli_nif}\n"
        f"\n--- PROCESSO ---\n"
        f"DU: {nr_du_qr}\n"
        f"Mercadoria: {merc_qr}\n"
        f"Origem: {origem}\n"
        f"Destino: {destino}\n"
        f"Transporte: {transporte}\n"
        f"Valor CIF: {v_cif_proc or '—'} KZ\n"
        f"\n--- VALORES ---\n"
        f"Honorários: {fmt_kz(factura.honorarios_despachante)} KZ\n"
        f"Taxas Aduaneiras: {fmt_kz(factura.taxas_aduaneiras)} KZ\n"
        f"Emolumentos: {fmt_kz(factura.emolumentos)} KZ\n"
        f"Desp. Operacionais: {fmt_kz(factura.despesas_operacionais)} KZ\n"
        f"IVA ({factura_iva_pct}%): {fmt_kz(factura.iva)} KZ\n"
        f"Retenção: {fmt_kz(factura.retencao)} KZ\n"
        f"TOTAL: {fmt_kz(factura.valor_total)} KZ\n"
        f"\n--- DESPACHANTE ---\n"
        f"Nome: {responsavel_nome}\n"
        f"NIF: {responsavel_nif}\n"
        f"Cédula: {responsavel_cedula}\n"
    )
    import qrcode as _qr
    _qr_buf = io.BytesIO()
    _qr_obj = _qr.QRCode(version=1, box_size=10, border=2)
    _qr_obj.add_data(qr_data)
    _qr_obj.make(fit=True)
    _qr_obj.make_image(fill_color="black", back_color="white").save(_qr_buf, format='PNG')
    _qr_buf.seek(0)
    qr_flowable = RLImage(_qr_buf, width=1.9 * cm, height=1.9 * cm)

    top_line = Table([[
        col_logo, qr_flowable
    ]], colWidths=[W - 1.9 * cm, 1.9 * cm])
    top_line.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    story.insert(0, Spacer(1, 0.15 * cm))
    story.insert(0, top_line)

    # ── Subtítulo "Original"
    story.append(Paragraph('<b>Original</b>', st('orig', fontSize=10, fontName='Helvetica-Bold', alignment=TA_CENTER,
                                                  textColor=COR_PRIMARIO)))
    story.append(Spacer(1, 0.15 * cm))

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 5 — Tabela de itens (Ref | Descrição | Tipo | Valor)
    # ══════════════════════════════════════════════════════════════════════════
    # Cabeçalho
    ITENS_HEADER = [
        Paragraph('Ref.', s_th),
        Paragraph('Descrição', s_th),
        Paragraph('Tipo', s_th),
        Paragraph('Valor (KZ)', s_th),
    ]
    cw = [1.2*cm, W - 1.2*cm - 4.0*cm - 3.0*cm, 4.0*cm, 3.0*cm]

    ITENS = [ITENS_HEADER]
    total_geral_itens = Decimal('0')

    # Listar cada linha da requisição individualmente
    # REGRA: Fatura Final contém APENAS Honorários/Licenciamento/Inerentes.
    # As restantes despesas vão para Nota de Débito automática.
    def _linha_na_fatura(linha):
        return _linha_na_fatura_final(linha)

    if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo:
        # Despesas documentadas (filtradas à Fatura Final)
        despesas_doc = factura.requisicao_fundo.linhas.filter(documentada=True)
        for idx, linha in enumerate(despesas_doc, start=1):
            if not _linha_na_fatura(linha):
                continue
            v = linha.valor or Decimal('0')
            if not v or v <= 0:
                continue
            ITENS.append([
                Paragraph(f'EP{idx:02d}', s_td_cent),
                Paragraph(linha.despesa_tipo or 'Despesa', s_td),
                Paragraph('Despesa (documentada)', s_td),
                Paragraph(fmt_kz(v), s_td_right),
            ])
            total_geral_itens += v

        # Despesas não documentadas (filtradas à Fatura Final)
        despesas_nao_doc = factura.requisicao_fundo.linhas.filter(documentada=False)
        for idx, linha in enumerate(despesas_nao_doc, start=1):
            if not _linha_na_fatura(linha):
                continue
            v = linha.valor or Decimal('0')
            if not v or v <= 0:
                continue
            ITENS.append([
                Paragraph(f'DE{idx:02d}', s_td_cent),
                Paragraph(linha.despesa_tipo or 'Despesa', s_td),
                Paragraph('Despesa (não documentada)', s_td),
                Paragraph(fmt_kz(v), s_td_right),
            ])
            total_geral_itens += v

    # Se não tem requisição vinculada, usar os valores directos da factura
    if total_geral_itens == 0:
        if factura.honorarios_despachante and factura.honorarios_despachante > 0:
            ITENS.append([
                Paragraph('01', s_td_cent),
                Paragraph('Honorários do Despachante', s_td),
                Paragraph('Honorários', s_td),
                Paragraph(fmt_kz(factura.honorarios_despachante), s_td_right),
            ])
            total_geral_itens += factura.honorarios_despachante
        if factura.taxas_aduaneiras and factura.taxas_aduaneiras > 0:
            ITENS.append([
                Paragraph('02', s_td_cent),
                Paragraph('Impostos e Taxas Aduaneiras', s_td),
                Paragraph('Taxas Aduaneiras', s_td),
                Paragraph(fmt_kz(factura.taxas_aduaneiras), s_td_right),
            ])
            total_geral_itens += factura.taxas_aduaneiras
        if factura.emolumentos and factura.emolumentos > 0:
            ITENS.append([
                Paragraph('03', s_td_cent),
                Paragraph('Emolumentos Gerais', s_td),
                Paragraph('Emolumentos', s_td),
                Paragraph(fmt_kz(factura.emolumentos), s_td_right),
            ])
            total_geral_itens += factura.emolumentos
        if factura.despesas_operacionais and factura.despesas_operacionais > 0:
            ITENS.append([
                Paragraph('04', s_td_cent),
                Paragraph('Despesas Operacionais', s_td),
                Paragraph('Despesas Operacionais', s_td),
                Paragraph(fmt_kz(factura.despesas_operacionais), s_td_right),
            ])
            total_geral_itens += factura.despesas_operacionais
        if factura.outros_encargos and factura.outros_encargos > 0:
            ITENS.append([
                Paragraph('05', s_td_cent),
                Paragraph('Outros Encargos', s_td),
                Paragraph('Outros', s_td),
                Paragraph(fmt_kz(factura.outros_encargos), s_td_right),
            ])
            total_geral_itens += factura.outros_encargos

    # Linhas em branco para preencher o espaço (mínimo 5 linhas)
    while len(ITENS) < 6:
        ITENS.append(['', '', '', ''])

    t_itens = Table(ITENS, colWidths=cw, repeatRows=1)
    t_itens.setStyle(TableStyle([
        ('BACKGROUND',    (0, 0), (-1, 0), COR_HEADER),
        ('TEXTCOLOR',     (0, 0), (-1, 0), COR_PRIMARIO),
        ('FONTNAME',      (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',      (0, 0), (-1, 0), 7),
        ('ALIGN',         (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN',        (0, 0), (-1, 0), 'MIDDLE'),
        ('TOPPADDING',    (0, 0), (-1, 0), 4),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 4),
        ('FONTNAME',      (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE',      (0, 1), (-1, -1), 8),
        ('GRID',          (0, 0), (-1, -1), 0.3, COR_BORDA),
        ('ROWBACKGROUNDS',(0, 1), (-1, -1), [colors.white, COR_CLARO]),
        ('VALIGN',        (0, 1), (-1, -1), 'MIDDLE'),
        ('TOPPADDING',    (0, 1), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('LEFTPADDING',   (0, 0), (-1, -1), 5),
        ('RIGHTPADDING',  (0, 0), (-1, -1), 5),
    ]))
    story.append(t_itens)
    story.append(Spacer(1, 0.08 * cm))

    # ── Nota de bens
    nota_box = Table([[
        Paragraph('<font size="7" color="#475569"><i>Bens foram colocados à disposição do adquirente a data do documento</i></font>',
                  s_small)
    ]], colWidths=[W])
    nota_box.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), COR_CLARO),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('BOX', (0, 0), (-1, -1), 0.3, COR_BORDA),
    ]))
    story.append(nota_box)
    story.append(Spacer(1, 0.1 * cm))

    # Totais por categoria (para secção de totalizadores)
    # REGRA: Serviços = Honorários + Licenciamento + Inerentes
    taxas_total = Decimal('0')
    emol_total = Decimal('0')
    oper_total = Decimal('0')
    honor_total = Decimal('0')
    outros_total = Decimal('0')
    ine_total = Decimal('0')
    lic_total = Decimal('0')
    tem_rf = bool(getattr(factura, 'requisicao_fundo', None))

    if tem_rf:
        for linha in factura.requisicao_fundo.linhas.all():
            if not _linha_na_fatura(linha):
                continue
            v = linha.valor or Decimal('0')
            if not v or v <= 0:
                continue
            tc = (linha.tipo_custo or '').strip()
            dt = (linha.despesa_tipo or '').strip()
            if tc == 'Honorários do Despachante' or dt.startswith('Honorário'):
                honor_total += v
            elif dt == 'Inerentes':
                ine_total += v
            elif dt == 'Licenciamento':
                lic_total += v
            elif tc == 'Impostos e Taxas Aduaneiras (AGT)':
                taxas_total += v
            elif tc == 'Despesas Portuárias e Terminais':
                emol_total += v
            elif tc in ('Logística e Transporte', 'Outros') or not tc:
                oper_total += v
            else:
                outros_total += v
    else:
        taxas_total = factura.taxas_aduaneiras or Decimal('0')
        emol_total = factura.emolumentos or Decimal('0')
        oper_total = factura.despesas_operacionais or Decimal('0')
        honor_total = factura.honorarios_despachante or Decimal('0')
        outros_total = factura.outros_encargos or Decimal('0')
    servicos_total = honor_total + ine_total + lic_total

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 6 — Sumário (tabela única alinhada)
    # ══════════════════════════════════════════════════════════════════════════
    v_cif_val = Decimal('0')
    if hasattr(factura, 'requisicao_fundo') and factura.requisicao_fundo and factura.requisicao_fundo.valor_cif:
        v_cif_val = factura.requisicao_fundo.valor_cif
    elif processo and processo.valor_cif:
        v_cif_val = processo.valor_cif

    s_lbl = st('sum_lbl', fontSize=8, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_lbl_b = st('sum_lbl_b', fontSize=8, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_val = st('sum_val', fontSize=8, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    s_val_b = st('sum_val_b', fontSize=8, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    s_tot_lbl = st('sum_tot_lbl', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_LEFT)
    s_tot_val = st('sum_tot_val', fontSize=10, fontName='Helvetica-Bold', textColor=COR_PRIMARIO, alignment=TA_RIGHT)
    # Etiqueta mais compacta para caber numa só linha
    s_lbl_serv = st('sum_lbl_serv', fontSize=7, fontName='Helvetica', textColor=COR_PRIMARIO, alignment=TA_LEFT, leading=9)

    sum_rows = [
        [Paragraph('<b>Sumário</b>', st('sum_h', fontSize=9, fontName='Helvetica-Bold', textColor=COR_PRIMARIO)),
         '', ''],
        [Paragraph('Serviços (Honorários, Licenciamento, Inerentes)', s_lbl_serv),
         '',
         Paragraph(fmt_kz(servicos_total), s_val)],
    ]
    # Com requisição vinculada, a fatura contém APENAS Serviços + Retenção
    # (restantes despesas vão para Nota de Débito). Sem vínculo, mostrar
    # as rubricas com valor para as linhas fecharem com o Total.
    if not tem_rf:
        if taxas_total > 0:
            sum_rows.append(
                [Paragraph('Taxas Aduaneiras', s_lbl),
                 '',
                 Paragraph(fmt_kz(taxas_total), s_val)])
        if emol_total > 0:
            sum_rows.append(
                [Paragraph('Emolumentos', s_lbl),
                 '',
                 Paragraph(fmt_kz(emol_total), s_val)])
        if oper_total > 0:
            sum_rows.append(
                [Paragraph('Despesas Operacionais', s_lbl),
                 '',
                 Paragraph(fmt_kz(oper_total), s_val)])
        if outros_total > 0:
            sum_rows.append(
                [Paragraph('Outros Encargos', s_lbl),
                 '',
                 Paragraph(fmt_kz(outros_total), s_val)])
    sum_rows.append(
        [Paragraph(f'Retenção ({factura_iva_rotulo}%)', s_lbl),
         Paragraph('s/ total honorários, total inerentes e total licenciamento', st('sum_det3', fontSize=7, textColor=COR_CINZA, alignment=TA_LEFT)),
         Paragraph(fmt_kz(factura.retencao) if factura.retencao > 0 else '0,00', s_val)],
    )
    if factura.ajuste_nota_credito and factura.ajuste_nota_credito > 0:
        sum_rows.append([Paragraph('Nota Crédito', s_lbl), '', Paragraph(f'-{fmt_kz(factura.ajuste_nota_credito)}', s_val)])
    if factura.ajuste_nota_debito and factura.ajuste_nota_debito > 0:
        sum_rows.append([Paragraph('Nota Débito', s_lbl), '', Paragraph(f'+{fmt_kz(factura.ajuste_nota_debito)}', s_val)])
    sum_rows.append(['', '', ''])
    sum_rows.append([
        Paragraph('<b>Total (AKZ):</b>', s_tot_lbl),
        '',
        Paragraph(f'<b>{fmt_kz(factura.valor_total)}</b>', s_tot_val),
    ])

    cw_sum = [W * 0.32, W * 0.33, W * 0.32]
    t_sum = Table(sum_rows, colWidths=cw_sum)
    t_sum.setStyle(TableStyle([
        ('SPAN',          (0, 0), (-1, 0)),
        ('BACKGROUND',    (0, 0), (-1, 0), COR_HEADER),
        ('TOPPADDING',    (0, 0), (-1, 0), 5),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 5),
        ('LEFTPADDING',   (0, 0), (-1, 0), 6),
        ('GRID',          (0, 1), (-1, -3), 0.3, COR_BORDA),
        ('ROWBACKGROUNDS', (0, 1), (-1, -3), [COR_BRANCO, COR_CINZA_CLARO]),
        ('LINEABOVE',     (0, -1), (-1, -1), 1.5, COR_PRIMARIO),
        ('BACKGROUND',    (0, -1), (-1, -1), COR_CLARO),
        ('FONTSIZE',      (0, 0), (-1, -1), 8),
        ('TOPPADDING',    (0, 1), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 3),
        ('LEFTPADDING',   (0, 1), (-1, -1), 6),
        ('RIGHTPADDING',  (0, 1), (-1, -1), 6),
        ('VALIGN',        (0, 0), (-1, -1), 'MIDDLE'),
    ]))

    story.append(t_sum)
    story.append(Spacer(1, 0.08 * cm))

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 7 — Assinatura + Operador
    # ══════════════════════════════════════════════════════════════════════════
    _ass_img_fact = _carregar_assinatura(banca.usuario_id if banca else None)
    if _ass_img_fact:
        t_ass = Table([[
            '',
            Table([
                [_ass_img_fact],
                [Paragraph('<font size="7.5"><b>Assinatura do Despachante</b></font>',
                            st('ass', fontSize=7.5, alignment=TA_CENTER, fontName='Helvetica-Bold'))],
                [Spacer(1, 0.08*cm)],
                [Paragraph(f'<font size="7.5"><b>Operador:</b> {factura.criado_por_nome or "—"}</font>',
                            st('op', fontSize=7.5, alignment=TA_CENTER))],
            ], colWidths=[4.5*cm]),
        ]], colWidths=[W - 4.5*cm, 4.5*cm])
    else:
        t_ass = Table([[
            '',
            Table([
                [HRFlowable(width=4.5*cm, thickness=0.5, color=COR_BORDA)],
                [Paragraph('<font size="7.5"><b>Assinatura do Despachante</b></font>',
                            st('ass', fontSize=7.5, alignment=TA_CENTER, fontName='Helvetica-Bold'))],
                [Spacer(1, 0.15*cm)],
                [HRFlowable(width=4.5*cm, thickness=0.5, color=COR_BORDA)],
                [Paragraph(f'<font size="7.5"><b>Operador:</b> {factura.criado_por_nome or "—"}</font>',
                            st('op', fontSize=7.5, alignment=TA_CENTER))],
            ], colWidths=[4.5*cm]),
        ]], colWidths=[W - 4.5*cm, 4.5*cm])
    t_ass.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
        ('ALIGN',  (1, 0), (1, 0),  'CENTER'),
    ]))
    story.append(t_ass)

    # ══════════════════════════════════════════════════════════════════════════
    # BLOCO 8 — Dados Bancários (rodapé compacto)
    # ══════════════════════════════════════════════════════════════════════════
    bancos_pdf = []
    if banca:
        try:
            bancos_pdf = json.loads(banca.dados_bancarios_json or '[]')
        except (json.JSONDecodeError, ValueError):
            bancos_pdf = []
        if not isinstance(bancos_pdf, list):
            bancos_pdf = []

    has_bank_data = False
    if bancos_pdf:
        has_bank_data = any(b.get('banco') for b in bancos_pdf if isinstance(b, dict))
    elif banca:
        has_bank_data = bool(banca.banco or banca.numero_conta or banca.iban)

    if has_bank_data or (banca and banca.instrucoes_pagamento):
        story.append(Spacer(1, 0.06 * cm))
        story.append(HRFlowable(width=W, thickness=0.3, color=COR_BORDA))
        story.append(Spacer(1, 0.04 * cm))

        story.append(Paragraph(
            '<font size="5.5" color="#1e293b"><b>Dados Bancários</b></font>',
            st('bank_title', fontSize=5.5)
        ))

        if bancos_pdf:
            bank_lines = []
            for i, b in enumerate(bancos_pdf):
                if not isinstance(b, dict) or not b.get('banco'):
                    continue
                iban = b.get('iban', '—')
                bank_lines.append(
                    f'<font size="5" color="#475569">'
                    f'<b>{i + 1}.</b> <b>{b["banco"]}</b> IBAN: <font name="Courier">{iban}</font>'
                    f'</font>'
                )
            story.append(Paragraph(
                ' &nbsp;&nbsp; '.join(bank_lines),
                st('bank_all', fontSize=5, leading=7, leftIndent=8)
            ))
        elif banca:
            parts = []
            if banca.banco:
                parts.append(f'<b>Banco:</b> {banca.banco}')
            if banca.iban:
                parts.append(f'<b>IBAN:</b> <font name="Courier">{banca.iban}</font>')
            if banca.numero_conta:
                parts.append(f'<b>Conta:</b> {banca.numero_conta}')
            if parts:
                story.append(Paragraph(
                    f'<font size="5" color="#475569">{" &nbsp;|&nbsp; ".join(parts)}</font>',
                    st('bank_foot', fontSize=5, leading=6.5, leftIndent=8)
                ))

        if banca and banca.instrucoes_pagamento:
            texto_pagamento = banca.instrucoes_pagamento.replace('\n', ' ').replace('\r', '')
            story.append(Paragraph(
                f'<font size="5" color="#64748b"><i>{texto_pagamento}</i></font>',
                st('bank_inst', fontSize=5, leading=6.5, leftIndent=8)
            ))

    # ══════════════════════════════════════════════════════════════════════════
    # CONSTRUIR E RETORNAR
    # ══════════════════════════════════════════════════════════════════════════
    doc.build(story)
    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Factura_{factura.numero_factura}.pdf"'
    return response

@safe_pdf
@requer_sessao_ativa
def recibo_pdf(request, pk):
    recibo = _get_object_or_404_com_scope(request, ReciboCliente, pk)
    banca = recibo.banca
    cliente = recibo.cliente
    buffer = io.BytesIO()

    s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))

    dd_h = [
        Paragraph('<b>Nº Recibo</b>', s), Paragraph('<b>Factura</b>', s),
        Paragraph('<b>Forma Pgto</b>', s), Paragraph('<b>Data Pgto</b>', s),
        Paragraph('<b>Referência</b>', s),
    ]
    dd_v = [
        Paragraph(recibo.numero_recibo, s), Paragraph(recibo.factura.numero_factura, s),
        Paragraph(recibo.forma_pagamento, s),
        Paragraph(recibo.data_pagamento.strftime('%d/%m/%Y') if recibo.data_pagamento else '—', s),
        Paragraph(recibo.referencia_bancaria or 'N/D', s),
    ]

    colunas = ['Descrição', 'Valor Recebido (KZ)']
    linhas = [
        [f'Pagamento da Factura {recibo.factura.numero_factura}', fmt_kz(recibo.valor_recebido)]
    ]

    sumario = [
        ('Valor Recebido', f'{fmt_kz(recibo.valor_recebido)} KZ'),
        ('Estado', 'PAGO'),
        ('Emitido Por', recibo.utilizador_responsavel_nome),
    ]

    qr_texto = (
        "=== RECIBO DE PAGAMENTO ===\n"
        f"No: {recibo.numero_recibo}\n"
        f"Data: {recibo.data_pagamento.strftime('%d/%m/%Y')}\n"
        f"Estado: PAGO\n"
        f"--- CLIENTE ---\n"
        f"Nome: {cliente.nome}\n"
        f"NIF: {cliente.nif}\n"
        f"--- PAGAMENTO ---\n"
        f"Factura: {recibo.factura.numero_factura}\n"
        f"Valor: {fmt_kz(recibo.valor_recebido)} KZ\n"
        f"Forma: {recibo.forma_pagamento}\n"
        f"Referencia: {recibo.referencia_bancaria or 'N/D'}\n"
        f"--- DESPACHANTE ---\n"
        f"Nome: {banca.nome}\n"
        f"NIF: {banca.nif}\n"
        f"Emitido Por: {recibo.utilizador_responsavel_nome}"
    )

    _construir_pdf_documento(
        buffer, f"Recibo de Pagamento {recibo.numero_recibo}",
        "Documento Comprovativo de Pagamento", banca, cliente,
        recibo.numero_recibo,
        recibo.data_pagamento or recibo.data_criacao.date() if hasattr(recibo, 'data_criacao') else None,
        dados_doc_header=dd_h, dados_doc_valores=dd_v,
        tabela_colunas=colunas, tabela_linhas=linhas,
        sumario_linhas=sumario, total_geral=recibo.valor_recebido,
        nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
        qr_flowable=_gerar_qr_code_flowable(qr_texto),
    )

    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Recibo_{recibo.numero_recibo}.pdf"'
    return response


@safe_pdf
@requer_sessao_ativa
def factura_recibo_pdf(request, pk):
    fr = _get_object_or_404_com_scope(request, FacturaRecibo, pk)
    banca = fr.banca
    cliente = fr.cliente
    buffer = io.BytesIO()

    s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))

    dd_h = [
        Paragraph('<b>Nº Factura-Recibo</b>', s), Paragraph('<b>Data</b>', s),
        Paragraph('<b>Forma Pgto</b>', s), Paragraph('<b>Estado</b>', s),
        Paragraph('<b>Emitido Por</b>', s),
    ]
    dd_v = [
        Paragraph(fr.numero_factura_recibo, s),
        Paragraph(fr.data.strftime('%d/%m/%Y') if fr.data else '—', s),
        Paragraph(fr.forma_pagamento, s), Paragraph(fr.estado, s),
        Paragraph(fr.utilizador_responsavel_nome, s),
    ]

    requisicao = fr.requisicao_fundo or (fr.factura.requisicao_fundo if fr.factura_id else None)
    if requisicao:
        colunas = ['Rubrica', 'Valor (KZ)']
        linhas = []
        for linha in requisicao.linhas.all():
            if linha.valor:
                desc = linha.despesa_tipo or linha.tipo_custo or 'Outros'
                linhas.append([desc, fmt_kz(linha.valor)])
        if not linhas:
            linhas = [['Honorários do Despachante (Pacote)', fmt_kz(fr.valor)]]
    else:
        colunas = ['Descrição', 'Valor Pago (KZ)']
        linhas = [['Prestação de Serviços de Despacho com pagamento imediato', fmt_kz(fr.valor)]]

    sumario = [
        ('Valor Pago', f'{fmt_kz(fr.valor)} KZ'),
        ('Forma de Pagamento', fr.forma_pagamento),
        ('Estado', fr.estado),
    ]

    qr_texto = (
        "=== FACTURA-RECIBO ===\n"
        f"No: {fr.numero_factura_recibo}\n"
        f"Data: {fr.data.strftime('%d/%m/%Y')}\n"
        f"Estado: {fr.estado}\n"
        f"--- CLIENTE ---\n"
        f"Nome: {cliente.nome}\n"
        f"NIF: {cliente.nif}\n"
        f"--- VALORES ---\n"
        f"Factura: {fr.factura.numero_factura if fr.factura_id else 'N/D'}\n"
        f"Valor: {fmt_kz(fr.valor)} KZ\n"
        f"Forma: {fr.forma_pagamento}\n"
        f"--- DESPACHANTE ---\n"
        f"Nome: {banca.nome}\n"
        f"NIF: {banca.nif}\n"
        f"Emitido Por: {fr.utilizador_responsavel_nome}"
    )

    _construir_pdf_documento(
        buffer, f"Factura-Recibo {fr.numero_factura_recibo}",
        "Venda a Pronto Pagamento", banca, cliente,
        fr.numero_factura_recibo, fr.data,
        dados_doc_header=dd_h, dados_doc_valores=dd_v,
        tabela_colunas=colunas, tabela_linhas=linhas,
        sumario_linhas=sumario, total_geral=fr.valor,
        nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
        qr_flowable=_gerar_qr_code_flowable(qr_texto),
    )

    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="FacturaRecibo_{fr.numero_factura_recibo}.pdf"'
    return response


@safe_pdf
@requer_sessao_ativa
def nota_credito_pdf(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    banca = nota.banca
    cliente = nota.cliente
    buffer = io.BytesIO()

    s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))

    dd_h = [
        Paragraph('<b>Nº Nota</b>', s), Paragraph('<b>Factura</b>', s),
        Paragraph('<b>Data</b>', s), Paragraph('<b>Estado</b>', s),
        Paragraph('<b>Motivo</b>', s),
    ]
    dd_v = [
        Paragraph(nota.numero_nota, s),
        Paragraph(nota.factura_relacionada.numero_factura if nota.factura_relacionada_id and nota.factura_relacionada else 'N/D', s),
        Paragraph(nota.data.strftime('%d/%m/%Y') if nota.data else '—', s),
        Paragraph(nota.estado, s),
        Paragraph(nota.motivo[:60], s),
    ]

    colunas = ['Descrição', 'Valor Creditado (KZ)']
    linhas = [
        [(f'Crédito referente à Factura {nota.factura_relacionada.numero_factura}'
          if nota.factura_relacionada_id and nota.factura_relacionada
          else f'Crédito referente à {nota.motivo}'),
         fmt_kz(nota.valor_creditado)]
    ]

    sumario = [
        ('Valor Creditado', f'{fmt_kz(nota.valor_creditado)} KZ'),
        ('Estado', nota.estado),
        ('Criado Por', nota.utilizador_criador_nome),
        ('Aprovado Por', nota.utilizador_aprovador_nome or 'N/D'),
    ]

    qr_texto = (
        "=== NOTA DE CREDITO ===\n"
        f"No: {nota.numero_nota}\n"
        f"Data: {nota.data.strftime('%d/%m/%Y')}\n"
        f"Estado: {nota.estado}\n"
        f"--- CLIENTE ---\n"
        f"Nome: {cliente.nome}\n"
        f"NIF: {cliente.nif}\n"
        f"--- DETALHES ---\n"
        f"Factura: {(nota.factura_relacionada.numero_factura if nota.factura_relacionada_id and nota.factura_relacionada else 'N/D')}\n"
        f"Valor: {fmt_kz(nota.valor_creditado)} KZ\n"
        f"Motivo: {nota.motivo}\n"
        f"--- DESPACHANTE ---\n"
        f"Nome: {banca.nome}\n"
        f"NIF: {banca.nif}\n"
        f"Criado Por: {nota.utilizador_criador_nome}\n"
        f"Aprovado Por: {nota.utilizador_aprovador_nome or 'N/D'}"
    )

    _construir_pdf_documento(
        buffer, f"Nota de Crédito {nota.numero_nota}",
        "Documento de Retificação de Facturação", banca, cliente,
        nota.numero_nota, nota.data,
        dados_doc_header=dd_h, dados_doc_valores=dd_v,
        tabela_colunas=colunas, tabela_linhas=linhas,
        sumario_linhas=sumario, total_geral=nota.valor_creditado,
        nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
        qr_flowable=_gerar_qr_code_flowable(qr_texto),
    )

    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="NotaCredito_{nota.numero_nota}.pdf"'
    return response


@safe_pdf
@requer_sessao_ativa
def nota_debito_pdf(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    banca = nota.banca
    cliente = nota.cliente
    buffer = io.BytesIO()

    s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))

    num_factura_ref = nota.factura_relacionada.numero_factura if nota.factura_relacionada else '—'
    dd_h = [
        Paragraph('<b>Nº Nota</b>', s), Paragraph('<b>Factura</b>', s),
        Paragraph('<b>Data</b>', s), Paragraph('<b>Estado</b>', s),
        Paragraph('<b>Motivo</b>', s),
    ]
    dd_v = [
        Paragraph(nota.numero_nota, s),
        Paragraph(num_factura_ref, s),
        Paragraph(nota.data.strftime('%d/%m/%Y') if nota.data else '—', s),
        Paragraph(nota.estado, s),
        Paragraph((nota.motivo or '')[:60], s),
    ]

    colunas = ['Descrição', 'Valor Debitado (KZ)']
    descricao_linha = (
        f'Débito adicional referente à Factura {num_factura_ref}'
        if nota.factura_relacionada else (nota.motivo or 'Despesas transferidas da Fatura Final')
    )
    linhas = [
        [descricao_linha,
         fmt_kz(nota.valor)]
    ]

    sumario = [
        ('Valor Debitado', f'{fmt_kz(nota.valor)} KZ'),
        ('Estado', nota.estado),
        ('Criado Por', nota.utilizador_criador_nome),
    ]

    qr_texto = (
        "=== NOTA DE DEBITO ===\n"
        f"No: {nota.numero_nota}\n"
        f"Data: {nota.data.strftime('%d/%m/%Y')}\n"
        f"Estado: {nota.estado}\n"
        f"--- CLIENTE ---\n"
        f"Nome: {cliente.nome}\n"
        f"NIF: {cliente.nif}\n"
        f"--- DETALHES ---\n"
        f"Factura: {num_factura_ref}\n"
        f"Valor: {fmt_kz(nota.valor)} KZ\n"
        f"Motivo: {nota.motivo}\n"
        f"--- DESPACHANTE ---\n"
        f"Nome: {banca.nome}\n"
        f"NIF: {banca.nif}\n"
        f"Criado Por: {nota.utilizador_criador_nome}"
    )

    _construir_pdf_documento(
        buffer, f"Nota de Débito {nota.numero_nota}",
        "Documento de Encargo Adicional", banca, cliente,
        nota.numero_nota, nota.data,
        dados_doc_header=dd_h, dados_doc_valores=dd_v,
        tabela_colunas=colunas, tabela_linhas=linhas,
        sumario_linhas=sumario, total_geral=nota.valor,
        nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
        qr_flowable=_gerar_qr_code_flowable(qr_texto),
    )

    buffer.seek(0)
    response = HttpResponse(buffer.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="NotaDebito_{nota.numero_nota}.pdf"'
    return response


# ═══ Envio por Email ═════════════════════════════════════════════════════════

@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def recibo_enviar_email(request, pk):
    recibo = _get_object_or_404_com_scope(request, ReciboCliente, pk)
    cliente = recibo.cliente

    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:recibo_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar

        buffer = io.BytesIO()
        banca = recibo.banca
        s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))
        dd_h = [
            Paragraph('<b>Nº Recibo</b>', s), Paragraph('<b>Factura</b>', s),
            Paragraph('<b>Forma Pgto</b>', s), Paragraph('<b>Data Pgto</b>', s),
            Paragraph('<b>Referência</b>', s),
        ]
        dd_v = [
            Paragraph(recibo.numero_recibo, s), Paragraph(recibo.factura.numero_factura, s),
            Paragraph(recibo.forma_pagamento, s),
            Paragraph(recibo.data_pagamento.strftime('%d/%m/%Y') if recibo.data_pagamento else '—', s),
            Paragraph(recibo.referencia_bancaria or 'N/D', s),
        ]
        colunas = ['Descrição', 'Valor Recebido (KZ)']
        linhas = [[f'Pagamento da Factura {recibo.factura.numero_factura}', fmt_kz(recibo.valor_recebido)]]
        sumario = [('Valor Recebido', f'{fmt_kz(recibo.valor_recebido)} KZ'), ('Estado', 'PAGO'), ('Emitido Por', recibo.utilizador_responsavel_nome)]
        qr_texto = (
            "=== RECIBO DE PAGAMENTO ===\n"
            f"No: {recibo.numero_recibo}\n"
            f"Data: {recibo.data_pagamento.strftime('%d/%m/%Y')}\n"
            f"Estado: PAGO\n"
            f"--- CLIENTE ---\n"
            f"Nome: {recibo.cliente.nome}\n"
            f"NIF: {recibo.cliente.nif}\n"
            f"--- PAGAMENTO ---\n"
            f"Factura: {recibo.factura.numero_factura}\n"
            f"Valor: {fmt_kz(recibo.valor_recebido)} KZ\n"
            f"Forma: {recibo.forma_pagamento}\n"
            f"Referencia: {recibo.referencia_bancaria or 'N/D'}\n"
            f"--- DESPACHANTE ---\n"
            f"Nome: {banca.nome}\n"
            f"NIF: {banca.nif}\n"
            f"Emitido Por: {recibo.utilizador_responsavel_nome}"
        )
        _construir_pdf_documento(
            buffer, f"Recibo de Pagamento {recibo.numero_recibo}",
            "Documento Comprovativo de Pagamento", banca, cliente,
            recibo.numero_recibo,
            recibo.data_pagamento or recibo.data_criacao.date() if hasattr(recibo, 'data_criacao') else None,
            dados_doc_header=dd_h, dados_doc_valores=dd_v,
            tabela_colunas=colunas, tabela_linhas=linhas,
            sumario_linhas=sumario, total_geral=recibo.valor_recebido,
            nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
            qr_flowable=_gerar_qr_code_flowable(qr_texto),
        )
        buffer.seek(0)
        anexos = [(f'Recibo_{recibo.numero_recibo}.pdf', buffer.read(), 'application/pdf')]
        
        assunto = f"Recibo de Pagamento {recibo.numero_recibo} – SICDOA"
        
        texto = f"""Prezado(a) {cliente.nome},
        
Confirmamos a recepção do seu pagamento no valor de {fmt_kz(recibo.valor_recebido)} KZ.

Detalhes do Recibo:
  Número: {recibo.numero_recibo}
  Factura: {recibo.factura.numero_factura}
  Forma de Pagamento: {recibo.forma_pagamento}
  Data do Pagamento: {recibo.data_pagamento.strftime('%d/%m/%Y')}
  Referência: {recibo.referencia_bancaria or 'N/D'}

Agradecemos a sua preferência.

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Confirmação de Pagamento</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Confirmamos a recepção do seu pagamento com os seguintes detalhes:</p>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número do Recibo:</td>
                    <td style="padding: 10px;">{recibo.numero_recibo}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Factura:</td>
                    <td style="padding: 10px;">{recibo.factura.numero_factura}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Recebido:</td>
                    <td style="padding: 10px; font-weight: bold; color: #137fec;">{fmt_kz(recibo.valor_recebido)} KZ</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Forma de Pagamento:</td>
                    <td style="padding: 10px;">{recibo.forma_pagamento}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data do Pagamento:</td>
                    <td style="padding: 10px;">{recibo.data_pagamento.strftime('%d/%m/%Y')}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Referência Bancária:</td>
                    <td style="padding: 10px;">{recibo.referencia_bancaria or 'N/D'}</td>
                </tr>
            </table>
            <p style="margin-top: 25px;">Agradecemos a sua preferência.</p>
            <p>Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Recibo {recibo.numero_recibo} enviado por e-mail para {cliente.email} com sucesso.')
    except Exception as e:
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:recibo_detalhe', pk=pk)

@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def factura_recibo_enviar_email(request, pk):
    fr = _get_object_or_404_com_scope(request, FacturaRecibo, pk)
    cliente = fr.cliente

    if fr.estado == 'Cancelada':
        messages.error(request, 'Não é possível enviar email de uma Factura-Recibo cancelada.')
        return redirect('financeiro:factura_recibo_detalhe', pk=pk)

    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:factura_recibo_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar

        buffer = io.BytesIO()
        banca = fr.banca
        s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))
        dd_h = [
            Paragraph('<b>Nº Factura-Recibo</b>', s), Paragraph('<b>Data</b>', s),
            Paragraph('<b>Forma Pgto</b>', s), Paragraph('<b>Estado</b>', s),
            Paragraph('<b>Emitido Por</b>', s),
        ]
        dd_v = [
            Paragraph(fr.numero_factura_recibo, s),
            Paragraph(fr.data.strftime('%d/%m/%Y') if fr.data else '—', s),
            Paragraph(fr.forma_pagamento, s), Paragraph(fr.estado, s),
            Paragraph(fr.utilizador_responsavel_nome, s),
        ]
        requisicao = fr.requisicao_fundo or (fr.factura.requisicao_fundo if fr.factura_id else None)
        if requisicao:
            colunas = ['Rubrica', 'Valor (KZ)']
            linhas = []
            for linha in requisicao.linhas.all():
                if linha.valor:
                    desc = linha.despesa_tipo or linha.tipo_custo or 'Outros'
                    linhas.append([desc, fmt_kz(linha.valor)])
            if not linhas:
                linhas = [['Honorários do Despachante (Pacote)', fmt_kz(fr.valor)]]
        else:
            colunas = ['Descrição', 'Valor Pago (KZ)']
            linhas = [['Prestação de Serviços de Despacho com pagamento imediato', fmt_kz(fr.valor)]]
        sumario = [('Valor Pago', f'{fmt_kz(fr.valor)} KZ'), ('Forma de Pagamento', fr.forma_pagamento), ('Estado', fr.estado)]
        qr_texto = (
            "=== FACTURA-RECIBO ===\n"
            f"No: {fr.numero_factura_recibo}\n"
            f"Data: {fr.data.strftime('%d/%m/%Y')}\n"
            f"Estado: {fr.estado}\n"
            f"--- CLIENTE ---\n"
            f"Nome: {fr.cliente.nome}\n"
            f"NIF: {fr.cliente.nif}\n"
            f"--- VALORES ---\n"
            f"Factura: {fr.factura.numero_factura if fr.factura_id else 'N/D'}\n"
            f"Valor: {fmt_kz(fr.valor)} KZ\n"
            f"Forma: {fr.forma_pagamento}\n"
            f"--- DESPACHANTE ---\n"
            f"Nome: {banca.nome}\n"
            f"NIF: {banca.nif}\n"
            f"Emitido Por: {fr.utilizador_responsavel_nome}"
        )
        _construir_pdf_documento(
            buffer, f"Factura-Recibo {fr.numero_factura_recibo}",
            "Venda a Pronto Pagamento", banca, cliente,
            fr.numero_factura_recibo, fr.data,
            dados_doc_header=dd_h, dados_doc_valores=dd_v,
            tabela_colunas=colunas, tabela_linhas=linhas,
            sumario_linhas=sumario, total_geral=fr.valor,
            nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
            qr_flowable=_gerar_qr_code_flowable(qr_texto),
        )
        buffer.seek(0)
        anexos = [(f'FacturaRecibo_{fr.numero_factura_recibo}.pdf', buffer.read(), 'application/pdf')]

        assunto = f"Factura-Recibo {fr.numero_factura_recibo} – SICDOA"

        texto = f"""Prezado(a) {cliente.nome},

Segue em anexo a Factura-Recibo referente à prestação de serviços de despacho.

Detalhes:
  Número: {fr.numero_factura_recibo}
  Valor: {fmt_kz(fr.valor)} KZ
  Forma de Pagamento: {fr.forma_pagamento}
  Data: {fr.data.strftime('%d/%m/%Y')}

Agradecemos a sua preferência.

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Factura-Recibo – Confirmação de Pagamento</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Segue em anexo a Factura-Recibo com os seguintes detalhes:</p>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número:</td>
                    <td style="padding: 10px;">{fr.numero_factura_recibo}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Pago:</td>
                    <td style="padding: 10px; font-weight: bold; color: #137fec;">{fmt_kz(fr.valor)} KZ</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Forma de Pagamento:</td>
                    <td style="padding: 10px;">{fr.forma_pagamento}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data:</td>
                    <td style="padding: 10px;">{fr.data.strftime('%d/%m/%Y')}</td>
                </tr>
            </table>
            <p style="margin-top: 25px;">Agradecemos a sua preferência.</p>
            <p>Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Factura-Recibo {fr.numero_factura_recibo} enviada por e-mail para {cliente.email} com sucesso.')
    except Exception as e:
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:factura_recibo_detalhe', pk=pk)


# ═══ Envio por Email – Notas de Crédito e Débito ════════════════════════════

@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def nota_credito_enviar_email(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaCredito, pk)
    cliente = nota.cliente

    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:nota_credito_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar

        buffer = io.BytesIO()
        banca = nota.banca
        s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))
        dd_h = [
            Paragraph('<b>Nº Nota</b>', s), Paragraph('<b>Factura</b>', s),
            Paragraph('<b>Data</b>', s), Paragraph('<b>Estado</b>', s),
            Paragraph('<b>Motivo</b>', s),
        ]
        dd_v = [
            Paragraph(nota.numero_nota, s),
            Paragraph(nota.factura_relacionada.numero_factura, s),
            Paragraph(nota.data.strftime('%d/%m/%Y') if nota.data else '—', s),
            Paragraph(nota.estado, s),
            Paragraph(nota.motivo[:60], s),
        ]
        colunas = ['Descrição', 'Valor Creditado (KZ)']
        linhas = [[f'Crédito referente à Factura {nota.factura_relacionada.numero_factura}', fmt_kz(nota.valor_creditado)]]
        sumario = [('Valor Creditado', f'{fmt_kz(nota.valor_creditado)} KZ'), ('Estado', nota.estado), ('Criado Por', nota.utilizador_criador_nome), ('Aprovado Por', nota.utilizador_aprovador_nome or 'N/D')]
        qr_texto = (
            "=== NOTA DE CREDITO ===\n"
            f"No: {nota.numero_nota}\n"
            f"Data: {nota.data.strftime('%d/%m/%Y')}\n"
            f"Estado: {nota.estado}\n"
            f"--- CLIENTE ---\n"
            f"Nome: {nota.cliente.nome}\n"
            f"NIF: {nota.cliente.nif}\n"
            f"--- DETALHES ---\n"
            f"Factura: {nota.factura_relacionada.numero_factura}\n"
            f"Valor: {fmt_kz(nota.valor_creditado)} KZ\n"
            f"Motivo: {nota.motivo}\n"
            f"--- DESPACHANTE ---\n"
            f"Nome: {banca.nome}\n"
            f"NIF: {banca.nif}\n"
            f"Criado Por: {nota.utilizador_criador_nome}\n"
            f"Aprovado Por: {nota.utilizador_aprovador_nome or 'N/D'}"
        )
        _construir_pdf_documento(
            buffer, f"Nota de Crédito {nota.numero_nota}",
            "Documento de Retificação de Facturação", banca, cliente,
            nota.numero_nota, nota.data,
            dados_doc_header=dd_h, dados_doc_valores=dd_v,
            tabela_colunas=colunas, tabela_linhas=linhas,
            sumario_linhas=sumario, total_geral=nota.valor_creditado,
            nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
            qr_flowable=_gerar_qr_code_flowable(qr_texto),
        )
        buffer.seek(0)
        anexos = [(f'NotaCredito_{nota.numero_nota}.pdf', buffer.read(), 'application/pdf')]

        assunto = f"Nota de Crédito {nota.numero_nota} – SICDOA"

        texto = f"""Prezado(a) {cliente.nome},

Segue em anexo a Nota de Crédito referente à factura {nota.factura_relacionada.numero_factura}.

Detalhes:
  Número: {nota.numero_nota}
  Factura Relacionada: {nota.factura_relacionada.numero_factura}
  Valor Creditado: {fmt_kz(nota.valor_creditado)} KZ
  Motivo: {nota.motivo}
  Data: {nota.data.strftime('%d/%m/%Y')}
  Estado: {nota.estado}

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Nota de Crédito</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Segue em anexo a Nota de Crédito com os seguintes detalhes:</p>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número:</td>
                    <td style="padding: 10px;">{nota.numero_nota}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Factura Relacionada:</td>
                    <td style="padding: 10px;">{nota.factura_relacionada.numero_factura}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Creditado:</td>
                    <td style="padding: 10px; font-weight: bold; color: #137fec;">{fmt_kz(nota.valor_creditado)} KZ</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Motivo:</td>
                    <td style="padding: 10px;">{_safe(nota.motivo)}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data:</td>
                    <td style="padding: 10px;">{nota.data.strftime('%d/%m/%Y')}</td>
                </tr>
            </table>
            <p style="margin-top: 25px;">Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Nota de Crédito {nota.numero_nota} enviada por e-mail para {cliente.email} com sucesso.')
    except Exception as e:
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:nota_credito_detalhe', pk=pk)


@require_POST
@requer_sessao_ativa
@requer_escrita_financeira
def nota_debito_enviar_email(request, pk):
    nota = _get_object_or_404_com_scope(request, NotaDebito, pk)
    cliente = nota.cliente

    if not cliente.email:
        messages.error(request, f'O cliente {cliente.nome} não possui endereço de email configurado.')
        return redirect('financeiro:nota_debito_detalhe', pk=pk)

    try:
        from utils.email_utils import _enviar

        buffer = io.BytesIO()
        banca = nota.banca
        s = ParagraphStyle('x', fontSize=7.5, fontName='Helvetica', textColor=colors.HexColor('#0f172a'))
        dd_h = [
            Paragraph('<b>Nº Nota</b>', s), Paragraph('<b>Factura</b>', s),
            Paragraph('<b>Data</b>', s), Paragraph('<b>Estado</b>', s),
            Paragraph('<b>Motivo</b>', s),
        ]
        dd_v = [
            Paragraph(nota.numero_nota, s),
            Paragraph(nota.factura_relacionada.numero_factura, s),
            Paragraph(nota.data.strftime('%d/%m/%Y') if nota.data else '—', s),
            Paragraph(nota.estado, s),
            Paragraph(nota.motivo[:60], s),
        ]
        colunas = ['Descrição', 'Valor Debitado (KZ)']
        linhas = [[f'Débito adicional referente à Factura {nota.factura_relacionada.numero_factura}', fmt_kz(nota.valor)]]
        sumario = [('Valor Debitado', f'{fmt_kz(nota.valor)} KZ'), ('Estado', nota.estado), ('Criado Por', nota.utilizador_criador_nome)]
        qr_texto = (
            "=== NOTA DE DEBITO ===\n"
            f"No: {nota.numero_nota}\n"
            f"Data: {nota.data.strftime('%d/%m/%Y')}\n"
            f"Estado: {nota.estado}\n"
            f"--- CLIENTE ---\n"
            f"Nome: {nota.cliente.nome}\n"
            f"NIF: {nota.cliente.nif}\n"
            f"--- DETALHES ---\n"
            f"Factura: {nota.factura_relacionada.numero_factura}\n"
            f"Valor: {fmt_kz(nota.valor)} KZ\n"
            f"Motivo: {nota.motivo}\n"
            f"--- DESPACHANTE ---\n"
            f"Nome: {banca.nome}\n"
            f"NIF: {banca.nif}\n"
            f"Criado Por: {nota.utilizador_criador_nome}"
        )
        _construir_pdf_documento(
            buffer, f"Nota de Débito {nota.numero_nota}",
            "Documento de Encargo Adicional", banca, cliente,
            nota.numero_nota, nota.data,
            dados_doc_header=dd_h, dados_doc_valores=dd_v,
            tabela_colunas=colunas, tabela_linhas=linhas,
            sumario_linhas=sumario, total_geral=nota.valor,
            nota_texto='Os originais das contas referidas vão devidamente selecionadas pelo valor dos honorários.',
            qr_flowable=_gerar_qr_code_flowable(qr_texto),
        )
        buffer.seek(0)
        anexos = [(f'NotaDebito_{nota.numero_nota}.pdf', buffer.read(), 'application/pdf')]

        assunto = f"Nota de Débito {nota.numero_nota} – SICDOA"

        texto = f"""Prezado(a) {cliente.nome},

Segue em anexo a Nota de Débito referente à factura {nota.factura_relacionada.numero_factura}.

Detalhes:
  Número: {nota.numero_nota}
  Factura Relacionada: {nota.factura_relacionada.numero_factura}
  Valor Debitado: {fmt_kz(nota.valor)} KZ
  Motivo: {nota.motivo}
  Data: {nota.data.strftime('%d/%m/%Y')}
  Estado: {nota.estado}

Atenciosamente,
Equipa SICDOA
"""

        html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <h2 style="color: #137fec;">Nota de Débito</h2>
            <p>Prezado(a) <strong>{_safe(cliente.nome)}</strong>,</p>
            <p>Segue em anexo a Nota de Débito com os seguintes detalhes:</p>
            <table style="width: 100%; max-width: 600px; border-collapse: collapse; margin-top: 15px;">
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Número:</td>
                    <td style="padding: 10px;">{nota.numero_nota}</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Factura Relacionada:</td>
                    <td style="padding: 10px;">{nota.factura_relacionada.numero_factura}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Valor Debitado:</td>
                    <td style="padding: 10px; font-weight: bold; color: #1a1a1a;">{fmt_kz(nota.valor)} KZ</td>
                </tr>
                <tr style="border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Motivo:</td>
                    <td style="padding: 10px;">{_safe(nota.motivo)}</td>
                </tr>
                <tr style="background-color: #f8fafc; border-bottom: 1px solid #e2e8f0;">
                    <td style="padding: 10px; font-weight: bold; color: #475569;">Data:</td>
                    <td style="padding: 10px;">{nota.data.strftime('%d/%m/%Y')}</td>
                </tr>
            </table>
            <p style="margin-top: 25px;">Atenciosamente,<br><strong>Equipa SICDOA</strong></p>
        </body>
        </html>
        """

        _enviar(assunto, texto, html, cliente.email, anexos=anexos)
        messages.success(request, f'Nota de Débito {nota.numero_nota} enviada por e-mail para {cliente.email} com sucesso.')
    except Exception as e:
        messages.error(request, 'Erro ao enviar e-mail. Tente novamente mais tarde.')

    return redirect('financeiro:nota_debito_detalhe', pk=pk)






# ────────────────────────────────────────────────────────────────────────────────
# APIs para Auto-preenchimento de Requisição de Fundos
# ────────────────────────────────────────────────────────────────────────────────

@requer_sessao_ativa
@require_http_methods(["GET"])
def api_dados_usuario_banca(request):
    """API: Retorna dados da banca/filial do usuário logado para auto-preenchimento"""
    try:
        banca_id = request.session.get('banca_id')
        filial_id = request.session.get('colaborador_filial_id')

        if not banca_id:
            from rh.models import Colaborador as _Col
            tipo = request.session.get('tipo_usuario', '')
            if tipo == 'colaborador':
                cid = request.session.get('colaborador_id')
                col = _Col.objects.select_related('banca', 'filial').filter(pk=cid).first()
            else:
                uid = request.session.get('usuario_id')
                col = _Col.objects.select_related('banca', 'filial').filter(usuario_id=uid).first()
            if col and col.banca_id:
                banca_id = col.banca_id
                request.session['banca_id'] = banca_id
                if col.filial_id:
                    filial_id = col.filial_id
                    request.session['colaborador_filial_id'] = filial_id

        if not banca_id:
            return JsonResponse({'success': False, 'error': 'Usuário não tem banca associada'})

        from rh.models import Banca, FilialBanca

        try:
            banca = Banca.objects.get(id=banca_id)
            banca_data = {
                'id': banca.id,
                'nome': banca.nome,
                'nif': banca.nif,
                'licenca_cdoa': banca.licenca_cdoa,
                'endereco': banca.endereco,
                'telefone': banca.telefone,
                'email': banca.email,
            }
        except Banca.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Banca não encontrada'})

        filial_data = None
        if filial_id:
            try:
                filial = FilialBanca.objects.get(id=filial_id, banca=banca)
                filial_data = {
                    'id': filial.id,
                    'nome': filial.provincia,
                    'provincia': filial.provincia,
                }
            except FilialBanca.DoesNotExist:
                pass

        return JsonResponse({
            'success': True,
            'banca': banca_data,
            'filial': filial_data
        })

    except Exception as e:
        logger.exception('api_dados_usuario_banca erro')
        return JsonResponse({'success': False, 'error': 'Erro interno. Tente novamente.'})


@requer_sessao_ativa
@require_http_methods(["GET"])
def api_dados_cliente(request):
    """API: Retorna dados do cliente para auto-preenchimento"""
    try:
        cliente_id = request.GET.get('cliente_id')
        if not cliente_id:
            return JsonResponse({'success': False, 'error': 'ID do cliente é obrigatório'})
        
        # Verificar permissões
        cliente = None
        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                try:
                    cliente = Cliente.objects.get(id=cliente_id, banca_id=banca_id)
                except Cliente.DoesNotExist:
                    return JsonResponse({'success': False, 'error': 'Cliente não encontrado'})
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                if usuario_id:
                    try:
                        cliente = Cliente.objects.get(id=cliente_id, banca__usuario_id=usuario_id)
                    except Cliente.DoesNotExist:
                        try:
                            cliente = Cliente.objects.get(id=cliente_id, usuario_id=usuario_id)
                        except Cliente.DoesNotExist:
                            return JsonResponse({'success': False, 'error': 'Cliente não encontrado'})
                else:
                    return JsonResponse({'success': False, 'error': 'Cliente não encontrado'})
        else:
            try:
                cliente = Cliente.objects.get(id=cliente_id)
            except Cliente.DoesNotExist:
                return JsonResponse({'success': False, 'error': 'Cliente não encontrado'})
        
        return JsonResponse({
            'success': True,
            'cliente': {
                'id': cliente.id,
                'nome': cliente.nome,
                'nif': cliente.nif,
                'email': cliente.email,
                'telefone': cliente.telefone,
                'localizacao': cliente.localizacao,
            }
        })
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': 'Erro interno. Tente novamente.'})


@requer_sessao_ativa
@require_http_methods(["GET"])
def api_buscar_cliente(request):
    """API: Busca clientes por NIF ou nome para autocomplete"""
    try:
        q = request.GET.get('q', '').strip()
        qs = Cliente.objects.filter(ativo=True)
        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                qs = qs.filter(banca_id=banca_id)
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                if usuario_id:
                    qs_banca = qs.filter(banca__usuario_id=usuario_id)
                    if not qs_banca.exists():
                        qs_banca = qs.filter(usuario_id=usuario_id)
                    qs = qs_banca

        if len(q) < 1:
            qs = qs.order_by('nome')[:20]
            clientes = [
                {'value': c.id, 'label': f'{c.nif} - {c.nome}', 'nome': c.nome, 'nif': c.nif}
                for c in qs
            ]
            return JsonResponse({'success': True, 'clientes': clientes})

        from django.db.models import Q
        qs = qs.filter(
            Q(nif__icontains=q) | Q(nome__icontains=q)
        ).order_by('nome')[:20]

        clientes = [
            {'value': c.id, 'label': f'{c.nif} - {c.nome}', 'nome': c.nome, 'nif': c.nif}
            for c in qs
        ]
        return JsonResponse({'success': True, 'clientes': clientes})
    except Exception as e:
        logger.exception("Erro ao buscar clientes")
        return JsonResponse({'success': False, 'error': 'Erro interno.'})


@requer_sessao_ativa
@require_http_methods(["GET"])
def api_processos_cliente(request):
    """API: Retorna processos aduaneiros do cliente selecionado com filtro robusto"""
    try:
        cliente_id = request.GET.get('cliente_id')
        if not cliente_id:
            return JsonResponse({'success': False, 'error': 'ID do cliente é obrigatório'})
        
        try:
            cliente = Cliente.objects.get(id=cliente_id)
        except Cliente.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Cliente não encontrado'})
        
        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                if cliente.banca_id and cliente.banca_id != banca_id:
                    return JsonResponse({
                        'success': False, 
                        'error': 'Você não tem permissão para ver processos deste cliente'
                    })
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                if usuario_id:
                    owns_via_banca = cliente.banca and cliente.banca.usuario_id == usuario_id
                    owns_via_usuario = cliente.usuario_id == usuario_id
                    if not owns_via_banca and not owns_via_usuario:
                        return JsonResponse({
                            'success': False, 
                            'error': 'Você não tem permissão para ver processos deste cliente'
                        })
        
        filtro = {}
        if cliente.nif:
            filtro['nif_declarante__iexact'] = cliente.nif
        else:
            filtro['exportador_nome__iexact'] = cliente.nome
        filtro['status'] = 'Submetida'
        
        filtro_du = None
        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                filtro['banca_id'] = banca_id
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                if usuario_id:
                    filtro_du = Q(banca__usuario_id=usuario_id) | Q(usuario_id=usuario_id)
        
        # ┌─ Buscar processos com os filtros ─────────────────────────────────┐
        processos_qs = DeclaracaoUnica.objects.filter(**filtro)
        if filtro_du is not None:
            processos_qs = processos_qs.filter(filtro_du)
        processos_qs = processos_qs.values(
            'id', 'numero_du', 'ref_despachante', 'exportador_nome', 
            'status', 'created_at'
        ).order_by('-created_at')[:50]  # Últimos 50 processos
        
        processos_list = list(processos_qs)
        
        return JsonResponse({
            'success': True,
            'processos': processos_list,
            'cliente_nome': cliente.nome,
            'total_encontrados': len(processos_list)
        })
        
    except Exception as e:
        logger.exception("Erro ao carregar processos")
        return JsonResponse({
            'success': False, 
            'error': 'Erro ao carregar processos.'
        })


@requer_sessao_ativa
@require_http_methods(["GET"])
def api_dados_processo(request):
    """API: Retorna dados completos do processo aduaneiro com mapeamento correcto dos campos de carga"""
    try:
        processo_id = request.GET.get('processo_id')
        if not processo_id:
            return JsonResponse({'success': False, 'error': 'ID do processo é obrigatório'})
        
        filtro = {'id': processo_id}
        filtro_du = None
        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                filtro['banca_id'] = banca_id
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                if usuario_id:
                    filtro_du = Q(banca__usuario_id=usuario_id) | Q(usuario_id=usuario_id)
        
        try:
            processo_qs = DeclaracaoUnica.objects.filter(**filtro)
            if filtro_du is not None:
                processo_qs = processo_qs.filter(filtro_du)
            processo = processo_qs.get()
            
            # Extrair dados_json
            dados_dict = {}
            if hasattr(processo, 'dados_json') and processo.dados_json:
                try:
                    import json
                    dados_dict = json.loads(processo.dados_json)
                except (json.JSONDecodeError, TypeError):
                    dados_dict = {}
            
            # Extrair adições da dados_json
            adicoes = dados_dict.get('adicoes') or []
            primeira_adicao = adicoes[0] if adicoes else {}
            
            # Helper: valor de dados_json com fallback para modelo
            def _val(json_key, model_attr=None, default=''):
                v = dados_dict.get(json_key)
                if v not in (None, '', 0):
                    return str(v).strip()
                if model_attr:
                    m = getattr(processo, model_attr, None)
                    if m not in (None, '', 0):
                        return str(m).strip()
                return default
            
            # Helper: extrair valor da primeira adição
            def _ad(val_key, default=''):
                v = primeira_adicao.get(val_key)
                if v not in (None, '', 0):
                    return str(v).strip()
                return default
            
            # Somar pesos de todas as adições
            peso_bruto_total = 0
            peso_liquido_total = 0
            for ad in adicoes:
                try:
                    peso_bruto_total += float(ad.get('peso_bruto', 0) or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    peso_liquido_total += float(ad.get('peso_liquido', 0) or 0)
                except (TypeError, ValueError):
                    pass
            # Fallback para modelo se soma for zero
            if peso_bruto_total == 0 and processo.peso_bruto:
                peso_bruto_total = float(processo.peso_bruto)
            if peso_liquido_total == 0 and processo.peso_liquido:
                peso_liquido_total = float(processo.peso_liquido)
            
            # Construir descrição concatenada de todas as adições
            descricoes = []
            for ad in adicoes:
                d = ad.get('descricao_mercadoria', '').strip()
                if d:
                    descricoes.append(d)
            descricao_final = ' | '.join(descricoes) if descricoes else ''
            if not descricao_final and processo.descricao_mercadoria:
                descricao_final = processo.descricao_mercadoria
            
            # Construir quantidade_volumes a partir da primeira adição
            qtd_volumes = ''
            nv = primeira_adicao.get('numero_volume', '').strip()
            tv = primeira_adicao.get('tipo_volume', '').strip()
            if nv or tv:
                qtd_volumes = f'{nv} {tv}'.strip()
            if not qtd_volumes:
                qtd_volumes = _val('quantidade_volumes', 'quantidade')
            
            # País de origem: da primeira adição (fallback modelo)
            pais_origem = _ad('pais_origem')
            if not pais_origem and processo.pais_origem:
                pais_origem = str(processo.pais_origem).strip()
            
            # Helper para combinar porto + país
            def _combinar_porto_pais(porto_key, pais_val):
                porto_val = _val(porto_key) or ''
                if porto_val and pais_val:
                    return f'{porto_val} / {pais_val}'
                return porto_val or pais_val or ''
            
            # ┌─ Construir resposta ─────────────────────────────────────────┐
            return JsonResponse({
                'success': True,
                'processo': {
                    'id': processo.id,
                    'numero_du': _val('numero_du', 'numero_du'),
                    'ref_despachante': _val('ref_despachante', 'ref_despachante'),
                    'regime_aduaneiro': _val('regime_aduaneiro', 'regime_aduaneiro'),
                    'exportador_nome': _val('exportador_nome', 'exportador_nome'),
                    'destinatario_nome': _val('destinatario_nome', 'destinatario_nome'),
                    'status': processo.status or 'Rascunho',
                    
                    # Dados da carga — mapeamento correcto do formulário DU
                    'numero_bl_awb': _ad('documento_precedente'),  # DU: Documento Precedente (Campo 40, 1ª adição)
                    'meio_transporte': _val('transporte_identidade', 'meio_transporte'),  # DU: "Identidade Meio Transporte"
                    'origem': _combinar_porto_pais('porto_embarque', pais_origem),  # DU: porto + país de origem
                    'destino': _combinar_porto_pais('porto_desembarque', dados_dict.get('pais_destino_campo53', '')),  # DU: porto + país destino automático
                    'mercadoria_descricao': descricao_final,  # Concatena descrições das adições
                    'peso_bruto_kg': str(peso_bruto_total) if peso_bruto_total > 0 else '',
                    'peso_liquido_kg': str(peso_liquido_total) if peso_liquido_total > 0 else '',
                    'cbm_metros_cubicos': _val('cbm_metros_cubicos'),  # Sem equivalente directo na DU
                    'quantidade_volumes': qtd_volumes,
                    'valor_cif': str(processo.valor_cif) if processo.valor_cif else '',
                    
                    # Dados bancários
                    'nome_banco': _val('nome_banco', 'nome_banco'),
                    'termo_pagamento': _val('termo_pagamento', 'termo_pagamento'),
                    
                    # Dados adicionais
                    'valor_fob': str(processo.valor_fob) if processo.valor_fob else '',
                    'valor_frete': str(processo.valor_frete) if processo.valor_frete else '',
                    'valor_seguro': str(processo.valor_seguro) if processo.valor_seguro else '',
                    'total_geral': str(processo.total_geral) if processo.total_geral else '',
                    
                    # Moeda e câmbio usados na DU (moeda_fob / cambio_fob)
                    'moeda_du': _val('moeda_fob'),
                    'cambio_du': _val('cambio_fob'),
                    
                    '_dados_json': dados_dict,
                }
            })
            
        except DeclaracaoUnica.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Processo não encontrado ou sem permissão de acesso'})
        
    except Exception as e:
        logger.exception("Erro ao carregar dados")
        return JsonResponse({'success': False, 'error': 'Erro ao carregar dados.'})


@requer_sessao_ativa
@require_http_methods(["GET"])
def api_facturas_por_cliente(request):
    """API: Retorna facturas de um cliente para filtrar dropdown de NC/ND/Recibos.
    Parametro opcional: apenas_nao_pagas=1 — filtra apenas facturas nao totalmente pagas."""
    try:
        cliente_id = request.GET.get('cliente_id')
        if not cliente_id:
            return JsonResponse({'success': True, 'facturas': []})

        try:
            cliente_id = int(cliente_id)
        except (ValueError, TypeError):
            return JsonResponse({'success': True, 'facturas': []})

        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                cliente_existe = Cliente.objects.filter(id=cliente_id, banca_id=banca_id).exists()
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                cliente_existe = Cliente.objects.filter(
                    id=cliente_id
                ).filter(Q(banca__usuario_id=usuario_id) | Q(usuario_id=usuario_id)).exists() if usuario_id else False
            if not cliente_existe:
                return JsonResponse({'success': True, 'facturas': []})

        qs = FacturaCliente.objects.filter(cliente_id=cliente_id).exclude(estado='Cancelada')

        apenas_nao_pagas = request.GET.get('apenas_nao_pagas') in ('1', 'true', 'True')
        if apenas_nao_pagas:
            qs = qs.filter(estado__in=['Pendente', 'Parcialmente Paga'])

        facturas = qs.order_by('-data_emissao').values('id', 'numero_factura', 'valor_total', 'valor_pago', 'estado')
        return JsonResponse({
            'success': True,
            'facturas': list(facturas)
        })

    except Exception as e:
        logger.exception("Erro ao buscar facturas por cliente")
        return JsonResponse({'success': False, 'error': 'Erro ao carregar facturas.'})


def api_requisicoes_por_cliente(request):
    """API: Retorna requisições de fundo de um cliente para dropdown da fatura eletrónica.
    Parametro: cliente_id
    """
    try:
        cliente_id = request.GET.get('cliente_id')
        if not cliente_id:
            return JsonResponse({'success': True, 'requisicoes': []})

        try:
            cliente_id = int(cliente_id)
        except (ValueError, TypeError):
            return JsonResponse({'success': True, 'requisicoes': []})

        if not _tem_acesso_global(request):
            banca_id = request.session.get('banca_id')
            if banca_id:
                cliente_existe = Cliente.objects.filter(id=cliente_id, banca_id=banca_id).exists()
            else:
                usuario_id = request.session.get('banca_usuario_id') or request.session.get('usuario_id')
                cliente_existe = Cliente.objects.filter(
                    id=cliente_id
                ).filter(Q(banca__usuario_id=usuario_id) | Q(usuario_id=usuario_id)).exists() if usuario_id else False
            if not cliente_existe:
                return JsonResponse({'success': True, 'requisicoes': []})

        qs = (RequisicaoFundo.objects
              .filter(cliente_id=cliente_id)
              .exclude(estado='Cancelada')
              .order_by('-data_emissao')
              .values('id', 'numero_requisicao', 'total_geral', 'estado'))

        return JsonResponse({
            'success': True,
            'requisicoes': list(qs)
        })

    except Exception as e:
        logger.exception("Erro ao buscar requisições por cliente")
        return JsonResponse({'success': False, 'error': 'Erro ao carregar requisições.'})

