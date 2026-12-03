"""v0.1.31: the ingest never stores a period twice under two fiscal years; one-day durations as companyfacts."""

import pandas as pd

import fundamentals as F
import xbrl_instance as X
from test_v0130 import ACCN, CIK, instance

T = pd.Timestamp


def rows(*r):
    return pd.DataFrame([{"metric": m, "form_type": f, "fiscal_year": fy, "fiscal_period": fp,
                          "period_start": T(s) if s else pd.NaT, "period_end": T(e)}
                         for m, f, fy, fp, s, e in r])


def test_crm_relabeled_copy_is_dropped():
    # DB (August): FY 2020-02-01 → 2021-01-31 as 2021. Today's parse: the same period as 12021
    db = rows(("NetIncomeLoss", "10-K", 2021, "FY", "2020-02-01", "2021-01-31"))
    new = rows(("NetIncomeLoss", "10-K", 12021, "FY", "2020-02-01", "2021-01-31"),   # the copy
               ("NetIncomeLoss", "10-K", 12026, "FY", "2025-02-01", "2026-01-31"),   # a real new year
               ("NetIncomeLoss", "10-K", 2021, "FY", "2020-02-01", "2021-01-31"))    # same label: ON CONFLICT path
    keep, dropped = F.drop_known_periods(new, db)
    assert dropped["fiscal_year"].tolist() == [12021]
    assert sorted(keep["fiscal_year"]) == [2021, 12026]


def test_tolerance_and_what_must_differ():
    db = rows(("Revenues", "10-K", 2024, "FY", "2023-01-29", "2024-01-28"),
              ("Assets", "10-K", 2024, "FY", None, "2024-01-28"))
    new = rows(("Revenues", "10-K", 12024, "FY", "2023-01-30", "2024-02-01"),   # 52/53-week: ±4 days → copy
               ("Revenues", "10-K", 12025, "FY", "2024-01-29", "2025-02-02"),   # next year → new
               ("Revenues", "10-Q", 12024, "FY", "2023-01-30", "2024-02-01"),   # other form → new
               ("Revenues", "10-K", 12024, "Q4", "2023-01-30", "2024-02-01"),   # other fiscal_period → new
               ("Revenues", "10-K", 12024, "FY", "2023-10-30", "2024-02-01"),   # same end, 3-month → new
               ("Assets", "10-K", 12024, "FY", None, "2024-01-30"),             # instant, same day ±2 → copy
               ("Assets", "10-K", 12024, "FY", "2023-01-30", "2024-01-30"))     # instant vs duration → new
    keep, dropped = F.drop_known_periods(new, db)
    assert sorted(dropped.index) == [0, 5]
    assert len(keep) == 5


def test_empty_inputs():
    new = rows(("Revenues", "10-K", 2024, "FY", "2023-01-29", "2024-01-28"))
    assert F.drop_known_periods(new, new.iloc[0:0])[0].equals(new)
    keep, dropped = F.drop_known_periods(new.iloc[0:0], new)
    assert keep.empty and dropped.empty


def test_one_day_duration_has_no_start():
    body = """
  <xbrli:context id="day"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">0001326160</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-08-28</xbrli:startDate><xbrli:endDate>2026-08-28</xbrli:endDate></xbrli:period></xbrli:context>
  <us-gaap:PaymentsOfDividends contextRef="day" unitRef="usd" decimals="-5">36200000</us-gaap:PaymentsOfDividends>
  <us-gaap:NetIncomeLoss contextRef="q3" unitRef="usd" decimals="-6">1550000000</us-gaap:NetIncomeLoss>
"""
    f = X.instance_to_facts(instance(body), CIK, ACCN, "10-Q", "2026-11-05")
    div = f["facts"]["us-gaap"]["PaymentsOfDividends"]["units"]["USD"][0]
    assert "start" not in div and div["end"] == "2026-08-28" and div["val"] == 36200000
    assert f["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"][0]["start"] == "2026-07-01"
