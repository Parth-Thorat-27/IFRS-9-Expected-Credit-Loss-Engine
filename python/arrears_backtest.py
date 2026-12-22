"""Challenge the PDs of loans in arrears, and show what the provision depends on.

validate_model.py backtests loans that are up to date and leaves late loans
out, because the engine treats them separately. This script covers those late
loans:

  1. Compare the 12-month PD the engine uses for each DPD band with the one
     the month-to-month roll rates imply (V_ROLL_RATE).
  2. Follow the first month's loans to the last month: predicted against
     actual defaults.
  3. Reprice the latest month under other assumptions, one at a time.
  4. Translate the scenario multipliers into "a year this bad comes 1 in N".

Months after the first are simulated from the roll-rate matrix in
config/settings.json, so parts 1 and 2 test whether the engine agrees with the
book it runs on. They are not evidence about real borrowers. Nothing here
changes the engine or its results.

Usage: python python/arrears_backtest.py      (needs the database and a full run)
"""
from __future__ import annotations

from statistics import NormalDist

import numpy as np
import pandas as pd

from ecl import ecl_vector, markdown
from ecl.config import write_doc
from ecl.db import connect, get_setting, read_frame
from ecl.log import get_logger

log = get_logger("arrears_backtest")

# The tests' own made-up dates are in 2000; the real months start in 2019.
REAL_MONTHS = "reporting_date > DATE '2010-01-01'"
INPUT_SQL = "SELECT * FROM v_ecl_input WHERE reporting_date = :d"
BANDS_SQL = """SELECT from_dpd || '-' || to_dpd AS band, from_dpd, to_dpd, multiplier
                 FROM param_dpd_multiplier ORDER BY from_dpd"""
# A band is called too low when the engine's PD is below this share of the roll-rate PD.
TOLERANCE = 0.8


def pct(x: float) -> str:
    return "" if pd.isna(x) else f"{x:.1%}"


def usd(x: float) -> str:
    return f"${x / 1e6:,.2f}M"


# ------------------------------------------------------------- roll rates to PDs
def roll_matrix(rolls: pd.DataFrame, order: list[str]) -> pd.DataFrame:
    """Monthly transition shares between DPD bands, with EXITED and DEFAULT as the last two states."""
    states = [*order, "EXITED", "DEFAULT"]
    counts = rolls.pivot_table(index="from_band", columns="to_band", values="loans", aggfunc="sum", fill_value=0)
    counts = counts.reindex(index=states, columns=states, fill_value=0)
    return counts.div(counts.sum(axis=1).replace(0, 1), axis=0)


def twelve_month_default_probability(transitions: np.ndarray) -> np.ndarray:
    """Share of each band that defaults within 12 months.

    The last state is default and the one before it is "left the book". Both
    are made absorbing: a loan that defaults inside the year has defaulted,
    whatever happens to it afterwards. The matrix to the power of 12 is then
    where a loan can be after 12 monthly moves.
    """
    m = np.array(transitions, dtype=float)
    m[-2:] = 0
    m[-2, -2] = m[-1, -1] = 1
    return np.linalg.matrix_power(m, 12)[:-2, -1]


def implied_multiplier(pd_current: np.ndarray, target: float, cap: float) -> float:
    """The multiplier whose capped PDs average to the target, found by bisection."""
    low, high = 0.0, 1000.0
    if target >= cap:
        return high
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (mid, high) if np.minimum(pd_current * mid, cap).mean() < target else (low, mid)
    return (low + high) / 2


# ------------------------------------------------------------- scenario severity
def downturn_percentile(pd_12m: float, multiplier: float) -> float:
    """How severe a year is in which the PD rises by `multiplier`.

    In the single-factor (Vasicek) model behind the Basel formulas, the PD in
    a year at percentile q of the economy is
        PD(q) = N( (N^-1(PD) + sqrt(rho) N^-1(q)) / sqrt(1 - rho) ).
    Solved for q: 0.90 means a year this bad or worse comes about 1 in 10.
    rho is the Basel correlation for "other retail" loans, 16% for tiny PDs
    falling to 3%.
    """
    n = NormalDist()
    w = (1 - np.exp(-35 * pd_12m)) / (1 - np.exp(-35))
    rho = 0.03 * w + 0.16 * (1 - w)
    z = (n.inv_cdf(pd_12m * multiplier) * np.sqrt(1 - rho) - n.inv_cdf(pd_12m)) / np.sqrt(rho)
    return n.cdf(float(z))


