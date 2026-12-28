# Clipper

Trend-to-clips pipeline: finds topics trending in the last 1 to 3 days and turns each into a short vertical clip with an original commentary hook, TTS voiceover, captions and source credit, for YouTube Shorts and Instagram Reels.

Status: M1 to M9 built (render engine, smart pick, trend radar, gatherer with licenses, montage and text-plus-stock, originality guards, review page and batch run, YouTube upload). The upload code is tested against mocks only; it has not been run against your channel. Next is M10 (Instagram Reels).

[![tests](https://github.com/adityam789/clipper/actions/workflows/tests.yml/badge.svg)](https://github.com/adityam789/clipper/actions/workflows/tests.yml)

- Install guide: [docs/INSTALL.md](docs/INSTALL.md)
- Plan and roadmap (M1 to M13): [docs/PLAN.md](docs/PLAN.md) (exported from the [Claude Doc](https://claude.ai/artifact/6FNwKgUtNeVzHwRW58SoCb))
- Architecture, data model and status page: [docs/architecture.html](docs/architecture.html) (download and open in a browser; GitHub shows HTML as source)
- Changelog: [CHANGELOG.md](CHANGELOG.md)
- Instructions for Claude Code: [CLAUDE.md](CLAUDE.md)

## Use it

Needs ffmpeg (`brew install ffmpeg`) and uv (`brew install uv`). Python 3.12 is pinned in `.python-version`.

```sh
uv sync
uv run clipper doctor                                   # checks ffmpeg, libass, database
ollama pull qwen2.5:7b-instruct                         # default LLM, free and local (or set llm.provider in config/settings.yaml and keys in .env)

uv run clipper make --url "https://www.youtube.com/watch?v=nJ4d4QEDOYM"   # URL -> finished clip in data/out/<date>/
uv run clipper make --video my.mp4 --credit "Creator" --license cc-by     # same, from a file you have
uv run clipper make --url ... --plan-only               # stop after the LLM writes the plan
uv run clipper render --plan-id 7                       # render (or rerender) a saved plan
uv run clipper render --video tests/fixtures/cc.mp4 --start 5 --end 13 --script "..."   # render with your own script
uv run clipper trends --days 2                          # ranked trending topics (HN, Wikipedia, RSS; Reddit and YouTube need keys), saved as status=new
uv run clipper topics                                    # saved topics with their ids
uv run clipper gather --topic 22                         # articles, Creative Commons video, Pexels/Pixabay stock, licenses recorded
uv run clipper plan --topic 22 --render                  # multi-shot clip from the gathered assets: montage, or text-stock when only stock exists
uv run clipper run --top 3                              # trends -> gather -> write -> render for the top 3 topics, all left pending
uv run clipper review                                   # local page (127.0.0.1:8765): watch, edit text, approve or reject, upload to YouTube
uv run clipper auth youtube                             # sign in to YouTube once (needs YT_CLIENT_ID/SECRET in .env)
uv run clipper publish --clip 7 --dry-run               # show exactly what would be uploaded; only approved clips can go
uv run clipper publish --next                           # upload the oldest approved clip (private by default)
uv run clipper guards                                    # daily cap used, next style, similarity history, sensitive categories
uv run pytest                                           # offline; no network, keys or models needed
```

Every clip is saved with `review_status=pending`. Watch it before posting anywhere.
`tests/fixtures/cc.mp4` is synthetic (ffmpeg test patterns, no licence issues); regenerate it with `tests/fixtures/make_fixture.py`.

## Originality rules

Clipper is a commentary studio, not a repost bot. Every clip carries an original hook and take, a voiceover that carries the audio, a few seconds of credited third-party footage with its license recorded, and a human review before anything is posted. The eight guards are listed in [CLAUDE.md](CLAUDE.md). Built so far: rotating styles, a similarity check against the last 50 clips, a categorised sensitive-topic filter, a daily cap of 5 clips (`--allow-similar`, `--allow-sensitive` and `--ignore-cap` override them, on purpose and visibly), and a pending review status on every clip that only you can change on the review page. Please keep them intact in any contribution.

## Contributing

Run `uv run pytest` before and after changes. Tests are offline: mock the LLM, TTS and HTTP, and use the synthetic fixture video. See [CLAUDE.md](CLAUDE.md) for the conventions and the lessons learned so far.

## License

[MIT](LICENSE). Footage you gather keeps its own license; Clipper records it on every asset.
