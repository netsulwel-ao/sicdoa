import uuid

from django.db import models


class HexUUIDField(models.UUIDField):
    """UUIDField que grava sempre em hexadecimal de 32 caracteres (sem hífenes).

    Necessário porque o MariaDB >= 10.7 expõe suporte a UUID nativo, pelo que o
    Django passa a gravar a forma canónica COM hífenes (36 caracteres). Em
    colunas históricas `char(32)` essa string é silenciosamente truncada para 32
    caracteres (e.g. "f7e0b2f1-f941-4e57-a1f8-5a66a36c"), produzindo um UUID
    inválido que faz o ORM rebentar com "badly formed hexadecimal UUID string".

    Ao forçar `char(32)` + `value.hex`, o comportamento mantém-se idêntico ao de
    MariaDB/MySQL sem UUID nativo, alinhado com o esquema existente.
    """

    def db_type(self, connection):
        return "char(32)"

    def get_db_prep_value(self, value, connection, prepared=False):
        if value is None:
            return None
        if not isinstance(value, uuid.UUID):
            value = self.to_python(value)
        return value.hex
