"""Model validation maths: bootstrap interval, PSI and the 12-month PD backtest.

The backtest asks the question the ECL depends on: of the loans that were up
to date at age a, how many defaulted in the next 12 months, and what did the
constant-hazard PD say?

Expected columns: term_months, default_flag, last_paid_age (months from issue
to the last payment) and pd_12m.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

MIN_LOANS = 300      # an age with fewer loans than this is not reported


def bootstrap_auc(y, scores, draws: int = 200, seed: int = 42) -> tuple[float, float]:
    """95% percentile interval for the AUC."""
    y, scores = np.asarray(y), np.asarray(scores)
    rng = np.random.default_rng(seed)
    values = []
    for _ in range(draws):
        i = rng.integers(0, len(y), len(y))
        values.append(roc_auc_score(y[i], scores[i]))
    low, high = np.quantile(values, [0.025, 0.975])
    return float(low), float(high)


def psi(expected, actual, bins: int = 10) -> float:
    """Population stability index, using the expected sample's quantile bins."""
    expected = np.asarray(expected, dtype=float)
    actual = np.asarray(actual, dtype=float)
    expected, actual = expected[~np.isnan(expected)], actual[~np.isnan(actual)]
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)[1:-1]))
    e = np.bincount(np.searchsorted(edges, expected, side="right"), minlength=len(edges) + 1) / len(expected)
    a = np.bincount(np.searchsorted(edges, actual, side="right"), minlength=len(edges) + 1) / len(actual)
    e, a = np.maximum(e, 1e-6), np.maximum(a, 1e-6)      # an empty bin would give log(0)
    return float(np.sum((a - e) * np.log(a / e)))


def backtest_by_age(loans: pd.DataFrame, term: int, default_lag: int, min_loans: int = MIN_LOANS) -> pd.DataFrame:
    """Predicted and actual default over the next 12 months, by loan age.

    A charged-off loan is taken to default default_lag months after its last
    payment. Ages with less than 12 months left are not measured: a loan that
    stops paying near the end defaults after its term, so a shorter window
    would miss it. Only loans still up to date at each age count. Loans that had already stopped paying are left
    out: the engine handles those through DPD multipliers and staging, and
    including them would overstate the gap.

    factor is the ratio of actual to predicted cumulative hazard, so
    1 - (1 - PD)^factor turns the predicted PD into the actual rate.
    """
    x = loans[loans["term_months"] == term]
    defaulted = x["default_flag"].to_numpy() == 1
    last_paid = x["last_paid_age"].to_numpy(float)
    default_age = np.where(defaulted, last_paid + default_lag, np.inf)
    pd_12m = x["pd_12m"].to_numpy(float)
    rows = []
    for age in range(term - 11):
        # A good loan leaves at its last payment, so it must have paid after this age.
        up_to_date = np.where(defaulted, last_paid >= age, last_paid > age)
        if up_to_date.sum() < min_loans:
            continue
        actual = float((default_age[up_to_date] <= age + 12).mean())
        predicted = float(pd_12m[up_to_date].mean())
        rows.append((age, int(up_to_date.sum()), predicted, actual, np.log1p(-actual) / np.log1p(-predicted)))
    return pd.DataFrame(rows, columns=["age", "loans", "predicted", "actual", "factor"]).set_index("age")


def factor_at(table: pd.DataFrame, ages) -> np.ndarray:
    """Seasoning factor at each age: a straight line between measured ages, the last factor after them."""
    return np.interp(np.asarray(ages, dtype=float), table.index.to_numpy(float), table["factor"].to_numpy())


def adjust_pd(pd_values, factor):
    """Scale the cumulative hazard behind a PD. The result always stays between 0 and 1."""
    return 1 - (1 - np.asarray(pd_values, dtype=float)) ** np.asarray(factor, dtype=float)
