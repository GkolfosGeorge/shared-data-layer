"""
dedupe_periods_202612.py — one-off for v0.1.31 (03/12/2026). Run from the shared data layer folder.

    python dedupe_periods_202612.py --selftest
    python dedupe_periods_202612.py            # DRY RUN: what would be deleted
    python dedupe_periods_202612.py --write    # deletes ONLY the rows listed as "σβήνεται"

integrity_report (b) found 19 periods of CRM stored twice under two fiscal
years (2021 and 12021: the weekly ingest of 23/11 re-labeled a period already in
the database). This finds every such case, with the SAME tolerance as the
v0.1.31 ingest guard (same metric, form and fiscal_period; period_end, and
period_start or both empty, within ±7 days), so also copies a few days apart
that the exact-date integrity check cannot see.

For each group of copies:
  - values differ           → reported, NOTHING deleted (someone has to look)
  - values equal            → one row kept, the others deleted:
        1. a label the SEC gave (fiscal_year < 10000) beats a relabeled one
        2. then the label the company's OTHER metrics use for that period
           (CRM capex 2020 vs 2021: the other 18 metrics say 2021 → keep 2021)
        3. then the row inserted first
        no clear winner       → reported, nothing deleted
→ dedupe_periods_202612.csv (every row of every group, with its verdict)
"""

import sys
from collections import Counter

import pandas as pd

TOL_DAYS = 7
SKIP = ("PARA", "XOM")            # two CIKs on one ticker: known, excluded from integrity_report too
OUT = "dedupe_periods_202612.csv"
RELABEL_BASE = 10_000

SQL = """
SELECT a.ticker, ma.name AS metric, ft.name AS form_type, a.fiscal_period,
       a.fiscal_year AS fy_a, a.period_start AS ps_a, a.period_end AS pe_a, a.value AS v_a, a.inserted_at AS ia_a,
       b.fiscal_year AS fy_b, b.period_start AS ps_b, b.period_end AS pe_b, b.value AS v_b, b.inserted_at AS ia_b
FROM fundamentals a
JOIN fundamentals b
  ON  b.ticker = a.ticker AND b.metric_id = a.metric_id AND b.form_type_id = a.form_type_id
  AND b.fiscal_period = a.fiscal_period AND b.fiscal_year > a.fiscal_year
  AND ABS(b.period_end - a.period_end) <= :tol
  AND ((a.period_start IS NULL AND b.period_start IS NULL)
       OR ABS(b.period_start - a.period_start) <= :tol)
JOIN metric_lookup ma    ON ma.id = a.metric_id
JOIN form_type_lookup ft ON ft.id = a.form_type_id
WHERE NOT (a.ticker = ANY(:skip))
"""


# ═════════════════════════════════════════════════════════════════════════
# pure logic (--selftest)
# ═════════════════════════════════════════════════════════════════════════

def groups(pairs: pd.DataFrame) -> list[pd.DataFrame]:
    """Pairs of copies → groups of rows (a row = ticker, metric, form, fiscal_period, fiscal_year)."""
    parent: dict = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    rows: dict = {}
    for r in pairs.itertuples(index=False):
        base = (r.ticker, r.metric, r.form_type, r.fiscal_period)
        ka, kb = base + (int(r.fy_a),), base + (int(r.fy_b),)
        rows[ka] = (r.ps_a, r.pe_a, r.v_a, r.ia_a)
        rows[kb] = (r.ps_b, r.pe_b, r.v_b, r.ia_b)
        parent[find(ka)] = find(kb)
    out: dict = {}
    for k, (ps, pe, v, ia) in rows.items():
        out.setdefault(find(k), []).append({"ticker": k[0], "metric": k[1], "form_type": k[2],
                                            "fiscal_period": k[3], "fiscal_year": k[4], "period_start": ps,
                                            "period_end": pe, "value": v, "inserted_at": ia})
    return [pd.DataFrame(g).sort_values("fiscal_year").reset_index(drop=True) for g in out.values()]


def same_values(g: pd.DataFrame) -> bool:
    v = g["value"].astype(float)
    return (v.max() - v.min()) <= 1e-9 * max(1.0, v.abs().max())


