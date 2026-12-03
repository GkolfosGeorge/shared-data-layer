"""
fundamentals.py — Point-in-time fundamentals ingest & read layer.

Part of shared-data-layer / trading-shared-data. Pulls company financial
facts from SEC EDGAR's XBRL `companyfacts` API and writes them into the
`fundamentals` table (see schema.sql), anchored on `filed_date` — NEVER
`period_end` — so downstream backtests never see a number before it was
actually available to the market.

── Immutability / no-lookahead-corruption design ─────────────────────────
A single XBRL concept for a given period is often RE-REPORTED verbatim as
comparative data in later filings (e.g. Q1 numbers reappear inside the Q3
10-Q, and again inside next year's 10-K). Two consequences drive the
design here:

1. Within one company's parsed facts, if the same
   (metric, fiscal_year, fiscal_period, form_type) tuple appears more than
   once, we keep the row with the EARLIEST `filed_date` — that's the true
   "first known to the market" value.
2. Once a (ticker, metric, fiscal_year, fiscal_period, form_type) row
   exists in the table, it is never overwritten (ON CONFLICT DO NOTHING).
   A genuine restatement arrives under a DIFFERENT form_type (10-K/A vs
   10-K) and lands as a new row rather than silently mutating the
   original — so re-running the ingest is always safe, and the table
   never "changes its mind" about what was known on a given date.

Usage:
    from db import get_engine
    from fundamentals import ingest_fundamentals_for_universe, get_fundamentals

    engine = get_engine()
    ingest_fundamentals_for_universe(["AAPL", "MSFT", "XOM"], engine)

    df = get_fundamentals("AAPL", engine)                    # everything filed to date
    df_pit = get_fundamentals("AAPL", engine, as_of="2023-06-30")  # point-in-time snapshot
"""

import time
from datetime import date

import pandas as pd
import requests
from sqlalchemy import text
from sqlalchemy.engine import Engine

from ticker_provider import get_cik_for_ticker, get_sec_companies, SEC_HEADERS
from xbrl_instance import InstanceError, instance_to_facts, merge_facts

COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE_INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json"
ARCHIVE_FILE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{name}"

# v0.1.30: 10-Q/10-K filings missing from companyfacts are read from their own
# XBRL instance in EDGAR (see xbrl_instance.py). Only filings this recent:
XBRL_FALLBACK_DAYS = 3 * 366
XBRL_FALLBACK_FORMS = ("10-K", "10-Q")

# SEC's fair-access policy expects a well-behaved client; well under their
# informal ~10 req/sec ceiling.
REQUEST_SLEEP = 0.15

# Stage 0 (Oct 2026): which period_end IS this filing's own period?
# A 10-Q/10-K also carries comparative columns (same period last year,
# prior fiscal year-end balance sheet, prior quarter) and the odd
# subsequent event (a dividend declared after quarter-end). Its own
# period is the LATEST period_end used by at least half as many metrics
# as the most-used one. Everything else in that filing is dropped.
OWN_PERIOD_MIN_SHARE = 0.5
OWN_PERIOD_TOLERANCE_DAYS = 7   # 52/53-week filers can be off by a day or two

