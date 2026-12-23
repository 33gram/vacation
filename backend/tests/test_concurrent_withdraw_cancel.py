"""Отзыв и отмена заявки на двух НАСТОЯЩИХ соединениях (T-M3-07, находка 1б ревью PR #214,
замечания S1, S2, S4 проверки PR #214).

Фикстура `db_session` здесь не годится: она обёрнута в одну откатываемую транзакцию, и второго
участника с собственной транзакцией у неё нет. Поэтому - отдельный движок с пулом на всех
участников, данные коммитятся, а все естественные ключи несут уникальный маркер прогона; очистка в
`finally` ищет строки по маркеру, а не по фиксированным значениям (уроки
`test_concurrent_employee_duplicates.py`).

ФОРМА ТЕСТА - не барьер образца. Проверка «открытая связанная заявка» стоит ПОСЛЕ
`SELECT ... FOR UPDATE`, и второй участник до барьера не дошёл бы: он ждёт на блокировке, барьер
заклинил бы сам себя. Поэтому две фазы: A выполняет действие и НЕ коммитит; B запускается задачей
на своём соединении и первым делом сообщает свой `pg_backend_pid()`; третье соединение опрашивает
`pg_blocking_pids(<pid B>)`, пока там не появится pid A, - это ДОКАЗАТЕЛЬСТВО, что B ждёт именно
блокировку, которую держит A, а не наблюдение «за N секунд не завершилась». Только после этого A
коммитит, и B обязана получить отказ. B завершилась раньше - немедленный отказ теста; за
`LOCK_DEADLINE_SECONDS` блокировки нет - тоже отказ, а не продолжение.

ЧТО ДОКАЗЫВАЕТ КАЖДЫЙ СЛУЧАЙ (замечание S2 проверки):
- ОТМЕНА против отмены: `FOR UPDATE` исходной доказывает само ОЖИДАНИЕ - без него B ничего не
  ждёт (чтение без блокировки, `INSERT` новой строки), не видит незакоммиченную заявку A и
  создаёт вторую связанную.
- ПЕРЕНОС против отмены одной исходной (`T-M3-08`), в обоих порядках: то же, что отмена против
  отмены, - блокировка исходной и проверка открытой связанной у них общие.
- ОТЗЫВ против согласования: B ждёт строку, которую держит `UPDATE` A, и БЕЗ `FOR UPDATE` тоже -
  её собственный `UPDATE` ждёт сам. Здесь `FOR UPDATE` доказывает ИСХОД: под блокировкой B
  читает статус после коммита A и отказывает, а без неё проверяет статус по чтению до ожидания и
  перезаписывает `approved` на `cancelled`. Согласование изображено `UPDATE` статуса, то есть
  только последним шагом `T-M3-22`: доказано поведение отзыва, а не `T-M3-22`.
- ПЕРЕЧИТЫВАНИЕ (`PR #215 review`, St5а), без ожидания: B загрузила заявку ДО коммита A, и её
  сессия держит объект со старым статусом. Доказан `populate_existing` в `lock_request`: без него
  запрос под блокировкой вернул бы тот же устаревший объект, и отзыв прошёл бы.
- РАЗВИЛКА `/cancel` против согласования (`T-M3-21`): B ждёт и без блокировки в развилке (её берёт
  отзыв), поэтому доказан ИСХОД: статус прочитан после коммита A, и создана заявка на отмену.
  Развилка по чтению до блокировки ушла бы в отзыв и получила бы отказ.

ГРАНИЦА ОЧИСТКИ (замечание S4): при жёстком завершении процесса между коммитом подготовки и
`finally` строки с префиксом `WCR-` (табельные номера, `wcr-hr-` у логина) остаются в локальной
базе и краснят тесты, которые считают `approval_steps` по всей таблице; лечится удалением строк с
этим префиксом вручную. Чистить по префиксу в самом тесте нельзя: это удалило бы строки
параллельного прогона этого же файла. CI не задет - там база каждый раз новая.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.account import Account
from app.models.approval_step import ApprovalStep
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.models.leave_type import LeaveType
from app.modules.business_rules import business_day
from app.modules.requests.service import LeaveRequestError
from app.modules.requests.transfer import create_transfer_request
from app.modules.requests.withdrawal import (
    cancel_leave_request,
    create_cancellation_request,
    withdraw_leave_request,
)
from app.schemas.leave_request import LeaveTransferCreate
from tests.business_day import seeded_business_today

PARTICIPANTS = 3  # одновременно: A, B и наблюдатель; подготовка и очистка - до и после них
LOCK_DEADLINE_SECONDS = 10.0
POLL_SECONDS = 0.02


@pytest.fixture(autouse=True)
def _before_the_leave(monkeypatch) -> None:
    """«Сегодня» - до начала отпуска: отмену начавшегося создаёт только HR (`requirements.md` §13
    п. 60; его тесты - `modules/requests/test_submission_rules.py`)."""
    today = datetime.datetime(2026, 6, 20, 9, 0, tzinfo=datetime.UTC)
    monkeypatch.setattr(business_day, "utcnow", lambda: today)


@pytest.fixture
async def factory():
    engine = create_async_engine(
        get_settings().database_url, pool_size=PARTICIPANTS, max_overflow=0
    )
    try:
        yield async_sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed(
    factory,
    marker: str,
    status: str,
    *,
    kind_code: str = "annual_paid",
    start: datetime.date = datetime.date(2026, 7, 1),
) -> tuple[int, int, int]:
    """Руководитель, сотрудник с учётной записью, HR и одна заявка на 14 дней в статусе `status`."""
    async with factory() as session:
        manager = Employee(
            full_name="Конкурентный Руководитель",
            personnel_number=f"WCR-M-{marker}",
            position="Руководитель",
            hire_date=datetime.date(2020, 1, 1),
            email=f"wcr-m-{marker}@company.local",
        )
        session.add(manager)
        await session.flush()
        employee = Employee(
            full_name="Конкурентный Сотрудник",
            personnel_number=f"WCR-E-{marker}",
            position="Инженер",
            hire_date=datetime.date(2020, 1, 1),
            manager_id=manager.id,
            email=f"wcr-e-{marker}@company.local",
        )
        session.add(employee)
        await session.flush()
        own = Account(employee_id=employee.id, auth_type="ldap", role="employee")
        hr = Account(login=f"wcr-hr-{marker}", auth_type="local", role="hr_admin")
        session.add_all([own, hr])
        await session.flush()
        kind_id = await session.scalar(
            select(LeaveType.id).where(LeaveType.code == kind_code)
        )
        request = LeaveRequest(
            employee_id=employee.id,
            leave_type_id=kind_id,
            start_date=start,
            end_date=start + datetime.timedelta(days=13),
            quantity=Decimal(14),
            status=status,
            created_by_account_id=hr.id,
        )
        session.add(request)
        await session.commit()
        return request.id, own.id, hr.id


async def _cleanup(factory, marker: str) -> None:
    async with factory() as session:
        employee_ids = (
            await session.scalars(
                select(Employee.id).where(Employee.personnel_number.like(f"WCR-%-{marker}"))
            )
        ).all()
        if employee_ids:
            request_ids = select(LeaveRequest.id).where(LeaveRequest.employee_id.in_(employee_ids))
            await session.execute(
                delete(ApprovalStep).where(ApprovalStep.leave_request_id.in_(request_ids))
            )
            await session.execute(
                delete(LeaveRequest).where(
                    LeaveRequest.employee_id.in_(employee_ids),
                    LeaveRequest.related_request_id.is_not(None),
                )
            )
            await session.execute(
                delete(LeaveRequest).where(LeaveRequest.employee_id.in_(employee_ids))
            )
        await session.execute(
            delete(Account).where(
                or_(Account.employee_id.in_(employee_ids), Account.login == f"wcr-hr-{marker}")
            )
        )
        await session.execute(
            delete(Employee).where(Employee.id.in_(employee_ids), Employee.manager_id.is_not(None))
        )
        await session.execute(delete(Employee).where(Employee.id.in_(employee_ids)))
        await session.commit()


async def _backend_pid(session) -> int:
    return await session.scalar(select(func.pg_backend_pid()))


async def _wait_until_blocked_by(
    factory, task: asyncio.Task, b_pid: asyncio.Future, a_pid: int
) -> None:
    """Опрашивает с третьего соединения `pg_blocking_pids(<pid B>)`, пока там не появится pid A.
    B завершилась раньше - немедленный отказ; блокировки нет за `LOCK_DEADLINE_SECONDS` - отказ,
    а не продолжение."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOCK_DEADLINE_SECONDS
    async with factory() as monitor:
        while True:
            if task.done():
                pytest.fail(
                    "B завершилась, не встав на блокировку строки, которую держит A "
                    "(строка не блокируется или блокируется не там)"
                )
            if b_pid.done():
                blockers = await monitor.scalar(select(func.pg_blocking_pids(b_pid.result())))
                if a_pid in blockers:
                    return
            if loop.time() > deadline:
                pytest.fail(f"за {LOCK_DEADLINE_SECONDS} с B не встала на блокировку A")
            await asyncio.sleep(POLL_SECONDS)


