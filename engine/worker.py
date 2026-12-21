"""cgt-calc worker — the ONLY module that imports cgt_calc, always run as a
short-lived subprocess (`python -m engine.worker job.json result.json`).

Isolation matters because the library is not web-safe: it mutates the global
decimal context, SpinOffHandler falls back to input() for unknown spin-offs,
and SchwabParser keeps class-level mutable state. A fresh process per run makes
all of that harmless.

Job JSON:
  {"mode": "validate", "account_type": ..., "file": path}
  {"mode": "calculate", "tax_year": int, "files": {schwab|schwab_award|
   schwab_equity_award_json|freetrade|hl_dir|interactive_brokers|mssb_dir|
   sharesight_dir|trading212_dir|vanguard|raw: path}, "spin_offs": {dst: src},
   "exchange_rates_file": path, "isin_translation_file": path,
   "work_dir": path, "pdf_path": path|null, "balance_check": bool,
   "exempt_securities": [ticker|ISIN, ...], "interest_fund_tickers": [ticker, ...]}

Result JSON: {"ok": true, ...} or {"ok": false, "error": {"type", "message", ...}}.
Written to the result file, never stdout (the library prints to stdout).
"""

import decimal
import json
import logging
import os
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from cgt_calc.exceptions import CgtError, InvalidTransactionError

from core.estimator import KNOWN_INTEREST_FUNDS, OFFSHORE_ISIN_PREFIXES
from engine.serialize import serialize_report


class UnknownSpinOffError(Exception):
    def __init__(self, symbol: str):
        super().__init__(f"Unknown spin-off source for {symbol}")
        self.symbol = symbol


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _capture_warnings() -> _ListHandler:
    handler = _ListHandler()
    logging.getLogger().addHandler(handler)
    return handler


def _patch_spin_off_handler():
    """Unknown spin-offs must raise (with the symbol), never prompt via input()."""
    from cgt_calc.spin_off_handler import SpinOffHandler

    def get_spin_off_source(self, symbol, *args, **kwargs):
        if symbol in self.cache:
            return self.cache[symbol]
        raise UnknownSpinOffError(symbol)

    SpinOffHandler.get_spin_off_source = get_spin_off_source


def _tx_stats(transactions) -> dict:
    dates = [t.date for t in transactions]
    return {
        "tx_count": len(transactions),
        "date_min": min(dates).isoformat() if dates else None,
        "date_max": max(dates).isoformat() if dates else None,
    }


# The HL parser refuses a buy/sell whose contract note is not in the same
# directory. On upload the note is often not there yet (it is a separate file),
# so validation collects the references instead of failing — see
# core.coverage.HL_MISSING_NOTES_PREFIX, which clears them again once the notes
# arrive.
_HL_NO_NOTE = re.compile(r"Cannot find contract note pdf for transaction (\S+)")
# cgt-calc reads a contract note's figures but not its date (the CSV row has
# that). An upload on its own still wants the date, for coverage.
_HL_NOTE_DATE = re.compile(r"Date[^\d]*(\d{2}/\d{2}/\d{4})", re.IGNORECASE)

# Reports Morgan Stanley and Sharesight recognise only by filename. Uploading
# anything else silently contributes nothing, so say so at upload time.
_REQUIRED_FILENAMES = {
    "morgan_stanley_awards": ("Releases Report.csv", "Withdrawals Report.csv"),
    "sharesight": ("All Trades Report*.csv", "Taxable Income Report*.csv"),
}


def _hl_note_date(path: Path) -> date | None:
    """The trade date printed on an HL contract note, if it can be read."""
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    match = _HL_NOTE_DATE.search(text)
    return datetime.strptime(match.group(1), "%d/%m/%Y").date() if match else None