# ── metric -> candidate XBRL us-gaap tags, priority order ────────────────
# IMPORTANT: canonical metric names here are reverse-engineered from the
# EXISTING database (found pre-built, ~1.29M rows already in it) so that
# new ingests land on the SAME metric_id as what's already there instead
# of fragmenting into parallel, disconnected metrics. Verified against
# check_fundamentals_coverage.py output: summing the source_tag row counts
# within each group reproduces the existing metric's total exactly (e.g.
# Revenues=41,594 == Revenues(21,073) + RevenueFromContractWith...(10,043)
# + SalesRevenueNet(7,433) + the other 3 revenue tags).
# Companies drift between tags across years (taxonomy changes, company-
# specific extensions), so each metric pulls from ALL candidate tags, not
# just the first one found.
XBRL_TAG_MAP: dict[str, list[str]] = {
    "Revenues": [
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueGoodsNet",
        "SalesRevenueServicesNet",
    ],
    "CostOfRevenue": [
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
        "CostOfGoodsSold",
        "CostOfServices",
    ],
    "GrossProfit": ["GrossProfit"],
    "OperatingIncomeLoss": ["OperatingIncomeLoss"],          # EBIT proxy
    "OperatingExpenses": ["CostsAndExpenses", "OperatingExpenses"],
    "SellingGeneralAndAdministrativeExpense": ["SellingGeneralAndAdministrativeExpense"],
    "ResearchAndDevelopmentExpense": ["ResearchAndDevelopmentExpense"],
    "NetIncomeLoss": ["NetIncomeLoss", "ProfitLoss"],
    "NetIncomeLossAvailableToCommonStockholdersBasic": [
        "NetIncomeLossAvailableToCommonStockholdersBasic"
    ],
    "InterestExpense": ["InterestExpense", "InterestExpenseDebt", "InterestIncomeExpenseNet"],
    "IncomeTaxExpenseBenefit": ["IncomeTaxExpenseBenefit"],
    "EarningsPerShareBasic": ["EarningsPerShareBasic"],
    "EarningsPerShareDiluted": ["EarningsPerShareDiluted"],
    "CommonStockSharesOutstanding": ["CommonStockSharesOutstanding"],
    "WeightedAverageNumberOfSharesOutstandingBasic": [
        "WeightedAverageNumberOfSharesOutstandingBasic"
    ],
    "WeightedAverageNumberOfDilutedSharesOutstanding": [
        "WeightedAverageNumberOfDilutedSharesOutstanding"
    ],
    "CommonStockDividendsPerShareDeclared": ["CommonStockDividendsPerShareDeclared"],
    "Assets": ["Assets"],
    "AssetsCurrent": ["AssetsCurrent"],
    "Liabilities": ["Liabilities"],
    "LiabilitiesCurrent": ["LiabilitiesCurrent"],
    "LongTermDebtNoncurrent": ["LongTermDebtNoncurrent"],
    "LongTermDebtCurrent": ["LongTermDebtCurrent"],
    "DebtCurrent": ["DebtCurrent"],
    # Added 2026-09-24: ~52% of tickers had no leverage data via the two
    # tags above (uniform across sectors -> our tag list, not their
    # balance sheets). Each is its OWN metric, never merged into
    # LongTermDebtNoncurrent above: a company can drift between tags
    # year to year, and merging would let a year-over-year comparison
    # silently mix two different measures. quality_scores/piotroski.py
    # picks whichever measure is present in BOTH years being compared.
    # Sample check (40 tickers, all still N/A after the two tags above):
    # LongTermDebt covered 17, the *IncludingCurrentMaturities variant
    # covered 7 more, *AndCapitalLeaseObligations covered 1 more -> 25/40.
    # Still uncovered: mostly banks, insurers, REITs, and a few tech
    # names financed almost entirely by convertible notes (e.g. DDOG,
    # PLTR) -- expected, not a bug; left as None rather than guessed at 0.
    "LongTermDebt": ["LongTermDebt"],
    "LongTermDebtAndCapitalLeaseObligations": ["LongTermDebtAndCapitalLeaseObligations"],
    "LongTermDebtAndCapitalLeaseObligationsCurrent": [
        "LongTermDebtAndCapitalLeaseObligationsCurrent"
    ],
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": [
        "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"
    ],
    "StockholdersEquity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "RetainedEarningsAccumulatedDeficit": ["RetainedEarningsAccumulatedDeficit"],
    "CashAndCashEquivalentsAtCarryingValue": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashAndCashEquivalentsAtCarryingValueIncludingDiscontinuedOperations",
    ],
    "ShortTermInvestments": ["ShortTermInvestments"],
    "InventoryNet": ["InventoryNet"],
    "AccountsReceivableNetCurrent": ["AccountsReceivableNetCurrent"],
    "AccountsPayableCurrent": ["AccountsPayableCurrent"],
    "PropertyPlantAndEquipmentNet": ["PropertyPlantAndEquipmentNet"],
    "Goodwill": ["Goodwill"],
    "IntangibleAssetsNetExcludingGoodwill": [
        "IntangibleAssetsNetExcludingGoodwill",
        "FiniteLivedIntangibleAssetsNet",
    ],
    "DepreciationDepletionAndAmortization": [
        "DepreciationDepletionAndAmortization",
        "Depreciation",
        "DepreciationAmortizationAndAccretionNet",
    ],
    "NetCashProvidedByUsedInOperatingActivities": [
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ],
    "NetCashProvidedByUsedInInvestingActivities": [
        "NetCashProvidedByUsedInInvestingActivities",
        "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
    ],
    "NetCashProvidedByUsedInFinancingActivities": [
        "NetCashProvidedByUsedInFinancingActivities",
        "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
    ],
    "PaymentsToAcquirePropertyPlantAndEquipment": ["PaymentsToAcquirePropertyPlantAndEquipment"],
    "PaymentsForRepurchaseOfCommonStock": ["PaymentsForRepurchaseOfCommonStock"],
    "PaymentsOfDividends": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock"],
    # ── Added 2026-10 (v0.1.25) ─────────────────────────────────────────
    # Same rule as the debt tags above: EACH tag is its OWN metric, never
    # merged, because their definitions differ (e.g. ProductiveAssets =
    # PP&E + intangibles; PP&E alone is narrower). Readers in
    # single-asset-analyzer/valuation pick a fallback per company.
    # Survey of 778 tickers (dev/tag_discovery_202610.py, read-only):
    #   capex: 167 companies had CFO but no PaymentsToAcquirePropertyPlantAndEquipment;
    #     ~110 gain capex from the tags below (98 via ProductiveAssets alone).
    #     Real-estate acquisition/development tags deliberately NOT added:
    #     a REIT buying buildings is growth, not maintenance capex, and FCF
    #     yield is the wrong lens for REITs anyway.
    #   finance leases (~400) and short-term borrowings (~350): so EV counts
    #     the same debt for every company. Pre-2019 CapitalLease* names and
    #     operating leases (11 MB) deliberately NOT added.
    # Estimated cost: ~13 MB on Neon.
    "PaymentsToAcquireProductiveAssets": ["PaymentsToAcquireProductiveAssets"],
    "PaymentsToAcquireOtherPropertyPlantAndEquipment": [
        "PaymentsToAcquireOtherPropertyPlantAndEquipment"
    ],
    "PaymentsForCapitalImprovements": ["PaymentsForCapitalImprovements"],
    "PaymentsToAcquireOilAndGasPropertyAndEquipment": [
        "PaymentsToAcquireOilAndGasPropertyAndEquipment"
    ],
    "PaymentsToAcquireOilAndGasProperty": ["PaymentsToAcquireOilAndGasProperty"],
    "PaymentsForConstructionInProcess": ["PaymentsForConstructionInProcess"],
    "PaymentsToAcquireMachineryAndEquipment": ["PaymentsToAcquireMachineryAndEquipment"],
    "FinanceLeaseLiability": ["FinanceLeaseLiability"],
    "FinanceLeaseLiabilityCurrent": ["FinanceLeaseLiabilityCurrent"],
    "FinanceLeaseLiabilityNoncurrent": ["FinanceLeaseLiabilityNoncurrent"],
    "ShortTermBorrowings": ["ShortTermBorrowings"],
    "CommercialPaper": ["CommercialPaper"],
    # ── Added 2026-11 (v0.1.26) ─────────────────────────────────────────
    # Same rule again: EACH tag is its OWN metric, never merged. These tags
    # OVERLAP as part and whole, so they must never be summed blindly:
    # PFE 2026-06: debt securities 7.28 are PART of short-term investments
    # 10.72 (cash 0.98 + 10.72 = Yahoo's 11.70). Readers choose the rule.
    # Measured on 203 non-financial companies against Yahoo, within 5%:
    #   cash + ShortTermInvestments (before)   141
    #   sum of all "current" tags              185
    #   largest "current" tag                  190
    #   cash + footnote total                  173 (saves 2, breaks 18)
    # See single-asset-analyzer dev/cash_values_202611.py and cash_probe_202611.py.
    # "Current" securities lines; the last one replaced the AFS tags from ~2024.
    "MarketableSecuritiesCurrent": ["MarketableSecuritiesCurrent"],
    "DebtSecuritiesCurrent": ["DebtSecuritiesCurrent"],
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent": [
        "AvailableForSaleSecuritiesDebtSecuritiesCurrent"
    ],
    "AvailableForSaleSecuritiesCurrent": ["AvailableForSaleSecuritiesCurrent"],
    "OtherShortTermInvestments": ["OtherShortTermInvestments"],
    "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent": [
        "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent"
    ],
    # Cash INCLUDED: replaces the cash line, is never added to it.
    "CashCashEquivalentsAndShortTermInvestments": ["CashCashEquivalentsAndShortTermInvestments"],
    # Footnote totals: may hold long-term securities. Stored, NOT used by the
    # EV rule; a one-off exception must show why (KLAC has no current tag).
    "AvailableForSaleSecuritiesDebtSecurities": ["AvailableForSaleSecuritiesDebtSecurities"],
    "MarketableSecurities": ["MarketableSecurities"],
    # Convertible debt. For DDOG, PD, DXCM these are the ONLY debt tags, so
    # without them debt is unknown and EV is missing (see the 2026-09 note
    # above). Whether they add to ordinary debt in older years is unverified.
    "ConvertibleNotesPayable": ["ConvertibleNotesPayable"],
    "ConvertibleNotesPayableCurrent": ["ConvertibleNotesPayableCurrent"],
    "ConvertibleLongTermNotesPayable": ["ConvertibleLongTermNotesPayable"],
    "ConvertibleDebt": ["ConvertibleDebt"],
    "ConvertibleDebtCurrent": ["ConvertibleDebtCurrent"],
    "ConvertibleDebtNoncurrent": ["ConvertibleDebtNoncurrent"],
    "ConvertibleSubordinatedDebt": ["ConvertibleSubordinatedDebt"],
    "ConvertibleSubordinatedDebtCurrent": ["ConvertibleSubordinatedDebtCurrent"],
    "ConvertibleSubordinatedDebtNoncurrent": ["ConvertibleSubordinatedDebtNoncurrent"],
    # ── Added 2026-11 (v0.1.27) ─────────────────────────────────────────
    # Again each tag is its OWN metric, never merged.
    # Cash INCLUDING restricted cash. Since ASU 2016-18 (2018) many companies
    # stopped tagging CashAndCashEquivalentsAtCarryingValue in 10-Qs and only
    # report this total (PG since 2019, MMM since 2017): their EV went missing.
    # Restricted cash is NOT spendable (client funds, escrow): on 700 companies
    # reporting both, this tag exceeds cash alone by > 5% for 252 (ICE, CME, ADP
    # by 10× or more). So readers use it only when the cash tag is missing AND
    # the company's own history shows the two were equal (see
    # single-asset-analyzer dev/restricted_cash_202611.py).
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    ],
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations"
    ],
    # Debt in tags we didn't read (dev/ev_gap_discovery_202611.py: these equal
    # Yahoo's debt for GME, ILMN, OMC, HST, LKQ). Stored now, used only after
    # their own overlap check with the existing debt tags.
    "LongTermNotesPayable": ["LongTermNotesPayable"],
    "NotesPayable": ["NotesPayable"],
    "NotesPayableCurrent": ["NotesPayableCurrent"],
    "DebtAndCapitalLeaseObligations": ["DebtAndCapitalLeaseObligations"],
}

