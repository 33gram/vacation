"""Разбор файлов импорта сотрудников (T-M1-11, FR-EMP-003).

Не знает про БД — задача этого модуля: превратить файл (CSV/XLSX) в
список строк с их номером в файле. Проверка значений полей, поиск
подразделения/руководителя и запись — в `import_service.py`.
"""

from __future__ import annotations

import csv
import datetime
import io
import zipfile
from dataclasses import dataclass

from openpyxl import load_workbook

# Колонки файла: обязательные поля карточки по FR-EMP-001 (ФИО, табельный
# номер, подразделение, должность, дата приёма, e-mail, график работы),
# плюс руководитель — по табельному номеру, а не e-mail/id (устойчив к
# смене фамилии, см. plan.md §6) — и leave_category (A-3.1, допускается
# пустым). Обе последние КОЛОНКИ обязаны присутствовать в заголовке;
# пустые ЗНАЧЕНИЯ в них — не ошибка (руководитель пуст только для вершины
# иерархии, leave_category не заполняется на MVP).
#
# Три последние колонки - НАЧАЛЬНЫЙ ОСТАТОК на дату импорта по ТРЁМ из видов, по которым Система
# ведёт остаток (`FR-EMP-003/3`, `T-M1-36`): имя колонки - `initial_balance_` + код вида
# (`BALANCE_COLUMNS`). Видов с остатком ЧЕТЫРЕ (после `T-M3-31` добавлен отгул в часах,
# `time_off_hours`), колонок остаётся три - явная оговорка критерия; колонку для часового вида
# заведёт `T-M2-47`, а до неё файл с такой колонкой отклоняется (`BALANCE_COLUMN_PREFIX`,
# `_require_expected_columns`). Колонки обязаны присутствовать в заголовке по той же причине, что
# `leave_category`: файл без них - файл не той версии, и молчаливое «остатков нет» было бы
# ошибкой выгрузки, принятой за факт; пустое ЗНАЧЕНИЕ допустимо (события нет).
BALANCE_COLUMN_PREFIX = "initial_balance_"
BALANCE_COLUMNS = {
    "initial_balance_annual_paid": "annual_paid",
    "initial_balance_additional_paid": "additional_paid",
    "initial_balance_time_off": "time_off",
}
EXPECTED_COLUMNS = (
    "full_name",
    "personnel_number",
    "department",
    "position",
    "hire_date",
    "email",
    "work_schedule_type",
    "manager_personnel_number",
    "leave_category",
    *BALANCE_COLUMNS,
)

# Разделители колонок CSV (`FR-EMP-003/9`): Excel с русскими настройками пишет точку с запятой.
CSV_DELIMITERS = (",", ";")

# Жёсткие лимиты на загруженный файл (NFR-SCALE-001: штат до 750
# человек — запас с кратным отрывом, не больше). `MAX_FILE_SIZE_BYTES`
# меряет размер файла КАК ЗАГРУЖЕН — для XLSX это СЖАТЫЙ размер архива,
# а `MAX_ROWS` считает строки ПОСЛЕ разбора — ни то, ни другое не
# защищает от zip-бомбы: 293 КБ архива, разворачивающегося в ~600 МБ в
# памяти на `load_workbook`, проходит оба лимита (проверено экспериментом,
# не рассуждением — см. `CLAUDE.md`, правило 8). Собственно защита от
# этого — `_reject_oversized_xlsx_archive` ниже, ДО вызова `openpyxl`.
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_ROWS = 1000

# Порог на СУММАРНЫЙ ЗАЯВЛЕННЫЙ (несжатый) размер записей архива —
# десятки-сотни килобайт для 750 строк по 9 текстовых полей (даже с
# многократной наценкой на разметку XML/служебные части XLSX) укладываются
# на два порядка ниже этого порога; 20 МиБ — щедрый запас для легитимного
# файла и одновременно на порядки меньше сотен мегабайт из сценария атаки.
# Заявленный размер берётся из ЦЕНТРАЛЬНОГО КАТАЛОГА ZIP — до разворачивания
# содержимого, поэтому дешева проверка не требует самой распаковки. Но это
# заявление отправителя архива, а не факт: `zipfile`/`openpyxl` не проверяют
# его достоверность при чтении, и вредоносный архив может указать заниженное
# значение, а по факту развернуться в большее. Проверка — снижение риска
# для типичных генераторов zip-бомб (актуальный сценарий: обычный HR,
# `hr_admin`/`system_admin`, а не целенаправленная атака в обход, — DoS
# силами своей же учётной записи), а не гарантия против намеренно
# подделанных метаданных архива.
MAX_XLSX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MiB


