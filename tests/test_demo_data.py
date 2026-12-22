"""The synthetic raw file behaves like the real one, so a green demo means the
real pipeline's code paths ran. No database needed."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import make_demo_data as demo
import prepare_data


@pytest.fixture(scope="module")
def raw() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    return pd.concat([demo.to_raw_layout(demo.closed_loans(20_000, rng), 1_000_000, rng),
                      demo.to_raw_layout(demo.open_loans(3_000, rng), 100_000_000, rng)], ignore_index=True)


def test_has_every_column_the_pipeline_reads(raw):
    assert set(prepare_data.RAW_COLUMNS) <= set(raw.columns)


def test_loan_ids_are_unique_and_below_the_seeded_error_ids(raw):
    assert raw["id"].is_unique
    assert raw["id"].max() < 900_000_000


def test_text_formats_parse_with_nothing_lost(raw):
    as_text = raw.astype({c: "str" for c in prepare_data.TEXT_COLUMNS})
    clean = prepare_data.clean(as_text)
    assert len(clean) == len(raw)
    for column in ("issue_d", "earliest_cr_line", "last_pymnt_d", "term_months", "int_rate"):
        assert clean[column].notna().all(), column
    assert set(clean["term_months"]) == {36, 60}
    assert clean["int_rate"].between(0.05, 0.32).all()


def test_open_loans_owe_something_and_have_time_left(raw):
    live = raw[raw["loan_status"].isin(prepare_data.OPEN_STATUS_DPD)]
    issued = pd.PeriodIndex(pd.to_datetime(live["issue_d"], format="%b-%Y"), freq="M")
    age = demo.BASE_MONTH.ordinal - issued.asi8
    term = live["term"].str.extract(r"(\d+)", expand=False).astype(int)
    assert (live["out_prncp"] > 0).all()
    assert (term.to_numpy() - age >= 1).all()


def test_same_seed_same_file():
    a, b = (demo.closed_loans(500, np.random.default_rng(3)) for _ in range(2))
    pd.testing.assert_frame_equal(a, b)
