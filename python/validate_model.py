"""Validate the PD model and the ECL engine from files, without the database.

  1. Refit the PD model from data/processed/loans_dev.csv and check that it
     reproduces the metrics in models/pd_model.json.
  2. Bootstrap interval for the AUC, a gradient-boosting challenger, a simple
     recalibration, and PSI from training to the test vintage and live book.
  3. Backtest the 12-month PD by loan age: a direct test of constant hazard.
  4. Recalculate every exported month in Python and compare it to the engine.
  5. Price the backtest finding on the real March 2019 book.

Nothing here changes the engine or its results. Writes
docs/model_validation.md and docs/img/pd_backtest.svg.

Usage: python python/validate_model.py
Needs data/raw, data/processed and reports/*/ecl_detail.csv from a full run.
"""
from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd
from lxml import etree
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score

from ecl import ecl_vector, features, markdown, validation
from ecl.config import CONFIG_DIR, DOCS_DIR, MODELS_DIR, PROCESSED_DIR, RAW_DIR, REPORTS_DIR
from ecl.log import get_logger
from ecl.pd import term_to_12m
from train_pd_model import X_COLUMNS, build_pipeline

log = get_logger("validate_model")

RAW_FILE = RAW_DIR / "accepted_2007_to_2018Q4.csv"
BASE_MONTH = "20190331"      # the one real month-end; later months are simulated
DEFAULT_LAG = 4              # last payment, a missed due date a month later, then 90 days
LAGS = (3, 4, 5)
AGES_36 = (0, 3, 6, 9, 12, 18, 24)
AGES_60 = (0, 6, 12, 18, 24, 30, 36, 42, 48)


def pct(x: float) -> str:
    return f"{x:.2%}"


def load_dev() -> pd.DataFrame:
    dev = features.add_derived_features(pd.read_csv(PROCESSED_DIR / "loans_dev.csv"))
    dev["issue_d"] = pd.to_datetime(dev["issue_d"])
    # The database returns loans in load order; a fixed order keeps the refit repeatable.
    dev = dev.sort_values("loan_id").reset_index(drop=True)
    dev["year"] = dev["issue_d"].dt.year
    # last_pymnt_d is known only after the loan has run. It dates the outcome
    # here and is never a model input.
    paid = pd.read_csv(RAW_FILE, usecols=["id", "last_pymnt_d"], dtype=str)
    paid = paid[paid["id"].str.fullmatch(r"\d+", na=False)]
    last = pd.to_datetime(dev["loan_id"].map(dict(zip(paid["id"].astype("int64"), paid["last_pymnt_d"]))),
                          format="%b-%Y")
    # No last payment means the borrower never paid: age 0.
    dev["last_paid_age"] = ((last.dt.year - dev["year"]) * 12 + last.dt.month - dev["issue_d"].dt.month).fillna(0)
    return dev


