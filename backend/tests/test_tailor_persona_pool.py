"""Resume-as-base tailoring uses ONLY the base resume's bullets — Persona is NOT merged in; persona-as-base is the explicit way to tap the richer pool."""
import uuid
import pytest
from backend.models.db import Resume, Persona, Setting, Job
from backend.api import routes_resumes


@pytest.mark.asyncio
async def test_tailor_with_resume_base_does_not_include_persona(test_db, monkeypatch):
    """When tailoring against a base Resume, persona content must NOT appear in the LLM prompt."""
    base_resume = Resume(
        id=uuid.uuid4(), name="PM-base", is_base=True,
        json_data={
            "summary": "Base summary.",
            "experience": [
                {"title": "PM", "company": "BaseCo", "dates": "2022-2024",
                 "bullets": ["Base bullet"]},
            ],
            "skills": {"languages": ["Python"]},
        },
    )
    job = Job(id=uuid.uuid4(), title="Senior PM", company="Acme",
              description="Looking for a Senior PM with FinTech experience",
              external_id="ext-tailor-no-persona-merge")
    persona = Persona(id=1, resume_content={
        "summary": "Persona summary fragment.",
        "experience": [
            {"title": "Sr. PM", "company": "PersonaCo", "dates": "2020-2022",
             "bullets": ["Persona-only bullet — should NOT leak in"]},
        ],
        "skills": {"languages": ["Python", "TypeScript"], "domains": ["FinTech"]},
    })
    test_db.add_all([base_resume, job, persona])
    test_db.add(Setting(key="cv_tailor_prompt",
                        value="Resume:\n{resume_json}\n\nJD:\n{job_description}"))
    test_db.commit()

    captured = {}

    async def fake_call(prompt, system, max_tokens=3000):
        captured["prompt"] = prompt
        return {"text": '{"summary": "x", "experience": [], "skills": {}}', "usage": {}}

    monkeypatch.setattr("backend.analyzer.llm_client.call_cv_tailor_llm", fake_call)

    await routes_resumes._tailor_impl(str(base_resume.id), str(job.id), None)

    prompt = captured.get("prompt", "")
    # Base content present
    assert "Base bullet" in prompt
    assert "Base summary" in prompt
    # Persona content must NOT have leaked in
    assert "Persona-only bullet" not in prompt, "Persona experience leaked into resume-as-base prompt"
    assert "Persona summary fragment" not in prompt, "Persona summary leaked"
    assert "PersonaCo" not in prompt, "Persona company leaked"
    assert "TypeScript" not in prompt, "Persona-only skill leaked"
    assert "domains" not in prompt, "Persona-only skill category leaked"


@pytest.mark.asyncio
async def test_tailor_works_when_persona_empty(test_db, monkeypatch):
    """Tailor still works when persona has no resume_content (no merge happens)."""
    base_resume = Resume(
        id=uuid.uuid4(), name="PM-base", is_base=True,
        json_data={"summary": "Just summary",
                   "experience": [{"title": "PM", "company": "X", "dates": "2024",
                                   "bullets": ["b"]}],
                   "skills": {"a": ["b"]}},
    )
    job = Job(id=uuid.uuid4(), title="PM", company="Acme",
              description="JD text", external_id="ext-no-persona")
    test_db.add_all([base_resume, job])
    test_db.add(Setting(key="cv_tailor_prompt",
                        value="Resume:\n{resume_json}\n\nJD:\n{job_description}"))
    test_db.commit()

    async def fake_call(prompt, system, max_tokens=3000):
        return {"text": '{"summary": "x", "experience": [], "skills": {}}', "usage": {}}

    monkeypatch.setattr("backend.analyzer.llm_client.call_cv_tailor_llm", fake_call)

    await routes_resumes._tailor_impl(str(base_resume.id), str(job.id), None)
