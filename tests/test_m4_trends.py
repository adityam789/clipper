from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlmodel import select
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper.cli import app
from clipper.db import get_engine, init_db, session_scope
from clipper.models import Topic
from clipper.trends import SourceError, TrendItem
from clipper.trends.hn import fetch_hn, gravity
from clipper.trends.radar import collect, run_radar, save_topics
from clipper.trends.reddit import fetch_reddit
from clipper.trends.rss import fetch_rss
from clipper.trends.score import blocked_by, normalize_per_source, rank_topics, similar, tag_niche, tokens
from clipper.trends.wiki import fetch_wikipedia
from clipper.trends.youtube import fetch_youtube
from tests.trends_helpers import NOW, TECH_FEED, client, router, rss_xml


# --- collectors ----------------------------------------------------------------------

def test_hn_filters_and_scores_by_gravity():
    items = fetch_hn(client(router()), NOW, max_age_hours=48)
    assert [i.title for i in items] == ["New quantum chip hits record qubit count", "Ask HN: what do you use for notes?"]
    assert items[0].velocity > items[1].velocity  # more points, fresher
    assert items[1].url == "https://news.ycombinator.com/item?id=2"  # self posts link to the thread
    assert gravity(100, 1) > gravity(100, 10) > 0


def test_hn_network_failure_is_a_source_error():
    def boom(request):
        raise httpx.ConnectError("offline")

    with pytest.raises(SourceError, match="hn"):
        fetch_hn(client(boom), NOW, 48)


def test_wikipedia_keeps_surges_and_drops_noise():
    items = {i.title: i for i in fetch_wikipedia(client(router()), NOW)}
    assert set(items) == {"Quantum chip", "Cartwheel Galaxy"}  # no Main_Page, Special:, flat, or tiny pages
    assert "x3.0" in items["Quantum chip"].detail and "x9.0" in items["Cartwheel Galaxy"].detail
    assert items["Cartwheel Galaxy"].url.endswith("/wiki/Cartwheel_Galaxy")


def test_rss_filters_by_age_and_tags_niche():
    items = fetch_rss(client(router()), "https://feeds.arstechnica.com/x", NOW, 48, niche="tech")
    assert [i.title for i in items] == ["Quantum chip sets qubit record", "Phone maker unveils foldable"]
    assert all(i.niche_hint == "tech" and i.published for i in items)
    assert items[0].velocity > items[1].velocity  # fresher is hotter


def test_rss_rejects_non_feeds():
    bad = router(feeds={"feeds.arstechnica.com": "<html>nope</html>"})
    with pytest.raises(SourceError, match="not a readable feed"):
        fetch_rss(client(bad), "https://feeds.arstechnica.com/x", NOW, 48)


def test_reddit_public_blocked_gives_actionable_error(monkeypatch):
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    with pytest.raises(SourceError, match="REDDIT_CLIENT_ID"):
        fetch_reddit(client(router(reddit_status=403)), "technology", NOW, 48)


def test_reddit_oauth_path_and_filters(monkeypatch):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "id")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "secret")
    handler = router()
    items = fetch_reddit(client(handler), "technology", NOW, 48, niche="tech")
    assert [i.title for i in items] == ["Quantum chip record announced"]  # no sticky, NSFW or stale post
    hosts = [r.url.host for r in handler.seen]
    assert hosts == ["www.reddit.com", "oauth.reddit.com"]
    assert handler.seen[1].headers["authorization"] == "bearer tok"
    assert "clipper" in handler.seen[1].headers["user-agent"]


def test_youtube_needs_key_and_keeps_it_out_of_the_url(monkeypatch):
    monkeypatch.delenv("YT_API_KEY", raising=False)
    with pytest.raises(SourceError, match="YT_API_KEY"):
        fetch_youtube(client(router()), NOW, 48)
    monkeypatch.setenv("YT_API_KEY", "yt-secret")
    handler = router()
    items = fetch_youtube(client(handler), NOW, 48)
    assert [i.title for i in items] == ["Quantum chip explained"]
    assert "yt-secret" not in str(handler.seen[0].url) and handler.seen[0].headers["x-goog-api-key"] == "yt-secret"


# --- scoring -------------------------------------------------------------------------

def item(source, title, velocity, hint=None):
    return TrendItem(source=source, title=title, url=f"https://x/{abs(hash((source, title)))}", velocity=velocity,
                     published=NOW - timedelta(hours=3), niche_hint=hint)


def test_similarity_merges_same_story_not_unrelated():
    a, b = tokens("New quantum chip hits record qubit count"), tokens("Quantum chip sets qubit record")
    assert similar(a, b)
    assert not similar(tokens("Quantum chip sets qubit record"), tokens("Fossil of new species found"))
    assert not similar(tokens("Apple event"), tokens("Apple pie recipe"))  # one shared word is not enough


def test_normalize_is_per_source_and_damps_tiny_sources():
    items = [item("hn", "a", 1000), item("hn", "b", 10), item("hn", "c", 5), item("hn", "d", 4), item("hn", "e", 3),
             item("rss", "f", 0.001)]
    norms = normalize_per_source(items)
    assert norms[0] == 1.0 and norms[0] > norms[1] > norms[2]
    assert norms[5] == pytest.approx(0.2)  # lone RSS item is damped, not a free 1.0


