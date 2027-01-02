from core.notices import build_notices

# As cgt-calc words them: the transaction on the line under the message.
DISCREPANCY = (
    "Amount discrepancy for 2025-02-25 Sell 70 META, price 652.795 USD, amount 34727.41, "
    "fees 1.28\n"
    '  Charles Schwab "META PLATFORMS INC CLASS A", read from row 12 of /data/schwab.csv: '
    "supplied=34727.41, calculated=45694.370. Using calculated amount for CGT purposes."
)
TREATY_1 = (
    "Tax of USD 10.65 withheld from the META dividend on 2024-03-26 does not match the "
    "USD 5.33 (15.000000%) that cgt-calc expects for USA, so the report gives it no "
    "treaty relief. Check the tax against your broker's statement and work out any "
    "relief outside cgt-calc."
)
TREATY_2 = (
    "Tax of USD 12.30 withheld from the META dividend on 2024-06-26 does not match the "
    "USD 6.15 (15.000000%) that cgt-calc expects for USA, so the report gives it no "
    "treaty relief. Check the tax against your broker's statement and work out any "
    "relief outside cgt-calc."
)


def bnb(*matches: tuple[str, str]) -> dict:
    """A bundle whose META disposals the 30-day rule matched: (sold, bought again)."""
    return {
        "disposals": [
            {
                "date": sold,
                "symbol": "META",
                "entries": [{"rule": "BED_AND_BREAKFAST", "bnb_date": rebought}],
            }
            for sold, rebought in matches
        ]
    }


BNB_1 = ("2023-05-10", "2023-05-16")
BNB_2 = ("2024-02-09", "2024-02-16")


def test_discrepancy_is_human():
    [n] = build_notices([DISCREPANCY])
    assert n["kind"] == "warning"
    assert n["category"] == "amount_adjusted"
    assert "[[25 Feb 2025]]" in n["title"]
    assert "[[$34,727.41]]" in n["summary"]
    assert "[[70]]" in n["summary"]
    assert "[[$652.795]]" in n["summary"]
    assert "[[$45,694.37]]" in n["summary"]
    assert "SchwabTransaction" not in n["title"] + n["summary"]
    assert n["raw"] == [DISCREPANCY]


def test_bnb_grouped_and_informational():
    [n] = build_notices([], bundle=bnb(BNB_1, BNB_2))
    assert n["kind"] == "info"
    assert n["count"] == 2
    assert n["occurrences"][0] == "Sold [[10 May 2023]], bought again [[16 May 2023]]"
    assert "[[META]]" in n["title"]


def test_treaty_grouped_with_rate_and_overpayment():
    [n] = build_notices([TREATY_1, TREATY_2])
    assert n["kind"] == "warning"
    assert n["count"] == 2
    assert "[[30%]]" in n["summary"]
    assert "[[15%]]" in n["summary"]
    # (10.65-5.33) + (12.30-6.15) = 11.47
    assert "[[$11.47]]" in n["summary"]
    assert "W-8BEN" in n["action"]
    assert "_expected" not in n


def test_unknown_message_preserved():
    [n] = build_notices(["Something odd happened"])
    assert n["kind"] == "warning"
    assert n["summary"] == "Something odd happened"


def test_sorted_warnings_before_info():
    notices = build_notices([DISCREPANCY, TREATY_1], bundle=bnb(BNB_1))
    assert [n["kind"] for n in notices] == ["warning", "warning", "info"]


def test_keys_are_stable_and_url_safe():
    import re

    for n in build_notices(
        [DISCREPANCY, TREATY_1, "Cash balance didn't reconcile — x", "odd"], bundle=bnb(BNB_1)
    ):
        assert re.match(r"^[A-Za-z0-9_.\-]+$", n["key"]), n["key"]
    [n] = build_notices([DISCREPANCY])
    assert n["key"] == "amount_adjusted__META__2025-02-25"


def test_resolution_verifies_sell_to_cover_arithmetic():
    from core.notices import apply_resolutions

    notices = build_notices([DISCREPANCY], bundle=bnb(BNB_1))
    resolutions = {
        "amount_adjusted__META__2025-02-25": {
            "note": "backup withholding",
            "data": {"principal": "45695.65", "withholding": "10966.96", "reason": "backup"},
            "evidence_name": "trade.pdf",
            "created_at": "2026-08-26 10:00:00",
        }
    }
    apply_resolutions(notices, resolutions)
    # fully verified notices sort last
    assert notices[-1]["category"] == "amount_adjusted"
    res = notices[-1]["resolution"]
    assert res["status"] == "verified"
    assert res["verified"] is True
    labels = {c["label"]: c["status"] for c in res["checks"]}
    assert labels["Principal matches quantity × price"] == "ok"
    assert labels["Withholding explains the missing amount"] == "ok"
    assert labels["Tax treatment"] == "info"
    assert "$45,694.37 (after $1.28 fees) − $10,966.96 = $34,727.41" in res["check"]
    assert notices[0]["resolution"] is None
    assert notices[0]["verification"]["fields"] == []  # info notice: nothing to verify


