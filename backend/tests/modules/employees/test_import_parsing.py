"""Разбор файлов импорта (T-M1-11, FR-EMP-003) — без обращения к БД."""

from __future__ import annotations

import datetime
import io
import zipfile

import pytest
from openpyxl import Workbook

from app.modules.employees.import_parsing import (
    EXPECTED_COLUMNS,
    MAX_FILE_SIZE_BYTES,
    MAX_ROWS,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    ImportFileError,
    parse_import_file,
)

_HEADER_LINE = ",".join(EXPECTED_COLUMNS)


def _csv_bytes(*data_lines: str) -> bytes:
    return ("\n".join([_HEADER_LINE, *data_lines])).encode("utf-8")


def test_parse_csv_basic_rows() -> None:
    content = _csv_bytes(
        "Иван Иванов,P-1,IT,Инженер,2024-01-15,ivanov@company.local,standard,,",
        "Пётр Петров,P-2,IT,Инженер,2024-02-01,petrov@company.local,standard,P-1,",
    )

    rows = parse_import_file("employees.csv", content)

    assert [r.row_number for r in rows] == [2, 3]
    assert rows[0].values["full_name"] == "Иван Иванов"
    assert rows[0].values["manager_personnel_number"] is None
    assert rows[1].values["manager_personnel_number"] == "P-1"


def test_parse_csv_skips_fully_blank_rows() -> None:
    content = _csv_bytes(
        "Иван Иванов,P-1,IT,Инженер,2024-01-15,ivanov@company.local,standard,,",
        ",,,,,,,,",
        "Пётр Петров,P-2,IT,Инженер,2024-02-01,petrov@company.local,standard,,",
    )

    rows = parse_import_file("employees.csv", content)

    assert [r.row_number for r in rows] == [2, 4]


def test_parse_csv_missing_required_column_rejects_whole_file() -> None:
    header = ",".join(c for c in EXPECTED_COLUMNS if c != "email")
    content = (header + "\nИван Иванов,P-1,IT,Инженер,2024-01-15,standard,,\n").encode()

    with pytest.raises(ImportFileError, match="email"):
        parse_import_file("employees.csv", content)


@pytest.mark.parametrize(
    "column",
    ["initial_balance_annual_paid", "initial_balance_additional_paid", "initial_balance_time_off"],
)
def test_fr_emp_003_3_a_missing_balance_column_rejects_the_whole_file(column: str) -> None:
    # Колонки остатка обязательны в заголовке (файл без них - файл не той версии), значение
    # в них может быть пустым.
    header = ",".join(c for c in EXPECTED_COLUMNS if c != column)
    content = (header + "\nИван Иванов,P-1,IT,Инженер,2024-01-15\n").encode()

    with pytest.raises(ImportFileError, match=column):
        parse_import_file("employees.csv", content)


def test_fr_emp_003_3_an_empty_balance_value_is_kept_as_none() -> None:
    content = _csv_bytes("Иван Иванов,P-1,IT,Инженер,2024-01-15,i@company.local,standard,,,,,")

    (row,) = parse_import_file("employees.csv", content)

    assert [row.values[c] for c in EXPECTED_COLUMNS[-3:]] == [None, None, None]


def test_parse_csv_empty_file_is_rejected() -> None:
    with pytest.raises(ImportFileError):
        parse_import_file("employees.csv", b"")


def test_parse_rejects_unsupported_extension() -> None:
    with pytest.raises(ImportFileError):
        parse_import_file("employees.txt", _csv_bytes())


def test_parse_rejects_file_over_size_limit() -> None:
    content = b"x" * (MAX_FILE_SIZE_BYTES + 1)

    # Устойчивый признак — сам предел (константа), а не формулировка
    # сообщения (T-M1-47: теперь по-русски).
    with pytest.raises(ImportFileError, match=str(MAX_FILE_SIZE_BYTES)):
        parse_import_file("employees.csv", content)


def test_parse_rejects_file_over_row_limit() -> None:
    lines = [
        f"Employee {i},P-{i},IT,Инженер,2024-01-15,e{i}@company.local,standard,,"
        for i in range(MAX_ROWS + 1)
    ]
    content = _csv_bytes(*lines)

    with pytest.raises(ImportFileError, match=str(MAX_ROWS)):
        parse_import_file("employees.csv", content)


