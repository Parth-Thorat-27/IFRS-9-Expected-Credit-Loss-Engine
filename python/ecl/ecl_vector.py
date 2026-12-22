"""Whole-book ECL in NumPy: an independent check on the PL/SQL engine.

ecl_math.py works one loan at a time and backs the golden tests. This module
applies the same formulas to every loan at once, so a full month from
ecl_detail.csv can be recalculated in seconds without the database. It also
lets a what-if (a different PD, say) be priced without touching Oracle.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def scenario_ecl(book: pd.DataFrame, pd_12m: np.ndarray, multiplier: float, pd_cap: float) -> np.ndarray:
    """Unrounded ECL per loan for one scenario."""
    rate = book["int_rate"].to_numpy(float) / 12
    n = book["remaining_months"].to_numpy(float)
    horizon = book["horizon_months"].to_numpy(int)
    lgd = book["lgd"].to_numpy(float)
    start = book["balance"].to_numpy(float)

    safe_rate = np.where(rate == 0, 1.0, rate)   # avoids 0/0; the zero-rate branch is chosen below
    payment = np.where(rate == 0, start / n, start * safe_rate / (1 - (1 + safe_rate) ** -n))
    hazard = 1 - (1 - np.minimum(pd_12m * multiplier, pd_cap)) ** (1 / 12)

    balance, total = start.copy(), np.zeros(len(book))
    for t in range(1, int(horizon.max(initial=0)) + 1):
        loss = (1 - hazard) ** (t - 1) * hazard * lgd * np.maximum(balance, 0) * (1 + rate) ** -t
        total += np.where(t <= horizon, loss, 0.0)
        balance = balance * (1 + rate) - payment
    # Stage 3 has no schedule: the loss is expected now, on today's balance.
    return np.where(book["stage"].to_numpy() == 3, lgd * start, total)


def final_ecl(book: pd.DataFrame, scenarios: list[tuple[float, float]], pd_cap: float,
              pd_12m: np.ndarray | None = None) -> np.ndarray:
    """Weighted ECL after the RBI floor, in cents. scenarios = [(weight, pd multiplier), ...].

    pd_12m replaces the book's measurement PD for a what-if.
    """
    pds = book["pd_12m"].to_numpy(float) if pd_12m is None else np.asarray(pd_12m, dtype=float)
    weighted = sum(w * scenario_ecl(book, pds, m, pd_cap) for w, m in scenarios)
    floor = book["floor_rate"].to_numpy(float) * book["balance"].to_numpy(float)
    return np.maximum(np.round(weighted, 2), np.round(floor, 2))
