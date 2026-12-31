"""describe_error turns engine exceptions into the structured error the UI
renders; an InvalidTransactionError carries its row as fields rather than as a
Python repr glued to the message."""

from datetime import date
from decimal import Decimal

from cgt_calc.exceptions import CgtError, InvalidTransactionError, QuantityMissingError
from cgt_calc.model import ActionType, BrokerTransaction

from engine.worker import describe_error

TX = BrokerTransaction(
    date=date(2023, 5, 17),
    action=ActionType.BUY,
    symbol="IE00B3VWLG82",
    description="MSCI UK Small Cap ActionType.BUY",
    quantity=Decimal("1.00000000"),
    price=Decimal(0),
    fees=Decimal(0),
    amount=Decimal("-0"),
    currency="GBP",
    broker="Freetrade",
    isin="IE00B3VWLG82",
)


def test_invalid_transaction_error_is_structured():
    err = InvalidTransactionError(
        TX, "Ticker IE00B3VWLG82 does not match existing mapping: ISIN is linked to CUKS"
    )
    out = describe_error(err)
    assert out["type"] == "InvalidTransactionError"
    assert out["message"] == (
        "Ticker IE00B3VWLG82 does not match existing mapping: ISIN is linked to CUKS"
    )
    assert "FreetradeTransaction(" not in out["message"]
    assert "BrokerTransaction(" not in out["message"]
    assert out["transaction"] == {
        "date": "2023-05-17",
        "action": "BUY",
        "symbol": "IE00B3VWLG82",
        "isin": "IE00B3VWLG82",
        "description": "MSCI UK Small Cap ActionType.BUY",
        "quantity": "1.00000000",
        "price": "0",
        "fees": "0",
        "amount": "-0",
        "currency": "GBP",
        "broker": "Freetrade",
    }


def test_subclasses_keep_their_own_type_name():
    out = describe_error(QuantityMissingError(TX))
    assert out["type"] == "QuantityMissingError"
    assert out["message"] == "Quantity missing."
    assert out["transaction"]["symbol"] == "IE00B3VWLG82"


def test_plain_cgt_error_keeps_full_message():
    out = describe_error(CgtError("Something\nmulti-line"))
    assert out == {"type": "CgtError", "message": "Something\nmulti-line"}


def _freetrade_csv(path, rows: list[dict]) -> str:
    """Write a Freetrade export with every column, the rest of each row blank."""
    import csv

    from cgt_calc.parsers.freetrade import COLUMNS

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([row.get(c, "") for c in COLUMNS])
    return str(path)


def test_negative_balance_becomes_a_headline_plus_ledger_rows(tmp_path):
    """A real balance-check failure, through the worker: a top-up, then a
    T-bill bought for more than it, as a Freetrade ledger short of a deposit.
    August, because the engine funds bills rolled in from Freetrade's old
    Treasury section in June and July 2024 itself."""
    import json
    import os
    import subprocess
    import sys

    from core import paths

    paths.ensure_dirs()
    export = _freetrade_csv(
        tmp_path / "freetrade.csv",
        [
            # newest first, as Freetrade exports
            {
                "Title": "UK T-Bill 09/09/24",
                "Type": "ORDER",
                "Timestamp": "2024-08-09T07:47:48",
                "Account Currency": "GBP",
                "Total Amount": "3035.83",
                "Buy / Sell": "BUY",
                "Ticker": "GB00BP243M73",
                "ISIN": "GB00BP243M73",
                "Price per Share in Account Currency": "0.99602511",
                "Stamp Duty": "0",
                "Quantity": "3047.95",
                "Instrument Currency": "GBP",
                "Total Shares Amount": "3035.83",
                "Price per Share": "0.99602511",
                "FX Rate": "1",
                "Base FX Rate": "1",
                "FX Fee (BPS)": "0",
                "FX Fee Amount": "0",
            },
            {
                "Title": "Top up",
                "Type": "TOP_UP",
                "Timestamp": "2023-09-14T09:00:00",
                "Account Currency": "GBP",
                "Total Amount": "1000.00",
            },
        ],
    )
    work_dir = str(tmp_path / "work")
    os.makedirs(work_dir)
    job = {
        "mode": "calculate",
        "tax_year": 2024,
        "files": {"freetrade": export},
        "spin_offs": {},
        "exchange_rates_file": str(tmp_path / "rates.csv"),
        "isin_translation_file": str(tmp_path / "isin.csv"),
        "work_dir": work_dir,
        "pdf_path": None,
        "balance_check": True,
    }
    job_path, result_path = tmp_path / "job.json", tmp_path / "result.json"
    job_path.write_text(json.dumps(job))
    subprocess.run(
        [sys.executable, "-m", "engine.worker", str(job_path), str(result_path)],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        capture_output=True,
        timeout=180,
        check=False,
    )
    result = json.loads(result_path.read_text())
    assert not result["ok"]
    out = result["error"]
    assert out["type"] == "negative_balance", out
    assert out["broker"] == "Freetrade"
    assert out["currency"] == "GBP"
    assert out["balance"] == "-2035.83"
    # The headline is one readable sentence, not the ledger or the CLI advice.
    assert "--no-balance-check" not in out["message"]
    assert "Balance after" not in out["message"]
    assert len(out["message"]) < 200
    assert out["ledger"] == [
        {
            "date": "2023-09-14",
            "action": "TRANSFER",
            "symbol": None,
            "description": "Top up",
            # As cgt-calc prints it: trailing zeros dropped. The UI formats it.
            "amount": "1000",
            "balance": "1000.00",
        },
        {
            "date": "2024-08-09",
            "action": "BUY",
            "symbol": "GB00BP243M73",
            "description": "UK T-Bill 09/09/24",
            "amount": "-3035.83",
            "balance": "-2035.83",
        },
    ]