# ------------------------------------------------------------- the book
def with_band(book: pd.DataFrame, bands: pd.DataFrame) -> pd.Series:
    """The DPD multiplier band of each loan. Stage 3 loans have none: their PD is 1."""
    band = pd.Series(None, index=book.index, dtype=object)
    for b in bands.itertuples():
        band[(book["stage"] != 3) & book["dpd"].between(b.from_dpd, b.to_dpd)] = b.band
    return band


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
    return book.groupby("band").agg(loans=("loan_id", "size"), predicted=("predicted", "mean"),
                                    actual=("defaulted", "mean"))


def sensitivities(book: pd.DataFrame, bands: pd.DataFrame, scenarios: pd.DataFrame, cap: float,
                  implied: dict[str, float]) -> list[tuple[str, float]]:
    """Total final ECL with one assumption changed at a time."""
    as_run = list(zip(scenarios["weight"], scenarios["pd_multiplier"]))

    def total(b=book, scenario_list=as_run, pd_12m=None) -> float:
        return float(ecl_vector.final_ecl(b, scenario_list, cap, pd_12m).sum())

    def only(code):
        return [(1.0, float(scenarios.set_index("scenario_code")["pd_multiplier"][code]))]

    # Loans that are up to date keep a multiplier of 1: their level comes from the PD model.
    multiplier = with_band(book, bands).map({**implied, bands["band"].iloc[0]: 1.0}).astype(float)
    from_rolls = np.minimum(book["pd_12m_current"] * multiplier, cap).where(book["stage"] != 3, 1.0)
    return [
        ("As reported", total()),
        ("Loans in arrears at the multipliers the roll rates imply", total(pd_12m=from_rolls)),
        ("Base scenario only", total(scenario_list=only("BASE"))),
        ("Severe scenario only", total(scenario_list=only("SEVERE"))),
        ("All PDs 10% higher", total(pd_12m=np.minimum(book["pd_12m"] * 1.1, 1.0))),
        ("All LGDs 10% higher (capped at 100%)", total(book.assign(lgd=np.minimum(book["lgd"] * 1.1, 1.0)))),
        ("No RBI floors", total(book.assign(floor_rate=0.0))),
    ]


