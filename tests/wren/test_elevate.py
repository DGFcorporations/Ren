"""Tests for Wren LLM prompt elevation, diff calculation, and intent preservation."""
from unittest.mock import MagicMock, patch

from wren.llm.elevate import PromptElevator


def test_compute_diff():
    elevator = PromptElevator()
    raw = "meeting at 3pm on friday with dr smith"
    elevated = "Meeting at 3:00 PM on Friday with Dr. Smith."
    diff = elevator.compute_diff(raw, elevated)
    assert len(diff) > 0
    assert "Dr. Smith" in diff or "Smith" in diff


def test_intent_preservation_entity_check():
    elevator = PromptElevator()
    raw = "Call Bob at 555-1234 regarding invoice #9872"
    
    # Good elevation: preserves Bob, 555-1234, 9872
    good_elevated = "Please call Bob at 555-1234 regarding invoice #9872."
    assert elevator.verify_intent(raw, good_elevated) is True

    # Bad elevation: dropped the invoice number or changed Bob to Alice
    bad_elevated = "Please call Alice about the latest invoice."
    assert elevator.verify_intent(raw, bad_elevated) is False


def test_elevate_call_local_router():
    elevator = PromptElevator(base_url="http://127.0.0.1:18880/v1")
    raw_text = "hey can you send the report to sarah by tomorrow morning"
    mock_response = MagicMock(status_code=200)
    mock_response.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": "Please send the report to Sarah by tomorrow morning."
                }
            }
        ]
    }
    
    with patch("httpx.Client.post", return_value=mock_response):
        res = elevator.elevate(raw_text)
        assert res.raw_text == raw_text
        assert res.elevated_text == "Please send the report to Sarah by tomorrow morning."
        assert res.intent_preserved is True
        assert res.model == "auto"


def test_elevate_fallback_on_network_error():
    elevator = PromptElevator(base_url="http://127.0.0.1:18880/v1")
    raw_text = "schedule deployment review"
    
    # Simulate connection error
    with patch("httpx.Client.post", side_effect=Exception("Connection refused")):
        res = elevator.elevate(raw_text)
        # Should gracefully return normalized raw text, not crash!
        assert res.raw_text == raw_text
        assert "schedule deployment review" in res.elevated_text.lower()
        assert res.fallback_used is True


def _ok(content):
    response = MagicMock(status_code=200)
    response.json.return_value = {"choices": [{"message": {"content": content}}]}
    return response


def test_seat_identity_headers_reach_router(monkeypatch):
    """dgf-llm-router is fail-closed: Ren must identify itself on the primary lane."""
    monkeypatch.setenv("DGF_SEAT", "ren")
    monkeypatch.setenv("DGF_SEAT_KEY", "fixture-seat-key")
    elevator = PromptElevator(base_url="http://127.0.0.1:18880/v1")

    seen = {}

    def fake_post(self, url, json=None, headers=None):
        seen["url"] = url
        seen["headers"] = headers or {}
        return _ok("Scheduled.")

    with patch("httpx.Client.post", new=fake_post):
        elevator.elevate("schedule standup")

    assert seen["headers"]["x-dgf-seat"] == "ren"
    assert seen["headers"]["x-dgf-seat-key"] == "fixture-seat-key"


def test_seat_key_never_leaves_to_fallback_host(monkeypatch):
    """A fallback endpoint is a different service; it gets no router seat secret."""
    monkeypatch.setenv("DGF_SEAT", "ren")
    monkeypatch.setenv("DGF_SEAT_KEY", "fixture-seat-key")
    monkeypatch.setenv("WREN_LLM_API_KEY", "fixture-upstream-key")
    elevator = PromptElevator(base_url="http://127.0.0.1:18880/v1")

    calls = []

    def fake_post(self, url, json=None, headers=None):
        calls.append((url, headers or {}))
        if len(calls) == 1:
            raise Exception("router down")
        return _ok("Scheduled.")

    with patch("httpx.Client.post", new=fake_post):
        res = elevator.elevate("schedule standup")

    assert res.elevated_text == "Scheduled."
    assert len(calls) == 2
    primary_url, primary_headers = calls[0]
    assert primary_headers.get("x-dgf-seat-key") == "fixture-seat-key"
    fallback_url, fallback_headers = calls[1]
    assert fallback_url == elevator.fallback_base_url + "/chat/completions"
    assert "x-dgf-seat" not in fallback_headers
    assert "x-dgf-seat-key" not in fallback_headers
    assert fallback_headers.get("Authorization") == "Bearer fixture-upstream-key"


def test_unauthenticated_seat_sends_no_empty_headers(monkeypatch):
    """No key in the environment means no half-populated seat header pair."""
    monkeypatch.delenv("DGF_SEAT_KEY", raising=False)
    monkeypatch.setenv("DGF_SEAT", "ren")
    elevator = PromptElevator(base_url="http://127.0.0.1:18880/v1")

    seen = {}

    def fake_post(self, url, json=None, headers=None):
        seen["headers"] = headers or {}
        return _ok("Scheduled.")

    with patch("httpx.Client.post", new=fake_post):
        elevator.elevate("schedule standup")

    assert seen["headers"].get("x-dgf-seat") == "ren"
    assert "x-dgf-seat-key" not in seen["headers"]


def test_client_timeout_env_seam(monkeypatch):
    monkeypatch.delenv("WREN_LLM_TIMEOUT", raising=False)
    assert PromptElevator().timeout == 15.0
    monkeypatch.setenv("WREN_LLM_TIMEOUT", "90")
    assert PromptElevator().timeout == 90.0


def test_converse_defaults_to_fast_haiku_and_keeps_env_override(monkeypatch):
    monkeypatch.delenv("WREN_CONVERSE_MODEL", raising=False)
    elevator = PromptElevator()
    seen = {}

    def fake_chat_completion(payload):
        seen["payload"] = payload
        return "Ready."

    monkeypatch.setattr(elevator, "_chat_completion", fake_chat_completion)
    elevator.converse("Are you ready?")

    assert seen["payload"]["model"] == "claude-haiku-4-5"

    monkeypatch.setenv("WREN_CONVERSE_MODEL", "claude-sonnet-4-5")
    overridden = PromptElevator()
    assert overridden.converse_model == "claude-sonnet-4-5"


def test_converse_success_reports_converse_model(monkeypatch):
    monkeypatch.delenv("WREN_CONVERSE_MODEL", raising=False)
    elevator = PromptElevator()
    monkeypatch.setattr(elevator, "_chat_completion", lambda payload: "Ready.")

    result = elevator.converse("Are you ready?")

    assert result.model == "claude-haiku-4-5"
