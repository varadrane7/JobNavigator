"""Per-account feature switches the owner sets (Settings › Accounts, PATCH /api/accounts/{id}).

A member can be made, for example, scraper-only: its screens are hidden in the dashboard and the
per-account background jobs of a switched-off feature skip it. The switches live in one install
setting (`account_disabled_features`, JSON {account_id: [feature, ...]}), so only the owner can
change them; the owner account itself is never switched off. Default: everything on.
"""
import json
from typing import Optional

KEY = "account_disabled_features"

# feature -> what it covers (nav screens in frontend/src/Shell.jsx carry the same names)
FEATURES = {
    "today": "Today screen and the daily curation (top picks, outreach drafts)",
    "people": "People screen and the lead scout (networking leads, follow-ups)",
    "emails": "Emails screen (LinkedIn hiring posts)",
    "telegram": "Telegram messages: job alerts, digest, nag, interview asks",
    "gmail": "Gmail reply tracking and email classification",
}

# scheduler job label (accounts/background.for_each_account) -> the feature it belongs to
JOB_FEATURES = {
    "curate": "today",
    "network_scout": "people",
    "daily_digest": "telegram",
    "nag": "telegram",
    "interview_asks": "telegram",
    "email_check": "gmail",
}


def _all(db) -> dict:
    from backend.accounts.settings import get_install_setting
    try:
        raw = json.loads(get_install_setting(db, KEY, "") or "{}")
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def disabled(db, account_id) -> list:
    """The switched-off features of one account (always [] for None, the owner fallback)."""
    if account_id is None:
        return []
    value = _all(db).get(str(account_id)) or []
    return sorted(f for f in value if f in FEATURES) if isinstance(value, list) else []


def is_on(db, feature: str, account_id=None) -> bool:
    if account_id is None:
        from backend.accounts.context import current_account
        account_id = current_account.get()
    return feature not in disabled(db, account_id)


def job_skipped(label: str, account_id) -> bool:
    """True when the per-account job `label` must skip this account."""
    feature = JOB_FEATURES.get(label)
    if feature is None or account_id is None:
        return False
    from backend.models.db import SessionLocal
    db = SessionLocal()
    try:
        return feature in disabled(db, account_id)
    finally:
        db.close()


def set_disabled(db, account_id, features: Optional[list]) -> list:
    """Replace one account's switched-off features. No commit. Raises ValueError on an unknown name."""
    from backend.accounts.settings import put_setting
    features = list(features or [])
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise ValueError(", ".join(map(str, unknown)))
    data = _all(db)
    if features:
        data[str(account_id)] = sorted(set(features))
    else:
        data.pop(str(account_id), None)
    put_setting(db, KEY, json.dumps(data, sort_keys=True), account_id=None,
                description="Per-account switched-off features (Settings › Accounts)")
    return sorted(set(features))
