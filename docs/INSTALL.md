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

## Troubleshooting

- **`libass` missing:** captions need an ffmpeg built with libass. `brew reinstall ffmpeg`.
- **`SchemaOutOfDate`:** there are no database migrations yet. After a model change, move `data/clipper.db` aside.
- **`objc: Class AVFFrameReceiver is implemented in both ...`:** a harmless duplicate-library warning on macOS.
- **Reddit 403:** use the OAuth keys above; the public JSON endpoint blocks most IPs.
- **Ollama connection refused:** run `ollama serve`.
