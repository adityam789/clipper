from __future__ import annotations

import json

import httpx
import pytest

from clipper.analyze.candidates import Candidate
from clipper.gather.license import classify_youtube_license, credit_line, license_warning
from clipper.write.llm import LLMError, make_llm, parse_json_object
from clipper.write.planner import (
    PlanDraft, PlanError, SensitiveTopicError, longest_shared_run, make_plan, ungrounded_terms, word_budget,
)

SOURCE = "the new chip packs two billion transistors into a space smaller than a grain of rice and runs cool"
CANDS = [
    Candidate(id=1, start=10.0, end=18.0, score=0.9, text=SOURCE, peak_lufs=-14.0, starts_on_cut=True),
    Candidate(id=2, start=30.0, end=38.0, score=0.5, text="another moment entirely about fans", peak_lufs=-20.0),
]
GOOD = {
    "candidate": 1,
    "hook": "Your next laptop might fit in a pinch of salt.",
    "script": "Two billion transistors. Still stays cool.",
    "on_screen_text": ["2 BILLION"],
    "title": "A chip smaller than rice",
    "description": "Commentary on a chip demo.",
    "hashtags": ["tech", "#chips"],
    "sensitive": False,
    "sensitive_reason": "",
}


def scripted_llm(*replies):
    """An LLM that returns each reply in turn and records what it was asked."""
    seen = []
    queue = list(replies)

    def call(system, user):
        seen.append((system, user))
        r = queue.pop(0)
        return r if isinstance(r, str) else json.dumps(r)

    call.seen = seen
    return call


def plan(llm, cfg, **kw):
    return make_plan(title="Chip demo", creator="Some Lab", description="", candidates=CANDS,
                     transcript_text=SOURCE, llm=llm, cfg=cfg, asset_id=7, topic_id=3, **kw)


# --- planner ---------------------------------------------------------------------

def test_valid_plan_becomes_clipplan(cfg):
    p = plan(scripted_llm(GOOD), cfg)
    assert p.segments == [{"asset_id": 7, "start": 10.0, "end": 18.0}]
    assert p.hashtags == ["#tech", "#chips"] and p.topic_id == 3 and p.mode == "single"
    assert p.voiceover.startswith("Your next laptop")


def test_system_prompt_states_the_word_budget_and_guards(cfg):
    llm = scripted_llm(GOOD)
    plan(llm, cfg)
    system, user = llm.seen[0]
    lo, hi = word_budget(8.0, cfg)
    assert "ORIGINAL" in system and "sensitive" in system
    assert f"[1] 10.0s to 18.0s (8.0s; peak loudness -14 LUFS, starts on a scene cut; hook+script must be {lo}-{hi} words)" in user
    assert "[2] 30.0s to 38.0s" in user


def test_too_long_script_is_retried_with_feedback(cfg):
    long = {**GOOD, "script": " ".join(["filler"] * 40)}
    llm = scripted_llm(long, GOOD)
    p = plan(llm, cfg)
    assert p.title == "A chip smaller than rice" and len(llm.seen) == 2
    assert "words" in llm.seen[1][1] and "rejected" in llm.seen[1][1]


def test_copying_the_source_is_rejected(cfg):
    copied = {**GOOD, "script": "packs two billion transistors into a space"}
    llm = scripted_llm(copied, GOOD)
    plan(llm, cfg)
    assert "copied from the source" in llm.seen[1][1]


def test_bad_json_and_schema_errors_are_retried(cfg):
    llm = scripted_llm("sorry, here you go: not json", {**GOOD, "title": "x" * 90}, GOOD)
    plan(llm, cfg)
    assert len(llm.seen) == 3
    assert "not JSON" in llm.seen[1][1] and "title" in llm.seen[2][1]


def test_unknown_candidate_id_is_rejected(cfg):
    llm = scripted_llm({**GOOD, "candidate": 99}, GOOD)
    plan(llm, cfg)
    assert "candidate must be one of [1, 2]" in llm.seen[1][1]


def test_gives_up_after_max_attempts(cfg):
    bad = {**GOOD, "hook": "Hi there friend", "script": "ok fine now"}
    with pytest.raises(PlanError, match="no valid plan after 3 attempts"):
        plan(scripted_llm(bad, bad, bad), cfg)


def test_sensitive_flag_blocks_unless_overridden(cfg):
    flagged = {**GOOD, "sensitive": True, "sensitive_reason": "medical advice"}
    with pytest.raises(SensitiveTopicError, match="medical advice"):
        plan(scripted_llm(flagged), cfg)
    assert plan(scripted_llm(flagged), cfg, allow_sensitive=True).title


def test_blocklist_stops_before_any_llm_call(cfg):
    llm = scripted_llm()
    risky = [CANDS[0].model_copy(update={"text": "the death toll has risen overnight"})]
    with pytest.raises(SensitiveTopicError, match="death toll"):
        make_plan(title="News", creator=None, description="", candidates=risky, transcript_text="x",
                  llm=llm, cfg=cfg, asset_id=1)
    assert llm.seen == []