async def _finish(task: asyncio.Task) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_two_concurrent_cancellations_of_one_request_yield_exactly_one(factory) -> None:
    marker = uuid.uuid4().hex[:12]
    task = None
    try:
        original_id, own_id, hr_id = await _seed(factory, marker, "approved")
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

        async def second() -> None:
            async with factory() as b:
                b_pid.set_result(await _backend_pid(b))
                actor = await b.get(Account, own_id)
                await create_cancellation_request(b, original_id, actor=actor)
                await b.commit()

        async with factory() as a:
            a_pid = await _backend_pid(a)
            await create_cancellation_request(a, original_id, actor=await a.get(Account, hr_id))
            task = asyncio.create_task(second())
            await _wait_until_blocked_by(factory, task, b_pid, a_pid)
            await a.commit()

        with pytest.raises(LeaveRequestError, match="уже есть связанная"):
            await asyncio.wait_for(task, timeout=10)

        async with factory() as check:
            related = await check.scalar(
                select(func.count())
                .select_from(LeaveRequest)
                .where(LeaveRequest.related_request_id == original_id)
            )
        assert related == 1
    finally:
        if task is not None:
            await _finish(task)
        await _cleanup(factory, marker)


@pytest.mark.parametrize("first", ["transfer", "cancellation"])
async def test_a_transfer_and_a_cancellation_of_one_request_yield_exactly_one(
    factory, first
) -> None:
    # Вид `unpaid`: считаются все дни, производственный календарь не нужен; дата начала - от
    # сегодняшнего бизнес-дня, потому что начавшийся отпуск не переносится.
    marker = uuid.uuid4().hex[:12]
    start = seeded_business_today() + datetime.timedelta(days=60)
    payload = LeaveTransferCreate(start_date=start + datetime.timedelta(days=30), quantity=14)
    task = None

    async def act(session, kind: str, request_id: int, actor: Account) -> None:
        if kind == "transfer":
            await create_transfer_request(session, request_id, payload, actor=actor)
        else:
            await create_cancellation_request(session, request_id, actor=actor)

    try:
        original_id, own_id, hr_id = await _seed(
            factory, marker, "approved", kind_code="unpaid", start=start
        )
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()
        other = "cancellation" if first == "transfer" else "transfer"

        async def second() -> None:
            async with factory() as b:
                b_pid.set_result(await _backend_pid(b))
                await act(b, other, original_id, await b.get(Account, own_id))
                await b.commit()

        async with factory() as a:
            a_pid = await _backend_pid(a)
            await act(a, first, original_id, await a.get(Account, hr_id))
            task = asyncio.create_task(second())
            await _wait_until_blocked_by(factory, task, b_pid, a_pid)
            await a.commit()

        with pytest.raises(LeaveRequestError, match="уже есть связанная"):
            await asyncio.wait_for(task, timeout=10)

        async with factory() as check:
            kinds = (
                await check.scalars(
                    select(LeaveRequest.related_kind).where(
                        LeaveRequest.related_request_id == original_id
                    )
                )
            ).all()
        assert kinds == [first]
    finally:
        if task is not None:
            await _finish(task)
        await _cleanup(factory, marker)