def _validate_hl(path: Path, warnings: list[str]) -> dict:
    """Parse one HL upload: a Transaction Summary CSV, or a contract-note PDF
    (which carries no transactions of its own — it prices a CSV row)."""
    from cgt_calc.exceptions import ParsingError
    from cgt_calc.model import BrokerTransaction, CurrencyCode
    from cgt_calc.parsers.hl import HargreavesLansdownParser

    from core.coverage import HL_MISSING_NOTES_PREFIX, HL_MISSING_NOTES_SUFFIX

    if path.suffix.lower() == ".pdf":
        # Parsed for its figures, which is what refuses a note cgt-calc cannot read.
        HargreavesLansdownParser._parse_pdf(path)  # noqa: SLF001
        note_date = _hl_note_date(path)
        reference = path.name.split("_", 1)[0]
        if "_" not in path.name or not reference[1:].isdigit():
            warnings.append(
                f"'{path.name}' does not start with a trade reference, so no trade will "
                "ever match it. Rename a copy to '<reference>_note.pdf' (the reference "
                "is the CSV's Reference column, e.g. B302087054) and upload that."
            )
        if note_date is None:
            warnings.append(
                "No trade date could be read from this contract note; check it is the "
                "original text PDF from HL rather than a scan or a print-out."
            )
        day = note_date.isoformat() if note_date else None
        return {"tx_count": 0, "date_min": day, "date_max": day}

    missing: list[str] = []
    original = HargreavesLansdownParser.read_row.__func__

    def tolerant_read_row(cls, row, file_path):
        try:
            return original(cls, row, file_path)
        except ParsingError as e:
            match = _HL_NO_NOTE.search(str(e))
            if not match:
                raise
            missing.append(match.group(1))
            # Keep the row: its date is real coverage, and the trade is only
            # unpriced until its note is uploaded.
            return BrokerTransaction(
                date=datetime.strptime(row["Trade date"], "%d/%m/%Y").date(),
                action=cls._determine_action_type(row["Reference"]),  # noqa: SLF001
                symbol=None,
                description=row.get("Description", ""),
                quantity=None,
                price=None,
                fees=Decimal(0),
                amount=None,
                currency=CurrencyCode("GBP"),
                broker=cls.pretty_name,
            )

    HargreavesLansdownParser.read_row = classmethod(tolerant_read_row)
    try:
        transactions = HargreavesLansdownParser.load_from_file(path)
    finally:
        HargreavesLansdownParser.read_row = classmethod(original)
    if missing:
        warnings.append(
            HL_MISSING_NOTES_PREFIX + ", ".join(dict.fromkeys(missing)) + HL_MISSING_NOTES_SUFFIX
        )
    return _tx_stats(transactions)


def _validate_schwab_awards(path: Path) -> dict:
    """Parse a Schwab Equity Awards upload, routed the way cgt-calc routes it.

    The contents decide what it is. An award-price CSV, or a JSON export whose
    every row is a Lapse, only prices the vests in the main history: its
    coverage is the vest dates it prices. A complete export is a history of its
    own and is read as transactions.
    """
    import csv
    import io

    from cgt_calc.parsers.schwab import (
        SchwabParser,
        _award_content,
        _award_prices_from_lines,
        _is_complete_award_export,
    )
    from cgt_calc.parsers.schwab_equity_award_json import (
        SchwabEquityAwardsParser,
        lapse_award_prices,
        lapse_only_rows,
    )

    content = _award_content(path.read_text(encoding=SchwabParser.encoding))
    if not _is_complete_award_export(content, path):
        lines = list(csv.reader(io.StringIO(content)))
        prices = _award_prices_from_lines(lines, path).award_prices
    elif (price_only := lapse_only_rows(content, path)) is not None:
        rows, names = price_only
        prices = lapse_award_prices(rows, path, names)
    else:
        return _tx_stats(SchwabEquityAwardsParser.load_from_file(path))
    dates = sorted(prices)
    return {
        "tx_count": sum(len(v) for v in prices.values()),
        "date_min": dates[0].isoformat() if dates else None,
        "date_max": dates[-1].isoformat() if dates else None,
    }


def _check_required_filename(account_type: str, path: Path) -> None:
    """Reject a report whose filename the parser will not recognise."""
    patterns = _REQUIRED_FILENAMES.get(account_type)
    if not patterns or any(path.match(pattern, case_sensitive=False) for pattern in patterns):
        return
    from cgt_calc.exceptions import ParsingError

    raise ParsingError(
        path,
        f"'{path.name}' is not one of the reports this account takes. The parser "
        f"identifies them by filename: save each export as {' or '.join(patterns)}.",
    )


