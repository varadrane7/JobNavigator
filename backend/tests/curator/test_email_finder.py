"""email_candidates (curator/email_finder.py): names, pattern learning from stored emails, candidate ranking,
domain resolution from the account's data. No network: the MX lookup is passed in."""
import json

import pytest

from backend.curator import email_finder as ef
from backend.models.db import Company, Contact, HiringPost, Job


@pytest.mark.parametrize("name,parts", [
    ("Jane Doe", ("jane", "doe")),
    ("Jane Q. Public", ("jane", "public")),
    ("José Álvarez-Núñez", ("jose", "alvareznunez")),
    ("Mary-Jane O'Neil", ("maryjane", "oneil")),
    ("🚀 Priya Sharma, PhD", ("priya", "sharma")),
    ("Dr. Wei Chen PhD MBA", ("wei", "chen")),
    ("Sam Lee (He/Him) | Hiring!", ("sam", "lee")),
    ("Yo-Yo Ma", ("yoyo", "ma")),
    ("Cher", ("cher", "")),
    ("✨", ("", "")),
])
def test_name_parts(name, parts):
    assert ef.name_parts(name) == parts


@pytest.mark.parametrize("name,email,pattern", [
    ("Jane Doe", "jane.doe@acme.com", "first.last"),
    ("Jane Doe", "jdoe@acme.com", "flast"),
    ("Jane Doe", "jane@acme.com", "first"),
    ("Jane Doe", "janed@acme.com", "firstl"),
    ("Jane Doe", "jane_doe@acme.com", "first_last"),
    ("Jane Doe", "doe.jane@acme.com", "last.first"),
    ("Jane Doe", "janedoe@acme.com", "firstlast"),
    ("Jane Doe", "Jane.Doe+jobs@acme.com", "first.last"),
    ("Mary Smith-Jones", "mary.smith-jones@acme.com", "first.last"),
    ("Mary Smith-Jones", "mary.smithjones@acme.com", "first.last"),
    ("Mary Smith-Jones", "msmith@acme.com", "flast"),
    ("José Núñez, MBA", "jose.nunez@acme.com", "first.last"),
    ("Jane Doe", "hr@acme.com", None),
])
def test_match_pattern(name, email, pattern):
    assert ef.match_pattern(name, email) == pattern


def test_learn_patterns_counts_and_orders_by_examples():
    learned = ef.learn_patterns([("Jane Doe", "jdoe@acme.com"), ("Bob Stone", "bstone@acme.com"),
                                 ("Ann Lee", "ann.lee@acme.com"), ("Team", "careers@acme.com")])
    assert learned == [("flast", 2), ("first.last", 1)]


def test_rank_candidates_learned_first_then_defaults_without_repeats():
    out = ef.rank_candidates("Ravi Kumar", "acme.com", [("flast", 3)])
    assert out[0] == {"email": "rkumar@acme.com", "pattern": "flast", "basis": "learned from 3 known addresses at acme.com"}
    emails = [c["email"] for c in out]
    assert emails == ["rkumar@acme.com", "ravi.kumar@acme.com", "ravi@acme.com", "ravikumar@acme.com",
                      "ravi_kumar@acme.com", "kumar@acme.com"]
    assert all(c["basis"].startswith("common default") for c in out[1:])


def test_rank_candidates_with_a_first_name_only():
    assert [c["email"] for c in ef.rank_candidates("Cher", "acme.com")] == ["cher@acme.com"]


def test_domain_helpers():
    assert ef.clean_domain("https://www.Acme.com/careers") == "acme.com"
    assert ef.clean_domain("@acme.io") == "acme.io"
    assert ef.registrable("careers.acme.co.uk") == "acme.co.uk"
    assert ef.registrable("jobs.acme.com") == "acme.com"
    assert ef.is_foreign_host("boards.greenhouse.io") and ef.is_foreign_host("acme.wd5.myworkdayjobs.com")
    assert not ef.is_foreign_host("careers.acme.com")
    assert ef.email_domain("x@gmail.com") is None and ef.email_domain("x@acme.com") == "acme.com"


def test_find_learns_domain_and_pattern_from_stored_emails(test_db):
    test_db.add_all([
        Contact(name="Jane Doe", company="Acme, Inc.", email="jdoe@acmecorp.com"),
        Contact(name="Bob Stone", company="acme", email="bstone@acmecorp.com"),
        Contact(name="Al Free", company="Acme", email="al.free@gmail.com"),
        Contact(name="Zed Other", company="Other Co", email="zed.other@other.com"),
    ])
    test_db.add(HiringPost(post_url="https://www.linkedin.com/posts/x", text="We're hiring", author_name="Kim Park",
                           company="Acme", email="kpark@acmecorp.com"))
    test_db.commit()
    out = ef.find(test_db, "Ravi Kumar", company="ACME", mx=lambda d: ["mx1.acmecorp.com"])
    assert out["domain"] == "acmecorp.com" and out["domain_source"].startswith("3 stored")
    assert out["mx"] is True and out["mx_hosts"] == ["mx1.acmecorp.com"]
    assert out["patterns_seen"][0]["pattern"] == "flast" and out["patterns_seen"][0]["examples"] == 3
    assert out["candidates"][0]["email"] == "rkumar@acmecorp.com"
    assert any("@acmecorp.com" in t for t in out["tips"])


def test_find_falls_back_to_the_companys_own_links_and_skips_ats_hosts(test_db):
    test_db.add(Company(name="Globex", scrape_urls=["https://boards.greenhouse.io/globex", "https://careers.globex.io/jobs"]))
    test_db.add(Job(external_id="g1", company="Globex", title="SWE", url="https://jobs.lever.co/globex/1"))
    test_db.commit()
    out = ef.find(test_db, "Ann Lee", company="Globex", mx=lambda d: [])
    assert out["domain"] == "globex.io" and out["domain_source"] == "company career/job links"
    assert out["mx"] is False
    assert out["candidates"][0] == {"email": "ann.lee@globex.io", "pattern": "first.last",
                                    "basis": "common default (pattern guess)"}


def test_find_with_a_given_domain_and_a_stored_lead(test_db):
    test_db.add(Contact(name="Sam Lee", company="Initech", email="sam@initech.com",
                        linkedin_url="https://www.linkedin.com/in/samlee"))
    test_db.commit()
    out = ef.find(test_db, "Sam Lee", linkedin_url="https://www.linkedin.com/in/samlee", mx=lambda d: None)
    assert out["domain"] == "initech.com" and out["mx"] is None
    assert out["candidates"][0]["email"] == "sam@initech.com"
    assert ef.find(test_db, "Pat Q", domain="https://www.example.org", mx=lambda d: [])["domain_source"] == "given"
    nothing = ef.find(test_db, "Pat Q", company="Nobody Inc", mx=lambda d: [])
    assert nothing["domain"] is None and nothing["candidates"] == [] and nothing["tips"]


def test_the_connector_tool(test_db, monkeypatch):
    from backend.connector import tools
    monkeypatch.setattr(ef, "mx_hosts", lambda d: ["mx.acme.com"])
    monkeypatch.setattr(ef.find, "__defaults__", ("", "", "", ef.mx_hosts))
    out = json.loads(tools.call(test_db, "email_candidates", {"name": "Jane Doe", "domain": "acme.com"}, False))
    assert out["domain"] == "acme.com" and out["mx"] is True
    assert out["candidates"][0]["email"] == "jane.doe@acme.com"
    with pytest.raises(tools.ToolError):
        tools.call(test_db, "email_candidates", {"name": "🚀"}, False)
