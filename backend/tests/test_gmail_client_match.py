"""Tests gmail_client email→application matching: matching is anchored on the sender (From header/domain/subject), never on job title alone, so a shared title never matches the wrong company."""
from unittest.mock import MagicMock


def _app(company, title, status="applied"):
    app = MagicMock()
    app.status = status
    job = MagicMock()
    job.company = company
    job.title = title
    app.job = job
    return app


def _db_with(apps):
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = apps
    return db


# --- _email_matches_company (pure helper) ---

def test_helper_matches_company_in_sender_domain():
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Amazon", "Amazon.jobs <no-reply@amazon.com>", "Your application", "", "amazon.com"
    ) is True


def test_helper_rejects_other_company_sharing_a_title():
    """The bug: an Amazon email must NOT be considered a match for a Kpler application."""
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Kpler",
        "Amazon.jobs <no-reply@amazon.com>",
        "Thanks for applying to the Product Manager role",
        "Thank you for applying to the Product Manager position at Amazon.",
        "amazon.com",
    ) is False


def test_helper_matches_company_in_display_name_over_ats_domain():
    """ATS email from greenhouse-mail.io but 'Kpler' is in the From display name."""
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Kpler", "Kpler Talent <no-reply@greenhouse-mail.io>", "Update on your application",
        "", "greenhouse-mail.io"
    ) is True


def test_helper_body_fallback_full_name():
    """No company signal in sender, but the full company name is in the body → match."""
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Kpler", "no-reply@greenhouse-mail.io", "Application update",
        "We have received your application to Kpler.", "greenhouse-mail.io"
    ) is True


def test_helper_no_signal_anywhere_returns_false():
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Kpler", "no-reply@greenhouse-mail.io", "Application update",
        "Your application status has changed.", "greenhouse-mail.io"
    ) is False


def test_helper_short_token_no_substring_false_positive():
    """A short company token must not match inside an unrelated word (e.g. 'Box' vs 'inbox')."""
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company(
        "Box", "Amazon <no-reply@amazon.com>", "Check your inbox for next steps", "", "amazon.com"
    ) is False


# --- _match_email_to_application (keyword-path matcher) ---

def test_amazon_email_does_not_match_kpler_or_docusign_by_shared_title():
    """End to end through the matcher: an Amazon acknowledgment must not match Kpler/DocuSign applications sharing the title 'Product Manager'."""
    from backend.email_monitor.gmail_client import _match_email_to_application
    apps = [_app("Kpler", "Product Manager"), _app("DocuSign", "Product Manager")]
    matched = _match_email_to_application(
        _db_with(apps),
        from_header="Amazon.jobs <no-reply@amazon.com>",
        subject="Thanks for applying to the Product Manager role",
        body="Thank you for applying to the Product Manager position at Amazon.",
        sender_domain="amazon.com",
    )
    assert matched is None


def test_matcher_picks_the_correct_company():
    from backend.email_monitor.gmail_client import _match_email_to_application
    apps = [
        _app("Kpler", "Product Manager"),
        _app("Amazon", "Senior Product Manager - Tech, Prime Video Financial Systems"),
    ]
    matched = _match_email_to_application(
        _db_with(apps),
        from_header="Amazon.jobs <no-reply@amazon.com>",
        subject="Your Amazon application",
        body="Thank you for applying.",
        sender_domain="amazon.com",
    )
    assert matched is not None
    assert matched.job.company == "Amazon"


def test_matcher_returns_none_when_no_company_matches_sender():
    from backend.email_monitor.gmail_client import _match_email_to_application
    apps = [_app("Kpler", "Product Manager")]
    matched = _match_email_to_application(
        _db_with(apps),
        from_header="no-reply@greenhouse-mail.io",
        subject="Application update",
        body="Your application status has changed.",
        sender_domain="greenhouse-mail.io",
    )
    assert matched is None


# --- stricter matching (live audit 2026-12: body substrings and shared words matched wrong apps) ---

def _app_at(company, title, applied_at=None, status="applied"):
    app = _app(company, title, status)
    app.applied_at = applied_at
    return app


def test_shared_generic_word_is_not_a_company_match():
    """"Software Guidance & Assistance" must not match every "Software Engineer" subject."""
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company("Software Guidance & Assistance, Inc. (SGA, Inc.)",
                                  "Garmin @ icims <garmin+autoreply@talent.icims.com>",
                                  "Software Engineer - Machine Learning at Garmin", "", "talent.icims.com") is False
    assert _email_matches_company("Oak Recruiting", "Quora Recruiting <no-reply@ashbyhq.com>",
                                  "Thank you for applying", "", "ashbyhq.com") is False
    assert _email_matches_company("Tiny Health", "no-reply@us.greenhouse-mail.io",
                                  "Update on your Charlie Health Application", "", "us.greenhouse-mail.io") is False


