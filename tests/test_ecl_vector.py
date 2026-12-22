"""The whole-book NumPy ECL against the loan-by-loan version. No database needed."""
import numpy as np
import pandas as pd
import pytest

from ecl import ecl_math, ecl_vector

SCENARIOS = [(0.6, 1.0), (0.3, 1.3), (0.1, 1.8)]
PD_CAP = 0.99


def loan(stage=1, balance=10_000.0, int_rate=0.12, remaining=24, pd_12m=0.05, lgd=0.8, floor_rate=0.0):
    horizon = {1: min(12, remaining), 2: remaining, 3: 0}[stage]
    return {"stage": stage, "balance": balance, "int_rate": int_rate, "remaining_months": remaining,
            "horizon_months": horizon, "pd_12m": pd_12m, "lgd": lgd, "floor_rate": floor_rate}


def test_golden_loan():
    # The worked example in docs/methodology.md: $298.69 and $393.52, base scenario only.
    book = pd.DataFrame([loan(1), loan(2), loan(3)])
    assert list(ecl_vector.final_ecl(book, [(1.0, 1.0)], PD_CAP)) == pytest.approx([298.69, 393.52, 8000.00])


def test_matches_the_loan_by_loan_version():
    loans = [loan(1), loan(2, remaining=57, int_rate=0.3), loan(1, remaining=3), loan(3),
             loan(2, pd_12m=0.9), loan(2, int_rate=0.0), loan(1, remaining=1)]
    result = ecl_vector.final_ecl(pd.DataFrame(loans), SCENARIOS, PD_CAP)
    for got, x in zip(result, loans):
        expected = sum(w * ecl_math.model_ecl(x["stage"], x["balance"], x["int_rate"], x["remaining_months"],
                                              min(x["pd_12m"] * m, PD_CAP), x["lgd"]) for w, m in SCENARIOS)
        assert got == pytest.approx(expected, abs=0.0051)


def test_floor_wins_when_it_is_higher():
    book = pd.DataFrame([loan(1, pd_12m=0.0005, floor_rate=0.01), loan(1, floor_rate=0.01)])
    low_risk, normal = ecl_vector.final_ecl(book, [(1.0, 1.0)], PD_CAP)
    assert low_risk == 100.00
    assert normal == 298.69


def test_what_if_pd_replaces_the_book_pd():
    book = pd.DataFrame([loan(1)])
    higher = ecl_vector.final_ecl(book, SCENARIOS, PD_CAP, np.array([0.10]))
    assert higher[0] > ecl_vector.final_ecl(book, SCENARIOS, PD_CAP)[0]
