"""Paths and non-business settings (config/settings.json).

Business assumptions (thresholds, scenario weights, floors) are not here: they
live in config/ecl_parameters.xml and are read from the database after
PKG_PARAMS has loaded them, so Python and PL/SQL always use the same values.

ECL_PROFILE=demo switches to the synthetic demo (scripts/demo.sh). The model
files and generated docs then go to git-ignored folders, so a demo run can
never overwrite the committed results of the real data.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
# override=False: a variable already set in the real environment wins over .env.
load_dotenv(ROOT_DIR / ".env", override=False)

PROFILE = os.getenv("ECL_PROFILE") or "real"
if PROFILE not in ("real", "demo"):
    raise RuntimeError(f"ECL_PROFILE is '{PROFILE}': use 'real' (the default) or 'demo'")
IS_DEMO = PROFILE == "demo"

CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
RAW_FILE = RAW_DIR / ("demo_accepted_loans.csv" if IS_DEMO else "accepted_2007_to_2018Q4.csv")
PROCESSED_DIR = DATA_DIR / "processed"
INCOMING_DIR = DATA_DIR / "incoming"
REPORTS_DIR = ROOT_DIR / "reports"
MODELS_DIR = ROOT_DIR / "models" / "demo" if IS_DEMO else ROOT_DIR / "models"
DOCS_DIR = REPORTS_DIR / "demo_docs" if IS_DEMO else ROOT_DIR / "docs"

DEFAULT_SETTINGS = CONFIG_DIR / "settings.json"
# Put at the top of every doc a demo run generates.
DEMO_WARNING = ("> **Synthetic demo data.** Every loan behind these numbers was made up by "
                "`python/make_demo_data.py`. They show that the pipeline runs, nothing else.\n\n")


def load_settings(path: str | Path | None = None) -> dict:
    """Read settings.json (or the file given with --config)."""
    with open(path or DEFAULT_SETTINGS, encoding="utf-8") as f:
        return json.load(f)


def write_doc(name: str, text: str) -> Path:
    """Write a generated doc to DOCS_DIR, marked as synthetic when it comes from a demo run."""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    path = DOCS_DIR / name
    path.write_text((DEMO_WARNING if IS_DEMO else "") + text, encoding="utf-8", newline="\n")
    return path
