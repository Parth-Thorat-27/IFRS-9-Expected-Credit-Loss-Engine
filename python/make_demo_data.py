"""Write a small synthetic raw file, so the project runs without the Kaggle download.

The output has the columns and text formats of Lending Club's
accepted_2007_to_2018Q4.csv ("Dec-2015", " 36 months", "10+ years", the summary
lines at the end), so prepare_data.py and everything after it run unchanged.

EVERY LOAN HERE IS MADE UP. Borrowers are drawn from simple distributions and
default through a known logistic formula. The file exists to prove the pipeline
works end to end (scripts/demo.sh, GitHub Actions). It says nothing about real
credit risk, and none of its results belong in the README or docs/.

Two features are built in on purpose, so the validation steps have something
to find:
  - loans issued in 2015 default more often than their application data
    suggests (VINTAGE_DRIFT_2015), so a model trained to 2014 under-predicts;
  - a few hundred records carry Lending Club's dti = 999 placeholder.

Usage: python python/make_demo_data.py [--closed 60000] [--open 12000] [--out PATH]
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from ecl.config import RAW_DIR, load_settings
from ecl.log import get_logger

log = get_logger("make_demo_data")

DEMO_FILE = RAW_DIR / "demo_accepted_loans.csv"      # the name config.RAW_FILE gives a demo run
BASE_MONTH = pd.Period("2019-03", "M")

GRADES = np.array(list("ABCDEFG"))
GRADE_SHARE = [0.19, 0.29, 0.27, 0.14, 0.07, 0.03, 0.01]
GRADE_RATE = dict(zip(GRADES, [0.072, 0.106, 0.139, 0.176, 0.210, 0.248, 0.280]))
GRADE_FICO = dict(zip(GRADES, [735, 706, 694, 688, 684, 681, 680]))
# Log-odds of default over a 36-month term for an otherwise average borrower.
GRADE_LOGIT = dict(zip(GRADES, [-2.85, -2.10, -1.60, -1.25, -1.00, -0.75, -0.55]))
VINTAGE_DRIFT_2015 = 0.18

# Closed loans: share issued per year. 60-month loans stop in 2013, the last
# vintage whose full term fits before the data ends (prepare_data.py's rule).
ISSUE_YEAR_SHARE = {2010: 0.03, 2011: 0.05, 2012: 0.09, 2013: 0.18, 2014: 0.25, 2015: 0.40}

EMP_LENGTHS = ["< 1 year", *["1 year"], *[f"{n} years" for n in range(2, 10)], "10+ years", None]
EMP_SHARE = [0.08, 0.065, 0.09, 0.08, 0.06, 0.06, 0.05, 0.045, 0.045, 0.04, 0.325, 0.06]
PURPOSES = ["debt_consolidation", "credit_card", "home_improvement", "other", "major_purchase",
            "small_business", "medical", "car"]
PURPOSE_SHARE = [0.58, 0.23, 0.065, 0.055, 0.02, 0.015, 0.015, 0.02]
STATES = ["CA", "NY", "TX", "FL", "IL", "NJ", "PA", "OH", "GA", "NC", "VA", "WA", "AZ", "MA", "CO"]
STATE_SHARE = [0.18, 0.11, 0.11, 0.09, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.04, 0.04, 0.04, 0.04]

# Open loans keep the real file's status mix (docs/data_profile.md), with the
# arrears shares raised so that a small book still has loans in every bucket.
OPEN_STATUS_SHARE = {"Current": 0.930, "In Grace Period": 0.015, "Late (16-30 days)": 0.010,
                     "Late (31-120 days)": 0.043, "Default": 0.002}


def level_payment(amount, annual_rate, term):
    r = annual_rate / 12
    return amount * r / (1 - (1 + r) ** -term)


def month_text(periods: pd.PeriodIndex) -> np.ndarray:
    return np.asarray(periods.strftime("%b-%Y"), dtype=object)


def borrowers(n: int, rng: np.random.Generator) -> pd.DataFrame:
    """Application data, the same for closed and open loans."""
    grade = rng.choice(GRADES, size=n, p=GRADE_SHARE)
    fico_low = np.clip(rng.normal(pd.Series(grade).map(GRADE_FICO), 22), 660, 845)
    fico_low = (fico_low // 5 * 5).astype(int)               # Lending Club reports 5-point ranges
    amount = np.clip(np.round(rng.lognormal(9.4, 0.6, n) / 25) * 25, 1000, 40000)
    dti = np.round(np.clip(rng.normal(18.5, 8.5, n), 0, 45), 2)
    dti[rng.random(n) < 0.004] = 999.0                       # the undefined-DTI placeholder
    return pd.DataFrame({
        "loan_amnt": amount,
        "funded_amnt": amount,
        "int_rate": np.round(np.clip(pd.Series(grade).map(GRADE_RATE) + rng.normal(0, 0.011, n), 0.0532, 0.3099), 4),
        "grade": grade,
        "sub_grade": np.char.add(grade.astype(str), rng.integers(1, 6, n).astype(str)),
        "emp_length": rng.choice(np.array(EMP_LENGTHS, dtype=object), size=n, p=EMP_SHARE),
        "home_ownership": rng.choice(["MORTGAGE", "RENT", "OWN"], size=n, p=[0.49, 0.40, 0.11]),
        "annual_inc": np.round(rng.lognormal(11.1, 0.5, n), 0),
        "verification_status": rng.choice(["Source Verified", "Not Verified", "Verified"], size=n,
                                          p=[0.38, 0.34, 0.28]),
        "purpose": rng.choice(PURPOSES, size=n, p=PURPOSE_SHARE),
        "addr_state": rng.choice(STATES, size=n, p=STATE_SHARE),
        "dti": dti,
        "delinq_2yrs": rng.poisson(0.3, n),
        "fico_range_low": fico_low,
        "fico_range_high": fico_low + 4,
        "inq_last_6mths": rng.poisson(0.6, n),
        "open_acc": 1 + rng.poisson(10.5, n),
        "pub_rec": rng.poisson(0.2, n),
        "revol_bal": np.round(rng.lognormal(9.2, 1.0, n), 0),
        "revol_util": np.round(np.clip(rng.normal(0.50, 0.24, n), 0, 1.1), 3),
        "total_acc": 12 + rng.poisson(13, n),
        "mort_acc": rng.poisson(1.6, n),
        "pub_rec_bankruptcies": (rng.random(n) < 0.12).astype(int),
        "application_type": np.where(rng.random(n) < 0.05, "Joint App", "Individual"),
        "history_months": rng.integers(40, 420, n),
    })


def default_logit(df: pd.DataFrame) -> np.ndarray:
    """The known truth behind the synthetic defaults."""
    return (df["grade"].map(GRADE_LOGIT)
            + 0.45 * (df["term_months"] == 60)
            - 0.35 * (np.log(df["annual_inc"]) - 11.1)
            - 0.007 * (df["fico_range_low"] - df["grade"].map(GRADE_FICO))
            + 0.012 * (df["dti"].clip(upper=45) - 18.5)
            + 0.10 * df["inq_last_6mths"]
            + 0.55 * (df["purpose"] == "small_business")
            + 0.15 * (df["home_ownership"] == "RENT")
            + VINTAGE_DRIFT_2015 * (df["issue"].dt.year == 2015)).to_numpy(dtype=float)


def closed_loans(n: int, rng: np.random.Generator) -> pd.DataFrame:
    df = borrowers(n, rng)
    year = rng.choice(list(ISSUE_YEAR_SHARE), size=n, p=list(ISSUE_YEAR_SHARE.values()))
    df["issue"] = pd.PeriodIndex.from_fields(year=year, month=rng.integers(1, 13, n), freq="M")
    df["term_months"] = np.where((year <= 2013) & (rng.random(n) < 0.25), 60, 36)

    defaulted = rng.random(n) < 1 / (1 + np.exp(-default_logit(df)))
    df["loan_status"] = np.where(defaulted, "Charged Off", "Fully Paid")
    # A defaulter repays a random share of the principal first, then a small
    # part of what is left is recovered, less the collector's fee.
    repaid = np.where(defaulted, rng.beta(1.6, 3.2, n), 1.0)
    df["total_rec_prncp"] = np.round(df["funded_amnt"] * repaid, 2)
    owed = df["funded_amnt"] - df["total_rec_prncp"]
    recovery_rate = np.where(rng.random(n) < 0.55, rng.beta(1.5, 9.0, n), 0.0)
    df["recoveries"] = np.round(owed * recovery_rate, 2)
    df["collection_recovery_fee"] = np.round(df["recoveries"] * 0.17, 2)
    last_payment = df["issue"].dt.year * 12 + df["issue"].dt.month + np.round(df["term_months"] * repaid).astype(int)
    df["last_payment"] = pd.PeriodIndex(pd.PeriodIndex.from_ordinals(
        np.minimum(last_payment - 1 - 1970 * 12, BASE_MONTH.ordinal), freq="M"))
    df["out_prncp"] = 0.0
    df["fico_now"] = df["fico_range_low"] + np.where(defaulted, -90, 5) + rng.normal(0, 25, n)
    return df


def open_loans(n: int, rng: np.random.Generator) -> pd.DataFrame:
    df = borrowers(n, rng)
    df["term_months"] = np.where(rng.random(n) < 0.40, 60, 36)
    age = rng.integers(3, df["term_months"].to_numpy() - 1)   # at least 2 months left
    df["issue"] = pd.PeriodIndex(pd.PeriodIndex.from_ordinals(BASE_MONTH.ordinal - age, freq="M"))
    df["loan_status"] = rng.choice(list(OPEN_STATUS_SHARE), size=n, p=list(OPEN_STATUS_SHARE.values()))

    r, term = df["int_rate"] / 12, df["term_months"]
    balance = df["funded_amnt"] * ((1 + r) ** term - (1 + r) ** age) / ((1 + r) ** term - 1)
    df["out_prncp"] = np.round(balance, 2)
    df["total_rec_prncp"] = np.round(df["funded_amnt"] - df["out_prncp"], 2)
    df["recoveries"] = 0.0
    df["collection_recovery_fee"] = 0.0
    late = df["loan_status"] != "Current"
    df["last_payment"] = pd.PeriodIndex(pd.PeriodIndex.from_ordinals(
        BASE_MONTH.ordinal - np.where(late, 2, 0), freq="M"))
    df["fico_now"] = df["fico_range_low"] + rng.normal(0, 30, n) - 70 * late
    return df


def to_raw_layout(df: pd.DataFrame, first_id: int, rng: np.random.Generator) -> pd.DataFrame:
    """Lending Club's column names and text formats."""
    n = len(df)
    fico_now = np.clip(df["fico_now"], 500, 845) // 5 * 5
    return pd.DataFrame({
        # Gaps between ids, as in the real file.
        "id": first_id + np.cumsum(rng.integers(1, 40, n)),
        "loan_amnt": df["loan_amnt"], "funded_amnt": df["funded_amnt"],
        "term": " " + df["term_months"].astype(str) + " months",
        "int_rate": (df["int_rate"] * 100).round(2),
        "installment": level_payment(df["funded_amnt"], df["int_rate"], df["term_months"]).round(2),
        "grade": df["grade"], "sub_grade": df["sub_grade"], "emp_length": df["emp_length"],
        "home_ownership": df["home_ownership"], "annual_inc": df["annual_inc"],
        "verification_status": df["verification_status"], "issue_d": month_text(pd.PeriodIndex(df["issue"])),
        "loan_status": df["loan_status"], "purpose": df["purpose"], "addr_state": df["addr_state"],
        "dti": df["dti"], "delinq_2yrs": df["delinq_2yrs"],
        "earliest_cr_line": month_text(pd.PeriodIndex.from_ordinals(
            pd.PeriodIndex(df["issue"]).asi8 - df["history_months"].to_numpy(), freq="M")),
        "fico_range_low": df["fico_range_low"], "fico_range_high": df["fico_range_high"],
        "inq_last_6mths": df["inq_last_6mths"], "open_acc": df["open_acc"], "pub_rec": df["pub_rec"],
        "revol_bal": df["revol_bal"], "revol_util": (df["revol_util"] * 100).round(1),
        "total_acc": df["total_acc"], "out_prncp": df["out_prncp"], "total_rec_prncp": df["total_rec_prncp"],
        "recoveries": df["recoveries"], "collection_recovery_fee": df["collection_recovery_fee"],
        "last_pymnt_d": month_text(pd.PeriodIndex(df["last_payment"])),
        "last_fico_range_high": fico_now + 4, "last_fico_range_low": fico_now,
        "application_type": df["application_type"], "mort_acc": df["mort_acc"],
        "pub_rec_bankruptcies": df["pub_rec_bankruptcies"],
        "hardship_flag": np.where((df["out_prncp"] > 0) & (rng.random(n) < 0.004), "Y", "N"),
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--closed", type=int, default=60_000, help="closed loans (PD model, LGD)")
    parser.add_argument("--open", type=int, default=12_000, help="open loans (the live book)")
    parser.add_argument("--out", type=Path, default=DEMO_FILE)
    parser.add_argument("--config", help="settings file (for the seed)")
    args = parser.parse_args()

    rng = np.random.default_rng([load_settings(args.config)["seed"], 900])
    raw = pd.concat([to_raw_layout(closed_loans(args.closed, rng), 1_000_000, rng),
                     to_raw_layout(open_loans(args.open, rng), 100_000_000, rng)], ignore_index=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    raw.to_csv(args.out, index=False, lineterminator="\n")
    # The real file ends with summary lines that have no loan on them.
    with open(args.out, "a", encoding="utf-8", newline="\n") as f:
        f.write(f"Total amount funded in policy code 1: {int(raw['funded_amnt'].sum())}{',' * (raw.shape[1] - 1)}\n")
    log.info("SYNTHETIC data: %d closed and %d open loans -> %s", args.closed, args.open, args.out)


if __name__ == "__main__":
    main()
