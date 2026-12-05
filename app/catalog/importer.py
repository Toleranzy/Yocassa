import csv
import re
from collections.abc import Iterator
from decimal import Decimal, localcontext
from io import StringIO
from typing import Literal
from uuid import uuid4

from iso4217 import Currency

from app.catalog.models import ImportPreview, ImportRow, RowError
from app.contracts import InvalidInput
from app.db.models import Money


_COLUMNS = {
    "sku": "sku",
    "артикул": "sku",
    "name": "name",
    "название": "name",
    "description": "description",
    "описание": "description",
    "price": "price",
    "цена": "price",
    "currency": "currency",
    "валюта": "currency",
    "unit": "unit",
    "ед.": "unit",
    "active": "active",
    "активен": "active",
}
_REQUIRED = ("sku", "name", "price", "currency")
_BOOLEAN = {"true": True, "false": False, "1": True, "0": False, "": True}
_DECIMAL = re.compile(r"[0-9]+(?:[.,]([0-9]+))?")
_MARKDOWN_SEPARATOR = re.compile(r":?-{3,}:?")
_MAX_BYTES = 1024 * 1024


class _FormatError(Exception):
    def __init__(self, line: int, message: str) -> None:
        super().__init__(message)
        self.line = line


def _csv_rows(text: str) -> Iterator[tuple[int, list[str]]]:
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    try:
        while True:
            line = reader.line_num + 1
            fields = next(reader, None)
            if fields is None:
                return
            if fields and fields != [""]:
                yield line, fields
    except csv.Error as error:
        raise _FormatError(line, "Некорректная строка CSV.") from error


def _markdown_cells(text: str) -> list[str]:
    parts = [""]
    for token in re.findall(r"\\[\\|]|\||[^\\|]+|\\", text.strip()):
        if token == "|":
            parts.append("")
        elif token in (r"\|", r"\\"):
            parts[-1] += token[1:]
        else:
            parts[-1] += token
    if text.lstrip().startswith("|"):
        parts.pop(0)
    if parts and parts[-1] == "" and text.rstrip().endswith("|"):
        parts.pop()
    return parts


def _markdown_rows(text: str) -> Iterator[tuple[int, list[str]]]:
    lines = ((number, line.strip()) for number, line in enumerate(text.splitlines(), 1) if line.strip())
    for line, header in lines:
        if not re.match(r"^#{1,6}\s", header):
            break
    else:
        return

    fields = _markdown_cells(header)
    divider = next(lines, None)
    if divider is None:
        raise _FormatError(line, "После заголовка нужна строка-разделитель Markdown.")
    divider_line, divider_text = divider
    separators = _markdown_cells(divider_text)
    if len(separators) != len(fields) or not all(
        _MARKDOWN_SEPARATOR.fullmatch(cell.strip()) for cell in separators
    ):
        raise _FormatError(divider_line, "Некорректная строка-разделитель Markdown.")

    yield line, fields
    for line, text_line in lines:
        yield line, _markdown_cells(text_line)


def _price_minor(text: str, currency: str, exponent: int) -> Money:
    match = _DECIMAL.fullmatch(text)
    if match is None or len(match[1] or "") > exponent:
        raise InvalidInput(f"Укажите неотрицательную цену с точностью до {exponent} знаков.")
    # SQLite accepts at most 19 digits, so reject oversized values before Decimal arithmetic.
    integer_part = re.split("[.,]", text, maxsplit=1)[0].lstrip("0")
    if len(integer_part) + exponent > 19:
        raise InvalidInput("Цена вне допустимого диапазона.")
    with localcontext(prec=20):
        amount = int(Decimal(text.replace(",", ".")) * 10**exponent)
    if amount >= 2**63:
        raise InvalidInput("Цена вне допустимого диапазона.")
    return Money(amount, currency)


def parse_price_list(
    data: bytes, *, format: Literal["csv", "markdown"], currency: str
) -> ImportPreview:
    """Parse a UTF-8 price list and collect user-correctable errors by source line."""
    preview_id = uuid4()
    if len(data) > _MAX_BYTES:
        return ImportPreview(preview_id, (), (RowError(1, "file", "Размер файла превышает 1 МиБ."),))
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ImportPreview(preview_id, (), (RowError(1, "file", "Требуется кодировка UTF-8."),))

    try:
        exponent = Currency(currency).exponent
    except ValueError as error:
        raise InvalidInput("Валюта бизнеса отсутствует в ISO 4217.") from error
    if exponent is None:
        raise InvalidInput("Для валюты бизнеса не определена минимальная единица.")
    if format == "csv":
        records = _csv_rows(text)
    elif format == "markdown":
        records = _markdown_rows(text)
    else:
        raise InvalidInput("Поддерживаются только CSV и Markdown.")

    rows: list[ImportRow] = []
    errors: list[RowError] = []
    try:
        header = next(records, None)
        if header is None:
            return ImportPreview(preview_id, (), (RowError(1, "file", "Прайс-лист пуст."),))
        header_line, fields = header
        columns = [_COLUMNS.get(field.strip().casefold()) for field in fields]
        recognized = [column for column in columns if column is not None]
        if len(set(recognized)) != len(recognized):
            errors.append(RowError(header_line, "header", "Один и тот же столбец указан несколько раз."))
        for required in _REQUIRED:
            if required not in columns:
                errors.append(RowError(header_line, required, "Отсутствует обязательный столбец."))
        if errors:
            return ImportPreview(preview_id, (), tuple(errors))

        seen_skus: set[str] = set()
        has_records = False
        for line, values in records:
            has_records = True
            if len(values) != len(columns):
                errors.append(RowError(line, "row", "Число ячеек отличается от заголовка."))
                continue

            row = {
                column: value.strip()
                for column, value in zip(columns, values, strict=True)
                if column is not None
            }
            row_errors, parsed = _parse_row(row, line, seen_skus, currency, exponent)
            errors.extend(row_errors)
            if parsed is not None:
                rows.append(parsed)

        if not has_records:
            errors.append(RowError(header_line, "file", "В прайс-листе нет товаров."))
    except _FormatError as error:
        errors.append(RowError(error.line, "file", str(error)))

    return ImportPreview(preview_id, tuple(rows), tuple(errors))


def _parse_row(
    values: dict[str, str], line: int, seen_skus: set[str], currency: str, exponent: int
) -> tuple[list[RowError], ImportRow | None]:
    errors: list[RowError] = []
    sku = values["sku"]
    if not sku:
        errors.append(RowError(line, "sku", "Укажите SKU."))
    elif sku in seen_skus:
        errors.append(RowError(line, "sku", "SKU уже указан в этом файле."))
    else:
        seen_skus.add(sku)

    if not values["name"]:
        errors.append(RowError(line, "name", "Укажите название."))
    if values["currency"].upper() != currency:
        errors.append(RowError(line, "currency", "Валюта позиции должна совпадать с валютой бизнеса."))
    active = _BOOLEAN.get(values.get("active", "").casefold())
    if active is None:
        errors.append(RowError(line, "active", "Допустимы true, false, 1 или 0."))
    try:
        price = _price_minor(values["price"], currency, exponent)
    except InvalidInput as error:
        errors.append(RowError(line, "price", str(error)))
        return errors, None

    if errors:
        return errors, None
    return [], ImportRow(
        sku=sku,
        name=values["name"],
        description=values.get("description", ""),
        price=price,
        active=bool(active),
        unit=values.get("unit", ""),
    )
