# Clipper: trend-to-clips design and build plan

Dec 3, 2026 · Aditya M · Source of truth: [Claude Doc](https://claude.ai/artifact/6FNwKgUtNeVzHwRW58SoCb) (this file is an export; if the two differ, ask which one wins)

## Summary

Clipper is a free-to-run pipeline that spots topics trending in the last 1 to 3 days, gathers the text and footage around them, and turns each topic into a 5 to 10 second vertical clip (up to ~30s later) for YouTube Shorts and Instagram Reels. Every clip gets an LLM-written commentary hook, a text-to-speech voiceover, burned-in captions and a clear source credit.

The core bet: **the money comes from the twist, not the footage.** Both platforms now refuse to pay or recommend reposted, templated clips, so Clipper is designed as a *commentary studio* that uses footage as evidence, not a *repost bot*. Raw re-uploads are never the product.

Build order: a laptop CLI that makes one good clip end to end (MVP), then a daily batch with a human review queue, then scheduled runs and auto-upload, then analytics that feed back into topic picking.

## Architecture sketch

Clipper pipeline: 9 stages, 1 feedback loop. Trends in, original commentary clips out. Stage 5 (highlighted) is where a clip becomes original enough to monetize.

```mermaid
flowchart LR
  T["1 Trend radar<br/>Reddit, HN, RSS, YouTube<br/>pytrends, Wikipedia views"] --> F["2 Filter and rank<br/>velocity score, dedupe<br/>drop unsafe or off-niche"]
  F --> G["3 Gather<br/>trafilatura, yt-dlp, stock APIs<br/>license logged per asset"]
  G --> U["4 Understand<br/>faster-whisper transcript<br/>scene cuts, loudness peaks"]
  U --> W["5 Write the twist<br/>LLM hook and commentary<br/>picks segments, variety check"]
  W --> E["6 Voice and edit<br/>edge-tts or Kokoro voiceover<br/>ffmpeg 9:16, captions, credit"]
  E --> R["7 You review<br/>approve, edit text, or reject<br/>local web page"]
  R --> P["8 Publish<br/>YouTube and IG Graph APIs<br/>scheduled, about 6 a day"]
  P --> L["9 Learn<br/>views and retention<br/>reweights topics and hooks"]
  L -. "what retains feeds back into topic picking" .-> T
  style W stroke-width:3px
```

Shared state under every stage: SQLite (topics, assets, plans, clips, uploads, metrics) + `data/` folder.

Data flows top-left to bottom-right: trends are found and filtered, material is gathered with its license, then the writer turns it into an original script that voice and edit render into a 1080x1920 clip. Nothing posts until you approve it, and performance data loops back to steer which topics and hooks get picked next. Every stage reads and writes one SQLite file, so any stage can be rerun on its own.

## Monetization and the originality twist

**How the clips earn.** Shorts earn through the YouTube Partner Program (YPP), which pays creators a share of the Shorts ad pool once a channel qualifies (historically 1,000 subscribers plus 10M public Shorts views in 90 days, with a lower fan-funding tier; confirm in YouTube Studio when applying). Instagram pays little directly for Reels today; its value is reach, which turns into brand deals, affiliate links and traffic. Plan for YouTube ad share as the first revenue line and sponsorships or affiliates as the second, once a niche has an audience.

**What the platforms penalize (current rules).**

- YouTube's **inauthentic content** policy, clarified on July 16, 2026, removes monetization from channels with too much generic, repetitive or template-based content, including material easily mass-produced with AI or templates with little variation. It also bars "off-putting" content made to distress or manipulate, and AI personas of real people discussing finance, legal or health topics. Its older **reused content** rule still blocks monetizing others' clips without meaningful commentary or edits.
- Instagram's **original content** rules take reposted Reels out of recommendations (Explore, Reels feed) unless they are significantly changed. Speed changes or a credit watermark do not count; voiceover, commentary, humor, unique text and creative edits do. Since April 30, 2026 this also covers photos and carousels.
- Copyright is separate from both: Content ID claims send a clip's revenue to the rights holder, and three strikes end a channel.

**The twist Clipper builds in, every clip:**

1. **Original script.** The LLM writes a hook plus a take (why it matters, a surprising number, a question), not a summary of the source.
2. **Voiceover over the footage.** TTS narration carries the clip; original audio is ducked to background or cut, which also lowers Content ID matches.
3. **Footage as evidence, short.** Third-party footage is limited to a few seconds per clip, cut and reframed, with credit on screen. Prefer Creative Commons (YouTube CC-BY filter, Wikimedia Commons), public-domain and government sources, and free stock (Pexels, Pixabay) for B-roll.
4. **Visual identity.** A consistent but *varied* style: several caption styles, layouts and voices rotated per niche, so videos are not near-identical templates.
5. **Variety guard.** The pipeline rejects a script too similar to the last 50 (embedding similarity) and caps uploads per day.
6. **Human review.** You approve each clip before it posts, at least until the channel is monetized. This is the single best protection against the inauthentic-content label.
7. **Safe topics.** Skip tragedies, health, finance and legal news by default (sensitive plus AI-voice risk), and never use a synthetic voice that imitates a real person.
8. **Disclosure.** Tick YouTube's altered or synthetic content box when AI visuals depict realistic events; TTS narration alone does not need it.

Fair use is a defense argued after a claim, not a permission, so the plan treats it as a backstop and leans on licensed or CC footage plus heavy transformation.

Sources: [TechCrunch on YouTube's July 2026 clarification](https://techcrunch.com/2026/07/20/youtube-clarifies-policies-around-ai-slop-and-upsetting-videos/) · [YouTube channel monetization policies](https://support.google.com/youtube/answer/1311392) · [Tubefilter on Instagram's April 2026 repost penalty](https://tubefilter.com/2026/04/30/instagram-removes-algorithm-recommendations-repost-content-aggregator) · [Instagram original content guidelines](https://creators.instagram.com/original-content-guidelines/)

## Components and stack

Python 3.11+, one package (`clipper`), each stage a module with a typed input and output so stages can be rerun alone. All state lives in one SQLite file plus a `data/` folder.

| Stage | Job | Tools (free) | Output |
| --- | --- | --- | --- |
| 1. Trend radar | Pull candidate topics from the last 1 to 3 days, score by velocity (growth per hour) and cross-source agreement | Reddit public JSON (`/r/<sub>/top.json?t=day`), YouTube Data API `videos.list?chart=mostPopular` (10k units/day free), Google Trends via pytrends (unofficial, fragile), Hacker News Firebase API, RSS via feedparser, Wikipedia pageviews API | `topics` rows with score, niche, source links |
| 2. Topic filter | Drop unsafe or off-niche topics, dedupe near-identical stories | Keyword blocklist + LLM classifier (Gemini free tier or Groq; Ollama fallback), sentence-transformers for dedupe | Approved topics, top N per day |
| 3. Gatherer | Fetch article text and candidate videos with licenses | trafilatura for articles, yt-dlp for video and metadata (records license, channel, URL), Pexels and Pixabay APIs for stock B-roll, Wikimedia Commons API | `assets` rows + files in `data/raw/` |
| 4. Understanding | Transcribe and find moments | faster-whisper (small or medium, CPU int8) with word timestamps; PySceneDetect for cuts; ffmpeg `ebur128` loudness peaks | Transcripts, scene list, peak list |
| 5. Writer | Write the hook, voiceover script (about 25 words per 10s), on-screen text, title, description, hashtags, and pick source segments | LLM with a JSON schema prompt; similarity check against recent scripts | `ClipPlan` JSON |
| 6. Voice | Generate the voiceover | edge-tts (default, free, online), Kokoro or Piper (offline) | WAV + word timings |
| 7. Editor | Cut or merge segments, 9:16 reframe, duck source audio, burn captions and overlays, add credit card | ffmpeg (filter graphs) with MoviePy for overlays; face or saliency crop via OpenCV or MediaPipe; captions as ASS subtitles from word timings | 1080x1920 MP4, H.264, AAC, under 60s |
| 8. Review queue | Human approves, edits text, or rejects | Small local web page (FastAPI + HTML) or a CLI | Approved clips |
| 9. Publisher | Upload with title, tags, synthetic-content flag | YouTube Data API `videos.insert` (1,600 units per upload, so about 6 per day on the free quota); Instagram Graph API Reels publishing (needs a Business or Creator account linked to a Facebook Page and a public video URL) | Platform IDs |
| 10. Analytics | Pull views and retention, learn which niches and hooks work | YouTube Analytics API, Instagram Insights API | Feedback into stage 1 and 5 scoring |

**Two clip modes**, chosen by the writer:

- **Single source:** the best 5 to 10s window from one long video (transcript plus loudness plus scene cuts pick it), reframed with voiceover on top.
- **Montage:** 3 to 5 short shots from several sources and stock B-roll, stitched to the voiceover beats.

A third, zero-risk mode is worth having from day one: **text plus stock**, where the clip is only stock B-roll and animated text over the voiceover. It is the fallback when no safely licensed footage exists.

## Folder layout and data model

```
clipper/
  pyproject.toml          # uv or pip; ffmpeg is a system dependency
  .env.example            # GEMINI_API_KEY, GROQ_API_KEY, YT_API_KEY, PEXELS_KEY, IG tokens
  config/
    niches.yaml           # niches, subreddits, RSS feeds, keywords, blocklist
    styles.yaml           # caption styles, fonts, colors, voices (rotated)
  clipper/
    cli.py                # typer: clipper trends | gather | plan | render | review | publish | run
    db.py                 # SQLite via sqlmodel
    models.py             # Topic, Asset, ClipPlan, Clip, Upload, Metric
    trends/               # reddit.py youtube.py gtrends.py hn.py rss.py wiki.py score.py
    gather/               # articles.py video.py stock.py license.py
    analyze/              # transcribe.py scenes.py loudness.py
    write/                # llm.py (provider switch) prompts/ planner.py similarity.py
    voice/                # edge.py kokoro.py piper.py
    edit/                 # cut.py reframe.py captions.py overlay.py compose.py
    review/               # app.py (FastAPI) templates/
    publish/              # youtube.py instagram.py
    analytics/            # pull.py
  data/                   # gitignored
    raw/<topic_id>/        # downloads, articles
    work/<clip_id>/        # audio, srt/ass, intermediate cuts
    out/<date>/            # final MP4 + metadata.json
    clipper.db
  assets/fonts/ assets/music/ assets/brand/
  tests/                  # fixtures: a 30s CC video, a sample article
  .github/workflows/daily.yml
```

**Core records** (SQLite):

- `Topic`: id, title, niche, sources[], score, first_seen, status (new, approved, skipped, used)
- `Asset`: id, topic_id, kind (article, video, stock), url, license (cc-by, standard, pexels, pd), creator, local_path, duration
- `ClipPlan`: id, topic_id, mode (single, montage, text_stock), hook, script, on_screen_text[], segments[{asset_id, start, end}], title, description, hashtags, style_id
- `Clip`: id, plan_id, path, duration, review_status, reviewer_note
- `Upload`: clip_id, platform, platform_id, posted_at
- `Metric`: upload_id, day, views, avg_view_pct, likes, subs_gained

## Cost table (target: $0 per month)

| Item | Free option | Limit to watch | Paid fallback if outgrown |
| --- | --- | --- | --- |
| Trend data | Reddit JSON, HN, RSS, Wikipedia, pytrends | Reddit rate limits unauthenticated calls; pytrends breaks when Google changes its site | Reddit OAuth app (free), SerpAPI for Trends |
| YouTube Data API | 10,000 units/day | An upload costs 1,600 units, so about 6 uploads per day | Request a quota increase (free, needs review) |
| LLM | Gemini free tier, Groq free tier, Ollama locally | Requests per minute and per day; check current limits | Paid Gemini Flash or Claude Haiku, cents per day at this volume |
| Transcription | faster-whisper on CPU | About real-time on a laptop for the small model; transcribe only candidate videos | Groq Whisper API |
| TTS | edge-tts, Kokoro, Piper | edge-tts is an unofficial endpoint and can break; keep Kokoro as the offline backup | ElevenLabs starter plan |
| Stock footage and music | Pexels, Pixabay, YouTube Audio Library | Attribution rules per asset | None needed |
| Compute | Your laptop; GitHub Actions | Free Actions minutes are unlimited for public repos and capped (2,000 min/month) for private ones; yt-dlp is often blocked from cloud IPs | A small VPS ($5/month) |
| Storage | Local disk; delete raw files after 7 days | Raw video adds up fast | External drive |
| Instagram publishing | Graph API | Needs a public URL for the video during upload (temporary GitHub release asset or Cloudflare R2 free tier) | None needed |

Realistic running cost for the MVP and Phase 2 is **$0**. The first thing likely worth paying for is a better voice, since voice quality drives retention more than anything else here.

## Phased milestones for Claude Code

Each milestone is one Claude Code session or PR, ends with a runnable command, and has a test against fixtures so nothing depends on live trends.

**Phase 1: MVP, one clip from one URL (about a weekend)**

1. **M1 Scaffold.** Repo layout above, `pyproject.toml`, typer CLI, SQLite models, config loading, `.env.example`, ffmpeg check. Done when `clipper --help` runs and `pytest` passes.
2. **M2 Render engine.** Given a video file, a start and end, and a script, produce a 1080x1920 clip: center or face crop, TTS voiceover via edge-tts, source audio ducked to about 15%, word-level captions as ASS, title overlay, credit line. Done when `clipper render --video tests/fixtures/cc.mp4 --start 5 --end 13 --script "..."` outputs a valid MP4.
3. **M3 Smart segment pick.** faster-whisper transcript plus scene cuts plus loudness peaks, then the LLM picks the best window and writes hook, script and title as validated JSON. Done when `clipper make --url <youtube url>` goes from URL to finished clip.

**Phase 2: Trend to clip, batch with review (1 to 2 weeks)**

4. **M4 Trend radar.** Reddit, HN, RSS, YouTube mostPopular and Wikipedia pageviews collectors, a velocity score, niche tagging, dedupe. `clipper trends --days 2` prints a ranked table.
5. **M5 Gatherer with licenses.** Articles via trafilatura; videos via yt-dlp preferring CC-BY results; Pexels and Pixabay B-roll; license recorded on every asset, with rules that cap third-party seconds per clip.
6. **M6 Montage and text-plus-stock modes.** Multi-source stitching timed to voiceover beats; the zero-risk text-plus-stock fallback.
7. **M7 Originality guards.** Style rotation from `styles.yaml`, script similarity check, sensitive-topic filter, daily cap.
8. **M8 Review queue.** `clipper review` opens a local page: watch, edit hook or caption, approve or reject, re-render. `clipper run` does trends through render for the top N topics.

**Phase 3: Publish and schedule (1 week)**

9. **M9 YouTube upload.** OAuth flow, `videos.insert` with title, description, tags, synthetic-content flag; quota tracking.
10. **M10 Instagram Reels upload.** Graph API container flow with a temporary public URL.
11. **M11 Scheduler.** GitHub Actions cron for trends and rendering, or a laptop cron or Task Scheduler entry; approved clips post at set times.

**Phase 4: Learn and grow (ongoing)**

12. **M12 Analytics loop.** Pull views and average view percentage after 48h and 7 days, then weight niches, hook styles and voices by what retains.
13. **M13 Quality upgrades.** Better reframing (speaker tracking), background music from the YouTube Audio Library, A/B hooks, longer 20 to 30s formats if retention supports it.

**Suggested first prompt to Claude Code:** "Read this plan. Build Phase 1 (M1 to M3) in a new repo, with tests on a Creative Commons fixture video. Stop after M3 and show me a sample clip."

## Risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Channel labeled inauthentic or reused content | No ad revenue; Instagram stops recommending | Original script and voiceover on every clip, style rotation, similarity guard, human review, daily cap |
| Copyright claims or strikes | Revenue diverted; three strikes ends the channel | Prefer CC, public-domain and stock footage; cap third-party seconds; duck or drop original audio; keep a license log per asset |
| Platform terms on downloading | yt-dlp downloading breaks YouTube's terms even when the content is CC | Download only CC or licensed sources where possible; use stock and text-plus-stock modes as the default for risky topics |
| Free tools break | edge-tts, pytrends and yt-dlp rely on unofficial endpoints | Provider switch per stage (Kokoro, Groq, RSS), pin versions, a fixture-based test suite that runs offline |
| Cloud runners blocked | yt-dlp often fails from GitHub Actions IPs | Run gathering on the laptop; use Actions only for trends and rendering from already-downloaded files |
| Misinformation from fast-moving news | Strikes, lost trust | Script cites the article it drew from; review step; skip unverified breaking news under 6 hours old |
| Low retention | No reach, no YPP | Hook in the first second, analytics loop, focus on 1 or 2 niches rather than everything trending |
| API quotas | About 6 YouTube uploads per day | Quality over volume; that pace is enough to grow a channel |
