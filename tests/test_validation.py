"""Validation maths on small cases worked out by hand. No database needed."""
import numpy as np
import pandas as pd
import pytest

from ecl import validation


def loans(rows):
    return pd.DataFrame(rows, columns=["default_flag", "last_paid_age", "pd_12m"]).assign(term_months=36)


def test_backtest_counts_only_loans_up_to_date_at_that_age():
    book = loans([
        (1, 2, 0.1),     # stopped paying at 2: already behind at age 6, so left out
        (1, 10, 0.1),    # defaults at 14: inside months 7-18
        (1, 20, 0.1),    # defaults at 24: outside the window
        (0, 6, 0.1),     # repaid at 6: gone
        (0, 36, 0.1),    # runs to term
    ])
    row = validation.backtest_by_age(book, 36, default_lag=4, min_loans=1).loc[6]
    assert row.loans == 3
    assert row.actual == pytest.approx(1 / 3)
    assert row.predicted == pytest.approx(0.1)


def test_backtest_measures_full_12_month_windows_only():
    table = validation.backtest_by_age(loans([(0, 36, 0.1), (1, 34, 0.1)]), 36, default_lag=4, min_loans=1)
    assert table.index.max() == 24
    assert table.loc[24].actual == 0     # last paid at 34, so it defaults at 38, after the window


def test_factor_turns_the_prediction_into_the_actual_rate():
    book = loans([(1, 10, 0.1)] + [(0, 36, 0.1)] * 4)
    row = validation.backtest_by_age(book, 36, default_lag=4, min_loans=1).loc[6]
    assert validation.adjust_pd(row.predicted, row.factor) == pytest.approx(row.actual) == pytest.approx(0.2)


def test_adjusted_pd_never_reaches_one():
    assert validation.adjust_pd(0.05, 1.0) == pytest.approx(0.05)
    assert 0.6 < validation.adjust_pd(0.6, 3.0) < 1


def test_factor_at_interpolates_between_ages():
    table = pd.DataFrame({"factor": [1.0, 2.0]}, index=[0, 10])
    assert list(validation.factor_at(table, [0, 5, 10, 50])) == [1.0, 1.5, 2.0, 2.0]


def test_psi_is_zero_for_the_same_sample_and_large_for_a_shift():
    x = np.random.default_rng(1).normal(size=5_000)
    assert validation.psi(x, x) == pytest.approx(0)
    assert validation.psi(x, x + 1) > 0.25


def test_bootstrap_interval_contains_the_auc():
    from sklearn.metrics import roc_auc_score
    rng = np.random.default_rng(1)
    y = rng.integers(0, 2, 2_000)
    s = y + rng.normal(scale=2, size=2_000)
    low, high = validation.bootstrap_auc(y, s, draws=100)
    assert low < roc_auc_score(y, s) < high