# The 12 metrics added in v0.1.25 (used by the one-off backfill script).
NEW_METRICS_V0125 = [
    "PaymentsToAcquireProductiveAssets", "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "PaymentsForCapitalImprovements", "PaymentsToAcquireOilAndGasPropertyAndEquipment",
    "PaymentsToAcquireOilAndGasProperty", "PaymentsForConstructionInProcess",
    "PaymentsToAcquireMachineryAndEquipment", "FinanceLeaseLiability",
    "FinanceLeaseLiabilityCurrent", "FinanceLeaseLiabilityNoncurrent",
    "ShortTermBorrowings", "CommercialPaper",
]

# The 18 metrics added in v0.1.26 (used by the one-off backfill script).
NEW_METRICS_V0126 = [
    "MarketableSecuritiesCurrent", "DebtSecuritiesCurrent",
    "AvailableForSaleSecuritiesDebtSecuritiesCurrent", "AvailableForSaleSecuritiesCurrent",
    "OtherShortTermInvestments", "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent",
    "CashCashEquivalentsAndShortTermInvestments", "AvailableForSaleSecuritiesDebtSecurities",
    "MarketableSecurities", "ConvertibleNotesPayable", "ConvertibleNotesPayableCurrent",
    "ConvertibleLongTermNotesPayable", "ConvertibleDebt", "ConvertibleDebtCurrent",
    "ConvertibleDebtNoncurrent", "ConvertibleSubordinatedDebt",
    "ConvertibleSubordinatedDebtCurrent", "ConvertibleSubordinatedDebtNoncurrent",
]

# The 6 metrics added in v0.1.27 (used by the one-off backfill script).
NEW_METRICS_V0127 = [
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
    "LongTermNotesPayable", "NotesPayable", "NotesPayableCurrent", "DebtAndCapitalLeaseObligations",
]


# ── lookup table get-or-create ────────────────────────────────────────────
# `table` is always one of the four hardcoded lookup table names from our
# own call sites below — never user input — so the f-string is safe here.
def _get_or_create_id(engine: Engine, table: str, name: str, cache: dict) -> int:
    if name in cache:
        return cache[name]

    with engine.begin() as conn:
        row = conn.execute(
            text(f"SELECT id FROM {table} WHERE name = :name"), {"name": name}
        ).fetchone()
        if row is None:
            row = conn.execute(
                text(
                    f"INSERT INTO {table} (name) VALUES (:name) "
                    f"ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name "
                    f"RETURNING id"
                ),
                {"name": name},
            ).fetchone()

    cache[name] = row[0]
    return row[0]


_LOOKUP_TABLES = {
    "metric": "metric_lookup",
    "unit": "unit_lookup",
    "form_type": "form_type_lookup",
    "source_tag": "source_tag_lookup",
}


def load_lookup_caches(engine: Engine) -> dict[str, dict[str, int]]:
    """
    Pre-loads all four lookup tables (name -> id) in ONE query each,
    instead of resolving them lazily via one network round-trip per
    distinct value per ticker.

    Why this matters: these lookup tables barely ever grow after the
    first handful of ingests (there are only ~40 canonical metrics,
    ~60 source tags, a few units/form types total) -- so re-resolving
    them from scratch for every single ticker is almost entirely
    redundant round-trips. Against a hosted DB with meaningful
    per-round-trip latency (Neon), that redundancy was costing on the
    order of tens of seconds PER TICKER (measured: ~49s of a ~70s total
    ingest time was pure lookup-id resolution) -- for a several-hundred-
    ticker run that adds up to hours of pure overhead.

    Pass the returned dict into ingest_fundamentals_for_ticker /
    ingest_fundamentals_for_universe via `caches=` so it's built ONCE
    per run and shared across every ticker. Any name not yet in the
    cache (a genuinely new metric/tag) still falls through to
    _get_or_create_id's normal SELECT-or-INSERT path on first use within
    the run.
    """
    caches: dict[str, dict[str, int]] = {}
    with engine.connect() as conn:
        for key, table in _LOOKUP_TABLES.items():
            rows = conn.execute(text(f"SELECT name, id FROM {table}")).fetchall()
            caches[key] = {name: id_ for name, id_ in rows}
    return caches


