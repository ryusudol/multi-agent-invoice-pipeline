"""Settings from .env, policy thresholds, and fixed paths."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DB_PATH = ROOT / "inventory.db"
LOG_PATH = ROOT / "logs" / "pipeline.jsonl"
UPLOAD_DIR = ROOT / "runs" / "uploads"
SAMPLE_DIRS = (ROOT / "data" / "invoices", ROOT / "data" / "invoices_extra")
SUPPORTED_SUFFIXES = (".txt", ".json", ".csv", ".xml", ".pdf")

XAI_MODEL = os.getenv("XAI_MODEL") or "grok-4.7"
# Extraction copies values and needs no reasoning, so Intake runs a lighter model with reasoning off.
XAI_INTAKE_MODEL = os.getenv("XAI_INTAKE_MODEL") or "grok-4.3"
AGENT_TIMEOUT_SECONDS = 180

# Invoices over $10K get strict review.
STRICT_REVIEW_THRESHOLD_CENTS = 10_000_00
# Stated vs computed amounts may differ by at most this much (rounding).
MONEY_TOLERANCE_CENTS = 1
# A due date may come this many days before the Net terms imply (vendors count loosely) without a finding.
DUE_DATE_TOLERANCE_DAYS = 3

# Extraction retries after a schema, parse, or source-match failure.
EXTRACTION_RETRIES = 2
# VP draft + Critic review rounds for strict review before escalating to a human.
MAX_CRITIQUE_ROUNDS = 3

# A started run with no new event for this long was stopped (process killed or crashed) and is cleaned up.
# Far above the longest gap a live run has between events (one agent call is capped at AGENT_TIMEOUT_SECONDS).
STALE_RUN_MINUTES = 15


def xai_api_key() -> str | None:
    return os.getenv("XAI_API_KEY") or None
