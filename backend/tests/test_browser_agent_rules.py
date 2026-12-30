"""Offline tests for browser agent helpers, table parsing, and graph rules."""

import asyncio
import json
from pathlib import Path

import agents.browser_agent as ba

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def test_parse_login_controls_labelled():
    snapshot = (
        '- textbox "User ID" [ref=e10]\n'
        '- textbox "Password" [ref=e11]\n'
        '- radio "Student" [ref=e12]\n'
        '- button "Sign in" [ref=e13]\n'
    )
    controls = ba.parse_login_controls(snapshot)
    assert controls["username"]["ref"] == "e10"
    assert controls["password"]["ref"] == "e11"
    assert "student" in controls["roles"]
    assert controls["submit"]["ref"] == "e13"


def test_parse_login_controls_unlabelled_fallback():
    snapshot = '- textbox [ref=e1]\n- textbox [ref=e2]\n- button "Login" [ref=e3]\n'
    controls = ba.parse_login_controls(snapshot)
    assert controls["username"]["ref"] == "e1"
    assert controls["password"]["ref"] == "e2"
    assert controls["submit"]["ref"] == "e3"


def test_hydrate_login_args_replaces_tokens():
    creds = {"username": "u1", "password": "p1", "role": ""}
    out = ba.hydrate_login_args(
        "browser_type",
        {"target": "e2", "element": "Password field", "text": ba.CRED_PASSWORD_TOKEN},
        creds,
    )
    assert out["text"] == "p1"
    out_user = ba.hydrate_login_args(
        "browser_type",
        {"target": "e1", "element": "Username field", "text": ba.CRED_USERNAME_TOKEN},
        creds,
    )
    assert out_user["text"] == "u1"


def test_parse_login_action_uses_tokens_not_plain_credentials():
    snapshot = (
        "### Snapshot\n```yaml\n"
        '- textbox "Username" [ref=e1]\n'
        '- textbox "Password" [ref=e2]\n'
        '- button "Login" [ref=e3]\n```'
    )
    state = {
        "task": "login",
        "observations": [
            {
                "success": True,
                "tool_name": "browser_snapshot",
                "content": snapshot,
            }
        ],
        "login_steps_done": [],
        "task_id": None,
    }
    proposal = ba.propose_login_action(
        state, {"username": "s101", "password": "secret123", "role": ""}
    )
    assert proposal is not None
    assert proposal["arguments"]["text"] == ba.CRED_USERNAME_TOKEN
    assert "s101" not in json.dumps(proposal)
    assert "secret123" not in json.dumps(proposal)


def test_visible_table_parser_golden_attendance_snapshot():
    content = _fixture("erp_attendance_snapshot.txt")
    records = ba._records_from_visible_tables(content, "https://erp.example.edu/attendance")
    assert len(records) == 3
    assert records[0]["Student Name"] == "Asha Patel"
    assert records[0]["Attendance %"] == "92"
    assert records[2]["Roll No"] == "103"
    assert records[0]["source_url"] == "https://erp.example.edu/attendance"
    assert ba._count_visible_table_rows(content) == 3


def test_apply_snapshot_resets_stale_form_elements():
    content = (
        "### Snapshot\n```yaml\n"
        '- textbox "Email" [ref=e21]\n'
        '- button "Go" [ref=e22]\n```'
    )
    form_elements = [{"ref": "e1", "type": "input", "description": "old page field"}]
    discovered_links: list[dict[str, str]] = []
    extracted_records: list[dict] = []
    candidate_urls: list[str] = []
    state = {"task": "open dashboard and read attendance table"}
    ba._apply_snapshot_intelligence(
        state=state,
        content=content,
        current_url="https://erp.example.edu/",
        discovered_links=discovered_links,
        form_elements=form_elements,
        extracted_records=extracted_records,
        candidate_urls=candidate_urls,
        pages_visited=[],
    )
    refs = {fe["ref"] for fe in form_elements}
    assert "e1" not in refs
    assert "e21" in refs


def test_final_node_downgrades_completed_with_pending_subtasks():
    state = {
        "final_status": "completed",
        "verified": True,
        "final_answer": "done",
        "executed_steps": [],
        "subtasks": [
            {"subtask_id": "subtask_1", "step_number": 1, "description": "open page", "status": "completed", "requires_browser": True},
            {"subtask_id": "subtask_2", "step_number": 2, "description": "read table", "status": "pending", "requires_browser": True},
        ],
        "operation_count": 1,
        "max_operations": 80,
        "task_id": 999999,
    }
    out = ba.final_node(state)
    assert out["final_status"] == "partial"
    assert "Partial completion notice" in out["final_answer"]
    pending = [st for st in out["subtasks"] if st["subtask_id"] == "subtask_2"]
    assert pending and pending[0]["status"] == "failed"


def test_report_node_skips_non_excel_task():
    out = ba.report_node({"final_status": "completed", "task": "read attendance table"})
    assert out["report_requested"] is False


def test_route_after_decision():
    assert ba._route_after_decision({"next_decision": "call_tool"}) == "action_node"
    assert ba._route_after_decision({"next_decision": "approval_required"}) == "approval_node"
    assert ba._route_after_decision({"next_decision": "finish"}) == "verification_node"
    assert ba._route_after_decision({"next_decision": "cancelled"}) == "final_node"


def test_prune_observations_shortens_old_content():
    observations = [
        {"content": "a" * 2000},
        {"content": "b" * 2000},
        {"content": "c" * 2000},
        {"content": "d" * 2000},
    ]
    ba._prune_observations(observations)
    assert len(observations[0]["content"]) < 600
    assert len(observations[-1]["content"]) == 2000


def test_verification_rule_overrides_llm_verified_true(monkeypatch):
    monkeypatch.setattr(
        ba,
        "_invoke_structured_json",
        lambda *args, **kwargs: json.dumps(
            {"verified": True, "verification_reason": "looks complete", "final_answer": "Here is the list: item 1"}
        ),
    )
    state = {
        "task": "list top 5 students with highest marks",
        "required_output": "list of 5",
        "observations": [
            {
                "success": True,
                "tool_name": "browser_snapshot",
                "content": "### Visible Page Tables\nRoll | Marks\n101 | 92",
                "source_url": "https://erp.example.edu/marks",
            }
        ],
        "extracted_records": [{"Roll": "101", "Marks": "92", "source_url": "https://erp.example.edu/marks"}],
        "subtasks": [],
        "failed_subtasks": [],
        "failed_urls": [],
        "pages_visited": ["https://erp.example.edu/marks"],
        "recovery_events": [],
        "report_requested": False,
        "user_id": 1,
        "task_id": 1,
    }
    out = ba.verification_node(state)
    # 1 record found, task asks for 5 -> count shortfall must stay partial.
    assert out["verified"] is False
    assert out["final_status"] == "partial"


def test_capture_page_intel_uses_one_evaluate_call():
    class FakeSession:
        def __init__(self):
            self.calls = []

        async def call_internal_evaluate(self, js):
            self.calls.append(js)
            payload = {
                "tables": "[Table 1]\nA | B\n1 | 2",
                "menus": json.dumps([{"item": "Attendance"}]),
                "dropdowns": "none",
                "url": "https://erp.example.edu/",
                "title": "ERP",
            }
            return {
                "success": True,
                "content": "### Result\n" + json.dumps(json.dumps(payload)),
            }

    session = FakeSession()
    out = asyncio.run(ba._capture_page_intel(session))
    assert len(session.calls) == 1
    assert out["tables_text"].startswith("[Table 1]")
    assert out["menus"] == [{"item": "Attendance"}]
    assert out["url"] == "https://erp.example.edu/"