def test_no_candidates(cfg):
    with pytest.raises(PlanError, match="no candidate windows"):
        make_plan(title="t", creator=None, description="", candidates=[], transcript_text="", llm=scripted_llm(), cfg=cfg, asset_id=1)


def test_helpers():
    assert longest_shared_run("a b c d e f", "x b c d e y") == 4
    assert longest_shared_run("", "abc") == 0
    d = PlanDraft.model_validate({**GOOD, "hashtags": ["#a b", "!!", "ok"], "on_screen_text": ["  hi  ", ""]})
    assert d.hashtags == ["#ab", "#ok"] and d.on_screen_text == ["hi"]


# --- llm provider switch -----------------------------------------------------------

def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_ollama_request_and_reply(cfg):
    seen = {}

    def handler(request):
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": '{"ok": true}'}})

    cfg.settings.llm.provider = "ollama"
    out = make_llm(cfg.settings.llm, client_for(handler))("SYS", "USR")
    assert out == '{"ok": true}' and seen["url"].endswith("/api/chat")
    assert seen["body"]["format"] == "json" and seen["body"]["stream"] is False
    assert [m["role"] for m in seen["body"]["messages"]] == ["system", "user"]


def test_groq_needs_key_and_sends_bearer(cfg, monkeypatch):
    cfg.settings.llm.provider = "groq"
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(LLMError, match="GROQ_API_KEY is not set"):
        make_llm(cfg.settings.llm, client_for(lambda r: httpx.Response(200)))("s", "u")
    monkeypatch.setenv("GROQ_API_KEY", "k-test")
    seen = {}

    def handler(request):
        seen["auth"], seen["body"] = request.headers["authorization"], json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    assert make_llm(cfg.settings.llm, client_for(handler))("s", "u") == "{}"
    assert seen["auth"] == "Bearer k-test" and seen["body"]["response_format"] == {"type": "json_object"}


def test_gemini_key_goes_in_header_not_url(cfg, monkeypatch):
    cfg.settings.llm.provider = "gemini"
    monkeypatch.setenv("GEMINI_API_KEY", "g-secret")
    seen = {}

    def handler(request):
        seen["url"], seen["key"], seen["body"] = str(request.url), request.headers["x-goog-api-key"], json.loads(request.content)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})

    assert make_llm(cfg.settings.llm, client_for(handler))("s", "u") == "{}"
    assert "g-secret" not in seen["url"] and seen["key"] == "g-secret"
    assert seen["body"]["generationConfig"]["responseMimeType"] == "application/json"


def test_http_errors_and_unknown_provider(cfg):
    cfg.settings.llm.provider = "ollama"
    with pytest.raises(LLMError, match="HTTP 500"):
        make_llm(cfg.settings.llm, client_for(lambda r: httpx.Response(500, text="boom")))("s", "u")

    def refuse(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError, match="ollama serve"):
        make_llm(cfg.settings.llm, client_for(refuse))("s", "u")
    cfg.settings.llm.provider = "nope"
    with pytest.raises(LLMError, match="unknown llm.provider"):
        make_llm(cfg.settings.llm)


def test_parse_json_object_variants():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Sure! {"a": {"b": 2}} hope that helps') == {"a": {"b": 2}}
    for bad in ("nothing", "[1, 2]", '{"a": '):
        with pytest.raises(ValueError):
            parse_json_object(bad)


# --- licenses -----------------------------------------------------------------------

def test_license_mapping_and_credit():
    assert classify_youtube_license({"license": "Creative Commons Attribution license (reuse allowed)"}) == "cc-by"
    assert classify_youtube_license({"license": "Standard YouTube License"}) == "standard"
    assert classify_youtube_license({}) == "standard"
    assert credit_line("cc-by", "Ada") == "Source: Ada (CC BY)"
    assert credit_line("standard", "Ada") == "Source: Ada on YouTube"
    assert license_warning("cc-by") is None and "clearance" in license_warning("standard")


def test_invented_names_and_numbers_are_sent_back(cfg):
    invented = {**GOOD, "script": "Physicists like Einstein saw this in 1915."}
    llm = scripted_llm(invented, GOOD)
    plan(llm, cfg)
    feedback = llm.seen[1][1]
    assert "do not appear in the source" in feedback and "Einstein" in feedback and "1915" in feedback


def test_ungrounded_terms():
    src = "NASA studied black holes with Hubble. It found 3 jets near Orion."
    assert ungrounded_terms("Then Hubble found 3 jets near Orion.", src) == []  # all in the source
    assert sorted(ungrounded_terms("Then Einstein found 4 jets.", src)) == ["4", "Einstein"]
    assert ungrounded_terms("Gravity wins. I think so.", src) == []  # sentence starts and "I" are ignored
    assert ungrounded_terms("It found 1,200 jets.", "it found 1200 jets") == []  # number formatting is normalised
