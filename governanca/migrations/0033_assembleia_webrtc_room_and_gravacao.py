# Migração: LiveKit → WebRTC (renomeia livekit_room) e campos de gravação de streaming
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0001_initial"),
        ("governanca", "0032_alter_artigodocumento_ordem_and_more"),
    ]

    operations = [
        migrations.RenameField(
            model_name="assembleia",
            old_name="livekit_room",
            new_name="webrtc_room",
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Sem gravação"),
                    ("Gravando", "Gravando"),
                    ("Processando", "Processando"),
                    ("Disponivel", "Disponível"),
                    ("Erro", "Erro"),
                ],
                db_index=True,
                default="",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_storage_key",
            field=models.CharField(blank=True, default="", max_length=500),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_url",
            field=models.CharField(blank=True, default="", max_length=700),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_duracao",
            field=models.IntegerField(blank=True, help_text="Duração em segundos", null=True),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_tamanho",
            field=models.BigIntegerField(blank=True, help_text="Tamanho em bytes", null=True),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_iniciada_em",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_concluida_em",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="assembleia",
            name="gravacao_por",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="gravacoes_assembleia",
                to="users.usuario",
            ),
        ),
    ]
