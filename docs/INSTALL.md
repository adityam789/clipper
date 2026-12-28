# Installation guide

Clipper runs on a laptop and costs $0. These steps are written for macOS; Linux works the same with your package manager.

## 1. System tools

| Tool | Why | Install |
| --- | --- | --- |
| Python 3.11+ (3.12 pinned) | the app | `uv` installs it for you |
| [uv](https://docs.astral.sh/uv/) | dependency manager | `brew install uv` |
| ffmpeg **with libass** | every render | `brew install ffmpeg` |
| [Ollama](https://ollama.com) | free local LLM (default) | `brew install ollama` |

## 2. Get the code

```sh
git clone https://github.com/adityam789/clipper.git
cd clipper
uv sync
```

## 3. Check the setup

```sh
uv run clipper doctor     # checks ffmpeg, libass and the database
uv run pytest             # offline; no network, keys or models needed
```

## 4. Pick an LLM

The default is local and needs no key:

```sh
ollama serve &            # if it is not already running
ollama pull qwen2.5:7b-instruct
```

To use a hosted free tier instead, set `llm.provider` to `gemini` or `groq` in `config/settings.yaml` and add the key to `.env`.

## 5. Add keys (all optional)

```sh
cp .env.example .env      # .env is gitignored; never commit it
```

| Key | Unlocks | Where to get it |
| --- | --- | --- |
| `YT_API_KEY` | YouTube trends and Creative Commons video search | Google Cloud Console, enable "YouTube Data API v3", create an API key |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | Reddit trends | reddit.com/prefs/apps, create a "script" app |
| `PEXELS_KEY` | free stock footage | pexels.com/api |
| `PIXABAY_KEY` | free stock footage | pixabay.com/api/docs |
| `GEMINI_API_KEY`, `GROQ_API_KEY` | hosted LLMs | aistudio.google.com, console.groq.com |

Without keys, the sources that need them are skipped with a warning.

## 6. First clip

```sh
uv run clipper make --url "https://www.youtube.com/watch?v=nJ4d4QEDOYM"
```

The clip lands in `data/out/<date>/` with a `.json` sidecar. Every clip is saved with `review_status=pending`; watch it before posting anywhere.

## 7. The topic workflow

```sh
uv run clipper trends --days 2        # find what is trending
uv run clipper topics                 # list saved topics with ids
uv run clipper gather --topic 22      # articles, CC video, stock, licenses recorded
uv run clipper plan --topic 22 --render
```

## 8. Review before anything is posted

```sh
uv run clipper run --top 3     # makes up to 3 clips from today's trends, all left pending
uv run clipper review          # opens http://127.0.0.1:8765
```

The page only listens on your own machine. Approve, reject or edit each clip; edited text is checked against the same rules as written scripts and rendered again.

Once a clip is approved, a **Publish to YouTube** box appears under it (after step 9 below). Choose visibility (private is the default), click **Preview upload** to see exactly what would be sent, then **Upload to YouTube now** and confirm. The clip then moves to the **uploaded** tab, which shows your upload stats and each video's views, likes and comments (read live from YouTube: through `YT_API_KEY` for public or unlisted videos, or through the `--manage` sign-in for private ones). Nothing is sent before that last click. `clipper publish` does the same from the terminal.

## 9. Upload to YouTube (optional)

One-time setup in the [Google Cloud console](https://console.cloud.google.com/):

1. Create a project and enable **YouTube Data API v3**.
2. Configure the OAuth consent screen and add your own Google account as a test user.
3. Create credentials, **OAuth client ID**, type **Desktop app**. Copy the client id and secret into `.env` as `YT_CLIENT_ID` and `YT_CLIENT_SECRET`.

Then:

```sh
uv run clipper auth youtube                 # opens your browser, saves data/youtube_token.json (mode 600)
uv run clipper publish --clip 7 --dry-run   # prints the exact title, description, tags and flags; sends nothing
uv run clipper publish --clip 7             # uploads as private
```

Only clips you approved in `clipper review` can be uploaded, each only once, at most 5 per rolling 24 hours (`publish.youtube.max_uploads_per_day`). Uploads start **private**; check them in YouTube Studio, or change the visibility on the review page (below).

**Changing visibility from the review page.** By default Clipper asks Google only for permission to upload, which cannot edit or delete anything. To use the page's *Change visibility* control, sign in once more with `uv run clipper auth youtube --manage`. That asks for the broader `youtube` permission (edit and delete your videos, playlists and comments, change channel settings), so keep `data/youtube_token.json` private. Skip it if you would rather change visibility in YouTube Studio. Making a video more visible needs the clip to still be approved; making it private always works.

Things to know before you rely on it (from YouTube's documentation as I know it; confirm against the current docs):

- A project whose consent screen is in "Testing" gets refresh tokens that expire after about 7 days, so you re-run `clipper auth youtube` weekly until you publish the app.
- Videos uploaded through the API by a project that has not passed YouTube's API audit may be locked to private. If a public upload stays private, that is why.
- An upload costs 1,600 of the 10,000 daily quota units.
- The upload code was tested against mocks. The first real run is yours: start with `--dry-run`.

## Troubleshooting

- **`libass` missing:** captions need an ffmpeg built with libass. `brew reinstall ffmpeg`.
- **`SchemaOutOfDate`:** there are no database migrations yet. After a model change, move `data/clipper.db` aside.
- **`objc: Class AVFFrameReceiver is implemented in both ...`:** a harmless duplicate-library warning on macOS.
- **Reddit 403:** use the OAuth keys above; the public JSON endpoint blocks most IPs.
- **Ollama connection refused:** run `ollama serve`.
