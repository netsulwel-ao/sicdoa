import os

# Fallback de driver MySQL: se o mysqlclient (MySQLdb) não puder ser carregado
# — por exemplo quando a DLL nativa _mysql é bloqueada por políticas de
# Controlo de Aplicações do Windows — usa-se o PyMySQL (puro Python, sem DLL).
try:
    import MySQLdb  # noqa: F401
except Exception:
    try:
        import pymysql
        pymysql.install_as_MySQLdb()
    except Exception:
        pass

if os.environ.get('REDIS_ENABLED', '0') == '1':
    try:
        from .celery import app as celery_app
        __all__ = ('celery_app',)
    except ImportError:
        pass