def challenger(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    # Missing becomes its own category, exactly as in the model in use.
    text = features.to_category_strings
    levels = {c: sorted(v.unique()) for c, v in text(train[features.CATEGORICAL_FEATURES]).items()}

    def prepare(frame):
        x = frame[X_COLUMNS].copy()
        for c, values in text(frame[features.CATEGORICAL_FEATURES]).items():
            # A category never seen in training counts as missing data.
            x[c] = pd.Categorical(values.where(values.isin(levels[c])), categories=levels[c])
        return x
    model = HistGradientBoostingClassifier(learning_rate=0.05, max_iter=300, l2_regularization=1.0,
                                           early_stopping=True, categorical_features="from_dtype", random_state=42)
    return model.fit(prepare(train), train["default_flag"]).predict_proba(prepare(test))[:, 1]


def recalibrated(dev: pd.DataFrame, test: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Train to 2013, fit a logistic recalibration on 2014, apply to 2015: (before, after)."""
    early, recent = dev[dev["year"] <= 2013], dev[dev["year"] == 2014]
    model = build_pipeline().fit(early[X_COLUMNS], early["default_flag"])

    def logit(frame):
        p = model.predict_proba(frame[X_COLUMNS])[:, 1]
        return p, np.log(p / (1 - p)).reshape(-1, 1)
    _, x_recent = logit(recent)
    before, x_test = logit(test)
    link = LogisticRegression(C=1e6).fit(x_recent, recent["default_flag"])
    return before, link.predict_proba(x_test)[:, 1]


def read_parameters() -> tuple[list[tuple[float, float]], float]:
    root = etree.parse(str(CONFIG_DIR / "ecl_parameters.xml")).getroot()
    scenarios = [(float(s.get("weight")), float(s.get("pdMultiplier"))) for s in root.iterfind("scenarios/scenario")]
    return scenarios, float(root.find("settings/setting[@name='PD_CAP']").get("value"))


def read_detail(folder) -> pd.DataFrame:
    return pd.read_csv(folder / "ecl_detail.csv").rename(columns=str.lower)


def replicate(scenarios, pd_cap) -> list[dict]:
    rows = []
    for folder in sorted(p for p in REPORTS_DIR.iterdir() if re.fullmatch(r"\d{8}", p.name)):
        book = read_detail(folder)
        gap = np.abs(ecl_vector.final_ecl(book, scenarios, pd_cap) - book["ecl_final"].to_numpy())
        rows.append({"month": f"{pd.Timestamp(folder.name):%b %Y}", "loans": len(book),
                     "ecl": book["ecl_final"].sum(), "max_gap": round(float(gap.max()), 2)})
    return rows


def price(book, tables, scenarios, pd_cap) -> float:
    """Final ECL with the seasoning factor on up-to-date Stage 1 and 2 loans."""
    factor = np.ones(len(book))
    for term, table in tables.items():
        rows = ((book["term_months"] == term) & (book["dpd"] == 0) & (book["stage"] < 3)).to_numpy()
        factor[rows] = validation.factor_at(table, book.loc[rows, "age"])
    adjusted = validation.adjust_pd(book["pd_12m"], factor)
    return float(ecl_vector.final_ecl(book, scenarios, pd_cap, adjusted).sum())


def write_chart(table: pd.DataFrame, path) -> None:
    """Static SVG with fixed colours, because GitHub shows it as an image."""
    left, right, top, bottom, width, height = 56, 640, 62, 300, 780, 350
    t = table
    peak = np.ceil(t[["predicted", "actual", "adjusted"]].to_numpy().max() * 100) / 100

    def x(age):
        return left + (right - left) * age / 24

    def y(v):
        return bottom - (bottom - top) * v / peak
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" font-family="Segoe UI, Arial, sans-serif" font-size="13">',
             f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
             '<text x="16" y="24" font-size="16" font-weight="600" fill="#1f2328">Default in the next 12 months, by loan age</text>',
             '<text x="16" y="43" fill="#59636e">36-month loans issued in 2015, up to date at each age</text>']
    for v in np.arange(0, peak + 0.001, 0.02):
        parts.append(f'<line x1="{left}" x2="{right}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#d1d9e0"/>'
                     f'<text x="{left - 8}" y="{y(v) + 4:.1f}" text-anchor="end" fill="#59636e">{v:.0%}</text>')
    for age in range(0, 25, 6):
        parts.append(f'<text x="{x(age):.1f}" y="{bottom + 20}" text-anchor="middle" fill="#59636e">{age}</text>')
    parts.append(f'<text x="{(left + right) / 2}" y="{bottom + 40}" text-anchor="middle" fill="#59636e">Months since issue</text>')
    for column, label, colour, dash in (("actual", "Actual", "#1f2328", ""),
                                        ("adjusted", "Seasoning-adjusted", "#0969da", ' stroke-dasharray="6 4"'),
                                        ("predicted", "Constant hazard", "#bc4c00", "")):
        points = " ".join(f"{x(a):.1f},{y(v):.1f}" for a, v in t[column].items())
        parts.append(f'<polyline points="{points}" fill="none" stroke="{colour}" stroke-width="2.5"{dash}/>'
                     f'<text x="{right + 8}" y="{y(t[column].iloc[-1]) + 4:.1f}" fill="{colour}">{label}</text>')
    path.parent.mkdir(exist_ok=True)
    path.write_text("\n".join(parts + ["</svg>"]) + "\n", encoding="utf-8", newline="\n")


def backtest_rows(table: pd.DataFrame, ages) -> str:
    return markdown.table(
        ["Age (months)", "Loans up to date", "Predicted", "Actual", "Actual / predicted", "Adjusted"],
        [[a, f"{int(r.loans):,}", pct(r.predicted), pct(r.actual), f"{r.actual / r.predicted:.2f}", pct(r.adjusted)]
         for a in ages if a in table.index for r in [table.loc[a]]], right=[0, 1, 2, 3, 4, 5])


def main() -> None:
    dev = load_dev()
    train, test = dev[dev["year"] <= 2014], dev[dev["year"] == 2015]
    y = test["default_flag"].to_numpy()

    log.info("refitting the PD model")
    model = build_pipeline().fit(train[X_COLUMNS], train["default_flag"])
    dev["pd_term"] = model.predict_proba(dev[X_COLUMNS])[:, 1]
    dev["pd_12m"] = term_to_12m(dev["pd_term"], dev["term_months"])
    train, test = dev[dev["year"] <= 2014], dev[dev["year"] == 2015]
    p = test["pd_term"].to_numpy()
    auc = roc_auc_score(y, p)
    stored = json.loads((MODELS_DIR / "pd_model.json").read_text(encoding="utf-8"))["metrics"]["auc_test"]
    if abs(auc - stored) > 1e-4:
        raise SystemExit(f"refit AUC {auc:.6f} does not match models/pd_model.json ({stored}): different data or library versions")
    low, high = validation.bootstrap_auc(y, p)

    log.info("challenger and recalibration")
    q = challenger(train, test)
    before, after = recalibrated(dev, test)

    base = pd.read_csv(PROCESSED_DIR / "portfolio_base.csv")
    base = features.add_derived_features(base)
    base["pd_term"] = model.predict_proba(base[X_COLUMNS])[:, 1]
    psi_rows = [[f"`{c}`", f"{validation.psi(train[c], test[c]):.3f}", f"{validation.psi(train[c], base[c]):.3f}"]
                for c in ("pd_term", "fico", "int_rate", "dti", "log_annual_inc", "loan_amnt", "revol_util")]

    rate_36 = validation.psi(train.loc[train["term_months"] == 36, "int_rate"], test["int_rate"])

    log.info("12-month PD backtest")
    # Factors come from earlier vintages and are tested on later ones.
    groups = {36: (dev[dev["year"] <= 2014], dev[dev["year"] == 2015]),
              60: (dev[dev["year"] <= 2012], dev[dev["year"] == 2013])}
    tests, fitted, recent = {}, {}, {}
    for lag in LAGS:
        for term, (fit_loans, test_loans) in groups.items():
            fitted[lag, term] = validation.backtest_by_age(fit_loans, term, lag)
            recent[lag, term] = table = validation.backtest_by_age(test_loans, term, lag)
            table["adjusted"] = validation.adjust_pd(table["predicted"], validation.factor_at(fitted[lag, term], table.index))
            tests[lag, term] = table
    t36, t60 = tests[DEFAULT_LAG, 36], tests[DEFAULT_LAG, 60]
    write_chart(t36, DOCS_DIR / "img" / "pd_backtest.svg")

    def mean_error(table, column):
        return float((table[column] - table["actual"]).abs().mean())

    log.info("recalculating every exported month")
    scenarios, pd_cap = read_parameters()
    months = replicate(scenarios, pd_cap)

    book = read_detail(REPORTS_DIR / BASE_MONTH).merge(base[["loan_id", "term_months"]], on="loan_id", validate="1:1")
    book["age"] = book["term_months"] - book["remaining_months"]
    engine = float(ecl_vector.final_ecl(book, scenarios, pd_cap).sum())
    impact = []
    for lag in LAGS:
        for name, source in (("Earlier vintages", fitted), ("Latest matured vintages", recent)):
            value = price(book, {t: source[lag, t] for t in (36, 60)}, scenarios, pd_cap)
            impact.append([lag, name, f"${value / 1e6:.1f}M", f"{value / engine - 1:+.1%}"])
    central = [float(r[3].rstrip("%")) for r in impact if r[0] == DEFAULT_LAG]
    every = [float(r[3].rstrip("%")) for r in impact]
    total = sum(m["loans"] for m in months)
    worst = max(m["max_gap"] for m in months)
    r12, r0 = t36.loc[12], t36.loc[0]
    share60 = base.loc[base["term_months"] == 60, "balance"].sum() / base["balance"].sum()

    lines = [
        "# Model validation", "",
        "Generated by `python/validate_model.py`. It reads files only and changes nothing in the engine, so every "
        "published ECL figure stays as it was. Every number below comes from that run.", "",
        "## Findings", "",
        f"1. **The engine calculates correctly.** A separate NumPy version reproduces all {total:,} loan-month results "
        f"to within ${worst:.2f}, a rounding difference.",
        f"2. **The constant-hazard assumption doesn't hold.** For up-to-date 2015 loans, actual 12-month defaults are "
        f"{r0.actual / r0.predicted:.2f}x the prediction at issue and {r12.actual / r12.predicted:.2f}x at 12 months old.",
        f"3. **It matters for the provision.** Correcting for loan age would raise the March 2019 ECL by "
        f"{min(central):.0f}% to {max(central):.0f}% on the central assumption, and by {min(every):.0f}% to "
        f"{max(every):.0f}% across all the cases tested.",
        f"4. **A more complex model isn't the fix.** Gradient boosting adds {roc_auc_score(y, q) - auc:.4f} AUC.",
        f"5. **The 60-month loans have no out-of-time test.** The 2015 test set is all 36-month loans, but 60-month "
        f"loans are {share60:.0%} of the live balance.", "",
        "## Discrimination and calibration", "",
        f"The refit reproduces the published test AUC: {auc:.4f}, with a 95% bootstrap interval of {low:.4f} to {high:.4f}.", "",
        markdown.table(["Model, tested on 2015 loans", "AUC", "Brier", "Mean PD", "Actual"], [
            ["Logistic regression (in use)", f"{auc:.4f}", f"{brier_score_loss(y, p):.4f}", pct(p.mean()), pct(y.mean())],
            ["Gradient boosting (challenger)", f"{roc_auc_score(y, q):.4f}", f"{brier_score_loss(y, q):.4f}", pct(q.mean()), pct(y.mean())],
            ["Logistic, trained to 2013", f"{roc_auc_score(y, before):.4f}", f"{brier_score_loss(y, before):.4f}", pct(before.mean()), pct(y.mean())],
            ["The same, recalibrated on 2014", f"{roc_auc_score(y, after):.4f}", f"{brier_score_loss(y, after):.4f}", pct(after.mean()), pct(y.mean())],
        ], right=[1, 2, 3, 4]), "",
        "Recalibrating on the previous year closes only part of the gap in the level, because 2015 loans defaulted "
        "more often than 2014 loans with similar application data.", "",
        "## Population stability", "",
        "PSI against the training loans. A common rule of thumb: under 0.10 is stable, 0.10 to 0.25 is worth a look, "
        "above 0.25 is a real shift. Interest rate moves most, for two reasons: the 2015 test set has no 60-month "
        f"loans, which carry higher rates, and rates on 36-month loans were lower too (PSI {rate_36:.3f} for that "
        "term alone).", "",
        markdown.table(["Input", "2015 test loans", "Live book"], psi_rows, right=[1, 2]), "",
        "## Backtest of the 12-month PD by loan age", "",
        "![Predicted and actual 12-month default rate by loan age](img/pd_backtest.svg)", "",
        f"**How it works.** Take the loans still up to date at each age and count those that default within 12 months. "
        f"The file has no default date, so default is taken as {DEFAULT_LAG} months after the last payment: a missed "
        "due date, then 90 days. Loans already behind are left out, because the engine treats them separately.", "",
        "**Adjusted** scales the predicted hazard by a factor for loan age, learned from earlier vintages only.", "",
        "### 36-month loans issued in 2015 (factors from 2007 to 2014)", "", backtest_rows(t36, AGES_36), "",
        f"Mean absolute error over all ages: {mean_error(t36, 'predicted') * 100:.2f} percentage points "
        f"before the adjustment, {mean_error(t36, 'adjusted') * 100:.2f} after.", "",
        "### 60-month loans issued in 2013 (factors from 2010 to 2012)", "", backtest_rows(t60, AGES_60), "",
        f"Mean absolute error: {mean_error(t60, 'predicted') * 100:.2f} percentage points before, "
        f"{mean_error(t60, 'adjusted') * 100:.2f} after. The PD model was trained on these 2013 loans, so this tests "
        "the age factors but not the model.", "",
        "## What it would do to the ECL", "",
        f"March 2019 is the real book. The engine's final ECL is ${engine / 1e6:.1f}M. The age factor is applied to "
        "up-to-date Stage 1 and Stage 2 loans, with staging, LGD, scenarios and floors unchanged.", "",
        markdown.table(["Default lag (months)", "Factors from", "Final ECL", "Change"], impact, right=[0, 2, 3]), "",
        "This is a sensitivity, not a new provision.", "",
        "## Engine recalculated in Python", "",
        "`python/ecl/ecl_vector.py` starts from the exported loan inputs (stage, measurement PD, LGD, balance). It "
        "checks the ECL calculation, not the staging or scoring that produced those inputs.", "",
        markdown.table(["Month", "Loans", "Engine ECL", "Largest gap on one loan"],
                       [[m["month"], f"{m['loans']:,}", f"${m['ecl']:,.2f}", f"${m['max_gap']:.2f}"] for m in months],
                       right=[1, 2, 3]), "",
        "## Limitations", "",
        "- The default month is inferred from the last payment. The ECL table shows how much that choice matters.",
        "- A late partial payment on a charged-off loan moves its inferred default later.",
        "- The same factor is used for a Stage 2 loan's whole remaining life, although it was measured over 12 months.",
        "- Loans with less than 12 months left can't be backtested this way, so they take the last measured factor.",
        "- The factors come from loans issued up to 2015, and the live book is mostly newer.",
        "- Prepayments lower the actual default rate here, but the engine's exposure schedule still ignores them.", "",
    ]
    (DOCS_DIR / "model_validation.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    log.info("wrote docs/model_validation.md")


if __name__ == "__main__":
    main()
