# Skipcastify

Automatically removes ads from podcast episodes and serves ad-free feeds you can subscribe to in any podcast app.

## How it works

```
upstream OPML
      │
      ▼
┌─────────────┐     ┌──────────────┐     ┌─────────────────┐
│  Downloader │────▶│  Transcriber │────▶│  LLM Classifier │
│  (RSS/Atom) │     │  (Whisper)   │     │  (OpenAI/Ollama)│
└─────────────┘     └──────────────┘     └─────────────────┘
                                                  │
                                                  ▼
                                         ┌─────────────────┐
                                         │  Audio Stitcher │
                                         │  (pydub)        │
                                         └─────────────────┘
                                                  │
                          ┌───────────────────────┘
                          ▼
                 ┌─────────────────┐     ┌──────────────────┐
                 │  Feed Generator │────▶│  Flask Server    │
                 │  (feedgen)      │     │  (Basic Auth)    │
                 └─────────────────┘     └──────────────────┘
                                                  │
                                                  ▼
                                           Podcast app
                                           (e.g. Overcast)
```

Each `pipeline.py` run walks five stages, and names the one it is in when it
alerts or writes the run log:

1. **download** — fetches new episodes from every feed in `upstream.opml`. After
   downtime only the last 7 days are fetched; older unseen entries are marked
   seen without downloading (`CATCH_UP_WINDOW_DAYS`)
2. **process** — transcribes with faster-whisper, sends ~10-minute transcript
   windows to an LLM to identify ad spans, then cuts and re-encodes with pydub
