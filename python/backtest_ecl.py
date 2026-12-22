"""Challenge the monthly ECL and write docs/backtest_report.md.

  1. Re-perform every month's ECL in Python, outside Oracle, loan by loan.
  2. Compare the PD used for loans in arrears with what those loans went on to
     do (V_ROLL_RATE), and derive the DPD multipliers the book itself implies.
  3. Follow the first month's loans to the last month: predicted against
     actual defaults.
  4. Re-run the latest month under other assumptions, to show which ones the
     provision really depends on.
  5. Translate the scenario multipliers into "a year this bad comes 1 in N".

Months after the first are simulated from the roll-rate matrix in
config/settings.json, so parts 2 and 3 test whether the engine is consistent
with the book it runs on. They are not evidence about real borrowers.

Usage: python python/backtest_ecl.py
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from ecl import markdown
from ecl.config import write_doc
from ecl.db import connect, get_setting, read_frame
from ecl.ecl_math import book_losses
from ecl.log import get_logger
from ecl.validation import downturn_percentile, twelve_month_default_probability

log = get_logger("backtest_ecl")

# The tests' own made-up dates are in 2000; the real months start in 2019.
REAL_MONTHS = "reporting_date > DATE '2010-01-01'"
SCENARIO_COLUMNS = {"BASE": "ecl_base", "DOWNSIDE": "ecl_downside", "SEVERE": "ecl_severe"}
# The multipliers of the original specification, kept to show what changing them did.
SPEC_MULTIPLIERS = {"0-0": 1.0, "1-30": 2.0, "31-60": 3.5, "61-90": 6.0}
INPUT_SQL = "SELECT * FROM v_ecl_input WHERE reporting_date = :d"
RESULT_SQL = """SELECT loan_id, ecl_base, ecl_downside, ecl_severe, ecl_weighted, ecl_final
                  FROM ecl_result WHERE reporting_date = :d"""


def pct(x: float) -> str:
    return "" if pd.isna(x) else f"{x:.1%}"


def usd(x: float) -> str:
    return f"${x / 1e6:,.2f}M"


# ------------------------------------------------------------- the ECL, re-performed
def ecl_of(book: pd.DataFrame, scenarios: pd.DataFrame, pd_factor: float = 1.0, lgd_factor: float = 1.0) -> pd.DataFrame:
    """Every loan's ECL per scenario, weighted and after floors, from V_ECL_INPUT rows."""
    lgd = np.minimum(book["lgd"] * lgd_factor, 1.0)
    impaired = (book["stage"] == 3).to_numpy()
    out = pd.DataFrame({"loan_id": book["loan_id"]})
    weighted = np.zeros(len(book))
    for s in scenarios.itertuples():
        pd_12m = np.minimum(book["pd_12m"] * pd_factor * s.pd_multiplier, book["pd_cap"])
        ecl = np.where(impaired, lgd * book["balance"],
                       book_losses(book["balance"], book["int_rate"], book["remaining_months"],
                                   book["horizon_months"], pd_12m, lgd))
        out[SCENARIO_COLUMNS[s.scenario_code]] = ecl
        weighted += s.weight * ecl
    out["ecl_weighted"] = weighted
    out["ecl_final"] = np.maximum(weighted, book["floor_rate"] * book["balance"])
    return out


def reperform(conn, dates, scenarios) -> pd.DataFrame:
    rows = []
    for d in dates:
        mine = ecl_of(read_frame(conn, INPUT_SQL, {"d": d}), scenarios)
        both = mine.merge(read_frame(conn, RESULT_SQL, {"d": d}), on="loan_id", suffixes=("", "_db"), how="outer")
        columns = [*SCENARIO_COLUMNS.values(), "ecl_weighted", "ecl_final"]
        diff = np.column_stack([(both[c] - both[f"{c}_db"]).abs() for c in columns])
        rows.append({"date": d, "loans": len(both), "oracle": both["ecl_final_db"].sum(),
                     "python": both["ecl_final"].sum(), "largest": float(np.max(diff))})
    return pd.DataFrame(rows)


# ------------------------------------------------------------- arrears behaviour
def with_band(book: pd.DataFrame, bands: pd.DataFrame) -> pd.Series:
    """The PARAM_DPD_MULTIPLIER band of each loan; Stage 3 loans have none."""
    band = pd.Series(None, index=book.index, dtype=object)
    for b in bands.itertuples():
        band[(book["stage"] != 3) & book["dpd"].between(b.from_dpd, b.to_dpd)] = b.band
    return band


def roll_matrix(rolls: pd.DataFrame, order: list[str]) -> pd.DataFrame:
    states = [*order, "EXITED", "DEFAULT"]
    counts = rolls.pivot_table(index="from_band", columns="to_band", values="loans", aggfunc="sum", fill_value=0)
    counts = counts.reindex(index=states, columns=states, fill_value=0)
    return counts.div(counts.sum(axis=1).replace(0, 1), axis=0)


