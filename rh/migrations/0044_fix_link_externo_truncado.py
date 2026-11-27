# Repara valores truncados/inválidos em `rh_vagas.link_externo`.
#
# Contexto: a coluna é `char(32)` (MySQL) e o ORM espera um hex de 32 chars.
# Alguns registos foram gravados com a forma canónica COM hífenes (36 chars),
# que o MySQL truncou para 32 chars — ex.: "1d18405e-b6c9-4050-87c3-571cef4e".
# Ao ler, o ORM rebenta com ValueError ("badly formed hexadecimal UUID string").
#
# A migração rh/0043 não os apanhou (já registada como aplicada). Esta é
# idempotente e só substitui valores que não são UUID válidos.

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
        novo = uuid.uuid4().hex
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE rh_vagas SET link_externo = %s WHERE id = %s",
                [novo, vaga_id],
            )


class Migration(migrations.Migration):

    dependencies = [
        ('rh', '0043_fix_link_externo_invalido'),
    ]

    operations = [
        migrations.RunPython(reparar_link_externo, migrations.RunPython.noop),
    ]
