"""TEMPORÁRIO — diagnóstico do erro 500 em /rh/recrutamento/.
Este ficheiro e a sua rota em sicdoa/urls.py devem ser REMOVIDOS após o diagnóstico.
"""
import time
import traceback

from django.http import JsonResponse

_DIAG_KEY = "diag-7f4c9a21b8e3"


def diag_recrutamento(request):
    if request.GET.get("k") != _DIAG_KEY:
        return JsonResponse({"ok": False}, status=404)

    out = {}

    # 1) SHA do código em execução no servidor
    try:
        import os
        import subprocess
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out["git_head"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=base,
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
    except Exception as e:
        out["git_head_err"] = repr(e)

    # 2) Migrações por aplicar
    try:
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ex = MigrationExecutor(connection)
        out["unapplied"] = ["%s.%s" % (a, n) for a, n in ex.migration_plan(ex.loader.graph.leaf_nodes())]
    except Exception:
        out["unapplied_traceback"] = traceback.format_exc()

    # 3) Colunas das tabelas envolvidas no recrutamento
    try:
        from django.db import connection
        with connection.cursor() as c:
            c.execute("SHOW COLUMNS FROM rh_vagas")
            out["rh_vagas_cols"] = [r[0] for r in c.fetchall()]
            c.execute("SHOW COLUMNS FROM rh_candidaturas")
            out["rh_candidaturas_cols"] = [r[0] for r in c.fetchall()]
    except Exception:
        out["cols_traceback"] = traceback.format_exc()

    # 3b) Registos com link_externo inválido (causa do 500)
    try:
        import uuid as _uuid
        from django.db import connection
        invalidos = []
        with connection.cursor() as c:
            c.execute("SELECT id, titulo, link_externo FROM rh_vagas")
            for rid, titulo, valor in c.fetchall():
                try:
                    _uuid.UUID(str(valor))
                except Exception:
                    invalidos.append({"id": rid, "titulo": titulo, "valor": repr(valor)})
        out["link_externo_invalidos"] = invalidos
    except Exception:
        out["link_externo_traceback"] = traceback.format_exc()

    # 4) Reproduzir a view vagas_view para cada utilizador/colaborador
    from django.contrib.sessions.backends.db import SessionStore
    from django.test import RequestFactory
    from users.models import Usuario
    from rh.models import Colaborador
    from rh.views import vagas_view

    def call_view(sess):
        try:
            rf = RequestFactory()
            req = rf.get("/rh/recrutamento/")
            req.session = SessionStore()
            req.session.update(sess)
            req.session["login_time"] = time.time()
            req.session.save()
            r = vagas_view(req)
            return {"status": getattr(r, "status_code", None)}
        except Exception:
            return {"traceback": traceback.format_exc()}

    results = {}
    for u in Usuario.objects.all()[:50]:
        results["user:%s" % u.id] = call_view({
            "usuario_id": u.id,
            "tipo_usuario": "usuario",
            "usuario": {"nome": getattr(u, "nome", ""), "papel": getattr(u, "papel", "") or "",
                        "papel_display": getattr(u, "papel_display", "") or ""},
        })
    for col in Colaborador.objects.all()[:50]:
        results["col:%s" % col.id] = call_view({
            "usuario_id": getattr(col, "usuario_id", None) or 1,
            "colaborador_id": col.id,
            "tipo_usuario": "colaborador",
            "usuario": {"nome": getattr(col, "nome", ""), "papel": "Colaborador",
                        "papel_display": "Colaborador"},
        })
    out["view_results"] = results
    return JsonResponse(out, json_dumps_params={"indent": 2})
