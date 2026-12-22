"""Roll rates, the PDs they imply, and the whole book recalculated outside Oracle."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import arrears_backtest as ab
from ecl import ecl_vector
from ecl.db import get_setting, read_frame


# ------------------------------------------------------------- maths, no database
def test_twelve_month_pd_from_a_roll_rate_matrix():
    # States: current, left the book, default. 1% default and 2% leave each month,
    # so the 12-month PD is 0.01 x (1 + 0.97 + ... + 0.97^11).
    m = np.array([[0.97, 0.02, 0.01], [0.5, 0.5, 0.0], [0.3, 0.0, 0.7]])
    expected = 0.01 * (1 - 0.97 ** 12) / 0.03
    # The last two rows don't matter: leaving and default are made absorbing.
    assert ab.twelve_month_default_probability(m) == pytest.approx([expected])


def test_implied_multiplier_reaches_the_target_through_the_cap():
    pds = np.array([0.05, 0.10, 0.60])
    m = ab.implied_multiplier(pds, 0.70, cap=0.99)
    assert np.minimum(pds * m, 0.99).mean() == pytest.approx(0.70)
    assert pds[2] * m > 0.99       # the riskiest loan is capped, so the others carry more


def test_a_higher_scenario_multiplier_is_a_rarer_year():
    assert ab.downturn_percentile(0.05, 1.0) < ab.downturn_percentile(0.05, 1.3) < ab.downturn_percentile(0.05, 1.8) < 1


# ------------------------------------------------------------- against the database
@pytest.fixture(scope="module")
def dates(conn) -> list:
    found = read_frame(conn, f"SELECT DISTINCT reporting_date FROM ecl_result WHERE {ab.REAL_MONTHS} ORDER BY 1")
    if len(found) < 2:
        pytest.skip("fewer than two months processed (run scripts/run_all_months.sh)")
    return [d.to_pydatetime() for d in found["reporting_date"]]


def test_every_loan_of_the_latest_month_matches_python_to_the_cent(conn, dates):
    scenarios = read_frame(conn, "SELECT weight, pd_multiplier FROM param_scenario")
    book = read_frame(conn, ab.INPUT_SQL, {"d": dates[-1]}).sort_values("loan_id")
    engine = read_frame(conn, "SELECT loan_id, ecl_final FROM ecl_result WHERE reporting_date = :d", {"d": dates[-1]})
    engine = engine.sort_values("loan_id")
    assert (book["loan_id"].to_numpy() == engine["loan_id"].to_numpy()).all()
    mine = ecl_vector.final_ecl(book, list(scenarios.itertuples(index=False, name=None)), get_setting(conn, "PD_CAP"))
    assert np.abs(mine - engine["ecl_final"].to_numpy()).max() < 0.011


def test_roll_rates_cover_every_loan_once(conn, dates):
    rolls = read_frame(conn, f"SELECT * FROM v_roll_rate WHERE {ab.REAL_MONTHS}")
    book = read_frame(conn, f"SELECT reporting_date, COUNT(*) AS loans FROM loan_snapshot WHERE {ab.REAL_MONTHS} "
                            "GROUP BY reporting_date").set_index("reporting_date")["loans"]
    by_month = rolls.groupby("reporting_date")["loans"].sum()
    assert list(by_month.index) == [pd.Timestamp(d) for d in dates[:-1]]     # the last month has no next month
    assert (by_month == book.loc[by_month.index]).all()
    # Someone 0 days late can't be 90 days late a month later.
    assert rolls[(rolls.from_band == "0-0") & (rolls.to_band == "DEFAULT")].empty
