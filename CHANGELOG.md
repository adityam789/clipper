# Changelog

Milestones follow [docs/PLAN.md](docs/PLAN.md). Versions are tags on this repo.

## v0.7.0 (M7)

- **Originality guards.** Caption styles and voices rotate; scripts too similar to the last 50 clips, or opening with the same words as a recent one, go back to the writer; the sensitive-topic blocklist is categorised, matches whole words and also checks the finished script; clips are capped at 5 per rolling 24 hours. `clipper guards` shows the state. Overrides: `--allow-similar`, `--allow-sensitive`, `--ignore-cap`.
- Similarity is lexical, not embeddings. See the roadmap in `docs/PLAN.md`.

## v0.6.1

- Tightened the montage writer prompt and its length feedback so small local models produce valid plans; text-plus-stock verified live with Pixabay.

## v0.6.0 (M1 to M6)

- **M1 Scaffold:** typer CLI, SQLModel tables, YAML config, `clipper doctor`.
- **M2 Render engine:** 1080x1920 H.264/AAC clips with edge-tts voiceover, ducked source audio, word-level captions, credit line.
- **M3 Smart segment pick:** faster-whisper transcript, scene cuts, loudness peaks, LLM-written hook, script and title, validated against the originality guards. `clipper make --url`.
- **M4 Trend radar:** Hacker News, Wikipedia, RSS, Reddit and YouTube, normalised, clustered and ranked. `clipper trends`, `clipper topics`.
- **M5 Gatherer:** article text, Creative Commons YouTube search, Pexels and Pixabay stock, a license recorded on every asset, per-license caps on third-party seconds. `clipper gather`.
- **M6 Montage:** multi-shot clips with animated cards, and a text-plus-stock mode. `clipper plan`.

Not built yet: M8 (review queue) through M13. See the [roadmap](docs/PLAN.md).
