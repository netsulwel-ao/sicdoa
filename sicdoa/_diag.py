"""TEMPORÁRIO — diagnóstico de erros 500 nas áreas do RH.

Vertentes:
  1. Varrimento de TODAS as colunas UUID (as que rebentam o ORM em MySQL com
     "badly formed hexadecimal UUID string" quando contêm valores inválidos).
  2. Teste das principais rotas do RH com os vários perfis (utilizadores e
     colaboradores), devolvendo os erros reais das que falham.
  3. (?obj=1) Varrimento de objetos de cada modelo do RH (str() de cada linha),
     para apanhar dados corrompidos que rebentam a renderização.

Parâmetros (todos opcionais, além de ?k=):
  ?s=user:7,col:2   testa apenas estas sessões
  ?all=1            testa todas as sessões (default: 4)
  ?max=N            limita o nº de sessões no modo default
  ?rota=rh_vagas    testa apenas esta(s) rota(s) (?rota=a,b,c)
  ?full=1           inclui o traceback completo (default: mensagem curta)
  ?criar=1          cria/apaga uma Vaga de teste e mostra o valor cru gravado
  ?obj=1            varrimento de objetos dos modelos RH

Este ficheiro e a sua rota em sicdoa/urls.py devem ser REMOVIDOS após o diagnóstico.
"""
import queue
import threading
import time
import traceback
import uuid

from django.http import JsonResponse

_DIAG_KEY = "diag-7f4c9a21b8e3"

# Tempo máximo (segundos) por rota antes de a considerar bloqueada (hang).
_TIMEOUT_ROTA = 5
# Orçamento total (segundos) do teste de rotas por pedido — garante que o
# pedido devolve sempre (evita 504 e não deixa o worker preso).
_ORCAMENTO_TOTAL = 25


def _com_timeout(fn, timeout):
    """Executa fn() numa thread daemon com timeout. Devolve (tipo, valor):
    ('ok', resultado) | ('err', (exceção, traceback_str)) | ('timeout', None)."""
    q = queue.Queue()

    def run():
        try:
            q.put(("ok", fn()))
        except Exception as e:  # noqa: BLE001
            q.put(("err", (e, traceback.format_exc())))

    t = threading.Thread(target=run, daemon=True)
    t.start()
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return ("timeout", None)

# Rotas RH "de topo" (listagens/dashboards) que o utilizador navega.
# Apenas rotas sem parâmetros obrigatórios no URL.
_ROTAS = [
    # Banca / Filiais
    'rh_banca', 'rh_banca_detalhe',
    # Colaboradores
    'rh_colaboradores', 'rh_colaborador_novo',
    # Salários / Subsídios
    'rh_salarios', 'rh_subsidios',
    # Recrutamento
    'rh_vagas', 'rh_vaga_nova',
    # Presenças / Férias
    'rh_presencas', 'rh_ferias',
    # Cargos / Permissões / Avaliações
    'rh_cargos_lista', 'gestor_permissoes', 'rh_avaliacoes',
    # RH Institucional
    'rh_inst_dashboard', 'rh_inst_subsidios', 'rh_inst_salarios',
    'rh_inst_vagas', 'rh_inst_presencas', 'rh_inst_ferias', 'rh_inst_avaliacoes',
    # Administração
    'rh_admin_colaboradores_inst', 'rh_admin_presencas_inst',
    'rh_admin_ferias_inst', 'rh_admin_avaliacoes_inst', 'rh_admin_salarios_inst',
    'admin_despachantes', 'admin_bancas',
    # Banca Central
    'rh_banca_central', 'rh_banca_central_detalhe',
    # Formulários (novo / registar / pedir / editar)
    'rh_banca_criar', 'rh_banca_editar', 'rh_filial_nova',
    'rh_cargo_novo', 'rh_salario_novo', 'rh_subsidio_novo',
    'rh_presenca_registar', 'rh_presenca_aprovar_massa', 'rh_ferias_pedir',
    'rh_ciclo_novo', 'rh_banca_central_criar', 'rh_banca_central_editar',
    'admin_despachante_novo',
    'rh_inst_subsidio_novo', 'rh_inst_salario_novo', 'rh_inst_vaga_nova',
    'rh_inst_presenca_registar', 'rh_inst_ciclo_novo',
    # Portal do Colaborador (páginas RH acessíveis ao colaborador)
    'dashboard_colaborador', 'colaborador_perfil', 'colaborador_documentos',
    'colaborador_presenca', 'colaborador_processo_salarial', 'colaborador_salario',
    'colaborador_historico_salarial', 'colaborador_ferias', 'colaborador_buscar',
    'meu_perfil',
]

