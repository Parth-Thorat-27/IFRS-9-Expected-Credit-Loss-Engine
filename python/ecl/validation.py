"""Statistical tests used by validate_model.py and backtest_ecl.py.

Each is a few lines on purpose: they are standard tests, written out so they
can be read and explained rather than imported as a black box.
"""
from __future__ import annotations

import numpy as np
from scipy.stats import beta, norm
from sklearn.metrics import roc_auc_score


def psi(expected, actual, bins: int = 10) -> float:
    """Population stability index between two samples of one score or feature.

    Bins are the deciles of `expected`. The usual reading: below 0.10 stable,
    0.10 to 0.25 some shift, above 0.25 a different population.
    """
    expected, actual = (np.asarray(a, dtype=float) for a in (expected, actual))
    expected, actual = expected[~np.isnan(expected)], actual[~np.isnan(actual)]
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))[1:-1]
    e, a = (np.bincount(np.searchsorted(edges, x, side="right"), minlength=len(edges) + 1) / len(x)
            for x in (expected, actual))
    # An empty bin would make the logarithm infinite.
    e, a = np.maximum(e, 1e-6), np.maximum(a, 1e-6)
    return float(np.sum((a - e) * np.log(a / e)))


def jeffreys_p_value(defaults: int, loans: int, predicted_pd: float) -> float:
    """One-sided Jeffreys test, the ECB's test for PD back-testing.

    The probability that the true default rate is at or below the predicted
    PD, given the defaults seen. Below 0.05: the PD is too low.
    """
    return float(beta.cdf(predicted_pd, defaults + 0.5, loans - defaults + 0.5))


def auc_interval(y, score, rounds: int = 200, seed: int = 42) -> tuple[float, float]:
    """95% bootstrap confidence interval for the AUC."""
    y, score = np.asarray(y), np.asarray(score)
    rng = np.random.default_rng(seed)
    draws = []
    for _ in range(rounds):
        i = rng.integers(0, len(y), len(y))
        draws.append(roc_auc_score(y[i], score[i]))
    return float(np.quantile(draws, 0.025)), float(np.quantile(draws, 0.975))


def twelve_month_default_probability(transitions: np.ndarray) -> np.ndarray:
    """PD over 12 months for each starting bucket of a monthly roll-rate matrix.

    `transitions` is square, with default as the last state and "left the book"
    as the one before it. Both are made absorbing: a loan that defaults inside
    the year has defaulted, whatever happens to it afterwards.
    """
    m = np.array(transitions, dtype=float)
    m[-2:] = 0
    m[-2, -2] = m[-1, -1] = 1
    return np.linalg.matrix_power(m, 12)[:-2, -1]


def basel_retail_correlation(pd_12m):
    """Asset correlation for 'other retail' exposures (Basel CRE31): 16% for tiny PDs down to 3%."""
    w = (1 - np.exp(-35 * np.asarray(pd_12m, dtype=float))) / (1 - np.exp(-35))
    return 0.03 * w + 0.16 * (1 - w)


def downturn_percentile(pd_12m: float, multiplier: float) -> float:
    """How severe a year is in which the PD rises by `multiplier`.

    In the single-factor (Vasicek) model behind the Basel formulas, the PD in
    a year at percentile q of the economy is
        PD(q) = N( (N^-1(PD) + sqrt(rho) N^-1(q)) / sqrt(1 - rho) ).
    Solved for q: 0.90 means a year this bad or worse comes about 1 in 10.
    """
    rho = basel_retail_correlation(pd_12m)
    z = (norm.ppf(pd_12m * multiplier) * np.sqrt(1 - rho) - norm.ppf(pd_12m)) / np.sqrt(rho)
    return float(norm.cdf(z))