# ── fetch ──────────────────────────────────────────────────────────────────
def fetch_companyfacts(cik: int) -> dict | None:
    """Downloads the raw companyfacts JSON for one CIK. Returns None (not
    raise) on 404 — some CIKs (very new listings, some foreign filers)
    have no XBRL facts on file yet."""
    url = COMPANYFACTS_URL.format(cik=cik)
    r = requests.get(url, headers=SEC_HEADERS, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def fetch_submissions(cik: int) -> dict | None:
    """The small `submissions` JSON (list of recent filings), None on 404."""
    url = SUBMISSIONS_URL.format(cik=cik)
    r = requests.get(url, headers=SEC_HEADERS, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def latest_filing_date(sub: dict | None) -> "date | None":
    from datetime import datetime

    dates = (sub or {}).get("filings", {}).get("recent", {}).get("filingDate", [])
    if not dates:
        return None
    return max(datetime.strptime(d, "%Y-%m-%d").date() for d in dates)


def accessions_in_facts(facts: dict) -> set:
    return {o.get("accn") for tags in facts.get("facts", {}).values() for b in tags.values()
            for obs in b.get("units", {}).values() for o in obs}


def missing_filings(sub: dict | None, facts: dict, since: str) -> list[dict]:
    """10-Q/10-K filed since `since` (YYYY-MM-DD) whose accession has NO fact in companyfacts."""
    rec = (sub or {}).get("filings", {}).get("recent", {})
    have = accessions_in_facts(facts)
    out = []
    for form, report, filed, accn in zip(rec.get("form", []), rec.get("reportDate", []),
                                         rec.get("filingDate", []), rec.get("accessionNumber", [])):
        if form in XBRL_FALLBACK_FORMS and report and filed >= since and accn not in have:
            out.append({"form": form, "report": report, "filed": filed, "accn": accn})
    return sorted(out, key=lambda f: f["filed"])


def instance_name(index: dict) -> str | None:
    """The XBRL instance in a filing folder: EDGAR's extract of inline XBRL (…_htm.xml)."""
    names = [i.get("name", "") for i in index.get("directory", {}).get("item", [])]
    hits = [n for n in names if n.endswith("_htm.xml")]
    return hits[0] if hits else None


def fetch_filing_facts(cik: int, filing: dict, sleep: float = REQUEST_SLEEP) -> dict:
    """One filing's own XBRL → companyfacts-shaped dict. Raises on any problem."""
    acc = filing["accn"].replace("-", "")
    r = requests.get(ARCHIVE_INDEX_URL.format(cik=cik, acc=acc), headers=SEC_HEADERS, timeout=30)
    r.raise_for_status()
    time.sleep(sleep)
    name = instance_name(r.json())
    if name is None:
        raise InstanceError("no …_htm.xml instance in the filing folder")
    r = requests.get(ARCHIVE_FILE_URL.format(cik=cik, acc=acc, name=name), headers=SEC_HEADERS, timeout=60)
    r.raise_for_status()
    time.sleep(sleep)
    return instance_to_facts(r.content, cik, filing["accn"], filing["form"], filing["filed"])


def add_missing_filings(cik: int, facts: dict, sub: dict | None,
                        today: "date | None" = None) -> tuple[dict, list[dict]]:
    """
    v0.1.30: companyfacts + every recent 10-Q/10-K it is missing, read from the
    filing's own XBRL. Returns (merged facts, one report dict per missing filing:
    form, report, filed, accn, n_facts, error). A filing that fails is skipped
    (error set); the others still count. `facts` itself is never modified.
    """
    from datetime import timedelta

    since = ((today or date.today()) - timedelta(days=XBRL_FALLBACK_DAYS)).isoformat()
    report = []
    for f in missing_filings(sub, facts, since):
        try:
            extra = fetch_filing_facts(cik, f)
            n = sum(len(o) for t in extra["facts"].values() for b in t.values() for o in b["units"].values())
            facts = merge_facts(facts, extra)
            report.append({**f, "n_facts": n, "error": ""})
        except Exception as e:
            report.append({**f, "n_facts": 0, "error": f"{type(e).__name__}: {str(e)[:120]}"})
    return facts, report


def get_latest_filing_date(cik: int) -> "date | None":
    """
    Fetches ONLY the lightweight `submissions` endpoint (a list of recent
    filings — tiny compared to the full companyfacts blob, which can be
    several MB for large companies) and returns the most recent filing
    date on record. Used to cheaply decide "is there anything new here
    at all?" before paying for a full companyfacts download.
    """
    from datetime import datetime

    url = SUBMISSIONS_URL.format(cik=cik)
    r = requests.get(url, headers=SEC_HEADERS, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    dates = r.json().get("filings", {}).get("recent", {}).get("filingDate", [])
    if not dates:
        return None
    return max(datetime.strptime(d, "%Y-%m-%d").date() for d in dates)


# ── parse ──────────────────────────────────────────────────────────────────
def parse_companyfacts(ticker: str, cik: int, facts: dict, relabel: bool = True) -> pd.DataFrame:
    """
    Flattens one company's companyfacts JSON into rows ready for the
    `fundamentals` table. One row per (metric, fiscal_year, fiscal_period,
    form_type) — see module docstring for the earliest-filed_date-wins
    dedup rule.

    relabel (v0.1.29, default on): give a correct fiscal year to filings the
    SEC labels with the same (fy, fp) as an older, different period — see
    _relabel_fiscal_years. relabel=False = the pre-v0.1.29 parser (dry runs).
    Periods that stay lost are in df.attrs["unresolved"] (a list of dicts).
    """
    us_gaap = facts.get("facts", {}).get("us-gaap", {})

    rows = []

    def _extract(tag_map: dict, taxonomy: dict):
        for metric, candidate_tags in tag_map.items():
            for tag in candidate_tags:
                concept = taxonomy.get(tag)
                if not concept:
                    continue
                for unit_name, observations in concept.get("units", {}).items():
                    for obs in observations:
                        rows.append({
                            "ticker": ticker,
                            "cik": cik,
                            "metric": metric,
                            "source_tag": tag,
                            "value": obs.get("val"),
                            "unit": unit_name,
                            "fiscal_year": obs.get("fy"),
                            "fiscal_period": obs.get("fp"),
                            "period_start": obs.get("start"),
                            "period_end": obs.get("end"),
                            "filed_date": obs.get("filed"),
                            "form_type": obs.get("form"),
                            "accn": obs.get("accn"),
                        })

    _extract(XBRL_TAG_MAP, us_gaap)

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)

    # Required NOT NULL columns in the schema.
    df = df.dropna(subset=["fiscal_year", "fiscal_period", "period_end", "filed_date"])
    if df.empty:
        return df

    df["period_start"] = pd.to_datetime(df["period_start"])
    df["period_end"] = pd.to_datetime(df["period_end"])
    df["filed_date"] = pd.to_datetime(df["filed_date"])

    # ── Stage 0: keep only each filing's OWN period ─────────────────────
    # Every filing (one SEC accession number, `accn`) reports its own
    # period PLUS comparative columns under the SAME fy/fp label: the same
    # quarter last year, the prior fiscal-year-end balance sheet, sometimes
    # the prior quarter, and the odd subsequent event (e.g. a dividend
    # declared a month after quarter-end). Neither duration length (leap
    # years, equal-length quarters) nor "latest period_end wins"
    # (subsequent events) nor filing lag (a fiscal-year-end comparative is
    # only ~100 days old) separates them reliably. The question that does:
    # "what date do MOST of this filing's numbers describe?"
    #
    # Example, a Q3-2016 10-Q:
    #     2016-09-30 -> ~40 metrics   <- own period (kept)
    #     2015-09-30 -> ~25 metrics   (same quarter last year)
    #     2015-12-31 -> ~15 metrics   (prior year-end balance sheet)
    #     2016-10-31 ->   1 metric    (dividend declared after quarter-end)
    # In a 10-K, current and prior year have similar counts -> the LATEST
    # one that clears the OWN_PERIOD_MIN_SHARE bar wins.
    # If a filing tagged ONLY a comparative for some metric, that metric
    # simply gets no row from this filing: missing is better than wrong.
    df["accn"] = df["accn"].fillna(df["form_type"] + "|" + df["filed_date"].astype(str))
    n = df.groupby(["accn", "period_end"])["metric"].nunique().rename("n").reset_index()
    n["best"] = n.groupby("accn")["n"].transform("max")
    own_end = (
        n[n["n"] >= OWN_PERIOD_MIN_SHARE * n["best"]]
        .groupby("accn")["period_end"].max().rename("_own_end")
    )
    df = df.join(own_end, on="accn")
    df = df[
        (df["period_end"] - df["_own_end"]).abs().dt.days <= OWN_PERIOD_TOLERANCE_DAYS
    ].drop(columns="_own_end")
    if df.empty:
        return df

    # ── Stage 1: resolve SAME-FILING duplicates ─────────────────────────
    # A single filing often reports MORE than one observation under the
    # same nominal (metric, fy, fp, form) label. Two genuinely different
    # situations hide behind that label, and they need different fixes:
    #
    # (a) SAME period_end, different period_start -- e.g. a 10-Q's income
    #     statement showing both the 3-month (quarterly) AND 9-month
    #     (YTD cumulative) figure for the same line item. Here comparing
    #     duration length against the expected quarter/year length is the
    #     right way to pick the discrete (non-cumulative) figure.
    #
    # (b) DIFFERENT period_end values entirely -- e.g. a 10-K's 3-year
    #     comparative income statement, where SEC tags EVERY year shown
    #     with the SAME `fy` (the filing's own fiscal year focus, not the
    #     year each column actually covers). Here the current/headline
    #     figure is simply whichever has the LATEST period_end -- no
    #     duration comparison is needed, and comparing duration length is
    #     actively wrong: a comparative period that happens to span a
    #     leap-year February 29 is "365 days" (matching the FY heuristic
    #     exactly) while a genuine, more recent annual period without a
    #     leap day is 364 days -- diff 0 vs diff 1 -- so the OLDER,
    #     comparative column would incorrectly win. This is exactly the
    #     bug that let a stale prior-year figure silently overwrite (via
    #     ON CONFLICT DO NOTHING) the true, current-year value in the
    #     database for hundreds of tickers.
    #
    # Fix: first resolve (a) within each distinct period_end group, THEN
    # resolve (b) by period_end recency across whatever remains.
    #
    # Since Stage 0 (Oct 2026), case (b) can only still occur within the
    # OWN_PERIOD_TOLERANCE_DAYS window (e.g. a 52/53-week filer tagging
    # one fact a day apart); the recency rule below is kept as the tie-break.
    def _resolve_same_filing_duplicates(group: pd.DataFrame) -> pd.DataFrame:
        # pandas excludes groupby-key columns from `group` inside .apply();
        # `group.name` carries the key tuple in groupby-column order:
        # (metric, fiscal_year, fiscal_period, form_type, filed_date).
        fiscal_period = group.name[2]

        # Resolves case (a): among candidates that share the SAME
        # period_end (e.g. quarterly-discrete vs YTD-cumulative), rank by
        # closeness to the expected duration. Duration length is a
        # meaningful signal here because period_end is fixed within each
        # sub-group -- there's no leap-year trap since we aren't yet
        # comparing across different end dates.
        if group["period_start"].notna().all():
            expected_days = 365 if fiscal_period == "FY" else 91
            duration_days = (group["period_end"] - group["period_start"]).dt.days
            group = group.assign(_diff=(duration_days - expected_days).abs())
            group = group.sort_values(["period_end", "_diff"])
            group = group.drop_duplicates(subset=["period_end"], keep="first")
            group = group.drop(columns=["_diff"])
        else:
            group = group.drop_duplicates(subset=["period_end"], keep="first")

        # Resolves case (b): if the filing still reports MULTIPLE distinct
        # periods under this (metric, fy, fp, form, filed_date) label (a
        # multi-year comparative table), the current/headline figure is
        # always the one with the LATEST period_end. No duration
        # heuristic here -- see the leap-year note above.
        group = group.sort_values("period_end", ascending=False)
        return group.iloc[[0]]

    df = (
        df.groupby(
            ["metric", "fiscal_year", "fiscal_period", "form_type", "filed_date"],
            group_keys=True,
        )
        .apply(_resolve_same_filing_duplicates, include_groups=False)
        .reset_index(level=[0, 1, 2, 3, 4])
        .reset_index(drop=True)
    )

    # ── Stage 1b (v0.1.29): mislabeled fiscal years ─────────────────────
    # Some filers give a NEW filing the SAME (fy, fp) label as an older one
    # for a DIFFERENT period (CRM: the 10-K for 2026-01-31 says "fy=2025 FY",
    # like the 10-K for 2025-01-31). Stage 2 below would then keep only the
    # older filing and silently lose the whole new one. See _relabel_fiscal_years.
    df["_relabeled"] = False
    unresolved = pd.DataFrame()
    if relabel:
        df, unresolved = _relabel_fiscal_years(df)

    # ── Stage 2: resolve ACROSS-FILING duplicates ───────────────────────
    # Now that each filing contributes at most one observation per
    # (metric, fy, fp, form), the same tuple can still recur across
    # LATER filings (e.g. Q1 numbers reappear as comparative data in the
    # Q3 10-Q). Keep the EARLIEST filed_date — the true "first known to
    # the market" value (see module docstring). A row that kept its SEC
    # label always wins over a relabeled one (v0.1.29), so a relabel can
    # never push out a row that is already in the database.
    df = df.sort_values(["_relabeled", "filed_date"])
    df = df.drop_duplicates(
        subset=["ticker", "metric", "fiscal_year", "fiscal_period", "form_type"],
        keep="first",
    )

    df["fiscal_year"] = df["fiscal_year"].astype(int)
    df = df.reset_index(drop=True)
    # a plain list, NOT a DataFrame: pandas compares attrs on merge/concat and
    # a DataFrame there makes every later merge of this output raise
    df.attrs["unresolved"] = unresolved.to_dict("records") if not unresolved.empty else []
    return df


def _fiscal_year_end(df: pd.DataFrame) -> tuple[int, int] | None:
    """(month, day) the company's fiscal year ends, from its LATEST 10-K FY period."""
    fy = df[(df["fiscal_period"] == "FY") & df["form_type"].astype(str).str.startswith("10-K")]
    if fy.empty:
        return None
    end = fy.sort_values("filed_date")["period_end"].iloc[-1]
    return end.month, min(end.day, 28) if end.month == 2 else end.day


def derived_fiscal_year(period_end: pd.Timestamp, fye: tuple[int, int],
                        tol: int = OWN_PERIOD_TOLERANCE_DAYS) -> int:
    """
    The fiscal year a period belongs to = the calendar year in which that
    fiscal year ENDS (v0.1.29). fye = (month, day) of the fiscal year end.
        CRM, fye (1, 31): 2026-01-31 → 2026 · 2025-04-30 (Q1) → 2026
        MTD, fye (12, 31): 2025-06-30 → 2025
    `tol` days of slack for 52/53-week filers (KR: 2025-02-01 → 2025).
    """
    end_this_year = pd.Timestamp(year=period_end.year, month=fye[0], day=fye[1])
    if period_end <= end_this_year + pd.Timedelta(days=tol):
        return period_end.year
    return period_end.year + 1


RELABEL_BASE = 10_000      # relabeled fiscal years live at 10000 + year (v0.1.29)


def _relabel_fiscal_years(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Within each (metric, fy, fp, form) label, periods more than
    OWN_PERIOD_TOLERANCE_DAYS apart are DIFFERENT periods sharing a wrong label.
        - the period of the EARLIEST filing keeps the SEC label
          (it is the one already in the database: nothing there changes)
        - every other period gets fiscal_year = RELABEL_BASE + the year its
          fiscal year ends (derived_fiscal_year); fiscal_period stays as filed
    Example, CRM EPS, label (2025, FY, 10-K):
        2025-01-31, filed 2025-03-05 → keeps fy=2025
        2026-01-31, filed 2026-03-02 → fy=12026 (was lost before v0.1.29)

    Why 10000+ and not simply 2026: the SEC labels are not consistent even
    within one company (KR names its years by the start year until 2023, by
    the end year in 2024–25, then by the start year again; REG labels a Q3 as
    "Q2"), so ANY real-looking label can be taken — by another wrong label, or
    by a FUTURE filing, which would then be blocked by ON CONFLICT. The SEC
    never uses 10000+, so these rows can never collide with a filed label.
    The analyzer does not read fiscal_year (it works on period_end), and
    fiscal_period ("FY", "Q1", ...) is untouched.
    If two relabeled periods still land on the same key (rare: a company that
    changed its fiscal year end inside one year), the later one is dropped and
    returned as `unresolved` so callers can report it.
    """
    fye = _fiscal_year_end(df)
    if fye is None:
        return df, pd.DataFrame()

    keys = ["metric", "fiscal_year", "fiscal_period", "form_type"]
    tol = pd.Timedelta(days=OWN_PERIOD_TOLERANCE_DAYS)

    def clusters(g: pd.DataFrame) -> pd.Series:
        """Re-reports of the same period (±tol) share a cluster number."""
        cluster, start, c = {}, None, -1
        for i, e in g["period_end"].sort_values().items():
            if start is None or e - start > tol:
                c, start = c + 1, e
            cluster[i] = c
        return pd.Series(cluster)

    df = df.copy()
    # only the few labels that hold different periods (one vectorized pass, not a loop over all)
    span = df.groupby(keys)["period_end"].transform("max") - df.groupby(keys)["period_end"].transform("min")
    for _, g in df[span > tol].groupby(keys, sort=False):
        cl = clusters(g)
        keep = cl[g["filed_date"].idxmin()]
        for i in cl[cl != keep].index:
            df.at[i, "fiscal_year"] = RELABEL_BASE + derived_fiscal_year(df.at[i, "period_end"], fye)
            df.at[i, "_relabeled"] = True

    # relabeled periods that STILL share a key with another relabeled period → reported
    lost = []
    moved = df[df["_relabeled"]]
    span = moved.groupby(keys)["period_end"].transform("max") - moved.groupby(keys)["period_end"].transform("min")
    for _, g in moved[span > tol].groupby(keys, sort=False):
        cl = clusters(g)
        keep = cl[g["filed_date"].idxmin()]
        lost.append(g.loc[cl[cl != keep].index])
    if not lost:
        return df, pd.DataFrame()
    unresolved = pd.concat(lost).drop_duplicates(["metric", "period_end", "form_type"])
    return df, unresolved[keys + ["period_end", "filed_date"]].reset_index(drop=True)


# ── upsert ─────────────────────────────────────────────────────────────────
# Rows are written in multi-row batches (one INSERT with many VALUES
# tuples per batch), not one INSERT per row. A single busy company can
# have 1000+ facts; against a hosted DB (Neon), one network round-trip
# per row turns into minutes of pure latency. Batching cuts that to a
# handful of round-trips regardless of row count.
UPSERT_COLUMNS = [
    "ticker", "cik", "metric_id", "value", "unit_id", "fiscal_year",
    "fiscal_period", "period_start", "period_end", "filed_date",
    "form_type_id", "source_tag_id",
]
UPSERT_BATCH_SIZE = 500


def _upsert_batch(conn, batch: list[dict]) -> int:
    """Builds and executes one multi-row INSERT for a batch of records."""
    values_sql = ", ".join(
        "(" + ", ".join(f":{col}_{i}" for col in UPSERT_COLUMNS) + ")"
        for i in range(len(batch))
    )
    stmt = text(f"""
        INSERT INTO fundamentals ({", ".join(UPSERT_COLUMNS)})
        VALUES {values_sql}
        ON CONFLICT (ticker, metric_id, fiscal_year, fiscal_period, form_type_id)
        DO NOTHING
    """)
    params = {
        f"{col}_{i}": rec[col]
        for i, rec in enumerate(batch)
        for col in UPSERT_COLUMNS
    }
    result = conn.execute(stmt, params)
    return result.rowcount


def existing_periods(ticker: str, engine: Engine) -> pd.DataFrame:
    """Every (metric, form, fiscal_year, period) already stored for one ticker."""
    from sqlalchemy import text

    sql = text("""SELECT m.name AS metric, ft.name AS form_type, f.fiscal_year,
                         f.fiscal_period, f.period_start, f.period_end
                  FROM fundamentals f
                  JOIN metric_lookup m     ON m.id  = f.metric_id
                  JOIN form_type_lookup ft ON ft.id = f.form_type_id
                  WHERE f.ticker = :t""")
    with engine.connect() as conn:
        out = pd.DataFrame(conn.execute(sql, {"t": ticker}).fetchall(),
                           columns=["metric", "form_type", "fiscal_year", "fiscal_period",
                                    "period_start", "period_end"])
    for c in ("period_start", "period_end"):
        out[c] = pd.to_datetime(out[c])
    return out


def drop_known_periods(df: pd.DataFrame, existing: pd.DataFrame,
                       tol_days: int = OWN_PERIOD_TOLERANCE_DAYS) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    v0.1.31: never store a period twice under two fiscal years.

    The v0.1.29 relabel decides labels from what the SEC sends TODAY; the
    database may already hold the same period under the label an older run
    gave it. Example (CRM, 23/11/2026): FY 2020-02-01 → 2021-01-31 was stored as
    fiscal_year 2021 in August; the weekly ingest parsed it as 12021 and, the
    key being free, inserted a second copy of all 18 metrics.

    A row is dropped when the database already has the same metric, form and
    fiscal_period with period_end (and period_start, or both empty) within
    ±tol_days, under a DIFFERENT fiscal_year. Same fiscal_year = the normal
    ON CONFLICT path, kept. Returns (rows to write, rows dropped).
    """
    if df.empty or existing.empty:
        return df, df.iloc[0:0]
    tol = pd.Timedelta(days=tol_days)
    m = df.reset_index().merge(existing, on=["metric", "form_type", "fiscal_period"], suffixes=("", "_db"))
    near_end = (m["period_end"] - m["period_end_db"]).abs() <= tol
    both_instant = m["period_start"].isna() & m["period_start_db"].isna()
    near_start = (m["period_start"] - m["period_start_db"]).abs() <= tol
    other_fy = m["fiscal_year"].astype(int) != m["fiscal_year_db"].astype(int)
    hit = m.loc[near_end & (both_instant | near_start) & other_fy, "index"].unique()
    return df.drop(index=hit), df.loc[hit]


def upsert_fundamentals(
    df: pd.DataFrame, engine: Engine, caches: dict[str, dict[str, int]] | None = None
) -> dict:
    """
    Resolves lookup ids and writes rows into `fundamentals` in batches.
    ON CONFLICT DO NOTHING — see module docstring for why existing rows
    are treated as immutable. Returns {"attempted": N, "inserted": N};
    inserted < attempted just means those rows already existed from a
    prior run (expected/healthy on repeat ingests, not an error).

    `caches`: pass the dict from load_lookup_caches(engine) when ingesting
    many tickers in one run, so lookup ids are resolved once for the
    whole run instead of once per ticker (see load_lookup_caches
    docstring). Omit for one-off/standalone calls -- a fresh, empty set
    of caches is created automatically, same as before.
    """
    if df.empty:
        return {"attempted": 0, "inserted": 0}

    if caches is None:
        caches = {"metric": {}, "unit": {}, "form_type": {}, "source_tag": {}}
    metric_cache = caches["metric"]
    unit_cache = caches["unit"]
    form_cache = caches["form_type"]
    source_cache = caches["source_tag"]

    def _to_date_or_none(v):
        if pd.isna(v):
            return None
        return v.date() if hasattr(v, "date") else v

    records = []
    for _, r in df.iterrows():
        records.append({
            "ticker": r["ticker"],
            "cik": int(r["cik"]),
            "metric_id": _get_or_create_id(engine, "metric_lookup", r["metric"], metric_cache),
            "value": r["value"],
            "unit_id": _get_or_create_id(engine, "unit_lookup", r["unit"], unit_cache),
            "fiscal_year": int(r["fiscal_year"]),
            "fiscal_period": r["fiscal_period"],
            "period_start": _to_date_or_none(r["period_start"]),
            "period_end": _to_date_or_none(r["period_end"]),
            "filed_date": _to_date_or_none(r["filed_date"]),
            "form_type_id": _get_or_create_id(engine, "form_type_lookup", r["form_type"], form_cache),
            "source_tag_id": _get_or_create_id(engine, "source_tag_lookup", r["source_tag"], source_cache),
        })

    inserted = 0
    with engine.begin() as conn:
        for i in range(0, len(records), UPSERT_BATCH_SIZE):
            batch = records[i : i + UPSERT_BATCH_SIZE]
            inserted += _upsert_batch(conn, batch)

    return {"attempted": len(records), "inserted": inserted}


# ── orchestration ────────────────────────────────────────────────────────
def _get_latest_known_filed_date(ticker: str, engine: Engine):
    """MAX(filed_date) already on file for this ticker, or None if we
    have nothing yet (e.g. brand-new spin-off — must always do a full
    fetch in that case, never skip)."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT MAX(filed_date) FROM fundamentals WHERE ticker = :ticker"),
            {"ticker": ticker},
        ).fetchone()
    return row[0] if row else None


def ingest_fundamentals_for_ticker(
    ticker: str,
    engine: Engine,
    skip_if_no_new_filing: bool = False,
    caches: dict[str, dict[str, int]] | None = None,
) -> dict:
    cik = get_cik_for_ticker(ticker)
    if cik is None:
        print(f"⚠️  {ticker}: no CIK found, skipping.")
        return {"ticker": ticker, "status": "no_cik"}

    try:
        sub = fetch_submissions(cik)        # small; used for the skip check AND the v0.1.30 fallback
    except Exception:
        sub = None

    if skip_if_no_new_filing:
        known = _get_latest_known_filed_date(ticker, engine)
        if known is not None:
            latest = latest_filing_date(sub)  # None = we don't know -> full fetch, never a silent skip
            if latest is not None and latest <= known:
                print(f"⏭️  {ticker}: κανένα νέο filing (τελευταίο γνωστό {known}), παραλείπεται.")
                return {"ticker": ticker, "status": "up_to_date", "attempted": 0, "inserted": 0}

    facts = fetch_companyfacts(cik)
    if facts is None:
        print(f"⚠️  {ticker}: no XBRL facts on file (CIK {cik}).")
        return {"ticker": ticker, "status": "no_facts"}

    added = []
    if sub is not None:
        try:
            facts, added = add_missing_filings(cik, facts, sub)
        except Exception as e:      # never block the ingest itself
            print(f"⚠️  {ticker}: XBRL εφεδρεία απέτυχε: {type(e).__name__}: {e}")
        ok = [a for a in added if not a["error"]]
        if ok:
            print(f"📎 {ticker}: +{len(ok)} καταθέσεις από XBRL ("
                  + ", ".join(f"{a['form']} {a['report']}" for a in ok) + ")")
        for a in added:
            if a["error"]:
                print(f"⚠️  {ticker}: {a['form']} {a['report']} λείπει από το companyfacts, "
                      f"και το XBRL της δεν διαβάστηκε: {a['error']}")

    df = parse_companyfacts(ticker, cik, facts)
    try:
        df, known = drop_known_periods(df, existing_periods(ticker, engine))
        if len(known):
            print(f"🛡️  {ticker}: {len(known)} γραμμές υπάρχουν ήδη με άλλη χρονιά, δεν γράφονται")
    except Exception as e:      # the check must never block the ingest
        print(f"⚠️  {ticker}: έλεγχος διπλών περιόδων απέτυχε: {type(e).__name__}: {e}")
    result = upsert_fundamentals(df, engine, caches=caches)
    print(f"✅ {ticker}: {result['inserted']}/{result['attempted']} rows inserted.")
    return {"ticker": ticker, "status": "ok", "xbrl_filings": sum(not a["error"] for a in added), **result}


def companies_changes(existing: dict[str, tuple], sec: dict[str, tuple]) -> list[dict]:
    """
    Rows of `companies` to write so they match today's SEC list (v0.1.28).
    existing / sec: {ticker: (cik, title)}. One dict per change, `kind`:
        "νέα"       ticker not in companies at all   (VMRK, SKYD, VYLR: data, but invisible)
        "άλλο CIK"  same ticker, the SEC gives another CIK   (XOM 34088 → 2115436)
        "τίτλος"    same CIK, new name                    ("EXXON MOBIL CORP" → "ExxonMobil Holdings")
    Tickers that are only in `companies` are left alone (old tickers keep their history).
    """
    out = []
    for t, (cik, title) in sorted(sec.items()):
        if t not in existing:
            kind = "νέα"
        elif existing[t][0] != cik:
            kind = "άλλο CIK"
        elif (existing[t][1] or "") != (title or ""):
            kind = "τίτλος"
        else:
            continue
        old = existing.get(t, (None, None))
        out.append({"ticker": t, "cik": cik, "title": title, "kind": kind,
                    "old_cik": old[0], "old_title": old[1]})
    return out


def sync_companies(tickers: list[str], engine: Engine, folder_path: str = "cache",
                   write: bool = True) -> list[dict]:
    """
    Brings `companies` up to date for `tickers` (those the SEC lists today).
    Why (17/11/2026): `companies` was filled once and never updated, so VMRK, SKYD
    and VYLR had data from the weekly ingest but no `companies` row, and the
    analyzer (fundamentals JOIN companies) never saw them. ONE read + ONE write.
    write=False: only returns what would change.
    """
    sec_all = get_sec_companies(folder_path)
    sec = {t: sec_all[t.upper()] for t in tickers if t.upper() in sec_all}
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT ticker, cik, title FROM companies WHERE ticker = ANY(:t)"),
                            {"t": list(sec)}).fetchall()
    existing = {r[0]: (int(r[1]) if r[1] is not None else None, r[2]) for r in rows}
    changes = companies_changes(existing, sec)
    if write and changes:
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO companies (ticker, cik, title, updated_at)
                VALUES (:ticker, :cik, :title, now())
                ON CONFLICT (ticker) DO UPDATE
                SET cik = EXCLUDED.cik, title = EXCLUDED.title, updated_at = now()
            """), [{"ticker": c["ticker"], "cik": c["cik"], "title": c["title"]} for c in changes])
    return changes


def ingest_fundamentals_for_universe(
    tickers: list[str],
    engine: Engine,
    sleep: float = REQUEST_SLEEP,
    skip_if_no_new_filing: bool = False,
) -> pd.DataFrame:
    """Sequential ingest across a ticker universe (e.g. the full S&P 500).

    skip_if_no_new_filing=True checks a lightweight SEC endpoint first
    and skips the full (multi-MB) companyfacts download entirely for
    tickers with nothing new since our last known filed_date — the
    normal case in a weekly recurring run, where most companies haven't
    filed anything since last week. Leave False for full
    backfills/repairs where you deliberately want to re-process
    everything regardless of freshness.

    Loads the lookup-id caches ONCE up front (see load_lookup_caches)
    and shares them across every ticker in this run -- see that
    function's docstring for why this matters for run time.

    v0.1.28: first brings `companies` up to date for these tickers (see
    sync_companies) — the analyzers only see tickers that are in `companies`.
    """
    try:
        changes = sync_companies(tickers, engine)
        print(f"companies: {sum(c['kind'] == 'νέα' for c in changes)} νέες, "
              f"{sum(c['kind'] == 'άλλο CIK' for c in changes)} με άλλο CIK, "
              f"{sum(c['kind'] == 'τίτλος' for c in changes)} με νέο τίτλο")
    except Exception as e:      # never block the ingest itself
        print(f"⚠️ companies δεν ενημερώθηκε: {type(e).__name__}: {e}")
    caches = load_lookup_caches(engine)

    results = []
    for i, ticker in enumerate(tickers):
        try:
            results.append(
                ingest_fundamentals_for_ticker(
                    ticker,
                    engine,
                    skip_if_no_new_filing=skip_if_no_new_filing,
                    caches=caches,
                )
            )
        except Exception as e:
            print(f"❌ {ticker}: {e}")
            results.append({"ticker": ticker, "status": "error", "error": str(e)})
        time.sleep(sleep)
        if (i + 1) % 50 == 0:
            print(f"  ... {i + 1}/{len(tickers)} tickers done")
    return pd.DataFrame(results)


# ── read (point-in-time) ────────────────────────────────────────────────
def get_fundamentals(
    ticker: str,
    engine: Engine,
    metrics: list[str] | None = None,
    as_of: str | date | None = None,
) -> pd.DataFrame:
    """
    Point-in-time fundamentals reader — the helper single-asset-analyzer's
    Βήμα 2 was waiting on.

    `as_of`, if given, restricts to facts with filed_date <= as_of. THIS
    is the look-ahead-bias guard: it answers "what did the market actually
    know about this company's fundamentals as of this date?" — not
    "what turned out to be true for this fiscal period." Omit `as_of` to
    get everything filed to date.
    """
    where = ["f.ticker = :ticker"]
    params: dict = {"ticker": ticker}

    if metrics:
        where.append("m.name = ANY(:metrics)")
        params["metrics"] = metrics

    if as_of:
        where.append("f.filed_date <= :as_of")
        params["as_of"] = as_of

    sql = text(f"""
        SELECT
            f.ticker, m.name AS metric, f.value, u.name AS unit,
            f.fiscal_year, f.fiscal_period, f.period_start, f.period_end,
            f.filed_date, ft.name AS form_type, st.name AS source_tag
        FROM fundamentals f
        JOIN metric_lookup m ON m.id = f.metric_id
        LEFT JOIN unit_lookup u ON u.id = f.unit_id
        LEFT JOIN form_type_lookup ft ON ft.id = f.form_type_id
        JOIN source_tag_lookup st ON st.id = f.source_tag_id
        WHERE {' AND '.join(where)}
        ORDER BY f.period_end, f.metric_id
    """)

    with engine.connect() as conn:
        rows = conn.execute(sql, params).fetchall()

    return pd.DataFrame(rows, columns=[
        "ticker", "metric", "value", "unit", "fiscal_year", "fiscal_period",
        "period_start", "period_end", "filed_date", "form_type", "source_tag",
    ])


if __name__ == "__main__":
    # Quick manual smoke test on a couple of well-known tickers before
    # running the full universe.
    from db import get_engine, init_schema

    eng = get_engine()
    init_schema(eng)

    test_tickers = ["AAPL", "MSFT"]
    summary = ingest_fundamentals_for_universe(test_tickers, eng)
    print("\n── Summary ──────────────────────────────────")
    print(summary)

    print("\n── Sample read (AAPL, revenue) ────────────────")
    print(get_fundamentals("AAPL", eng, metrics=["revenue"]).tail(8))