class ImportFileError(Exception):
    """Файл целиком не может быть обработан (не тот формат, файл
    превышает лимит, отсутствует обязательная колонка) — в отличие от
    построчных ошибок (`import_service.RowError`), это не про
    какую-то одну строку."""


@dataclass(frozen=True)
class ParsedRow:
    row_number: int  # Как в файле: 1 — заголовок, 2 — первая строка данных.
    values: dict[str, str | None]


def parse_import_file(filename: str, content: bytes) -> list[ParsedRow]:
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise ImportFileError(f"Файл превышает предельный размер {MAX_FILE_SIZE_BYTES} байт")

    lower_name = filename.lower()
    if lower_name.endswith(".csv"):
        rows = _parse_csv(content)
    elif lower_name.endswith(".xlsx"):
        rows = _parse_xlsx(content)
    else:
        raise ImportFileError("Неподдерживаемый тип файла: ожидается .csv или .xlsx")

    if len(rows) > MAX_ROWS:
        raise ImportFileError(f"Файл превышает предельное количество строк данных ({MAX_ROWS})")

    return rows


def _require_expected_columns(header: list[str]) -> None:
    """Обязательные колонки на месте и нет колонки НАЧАЛЬНОГО ОСТАТКА, которой Система не ждёт
    (`FR-EMP-003/1`, ревью PR #208): `initial_balance_*` вне `BALANCE_COLUMNS` отклоняет файл
    целиком, потому что молча проигнорированная колонка остатка выдала бы отсутствие остатка
    за факт (так сегодня выглядел бы `initial_balance_time_off_hours`). ПРОЧИЕ лишние колонки
    по-прежнему игнорируются - выгрузки HR часто несут посторонние поля; это послабление
    записано в `FR-EMP-003/1`."""
    missing = [column for column in EXPECTED_COLUMNS if column not in header]
    if missing:
        raise ImportFileError(f"Отсутствуют обязательные колонки: {', '.join(missing)}")
    unexpected = [
        column
        for column in header
        if column.startswith(BALANCE_COLUMN_PREFIX) and column not in BALANCE_COLUMNS
    ]
    if unexpected:
        listed = ", ".join(f"«{column}»" for column in unexpected)
        raise ImportFileError(
            f"Колонка начального остатка {listed} не поддерживается: остаток по этому виду "
            "отпуска в файле не принимается, внесите его ручной корректировкой остатка. "
            "Колонки остатка принимаются только по основному оплачиваемому отпуску, "
            "дополнительному отпуску и отгулу в рабочих днях"
        )


def _row_values(header: list[str], raw_row: list[str | None]) -> dict[str, str | None]:
    return {
        column: raw_row[i] if i < len(raw_row) else None
        for i, column in enumerate(header)
    }


def _is_blank_row(values: dict[str, str | None]) -> bool:
    return all(v is None for v in values.values())


def _csv_delimiter(source: io.StringIO) -> str:
    """Разделитель колонок: тот из `CSV_DELIMITERS`, при котором в заголовке есть все ожидаемые
    колонки (`FR-EMP-003/9`). Строки данных не читаются и на выбор не влияют."""
    found: dict[str, list[str]] = {}
    for delimiter in CSV_DELIMITERS:
        source.seek(0)
        header = next(csv.reader(source, delimiter=delimiter), None)
        if header is None:
            raise ImportFileError("Файл пуст")
        found[delimiter] = [column for column in EXPECTED_COLUMNS if column in header]
        if len(found[delimiter]) == len(EXPECTED_COLUMNS):
            return delimiter
    closest = max(CSV_DELIMITERS, key=lambda delimiter: len(found[delimiter]))
    missing = [column for column in EXPECTED_COLUMNS if column not in found[closest]]
    raise ImportFileError(
        f"Отсутствуют обязательные колонки: {', '.join(missing)}. Колонки в CSV разделяются "
        "запятой или точкой с запятой; если в файле другой разделитель, загрузите его в "
        "формате XLSX"
    )


def _parse_csv(content: bytes) -> list[ParsedRow]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Кодировка не угадывается: неверная догадка молча испортила бы ФИО (`plan.md` §4 v1.55).
        raise ImportFileError(
            "Файл не в кодировке UTF-8: сохраните файл как CSV UTF-8 и загрузите снова"
        ) from None
    source = io.StringIO(text)
    try:
        delimiter = _csv_delimiter(source)
        source.seek(0)
        reader = csv.reader(source, delimiter=delimiter)
        header = next(reader)
        _require_expected_columns(header)

        # Потоком, без списка всех строк: 5 МиБ пустых строк заняли бы 367 МиБ (измерено).
        rows = []
        for row_number, raw_row in enumerate(reader, start=2):
            cells = [cell.strip() or None for cell in raw_row]
            values = _row_values(header, cells)
            if _is_blank_row(values):
                continue
            rows.append(ParsedRow(row_number=row_number, values=values))
        return rows
    except csv.Error:  # концы строк CR, ячейка длиннее предела модуля `csv`
        raise ImportFileError(
            "Не удалось разобрать CSV-файл: сохраните файл как CSV UTF-8 и загрузите снова"
        ) from None