def test_cross_source_agreement_beats_a_single_loud_source(cfg):
    items = [item("hn", "Quantum chip sets qubit record", 50), item("rss", "Quantum chip hits record qubit count", 0.2),
             item("reddit", "Quantum chip record qubit milestone", 30),
             item("hn", "Unrelated loudest story ever", 9999), item("hn", "Filler one", 1), item("hn", "Filler two", 1),
             item("hn", "Filler three", 1), item("hn", "Filler four", 1)]
    topics, _ = rank_topics(items, cfg.niches, cfg.blocklist, NOW)
    assert topics[0].title.startswith("Quantum chip")
    assert topics[0].source_names == ["hn", "reddit", "rss"] and len(topics[0].urls) == 3


def test_wikipedia_alone_is_weak_but_corroborates(cfg):
    items = [item("wikipedia", "Prairie madness", 100), item("hn", "Only story", 5)]
    topics, _ = rank_topics(items, cfg.niches, cfg.blocklist, NOW)
    # one item per source is damped to 0.2; Wikipedia then counts half
    assert [(t.title, t.score) for t in topics] == [("Only story", pytest.approx(0.2)), ("Prairie madness", pytest.approx(0.1))]


def test_niche_tagging(cfg):
    assert tag_niche("anything", ["science", "tech", "science"], cfg.niches) == "science"  # feed hints win
    assert tag_niche("OpenAI ships a new GPU", [], cfg.niches) == "tech"
    assert tag_niche("Black hole imaged by telescope", [], cfg.niches) == "science"
    assert tag_niche("Local bakery wins award", [], cfg.niches) is None
    assert tag_niche("Chipmunk sighting", [], cfg.niches) is None  # whole words only: "chip" is not "chipmunk"


def test_blocklist_drops_sensitive_clusters(cfg):
    items = [item("hn", "Chip launch day", 10), item("hn", "Death toll rises after shooting", 99)]
    topics, dropped = rank_topics(items, cfg.niches, cfg.blocklist, NOW)
    assert [t.title for t in topics] == ["Chip launch day"] and dropped == 1
    assert blocked_by("New vaccine trial", cfg.blocklist) == "vaccine" and blocked_by("Chip day", cfg.blocklist) is None


# --- radar and CLI -------------------------------------------------------------------

@pytest.fixture
def engine(cfg):
    e = get_engine(cfg.paths.db)
    init_db(e)
    return e


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for k in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "YT_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def test_collect_warns_per_failed_source_and_carries_on(cfg):
    items, warnings = collect(cfg, client(router(reddit_status=403)), NOW, days=2)
    sources = {i.source for i in items}
    assert sources == {"hn", "wikipedia", "rss"}
    assert sum("reddit" in w for w in warnings) == 1  # one refusal stops the other subreddits
    assert any("YT_API_KEY" in w for w in warnings)


def test_run_radar_ranks_saves_and_does_not_duplicate(cfg, engine):
    cfg.sources.reddit = False
    kw = dict(days=2, client=client(router()), now=NOW)
    result = run_radar(cfg, engine, **kw)
    top = result.topics[0]
    assert "quantum" in top.title.lower() and {"hn", "rss", "wikipedia"} <= set(top.source_names)
    assert top.niche == "tech"
    with session_scope(engine) as s:
        first = s.exec(select(Topic)).all()
        assert len(first) == len(result.topics) and all(t.status == "new" for t in first)
    run_radar(cfg, engine, **{**kw, "client": client(router())})
    with session_scope(engine) as s:
        assert len(s.exec(select(Topic)).all()) == len(first)  # second run updated rows, no duplicates


def test_run_radar_niche_filter_and_unknown_niche(cfg, engine):
    cfg.sources.reddit = False
    science = run_radar(cfg, engine, niche="science", client=client(router()), now=NOW, save=False)
    assert science.topics and all(t.niche == "science" for t in science.topics)
    with pytest.raises(KeyError, match="unknown niche"):
        run_radar(cfg, engine, niche="cooking", client=client(router()), now=NOW)


def test_save_topics_merges_similar_titles(cfg, engine):
    cfg.sources.reddit = False
    topics = run_radar(cfg, engine, client=client(router()), now=NOW, save=False).topics
    lead = topics[0]
    save_topics(engine, [lead], NOW)
    renamed = lead.model_copy(update={"title": lead.title + " (update)", "score": lead.score + 1, "urls": ["https://new.example/x"]})
    save_topics(engine, [renamed], NOW)
    with session_scope(engine) as s:
        rows = s.exec(select(Topic)).all()
        assert len(rows) == 1 and rows[0].score == pytest.approx(lead.score + 1)
        assert "https://new.example/x" in rows[0].sources


def test_cli_trends_table(cfg, monkeypatch):
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    monkeypatch.setattr("clipper.trends.radar.make_client", lambda: client(router(reddit_status=403)))
    monkeypatch.setattr("clipper.trends.radar.datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    runner = CliRunner()
    result = runner.invoke(app, ["trends", "--days", "2", "--limit", "5"])
    config_mod.get_config.cache_clear()
    assert result.exit_code == 0, result.output
    assert "quantum chip" in result.output.lower() and "saved to the database" in result.output
    assert "reddit" in result.output  # the warning is shown
    bad = runner.invoke(app, ["trends", "--niche", "cooking"])
    assert bad.exit_code == 1 and "unknown niche" in bad.output


def test_cluster_title_is_a_headline_not_a_bare_wikipedia_name(cfg):
    items = [item("wikipedia", "Jensen Huang", 1e6), item("rss", "Jensen Huang unveils the next Nvidia GPU", 0.3)]
    topics, _ = rank_topics(items, cfg.niches, cfg.blocklist, NOW)
    assert len(topics) == 1 and topics[0].title == "Jensen Huang unveils the next Nvidia GPU"
    assert topics[0].source_names == ["rss", "wikipedia"]
