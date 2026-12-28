"""M8: the review page's logic and HTTP API, and the `clipper run` batch. Offline: scripted LLM, fake TTS."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import pipeline
from clipper.batch import run_batch
from clipper.cli import app as cli_app
from clipper.db import session_scope
from clipper.models import Clip, ClipPlan, Topic, utcnow
from clipper.review import service
from clipper.review.app import create_app
from clipper.write.planner import PlanError, SensitiveTopicError
from tests.helpers import fake_synth
from tests.test_m3_write import scripted_llm
from tests.test_m6_montage import (  # noqa: F401  (fixtures)
    GOOD, add_asset, article_asset, engine, stock_video, topic,
)

EDIT = service.Edits(
    hook="Two thousand qubits now fit on a coin.",
    script="Older machines filled whole rooms. What would you build first?",
    cards=["COIN SIZED", "ROOMS TO COINS", "BUILD WHAT?"],
)


@pytest.fixture
def clip_id(cfg, engine, topic, article_asset, stock_video):
    """A text-plus-stock plan with a clip row. The file is a placeholder: only edits render for real."""
    add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    plan = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock")
    path = cfg.paths.out / "placeholder.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * 4096)
    with session_scope(engine) as s:
        clip = Clip(plan_id=plan.id, path=str(path), duration=8.0)
        s.add(clip)
        s.flush()
        return clip.id


# --- the queue ---------------------------------------------------------------------------------

def test_queue_lists_clips_by_status_with_counts(cfg, engine, clip_id):
    assert service.counts(engine) == {"pending": 1, "approved": 0, "rejected": 0, "uploaded": 0}
    rows = service.list_clips(engine, "pending")
    assert [r["id"] for r in rows] == [clip_id] and rows[0]["title"] == GOOD["title"] and rows[0]["mode"] == "text_stock"
    assert service.list_clips(engine, "approved") == [] and len(service.list_clips(engine)) == 1


def test_clip_view_shows_text_credits_and_flags(cfg, engine, clip_id, tmp_path):
    v = service.clip_view(cfg, engine, clip_id)
    assert v.hook == GOOD["shots"][0]["say"] and v.status == "pending" and v.file_exists
    assert v.cards == [s["text"] for s in GOOD["shots"]] and v.hashtags == ["#quantum", "#science"]
    assert v.credits and all(c.license == "pexels" and "Ana Lee on Pexels" in c.credit for c in v.credits)
    assert v.flags == []  # stock footage, clean topic, nothing to compare with
    with pytest.raises(service.ReviewError, match="no clip with id 99"):
        service.clip_view(cfg, engine, 99)


def test_clip_view_flags_a_missing_file_a_sensitive_script_and_a_repeat(cfg, engine, clip_id):
    with session_scope(engine) as s:
        clip = s.get(Clip, clip_id)
        plan = s.get(ClipPlan, clip.plan_id)
        plan.script = "The lawsuit changes everything. Would you trust it?"
        s.add(plan)
        twin = ClipPlan(hook=plan.hook, script=plan.script, title="twin")
        s.add(twin)
        s.flush()
        s.add(Clip(plan_id=twin.id, path="x.mp4", duration=8))
        clip.path = str(cfg.paths.root / "gone.mp4")
        s.add(clip)
    flags = " | ".join(service.clip_view(cfg, engine, clip_id).flags)
    assert "missing from disk" in flags and "sensitive legal topic ('lawsuit')" in flags and "similar to an earlier clip" in flags


def test_approve_reject_and_reopen_keep_a_note(cfg, engine, clip_id):
    service.set_status(engine, clip_id, "approved", " good one ")
    v = service.clip_view(cfg, engine, clip_id)
    assert (v.status, v.note) == ("approved", "good one")
    service.set_status(engine, clip_id, "rejected", "voice is flat")
    assert service.counts(engine)["rejected"] == 1
    service.set_status(engine, clip_id, "pending")
    assert service.clip_view(cfg, engine, clip_id).note is None
    with pytest.raises(service.ReviewError, match="status must be"):
        service.set_status(engine, clip_id, "posted")


def test_a_clip_whose_file_is_gone_cannot_be_approved(cfg, engine, clip_id):
    with session_scope(engine) as s:
        clip = s.get(Clip, clip_id)
        clip.path = "missing.mp4"
        s.add(clip)
    with pytest.raises(service.ReviewError, match="cannot be approved"):
        service.set_status(engine, clip_id, "approved")
    service.set_status(engine, clip_id, "rejected")  # rejecting needs no file


# --- editing -----------------------------------------------------------------------------------

def plan_of(engine, clip_id):
    with Session(engine) as s:
        return s.get(ClipPlan, s.get(Clip, clip_id).plan_id)


@pytest.mark.parametrize("edit, message", [
    (service.Edits(hook="Two here. Not one."), "exactly 3 sentences"),
    (service.Edits(script="Short. " + "word " * 30 + "ends here."), "words; at most"),
    (service.Edits(script="The lawsuit changes everything. Would you trust it?"), "tragedy|legal|lawsuit"),
    (service.Edits(cards=["X" * 40, "A", "B"]), "over 28 characters"),
    (service.Edits(cards=["A", "B", "C", "D"]), "only 3 cards"),
    (service.Edits(title="no"), "3 to 70"),
    (service.Edits(hook=""), "cannot be empty"),
])
def test_bad_edits_are_refused_with_the_reason(cfg, engine, clip_id, edit, message):
    with pytest.raises(service.ReviewError, match=message):
        service.validate_edits(cfg, plan_of(engine, clip_id), edit)


def test_good_edits_normalise_hashtags_and_cards(cfg, engine, clip_id):
    new = service.validate_edits(cfg, plan_of(engine, clip_id), service.Edits(
        hashtags=["quantum", "#chips!", "#"], cards=[" COIN ", "ROOM", "BUILD?"], title="  New title  "))
    assert new["hashtags"] == ["#quantum", "#chips"] and new["on_screen_text"] == ["COIN", "ROOM", "BUILD?"]
    assert new["title"] == "New title" and new["hook"] == GOOD["shots"][0]["say"]


def test_edit_and_rerender_replaces_the_clip(cfg, engine, clip_id):
    new_id = service.edit_and_rerender(cfg, engine, clip_id, EDIT, synth=fake_synth)
    assert new_id != clip_id
    plan = plan_of(engine, new_id)
    assert plan.hook == EDIT.hook and plan.on_screen_text == EDIT.cards
    old = service.clip_view(cfg, engine, clip_id)
    assert old.status == "rejected" and old.note == f"replaced by clip {new_id} after an edit"
    fresh = service.clip_view(cfg, engine, new_id)
    assert fresh.status == "pending" and fresh.file_exists and fresh.hook == EDIT.hook
    assert service.counts(engine) == {"pending": 1, "approved": 0, "rejected": 1, "uploaded": 0}


def test_a_replacement_does_not_hit_the_daily_cap(cfg, engine, clip_id):
    cfg.settings.guards.daily_cap = 1  # the one clip already uses the whole cap
    assert service.edit_and_rerender(cfg, engine, clip_id, EDIT, synth=fake_synth)


def test_a_failed_render_puts_the_old_text_back(cfg, engine, clip_id):
    def broken(*a, **k):
        raise RuntimeError("tts is down")

    with pytest.raises(RuntimeError, match="tts is down"):
        service.edit_and_rerender(cfg, engine, clip_id, EDIT, synth=broken)
    assert plan_of(engine, clip_id).hook == GOOD["shots"][0]["say"]
    assert service.clip_view(cfg, engine, clip_id).status == "pending"


# --- HTTP --------------------------------------------------------------------------------------

@pytest.fixture
def web(cfg, engine, clip_id):
    return TestClient(create_app(cfg, engine, synth=fake_synth), base_url="http://127.0.0.1:8765")


def test_page_api_and_video_are_served(web, clip_id):
    page = web.get("/")
    assert page.status_code == 200 and "Clipper review" in page.text and "innerHTML" not in page.text.replace("never innerHTML", "")
    listing = web.get("/api/clips?status=pending").json()
    assert listing["counts"]["pending"] == 1 and listing["clips"][0]["id"] == clip_id
    detail = web.get(f"/api/clips/{clip_id}").json()
    assert detail["title"] == GOOD["title"] and detail["credits"][0]["license"] == "pexels"
    video = web.get(f"/media/{clip_id}.mp4")
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4" and len(video.content) > 1000
    assert web.get("/media/999.mp4").status_code == 400 and web.get("/api/clips/999").status_code == 400


def test_status_and_edit_over_http(web, clip_id):
    assert web.post(f"/api/clips/{clip_id}/status", json={"status": "approved", "note": "ok"}).json() == {"ok": True}
    assert web.get(f"/api/clips/{clip_id}").json()["status"] == "approved"
    assert web.post(f"/api/clips/{clip_id}/status", json={"status": "posted"}).status_code == 400
    bad = web.post(f"/api/clips/{clip_id}/edit", json={"hook": "Two here. Not one."})
    assert bad.status_code == 400 and "exactly 3 sentences" in bad.json()["detail"]
    good = web.post(f"/api/clips/{clip_id}/edit", json=EDIT.model_dump(exclude_none=True))
    assert good.status_code == 200 and good.json()["clip_id"] != clip_id


def test_writes_must_be_json_from_the_same_host(web, clip_id):
    url = f"/api/clips/{clip_id}/status"
    assert web.post(url, data="status=approved", headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 415
    foreign = web.post(url, json={"status": "approved"}, headers={"origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert web.get(f"/api/clips/{clip_id}").json()["status"] == "pending"
    own = web.post(url, json={"status": "approved"}, headers={"origin": "http://127.0.0.1:8765"})
    assert own.status_code == 200


def test_render_failures_come_back_as_an_error_message(cfg, engine, clip_id):
    def broken(*a, **k):
        raise RuntimeError("tts is down")

    web = TestClient(create_app(cfg, engine, synth=broken), base_url="http://127.0.0.1:8765")
    r = web.post(f"/api/clips/{clip_id}/edit", json=EDIT.model_dump(exclude_none=True))
    assert r.status_code == 500 and "tts is down" in r.json()["detail"]


# --- clipper run -------------------------------------------------------------------------------

def make_topics(engine, n):
    with session_scope(engine) as s:
        for i in range(n):
            s.add(Topic(title=f"Topic {i + 1}", score=10 - i))


def stubs(fail: dict[int, Exception] | None = None):
    fail = fail or {}
    calls = {"gather": [], "plan": [], "render": []}

    def gather(cfg, engine, tid):
        calls["gather"].append(tid)
        return SimpleNamespace(warnings=["no key"] if tid == 1 else [])

    def plan(cfg, engine, tid, llm, **kw):
        calls["plan"].append(tid)
        if tid in fail:
            raise fail[tid]
        return SimpleNamespace(id=tid * 10, mode="text_stock")

    def render(cfg, engine, plan_id):
        calls["render"].append(plan_id)
        return SimpleNamespace(id=plan_id + 1), None

    radar = lambda *a, **k: SimpleNamespace(warnings=["reddit down"], topics=[])  # noqa: E731
    return calls, dict(radar=radar, gather=gather, plan=plan, render=render)


def statuses(engine):
    with Session(engine) as s:
        return {t.id: t.status for t in s.exec(select(Topic)).all()}


def test_batch_makes_the_top_topics_in_score_order(cfg, engine):
    make_topics(engine, 4)
    calls, fns = stubs()
    log = []
    outcomes, warnings = run_batch(cfg, engine, None, top=2, say=log.append, **fns)
    assert [(o.topic_id, o.result, o.clip_id) for o in outcomes] == [(1, "rendered", 11), (2, "rendered", 21)]
    assert calls["gather"] == [1, 2] and statuses(engine) == {1: "used", 2: "used", 3: "new", 4: "new"}
    assert "reddit down" in warnings and "topic 1: no key" in warnings and log[0].startswith("trends")


def test_batch_skips_problem_topics_and_carries_on(cfg, engine):
    make_topics(engine, 5)
    _, fns = stubs({
        1: SensitiveTopicError("matched health keyword"), 2: PlanError("no safely licensed footage for a montage clip."),
        3: RuntimeError("ffmpeg blew up"), 4: PlanError("no valid montage plan after 3 attempts"),
    })
    outcomes, _ = run_batch(cfg, engine, None, top=1, max_tries=5, **fns)
    assert [(o.topic_id, o.result) for o in outcomes] == [(1, "skipped"), (2, "skipped"), (3, "failed"), (4, "failed"), (5, "rendered")]
    assert "sensitive" in outcomes[0].detail and "ffmpeg blew up" in outcomes[2].detail
    # permanent problems retire the topic; transient ones stay new for the next run; the success is used
    assert statuses(engine) == {1: "skipped", 2: "skipped", 3: "new", 4: "new", 5: "used"}


def test_batch_stops_when_the_daily_cap_is_reached(cfg, engine):
    cfg.settings.guards.daily_cap = 1
    make_topics(engine, 3)
    calls, fns = stubs()

    def render(cfg, engine, plan_id):  # the first clip fills the cap
        with session_scope(engine) as s:
            s.add(Clip(plan_id=1, path="x.mp4", duration=8))
        return SimpleNamespace(id=1), None

    fns["render"] = render
    outcomes, warnings = run_batch(cfg, engine, None, top=3, **fns)
    assert [o.result for o in outcomes] == ["rendered"] and calls["gather"] == [1]
    assert any(w.startswith("stopped:") and "cap 1" in w for w in warnings)


def test_batch_can_work_from_saved_topics_without_fetching_trends(cfg, engine):
    make_topics(engine, 1)
    _, fns = stubs()
    fns["radar"] = lambda *a, **k: pytest.fail("trends must not be fetched")
    outcomes, _ = run_batch(cfg, engine, None, top=1, fresh_trends=False, **fns)
    assert outcomes[0].result == "rendered"


def test_cli_commands_exist_and_run_reports_a_batch(cfg, engine, monkeypatch):
    runner = CliRunner()
    assert "Open the local review page" in runner.invoke(cli_app, ["review", "--help"]).output
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    make_topics(engine, 1)
    _, fns = stubs()
    monkeypatch.setattr("clipper.batch.run_batch", lambda *a, **k: run_batch(*a, **{**k, **fns}))
    monkeypatch.setattr("clipper.write.llm.make_llm", lambda settings: None)
    try:
        result = runner.invoke(cli_app, ["run", "--top", "1"])
        assert result.exit_code == 0, result.output
        assert "rendered" in result.output and "clipper review" in result.output
    finally:
        config_mod.get_config.cache_clear()
