"""Validate the PD and LGD models the way an independent validator would, and
write docs/validation_report.md.

Everything is measured on loans issued Jul-Dec 2015, which neither the model
nor its recalibration has seen:

  1. Ranking: AUC with a confidence interval, against a gradient-boosting
     challenger on the same features.
  2. Level: predicted PD against observed defaults by grade, with the Jeffreys
     test, before and after recalibration.
  3. Stability: PSI of the score and of each feature.
  4. Dollars: expected loss (PD x EAD x LGD) against the loss that happened,
     split into its three parts.

Run it after train_pd_model.py. Usage: python python/validate_model.py
"""
from __future__ import annotations

import json
from datetime import date

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score

from ecl import ecl_math, features, markdown
from ecl.config import write_doc
from ecl.db import connect, read_frame
from ecl.log import get_logger
from ecl.pd import term_to_12m
from ecl.validation import auc_interval, jeffreys_p_value, psi
from train_pd_model import DEV_SQL, MASTER_SQL, METADATA_FILE, MODEL_FILE, X_COLUMNS, split_by_issue_date, window

log = get_logger("validate_model")

LOSS_COLUMNS_SQL = "SELECT loan_id, total_rec_prncp, recoveries, collection_recovery_fee FROM loan_dev"
# Acceptance limits, set before looking at results. They are common practice, not regulation.
MAX_LEVEL_GAP = 0.005          # mean PD within 0.5 points of the observed default rate
MAX_AUC_DROP = 0.03            # training to test
MAX_CHALLENGER_GAIN = 0.02     # a more complex model must beat this to be worth it
MAX_PSI = 0.10
LOSS_RATIO_RANGE = (0.90, 1.10)
JEFFREYS_LEVEL = 0.05


def pct(x: float) -> str:
    return f"{x:.2%}"


def usd(x: float) -> str:
    return f"${x / 1e6:,.1f}M"


def challenger_auc(train: pd.DataFrame, test: pd.DataFrame) -> float:
    """Gradient boosting on the same features: how much ranking power does a straight-line model leave behind?"""
    def prepare(df):
        x = df[X_COLUMNS].copy()
        for col in features.CATEGORICAL_FEATURES:
            x[col] = pd.Categorical(features.to_category_strings(df[[col]])[col], categories=levels[col])
        return x

    levels = {c: sorted(features.to_category_strings(train[[c]])[c].unique()) for c in features.CATEGORICAL_FEATURES}
    model = HistGradientBoostingClassifier(categorical_features="from_dtype", max_iter=200, learning_rate=0.06,
                                           max_leaf_nodes=15, early_stopping=True, random_state=42)
    model.fit(prepare(train), train["default_flag"])
    return float(roc_auc_score(test["default_flag"], model.predict_proba(prepare(test))[:, 1]))


def lgd_by_grade(history: pd.DataFrame) -> pd.Series:
    """PKG_LGD's formula (EAD-weighted, bounded 0-1) on the training window only, so the loss test is out of time."""
    lost = history[(history["default_flag"] == 1) & (history["ead"] > 0)]
    return (lost["loss"].groupby(lost["grade"]).sum() / lost["ead"].groupby(lost["grade"]).sum())


def add_realised_loss(df: pd.DataFrame) -> pd.DataFrame:
    ead = (df["funded_amnt"] - df["total_rec_prncp"]).clip(lower=0).where(df["default_flag"] == 1, 0.0)
    net_recovery = df["recoveries"].fillna(0) - df["collection_recovery_fee"].fillna(0)
    return df.assign(ead=ead, loss=(ead - net_recovery).clip(lower=0, upper=ead).where(df["default_flag"] == 1, 0.0))


def loss_backtest(test: pd.DataFrame, pd_term: np.ndarray, lgd: pd.Series) -> pd.DataFrame:
    """Expected against realised loss at origination, by grade, with the PD, EAD and LGD parts of each."""
    t = test.assign(pd_term=pd_term, lgd=test["grade"].map(lgd))
    pd_12m = term_to_12m(t["pd_term"], t["term_months"])
    args = (t["funded_amnt"], t["int_rate"], t["term_months"], t["term_months"], pd_12m)
    # Undiscounted, because the realised dollars aren't discounted either.
    t["expected_loss"] = ecl_math.book_losses(*args, t["lgd"], discounted=False)
    t["expected_ead"] = ecl_math.book_losses(*args, np.ones(len(t)), discounted=False)
    g = t.groupby("grade")[["pd_term", "default_flag", "expected_ead", "ead", "expected_loss", "loss"]].sum()
    g.insert(0, "loans", t.groupby("grade").size())
    g.loc["Total"] = g.sum()
    return g