def test_body_fallback_is_case_sensitive_and_whole_word():
    """"CEI" is not in "received" and "eNGINE" is not in "Software Engineer"."""
    from backend.email_monitor.gmail_client import _email_matches_company
    body = "We received your application for Software Engineer and are reviewing it currently."
    for company in ("CEI", "eNGINE", "Current"):
        assert _email_matches_company(company, "no-reply@ashbyhq.com", "Update", body, "ashbyhq.com") is False


def test_a_longer_name_is_a_different_company():
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company("Flow", "no-reply@flowtraders.jobs", "Your application at Flow Traders",
                                  "Thank you for applying to Flow Traders.", "flowtraders.jobs") is False
    assert _email_matches_company("Zip", "Zip Hiring Team <no-reply@ashbyhq.com>",
                                  "Regarding Your Application at Zip", "", "ashbyhq.com") is True


def test_workday_mailbox_and_trailing_industry_word():
    from backend.email_monitor.gmail_client import _email_matches_company
    assert _email_matches_company("CrowdStrike", "crowdstrike@myworkday.com", "Update", "", "myworkday.com") is True
    assert _email_matches_company("Capital One", "CapitalOneHRWorkday <capitalone@myworkday.com>",
                                  "Thank you for your interest", "", "myworkday.com") is True
    assert _email_matches_company("Virtu Financial", "Virtu Recruiting <no-reply@virtu.com>",
                                  "Update on your Application", "", "virtu.com") is True
    assert _email_matches_company("Intelligems", "intel@myworkday.com", "Thank you for your interest in Intel",
                                  "", "myworkday.com") is False


def test_same_company_spelled_two_ways_picks_title_then_latest():
    from datetime import datetime, timezone
    from backend.email_monitor.gmail_client import _match_email_to_application
    old = _app_at("Amazon.com", "SDE I", datetime(2026, 10, 1, tzinfo=timezone.utc))
    new = _app_at("Amazon", "SDE II", datetime(2026, 11, 1, tzinfo=timezone.utc))
    aws = _app_at("Amazon Web Services (AWS)", "Cloud Engineer", datetime(2026, 11, 5, tzinfo=timezone.utc))
    db = _db_with([old, new, aws])
    got = _match_email_to_application(db, "noreply@mail.amazon.jobs", "Amazon application: Status update",
                                      "Thank you for your interest.", "mail.amazon.jobs")
    assert got is new
    got = _match_email_to_application(db, "noreply@mail.amazon.jobs", "Amazon application: Status update",
                                      "About your application for SDE I.", "mail.amazon.jobs")
    assert got is old


def test_two_companies_named_equally_match_neither():
    from backend.email_monitor.gmail_client import _match_email_to_application
    db = _db_with([_app("Kpler", "PM"), _app("Modal", "SWE")])
    assert _match_email_to_application(db, "no-reply@ashbyhq.com", "Update",
                                       "Kpler and Modal are both hiring.", "ashbyhq.com") is None


def test_a_city_in_the_subject_is_not_a_shortened_company_name():
    from backend.email_monitor.gmail_client import _match_email_to_application
    db = _db_with([_app("Edra", "Backend"), _app("New York Technology Partners", "Engineer")])
    got = _match_email_to_application(db, "Edra Hiring Team <no-reply@ashbyhq.com>",
                                      "Edra Update - Software Engineer - Back End (New York)", "", "ashbyhq.com")
    assert got.job.company == "Edra"


def test_parent_company_email_reaches_a_division_application_by_title():
    from backend.email_monitor.gmail_client import _match_email_to_application
    amazon = _app_at("Amazon", "SDE II")
    aws = _app_at("Amazon Web Services (AWS)", "Software Development Engineer, Agentic AI")
    db = _db_with([amazon, aws])
    got = _match_email_to_application(db, "noreply@mail.amazon.jobs", "Amazon application: Status update",
                                      "Your application for Software Development Engineer, Agentic AI.",
                                      "mail.amazon.jobs")
    assert got is aws


def test_a_longer_one_word_name_is_not_in_the_family():
    from backend.email_monitor.gmail_client import _match_email_to_application
    clear = _app_at("CLEAR", "Backend Engineer")
    other = _app_at("Cleartech Recruiting", "Software Engineer")
    got = _match_email_to_application(_db_with([clear, other]), "no-reply@us.greenhouse-mail.io",
                                      "Thank you for your interest in CLEAR",
                                      "We reviewed you for Software Engineer.", "us.greenhouse-mail.io")
    assert got is clear