async def test_a_withdrawal_waits_for_a_concurrent_approval_and_refuses(factory) -> None:
    marker = uuid.uuid4().hex[:12]
    task = None
    try:
        request_id, own_id, _ = await _seed(factory, marker, "pending")
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

        async def withdraw() -> None:
            async with factory() as b:
                b_pid.set_result(await _backend_pid(b))
                actor = await b.get(Account, own_id)
                await withdraw_leave_request(b, request_id, actor=actor)
                await b.commit()

        async with factory() as a:
            a_pid = await _backend_pid(a)
            # Только последний шаг транзакции согласования (`T-M3-22`): `pending` -> `approved`
            # той же строки; остальное, что сделает `T-M3-22`, здесь не изображено.
            row = await a.get(LeaveRequest, request_id)
            row.status = "approved"
            await a.flush()
            task = asyncio.create_task(withdraw())
            await _wait_until_blocked_by(factory, task, b_pid, a_pid)
            await a.commit()

        with pytest.raises(LeaveRequestError, match="На согласовании"):
            await asyncio.wait_for(task, timeout=10)

        async with factory() as check:
            row = await check.get(LeaveRequest, request_id)
            assert (row.status, row.withdrawn_at, row.withdrawn_by_account_id) == (
                "approved",
                None,
                None,
            )
    finally:
        if task is not None:
            await _finish(task)
        await _cleanup(factory, marker)