def _xlsx_cell_to_str(cell: object) -> str | None:
    if cell is None:
        return None
    if isinstance(cell, str):
        return cell.strip() or None
    if isinstance(cell, datetime.datetime):
        return cell.date().isoformat()
    if isinstance(cell, datetime.date):
        return cell.isoformat()
    return str(cell).strip() or None


def _reject_oversized_xlsx_archive(content: bytes) -> None:
    """До передачи файла в `openpyxl` (PR #139 review, замечание 2 оси
    стандартов) — читает ТОЛЬКО центральный каталог ZIP (список записей
    с их размерами), не распаковывая содержимое, и отказывает, если
    суммарный заявленный несжатый размер превышает `MAX_XLSX_
    UNCOMPRESSED_BYTES`. См. обоснование порога и границы этой проверки
    там же. Битый архив (не ZIP вовсе) здесь не отклоняется — эту
    ошибку даёт `_parse_xlsx` при вызове `load_workbook`, с тем же
    единообразным `ImportFileError`."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            total_uncompressed = sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile:
        return
    if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise ImportFileError(
            f"Архив XLSX заявляет {total_uncompressed} байт в распакованном виде — "
            f"это больше предельных {MAX_XLSX_UNCOMPRESSED_BYTES} байт"
        )


def _parse_xlsx(content: bytes) -> list[ParsedRow]:
    """Любая ошибка разбора — отказ файлу (`ImportFileError`), а не
    необработанное исключение (PR #139 review, замечание 2): `openpyxl`
    поднимает разные типы на разных стадиях для разных видов поломки
    (`zipfile.BadZipFile` на битом архиве, `KeyError`/`XMLSyntaxError`-
    подобные на повреждённом XML внутри валидного архива), а не только
    свой `InvalidFileException` — перечислять их поимённо означало бы
    гарантированно забыть один. Собственный `ImportFileError` (например,
    из `_require_expected_columns`) при этом не подменяется."""
    _reject_oversized_xlsx_archive(content)

    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        # Второй проход - ТОЛЬКО чтобы отличить формулу без кэшированного значения от пустой
        # ячейки (`data_only=True` отдаёт для обеих `None`, и остаток по неосновному виду
        # исчезал бы молча, PR #206 review, находка 3). Цена измерена: 1000 строк - 60 мс и
        # около 1 МиБ на проход; файл на пределе `MAX_XLSX_UNCOMPRESSED_BYTES` (19 МиБ
        # несжатых) - около 2 с и 22 МиБ.
        formulas = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except Exception as exc:
        raise ImportFileError(f"Не удалось прочитать XLSX-файл: {exc}") from exc

    try:
        sheet = workbook.active
        if sheet is None:
            raise ImportFileError("В файле XLSX нет ни одного листа")
        rows_iter = sheet.iter_rows(values_only=True)
        try:
            header_row = next(rows_iter)
        except StopIteration:
            raise ImportFileError("Файл пуст") from None
        header = [(str(c).strip() if c is not None else "") for c in header_row]
        _require_expected_columns(header)

        formula_sheet = formulas.active
        formula_iter = formula_sheet.iter_rows(values_only=True) if formula_sheet else iter(())
        next(formula_iter, None)  # заголовок
        balance_positions = [i for i, name in enumerate(header) if name in BALANCE_COLUMNS]
        rows = []
        for row_number, raw_row in enumerate(rows_iter, start=2):
            cells = [_xlsx_cell_to_str(c) for c in raw_row]
            raw_formulas = next(formula_iter, ())
            for i in balance_positions:
                if i < len(cells) and cells[i] is None and i < len(raw_formulas):
                    typed = raw_formulas[i]
                    if isinstance(typed, str) and typed.startswith("="):
                        # Значение формулы в файле не сохранено: сохраняем текст формулы, чтобы
                        # разбор остатка отклонил строку, а не принял её как «пусто».
                        cells[i] = typed
            values = _row_values(header, cells)
            if _is_blank_row(values):
                continue
            rows.append(ParsedRow(row_number=row_number, values=values))
        return rows
    except ImportFileError:
        raise
    except Exception as exc:
        raise ImportFileError(f"Не удалось прочитать XLSX-файл: {exc}") from exc
    finally:
        workbook.close()
        formulas.close()