3. **cleanup** — enforces the storage budget (see [Storage](#storage))
4. **feeds** — regenerates an RSS feed per subscription
5. **publish** — mirrors feeds and audio to Cloudflare R2 when `PUBLISH_TO_R2=true`

Serving is continuous rather than a stage: the Flask server exposes ad-free MP3s
and the regenerated feeds behind HTTP Basic Auth.

## Setup

### Requirements

- Python 3.10+, [uv](https://github.com/astral-sh/uv)
- ffmpeg (`apt install ffmpeg`)
- Tailscale (for tailnet HTTPS access via `tailscale serve`)

```bash
git clone <repo>
cd skipcastify
uv sync
cp .env.example .env   # then edit
```

### Docker (alternative)

The image runs the same code; compose starts the web server and a pipeline
loop that runs every 15 minutes (`PIPELINE_INTERVAL_S` to change it).

```bash
git clone <repo>
cd skipcastify
cp .env.example .env   # set FEED_USERNAME/FEED_PASSWORD, OPENAI_API_KEY, ENABLE_PROCESSING=true
docker compose up -d
```

Then open http://localhost:5000/settings and add shows. Everything stateful
(episodes, feeds, `subscriptions.opml`, `policy.yaml`, the Whisper model) lives
in the `skipcastify-data` volume, so the paths in `.env` are ignored. The port
is bound to loopback; put a reverse proxy or `tailscale serve` in front to
reach it from other devices. To pick up new code: `git pull && docker compose
up -d --build`.

### Configuration

All runtime config lives in `.env` (never committed):

| Variable | Description |
|---|---|
| `DATA_DIR` | Root data directory (e.g. `data`) |
| `SUBSCRIPTIONS` | Path to upstream OPML file |
| `SERVER_BASE_URL` | HTTPS base URL for this server (e.g. its `tailscale serve` URL) |
| `FEED_USERNAME` / `FEED_PASSWORD` | HTTP Basic Auth credentials for the feed server and the `/dashboard` web UI |
| `TAILSCALE_USERS` | Optional, comma-separated entries that skip Basic auth: `login/device` (e.g. `you@github/your-iphone`, the device's MagicDNS name) for one device, or a bare `login` for all of that user's devices. Only for the app behind `tailscale serve` on the same host: it trusts the identity and `X-Forwarded-For` headers serve sets, only on loopback requests, and checks devices with `tailscale whois` |
| `EPISODE_TOKEN` | Secret token appended to episode URLs |
| `EPISODE_LIMIT` | Max episodes to download per feed per run (default: 5) |
| `ENABLE_PROCESSING` | Set `true` to enable ad removal (default: `false`) |
| `PROCESS_SLUGS` | Comma-separated feed slugs to process; empty = all feeds |
| `LLM_PROVIDER` | `openai` or `ollama` (default: `ollama`) |
| `OPENAI_API_KEY` | Required if `LLM_PROVIDER=openai` |
| `OPENAI_MODEL` | OpenAI model to use (default: `gpt-4o-mini`) |
| `OLLAMA_MODEL` | Ollama model to use (default: `gemma4:e2b`) |
| `STORAGE_HIGH_WATER_GB` | Start deleting audio above this threshold (default: 75) |
| `STORAGE_LOW_WATER_GB` | Stop deleting once below this threshold (default: 50) |
| `WHISPER_THREADS` | CPU threads for transcription; raise for faster, hotter runs (default: 2) |
| `CPU_TEMP_THRESHOLD` | Wait for the CPU to drop below this °C before transcribing (default: 72) |
| `EPISODE_COOLDOWN_S` | Pause between episodes in one run, to let the box cool (default: 120) |
| `TWO_STAGE_LLM` | Set `true` to run a second LLM pass refining the spans (default: `false`) |
| `AD_DETECTORS` | Which detectors to try, in order: `agent`, `llm`, `heuristic` (default: `llm,heuristic`) |
| `AGENT_TRIAL` | Set `true` to have the agent label each new episode after it is cut, without affecting it (default: `false`) |
| `AGENT_WAIT_MIN` | Minutes an episode waits for the agent before the next detector takes over (default: 120) |
| `AGENT_WORK_DIR` | Where agent sessions run; must be outside the repo (default: `~/.local/share/skipcastify-agent`) |
| `NTFY_TOPIC` | ntfy topic for alerts; unset makes alerting a no-op |
| `OVERCAST_PING` | Ping Overcast when a published feed changes (default: `true`) |

Publishing to Cloudflare R2 adds `PUBLISH_TO_R2`, `PUBLIC_BASE_URL`,
`PUBLIC_PATH_SECRET` and the `R2_*` variables (credentials, bucket, and the
spend and retention caps). They are documented together with the publishing
model in [docs/r2-publishing.md](docs/r2-publishing.md), and `.env.example`
lists every one of them.

### Subscriptions

`SUBSCRIPTIONS` points at an OPML file (gitignored) listing the feeds to
download. Manage it from `/settings`, or start from your podcast app's OPML
export.

### Running the server

For local development:

```bash
uv run python server.py
```

In production the app is served by **gunicorn**, which imports `server:app`
and never runs that block:

```bash
uv run gunicorn --workers 2 --threads 4 --bind 127.0.0.1:5000 --timeout 60 server:app
```

`systemd/skipcastify-server.service` runs exactly that. gunicorn's access log
is off because the legacy `/episodes/<token>/` routes carry `EPISODE_TOKEN`;
`server.py` logs each request itself with secrets scrubbed:

```
INFO in server: GET /episodes/<EPISODE_TOKEN>/show/ep.mp3 -> 404 0.7ms
INFO in server: GET /dashboard -> 200 5.5ms user=bwebb
```

The server listens on **loopback only** and is reached over the tailnet via
`tailscale serve`, which terminates TLS:

```bash
sudo tailscale serve --bg --https=443 http://127.0.0.1:5000
```

Feeds served from here need `FEED_USERNAME` / `FEED_PASSWORD`:

```
https://<your-tailscale-host>/feeds/<podcast-slug>.xml
```

Overcast cannot reach a tailnet, so feeds for podcast apps are published to
Cloudflare R2 instead — see [docs/r2-publishing.md](docs/r2-publishing.md).
Tailscale Funnel is deliberately **not** used: it would accept inbound traffic
from the public internet onto this box.

### Dashboard and labeling

Both are behind the same Basic Auth as the feeds:

| Path | What it shows |
|---|---|
| `/dashboard` | run history, ad time removed, recent episodes, ad signatures |
| `/dashboard/episode/<episode>` | one episode's cuts against its labels |
| `/label`, `/label/<episode>` | the labeling UI that writes ground truth |
| `/api/stats.json`, `/api/episode/<episode>.json` | the same data as JSON |

## Usage

### Automated pipeline (systemd timer)

One run by hand:

```bash
uv run python pipeline.py
```

In production a systemd timer drives it — 5 minutes after boot, then every 15
minutes, as a `oneshot` service at `Nice=10`:

```bash
sudo cp systemd/skipcastify-pipeline.service systemd/skipcastify-pipeline.timer /etc/systemd/system/
sudo systemctl enable --now skipcastify-pipeline.timer
systemctl list-timers skipcastify-pipeline.timer
journalctl -u skipcastify-pipeline.service -n 50
```

The timer is deliberately **not** `Persistent`: after the box has been asleep
the next scheduled run is wanted, not an immediate catch-up burst of
transcription. Cron is not used — run one or the other, never both.

### Labeling with an agent

The `agent` detector has a Claude Code session read the transcript and listen to the edges of each ad. It takes
10-20 minutes per episode, so it runs from its own timer and the pipeline never waits on it:

1. The pipeline transcribes an episode, leaves a request in `data/agent_requests/` and moves on.
2. `skipcastify-agent.timer` labels waiting episodes one at a time and saves each answer as a draft.
3. The next pipeline run finds the draft and cuts the episode. After `AGENT_WAIT_MIN`, or two failed tries, the next
   detector in `AD_DETECTORS` takes over.

If the agent would cut over 25% of an episode, or over 5 minutes in one go, a second session labels it too and only
what both would cut is removed.

It needs `claude` installed and logged in for the service's user:

```bash
sudo cp systemd/skipcastify-agent.service systemd/skipcastify-agent.timer /etc/systemd/system/
sudo systemctl enable --now skipcastify-agent.timer
```

Start with `AGENT_TRIAL=true`: the usual detectors still make every cut, and the agent's drafts can be compared with
them. To let it decide the cuts, set `AD_DETECTORS=agent,llm,heuristic`.

### Preview a single episode

Test ad detection on one episode without touching production data:

```bash
# Full run (transcribe + LLM)
uv run python scripts/preview_episode.py path/to/episode.mp3

# Re-run LLM only (reuse cached transcript — much faster)
uv run python scripts/preview_episode.py path/to/episode.mp3 --use-cached

# Force re-transcription even if cached
uv run python scripts/preview_episode.py path/to/episode.mp3 --force-transcribe
```

Output goes to `data/podcasts/processed_preview/` and includes an annotated transcript showing exactly which segments were kept or removed.

### Process an episode ad-hoc (into production)

To transcribe or fully process specific episodes now, without waiting for the cron run:

```bash
# Transcribe only, caching the transcript to data/transcripts/
uv run python scripts/transcribe_episode.py path/to/episode.mp3 --feed <slug>

# Full process (transcribe + LLM + stitch) into data/podcasts/processed/
uv run python scripts/process_episode.py path/to/episode.mp3 --feed <slug>
```

Transcripts are cached and keyed by a hash of the source audio, so re-runs skip Whisper unless the audio changed (`--force` to override on `transcribe_episode.py`).

### Regenerate feeds only

```bash
uv run python scripts/generate_feeds.py
```

### Enable processing for specific feeds

To process only one podcast (e.g. while validating):

```env
ENABLE_PROCESSING=true
PROCESS_SLUGS=global-news-podcast
```

Remove `PROCESS_SLUGS` (or leave it empty) to process all feeds.

## Ad detection

Transcription uses [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`base` model, int8, `WHISPER_THREADS` CPU threads); see [docs/faster-whisper.md](docs/faster-whisper.md). The transcript is split into ~10-minute overlapping windows, each sent to the configured LLM.

The LLM prompt is in `skipcastify/llm_prompts/identify_ads_prompt.txt` and can be edited independently of the code. It instructs the model to return a JSON array of ad spans. Segments classified as `ADVERTISEMENT` or `SPONSOR` are removed; `INTRO` and `OUTRO` are kept.

An empty span list is a real answer, meaning the episode has no ads. The
keyword heuristic in `segment_classifier.py` runs only when every LLM section
call fails, never as a second opinion on an LLM that answered.

LLM call profiles (latency, cost, spans found) are saved to `data/llm_profiles/` after each episode.

### Ground truth and eval

Hand-labeled spans live in `data/labels/ground_truth/<episode>_labels.json` and
are written from the `/label` web UI, which plays the episode's audio against
the pipeline's own cuts. `scripts/eval_ads.py` scores detection against those
labels in seconds missed and seconds wrongly cut:

```bash
# every reviewed episode, 3 runs each
uv run python scripts/eval_ads.py --runs 3

# compare two prompts (arms interleaved; see below)
uv run python scripts/eval_ads.py --prompt old.txt --prompt new.txt --runs 4
```

Machine-written drafts live apart from ground truth, in
`data/labels/drafts/<run>/<episode>_labels.json`, one folder per run (such as
`claude-opus-5-6-2026-12-22`), and are never edited. Each holds `method`,
`actor`, `evidence`, `guidelines`, `created`, `audio_sha256` and `spans`.
**Start from draft** on `/label` copies the newest one that matches the audio, and the page shows what the labels
started from.

A label file's `started_from` says what its spans began as:

| `started_from` | meaning |
|---|---|
| `null` | an empty page (the pipeline's cuts may still have been visible) |
| a run name | that run's draft |
| `pipeline:<time>` | the pipeline's cuts from that run |
| `unknown` or absent | saved before this was recorded, or by a client that doesn't send it |

`reviewed` means a person approved the labels, whatever they started from.

`labeling.training_labels()` picks the labels to learn from: reviewed labels first, then the newest draft that
matches the audio. The pipeline's own cuts are never used.

Results go to `data/evals/<timestamp>/`, outside the dashboard's view.

**One measured answer is not the answer.** The model is non-deterministic at
`temperature=0` on a pinned snapshot, and its dominant output shape drifts over
hours, so a prompt comparison assembled from one arm after the other measures
the clock as much as the prompt. Interleave the arms round-robin and take rates,
not single runs — `eval_ads.py` does this, and `tests/llm/conftest.py` records
the rule.

## Storage

Raw episodes live in `data/podcasts/raw/<slug>/`. Processed episodes go to `data/podcasts/processed/<slug>/`. The pipeline enforces a storage budget:

- When total audio exceeds `STORAGE_HIGH_WATER_GB`, the oldest files are deleted until usage drops below `STORAGE_LOW_WATER_GB`
- Raw files are deleted first when a processed counterpart exists
- Raw audio of episodes labeled by hand or by an agent is never deleted: the spans in
  `data/labels/` are timed to that exact file
- Files under `data/samples/` are excluded from the retention policy

## Testing

To lint staged Python before each commit (the same `ruff check` CI runs),
enable the repo's hook once per clone: `git config core.hooksPath .githooks`.

```bash
# Standard tests (no LLM calls, fast)
uv run pytest

# LLM prompt regression tests (makes real API calls, costs money)
uv run pytest --run-llm
```

The LLM tests run ad detection against committed transcript fixtures for several feeds (one file per feed under `tests/llm/`) and assert both recall (known ads detected) and precision (no false positives on editorial or ad-free content, e.g. the Wisdom of the Masters negative tests).

Known misses are recorded as `xfail(strict=False)`, not `strict=True`: output
drift means a miss that reproduces all morning can pass in the afternoon, and a
strict marker then fails the suite on an improvement.

Two workflows run in CI:

- `tests.yml` — the standard suite, on every pull request and on pushes to `dev`
  and `main`
- `llm-regression.yml` — the paid LLM tests, only when detection changes (the
  prompt, `span_postprocess.py`, `section_processor.py`, `llm_utils.py` or
  `tests/llm/`) or on manual dispatch. Deliberately **never** a required check,
  and it gets no secrets on fork PRs.