async def test_a_withdrawal_rereads_a_request_loaded_before_the_approval(factory) -> None:
    marker = uuid.uuid4().hex[:12]
    try:
        request_id, own_id, _ = await _seed(factory, marker, "pending")

        async with factory() as b:
            actor = await b.get(Account, own_id)
            loaded = await b.get(LeaveRequest, request_id)
            assert loaded.status == "pending"

            async with factory() as a:
                row = await a.get(LeaveRequest, request_id)
                row.status = "approved"
                await a.commit()

            assert loaded.status == "pending"  # объект сессии B устарел
            with pytest.raises(LeaveRequestError, match="На согласовании"):
                await withdraw_leave_request(b, request_id, actor=actor)

        async with factory() as check:
            assert (await check.get(LeaveRequest, request_id)).status == "approved"
    finally:
        await _cleanup(factory, marker)


async def test_cancelling_a_request_approved_meanwhile_creates_a_cancellation(factory) -> None:
    marker = uuid.uuid4().hex[:12]
    task = None
    try:
        request_id, own_id, _ = await _seed(factory, marker, "pending")
        b_pid: asyncio.Future = asyncio.get_running_loop().create_future()

        async def cancel() -> LeaveRequest:
            async with factory() as b:
                b_pid.set_result(await _backend_pid(b))
                actor = await b.get(Account, own_id)
                changed = await cancel_leave_request(b, request_id, actor=actor)
                await b.commit()
                return changed

        async with factory() as a:
            a_pid = await _backend_pid(a)
            row = await a.get(LeaveRequest, request_id)
            row.status = "approved"
            await a.flush()
            task = asyncio.create_task(cancel())
            await _wait_until_blocked_by(factory, task, b_pid, a_pid)
            await a.commit()

        linked = await asyncio.wait_for(task, timeout=10)

        assert (linked.related_request_id, linked.related_kind, linked.status) == (
            request_id,
            "cancellation",
            "pending",
        )
        async with factory() as check:
            assert (await check.get(LeaveRequest, request_id)).status == "approved"
    finally:
        if task is not None:
            await _finish(task)
        await _cleanup(factory, marker)
