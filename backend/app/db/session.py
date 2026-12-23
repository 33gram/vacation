from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        # `hide_parameters`: без него текст ошибки базы несёт параметры запроса, и трассировка
        # необработанной ошибки кладёт в журнал персональные данные и номер документа
        # (`NFR-SEC-001/002`). ГРАНИЦА: скрываются параметры SQLAlchemy, а не текст самого
        # драйвера: строка в `DETAIL` у `CHECK`/`NOT NULL` и отвергнутый аргумент в нём остаются
        # (`plan.md` §4 v1.54, «Эндпоинты заявок», (14)).
        _engine = create_async_engine(
            get_settings().database_url, pool_pre_ping=True, hide_parameters=True
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    async with get_session_factory()() as session:
        yield session
