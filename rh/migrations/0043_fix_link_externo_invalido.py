# Repara valores inválidos de rh_vagas.link_externo.
#
# Contexto: o campo `link_externo` (UUIDField) foi adicionado na migração
# 0005_add_link_externo_to_vaga. Em bases de dados antigas ficaram registos
# com um valor não-UUID (ex.: string vazia), o que faz o Django rebentar com
# `ValueError: badly formed hexadecimal UUID string` ao ler a linha
# (django/db/backends/mysql/operations.py -> convert_uuidfield_value).
#
# Esta migração atribui um UUID válido a qualquer registo corrompido.
# É idempotente e usa SQL bruto (o ORM aplicaria o conversor e falharia).

import uuid

from django.db import migrations


def _uuid_valido(valor):
    if valor is None:
        return False
    try:
        uuid.UUID(str(valor))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def reparar_link_externo(apps, schema_editor):
    conn = schema_editor.connection
    with conn.cursor() as cur:
        cur.execute("SELECT id, link_externo FROM rh_vagas")
        linhas = cur.fetchall()
    for vaga_id, valor in linhas:
        if _uuid_valido(valor):
            continue
        novo = uuid.uuid4().hex  # 32 caracteres hexadecimais, sem hífenes
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE rh_vagas SET link_externo = %s WHERE id = %s",
                [novo, vaga_id],
            )


class Migration(migrations.Migration):

    dependencies = [
        ('rh', '0042_add_assinatura_bancacentral'),
    ]

    operations = [
        migrations.RunPython(reparar_link_externo, migrations.RunPython.noop),
    ]
