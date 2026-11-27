# Repara valores inválidos em `vagas_institucionais.link_externo`.
#
# Contexto: `link_externo` é um UUIDField. Em produção, o MySQL aceita gravar
# strings que não são UUID válidos; o ORM rebenta depois com
# "badly formed hexadecimal UUID string" (ValueError) ao instanciar o modelo.
# O mesmo problema ocorreu em `rh_vagas.link_externo` (migração rh/0043).
#
# Esta migração é idempotente: usa SQL bruto (contorna o conversor UUID do ORM)
# e só substitui valores que não são UUID válidos.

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
        cur.execute("SELECT id, link_externo FROM vagas_institucionais")
        linhas = cur.fetchall()
    for vaga_id, valor in linhas:
        if _uuid_valido(valor):
            continue
        novo = uuid.uuid4().hex
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE vagas_institucionais SET link_externo = %s WHERE id = %s",
                [novo, vaga_id],
            )


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0046_alter_usuario_papel'),
    ]

    operations = [
        migrations.RunPython(reparar_link_externo, migrations.RunPython.noop),
    ]