def test_resolution_flags_mismatch():
    from core.notices import apply_resolutions

    notices = build_notices([DISCREPANCY])
    apply_resolutions(
        notices,
        {
            "amount_adjusted__META__2025-02-25": {
                "note": "",
                "data": {"withholding": "100"},
                "evidence_name": None,
                "created_at": "",
            }
        },
    )
    res = notices[0]["resolution"]
    assert res["status"] == "mismatch"
    assert res["verified"] is False
    assert "off by" in res["check"]
    assert "Principal" in " ".join(res["missing"])


def test_partial_resolution_stays_open():
    from core.notices import apply_resolutions

    notices = build_notices([TREATY_1])
    apply_resolutions(
        notices,
        {
            "withholding__META": {
                "note": "looking",
                "data": {},
                "evidence_name": None,
                "created_at": "",
            }
        },
    )
    assert notices[0]["resolution"]["status"] == "partial"
    assert notices[0]["resolution"]["checks"][0]["status"] == "pending"


def test_discrepancy_detects_backup_withholding():
    [n] = build_notices([DISCREPANCY])
    # 45,694.37 - 34,727.41 = 10,966.96 = 24.0% of proceeds
    assert "[[$10,966.96]]" in n["summary"]
    assert "[[24%]]" in n["summary"]
    assert "tax withheld" in n["title"]
    assert "W-8BEN" in n["why"]
    assert "sell-to-cover" not in n["why"]


def test_refund_turns_discrepancy_into_info():
    refunds = [
        {
            "symbol": "META",
            "sale_date": "2025-02-25",
            "refund_date": "2025-03-04",
            "amount": "10966.96",
            "currency": "USD",
            "days": 7,
        }
    ]
    [n] = build_notices([DISCREPANCY], refunds)
    assert n["kind"] == "info"
    assert "then refunded" in n["title"]
    assert "[[$10,966.96]]" in n["summary"] and "[[4 Mar 2025]]" in n["summary"]
    assert "nothing to reclaim" in n["summary"]
    assert n["action"] is None
    assert "1040-NR" not in n["why"]
    # a refund for a different sale doesn't match
    [n2] = build_notices([DISCREPANCY], [{**refunds[0], "sale_date": "2025-01-01"}])
    assert n2["kind"] == "warning"


def test_dated_notices_carry_their_tax_year():
    [n] = build_notices([DISCREPANCY])
    assert n["tax_year"] == 2024  # 25 Feb 2025 is in 2024/25
    [t] = build_notices([TREATY_1])
    assert t["tax_year"] is None  # engine already limits treaty checks to the reported year
    [o] = build_notices(["Something odd happened"])
    assert o["tax_year"] is None
    [a] = build_notices(["No tax constants for 2021/22 — allowances/rates missing"])
    assert a["tax_year"] is None


def test_generic_engine_message_dated_from_its_text():
    [n] = build_notices(
        ["Dividend tax of 5.00 USD for META on 2024-03-01 has no dividend in the 30 days before it"]
    )
    assert n["tax_year"] == 2023
    [n] = build_notices(["Skipping duplicated ERI transaction: X(date=datetime.date(2024, 4, 6))"])
    assert n["tax_year"] == 2024


def test_bnb_grouped_per_tax_year():
    bnb_3 = ("2024-06-03", "2024-06-10")
    by_key = {n["key"]: n for n in build_notices([], bundle=bnb(BNB_1, BNB_2, bnb_3))}
    assert set(by_key) == {"bed_and_breakfast__META__2023", "bed_and_breakfast__META__2024"}
    assert by_key["bed_and_breakfast__META__2023"]["count"] == 2
    assert by_key["bed_and_breakfast__META__2024"]["tax_year"] == 2024


EXEMPT = {
    "securities": [
        {
            "symbol": "TN28",
            "isin": "GB00BMBL1G81",
            "kind": "gilt",
            "title": "1/8% Gilt 2028",
            "source": "detected",
        },
        {
            "symbol": "GB00BP243M73",
            "isin": "GB00BP243M73",
            "kind": "tbill",
            "title": "UK T-Bill 15/07/24",
            "source": "detected",
        },
    ],
    "ais_nominal_peak": "17005.77",
    "ais_limit": "5000",
    "ais_applies": True,
    "accrued_interest": [
        {
            "symbol": "TN28",
            "date": "2026-06-15",
            "side": "purchase",
            "amount": "8.04",
            "currency": "GBP",
        },
        {
            "symbol": "TN28",
            "date": "2026-08-25",
            "side": "sale",
            "amount": "1.53",
            "currency": "GBP",
        },
        {
            "symbol": "TN28",
            "date": "2025-08-25",
            "side": "sale",
            "amount": "0.40",
            "currency": "GBP",
        },
    ],
}