def implied_multiplier(pd_current: np.ndarray, target: float, cap: float) -> float:
    """The multiplier whose capped PDs average to the target, found by bisection."""
    low, high = 0.0, 1000.0
    if target >= cap:
        return high
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (mid, high) if np.minimum(pd_current * mid, cap).mean() < target else (low, mid)
    return (low + high) / 2


def cohort(conn, dates, bands: pd.DataFrame) -> pd.DataFrame:
    """Loans performing at the first date: predicted against actual defaults by the last date."""
    first, last = dates[0], dates[-1]
    months = (last.year - first.year) * 12 + last.month - first.month
    book = read_frame(conn, INPUT_SQL, {"d": first})
    book = book[book["stage"] != 3].copy()
    defaulted = read_frame(conn, f"""SELECT DISTINCT loan_id FROM loan_stage_history
                                      WHERE stage = 3 AND {REAL_MONTHS} AND reporting_date > :d""", {"d": first})
    book["band"] = with_band(book, bands)
    book["defaulted"] = book["loan_id"].isin(defaulted["loan_id"])
    book["predicted"] = 1 - (1 - book["pd_12m"]) ** (months / 12)
    return book.groupby("band").agg(loans=("loan_id", "size"), pd_12m=("pd_12m", "mean"),
                                    predicted=("predicted", "mean"), actual=("defaulted", "mean"))


# ------------------------------------------------------------- sensitivities
def rescaled(book: pd.DataFrame, bands: pd.DataFrame, multipliers: dict[str, float]) -> pd.DataFrame:
    """The same loans with other DPD multipliers."""
    new = with_band(book, bands).map(multipliers)
    pd_12m = np.minimum(book["pd_12m_current"] * new, book["pd_cap"]).where(book["stage"] != 3, 1.0)
    return book.assign(pd_12m=pd_12m)


def sensitivities(conn, latest, book: pd.DataFrame, scenarios, bands, implied: dict[str, float],
                  sicr_absolute: float) -> list[tuple[str, float]]:
    final = lambda b, s=scenarios, **kw: float(ecl_of(b, s, **kw)["ecl_final"].sum())  # noqa: E731
    only = lambda code: scenarios.assign(weight=(scenarios["scenario_code"] == code).astype(float))  # noqa: E731
    floors = read_frame(conn, "SELECT stage, restructured_flag, floor_rate FROM param_floor WHERE stage IN (1, 2)")
    floor_of = {(int(r.stage), r.restructured_flag): r.floor_rate for r in floors.itertuples()}

    def restaged(ratio: float) -> pd.DataFrame:
        """Move loans across the PD-deterioration test only; the other staging rules keep their result."""
        b = book.merge(read_frame(conn, "SELECT loan_id, pd_12m_orig FROM pd_score WHERE reporting_date = :d", {"d": latest}))
        worse = ((b["pd_12m_current"] >= ratio * b["pd_12m_orig"])
                 & (b["pd_12m_current"] - b["pd_12m_orig"] >= sicr_absolute))
        stage = np.select([(b["stage"] == 1) & worse, (b["reason_code"] == "PD_DETERIORATION") & ~worse], [2, 1], b["stage"])
        horizon = np.select([stage == 1, stage == 2], [np.minimum(12, b["remaining_months"]), b["remaining_months"]], 0)
        rate = [floor_of.get((int(s), f), old) for s, f, old in zip(stage, b["restructured_flag"], b["floor_rate"])]
        return b.assign(stage=stage, horizon_months=horizon, floor_rate=rate)

    # In arrears and nearly matured: the schedule says the loan is repaid in a
    # month or two, but a borrower who has stopped paying won't do that.
    stuck = book["dpd"].gt(0) & book["stage"].ne(3) & book["remaining_months"].lt(12)
    extended = ecl_of(book, scenarios)["ecl_final"].to_numpy(copy=True)
    flat = sum(s.weight * np.minimum(book["pd_12m"] * s.pd_multiplier, book["pd_cap"]) for s in scenarios.itertuples())
    extended = np.where(stuck, np.maximum(extended, flat * book["lgd"] * book["balance"]), extended)

    return [
        ("DPD multipliers the book implies (part 2)", final(rescaled(book, bands, {**implied, "0-0": 1.0}))),
        ("DPD multipliers of the original specification", final(rescaled(book, bands, SPEC_MULTIPLIERS))),
        ("Base scenario only", final(book, only("BASE"))),
        ("Severe scenario only", final(book, only("SEVERE"))),
        ("All PDs 10% higher", final(book, pd_factor=1.1)),
        ("All LGDs 10% higher (capped at 100%)", final(book, lgd_factor=1.1)),
        ("Stage 2 at 1.5x origination PD instead of 2x", final(restaged(1.5))),
        ("Stage 2 at 3x origination PD instead of 2x", final(restaged(3.0))),
        ("Loans in arrears within 12 months of maturity: a full year of default risk on today's balance", float(extended.sum())),
        ("No RBI floors", float(ecl_of(book, scenarios)["ecl_weighted"].sum())),
    ]