# Rotas de detalhe (exigem um PK no URL). O diag descobre o primeiro objeto de
# cada modelo e constrói o URL. Formato: (rota, app, modelo, nome_do_kwarg).
_ROTAS_DETALHE = [
    ('rh_colaborador_detalhe', 'rh', 'Colaborador', 'pk'),
    ('rh_colaborador_editar', 'rh', 'Colaborador', 'pk'),
    ('rh_vaga_editar', 'rh', 'Vaga', 'pk'),
    ('rh_candidaturas', 'rh', 'Vaga', 'vaga_pk'),
    ('rh_candidatura_detalhe', 'rh', 'Candidatura', 'pk'),
    ('rh_integracao_detalhe', 'rh', 'PlanoIntegracao', 'pk'),
    ('rh_avaliacao_detalhe', 'rh', 'Avaliacao', 'col_pk'),
    ('rh_salario_detalhe', 'rh', 'ProcessamentoSalarial', 'pk'),
    ('rh_filial_detalhe', 'rh', 'FilialBanca', 'pk'),
    ('admin_banca_detalhe', 'rh', 'Banca', 'banca_id'),
    ('admin_despachante_detalhe', 'users', 'Usuario', 'usuario_id'),
    ('rh_inst_vaga_editar', 'users', 'VagaInstitucional', 'pk'),
    ('rh_inst_candidaturas', 'users', 'VagaInstitucional', 'vaga_pk'),
    ('rh_inst_candidatura_detalhe', 'users', 'CandidaturaInstitucional', 'pk'),
    ('rh_inst_salario_detalhe', 'users', 'ProcessamentoSalarialInstitucional', 'pk'),
]

# Modelos do RH cujo str()/render pode rebentar com dados corrompidos.
_MODELOS_RH = [
    'Banca', 'FilialBanca', 'BancaCentral', 'CargoBanca', 'GestorFilial',
    'Colaborador', 'DocumentoColaborador', 'Subsidio', 'SubsidioRecibo',
    'ProcessamentoSalarial', 'ReciboSalarial',
    'Vaga', 'Candidatura', 'Entrevista', 'PlanoIntegracao', 'TarefaIntegracao',
    'RegistoPresenca', 'PedidoFerias', 'HistoricoPresenca',
    'DelegacaoAprovacao', 'NotificacaoRH', 'SaldoFerias',
    'CicloAvaliacao', 'MetricaAvaliacao', 'NotaMetrica', 'Avaliacao',
]


def _git_head():
    try:
        import os
        import subprocess
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=base,
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
    except Exception as e:
        return "erro: %r" % e


def _uuid_valido(valor):
    if valor is None:
        return True  # NULL é aceitável (campos nullable)
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _scan_uuids():
    """Varre todas as colunas UUIDField de todas as tabelas à procura de
    valores que rebentam o ORM (dados corrompidos). Idempotente/read-only."""
    from django.apps import apps
    from django.db import models, connection

    resultado = {}
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if not isinstance(field, models.UUIDField):
                continue
            if not getattr(field, "concrete", False):
                continue
            tabela = model._meta.db_table
            coluna = field.column
            chave = "%s.%s" % (tabela, coluna)
            pk_col = model._meta.pk.column
            try:
                with connection.cursor() as cur:
                    cur.execute('SELECT `%s`, `%s` FROM `%s`' % (pk_col, coluna, tabela))
                    linhas = cur.fetchall()
            except Exception as e:
                resultado[chave] = ["erro a consultar: %r" % e]
                continue
            invalidos = []
            for pk, valor in linhas:
                if not _uuid_valido(valor):
                    invalidos.append({"pk": pk, "valor": repr(valor)})
            if invalidos:
                resultado[chave] = invalidos
    return resultado