def test_exempt_and_accrued_income_notices():
    notices = build_notices([], None, EXEMPT, 2026)
    by_key = {n["key"]: n for n in notices}
    exempt = by_key["exempt_securities"]
    assert exempt["kind"] == "info"
    assert exempt["tax_year"] is None
    assert "[[TN28]] — 1/8% Gilt 2028 (GB00BMBL1G81) — recognised by name" in exempt["occurrences"]
    assert "T-bill" in exempt["action"]
    ais = by_key["accrued_income_scheme"]
    assert ais["kind"] == "warning"
    assert ais["tax_year"] == 2026
    assert "[[£17,005.77]]" in ais["summary"]
    # Only this year's trades are listed; the 2025 sale belongs to 2025/26.
    assert ais["occurrences"] == [
        "[[£8.04]] accrued interest paid on the purchase of [[TN28]] on [[15 Jun 2026]]",
        "[[£1.53]] accrued interest received on the sale of [[TN28]] on [[25 Aug 2026]]",
    ]


def test_no_ais_notice_below_the_limit():
    notices = build_notices([], None, {**EXEMPT, "ais_applies": False}, 2026)
    assert [n["key"] for n in notices] == ["exempt_securities"]


def test_no_exempt_notices_without_securities():
    assert build_notices([], None, {"securities": [], "ais_applies": False}, 2026) == []


def test_tbill_and_data_notices():
    exempt = {
        "securities": [],
        "ais_applies": False,
        "tbills": [
            {
                "symbol": "GB00BP243M73",
                "title": "UK T-Bill 15/07/24",
                "nominal": "3047.95",
                "cost": "3035.83",
                "profit": "12.12",
                "status": "matured",
                "event_date": "2024-07-15",
                "in_year": True,
            },
            {
                "symbol": "X",
                "title": "UK T-Bill 20/05/25",
                "nominal": "1",
                "cost": "1",
                "profit": "0",
                "status": "open",
                "event_date": "2025-05-20",
                "in_year": False,
            },
        ],
    }
    bundle = {
        "dividends": [
            {
                "date": "2025-02-21",
                "symbol": "PHP",
                "country": "GB",
                "amount_gbp": "108.03",
                "tax_at_source_gbp": "-16.74",
            },
            {
                "date": "2024-06-26",
                "symbol": "META",
                "country": "US",
                "amount_gbp": "32.26",
                "tax_at_source_gbp": "-9.68",
            },
            {
                "date": "2025-01-08",
                "symbol": "LAND",
                "country": "GB",
                "amount_gbp": "87.70",
                "tax_at_source_gbp": "0",
            },
        ],
        "offshore_funds_without_eri": [{"symbol": "VGOV", "isin": "IE00B42WWV65"}],
        "interest_tax": [
            {
                "date": "2024-06-27",
                "broker": "Charles Schwab",
                "currency": "USD",
                "amount_gbp": "0.88",
            }
        ],
    }
    by_key = {n["key"]: n for n in build_notices([], None, exempt, 2024, bundle)}
    tb = by_key["tbill_returns"]
    assert tb["kind"] == "warning" and tb["count"] == 1
    assert "[[£12.12]]" in tb["summary"]
    assert "matured [[15 Jul 2024]] → [[£12.12]]" in tb["occurrences"][0]
    eri = by_key["offshore_eri_missing"]
    assert eri["occurrences"] == ["[[VGOV]] (IE00B42WWV65)"]
    pid = by_key["pid_as_dividend__PHP"]
    assert pid["tax_year"] == 2024
    assert "[[£16.74]]" in pid["summary"]
    assert "pid_as_dividend__LAND" not in by_key
    fx = by_key["foreign_interest_withholding"]
    assert fx["kind"] == "info" and "[[£0.88]]" in fx["summary"]


TREASURY_MOVE = (
    "Freetrade exports omit the money moved into the GIA from its old Treasury section in "
    "June and July 2024, so 2 payments were added to fund the Treasury bills bought with it: "
    "3035.83 GBP on 2024-06-14, 1016.06 GBP on 2024-06-28. Bills held in that section are not "
    "in the export, so any income from them is missing from this calculation."
)


def test_old_treasury_section_notice_names_the_money_and_the_missing_income():
    (notice,) = build_notices([TREASURY_MOVE], tax_year=2024)
    assert notice["key"] == "tbill_old_treasury_section"
    assert notice["kind"] == "warning"
    assert "[[£4,051.89]]" in notice["summary"]
    assert notice["occurrences"] == [
        "[[£3,035.83]] added on [[14 Jun 2024]]",
        "[[£1,016.06]] added on [[28 Jun 2024]]",
    ]
    assert notice["raw"] == [TREASURY_MOVE]


def test_old_treasury_section_notice_shows_only_in_the_years_it_affects():
    def year(tax_year):
        return build_notices([TREASURY_MOVE], tax_year=tax_year)[0]["tax_year"]

    assert year(2023) == 2023
    assert year(2024) == 2024
    assert year(2025) == 2024
