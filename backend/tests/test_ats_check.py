"""Keyword (ATS) coverage against the point bank (analyzer/ats_check.py) and its use in the apply list."""
from datetime import datetime, timezone

from backend.accounts.settings import put_setting
from backend.analyzer import ats_check as A
from backend.models.db import Job, Persona

BANK = {
    "skills_inventory": [
        {"name": "Python", "group": "Languages", "aliases": []},
        {"name": "PostgreSQL", "group": "Data", "aliases": ["postgres"]},
        {"name": "AWS", "group": "Cloud", "aliases": ["amazon web services"]},
        {"name": "Relational databases", "group": "Data", "aliases": ["databases", "RDBMS"]},
        {"name": "Fintech", "group": "Data", "aliases": ["financial services"], "core": False},
        {"name": "Docker", "group": "Cloud", "aliases": ["containers"]},
        {"name": "Go", "group": "Languages", "aliases": ["golang"]},
    ],
    "do_not_claim": ["MySQL"],
}


def test_matched_gaps_and_coverage():
    jd = "We use Python, Postgres and PostgreSQL on AWS. Experience with Kafka and Rust. Containers via Docker."
    r = A.check(jd, BANK)
    assert r["matched"] == ["Python", "PostgreSQL", "AWS", "Docker"]       # Postgres + PostgreSQL count once
    assert r["gaps"] == ["Apache Kafka", "Rust"]
    assert r["coverage_pct"] == 64 and (r["matched_n"], r["total_n"]) == (4, 6)       # (4 + 4*0.6) / (6 + 4)
    assert r["v"] == A.bank_stamp(BANK)


def test_few_terms_shrink_toward_the_prior():
    assert A.smoothed(3, 3) == 77 and A.smoothed(22, 25) == 84 and A.smoothed(0, 0) is None
    assert A.smoothed(0, 1) == 48


def test_no_terms_is_none_and_generic_words_do_not_count():
    r = A.check("You will work with databases in the financial services space. Go above and beyond.", BANK)
    assert r["coverage_pct"] is None and r["matched"] == [] and r["gaps"] == []
    assert A.check("Python, Go and Java. Go services at scale.", BANK)["matched"] == ["Python", "Go"]


def test_do_not_claim_is_a_gap_even_when_the_taxonomy_lacks_it():
    bank = {**BANK, "do_not_claim": ["MySQL", "Widget Forge"]}
    r = A.check("Python with MySQL and Widget Forge.", bank)
    assert r["matched"] == ["Python"] and r["gaps"] == ["MySQL", "Widget Forge"]


def test_case_sensitive_forms_skip_english_words():
    r = A.check("a swift spark of unity in the vault; spring hiring; series C", BANK)
    assert r["gaps"] == []


def test_a_longer_term_is_not_covered_by_a_short_inventory_form():
    r = A.check("Build ETL in AWS Glue on AWS.", BANK)
    assert "AWS Glue" in r["gaps"] and "AWS" in r["matched"]


def test_the_hiring_company_is_not_a_gap():
    jd = "Datadog is hiring. You know Python."
    assert "Datadog" in A.check(jd, BANK)["gaps"]
    assert A.check(jd, BANK, company="Datadog")["gaps"] == []


def test_blockers_are_gaps_in_requirements():
    jd = ("About the role\nYou will build services.\n\nRequirements:\n- 3+ years of Python\n- Rust in production\n\n"
          "Nice to have:\n- Kafka\n- Terraform")
    r = A.check(jd, BANK)
    assert set(r["gaps"]) == {"Rust", "Apache Kafka", "Terraform"}
    assert r["blockers"] == ["Rust"]
    flat = "Strong Python. Kotlin is required. Familiarity with Scala is a plus."
    assert A.check(flat, BANK)["blockers"] == ["Kotlin"]


def _job(db, **kw):
    j = Job(external_id=kw.pop("external_id"), company=kw.pop("company", "Acme"), title=kw.pop("title", "SWE"),
            url="https://x.example/1", status=kw.pop("status", "new"), loc_country="US", **kw)
    db.add(j)
    db.commit()
    return j


def test_refresh_stores_and_restamps(test_db):
    test_db.add(Persona(resume_bank=BANK))
    test_db.commit()
    j = _job(test_db, external_id="r1", description="Python and Rust")
    _job(test_db, external_id="r2", description=None)
    _job(test_db, external_id="r3", description="Python", status="applied")
    assert A.refresh_jobs(test_db) == 1
    test_db.refresh(j)
    assert j.ats_coverage == 57 and j.ats_report["matched_n"] == 1 and j.ats_report["gaps"] == ["Rust"] and j.ats_report["v"] == A.bank_stamp(BANK)
    assert A.refresh_jobs(test_db) == 0                          # up to date
    p = test_db.query(Persona).first()
    p.resume_bank = {**BANK, "skills_inventory": BANK["skills_inventory"] + [{"name": "Rust", "group": "L"}]}
    test_db.commit()
    assert A.refresh_jobs(test_db) == 1
    test_db.refresh(j)
    assert j.ats_coverage == 73


def test_apply_list_blends_fit_and_coverage_and_drops_low_coverage(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "70")
    put_setting(test_db, "ats_min_coverage", "35")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, external_id="a", company="HighFitLowKw", best_cv_score=95, ats_coverage=50, posted_at=now)
    _job(test_db, external_id="b", company="Balanced", best_cv_score=85, ats_coverage=90, posted_at=now)
    _job(test_db, external_id="c", company="NoKw", best_cv_score=80, posted_at=now)
    _job(test_db, external_id="d", company="Firmware", best_cv_score=99, ats_coverage=16, posted_at=now,
         ats_report={"blockers": ["Firmware"]})
    assert [j.company for j in plan.apply_list(test_db, now=now)] == ["Balanced", "HighFitLowKw", "NoKw"]   # NoKw ranks at the 60% prior
    j = test_db.query(Job).filter(Job.external_id == "a").one()
    j.ats_report = {"blockers": ["Rust", "Kafka", "Scala", "Erlang"]}
    test_db.commit()
    line = plan.job_line(j, {}, now)
    assert "fit 95 · kw 50%" in line and "needs Rust, Kafka, Scala" in line and "Erlang" not in line