def choose(g: pd.DataFrame, usual_fy: dict) -> tuple[int | None, str]:
    """(fiscal_year to keep, why) — None when there is no clear winner."""
    c = g[g["fiscal_year"] < RELABEL_BASE]
    if len(c) == 1:
        return int(c["fiscal_year"].iloc[0]), "ετικέτα της SEC"
    c = c if len(c) else g
    key = (g["ticker"].iloc[0], g["form_type"].iloc[0], pd.Timestamp(g["period_end"].iloc[0]))
    usual = usual_fy.get(key)
    if usual is not None and (c["fiscal_year"] == usual).sum() == 1:
        return int(usual), "ίδια χρονιά με τα άλλα μεγέθη της περιόδου"
    first = c["inserted_at"].min()
    c2 = c[c["inserted_at"] == first]
    if len(c2) == 1:
        return int(c2["fiscal_year"].iloc[0]), "γράφτηκε πρώτη"
    return None, "χωρίς σαφή επιλογή"


def usual_years(groups_: list[pd.DataFrame]) -> dict:
    """(ticker, form, period_end) → the fiscal_year most groups keep by rule 1."""
    votes: dict = {}
    for g in groups_:
        c = g[g["fiscal_year"] < RELABEL_BASE]
        if len(c) == 1:
            key = (g["ticker"].iloc[0], g["form_type"].iloc[0], pd.Timestamp(g["period_end"].iloc[0]))
            votes.setdefault(key, Counter())[int(c["fiscal_year"].iloc[0])] += 1
    return {k: v.most_common(1)[0][0] for k, v in votes.items()
            if len(v) == 1 or v.most_common(2)[0][1] > v.most_common(2)[1][1]}


def plan(pairs: pd.DataFrame) -> pd.DataFrame:
    gs = groups(pairs)
    usual = usual_years(gs)
    out = []
    for n, g in enumerate(gs):
        g = g.copy()
        g["group"] = n
        if not same_values(g):
            g["verdict"], g["why"] = "μένει", "διαφορετικές τιμές: θέλει έλεγχο"
        else:
            keep, why = choose(g, usual)
            g["why"] = why
            g["verdict"] = ["κρατιέται" if keep is not None and fy == keep else
                            ("σβήνεται" if keep is not None else "μένει") for fy in g["fiscal_year"]]
        out.append(g)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def selftest() -> None:
    T = pd.Timestamp
    crm = [("CRM", m, "10-K", "FY", 2021, T("2020-02-01"), T("2021-01-31"), v, T("2026-08-29"),
            12021, T("2020-02-01"), T("2021-01-31"), v, T("2026-11-23"))
           for m, v in (("NetIncomeLoss", 4.072e9), ("Revenues", 2.1252e10), ("EarningsPerShareDiluted", 4.38))]
    capex = [("CRM", "PaymentsToAcquireProductiveAssets", "10-K", "FY", 2020, T("2020-02-01"), T("2021-01-31"),
              1.5e8, T("2026-10-20"), 2021, T("2020-02-01"), T("2021-01-31"), 1.5e8, T("2026-10-20"))]
    differ = [("ZZZ", "Revenues", "10-Q", "Q1", 2025, T("2025-01-01"), T("2025-03-31"), 100.0, T("2026-01-01"),
               12025, T("2025-01-01"), T("2025-03-29"), 101.0, T("2026-11-23"))]
    tie = [("YYY", "Revenues", "10-K", "FY", 2019, T("2019-01-01"), T("2019-12-31"), 5.0, T("2026-01-01"),
            2020, T("2019-01-01"), T("2019-12-31"), 5.0, T("2026-01-01"))]
    cols = ["ticker", "metric", "form_type", "fiscal_period", "fy_a", "ps_a", "pe_a", "v_a", "ia_a",
            "fy_b", "ps_b", "pe_b", "v_b", "ia_b"]
    p = plan(pd.DataFrame(crm + capex + differ + tie, columns=cols))
    gone = p[p["verdict"] == "σβήνεται"]
    # CRM: the 12021 copies go; capex keeps 2021 (what the other metrics use), 2020 goes
    assert sorted(zip(gone["metric"], gone["fiscal_year"])) == sorted(
        [("NetIncomeLoss", 12021), ("Revenues", 12021), ("EarningsPerShareDiluted", 12021),
         ("PaymentsToAcquireProductiveAssets", 2020)]), gone
    cap = p[p["metric"] == "PaymentsToAcquireProductiveAssets"]
    assert cap.loc[cap["fiscal_year"] == 2021, "why"].iloc[0] == "ίδια χρονιά με τα άλλα μεγέθη της περιόδου"
    assert (p.loc[p["ticker"] == "ZZZ", "verdict"] == "μένει").all()            # values differ
    assert (p.loc[p["ticker"] == "YYY", "verdict"] == "μένει").all()            # no clear winner
    # three copies of one period → one group, two deleted
    three = [("AAA", "Revenues", "10-K", "FY", 2021, T("2020-01-01"), T("2020-12-31"), 7.0, T("2026-08-01"),
              12020, T("2020-01-01"), T("2020-12-31"), 7.0, T("2026-11-23")),
             ("AAA", "Revenues", "10-K", "FY", 12020, T("2020-01-01"), T("2020-12-31"), 7.0, T("2026-11-23"),
              12021, T("2020-01-01"), T("2021-01-02"), 7.0, T("2026-11-30"))]
    q = plan(pd.DataFrame(three, columns=cols))
    assert q["group"].nunique() == 1 and (q["verdict"] == "σβήνεται").sum() == 2
    assert q.loc[q["verdict"] == "κρατιέται", "fiscal_year"].tolist() == [2021]
    print("selftest ok")