def _scan_objetos(limite=200):
    """Instancia e faz str() de cada linha dos modelos do RH, para apanhar
    dados corrompidos que rebentam a renderização. Reporta os que falham."""
    from django.apps import apps

    problemas = {}
    for nome in _MODELOS_RH:
        try:
            model = apps.get_model('rh', nome)
        except LookupError:
            problemas[nome] = "modelo não encontrado"
            continue
        if model is None:
            continue
        try:
            qs = model.objects.all()[:limite]
        except Exception:
            problemas[nome] = "erro no queryset:\n" + traceback.format_exc()
            continue
        erros = []
        for obj in qs:
            try:
                str(obj)
            except Exception as e:
                erros.append({"pk": getattr(obj, "pk", None),
                              "erro": "%s: %s" % (type(e).__name__, e)})
        if erros:
            problemas[nome] = erros
    return problemas


def _modelos_escaneados():
    from django.apps import apps
    from django.db import models
    out = []
    for model in apps.get_models():
        for field in model._meta.get_fields():
            if isinstance(field, models.UUIDField) and getattr(field, "concrete", False):
                out.append("%s.%s" % (model._meta.db_table, field.column))
    return sorted(set(out))


def _db_info():
    """Informação da BD relevante: sql_mode, tipo das colunas UUID e dump
    raw das vagas (para perceber a origem dos valores corrompidos)."""
    from django.db import connection
    out = {}
    out["has_native_uuid_field"] = connection.features.has_native_uuid_field
    try:
        import django as _dj
        from rh.models import Vaga as _Vaga
        out["django_version"] = _dj.get_version()
        _f = _Vaga._meta.get_field("link_externo")
        out["field_class"] = "%s.%s" % (type(_f).__module__, type(_f).__name__)
        out["field_db_type"] = _f.db_type(connection)
        out["get_db_prep_value"] = repr(_f.get_db_prep_value(uuid.uuid4(), connection))
    except Exception:
        out["field_probe_erro"] = traceback.format_exc()
    with connection.cursor() as cur:
        cur.execute("SELECT VERSION()")
        out["version"] = cur.fetchone()[0]
        cur.execute("SELECT @@sql_mode")
        out["sql_mode"] = cur.fetchone()[0]
        cur.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, CHARACTER_MAXIMUM_LENGTH "
            "FROM information_schema.COLUMNS "
            "WHERE COLUMN_NAME='link_externo'"
        )
        out["colunas_link_externo"] = [list(r) for r in cur.fetchall()]
        cur.execute("SHOW CREATE TABLE rh_vagas")
        out["create_rh_vagas"] = cur.fetchone()[1]
        cur.execute(
            "SELECT id, link_externo, CHAR_LENGTH(link_externo), estado, criado_em "
            "FROM rh_vagas ORDER BY id"
        )
        out["rh_vagas_rows"] = [
            {"id": r[0], "valor": r[1], "len": r[2], "estado": r[3], "criado_em": str(r[4])}
            for r in cur.fetchall()
        ]
        try:
            cur.execute(
                "SELECT id, link_externo, CHAR_LENGTH(link_externo), estado "
                "FROM vagas_institucionais ORDER BY id"
            )
            out["vagas_inst_rows"] = [
                {"id": r[0], "valor": r[1], "len": r[2], "estado": r[3]}
                for r in cur.fetchall()
            ]
        except Exception as e:  # noqa: BLE001
            out["vagas_inst_rows"] = "erro: %r" % e
    return out


