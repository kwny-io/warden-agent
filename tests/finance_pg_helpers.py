"""财务 PostgreSQL 测试沿用全仓连接参数、可用性判据及 CI 自动发现标记。"""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from tests.test_postgres_integration import _pg_available, _pg_params

from warden_agent.finance.pg_finance import PgFinance

_HAS_PG = _pg_available()


def finance_pg_dsn() -> str:
    """按 libpq 规则编码测试配置，保留非默认端口和需要转义的字段。"""
    from psycopg.conninfo import make_conninfo

    return make_conninfo(**_pg_params())  # type: ignore[arg-type]


@contextmanager
def finance_pg(prefix: str) -> Iterator[PgFinance]:
    """每个用例独占随机模式。创建失败时不得清理未成功创建的同名模式。"""
    import psycopg
    from psycopg import sql

    schema = prefix + uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(autocommit=True, **_pg_params()) as admin:  # type: ignore[arg-type]
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            yield PgFinance(finance_pg_dsn(), schema)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))
