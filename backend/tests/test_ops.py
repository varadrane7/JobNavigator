"""The op catalogue and the batch rules (backend/connector/ops.py), without a server."""
import asyncio
import json
import types

import pytest

from backend.connector import ops


class _Send:
    """Stands in for the MCP server's caller: records each request and answers from a queue."""
    origin = "https://jobs.example.com"

    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []

    async def __call__(self, method, path, *, params=None, body=None):
        self.sent.append((method, path, params, body))
        status, data = self.replies.pop(0) if self.replies else (200, {})
        return types.SimpleNamespace(status_code=status, text=json.dumps(data), json=lambda: data)


def _run(send, calls, write=True, **kw):
    return asyncio.run(ops.run_batch(send, calls, write=write, **kw))


def test_descriptions_fit_and_shrink_the_argument_lists_first(monkeypatch):
    assert sum(map(len, ops.descriptions())) < ops.DESCRIPTION_CHARS
    monkeypatch.setattr(ops, "DESCRIPTION_CHARS", 4500)
    texts = ops.descriptions()
    assert sum(map(len, texts)) < 4500 and "add_lead(name, " in texts[1] and "…) – log a person" in texts[1]


def test_an_op_without_a_short_line_gets_the_start_of_its_description():
    op = ops.Op("brand_new", "Counts the red and the blue things of one account: more text", {}, False, None)
    assert ops.short(op) == "Counts the red and the blue things of"


def test_references_reach_into_lists_and_nested_arguments():
    send = _Send((200, {"leads": [{"id": "L0"}, {"id": "L1"}]}), (200, {"id": "T"}))
    out = _run(send, [{"op": "list_leads"},
                      {"op": "complete_task", "args": {"task_id": "t", "lead_ids": ["$0.leads.1.id"], "note": "$1.5M"}}])
    assert "error" not in out[1]
    assert send.sent[1][3] == {"task_id": "t", "lead_ids": ["L1"], "note": "$1.5M"}


@pytest.mark.parametrize("ref, says", [("$0.leads.7.id", "not in the result"), ("$1.id", "not an earlier call"),
                                       ("$9.id", "not an earlier call")])
def test_a_bad_reference_fails_its_own_call_only(ref, says):
    send = _Send((200, {"leads": []}), (200, {"ok": 1}))
    out = _run(send, [{"op": "list_leads"}, {"op": "get_lead", "args": {"lead_id": ref}}, {"op": "overview"}])
    assert says in out[1]["error"] and out[2]["result"] == {"ok": 1}
    assert len(send.sent) == 2


def test_bad_calls_become_errors_in_their_place():
    out = _run(_Send(), ["x", {"op": "nope"}, {"op": "get_job"}, {"op": "overview", "args": {"y": 1}},
                         {"op": "overview", "args": [1]}, {"op": "update_interview", "args": {"interview_id": "i"}}])
    for row, says in zip(out, ("object", "No op named", "Missing required", "Unknown argument", "must be an object",
                               "at least one field")):
        assert says in row["error"], row


def test_calls_and_args_may_arrive_as_json_text():
    send = _Send()
    out = _run(send, json.dumps([{"op": "get_lead", "args": '{"lead_id": "a"}'}]), write=False)
    assert out == [{"op": "get_lead", "result": {}}]
    assert send.sent[0][:2] == ("GET", "/api/connector/tools/get_lead")


def test_agent_goes_only_into_ops_that_take_it_and_never_over_a_given_one():
    send = _Send()
    _run(send, [{"op": "log_note", "args": {"note": "a"}}, {"op": "log_note", "args": {"note": "b", "agent": "x"}},
                {"op": "mark_job_applied", "args": {"job_id": "j"}}], agent="muse")
    assert [s[3].get("agent") for s in send.sent] == ["muse", "x", None]


def test_an_id_cannot_reach_another_endpoint():
    send = _Send()
    _run(send, [{"op": "mark_job_applied", "args": {"job_id": "../settings?x=1"}}])
    assert send.sent[0][1] == "/api/jobs/..%2Fsettings%3Fx%3D1"


def test_an_unexpected_failure_stays_in_its_call():
    class _Broken(_Send):
        async def __call__(self, *a, **k):
            raise RuntimeError("secret detail")
    out = _run(_Broken(), [{"op": "overview"}, {"op": "help"}])
    assert "backend log" in out[0]["error"] and "secret" not in out[0]["error"]
    assert any(line.startswith("overview(") for line in out[1]["result"]["read"])


def test_help_takes_several_names_and_old_ones():
    out = ops.help_for("add_lead, get_run, complete_outreach")["ops"]
    assert [(o["op"], o["tool"]) for o in out] == [("add_lead", "execute"), ("get_run", "read"),
                                                   ("complete_outreach", "execute")]
    with pytest.raises(ops.ToolError):
        ops.help_for("nope")


def test_old_names_map_and_never_fail_on_an_unknown_argument():
    assert set(ops.ALIASES) == {"complete_outreach", "list_jobs"} and not set(ops.ALIASES) & set(ops.OPS)
    send = _Send((200, {"done": True}), (200, {"total": 3, "jobs": [1, 2, 3]}))
    out = _run(send, [{"op": "complete_outreach", "args": {"task_id": "t", "skip": True, "old": 1}},
                      {"op": "list_jobs", "args": {"company": "Acme", "min_score": 60, "sort_by": "score",
                                                   "limit": 2, "offset": 2, "saved": True}}])
    assert send.sent[0][1] == "/api/connector/tools/complete_task" and send.sent[0][3] == {"task_id": "t", "skip": True}
    assert out[0]["result"] == {"done": True, "ignored_args": ["old"]}
    assert json.loads(send.sent[1][2]["arguments"]) == {"query": "Acme", "min_fit": 60, "sort": "fit", "limit": 4}
    assert out[1]["result"] == {"total": 3, "jobs": [3], "ignored_args": ["saved"]}