def _testar_criacao_vaga():
    """Cria uma Vaga via ORM em produção, lê o valor cru gravado e apaga-a.
    Prova empírica de como a aplicação grava `link_externo` em produção."""
    from django.db import connection
    from rh.models import Vaga, Banca

    banca = Banca.objects.first()
    if not banca:
        return {"erro": "sem banca para testar"}
    try:
        v = Vaga.objects.create(banca=banca, titulo="__diag_teste__")
    except Exception:
        return {"erro": traceback.format_exc()}
    vid = v.id
    with connection.cursor() as cur:
        cur.execute("SELECT link_externo FROM rh_vagas WHERE id=%s", [vid])
        raw = cur.fetchone()[0]
    # Testa a página pública com o link acabado de criar (deve dar 200).
    publico = None
    try:
        from django.test import Client
        from django.urls import reverse
        c = Client()
        publico = c.get(
            reverse('vaga_publica', kwargs={'link_uuid': v.link_externo}),
            SERVER_NAME=_host(), secure=True,
        ).status_code
    except Exception as e:  # noqa: BLE001
        publico = "erro: %r" % e
    with connection.cursor() as cur:
        cur.execute("DELETE FROM rh_vagas WHERE id=%s", [vid])
    return {"id_teste": vid, "raw": raw, "len": len(raw) if raw else None, "publico": publico}


def _sessoes():
    """Lista de (rótulo, dict_de_sessão) para todos os utilizadores e colaboradores."""
    from users.models import Usuario
    from rh.models import Colaborador

    out = []
    for u in Usuario.objects.all()[:80]:
        out.append(("user:%s" % u.id, {
            "usuario_id": u.id,
            "tipo_usuario": "usuario",
            "usuario": {
                "nome": getattr(u, "nome", ""),
                "papel": getattr(u, "papel", "") or "",
                "papel_display": getattr(u, "papel_display", "") or "",
            },
        }))
    for col in Colaborador.objects.all()[:80]:
        out.append(("col:%s" % col.id, {
            "usuario_id": getattr(col, "usuario_id", None) or 1,
            "colaborador_id": col.id,
            "tipo_usuario": "colaborador",
            "usuario": {"nome": getattr(col, "nome", ""), "papel": "Colaborador",
                        "papel_display": "Colaborador"},
        }))
    return out


def _host():
    """Devolve um host válido em ALLOWED_HOSTS (para o test Client)."""
    from django.conf import settings
    hosts = [h for h in getattr(settings, "ALLOWED_HOSTS", []) if h and h != "*"]
    return hosts[0] if hosts else "localhost"


