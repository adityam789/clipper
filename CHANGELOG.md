# Changelog

Milestones follow [docs/PLAN.md](docs/PLAN.md). Versions are tags on this repo.

## Unreleased

- **Publish from the review page.** An approved, not yet uploaded clip shows a Publish box: pick visibility (private by default) and the synthetic flag, preview exactly what would be sent (a dry run), then click Upload and confirm. Public uploads need an extra confirmation. It uses the same `publish_clip` checks as the CLI, and a lock stops a double click from uploading twice.
- **Change visibility after upload.** Uploaded clips show their current YouTube visibility with a control to change it. It needs the broader permission, which is opt-in: `clipper auth youtube --manage` (the default sign-in still only allows uploads). The update reads the video's settings first and sends them back unchanged except visibility; a clip that is no longer approved cannot be made more visible.
- **Uploaded tab.** Clips move from *approved* to *uploaded* once they are on YouTube. The tab shows totals, uploads in the last 24 hours against the limit, an estimate of API quota used, average length, a 14-day uploads chart, and breakdowns by clip type, caption style and footage license. Each clip has Open on YouTube, Copy link, and live views, likes and comments read from YouTube on demand (nothing stored). Tabs can be opened directly with `#uploaded`.
- Fix: `clipper uploads` crashed on a missing import (found on first real use; now tested).

## v0.9.0 (M9)

- **YouTube upload.** `clipper auth youtube` signs in once (desktop OAuth with PKCE). `clipper publish --clip N | --next` uploads one approved clip as a resumable upload, private by default, with title, tags, footage credit, a text-to-speech note, `#Shorts` and the synthetic-content flag. Unapproved clips, repeat uploads, sensitive text and more than 5 uploads per 24 hours are refused; `--dry-run` shows the exact payload. `clipper uploads` lists them, and the review page shows the link.
- Tested against mocks only; not yet run against a real channel.

## v0.8.0 (M8)

- **Review page.** `clipper review` serves a local page on 127.0.0.1: watch each clip, see its credits, license warnings and flags (missing file, sensitive words, similar to an earlier clip), edit hook, script, title, description, hashtags and cards, approve, reject or reopen. An edit is checked like a written plan and renders again, replacing the old clip.
- **Batch.** `clipper run --top N` goes from trends to rendered clips for the top topics and leaves every clip pending.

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

Not built yet: M10 (Instagram Reels) through M13. See the [roadmap](docs/PLAN.md).