def main() -> None:
    with connect() as conn:
        dates = [d.to_pydatetime() for d in read_frame(
            conn, f"SELECT DISTINCT reporting_date FROM ecl_result WHERE {REAL_MONTHS} ORDER BY 1")["reporting_date"]]
        if len(dates) < 2:
            raise SystemExit("needs at least two processed months: run scripts/run_all_months.sh first")
        scenarios = read_frame(conn, "SELECT scenario_code, weight, pd_multiplier FROM param_scenario ORDER BY pd_multiplier")
        bands = read_frame(conn, "SELECT from_dpd, to_dpd, multiplier FROM param_dpd_multiplier ORDER BY from_dpd")
        bands["band"] = bands["from_dpd"].astype(int).astype(str) + "-" + bands["to_dpd"].astype(int).astype(str)
        order = bands["band"].tolist()
        cap = get_setting(conn, "PD_CAP")

        check = reperform(conn, dates, scenarios)
        largest = check["largest"].max()
        log.info("re-performed %d loan-months: largest difference $%.4f", check["loans"].sum(), largest)

        rolls = roll_matrix(read_frame(conn, f"SELECT * FROM v_roll_rate WHERE {REAL_MONTHS}"), order)
        observed = dict(zip(order, twelve_month_default_probability(rolls.to_numpy())))
        followed = cohort(conn, dates, bands)

        latest = dates[-1]
        book = read_frame(conn, INPUT_SQL, {"d": latest})
        everything = pd.concat([read_frame(conn, INPUT_SQL, {"d": d}) for d in dates[:-1]], ignore_index=True)
        everything["band"] = with_band(everything, bands)
        implied = {b: implied_multiplier(everything.loc[everything["band"] == b, "pd_12m_current"].to_numpy(), observed[b], cap)
                   for b in order}
        base_ecl = float(ecl_of(book, scenarios)["ecl_final"].sum())
        runs = sensitivities(conn, latest, book, scenarios, bands, implied, get_setting(conn, "SICR_ABSOLUTE"))
        typical_pd = float(book.loc[book["stage"] == 1, "pd_12m_current"].median())

    configured = dict(zip(bands["band"], bands["multiplier"]))
    engine_pd = {b: everything.loc[everything["band"] == b, "pd_12m"].mean() for b in order}
    current_pd = {b: everything.loc[everything["band"] == b, "pd_12m_current"].mean() for b in order}
    spec_pd = {b: np.minimum(everything.loc[everything["band"] == b, "pd_12m_current"] * SPEC_MULTIPLIERS.get(b, 1), cap).mean()
               for b in order}
    in_arrears = [b for b in order if b != "0-0"]
    short = [b for b in in_arrears if engine_pd[b] < 0.8 * observed[b]]
    for b in order:
        log.info("DPD %-6s PD used %.3f, observed %.3f, multiplier %.1f, implied %.1f",
                 b, engine_pd[b], observed[b], configured[b], implied[b])

    severity = [(s.scenario_code, s.pd_multiplier, downturn_percentile(typical_pd, s.pd_multiplier))
                for s in scenarios.itertuples() if s.pd_multiplier > 1]
    mean_multiplier = float((scenarios["weight"] * scenarios["pd_multiplier"]).sum())

    lines = [
        "# ECL backtest and sensitivity report",
        "",
        f"Generated by `python/backtest_ecl.py` on {date.today():%Y-%m-%d} from {len(dates)} months, "
        f"{dates[0]:%b %Y} to {dates[-1]:%b %Y}. Every number below comes from that run.",
        "",
        "> The months after the first are simulated from the roll-rate matrix in `config/settings.json`. Parts 2 and 3 "
        "therefore test whether the engine is consistent with the book it runs on. They say nothing about how real "
        "Lending Club borrowers behaved.",
        "",
        "## 1. Every loan re-performed outside Oracle",
        "",
        "`python/ecl/ecl_math.py` implements the formulas separately from the PL/SQL. It recalculated every loan in "
        "every month from the same inputs (`V_ECL_INPUT`):",
        "",
        markdown.table(["Month", "Loans", "Final ECL, Oracle", "Final ECL, Python", "Largest difference on any loan"],
                       [[f"{r.date:%b %Y}", f"{r.loans:,}", f"${r.oracle:,.2f}", f"${r.python:,.2f}", f"${r.largest:.4f}"]
                        for r in check.itertuples()], right=[1, 2, 3, 4]),
        "",
        f"The largest difference across {check['loans'].sum():,} loan-months and five amounts per loan is ${largest:.4f}. "
        "Oracle stores cents, so anything up to half a cent is rounding.",
        "",
        "## 2. Are the PDs for loans in arrears high enough?",
        "",
        "Observed monthly roll rates over all months (`V_ROLL_RATE`):",
        "",
        markdown.table(["From \\ to (DPD)", *rolls.columns.str.replace("EXITED", "Left the book").str.replace("DEFAULT", "Default (90+)")],
                       [[b, *[pct(v) for v in rolls.loc[b]]] for b in order], right=list(range(1, len(rolls.columns) + 1))),
        "",
        "Multiplying that matrix by itself twelve times gives the share of each band that defaults within a year. "
        "Against it, the average 12-month PD the engine uses for the same loans:",
        "",
        markdown.table(["DPD band", "Model PD before multiplier", "Multiplier used", "PD used", "Observed 12-month PD",
                        "Multiplier the book implies", "PD under the original specification"],
                       [[b, pct(current_pd[b]), f"{configured[b]:g}", pct(engine_pd[b]), pct(observed[b]),
                         f"{implied[b]:.1f}", pct(spec_pd[b])] for b in order], right=[1, 2, 3, 4, 5, 6]),
        "",
        ("**The PDs for loans in arrears are too low** in band" + ("s " if len(short) > 1 else " ") + ", ".join(short)
         + ": less than 80% of what the book shows. The multipliers should be raised towards the implied ones."
         if short else
         "In every arrears band the PD used is at least 80% of the observed one. The original specification's multipliers "
         "(2, 3.5 and 6) were illustrative; this test showed they were far too low, and the parameters were changed "
         "([decisions.md](decisions.md))."),
        "",
        "Loans that are up to date keep a multiplier of 1: their level comes from the PD model, and the observed figure is "
        "there for comparison only.",
        "",
        "## 3. One cohort followed to the end",
        "",
        f"Every loan performing in {dates[0]:%b %Y}, and whether it reached Stage 3 by {dates[-1]:%b %Y}:",
        "",
        markdown.table(["DPD band at the start", "Loans", f"Predicted defaults by {dates[-1]:%b %Y}", "Actual"],
                       [[b, f"{int(followed.loans[b]):,}", pct(followed.predicted[b]), pct(followed.actual[b])]
                        for b in order if b in followed.index], right=[1, 2, 3]),
        "",
        "Predictions spread the 12-month PD evenly over the months. Loans in arrears that default do it in the first few "
        "months, so an even spread predicts too few early defaults even when the 12-month figure is right. It costs most "
        "on loans close to maturity, whose schedule ends before the predicted defaults arrive; part 4 puts a number on it.",
        "",
        f"## 4. What the provision depends on, {latest:%b %Y}",
        "",
        f"Final ECL as reported: {usd(base_ecl)}. One assumption changed at a time:",
        "",
        markdown.table(["Assumption", "Final ECL", "Change", "Change, %"],
                       [[name, usd(v), f"{'+' if v >= base_ecl else '-'}{usd(abs(v - base_ecl))}", f"{v / base_ecl - 1:+.1%}"]
                        for name, v in runs], right=[1, 2, 3]),
        "",
        "The Stage 2 threshold rows only move loans across the PD-deterioration test. They don't rebuild the cure history.",
        "",
        "## 5. How bad are the downside scenarios?",
        "",
        "The scenarios multiply PDs by fixed numbers. The single-factor model behind the Basel capital formulas can say how "
        f"unusual such a year would be. For a loan with the median Stage 1 PD ({typical_pd:.2%}), using the Basel "
        "correlation for other retail loans:",
        "",
        markdown.table(["Scenario", "PD multiplier", "Percentile of the economy", "A year this bad or worse"],
                       [[f"`{code}`", f"{m:g}", f"{q:.0%}", f"about 1 in {1 / (1 - q):.0f}"] for code, m, q in severity],
                       right=[1, 2]),
        "",
        f"There is no upside scenario, so the weighted PD is {mean_multiplier:.2f} times the base PD. That is a deliberate "
        "lean towards caution. IFRS 9 asks for an unbiased estimate, so a bank would have to justify it or add an upside.",
        "",
    ]
    write_doc("backtest_report.md", "\n".join(lines))
    for name, value in runs:
        log.info("%-60.60s %s (%+.1f%%)", name, usd(value), 100 * (value / base_ecl - 1))


if __name__ == "__main__":
    main()