def diag_rh(request):
    if request.GET.get("k") != _DIAG_KEY:
        return JsonResponse({"ok": False}, status=404)

    from django.apps import apps
    from django.conf import settings
    from django.test import Client
    from django.urls import reverse, NoReverseMatch

    host = _host()
    cookie_sessao = settings.SESSION_COOKIE_NAME
    full = request.GET.get("full") == "1"
    rota_filtro = request.GET.get("rota")

    rotas = _ROTAS
    if rota_filtro:
        pedidas = [r.strip() for r in rota_filtro.split(",") if r.strip()]
        rotas = [r for r in _ROTAS if r in pedidas] or pedidas

    def _executar(caminho, sess):
        """Executa UMA rota com a sessão dada (corre numa thread própria)."""
        from django.db import connections
        try:
            c = Client()
            s = c.session
            s.update(sess)
            s["login_time"] = time.time()
            s.save()
            c.cookies[cookie_sessao] = s.session_key
            # secure=True evita o 301 do SECURE_SSL_REDIRECT (produção).
            return c.get(caminho, SERVER_NAME=host, secure=True).status_code
        finally:
            # Fecha as ligações desta thread (evita esgotar max_connections).
            for conn in connections.all():
                conn.close()

    # Sessão -> banca (para escolher objetos de detalhe dentro do escopo).
    def _banca_da_sessao(sess):
        from rh.models import Banca, Colaborador
        if sess.get("tipo_usuario") == "colaborador":
            cid = sess.get("colaborador_id")
            if not cid:
                return None
            col = Colaborador.objects.filter(pk=cid).select_related("banca").first()
            return col.banca if col else None
        uid = sess.get("usuario_id")
        if uid:
            return Banca.objects.filter(usuario_id=uid, ativa=True).first()
        return None

    # (nome, caminho) das rotas de detalhe com um objeto DENTRO da banca da sessão.
    def _detalhes_da_sessao(sess):
        banca = _banca_da_sessao(sess)
        out = []
        for nome, app, modelo, kwarg in _ROTAS_DETALHE:
            if rota_filtro and nome not in rotas:
                continue
            try:
                model = apps.get_model(app, modelo)
            except LookupError:
                continue
            qs = model.objects.all()
            campos = {f.name for f in model._meta.get_fields()}
            if banca is not None and "banca" in campos:
                qs = qs.filter(banca=banca)
            obj = qs.order_by("pk").first()
            if obj is None:
                continue
            try:
                out.append((nome, reverse(nome, kwargs={kwarg: obj.pk})))
            except NoReverseMatch:
                continue
        return out

    def testar_sessao(sess):
        """Testa as rotas com uma sessão, devolvendo (ok, problemas, codigos)."""
        ok, probs, codigos = [], {}, {}
        inicio = time.time()

        def _uma(nome, caminho):
            if time.time() - inicio > _ORCAMENTO_TOTAL:
                probs[nome] = "SKIP (prazo total de %ds excedido)" % _ORCAMENTO_TOTAL
                return
            tipo, val = _com_timeout(lambda: _executar(caminho, sess), _TIMEOUT_ROTA)
            if tipo == "timeout":
                probs[nome] = "TIMEOUT >%ds (rota bloqueada/hang)" % _TIMEOUT_ROTA
                codigos[nome] = "TIMEOUT"
                return
            if tipo == "err":
                exc, tb = val
                probs[nome] = tb if full else "%s: %s" % (type(exc).__name__, exc)
                codigos[nome] = "EXC"
                return
            code = val
            codigos[nome] = code
            if code == 200:
                ok.append(nome)
            elif code in (301, 302, 303, 307, 308):
                probs[nome] = "REDIR %s" % code
            else:
                probs[nome] = code

        for rota in rotas:
            try:
                caminho = reverse(rota)
            except NoReverseMatch:
                codigos[rota] = "NoReverseMatch"
                continue
            _uma(rota, caminho)
        for nome, caminho in _detalhes_da_sessao(sess):
            _uma(nome, caminho)
        return ok, probs, codigos

    todas = _sessoes()

    # Filtro opcional: ?s=user:7,col:2  (testa apenas estas sessões).
    filtro = request.GET.get("s")
    if filtro:
        alvo = {x.strip() for x in filtro.split(",") if x.strip()}
        todas = [(n, s) for n, s in todas if n in alvo]
    elif request.GET.get("all") == "1":
        pass  # todas
    else:
        # Sem filtro: limita para não sobrecarregar a produção.
        try:
            limite = int(request.GET.get("max", "4"))
        except ValueError:
            limite = 4
        todas = todas[:limite]

    problemas = {}
    ok = {}
    codigos = {}
    for nome_sess, sess in todas:
        _ok, _probs, _cod = testar_sessao(sess)
        if _ok:
            ok[nome_sess] = _ok
        if _probs:
            problemas[nome_sess] = _probs
        codigos[nome_sess] = _cod

    # Varrimento proativo de UUIDs corrompidos.
    uuids_invalidos = _scan_uuids()

    objetos = None
    if request.GET.get("obj") == "1":
        try:
            objetos = _scan_objetos()
        except Exception:
            objetos = {"erro": traceback.format_exc()}

    criar = None
    if request.GET.get("criar") == "1":
        try:
            criar = _testar_criacao_vaga()
        except Exception:
            criar = {"erro": traceback.format_exc()}

    return JsonResponse({
        "git_head": _git_head(),
        "rotas_testadas": rotas,
        "sessoes_disponiveis": [n for n, _ in _sessoes()],
        "testadas": [n for n, _ in todas],
        "uuids_escaneados": _modelos_escaneados(),
        "uuids_invalidos": uuids_invalidos,
        "objetos_problemas": objetos,
        "db_info": _db_info(),
        "teste_criacao_vaga": criar,
        "problemas": problemas,
        "codigos": codigos,
        "ok": ok,
    }, json_dumps_params={"indent": 2})