# ═════════════════════════════════════════════════════════════════════════
# run
# ═════════════════════════════════════════════════════════════════════════

def main() -> None:
    if "--selftest" in sys.argv:
        selftest()
        return
    from sqlalchemy import text
    from db import get_engine

    write = "--write" in sys.argv
    eng = get_engine()
    print(("ΕΓΓΡΑΦΗ (σβήσιμο)" if write else "DRY RUN (τίποτα δεν σβήνεται)") + " · ψάχνω διπλές περιόδους…")
    with eng.connect() as c:
        pairs = pd.read_sql(text(SQL), c, params={"tol": TOL_DAYS, "skip": list(SKIP)})
    if pairs.empty:
        print("Καμία διπλή περίοδος. ✅")
        return
    p = plan(pairs)
    p.to_csv(OUT, index=False)
    gone, stay = p[p["verdict"] == "σβήνεται"], p[p["verdict"] == "μένει"]
    print(f"\nΟμάδες: {p['group'].nunique()} σε {p['ticker'].nunique()} εταιρείες "
          f"({', '.join(sorted(p['ticker'].unique()))}) · γραμμές: {len(p)}")
    print(f"  σβήνονται {len(gone)} · κρατιούνται {(p['verdict'] == 'κρατιέται').sum()} · "
          f"μένουν για έλεγχο {len(stay)}")
    print("\nΑνά εταιρεία και λόγο:")
    print(p[p["verdict"] != "σβήνεται"].groupby(["ticker", "why"]).size().to_string())
    if len(gone):
        print("\nΠαραδείγματα που σβήνονται (μέχρι 10):")
        print(gone.head(10)[["ticker", "metric", "form_type", "fiscal_period", "fiscal_year",
                             "period_end", "value"]].to_string(index=False))
    if len(stay):
        print("\n⚠️ Μένουν για έλεγχο (δεν σβήνονται):")
        print(stay[["ticker", "metric", "form_type", "fiscal_period", "fiscal_year", "period_end",
                    "value", "why"]].to_string(index=False))
    print(f"\n→ {OUT}")

    if not write:
        print("Για σβήσιμο: ίδια εντολή με --write")
        return
    sql = text("""DELETE FROM fundamentals f
                  USING metric_lookup m, form_type_lookup ft
                  WHERE m.id = f.metric_id AND ft.id = f.form_type_id
                    AND f.ticker = :t AND m.name = :m AND ft.name = :f
                    AND f.fiscal_year = :fy AND f.fiscal_period = :fp""")
    n = 0
    with eng.begin() as c:
        for r in gone.itertuples():
            n += c.execute(sql, {"t": r.ticker, "m": r.metric, "f": r.form_type,
                                 "fy": int(r.fiscal_year), "fp": r.fiscal_period}).rowcount
    print(f"✍️  σβήστηκαν {n}/{len(gone)} γραμμές")


if __name__ == "__main__":
    main()
