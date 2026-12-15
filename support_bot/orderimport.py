"""Load real orders into the `orders` table from a JSON or CSV file, all rows or none.

Columns: `number`, `phone`, `status`, `items` are required. `eta`, `customer_name` and `total` (dollars) are optional.
`items` is a JSON list or, in a CSV cell or a JSON string, names separated by `;`. `eta` is an ISO date such as
2026-12-18, because the table stores a date.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import select

from .bot import OrderRecord
from .db import Database
from .models import Order, utcnow
from .phone import normalize_phone

REQUIRED = ("number", "phone", "status", "items")
OPTIONAL = ("eta", "customer_name", "total")
COLUMNS = frozenset(REQUIRED + OPTIONAL)
MAX_FILE_BYTES = 5_000_000
MAX_ROWS = 10_000
MAX_ITEMS_CHARS = 300  # the width of the items column
MAX_NAME_CHARS = 80
MAX_TOTAL_CENTS = 100_000_000
DEFAULT_CUSTOMER_NAME = "Customer"


class OrderFileError(Exception):
    """The file as a whole cannot be used. The message says why."""


@dataclass(frozen=True)
class RowError:
    row: int  # 1 is the first order in the file
    message: str


@dataclass(frozen=True)
class ImportResult:
    created: int
    updated: int


def read_rows(path: Path) -> list[dict[str, Any]]:
    """The rows of a `.json` list of objects or a `.csv` file with a header line."""
    try:
        size = path.stat().st_size
    except OSError:
        raise OrderFileError(f"{path.name} cannot be read.") from None
    if size > MAX_FILE_BYTES:
        raise OrderFileError(f"{path.name} is larger than {MAX_FILE_BYTES // 1_000_000} MB.")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise OrderFileError(f"{path.name} cannot be read as UTF-8 text.") from None
    suffix = path.suffix.lower()
    if suffix == ".json":
        rows = _json_rows(raw, path.name)
    elif suffix == ".csv":
        rows = _csv_rows(raw, path.name)
    else:
        raise OrderFileError(f"{path.name} must end in .json or .csv.")
    if not rows:
        raise OrderFileError(f"{path.name} has no orders.")
    if len(rows) > MAX_ROWS:
        raise OrderFileError(f"{path.name} has more than {MAX_ROWS} orders.")
    return rows


def _json_rows(raw: str, name: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except ValueError:
        raise OrderFileError(f"{name} is not valid JSON.") from None
    if not isinstance(data, list):
        raise OrderFileError(f"{name} must hold a JSON list of orders.")
    return [row if isinstance(row, dict) else {"": row} for row in data]


def _csv_rows(raw: str, name: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(raw.splitlines())
    header = [(field or "").strip().lower() for field in reader.fieldnames or []]
    missing = [column for column in REQUIRED if column not in header]
    if missing:
        raise OrderFileError(f"{name} needs a header line with the columns: {', '.join(missing)}.")
    unknown = [column for column in header if column not in COLUMNS]
    if unknown:
        raise OrderFileError(f"{name} has unknown columns: {', '.join(unknown)}.")
    rows: list[dict[str, Any]] = []
    try:
        for record in reader:
            rows.append({(key or "").strip().lower(): value for key, value in record.items()})
    except csv.Error:
        raise OrderFileError(f"{name} is not valid CSV.") from None
    return rows


def _text(value: Any, label: str) -> tuple[str, str | None]:
    if value is None:
        return "", None
    if not isinstance(value, str):
        return "", f"{label} must be text"
    return value.strip(), None


def _items(value: Any) -> tuple[str, str | None]:
    if value is None:
        return "", "items is missing"
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            return "", "items must be a list of names"
        names = [item.strip() for item in value]
    elif isinstance(value, str):
        names = [item.strip() for item in value.split(";")]
    else:
        return "", "items must be a list of names or names separated by ;"
    joined = ", ".join(name for name in names if name)
    if not joined:
        return "", "items is empty"
    if len(joined) > MAX_ITEMS_CHARS:
        return "", f"items is longer than {MAX_ITEMS_CHARS} characters"
    return joined, None


def _total(value: Any) -> tuple[int, str | None]:
    if value is None or value == "":
        return 0, None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0, "total must be an amount in dollars such as 54.00"
    try:
        dollars = Decimal(str(value).strip())
    except InvalidOperation:
        return 0, "total must be an amount in dollars such as 54.00"
    if not dollars.is_finite() or dollars < 0 or dollars > Decimal(MAX_TOTAL_CENTS) / 100:
        return 0, "total must be an amount in dollars such as 54.00"
    return int((dollars * 100).to_integral_value()), None


def _row(row: dict[str, Any], prefix: str, statuses: Collection[str]) -> tuple[OrderRecord | None, list[str]]:
    problems: list[str] = []
    unknown = sorted(str(key) for key in row if key and key not in COLUMNS)
    if unknown:
        problems.append(f"unknown column {', '.join(unknown)}")
    if "" in row:
        problems.append("a value has no column name: an extra cell, or an entry that is not an object")

    raw_number, problem = _text(row.get("number"), "number")
    match = re.fullmatch(rf"{re.escape(prefix)}[\s-]?(\d{{3,6}})", raw_number, re.IGNORECASE)
    number = f"{prefix}-{match.group(1)}" if match else ""
    if problem or not match:
        problems.append(problem or f"number must look like {prefix}-1001")

    raw_phone, problem = _text(row.get("phone"), "phone")
    phone = normalize_phone(raw_phone) if raw_phone else None
    if problem or phone is None:
        problems.append(problem or "phone is not a valid E.164 number such as +14155550101")

    raw_status, problem = _text(row.get("status"), "status")
    status = raw_status.lower()
    if problem or status not in statuses:
        problems.append(problem or f"status must be one of: {', '.join(sorted(statuses))}")

    items, problem = _items(row.get("items"))
    if problem:
        problems.append(problem)

    raw_eta, problem = _text(row.get("eta"), "eta")
    eta: date | None = None
    if problem:
        problems.append(problem)
    elif raw_eta:
        try:
            eta = date.fromisoformat(raw_eta)
        except ValueError:
            problems.append("eta must be an ISO date such as 2026-12-18, or empty")

    name, problem = _text(row.get("customer_name"), "customer_name")
    if problem or len(name) > MAX_NAME_CHARS:
        problems.append(problem or f"customer_name is longer than {MAX_NAME_CHARS} characters")

    total_cents, problem = _total(row.get("total"))
    if problem:
        problems.append(problem)

    if problems or phone is None:
        return None, problems
    return OrderRecord(number, phone, name or DEFAULT_CUSTOMER_NAME, status, items, eta, total_cents), []


def validate_rows(
    rows: Iterable[dict[str, Any]], prefix: str, statuses: Collection[str]
) -> tuple[list[OrderRecord], list[RowError]]:
    """Every row is checked. The records are complete only when the error list is empty."""
    records: list[OrderRecord] = []
    errors: list[RowError] = []
    first_seen: dict[str, int] = {}
    for index, row in enumerate(rows, start=1):
        record, problems = _row(row, prefix.upper(), statuses)
        if record is not None:
            if record.number in first_seen:
                problems.append(f"{record.number} already appears in row {first_seen[record.number]}")
            else:
                first_seen[record.number] = index
        if problems:
            errors.extend(RowError(index, problem) for problem in problems)
        elif record is not None:
            records.append(record)
    return records, errors


def upsert_orders(db: Database, records: list[OrderRecord]) -> ImportResult:
    """Insert new order numbers and update existing ones, in one transaction."""
    created = updated = 0
    with db.session() as session:
        for record in records:
            row = session.scalar(select(Order).where(Order.number == record.number))
            if row is None:
                session.add(
                    Order(
                        number=record.number,
                        phone=record.phone,
                        customer_name=record.customer_name,
                        status=record.status,
                        items=record.items,
                        eta=record.eta,
                        total_cents=record.total_cents,
                        created_at=utcnow(),
                    )
                )
                created += 1
            else:
                row.phone = record.phone
                row.customer_name = record.customer_name
                row.status = record.status
                row.items = record.items
                row.eta = record.eta
                row.total_cents = record.total_cents
                updated += 1
        session.commit()
    return ImportResult(created, updated)


def list_orders(db: Database) -> list[OrderRecord]:
    with db.session() as session:
        rows = session.scalars(select(Order).order_by(Order.number)).all()
        return [OrderRecord(r.number, r.phone, r.customer_name, r.status, r.items, r.eta, r.total_cents) for r in rows]