def _xlsx_bytes(*data_rows: tuple[object, ...]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(list(EXPECTED_COLUMNS))
    for row in data_rows:
        sheet.append(list(row))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def test_parse_xlsx_basic_rows_with_date_cell() -> None:
    content = _xlsx_bytes(
        (
            "Иван Иванов",
            "P-1",
            "IT",
            "Инженер",
            datetime.date(2024, 1, 15),
            "ivanov@company.local",
            "standard",
            None,
            None,
        ),
    )

    rows = parse_import_file("employees.xlsx", content)

    assert len(rows) == 1
    assert rows[0].row_number == 2
    assert rows[0].values["hire_date"] == "2024-01-15"


def test_parse_xlsx_missing_required_column_rejects_whole_file() -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([c for c in EXPECTED_COLUMNS if c != "department"])
    sheet.append(["Иван Иванов", "P-1", "Инженер", "2024-01-15", "i@company.local", "standard"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    with pytest.raises(ImportFileError, match="department"):
        parse_import_file("employees.xlsx", buffer.getvalue())


def test_parse_xlsx_garbage_content_is_rejected_cleanly() -> None:
    # Правильное расширение, но содержимое даже не ZIP-архив.
    with pytest.raises(ImportFileError):
        parse_import_file("employees.xlsx", b"this is not a zip file at all")


def test_parse_xlsx_truncated_archive_is_rejected_cleanly() -> None:
    content = _xlsx_bytes(("Иван Иванов", "P-1", "IT", "Инженер", "2024-01-15", "i@x.local"))
    truncated = content[: len(content) // 2]

    with pytest.raises(ImportFileError):
        parse_import_file("employees.xlsx", truncated)


def _xlsx_bytes_with_no_worksheets() -> bytes:
    """`openpyxl` отказывается СОХРАНЯТЬ книгу без ни одного видимого
    листа (`IndexError`) — единственный способ получить такой файл на
    входе разбора — собрать архив вручную, ровно так, как это сделал бы
    повреждённый или недобросовестно собранный файл."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type='
        '"http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheets></sheets>"
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
    return buffer.getvalue()


def test_parse_xlsx_without_worksheets_is_rejected_cleanly() -> None:
    # PR #149 review: без `match=` этот тест passes на ЛЮБОЙ ImportFileError
    # — включая одну, поднятую по неверной причине (например, если разбор
    # книги начал бы падать на чём-то другом раньше проверки листов).
    # Привязка к фрагменту текста ("нет ни одного листа", а не сообщение
    # целиком — оно ещё содержит "В файле XLSX", общее с другими отказами
    # этого же файла) — осознанный размен: она делает тест чувствительным к
    # правке формулировки, но альтернатива (коды причин отказа импорта, как
    # в T-M1-45) — отдельная задача, вне рамок T-M1-47.
    with pytest.raises(ImportFileError, match="нет ни одного листа"):
        parse_import_file("employees.xlsx", _xlsx_bytes_with_no_worksheets())


def _zip_bomb_bytes(uncompressed_size: int) -> bytes:
    """Реалистичной формы «бомба»: один сильно сжимаемый (повторяющийся
    байт) член архива, компрессия которого занимает миллисекунды и даёт
    файл в тысячи раз меньше заявленного размера — тот же принцип, что
    и у настоящей zip-бомбы, без необходимости держать сотни мегабайт
    в памяти самого теста."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("bomb.xml", b"A" * uncompressed_size)
    return buffer.getvalue()


def test_parse_xlsx_rejects_zip_bomb_before_decompressing() -> None:
    content = _zip_bomb_bytes(MAX_XLSX_UNCOMPRESSED_BYTES + 1024)
    # Заведомо меньше MAX_FILE_SIZE_BYTES — иначе отказ дал бы лимит на
    # размер ЗАГРУЖЕННОГО файла, а не именно проверка архива.
    assert len(content) < MAX_FILE_SIZE_BYTES

    # Устойчивый признак — сам предел (константа), а не формулировка
    # сообщения (T-M1-47: теперь по-русски) — отличает этот отказ от
    # MAX_FILE_SIZE_BYTES, который сработал бы по другой причине.
    with pytest.raises(ImportFileError, match=str(MAX_XLSX_UNCOMPRESSED_BYTES)):
        parse_import_file("employees.xlsx", content)


def _xlsx_with_extra_columns(*extra: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([*EXPECTED_COLUMNS, *extra])
    sheet.append(
        ["Иван Иванов", "P-1", "IT", "Инженер", "2024-01-15", "i@company.local", "standard"]
        + [None] * (len(EXPECTED_COLUMNS) - 7)
        + ["x"] * len(extra)
    )
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("column", ["initial_balance_time_off_hours", "initial_balance_study"])
def test_fr_emp_003_1_an_unexpected_balance_column_rejects_the_whole_csv(column: str) -> None:
    # FR-EMP-003/1 (ревью PR #208): колонка остатка, которой Система не ждёт, - ОШИБКА ФАЙЛА, а не
    # молча проигнорированное поле: иначе отсутствие остатка выглядело бы фактом. Текст называет
    # колонку и говорит, что остаток вносится иначе.
    content = (
        _HEADER_LINE
        + f",{column}\nИван Иванов,P-1,IT,Инженер,2024-01-15,i@company.local,standard,,,,,,8\n"
    ).encode()

    with pytest.raises(ImportFileError) as error:
        parse_import_file("employees.csv", content)

    assert column in str(error.value)
    assert "ручной корректировкой" in str(error.value)


def test_fr_emp_003_1_an_unexpected_balance_column_rejects_the_whole_xlsx() -> None:
    with pytest.raises(ImportFileError, match="initial_balance_time_off_hours"):
        parse_import_file(
            "employees.xlsx", _xlsx_with_extra_columns("initial_balance_time_off_hours")
        )


def test_fr_emp_003_1_other_extra_columns_are_still_ignored_csv() -> None:
    # FR-EMP-003/1, граница: прочие лишние колонки по-прежнему игнорируются (выгрузки HR несут
    # посторонние поля): файл принимается, строка читается.
    content = (
        _HEADER_LINE
        + ",comment,department_code\nИван Иванов,P-1,IT,Инженер,2024-01-15,i@company.local,"
        "standard,,,,,,заметка,D-7\n"
    ).encode()

    (row,) = parse_import_file("employees.csv", content)

    assert row.values["personnel_number"] == "P-1"
    assert row.values["comment"] == "заметка"  # колонка прочитана и дальше не используется


def test_fr_emp_003_1_other_extra_columns_are_still_ignored_xlsx() -> None:
    (row,) = parse_import_file(
        "employees.xlsx", _xlsx_with_extra_columns("comment", "department_code")
    )

    assert row.values["personnel_number"] == "P-1"
