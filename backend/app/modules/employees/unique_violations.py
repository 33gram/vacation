"""Единая классификация нарушений уникальности `employees.personnel_
number`/`ix_employees_email_lower` по имени ограничения из диагностики
asyncpg — общая для всех путей записи в `employees`/`accounts`
(`employee_service.create_employee`/`update_employee`, импорт,
`import_service.py`), а не по одной копии на каждый.

Источник истины — ограничение БД, а не опережающая проверка: под
конкурентной нагрузкой TOCTOU-окно между проверкой и записью остаётся
всегда, поэтому каждому месту, которое пишет в эти таблицы, СЛЕДУЕТ
самому ловить `IntegrityError` на `COMMIT`/`flush` и переводить её этим
модулем — так клиент получает лучшее сообщение (с указанием конкретного
поля и значения из тела ЕГО запроса).

Но это правило поведения, а не гарантия: этот модуль ничего не
перехватывает сам и не может заставить будущий путь записи вспомнить о
себе — именно так `import_service` забыл обработать исчерпание
повторов (PR #139 review, коммит 1). Гарантию, что забытый путь всё
равно не отдаст 500 с персональными данными в трассировке, даёт
обработчик `IntegrityError` в `main.py` — сетка уровня приложения, а не
этот модуль.

Поле определяется по ИМЕНИ ОГРАНИЧЕНИЯ, а не разбором текста ошибки —
имя не зависит от локали/версии сервера, текст сообщения зависит.

PR #149 review: тексты обеих ошибок ("уже используется") живут ЗДЕСЬ, а
не дублируются байт-в-байт между этим модулем и опережающей проверкой
(`employee_service._require_personnel_number_free`/`_require_email_
free`) — предварительная проверка и сетка под `IntegrityError` обязаны
говорить пользователю одно и то же (см. `translate_unique_violation`),
и одно место правки вместо двух — единственный способ гарантировать
это статически, а не проверкой после факта.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

UNIQUE_CONSTRAINT_FIELDS: dict[str, str] = {
    "employees_personnel_number_key": "personnel_number",
    "ix_employees_email_lower": "email",
}


def unique_violation_field(exc: IntegrityError) -> str | None:
    """Имя поля (`personnel_number`/`email`), которое нарушил `exc`, или
    `None`, если ограничение не входит в карту (например, случайное
    нарушение внешнего ключа) — такую ошибку нельзя классифицировать
    как гонку на известном поле, вызывающий код обязан поднять её как
    есть, а не маскировать под штатный отказ."""
    constraint_name = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
    return UNIQUE_CONSTRAINT_FIELDS.get(constraint_name)


def personnel_number_conflict_message(personnel_number: str) -> str:
    """Текст для обоих путей отказа по `personnel_number` — опережающей
    проверки (`employee_service._require_personnel_number_free`) и гонки
    под `IntegrityError` (`translate_unique_violation` ниже). Префикс
    `personnel_number:` — машиночитаемый, интерфейс кладёт ошибку под
    нужное поле по нему; сохраняется дословно."""
    return f"personnel_number: табельный номер «{personnel_number}» уже используется"


class UniqueValueConflictError(ValueError):
    """Значение уникального поля уже занято: запрос конфликтует с существующими данными.
    Роутер отвечает 409 (правило кодов отказа, `CLAUDE.md`); текст несёт машиночитаемый
    префикс поля (`personnel_number:`/`email:`) так же, как раньше при 400 - форма
    определяет поле по тексту, а не по коду. Наследник `ValueError` намеренно: места,
    ловящие `ValueError` (импорт сотрудников), продолжают работать без изменений."""


def email_conflict_message(email: str) -> str:
    """Симметрично `personnel_number_conflict_message` — для `email`."""
    return f"email: адрес «{email}» уже используется"


def email_unavailable_reason(email: str) -> str:
    """E-mail совпал со служебным логином (`FR-AUTH-002/19`): что это логин, текст не говорит."""
    return f"адрес «{email}» недоступен, укажите другой"


def translate_unique_violation(
    exc: IntegrityError, *, personnel_number: str | None, email: str | None
) -> Exception:
    """`UniqueValueConflictError` с тем же текстом и тем же полем, что и опережающая
    проверка (`_require_personnel_number_free`/`_require_email_free`,
    `employee_service.py`) — клиент не должен различать «поймали до
    записи» и «поймали на гонке», поэтому оба пути дают один и тот же
    тип исключения и один и тот же текст (`*_conflict_message` выше —
    единственный источник этого текста для обоих). Ограничение, не
    входящее в карту, не подменяется — исходная ошибка поднимается как
    есть, чтобы не маскировать неожиданный сбой под штатный отказ 409."""
    field = unique_violation_field(exc)
    if field == "personnel_number" and personnel_number is not None:
        return UniqueValueConflictError(personnel_number_conflict_message(personnel_number))
    if field == "email" and email is not None:
        return UniqueValueConflictError(email_conflict_message(email))
    return exc