def run_validate(job: dict) -> dict:
    from cgt_calc.parsers.freetrade import FreetradeParser
    from cgt_calc.parsers.interactive_brokers import InteractiveBrokersParser
    from cgt_calc.parsers.mssb import MSSBParser
    from cgt_calc.parsers.raw import RawParser
    from cgt_calc.parsers.schwab import AwardPrices, SchwabParser
    from cgt_calc.parsers.sharesight import SharesightParser
    from cgt_calc.parsers.trading212 import Trading212Parser
    from cgt_calc.parsers.vanguard import VanguardParser

    handler = _capture_warnings()
    path = Path(job["file"])
    account_type = job["account_type"]
    warnings: list[str] = []

    if account_type == "schwab_individual":
        # Stock Plan Activity rows need award prices, which live in a separate
        # document — for standalone validation fall back to price 0 and warn.
        misses: list[str] = []
        orig_get = AwardPrices.get

        def tolerant_get(self, dt, symbol):
            try:
                return orig_get(self, dt, symbol)
            except KeyError:
                misses.append(f"{symbol} on {dt.isoformat()}")
                return (dt, Decimal(0))

        AwardPrices.get = tolerant_get
        try:
            transactions = SchwabParser.load_from_file(path)
        finally:
            AwardPrices.get = orig_get
        stats = _tx_stats(transactions)
        if misses:
            warnings.append(
                f"{len(misses)} RSU vest rows (stock-plan activity: "
                f"{', '.join(misses[:3])}{', …' if len(misses) > 3 else ''}) have no price "
                "in this file — it comes from the Equity Awards export. Add a "
                "'Schwab — Equity Awards' account and upload that export; this note "
                "disappears once it's there."
            )
        # The library's own "No Schwab Award file provided" is the same fact, said worse.
        handler.messages = [m for m in handler.messages if "schwab award file" not in m.lower()]
    elif account_type == "schwab_awards":
        stats = _validate_schwab_awards(path)
    elif account_type == "freetrade_gia":
        stats = _tx_stats(FreetradeParser.load_from_file(path))
    elif account_type == "hl_fund_share":
        stats = _validate_hl(path, warnings)
    elif account_type in ("raw_csv", "bank_generic"):
        stats = _tx_stats(RawParser.load_from_file(path))
    else:
        parsers = {
            "interactive_brokers": InteractiveBrokersParser,
            "morgan_stanley_awards": MSSBParser,
            "sharesight": SharesightParser,
            "trading212_invest": Trading212Parser,
            "vanguard_gia": VanguardParser,
        }
        parser = parsers.get(account_type)
        if parser is None:
            raise ValueError(f"Unknown account type: {account_type}")
        _check_required_filename(account_type, path)
        stats = _tx_stats(parser.load_from_file(path))

    warnings.extend(handler.messages)
    return {"ok": True, **stats, "warnings": warnings}


def detect_withholding_refunds(transactions) -> list[dict]:
    """Pair sales whose reported amount is short of quantity × price − fees with a
    later positive ADJUSTMENT for the same symbol/currency and the same amount
    (a broker refunding backup withholding). Must run BEFORE the fork's
    convert_to_hmrc_transactions, which overwrites the sale amount."""
    from cgt_calc.model import ActionType

    refunds: list[dict] = []
    adjustments = [
        t
        for t in transactions
        if t.action == ActionType.ADJUSTMENT and t.amount is not None and t.amount > 0
    ]
    for sale in transactions:
        if (
            sale.action != ActionType.SELL
            or sale.amount is None
            or not sale.quantity
            or not sale.price
        ):
            continue
        missing = sale.quantity * sale.price - (sale.fees or Decimal(0)) - sale.amount
        if missing < Decimal("0.50"):
            continue
        for adj in adjustments:
            days = (adj.date - sale.date).days
            if (
                adj.symbol == sale.symbol
                and adj.currency == sale.currency
                and abs(adj.amount - missing) < Decimal("0.05")
                and 0 <= days <= 60
            ):
                refunds.append(
                    {
                        "symbol": sale.symbol,
                        "sale_date": sale.date.isoformat(),
                        "refund_date": adj.date.isoformat(),
                        "amount": str(adj.amount),
                        "currency": sale.currency,
                        "days": days,
                    }
                )
                adjustments.remove(adj)
                break
    return refunds


# ── CGT-exempt securities (TCGA 1992 s115) ─────────────────────────────────────

