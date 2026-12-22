"""The statistical tests behind the validation and backtest reports, checked
against cases with a known answer. No database needed."""
from __future__ import annotations

import numpy as np
import pytest
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score

from ecl import ecl_math
from ecl.calibration import RecalibratedPD, logit
from ecl.validation import (basel_retail_correlation, downturn_percentile, jeffreys_p_value, psi,
                            twelve_month_default_probability)


# ----------------------------------------------------------------- recalibration
@pytest.fixture(scope="module")
def drifted():
    """A model fitted before default rates rose, and a sample from after the rise."""
    rng = np.random.default_rng(1)
    x = rng.normal(size=(40_000, 1))
    chance = lambda level: 1 / (1 + np.exp(-(level + 0.8 * x[:, 0])))  # noqa: E731
    before, after = (rng.random(len(x)) < chance(level) for level in (-2.0, -1.6))
    return x, LogisticRegression().fit(x, before), after.astype(int)


def test_recalibration_fixes_the_level_and_keeps_the_ranking(drifted):
    x, old_model, after = drifted
    model = RecalibratedPD(old_model).fit(x, after)
    final = model.predict_proba(x)[:, 1]
    assert model.raw_pd(x).mean() < after.mean() - 0.03            # the drift is really there
    assert final.mean() == pytest.approx(after.mean(), abs=1e-4)   # and is gone
    assert roc_auc_score(after, final) == pytest.approx(roc_auc_score(after, model.raw_pd(x)), abs=1e-12)


def test_recalibration_refuses_to_reverse_the_ranking(drifted):
    x, old_model, after = drifted
    with pytest.raises(ValueError, match="reverse"):
        RecalibratedPD(old_model).fit(x, 1 - after)


def test_logit_survives_the_extremes():
    assert logit(0.5) == 0
    assert np.isfinite(logit([0.0, 1.0])).all()


# ----------------------------------------------------------------- the statistics
def test_psi_is_zero_for_the_same_sample_and_grows_with_a_shift():
    x = np.random.default_rng(2).normal(size=20_000)
    assert psi(x, x) == 0
    assert psi(x, x + 0.1) < 0.10 < psi(x, x + 0.6)


def test_jeffreys_flags_a_pd_that_is_too_low_only():
    assert jeffreys_p_value(100, 1000, 0.10) == pytest.approx(0.5, abs=0.02)   # spot on
    assert jeffreys_p_value(100, 1000, 0.07) < 0.05                            # too low
    assert jeffreys_p_value(100, 1000, 0.15) > 0.95                            # cautious


def test_twelve_month_pd_from_a_roll_rate_matrix():
    # States: current, left the book, default. 1% default and 2% leave each month,
    # so the 12-month PD is 0.01 x (1 + 0.97 + ... + 0.97^11).
    m = np.array([[0.97, 0.02, 0.01], [0.5, 0.5, 0.0], [0.3, 0.0, 0.7]])
    expected = 0.01 * (1 - 0.97 ** 12) / 0.03
    # The last two rows don't matter: leaving and default are made absorbing.
    assert twelve_month_default_probability(m) == pytest.approx([expected])


def test_basel_correlation_and_downturn_percentile():
    assert basel_retail_correlation(0.0) == pytest.approx(0.16)
    assert basel_retail_correlation(1.0) == pytest.approx(0.03)
    # A worse multiplier is a rarer year.
    assert 0.5 < downturn_percentile(0.05, 1.3) < downturn_percentile(0.05, 1.8) < 1


# ----------------------------------------------------------------- the vectorised ECL
def test_book_losses_matches_the_loan_by_loan_schedule():
    loans = [  # balance, rate, remaining, horizon, PD, LGD
        (10_000.0, 0.12, 24, 12, 0.05, 0.80),    # the golden loan, Stage 1
        (10_000.0, 0.12, 24, 24, 0.05, 0.80),    # and Stage 2
        (7_500.0, 0.0, 18, 18, 0.20, 0.90),      # no interest: straight-line balance
        (1_200.0, 0.25, 1, 1, 0.99, 1.00),       # last month
    ]
    together = ecl_math.book_losses(*(np.array(c) for c in zip(*loans)))
    one_by_one = [sum(m.loss for m in ecl_math.schedule(b, r, n, h, p, lgd)) for b, r, n, h, p, lgd in loans]
    assert together == pytest.approx(one_by_one)
    assert np.round(together[:2], 2).tolist() == [298.69, 393.52]


def test_undiscounted_loss_is_larger():
    args = ([10_000.0], [0.12], [24], [24], [0.05], [0.80])
    assert ecl_math.book_losses(*args, discounted=False)[0] > ecl_math.book_losses(*args)[0]
