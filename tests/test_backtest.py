"""The whole book, re-performed outside Oracle, and the observed roll rates."""
from __future__ import annotations

import pandas as pd
import pytest

import backtest_ecl as bt
from ecl.db import read_frame


@pytest.fixture(scope="module")
def dates(conn) -> list:
    found = read_frame(conn, f"SELECT DISTINCT reporting_date FROM ecl_result WHERE {bt.REAL_MONTHS} ORDER BY 1")
    if len(found) < 2:
        pytest.skip("fewer than two months processed (run scripts/run_all_months.sh)")
    return [d.to_pydatetime() for d in found["reporting_date"]]


def test_every_loan_of_the_latest_month_matches_python_to_the_cent(conn, dates):
    scenarios = read_frame(conn, "SELECT scenario_code, weight, pd_multiplier FROM param_scenario")
    check = bt.reperform(conn, dates[-1:], scenarios).iloc[0]
    # Oracle stores cents and Python doesn't round, so half a cent is the most they may differ by.
    assert check.largest <= 0.005 + 1e-6
    assert check.loans > 0


def test_roll_rates_cover_every_loan_once(conn, dates):
    rolls = read_frame(conn, f"SELECT * FROM v_roll_rate WHERE {bt.REAL_MONTHS}")
    book = read_frame(conn, f"SELECT reporting_date, COUNT(*) AS loans FROM loan_snapshot WHERE {bt.REAL_MONTHS} "
                            "GROUP BY reporting_date").set_index("reporting_date")["loans"]
    by_month = rolls.groupby("reporting_date")["loans"].sum()
    assert list(by_month.index) == [pd.Timestamp(d) for d in dates[:-1]]     # the last month has no next month
    assert (by_month == book.loc[by_month.index]).all()
    # Someone 0 days late can't be 90 days late a month later.
    assert rolls[(rolls.from_band == "0-0") & (rolls.to_band == "DEFAULT")].empty


def test_pds_for_loans_in_arrears_are_not_far_below_what_the_book_shows(conn, dates):
    """The finding that changed the DPD multipliers must not come back."""
    bands = read_frame(conn, "SELECT from_dpd, to_dpd FROM param_dpd_multiplier ORDER BY from_dpd")
    bands["band"] = bands["from_dpd"].astype(int).astype(str) + "-" + bands["to_dpd"].astype(int).astype(str)
    order = bands["band"].tolist()
    matrix = bt.roll_matrix(read_frame(conn, f"SELECT * FROM v_roll_rate WHERE {bt.REAL_MONTHS}"), order)
    observed = dict(zip(order, bt.twelve_month_default_probability(matrix.to_numpy())))
    book = read_frame(conn, bt.INPUT_SQL, {"d": dates[0]})
    used = book.assign(band=bt.with_band(book, bands)).groupby("band")["pd_12m"].mean()
    for band in order[1:]:
        assert used[band] >= 0.8 * observed[band], f"DPD {band}: PD used {used[band]:.1%}, observed {observed[band]:.1%}"
