# Repara registos de `vagas_institucionais.link_externo` corrompidos depois de
# users/0047. Análogo a rh/0046. Corre após users/0048 (AlterField ->
# HexUUIDField). Idempotente, SQL bruto.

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
        ('users', '0048_alter_vagainstitucional_link_externo'),
    ]

    operations = [
        migrations.RunPython(reparar_link_externo, migrations.RunPython.noop),
    ]
