"""Re-level a PD model on a recent vintage without changing its ranking.

A scorecard trained on old loans usually keeps ranking borrowers well long
after its PDs have drifted too low or too high. Recalibration fixes the level
and leaves the ranking alone: refit only an intercept and a slope on the
log-odds of the model's own PD,

    logit(PD_calibrated) = a + b x logit(PD_model)

a = 0 and b = 1 would mean nothing needed fixing. b must be positive: the
transformation is then increasing, so AUC, Gini and KS can't move.
"""
from __future__ import annotations

import numpy as np
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.linear_model import LogisticRegression


def logit(p) -> np.ndarray:
    # The clip only guards log(0); no model PD gets near these limits.
    p = np.clip(np.asarray(p, dtype=float), 1e-9, 1 - 1e-9)
    return np.log(p / (1 - p))


class RecalibratedPD(ClassifierMixin, BaseEstimator):
    """A fitted classifier plus the two recalibration parameters.

    Saved as one object, so monthly scoring can't use the model without its
    calibration. raw_pd() still gives the uncalibrated PD for the report.
    """

    def __init__(self, model):
        self.model = model

    def fit(self, X, y):
        """Estimate a and b on a calibration sample the model was not trained on."""
        z = logit(self.raw_pd(X)).reshape(-1, 1)
        # C = infinity switches the penalty off: plain maximum likelihood, so
        # the mean calibrated PD equals the observed default rate on this sample.
        fitted = LogisticRegression(C=np.inf).fit(z, y)
        self.intercept_, self.slope_ = float(fitted.intercept_[0]), float(fitted.coef_[0][0])
        self.classes_ = fitted.classes_
        if self.slope_ <= 0:
            raise ValueError(f"calibration slope {self.slope_:.3f} would reverse the model's ranking")
        return self

    def raw_pd(self, X) -> np.ndarray:
        return self.model.predict_proba(X)[:, 1]

    def predict_proba(self, X) -> np.ndarray:
        p = 1 / (1 + np.exp(-(self.intercept_ + self.slope_ * logit(self.raw_pd(X)))))
        return np.column_stack([1 - p, p])
