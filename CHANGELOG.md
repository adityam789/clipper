# Changelog

Milestones follow [docs/PLAN.md](docs/PLAN.md). Versions are tags on this repo.

## Unreleased

- Tightened the montage writer prompt and its length feedback so small local models produce valid plans; text-plus-stock verified live with Pixabay.

## v0.6.0 (M1 to M6)

- **M1 Scaffold:** typer CLI, SQLModel tables, YAML config, `clipper doctor`.
- **M2 Render engine:** 1080x1920 H.264/AAC clips with edge-tts voiceover, ducked source audio, word-level captions, credit line.
- **M3 Smart segment pick:** faster-whisper transcript, scene cuts, loudness peaks, LLM-written hook, script and title, validated against the originality guards. `clipper make --url`.
- **M4 Trend radar:** Hacker News, Wikipedia, RSS, Reddit and YouTube, normalised, clustered and ranked. `clipper trends`, `clipper topics`.
- **M5 Gatherer:** article text, Creative Commons YouTube search, Pexels and Pixabay stock, a license recorded on every asset, per-license caps on third-party seconds. `clipper gather`.
- **M6 Montage:** multi-shot clips with animated cards, and a text-plus-stock mode. `clipper plan`.

Not built yet: M7 originality guards (style rotation, embedding similarity, real sensitive-topic filter, daily cap) through M13. See the [roadmap](docs/PLAN.md).
