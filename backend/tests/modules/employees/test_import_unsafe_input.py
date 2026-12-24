"""Импорт сотрудников: `NUL`, суррогат и чужая кодировка (`T-M1-66`, `plan.md` §4 v1.55, (3))."""

from __future__ import annotations

import io
import logging
import zipfile

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app.models.employee import Employee
from app.modules.employees.import_parsing import EXPECTED_COLUMNS, ImportFileError, _parse_csv
from tests.modules.auth.factories import bearer_header, make_account, make_department

_MARK = "Zq7Выдумка"
_NOT_UTF8 = "Файл не в кодировке UTF-8: сохраните файл как CSV UTF-8 и загрузите снова"


def _row(number: int, **changes: str) -> list[str]:
    values = {
        "full_name": "Импортов Иван",
        "personnel_number": f"UN-{number}",
        "department": "Отдел импорта",
        "position": "Инженер",
        "hire_date": "2020-01-01",
        "email": f"un{number}@company.local",
        "work_schedule_type": "standard",
        **changes,
    }
    return [values.get(column, "") for column in EXPECTED_COLUMNS]


def _csv(*rows: list[str]) -> str:
    return "\n".join(",".join(row) for row in [list(EXPECTED_COLUMNS), *rows])


def _xlsx(raw: str, *rows: list[str]) -> bytes:
    """Файл, в XML которого слово `PLACE` заменено на `raw`: openpyxl такое не записал бы."""
    workbook = Workbook()
    for row in [list(EXPECTED_COLUMNS), *rows]:
        workbook.active.append(row)
    source, result = io.BytesIO(), io.BytesIO()
    workbook.save(source)
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(result, "w") as new:
        for item in old.infolist():
            new.writestr(item.filename, old.read(item).replace(b"PLACE", raw.encode()))
    return result.getvalue()


@pytest.fixture
async def upload(db_session, api_client):
    await make_department(db_session, name="Отдел импорта")
    admin = await make_account(db_session, login="un-hr", role="hr_admin")

    async def _upload(content: bytes, name: str = "employees.csv"):
        return await api_client.post(
            "/api/employees/import",
            files={"file": (name, content)},
            headers=bearer_header(admin),
        )

    return _upload


@pytest.mark.parametrize("column", EXPECTED_COLUMNS)
async def test_a_nul_in_a_cell_rejects_its_row_and_names_the_field(
    upload, db_session, caplog, column
) -> None:
    caplog.set_level(logging.INFO)
    content = _csv(_row(1, **{column: _MARK + "\x00"}), _row(2)).encode()

    response = await upload(content)

    assert response.status_code == 200
    body = response.json()
    assert body["errors"] == [
        {"row_number": 2, "field": column, "reason": "недопустимый символ, введите значение заново"}
    ]
    assert (body["accepted_count"], body["rejected_count"]) == (1, 1)
    imported = await db_session.execute(
        select(Employee.personnel_number).where(Employee.personnel_number.like("UN-%"))
    )
    assert imported.scalars().all() == ["UN-2"]
    assert _MARK not in response.text
    assert _MARK not in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        _csv(_row(1, full_name=_MARK)).encode("cp1251"),
        _csv(_row(1, full_name=_MARK)).encode() + b"\xff\xfe\x80",
        _csv(_row(1, full_name=_MARK + "\ud800")).encode("utf-8", "surrogatepass"),
    ],
    ids=["windows-1251", "broken bytes", "surrogate"],
)
async def test_a_file_that_is_not_utf8_is_refused_as_a_whole(
    upload, db_session, caplog, content
) -> None:
    caplog.set_level(logging.INFO)

    response = await upload(content)

    assert (response.status_code, response.json()) == (400, {"detail": _NOT_UTF8})
    assert _MARK not in caplog.text
    imported = await db_session.execute(
        select(Employee.id).where(Employee.personnel_number.like("UN-%"))
    )
    assert imported.scalars().all() == []


@pytest.mark.parametrize(
    "content",
    [_csv(_row(1)).replace("\n", "\r"), _csv(_row(1, full_name="а" * 200_000))],
    ids=["CR line ends", "cell over the csv limit"],
)
async def test_a_csv_the_parser_cannot_read_is_refused_as_a_whole(upload, content) -> None:
    response = await upload(content.encode())

    assert response.status_code == 400
    assert response.json()["detail"].startswith("Не удалось разобрать CSV-файл")


def test_an_empty_csv_and_a_utf8_bom_behave_as_before() -> None:
    with pytest.raises(ImportFileError, match="Файл пуст"):
        _parse_csv(b"")
    [row] = _parse_csv(_csv(_row(1, full_name="Ёлкин 😀")).encode("utf-8-sig"))
    assert (row.row_number, row.values["full_name"]) == (2, "Ёлкин 😀")


@pytest.mark.parametrize("raw", ["&#0;", "&#xD800;"])
async def test_xlsx_with_a_forbidden_reference_is_refused_as_a_whole(upload, raw) -> None:
    # Граница (`plan.md` §4 v1.55): такой ссылки XML не допускает, до ячейки символ не доходит.
    response = await upload(_xlsx(raw, _row(1, full_name="PLACE")), "employees.xlsx")

    assert response.status_code == 400
    assert response.json()["detail"].startswith("Не удалось прочитать XLSX-файл")


async def test_xlsx_escape_notation_stays_plain_text(upload, db_session) -> None:
    response = await upload(_xlsx("_xD800_", _row(1, full_name="Имя PLACE")), "employees.xlsx")

    assert response.json()["accepted_count"] == 1
    stored = await db_session.execute(
        select(Employee.full_name).where(Employee.personnel_number == "UN-1")
    )
    assert stored.scalar_one() == "Имя _xD800_"
