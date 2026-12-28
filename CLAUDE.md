# CLAUDE.md

Guidance for Claude Code working in this repository.

## What this is

Clipper is a laptop-first Python CLI that turns topics trending in the last 1 to 3 days into short (5 to 10s, later up to ~30s) vertical clips for YouTube Shorts and Instagram Reels. Every clip carries an original LLM-written hook and take, a TTS voiceover, burned-in captions and an on-screen source credit. The goal is revenue (YouTube Partner Program ad share first, sponsors and affiliates second), so the product is a **commentary studio, not a repost bot**.

Phase 1 (M1 to M3) is built and tested. Run `uv run pytest` before and after changes. Phase 2 is in progress: M4 (trend radar, `clipper trends`), M5 (gatherer, `clipper gather`), M6 (`clipper plan`, montage and text-plus-stock), M7 (originality guards, `clipper guards`) and M8 (review page `clipper review`, batch `clipper run`) and M9 (YouTube upload, `clipper auth youtube`, `clipper publish`) are done; M10 onward has not been started.

## Read first

- `docs/PLAN.md`: the full design and build plan (architecture, stack, folder layout, data model, $0 cost table, milestones M1 to M13, risks). It is an export of the [Claude Doc](https://claude.ai/artifact/6FNwKgUtNeVzHwRW58SoCb), which stays the source of truth. If the user has edited the doc since, ask them to re-export it.

## Phase 1 (M1 to M3), one clip from one URL: DONE

Build in this folder (it is the repo root; the Python package lives at `./clipper/`). Work milestone by milestone, run tests after each, and stop after M3 to show the user a sample clip.

1. **M1 Scaffold.** Layout from PLAN.md "Folder layout", `pyproject.toml` (Python 3.11+, uv preferred), typer CLI, SQLModel models (`Topic`, `Asset`, `ClipPlan`, `Clip`, `Upload`, `Metric`), YAML config loading, `.env.example`, a check that `ffmpeg` is on PATH. Done when `clipper --help` runs and `pytest` passes.
2. **M2 Render engine.** Video file + start/end + script gives a 1080x1920 H.264/AAC MP4: center or face crop, edge-tts voiceover, source audio ducked to about 15%, word-level ASS captions from TTS word timings, title overlay, credit line. Done when `clipper render --video tests/fixtures/cc.mp4 --start 5 --end 13 --script "..."` outputs a valid MP4 (check with ffprobe in a test).
3. **M3 Smart segment pick.** faster-whisper transcript + PySceneDetect cuts + ffmpeg ebur128 loudness peaks, then the LLM picks the best window and writes hook, script and title as schema-validated JSON (`ClipPlan`). Done when `clipper make --url <youtube url>` goes from URL to finished clip.

Phase 2 onward (M4 to M13) is in PLAN.md. Don't start it until the user says so.

## Ground rules

- **Free stack.** Target $0/month. LLM behind a provider switch (`write/llm.py`): Gemini free tier, Groq free tier, Ollama local fallback. TTS behind a switch too: edge-tts default, Kokoro or Piper offline. Keys come from `.env` (never commit it).
- **Offline tests.** Tests run against fixtures in `tests/fixtures/`, never live trends or network APIs. Mock the LLM and TTS in unit tests. For the fixture video use a short Creative Commons clip the user provides, or generate a synthetic one with ffmpeg (`testsrc` + `sine`) so the suite never depends on a download.
- **Stages are independent.** Each stage is a module with typed input and output, reads and writes the one SQLite DB plus `data/`, and can be rerun alone.
- **ffmpeg is a system dependency.** Fail early with a clear message if it is missing (macOS: `brew install ffmpeg`).
- `data/`, `.env` and rendered media are gitignored.

## Originality guards (keep in every phase)

These are what make clips monetizable under YouTube's July 2026 inauthentic-content rules and Instagram's original-content rules. Don't drop or weaken them to make something work.

1. The LLM writes an original hook plus a take (why it matters, a number, a question), never a summary or transcript of the source.
2. TTS voiceover carries the clip; source audio is ducked or cut.
3. Third-party footage is a few seconds per clip, cut and reframed, credited on screen. Prefer CC-BY, public-domain, government and free stock (Pexels, Pixabay). Record the license on every asset.
4. Caption styles, layouts and voices rotate (`config/styles.yaml`) so clips aren't near-identical templates.
5. Reject scripts too similar to the last 50 (embedding similarity) and cap clips per day.
6. A human approves every clip before it posts. No auto-publishing without the review step.
7. Skip tragedies, health, finance and legal news by default. Never use a synthetic voice that imitates a real person.
8. Set YouTube's altered/synthetic content flag when AI visuals depict realistic events.

Also: a text-plus-stock mode (stock B-roll + animated text + voiceover) is the zero-risk fallback when no safely licensed footage exists.

## Things learned building Phase 1

- No DB migrations yet: `init_db` raises `SchemaOutOfDate` if a table lacks a column. After changing `models.py`, move `data/clipper.db` aside.
- faster-whisper is fed audio decoded by ffmpeg (`analyze/transcribe.py`), because its own PyAV call breaks on newer `av` releases. Keep it that way.
- The writer prompt (`write/prompts/plan_system.md`) tells the model the candidate ranking is only a heuristic; without that, a 7B model always picks `[1]`. Plans are also checked for copied runs, word budget and ungrounded names/numbers (`write/planner.py`).
- `objc: Class AVFFrameReceiver is implemented in both ...` on stderr is a harmless duplicate-dylib warning (cv2 and PyAV both bundle libavdevice).
- Trend sources are free and flaky: each collector raises `SourceError` and the radar warns and carries on. Reddit's public JSON returns 403 from many IPs; use the OAuth app keys (`.env.example`; verified live), do not spoof a browser User-Agent. Wikipedia counts at half weight and dedupe is token overlap, not embeddings (add sentence-transformers only if it proves too coarse).
- Gatherer (M5): articles are `kind=article, license=reference` (writer context, never republished). CC video comes from the YouTube Data API (`videoLicense=creativeCommon`, about 101 quota units per search, each hit's license re-verified via `videos.list`), then yt-dlp. Hits whose title shares no word with the topic are dropped. Stock needs `PEXELS_KEY`/`PIXABAY_KEY`. Third-party seconds are capped per license in `gather/rules.py` (`gather.seconds_by_license`): enforced when trimming candidate windows, in `render_plan`, and inside `render_clip`. A YouTube "Creative Commons" label is set by the uploader, so reuploads of someone else's footage can carry it; check the original source before relying on it.
- Montage (M6): `ClipPlan.mode` is `single | montage | text_stock`. In multi-shot plans, shot i covers sentence i of hook+script (`edit/montage.py` cuts at each sentence's first word, minus `montage.cut_lead_s`), and `on_screen_text[i]` is its card. The LLM writes beats and cards only; `write/montage.assign_shots` picks footage (licensed video first, stock after, round robin) and scales shots down together when a license allowance is short. The renderer applies the same caps again, so an edited plan cannot exceed them. `text_stock` uses stock only and drops source audio. Windows skip the first 3s and last 10s of videos over 30s and any scene that looks like a text slate (`analyze/frames.py`). A script sentence containing "U.S." splits into two beats; the writer's validator rejects it. Footage under the default YouTube license is excluded from planning unless `--include-standard`.
- Montage prompt (7B models): the writer used to put fragments in `say` and miss the word cap. `montage_system.md` now defines `say` (one full sentence) against `text` (card fragment), gives a filled example and a words-per-beat target, and the length check names per-beat counts and how many words to cut. text-stock was verified live with Pixabay (3 of 3 runs). Stock is picked by search order, not meaning: the sample used Hubble-era footage for a Roman Telescope story.
- Guards (M7, `clipper/guards.py`, `write/similarity.py`): styles rotate by least recently used plan (`pick_style`; a plan with no style counts as the first). Similarity is lexical (cosine over content words and word pairs, threshold `guards.similarity_threshold`) against the last 50 plans that have a clip not rejected, plus a no-same-opening-words check; a hit goes back to the writer as feedback like any other validation problem. It does not see paraphrases; embeddings are the upgrade. The daily cap counts non-rejected clips in a rolling 24 hours and is checked in `render_plan` (`--ignore-cap`). `blocklist` in `niches.yaml` is categorised (tragedy, health, finance, legal), matched as whole words with up to 3 trailing letters, and also run on the finished title and script. A flat list still loads. Overrides are `--allow-similar`, `--allow-sensitive`, `--ignore-cap`; do not make them defaults.
- Review and batch (M8): `review/service.py` holds the logic (queue, `clip_view` with credits and flags, `set_status`, `validate_edits`, `edit_and_rerender`), `review/app.py` is a thin FastAPI layer on 127.0.0.1, `review/page.py` is one HTML string that sets text with `textContent`/`.value` only (never innerHTML). Writes must be JSON and, if an Origin header is sent, from the same host. An edit is validated like a written plan (one sentence per shot in multi-shot clips, word budget, card length, sensitive words with no override), updates the plan in place, renders again with `ignore_cap=True` (it replaces the old clip, which becomes `rejected` with a note), and restores the old text if the render fails. `batch.run_batch` tries up to 3x`--top` topics by score; sensitive or footage-less topics become `skipped`, transient failures stay `new`, a clip makes the topic `used`, and the daily cap stops the batch. The review page approves, and (since M9) can upload an approved clip: `POST /api/clips/{id}/publish` defaults to a dry run, a real upload needs `dry_run: false`, public needs `confirm_public`, the page asks the person to confirm, and `publish_clip` still enforces guard 6. A lock serialises uploads. Never drive that endpoint with `dry_run: false` for the user. Visibility after upload (`GET/POST /api/clips/{id}/visibility`, `publish.set_visibility`) needs the opt-in `youtube` scope from `clipper auth youtube --manage`; the default token is `youtube.upload` only (least privilege, `youtube.can_manage` checks the saved scope). `videos.update` replaces the whole status part, so `set_privacy` reads it and sends back the editable fields. Never call the POST for the user. The review page's `uploaded` queue is derived from `Upload` rows (an uploaded clip leaves `approved`); `service.uploads_summary` is DB-only and bucketed by local day, and per-clip numbers come live from `videos.list` (API key for public/unlisted, bearer token when the manage scope is held), never stored (no `Metric` writes yet; that is M12).
- Publisher (M9, `publish/__init__.py`, `publish/youtube.py`): plain httpx, no Google client library. OAuth is the desktop flow with PKCE and a 127.0.0.1 loopback redirect (state checked); the token lives in `data/youtube_token.json` (mode 600) and refreshes itself. `publish_clip` is where guard 6 is enforced: the clip must be `approved`, its file must exist, it must not already have an `Upload` row, the daily upload limit must not be hit, and the finished text must still pass the sensitive filter. Uploads are `private` by default; `containsSyntheticMedia` comes from `publish.youtube.synthetic_media` or `--synthetic` (guard 8). The description always carries the footage credit, "Narration: text-to-speech." and #Shorts. Never log tokens or put them in error text. **Never run `clipper publish` without `--dry-run` for the user**: uploading is outward-facing and theirs to trigger. The code has only been tested against `httpx.MockTransport`.
