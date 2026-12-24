from collections.abc import AsyncGenerator
from typing import Any

import asyncpg
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


class DatabaseUnavailableError(Exception):
    """Соединение с базой не установлено (`plan.md` §4 v1.56, (4а)). Текст - только класс исходной
    ошибки и SQLSTATE: сама она называет пользователя, базу или адрес сервера."""

    def __init__(self, error: BaseException) -> None:
        self.error_class = type(error).__name__
        self.sqlstate: str | None = getattr(error, "sqlstate", None)
        super().__init__(
            f"database connection failed ({self.error_class}, SQLSTATE {self.sqlstate})"
        )


async def _connect(*args: Any, **kwargs: Any) -> asyncpg.Connection:
    """Единственное место, где открывается соединение: здесь `OSError` (нет соединения, имя сервера
    не разрешается, тайм-аут) точно относится к базе, а не к LDAP или файлу."""
    try:
        return await asyncpg.connect(*args, **kwargs)
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
        # `from None`: иначе трассировка печатает исходную ошибку вместе с её текстом.
        raise DatabaseUnavailableError(error) from None


def create_engine(url: str, **options: Any) -> AsyncEngine:
    # `hide_parameters`: без него текст ошибки базы несёт параметры запроса, и трассировка
    # необработанной ошибки кладёт в журнал персональные данные и номер документа
    # (`NFR-SEC-001/002`). ГРАНИЦА: скрываются параметры SQLAlchemy, а не текст самого
    # драйвера: строка в `DETAIL` у `CHECK`/`NOT NULL` и отвергнутый аргумент в нём остаются
    # (`plan.md` §4 v1.54, «Эндпоинты заявок», (14)).
    return create_async_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"async_creator_fn": _connect},
        **options,
    )


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_engine(get_settings().database_url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    async with get_session_factory()() as session:
        yield session
