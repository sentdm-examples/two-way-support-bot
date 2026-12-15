from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from support_bot import cli
from support_bot.bot import Bot, OrderBook, OrderRecord
from support_bot.config import REPO_ROOT, Settings
from support_bot.db import Database
from support_bot.knowledge import load_knowledge
from support_bot.orderimport import OrderFileError, read_rows

OWNER = "+14155550121"
STRANGER = "+14155550177"
SENT_LINE = "on its way"  # the knowledge file's words for the status `shipped`


def order(number: Any = "HC-3001", phone: Any = "+14155550131", **fields: Any) -> dict[str, Any]:
    return {"number": number, "phone": phone, "status": "placed", "items": ["1 bag Harbor Blend 12 oz"], **fields}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.model_validate(
        {
            "database_url": f"sqlite:///{tmp_path / 'nested' / 'support.db'}",
            "admin_password": "a long enough password",
            "session_secret": "s" * 32,
        }
    )


def write_json(tmp_path: Path, rows: list[Any], name: str = "orders.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(rows))
    return path


def run(settings: Settings, *argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(["orders", *argv], settings=settings)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def stored(settings: Settings) -> dict[str, OrderRecord]:
    db = Database(settings.resolved_database_url)
    try:
        from support_bot.orderimport import list_orders

        return {record.number: record for record in list_orders(db)}
    finally:
        db.engine.dispose()


def ask(settings: Settings, text: str, phone: str) -> tuple[str, str]:
    db = Database(settings.resolved_database_url)
    try:
        knowledge = load_knowledge(settings.knowledge_path, max_chars=settings.max_message_chars)
        decision = Bot(knowledge, settings, OrderBook(db)).decide(text, phone)
        return decision.kind, decision.reply or ""
    finally:
        db.engine.dispose()


# --- a good import ---------------------------------------------------------------------------


def test_the_shipped_example_imports_and_the_owner_alone_can_look_an_order_up(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(settings, "import", str(REPO_ROOT / "orders.example.json"), capsys=capsys)
    assert (code, err) == (0, "")
    assert "Imported 3 orders (3 new, 0 updated) from orders.example.json." in out

    kind, reply = ask(settings, "where is my order HC-2001?", OWNER)
    assert kind == "reply"
    assert "HC-2001" in reply
    assert SENT_LINE in reply
    assert "Harbor Blend" in reply

    kind, reply = ask(settings, "where is my order HC-2001?", STRANGER)
    assert kind == "miss"
    assert SENT_LINE not in reply
    assert "Harbor Blend" not in reply
    assert ask(settings, "where is my order HC-2002?", OWNER)[0] == "miss"  # a different customer's order


def test_tables_are_created_when_the_database_is_new(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not (tmp_path / "nested").exists()
    assert run(settings, "import", str(write_json(tmp_path, [order()])), capsys=capsys)[0] == 0
    assert list(stored(settings)) == ["HC-3001"]


def test_importing_the_same_file_again_updates_in_place(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_json(tmp_path, [order("HC-3001"), order("HC-3002", "+14155550132")])
    run(settings, "import", str(path), capsys=capsys)
    _, out, _ = run(settings, "import", str(path), capsys=capsys)
    assert "Imported 2 orders (0 new, 2 updated)" in out
    assert len(stored(settings)) == 2


def test_an_update_changes_status_phone_and_items_and_the_old_phone_loses_access(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = write_json(tmp_path, [order("HC-3001", OWNER, status="placed", items=["1 bag Old Blend"])], "first.json")
    run(settings, "import", str(first), capsys=capsys)
    assert ask(settings, "status of HC-3001", OWNER)[0] == "reply"

    second = write_json(
        tmp_path,
        [order("HC-3001", STRANGER, status="shipped", items=["2 bags New Blend"], eta="2026-12-20"), order("HC-3002")],
        "second.json",
    )
    _, out, _ = run(settings, "import", str(second), capsys=capsys)
    assert "(1 new, 1 updated)" in out
    record = stored(settings)["HC-3001"]
    assert (record.phone, record.status, record.items, record.eta) == (
        STRANGER,
        "shipped",
        "2 bags New Blend",
        date(2026, 12, 20),
    )
    assert ask(settings, "status of HC-3001", OWNER)[0] == "miss"
    kind, reply = ask(settings, "status of HC-3001", STRANGER)
    assert kind == "reply"
    assert "New Blend" in reply


def test_an_import_leaves_orders_that_are_not_in_the_file_alone(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(settings, "import", str(write_json(tmp_path, [order("HC-3001")], "a.json")), capsys=capsys)
    run(settings, "import", str(write_json(tmp_path, [order("HC-3002")], "b.json")), capsys=capsys)
    assert sorted(stored(settings)) == ["HC-3001", "HC-3002"]


# --- all or nothing --------------------------------------------------------------------------


def test_one_bad_row_writes_nothing_not_even_the_good_rows(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [order("HC-3001", "+14155550131"), order("HC-3002", "+14155550132"), order("HC-3003", "415-555-01")]
    code, out, err = run(settings, "import", str(write_json(tmp_path, rows)), capsys=capsys)
    assert code == 1
    assert out == ""
    assert "row 3: phone is not a valid E.164 number" in err
    assert "Nothing was imported. 1 of 3 rows have errors." in err
    assert "415-555-01" not in err
    assert stored(settings) == {}


def test_a_failed_import_does_not_touch_orders_already_stored(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(settings, "import", str(write_json(tmp_path, [order("HC-3001", status="placed")], "ok.json")), capsys=capsys)
    bad = write_json(tmp_path, [order("HC-3001", status="shipped"), order("HC-3002", status="lost")], "bad.json")
    assert run(settings, "import", str(bad), capsys=capsys)[0] == 1
    assert {n: r.status for n, r in stored(settings).items()} == {"HC-3001": "placed"}


def test_every_problem_in_every_row_is_reported_at_once(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [order("XX-1", "nope", status="lost", items=[], eta="soon"), order("HC-3002")]
    code, _, err = run(settings, "import", str(write_json(tmp_path, rows)), capsys=capsys)
    assert code == 1
    for fragment in (
        "number must look like HC-1001",
        "phone is not a valid",
        "status must be one of",
        "items is empty",
        "eta must be an ISO date",
    ):
        assert f"row 1: {fragment}" in err
    assert "row 2" not in err


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (order(number="XX-1001"), "number must look like HC-1001"),
        (order(number="HC-12"), "number must look like HC-1001"),
        (order(number=1001), "number must be text"),
        (order(phone="+0123"), "phone is not a valid E.164 number"),
        (order(phone="+14155"), "phone is not a valid E.164 number"),
        (order(phone=14155550131), "phone must be text"),
        (order(phone=""), "phone is not a valid E.164 number"),
        (order(status="lost"), "status must be one of: cancelled, delivered, placed, roasting, shipped"),
        (order(items=[]), "items is empty"),
        (order(items=" ; ;"), "items is empty"),
        (order(items=[1, 2]), "items must be a list of names"),
        (order(items=["x" * 301]), "items is longer than 300 characters"),
        (order(eta="tomorrow"), "eta must be an ISO date"),
        (order(eta="12/18/2026"), "eta must be an ISO date"),
        (order(total="abc"), "total must be an amount in dollars"),
        (order(total=-5), "total must be an amount in dollars"),
        (order(total="NaN"), "total must be an amount in dollars"),
        (order(total="Infinity"), "total must be an amount in dollars"),
        (order(total="1e999999"), "total must be an amount in dollars"),
        (order(customer_name="n" * 81), "customer_name is longer than 80 characters"),
        (order(pone="+14155550131"), "unknown column pone"),
        ({"number": "HC-3001", "phone": "+14155550131", "status": "placed"}, "items is missing"),
        ("HC-3001", "a value has no column name"),
    ],
)
def test_each_kind_of_bad_row_is_refused_with_a_clear_message(
    settings: Settings, tmp_path: Path, row: Any, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(settings, "import", str(write_json(tmp_path, [row])), capsys=capsys)
    assert code == 1
    assert f"row 1: {message}" in err
    assert stored(settings) == {}


def test_the_same_order_number_twice_in_a_file_is_refused(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [order("HC-3001"), order("hc 3001", "+14155550132")]
    code, _, err = run(settings, "import", str(write_json(tmp_path, rows)), capsys=capsys)
    assert code == 1
    assert "row 2: HC-3001 already appears in row 1" in err


def test_no_error_message_shows_a_full_phone_number(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [order("HC-3001", "+14155550131", status="lost"), order("HC-3002", "+1415555013")]
    _, out, err = run(settings, "import", str(write_json(tmp_path, rows)), capsys=capsys)
    assert "+14155550131" not in out + err
    assert "+1415555013" not in out + err


# --- values that are accepted in another spelling ------------------------------------------


def test_phones_numbers_and_statuses_are_normalized(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [order("hc 3001", "(415) 555-0131", status=" Shipped "), order("Hc-3002", "1 415 555 0132", total="12.5")]
    assert run(settings, "import", str(write_json(tmp_path, rows)), capsys=capsys)[0] == 0
    records = stored(settings)
    assert records["HC-3001"].phone == "+14155550131"
    assert records["HC-3001"].status == "shipped"
    assert records["HC-3002"].phone == "+14155550132"
    assert records["HC-3002"].total_cents == 1250
    assert ask(settings, "order HC-3001", "+14155550131")[0] == "reply"


def test_a_json_items_string_may_be_separated_by_semicolons(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(settings, "import", str(write_json(tmp_path, [order(items="2 bags A; 1 bag B")])), capsys=capsys)
    assert stored(settings)["HC-3001"].items == "2 bags A, 1 bag B"


# --- CSV -------------------------------------------------------------------------------------


def write_csv(tmp_path: Path, rows: list[list[str]], header: list[str] | None = None, bom: bool = False) -> Path:
    path = tmp_path / "orders.csv"
    head = header or ["number", "phone", "status", "items", "eta"]
    with path.open("w", newline="", encoding="utf-8-sig" if bom else "utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(head)
        writer.writerows(rows)
    return path


def test_csv_items_are_split_on_semicolons_and_a_blank_eta_means_none(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(
        tmp_path,
        [
            ["HC-3001", "+14155550131", "shipped", "2 bags Harbor Blend; 1 bag, Decaf ;", "2026-12-18"],
            ["HC-3002", "+14155550132", "roasting", "1 bag Espresso", ""],
        ],
        bom=True,
    )
    code, out, _ = run(settings, "import", str(path), capsys=capsys)
    records = stored(settings)
    assert code == 0
    assert "Imported 2 orders" in out
    assert records["HC-3001"].items == "2 bags Harbor Blend, 1 bag, Decaf"
    assert records["HC-3001"].eta == date(2026, 12, 18)
    assert records["HC-3002"].eta is None


def test_csv_headers_are_matched_without_regard_to_case_or_spaces(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(
        tmp_path, [["HC-3001", "+14155550131", "placed", "1 bag"]], header=["Number", " Phone", "STATUS", "Items"]
    )
    assert run(settings, "import", str(path), capsys=capsys)[0] == 0


def test_a_csv_without_a_required_column_is_refused_before_any_row_is_read(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(tmp_path, [["HC-3001", "+14155550131", "placed"]], header=["number", "phone", "status"])
    code, _, err = run(settings, "import", str(path), capsys=capsys)
    assert code == 1
    assert "needs a header line with the columns: items" in err


def test_a_csv_with_a_misspelled_column_is_refused(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(
        tmp_path,
        [["HC-3001", "+14155550131", "placed", "1 bag", "x"]],
        header=["number", "phone", "status", "items", "etaa"],
    )
    code, _, err = run(settings, "import", str(path), capsys=capsys)
    assert code == 1
    assert "unknown columns: etaa" in err


def test_a_csv_row_with_a_bad_phone_is_reported_by_its_row_number(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(
        tmp_path,
        [["HC-3001", "+14155550131", "placed", "1 bag", ""], ["HC-3002", "12345", "placed", "1 bag", ""]],
    )
    code, _, err = run(settings, "import", str(path), capsys=capsys)
    assert code == 1
    assert "row 2: phone is not a valid E.164 number" in err
    assert stored(settings) == {}


# --- the file itself -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("orders.txt", "[]", "must end in .json or .csv"),
        ("orders.json", "{not json", "is not valid JSON"),
        ("orders.json", '{"number": "HC-3001"}', "must hold a JSON list of orders"),
        ("orders.json", "[]", "has no orders"),
        ("orders.csv", "", "needs a header line"),
    ],
)
def test_a_file_that_cannot_be_used_is_refused_in_one_line(
    settings: Settings, tmp_path: Path, name: str, content: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / name
    path.write_text(content)
    code, _, err = run(settings, "import", str(path), capsys=capsys)
    assert code == 1
    assert message in err
    assert stored(settings) == {}


def test_a_missing_file_is_refused(settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(settings, "import", str(tmp_path / "none.json"), capsys=capsys)
    assert (code, err.strip()) == (1, "none.json cannot be read.")


def test_read_rows_refuses_a_file_that_is_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_json(tmp_path, [order()])
    monkeypatch.setattr("support_bot.orderimport.MAX_FILE_BYTES", 10)
    with pytest.raises(OrderFileError, match="larger than"):
        read_rows(path)


# --- list ------------------------------------------------------------------------------------


def test_list_shows_every_order_with_a_masked_phone(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    run(settings, "import", str(REPO_ROOT / "orders.example.json"), capsys=capsys)
    code, out, _ = run(settings, "list", capsys=capsys)
    assert code == 0
    assert out.index("HC-2001") < out.index("HC-2002") < out.index("HC-2003")
    assert "+1***0121" in out
    assert "shipped" in out
    assert "2026-12-18" in out
    assert "3 order(s)." in out
    assert "+14155550121" not in out


def test_list_on_an_empty_database_says_how_to_load_orders(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(settings, "list", capsys=capsys)
    assert code == 0
    assert "orders import FILE" in out


def test_a_database_that_cannot_be_opened_is_reported_without_its_address(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    broken = Settings.model_validate(
        {
            "database_url": "postgresql://bot:hunter2-password@127.0.0.1:9/support",
            "admin_password": "a long enough password",
            "session_secret": "s" * 32,
        }
    )
    code, _, err = run(broken, "import", str(write_json(tmp_path, [order()])), capsys=capsys)
    assert code == 1
    assert "Could not open the database" in err
    assert "hunter2-password" not in err
