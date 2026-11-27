# Repara registos de `rh_vagas.link_externo` que ficaram corrompidos DEPOIS de
# a migração rh/0044 ter sido aplicada (ex.: vagas criadas no intervalo em que o
# ORM ainda gravava a forma com hífenes, truncada para char(32)).
#
# Corre depois de rh/0045 (AlterField -> HexUUIDField), garantindo que a partir
# daqui o ORM grava sempre hex de 32 caracteres. Idempotente: só substitui
# valores que não são UUID válidos, via SQL bruto (contorna o conversor do ORM).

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
        ('rh', '0045_alter_vaga_link_externo'),
    ]

    operations = [
        migrations.RunPython(reparar_link_externo, migrations.RunPython.noop),
    ]