def test_an_omitted_rows_note_is_kept_as_a_note():
    from engine.worker import parse_balance_ledger

    assert parse_balance_ledger("  ... 3 earlier transaction(s) omitted ...\n") == [
        {"note": "3 earlier transaction(s) omitted"}
    ]


def test_other_calculation_errors_are_untouched():
    from cgt_calc.exceptions import CalculationError

    out = describe_error(CalculationError("Ambiguous quantity"))
    assert out == {"type": "CalculationError", "message": "Ambiguous quantity"}


def test_a_ledger_row_with_fees_keeps_its_amount_whole():
    """The amount is followed by ", fees": the comma is not part of the number."""
    from engine.worker import parse_balance_ledger

    body = (
        "  2024-05-01 Buy 10 TST, price 20 GBP, amount -201.5, fees 1.5\n"
        '    Freetrade "Buy Test Buy" (ISIN GB0000000001), read from row 3 of /x.csv\n'
        "  Balance after transaction=-101.50\n"
    )
    assert parse_balance_ledger(body) == [
        {
            "date": "2024-05-01",
            "action": "BUY",
            "symbol": "TST",
            "description": "Buy Test",
            "amount": "-201.5",
            "balance": "-101.50",
        }
    ]


def test_bills_rolled_from_freetrades_old_treasury_section_pass_the_balance_check(tmp_path):
    """The export has the bills but not the money that paid for them; the engine
    adds it, so the check passes and the report warns about the unseen income."""
    import json
    import os
    import subprocess
    import sys

    from core import paths
    from core.notices import build_notices

    paths.ensure_dirs()

    def cash(kind, timestamp, amount):
        return {
            "Title": kind,
            "Type": kind,
            "Timestamp": timestamp,
            "Account Currency": "GBP",
            "Total Amount": amount,
        }

    def bill(title, timestamp, isin, cost, face):
        price = str(Decimal(cost) / Decimal(face))
        return {
            **cash("ORDER", timestamp, cost),
            "Title": title,
            "Buy / Sell": "BUY",
            "Ticker": isin,
            "ISIN": isin,
            "Price per Share in Account Currency": price,
            "Quantity": face,
            "Instrument Currency": "GBP",
            "Total Shares Amount": cost,
            "Price per Share": price,
        }

    export = _freetrade_csv(
        tmp_path / "freetrade.csv",
        [
            bill("UK T-Bill 27/08/24", "2024-07-26T08:17:39", "GB00BP24LW30", "1020.12", "1024.30"),
            bill("UK T-Bill 12/08/24", "2024-07-12T07:42:00", "GB00BP24DZ03", "3047.95", "3060.07"),
            bill("UK T-Bill 29/07/24", "2024-06-28T07:53:59", "GB00BP248T97", "1016.06", "1020.12"),
            bill("UK T-Bill 15/07/24", "2024-06-14T07:47:48", "GB00BP243M73", "3035.83", "3047.95"),
            cash("TOP_UP", "2023-09-14T18:06:03", "503.12"),
        ],
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    job = {
        "mode": "calculate",
        "tax_year": 2024,
        "files": {"freetrade": export},
        "spin_offs": {},
        "exchange_rates_file": str(tmp_path / "rates.csv"),
        "isin_translation_file": str(tmp_path / "isin.csv"),
        "work_dir": str(work_dir),
        "pdf_path": None,
        "balance_check": True,
    }
    job_path, result_path = tmp_path / "job.json", tmp_path / "result.json"
    job_path.write_text(json.dumps(job))
    subprocess.run(
        [sys.executable, "-m", "engine.worker", str(job_path), str(result_path)],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        capture_output=True,
        timeout=180,
        check=False,
    )
    result = json.loads(result_path.read_text())
    assert result["ok"], result
    notices = build_notices(result["bundle"]["warnings"], tax_year=2024)
    (moved,) = [n for n in notices if n["key"] == "tbill_old_treasury_section"]
    assert "[[£4,051.89]]" in moved["summary"]