def main() -> None:
    with connect() as conn:
        dates = [d.to_pydatetime() for d in read_frame(
            conn, f"SELECT DISTINCT reporting_date FROM ecl_result WHERE {REAL_MONTHS} ORDER BY 1")["reporting_date"]]
        if len(dates) < 2:
            raise SystemExit("needs at least two processed months: run scripts/run_all_months.sh first")
        scenarios = read_frame(conn, "SELECT scenario_code, weight, pd_multiplier FROM param_scenario ORDER BY pd_multiplier")
        bands = read_frame(conn, BANDS_SQL)
        order = bands["band"].tolist()
        cap = get_setting(conn, "PD_CAP")

        rolls = roll_matrix(read_frame(conn, f"SELECT * FROM v_roll_rate WHERE {REAL_MONTHS}"), order)
        observed = dict(zip(order, twelve_month_default_probability(rolls.to_numpy())))
        followed = cohort(conn, dates, bands)
        # Every loan-month whose next month is known: the same rows the roll rates count.
        earlier = pd.concat([read_frame(conn, INPUT_SQL, {"d": d}) for d in dates[:-1]], ignore_index=True)
        earlier = earlier.assign(band=with_band(earlier, bands)).groupby("band")
        latest = read_frame(conn, INPUT_SQL, {"d": dates[-1]})

    configured = dict(zip(bands["band"], bands["multiplier"]))
    engine_pd, model_pd = earlier["pd_12m"].mean(), earlier["pd_12m_current"].mean()
    implied = {b: implied_multiplier(earlier.get_group(b)["pd_12m_current"].to_numpy(), observed[b], cap) for b in order}
    for b in order:
        log.info("DPD %-6s PD used %.3f, roll-rate PD %.3f, multiplier %.1f, implied %.1f",
                 b, engine_pd[b], observed[b], configured[b], implied[b])
    short = [b for b in order[1:] if engine_pd[b] < TOLERANCE * observed[b]]

    runs = sensitivities(latest, bands, scenarios, cap, implied)
    reported = runs[0][1]
    for name, value in runs:
        log.info("%-60s %s (%+.1f%%)", name, usd(value), 100 * (value / reported - 1))
    typical_pd = float(latest.loc[latest["stage"] == 1, "pd_12m_current"].median())
    severity = [(s.scenario_code, s.pd_multiplier, downturn_percentile(typical_pd, s.pd_multiplier))
                for s in scenarios.itertuples() if s.pd_multiplier > 1]
    mean_multiplier = float((scenarios["weight"] * scenarios["pd_multiplier"]).sum())

    lines = [
        "# Loans in arrears, and what the provision depends on",
        "",
        f"Generated by `python/arrears_backtest.py` from {len(dates)} months, {dates[0]:%b %Y} to {dates[-1]:%b %Y}. "
        "It changes nothing in the engine. Every number below comes from that run.",
        "",
        "> The months after the first are simulated from the roll-rate matrix in `config/settings.json`. Parts 1 and 2 "
        "therefore test whether the engine agrees with the book it runs on. They say nothing about how real Lending "
        "Club borrowers behaved.",
        "",
        "## 1. Are the PDs for loans in arrears high enough?",
        "",
        "Monthly roll rates over all months (`V_ROLL_RATE`):",
        "",
        markdown.table(["From \\ to (DPD)", *rolls.columns.str.replace("EXITED", "Left the book").str.replace("DEFAULT", "Default (90+)")],
                       [[b, *[pct(v) for v in rolls.loc[b]]] for b in order], right=list(range(1, len(rolls.columns) + 1))),
        "",
        "Multiplying that matrix by itself twelve times gives the share of each band that defaults within a year. "
        "Against it, the average 12-month PD the engine uses for the same loans:",
        "",
        markdown.table(["DPD band", "Model PD", "Multiplier used", "PD used", "PD from roll rates", "Multiplier the roll rates imply"],
                       [[b, pct(model_pd[b]), f"{configured[b]:g}", pct(engine_pd[b]), pct(observed[b]),
                         f"{implied[b]:.1f}"] for b in order], right=[1, 2, 3, 4, 5]),
        "",
        (f"**Too low for loans {', '.join(short)} days late:** the PD used is less than {TOLERANCE:.0%} of what the roll "
         "rates give. The multipliers in `config/ecl_parameters.xml` were illustrative. A bank would set them from its "
         "own roll rates."
         if short else f"In every arrears band the PD used is at least {TOLERANCE:.0%} of what the roll rates give."),
        "",
        "Loans that are up to date keep a multiplier of 1, because their level comes from the PD model. Their row is "
        "there for comparison.",
        "",
        "## 2. One cohort followed to the end",
        "",
        f"Every loan performing in {dates[0]:%b %Y}, and whether it reached Stage 3 by {dates[-1]:%b %Y}:",
        "",
        markdown.table(["DPD band at the start", "Loans", f"Predicted defaults by {dates[-1]:%b %Y}", "Actual"],
                       [[b, f"{int(followed.loans[b]):,}", pct(followed.predicted[b]), pct(followed.actual[b])]
                        for b in order if b in followed.index], right=[1, 2, 3]),
        "",
        "Predictions spread the 12-month PD evenly over the months. Loans in arrears that default do it in the first few "
        "months, so an even spread is too slow for them even when the 12-month figure is right.",
        "",
        f"## 3. What the provision depends on, {dates[-1]:%b %Y}",
        "",
        "One assumption changed at a time, with staging as it was:",
        "",
        markdown.table(["Assumption", "Final ECL", "Change"],
                       [[name, usd(v), "" if i == 0 else f"{v / reported - 1:+.1%}"] for i, (name, v) in enumerate(runs)],
                       right=[1, 2]),
        "",
        "## 4. How bad are the downside scenarios?",
        "",
        "The scenarios multiply PDs by fixed numbers. The single-factor model behind the Basel capital formulas can say how "
        f"unusual such a year would be. For a loan with the median Stage 1 PD ({typical_pd:.2%}), using the Basel "
        "correlation for other retail loans:",
        "",
        markdown.table(["Scenario", "PD multiplier", "Percentile of the economy", "A year this bad or worse"],
                       [[f"`{code}`", f"{m:g}", f"{q:.0%}", f"about 1 in {1 / (1 - q):.0f}"] for code, m, q in severity],
                       right=[1, 2]),
        "",
        f"There is no upside scenario, so the weighted PD is {mean_multiplier:.2f} times the base PD: a deliberate lean "
        "towards caution. IFRS 9 asks for an unbiased estimate, so a bank would have to justify it or add an upside.",
        "",
    ]
    log.info("wrote %s", write_doc("arrears_backtest.md", "\n".join(lines)))


if __name__ == "__main__":
    main()