def main() -> None:
    meta = json.loads(METADATA_FILE.read_text(encoding="utf-8"))
    model = joblib.load(MODEL_FILE)
    with connect() as conn:
        dev = features.add_derived_features(read_frame(conn, DEV_SQL).merge(read_frame(conn, LOSS_COLUMNS_SQL)))
        live = features.add_derived_features(read_frame(conn, MASTER_SQL))
    dev["issue_d"] = pd.to_datetime(dev["issue_d"])
    train, _calib, test = split_by_issue_date(add_realised_loss(dev))
    y = test["default_flag"].to_numpy()

    raw, final = model.raw_pd(test[X_COLUMNS]), model.predict_proba(test[X_COLUMNS])[:, 1]
    train_pd, live_pd = model.predict_proba(train[X_COLUMNS])[:, 1], model.predict_proba(live[X_COLUMNS])[:, 1]

    # 1. Ranking
    auc = float(roc_auc_score(y, final))
    low, high = auc_interval(y, final)
    auc_train = meta["metrics"]["auc_train"]
    challenger = challenger_auc(train, test)
    log.info("AUC %.4f (95%% CI %.4f-%.4f), challenger %.4f", auc, low, high, challenger)

    # 2. Level
    by_grade = (pd.DataFrame({"grade": test["grade"].to_numpy(), "y": y, "raw": raw, "final": final})
                .groupby("grade").agg(loans=("y", "size"), defaults=("y", "sum"), raw=("raw", "mean"),
                                      final=("final", "mean"), observed=("y", "mean")))
    for col in ("raw", "final"):
        by_grade[f"p_{col}"] = [jeffreys_p_value(int(r.defaults), int(r.loans), getattr(r, col))
                                for r in by_grade.itertuples()]
    passed = int((by_grade["p_final"] >= JEFFREYS_LEVEL).sum())
    passed_raw = int((by_grade["p_raw"] >= JEFFREYS_LEVEL).sum())
    gap, raw_gap = final.mean() - y.mean(), raw.mean() - y.mean()

    # 3. Stability
    score_psi = {"Test loans (Jul-Dec 2015)": psi(train_pd, final), "Live book (origination data)": psi(train_pd, live_pd)}
    feature_psi = pd.DataFrame({
        "test": {c: psi(train[c], test[c]) for c in features.NUMERIC_FEATURES},
        "live": {c: psi(train[c], live[c]) for c in features.NUMERIC_FEATURES}}).sort_values("live", ascending=False)

    # 4. Dollars
    lgd = lgd_by_grade(train)
    loss = loss_backtest(test, final, lgd)
    total = loss.loc["Total"]
    ratio = total.expected_loss / total.loss
    parts = {
        "Defaults (PD)": (total.pd_term, total.default_flag, "{:,.0f}"),
        "Balance owed at default (EAD), average": (total.expected_ead / total.pd_term, total.ead / total.default_flag, "${:,.0f}"),
        "Loss given default (LGD)": (total.expected_loss / total.expected_ead, total.loss / total.ead, "{:.2%}"),
        "**Loss**": (total.expected_loss, total.loss, "${:,.0f}"),
    }
    log.info("expected loss %s, realised %s, ratio %.3f", usd(total.expected_loss), usd(total.loss), ratio)

    verdict = lambda ok: "pass" if ok else "**fail**"  # noqa: E731
    checks = [
        ["Ranking holds out of time", f"AUC {auc:.4f}, training {auc_train:.4f}", f"drop at most {MAX_AUC_DROP}",
         verdict(auc_train - auc <= MAX_AUC_DROP)],
        ["A complex model doesn't rank much better", f"gradient boosting {challenger:.4f} ({challenger - auc:+.4f})",
         f"gain at most {MAX_CHALLENGER_GAIN}", verdict(challenger - auc <= MAX_CHALLENGER_GAIN)],
        ["PD level is right overall", f"{pct(final.mean())} predicted, {pct(y.mean())} observed",
         f"within {MAX_LEVEL_GAP * 100:g} points", verdict(abs(gap) <= MAX_LEVEL_GAP)],
        ["PD isn't too low in any grade", f"{passed} of {len(by_grade)} grades pass Jeffreys ({passed_raw} before recalibration)",
         "all grades", verdict(passed == len(by_grade))],
        ["Same kind of borrowers as in training", f"score PSI {score_psi['Test loans (Jul-Dec 2015)']:.3f}",
         f"below {MAX_PSI:.2f}", verdict(score_psi["Test loans (Jul-Dec 2015)"] < MAX_PSI)],
        ["Live book looks like the training loans", f"score PSI {score_psi['Live book (origination data)']:.3f}",
         f"below {MAX_PSI:.2f}", verdict(score_psi["Live book (origination data)"] < MAX_PSI)],
        ["Expected loss matches realised loss", f"{usd(total.expected_loss)} against {usd(total.loss)}, ratio {ratio:.2f}",
         f"{LOSS_RATIO_RANGE[0]:.2f} to {LOSS_RATIO_RANGE[1]:.2f}",
         verdict(LOSS_RATIO_RANGE[0] <= ratio <= LOSS_RATIO_RANGE[1])],
    ]
    failed = [c[0] for c in checks if "fail" in c[3]]

    lines = [
        "# Model validation report",
        "",
        f"Generated by `python/validate_model.py` on {date.today():%Y-%m-%d} for model `{meta['model_version']}`. "
        "Every number below comes from that run.",
        "",
        f"All tests use the {len(test):,} loans issued {window(test)}. The model was fitted on loans issued "
        f"{window(train)} and recalibrated on the six months in between, so neither has seen them. The limits "
        "were fixed in the script beforehand and a failed test is reported as failed.",
        "",
        "## Summary",
        "",
        markdown.table(["Test", "Result", "Limit", "Verdict"], checks),
        "",
        (f"{len(checks) - len(failed)} of {len(checks)} tests pass."
         + (f" Failed: {'; '.join(failed)}. The sections below say why and what it means." if failed else "")),
        "",
        "## 1. Ranking",
        "",
        f"AUC on the test loans is {auc:.4f}, with a 95% bootstrap interval of {low:.4f} to {high:.4f}. A gradient-boosting "
        f"model on the same features reaches {challenger:.4f} ({challenger - auc:+.4f}). "
        + ("That difference is the price of a logistic regression, whose every coefficient can be read and explained."
           if challenger > auc else "The simpler model, whose every coefficient can be read and explained, gives up nothing."),
        "",
        "## 2. Level",
        "",
        "The Jeffreys test (the ECB's test for PD back-testing) gives the probability that the true default rate is no "
        f"higher than the predicted PD. Below {JEFFREYS_LEVEL:.0%}, the PD is too low for that grade.",
        "",
        markdown.table(["Grade", "Loans", "Observed", "PD before", "p-value", "PD after recalibration", "p-value", "Verdict"],
                       [[g, f"{int(r.loans):,}", pct(r.observed), pct(r.raw), f"{r.p_raw:.3f}", pct(r.final),
                         f"{r.p_final:.3f}", "ok" if r.p_final >= JEFFREYS_LEVEL else "**too low**"]
                        for g, r in zip(by_grade.index, by_grade.itertuples())], right=[1, 2, 3, 4, 5, 6]),
        "",
        f"Overall the gap goes from {raw_gap * 100:+.2f} to {gap * 100:+.2f} percentage points.",
        "",
        "## 3. Stability",
        "",
        "The population stability index compares a distribution with the training loans. Below 0.10 is stable, 0.10 to "
        "0.25 is some shift, above 0.25 is a different population.",
        "",
        markdown.table(["Score PSI against training", "PSI"], [[k, f"{v:.3f}"] for k, v in score_psi.items()], right=[1]),
        "",
        "The five features that moved most between training and the live book:",
        "",
        markdown.table(["Feature", "Test loans", "Live book"],
                       [[f"`{f}`", f"{r.test:.3f}", f"{r.live:.3f}"] for f, r in
                        zip(feature_psi.index[:5], feature_psi.head(5).itertuples())], right=[1, 2]),
        "",
        "## 4. Expected against realised loss",
        "",
        "The test that matters most for a provision: at origination, how much would this chain of PD, EAD and LGD have "
        "expected to lose on these loans, and how much was lost? Expected loss is the lifetime formula of "
        "[methodology.md](methodology.md), without discounting because the realised dollars aren't discounted. The LGDs "
        "here are calibrated on the training window only.",
        "",
        markdown.table(["Grade", "Loans", "Expected loss", "Realised loss", "Expected ÷ realised"],
                       [[g, f"{int(r.loans):,}", usd(r.expected_loss), usd(r.loss), f"{r.expected_loss / r.loss:.2f}"]
                        for g, r in zip(loss.index, loss.itertuples())], right=[1, 2, 3, 4]),
        "",
        "Split into its parts, for the whole sample:",
        "",
        markdown.table(["Part", "Expected", "Realised", "Expected ÷ realised"],
                       [[name, fmt.format(e), fmt.format(r), f"{e / r:.2f}"] for name, (e, r, fmt) in parts.items()],
                       right=[1, 2, 3]),
        "",
        "The EAD line is where the constant-hazard assumption shows. It spreads defaults evenly over the loan's life. "
        "If the ratio is below 1, borrowers defaulted earlier than that, while they still owed more.",
        "",
    ]
    write_doc("validation_report.md", "\n".join(lines))
    for c in checks:
        log.info("%-42s %-8s %s", c[0], c[3].strip("*"), c[1])


if __name__ == "__main__":
    main()