# A gilt's name is its coupon and redemption year ("1/8% Gilt 2028",
# "4¼% Treasury Gilt 2032", "0⅛% Treasury Stock 2028"); a fund never looks like
# that. Together with a GB ISIN this is specific enough to act on.
_GILT_TITLE = re.compile(
    r"^\s*\d+(?:[/.]\d+|[¼½¾⅛⅜⅝⅞])?\s*%\s*(?:treasury\s+)?(?:gilt|stock)\b.*\b(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
_TBILL_TITLE = re.compile(r"\b(?:uk\s+)?t-?bills?\b|\btreasury\s+bills?\b", re.IGNORECASE)
_ACCRUED = re.compile(
    r"Accrued interest of ([\d.]+) (\w+) in the (purchase|sale) of exempt security "
    r"(\S+) on (\d{4}-\d{2}-\d{2})"
)
AIS_NOMINAL_LIMIT = Decimal(5000)
# Freetrade names a T-bill by its maturity date: "UK T-Bill 15/07/24".
_TBILL_DATE = re.compile(r"(\d{2})/(\d{2})/(\d{2,4})")


def detect_exempt_securities(transactions) -> list[dict]:
    """Gilts and UK Treasury bills among the traded securities, recognised by
    their name and a GB ISIN. Returns [{symbol, isin, kind: gilt|tbill, title}]."""
    from cgt_calc.model import ActionType

    found: dict[str, dict] = {}
    for t in transactions:
        if t.action not in (ActionType.BUY, ActionType.SELL) or not t.symbol:
            continue
        if not (t.isin or "").upper().startswith("GB"):
            continue
        title = strip_action(t.description, t.action)
        if _GILT_TITLE.search(title):
            kind = "gilt"
        elif _TBILL_TITLE.search(title):
            kind = "tbill"
        else:
            continue
        found.setdefault(
            t.symbol, {"symbol": t.symbol, "isin": t.isin, "kind": kind, "title": title}
        )
    return [found[k] for k in sorted(found)]


def peak_nominal_held(transactions, symbols: set[str], tax_year: int) -> Decimal:
    """Largest total nominal of the given securities held at any point in the
    tax year (the Accrued Income Scheme's £5,000 test looks at the total held,
    including positions carried in from before 6 April)."""
    from cgt_calc.model import ActionType

    start, end = date(tax_year, 4, 6), date(tax_year + 1, 4, 5)
    signed = [
        (t.date, (t.quantity or Decimal(0)) * (1 if t.action == ActionType.BUY else -1))
        for t in transactions
        if t.symbol in symbols and t.action in (ActionType.BUY, ActionType.SELL)
    ]
    running = sum((q for d, q in signed if d < start), Decimal(0))
    peak = running
    for _, q in sorted((d, q) for d, q in signed if start <= d <= end):
        running += q
        peak = max(peak, running)
    return peak


def _tax_year_bounds(tax_year: int) -> tuple[date, date]:
    return date(tax_year, 4, 6), date(tax_year + 1, 4, 5)


def tbill_returns(transactions, tbills: list[dict], tax_year: int) -> list[dict]:
    """What each UK T-bill earned and when. A T-bill is bought at a discount and
    redeemed at £1 per unit on the date in its name; brokers rarely export the
    redemption, so it is reconstructed from the purchases. The difference is
    income (a deeply discounted security), not a capital gain. A bill sold
    before maturity earns its sale proceeds minus cost instead."""
    from cgt_calc.model import ActionType

    start, end = _tax_year_bounds(tax_year)
    out = []
    for s in tbills:
        trades = [t for t in transactions if t.symbol == s["symbol"]]
        buys = [t for t in trades if t.action == ActionType.BUY]
        sells = [t for t in trades if t.action == ActionType.SELL]
        if not buys:
            continue
        nominal = sum((t.quantity or Decimal(0) for t in buys), Decimal(0))
        cost = -sum((t.amount or Decimal(0) for t in buys), Decimal(0))
        maturity = None
        m = _TBILL_DATE.search(s.get("title") or "")
        if m:
            d, mo, y = (int(x) for x in m.groups())
            try:
                maturity = date(y + 2000 if y < 100 else y, mo, d)
            except ValueError:
                maturity = None
        if sells:
            event = max(t.date for t in sells)
            proceeds = sum((t.amount or Decimal(0) for t in sells), Decimal(0))
            # A parser that reconstructs the redemption books it as a sale at
            # par; that is a maturity, not an early sale.
            status = "matured" if proceeds == nominal else "sold"
        elif maturity is not None:
            event = maturity
            status = "matured" if maturity <= date.today() else "open"
            proceeds = nominal  # redeemed at par, £1 per unit
        else:
            event, status, proceeds = None, "unknown", None
        out.append(
            {
                "symbol": s["symbol"],
                "title": s.get("title"),
                "maturity": maturity.isoformat() if maturity else None,
                "nominal": str(nominal),
                "cost": str(cost),
                "proceeds": str(proceeds) if proceeds is not None else None,
                "profit": str(proceeds - cost) if proceeds is not None else None,
                "status": status,
                "event_date": event.isoformat() if event else None,
                "in_year": bool(event and start <= event <= end),
            }
        )
    return out


def held_in_year(transactions, tax_year: int) -> set[str]:
    """Symbols with a positive position at some point in the tax year."""
    from cgt_calc.model import ActionType

    start, end = _tax_year_bounds(tax_year)
    adds = {
        ActionType.BUY,
        ActionType.STOCK_ACTIVITY,
        ActionType.SPIN_OFF,
        ActionType.REINVEST_SHARES,
    }
    signed = sorted(
        (t.date, t.symbol, (t.quantity or Decimal(0)) * (1 if t.action in adds else -1))
        for t in transactions
        if t.symbol and (t.action in adds or t.action == ActionType.SELL)
    )
    held: dict[str, Decimal] = {}
    out: set[str] = set()
    for d, symbol, q in signed:
        if d > end:
            break
        if d >= start and held.get(symbol, Decimal(0)) > 0:
            out.add(symbol)
        held[symbol] = held.get(symbol, Decimal(0)) + q
        if d >= start and held[symbol] > 0:
            out.add(symbol)
    out |= {
        s for s, q in held.items() if q > 0 and all(d < start for d, sym, _ in signed if sym == s)
    }
    return out


def offshore_funds_without_eri(
    transactions, symbol_isins: dict, eri_symbols: set[str], tax_year: int
) -> list[dict]:
    """Offshore-domiciled holdings (by ISIN) held in the year with no excess
    reported income entry — their ERI may simply be missing from the data."""
    out = []
    for symbol in sorted(held_in_year(transactions, tax_year)):
        isin = symbol_isins.get(symbol)
        if isin and str(isin)[:2].upper() in OFFSHORE_ISIN_PREFIXES and symbol not in eri_symbols:
            out.append({"symbol": symbol, "isin": str(isin)})
    return out


def exempt_summary(job: dict, transactions, warnings: list[str]) -> tuple[list[str], dict]:
    """Decide which securities the calculator must treat as CGT-exempt and
    gather what the report says about them: the configured list from the job,
    the detected gilts/T-bills, and the accrued-interest lines the engine logs
    for dirty-price gilt trades (Accrued Income Scheme)."""
    detected = detect_exempt_securities(transactions)
    configured = [
        str(s).strip().upper() for s in job.get("exempt_securities", []) if str(s).strip()
    ]
    securities = []
    for d in detected:
        securities.append({**d, "source": "detected"})
    known = {s["symbol"].upper() for s in securities} | {
        (s["isin"] or "").upper() for s in securities
    }
    for name in configured:
        if name not in known:
            securities.append(
                {
                    "symbol": name,
                    "isin": None,
                    "kind": "manual",
                    "title": None,
                    "source": "configured",
                }
            )
    names = sorted({s["symbol"] for s in securities} | set(configured))

    gilts = {s["symbol"] for s in securities if s["kind"] == "gilt"}
    peak = peak_nominal_held(transactions, gilts, job["tax_year"]) if gilts else Decimal(0)
    accrued = []
    for w in warnings:
        m = _ACCRUED.search(w)
        if m:
            amount, ccy, side, symbol, day = m.groups()
            accrued.append(
                {"symbol": symbol, "date": day, "side": side, "amount": amount, "currency": ccy}
            )
    return names, {
        "securities": securities,
        "tbills": tbill_returns(
            transactions, [s for s in securities if s["kind"] == "tbill"], job["tax_year"]
        ),
        "ais_nominal_peak": str(peak),
        "ais_limit": str(AIS_NOMINAL_LIMIT),
        "ais_applies": bool(gilts) and peak > AIS_NOMINAL_LIMIT,
        "accrued_interest": accrued,
    }


def dividend_meta(transactions, converter) -> dict:
    """What each dividend looked like before conversion — currency, gross amount
    and the HMRC monthly rate used — keyed by (date, symbol). The library keeps
    only the GBP figure, and the itemised report table has to show the rate."""
    from cgt_calc.model import ActionType

    out: dict[tuple[str, str], dict] = {}
    for t in transactions:
        if t.action != ActionType.DIVIDEND or not t.symbol or t.amount is None:
            continue
        key = (t.date.isoformat(), t.symbol)
        row = out.setdefault(key, {"currency": t.currency, "gross": Decimal(0), "fx_rate": None})
        if row["currency"] != t.currency:  # two currencies in a day: no single rate
            row["currency"] = None
        row["gross"] += t.amount
    for (day, _symbol), row in out.items():
        if not row["currency"]:
            continue
        if row["currency"] == "GBP":
            row["fx_rate"] = "1"
            continue
        try:
            row["fx_rate"] = str(
                converter.currency_to_gbp_rate(row["currency"], date.fromisoformat(day))
            )
        except Exception:  # noqa: BLE001 — a missing rate is a blank column, not a failure
            row["fx_rate"] = None
    return {k: {**v, "gross": str(v["gross"])} for k, v in out.items()}


# What each key of a job's "files" is passed to cgt-calc as. engine.runner builds
# the files under these keys; a `_dir` one is a directory of reports.
FILE_FLAGS = {
    "schwab": "--schwab-file",
    "schwab_award": "--schwab-award-file",
    "schwab_equity_award_json": "--schwab-equity-award-json",
    "freetrade": "--freetrade-file",
    "hl_dir": "--hl-dir",
    "interactive_brokers": "--interactive-brokers-file",
    "mssb_dir": "--mssb-dir",
    "sharesight_dir": "--sharesight-dir",
    "trading212_dir": "--trading212-dir",
    "vanguard": "--vanguard-file",
    "raw": "--raw-file",
    "eri_raw": "--eri-raw-file",
}


def held_interest_funds(tickers: list[str], transactions) -> list[str]:
    """The curated bond funds this history actually trades.

    The app keeps one list of funds whose distributions are interest
    (core.estimator), and cgt-calc warns about every fund it is given that
    matches nothing, so only the ones in these documents are passed on.
    """
    traded = {t.symbol.upper() for t in transactions if t.symbol}
    return [ticker for ticker in tickers if ticker.upper() in traded]


def exempt_tickers(names: list[str], transactions) -> list[str]:
    """The tickers cgt-calc is to treat as CGT-exempt (--cgt-exempt-tickers).

    The app lets a security be named by ticker or by ISIN; cgt-calc takes
    tickers. An ISIN becomes every ticker its rows trade under, and a name that
    matches no row is passed on as given, for cgt-calc to warn about.
    """
    wanted = {name.upper() for name in names}
    tickers: set[str] = set()
    for t in transactions:
        if t.symbol and (t.symbol.upper() in wanted or (t.isin or "").upper() in wanted):
            tickers.add(t.symbol)
    matched = {t.symbol.upper() for t in transactions if t.symbol in tickers} | {
        (t.isin or "").upper() for t in transactions if t.symbol in tickers
    }
    return sorted(tickers | (wanted - matched))


def run_calculate(job: dict) -> dict:
    from cgt_calc.args_parser import create_parser, parse_arguments
    from cgt_calc.currency_converter import CurrencyConverter
    from cgt_calc.current_price_fetcher import CurrentPriceFetcher
    from cgt_calc.isin_converter import IsinConverter
    from cgt_calc.main import CapitalGainsCalculator
    from cgt_calc.parsers.broker_registry import BrokerRegistry
    from cgt_calc.render_pdf import render_pdf
    from cgt_calc.share_prices import SharePrices
    from cgt_calc.spin_off_handler import SpinOffHandler

    _patch_spin_off_handler()
    # Same strictness as the CLI's main(): mixing Decimal and float raises.
    decimal.getcontext().traps[decimal.FloatOperation] = True

    os.chdir(job["work_dir"])  # any library relative writes land here
    handler = _capture_warnings()

    argv = ["--year", str(job["tax_year"]), "--no-report"]
    for key, flag in FILE_FLAGS.items():
        if job["files"].get(key):
            argv += [flag, job["files"][key]]
    argv += ["--exchange-rates-file", job["exchange_rates_file"]]
    argv += ["--isin-translation-file", job["isin_translation_file"]]
    argv += ["--spin-offs-file", os.path.join(job["work_dir"], "spin_offs.csv")]
    # Bond funds and bond ETFs distribute interest, not dividends. Telling the
    # library keeps its own totals and PDF in step with core.estimator, which
    # classifies the same holdings for the report.
    interest_funds = job.get("interest_fund_tickers") or sorted(KNOWN_INTEREST_FUNDS)
    if interest_funds:
        argv += ["--interest-fund-tickers", ",".join(interest_funds)]
    if not job.get("balance_check", True):
        argv.append("--no-balance-check")
    args = parse_arguments(create_parser(), argv)

    # Mirror cgt_calc.cli.calculate_cgt, but keep the report object.
    isin_converter = IsinConverter(args.isin_translation_file)
    broker_transactions = BrokerRegistry.load_all_transactions(args, isin_converter)
    refunds = detect_withholding_refunds(broker_transactions)
    exempt_names, _ = exempt_summary(job, broker_transactions, [])
    currency_converter = CurrencyConverter.create(args.exchange_rates_file)
    share_prices = SharePrices(args.prices_file)
    price_fetcher = CurrentPriceFetcher(
        currency_converter, historical_prices_data=share_prices.closing_prices()
    )
    spin_off_handler = SpinOffHandler(args.spin_offs_file)
    spin_off_handler.cache.update(job.get("spin_offs", {}))

    calculator = CapitalGainsCalculator(
        args.year,
        currency_converter,
        isin_converter,
        price_fetcher,
        spin_off_handler,
        share_prices,
        held_interest_funds(args.interest_fund_tickers, broker_transactions),
        cgt_exempt_tickers=exempt_tickers(exempt_names, broker_transactions),
        balance_check=args.balance_check,
        calc_unrealized_gains=False,
    )
    report = calculator.calculate(broker_transactions)

    pdf_rendered = False
    if job.get("pdf_path"):
        # As cgt-calc's own command line: the PDF is the record to file with a
        # return, so it is not written while a figure is missing or provisional.
        if report.eri_missing:
            handler.messages.append(
                "PDF not rendered: the excess reported income of a fund held this year "
                "is missing from cgt-calc's data, so the figures are incomplete."
            )
        elif report.eri_estimated_until is not None:
            handler.messages.append(
                "PDF not rendered: excess reported income is converted at a provisional "
                f"rate until {report.eri_estimated_until.isoformat()}; recalculate after "
                "that date for the final figures."
            )
        else:
            try:
                render_pdf(report, output_path=Path(job["pdf_path"]))
                pdf_rendered = True
            except CgtError as e:
                handler.messages.append(f"PDF not rendered: {e}")

    symbol_isins = dict(isin_converter.get_symbol_to_isin_map())
    for t in broker_transactions:
        if t.symbol and t.isin and t.symbol not in symbol_isins:
            symbol_isins[t.symbol] = t.isin
    bundle = serialize_report(
        report, symbol_isins, dividend_meta(broker_transactions, currency_converter)
    )
    bundle["refunds"] = refunds
    _, bundle["exempt"] = exempt_summary(job, broker_transactions, handler.messages)
    bundle["offshore_funds_without_eri"] = offshore_funds_without_eri(
        broker_transactions,
        symbol_isins,
        {e["symbol"] for e in bundle["eri_distributions"]},
        job["tax_year"],
    )
    # The accrued-interest lines are carried structured in bundle["exempt"].
    handler.messages = [m for m in handler.messages if not _ACCRUED.search(m)]
    bundle["warnings"] = handler.messages + bundle.get("warnings", [])
    bundle["meta"] = {
        "files": {k: os.path.basename(v) for k, v in job["files"].items() if v},
        "balance_check": job.get("balance_check", True),
        "generated": date.today().isoformat(),
    }
    return {"ok": True, "bundle": bundle, "pdf_rendered": pdf_rendered}


# The balance check fails with one long string: a headline, then the account's
# cash ledger (each transaction as cgt-calc prints it, then its running
# balance), then advice for the command line. The UI gets the headline as fields
# and the ledger as rows.
_BALANCE_HEADER = re.compile(
    r"Reached a negative balance of (?P<balance>-?\d+(?:\.\d+)?) (?P<currency>[A-Z]{3}) "
    r"for broker (?P<broker>.+?) at the end of (?P<day>\d{4}-\d{2}-\d{2}) "
    r"after processing the following transactions:\n"
)
_BALANCE_ADVICE = "\nA negative balance usually means"
_BALANCE_ROW = "Balance after transaction="
# One row as BrokerTransaction.__str__ prints it: "2024-05-01 Buy 10 TST, price
# 20 GBP, amount -201.5, fees 1.5", then, indented, "Broker "description" (ISIN
# ...), read from ...".
_ROW_HEAD = re.compile(r"^(?P<day>\d{4}-\d{2}-\d{2}) (?P<what>[^,]+)(?P<money>.*)$")
_ROW_AMOUNT = re.compile(r"\bamount (-?\d+(?:\.\d+)?)")
_ROW_DESCRIPTION = re.compile(r'^\S.*? "(?P<description>.*)"(?: \(ISIN [^)]*\))?(?:,|$)')


def strip_action(description: str | None, action) -> str:
    """A parser's description with the action it appends taken off again.

    cgt-calc parsers write "<title> <action>", the action as it prints: "Buy"
    now, "ActionType.BUY" in older versions.
    """
    text = (description or "").strip()
    for suffix in (f" {action}", f" ActionType.{getattr(action, 'name', action)}"):
        if text.endswith(suffix):
            return text[: -len(suffix)].strip()
    return text


def _action_words() -> list[tuple[str, str]]:
    """Each action as cgt-calc prints it in a row, longest first, with its name."""
    from cgt_calc.model import ActionType

    return sorted(((str(a), a.name) for a in ActionType), key=lambda p: -len(p[0]))


def _parse_ledger_row(head: str, where: str | None) -> dict:
    """The fields the UI shows, from one row as cgt-calc prints it."""
    match = _ROW_HEAD.match(head)
    if not match:
        return {"note": head}
    what = match["what"]
    action = symbol = None
    for words, name in _action_words():
        if what == words or what.startswith(words + " "):
            action, rest = name, what[len(words) :].split()
            # What follows is the quantity, then the symbol, either optional.
            if rest and not re.fullmatch(r"-?\d+(?:\.\d+)?", rest[-1]):
                symbol = rest[-1]
            break
    amount = _ROW_AMOUNT.search(match["money"])
    described = _ROW_DESCRIPTION.match(where or "")
    return {
        "date": match["day"],
        "action": action,
        "symbol": symbol,
        "description": (
            strip_action(described["description"], _printed(action)) or None if described else None
        ),
        "amount": amount.group(1) if amount else None,
        "balance": None,
    }


def _printed(name: str | None) -> str:
    """How cgt-calc prints the action called `name`."""
    for words, action_name in _action_words():
        if action_name == name:
            return words
    return name or ""


def parse_balance_ledger(body: str) -> list[dict]:
    rows: list[dict] = []
    head: str | None = None
    where: str | None = None

    def flush():
        nonlocal head, where
        if head is not None:
            rows.append(_parse_ledger_row(head, where))
        head = where = None

    for raw in body.splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if line.startswith(_BALANCE_ROW):
            flush()
            if rows:
                rows[-1]["balance"] = line[len(_BALANCE_ROW) :]
        elif line.startswith("..."):  # "... N earlier transaction(s) omitted ..."
            flush()
            rows.append({"note": line.strip(". ")})
        elif head is not None and indent > 2:
            where = line if where is None else where
        else:
            flush()
            head = line
    flush()
    return rows


def describe_transaction(t) -> dict:
    """Flatten a BrokerTransaction for the API (money as strings)."""

    def money(v):
        return None if v is None else str(v)

    return {
        "date": t.date.isoformat(),
        "action": t.action.name,
        "symbol": t.symbol,
        "isin": t.isin,
        "description": t.description,
        "quantity": money(t.quantity),
        "price": money(t.price),
        "fees": money(t.fees),
        "amount": money(t.amount),
        "currency": t.currency,
        "broker": t.broker,
    }


def describe_error(e: Exception) -> dict:
    if isinstance(e, UnknownSpinOffError):
        return {"type": "unknown_spin_off", "symbol": e.symbol, "message": str(e)}
    if isinstance(e, InvalidTransactionError):
        # cgt-calc prints the transaction on the lines under the message; the
        # UI shows it as fields instead.
        text = str(e)
        printed = f"\n{e.transaction}"
        message = text[: -len(printed)] if text.endswith(printed) else text
        return {
            "type": type(e).__name__,
            "message": message,
            "transaction": describe_transaction(e.transaction),
        }
    if isinstance(e, CgtError):
        text = str(e)
        m = _BALANCE_HEADER.match(text)
        if m:
            body = text[m.end() :].split(_BALANCE_ADVICE)[0]
            return {
                "type": "negative_balance",
                "message": (
                    f"{m['broker']}'s running {m['currency']} cash balance goes negative "
                    f"({m['balance']}) on {m['day']}, so money left the account that your "
                    "documents never show arriving."
                ),
                "broker": m["broker"],
                "currency": m["currency"],
                "balance": m["balance"],
                "ledger": parse_balance_ledger(body),
            }
        return {"type": type(e).__name__, "message": text}
    return {"type": "unexpected", "message": f"{type(e).__name__}: {e}"}


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    job_path, result_path = sys.argv[1], sys.argv[2]
    with open(job_path) as f:
        job = json.load(f)
    try:
        if job["mode"] == "validate":
            result = run_validate(job)
        elif job["mode"] == "calculate":
            result = run_calculate(job)
        else:
            raise ValueError(f"Unknown mode: {job['mode']}")
    except Exception as e:  # noqa: BLE001 — every failure must become a structured result
        logging.exception("worker failed")
        result = {"ok": False, "error": describe_error(e)}
    with open(result_path, "w") as f:
        json.dump(result, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
