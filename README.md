# Shorts-Clipper

Turn a video you own or have permission to use into vertical Shorts you can edit, save locally, and optionally queue for YouTube.

**Built on [OpenShorts by mutonby](https://github.com/mutonby/openshorts).** I’m [Lalith2007](https://github.com/Lalith2007). I took OpenShorts’ clip-generation and editing workflow and added a local-first system for long replays, smarter default edits, organized exports, and review before publishing. This is an independent derivative, not the official OpenShorts project. The public repository starts with a source snapshot rather than a copy of upstream’s Git history. The [upstream baseline](https://github.com/mutonby/openshorts/tree/fe87af6dd599b854e6eab2de0ca247ebafe13885) and its [MIT notice](LICENSE) are credited here.

## What comes from OpenShorts, and what I added

| Area | From OpenShorts | Added or extended here |
| --- | --- | --- |
| Clip generation | Gemini clip selection, speech transcription, vertical crop, hooks and subtitles | Re-rank openings and loop candidates using reliable speech timing; trim eligible pauses; keep a readable, editable caption layer |
| Framing and quality | Face tracking and a blurred-background layout | Gameplay/HUD-aware framing, two-person layout when both faces have enough evidence, preservation of source cadence and original audio where supported, and an optional export QA report |
| Long and live sources | Video upload and YouTube URL input | Resumable, bounded windows for compatible finalized YouTube replays; a separate rolling live capture and clipping workflow |
| Outputs | Video downloads and editing tools | Local packs with finished media, clean versions where available, editable layers, and copy you can review and revise |
| Publishing and analysis | YouTube Studio tools and Upload-Post integration | Separate direct YouTube publisher and read-only Growth connection; exact-batch approvals, scheduling, and receipt and duplicate tracking |

The inherited AI Shorts/UGC, thumbnails, dubbing, S3 and Upload-Post integrations are separate from the basic clip workflow. They are optional and may require paid services or extra setup. You don't need to connect any publishing account to generate a Short.

## Quick start

Install **Python 3.11**, **Node.js 22.12+** (or 24 LTS), and **FFmpeg** (`ffmpeg` and `ffprobe` on your `PATH`). You’ll need a Gemini API key for AI clip selection. The first run can download model weights; allow disk space and bandwidth. AI services may charge for requests.

From the repository root:

```sh
git clone https://github.com/Lalith2007/Shorts-Clipper.git
cd Shorts-Clipper
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
# Set GEMINI_API_KEY in .env. Do not commit it.
.venv/bin/python -m backend.api.server --host 127.0.0.1 --port 8000
```

In a second terminal, from the repository root:

```sh
cd dashboard
npm ci
VITE_BACKEND_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

Open [the dashboard](http://127.0.0.1:5173/index.html#app). In the Clip Generator, choose **Upload File** for a short test video, or **YouTube URL** for a supported authorized source. Confirm you have processing rights, then select **Generate Clips**. Review the results before exporting. Finished packs go under `generated/` by default; `output/` is working storage. Selection may produce no usable clips.

Intelligent edits are on for new generated clips, but only when the required evidence is available. Uncheck **Trim silence and isolated fillers after the opening** to keep pauses for that job, or set `OPENSHORTS_INTELLIGENT_EDITING=0` in `.env` before starting the backend to restore the prior editing defaults. Existing packs aren’t re-edited. Branding is off until you supply `branding-assets/logo.png` and enable it.

## Choose a workflow

- **Edit, frame, and export:** [Feature guide](docs/features.md#editing-new-shorts), including what is automatic and how to undo overlays.
- **Process hours of replay or capture a live moment:** [Replay and live workflows](docs/features.md#replays-and-live-streams), with limits and recovery behavior.
- **Start services, configure options, or troubleshoot:** [Local operation](docs/operations.md), including the optional renderer, Docker, and the new command names.
- **Review and schedule finished Shorts:** [YouTube publisher setup](docs/youtube-publisher.md). Generation is not upload consent.
- **Read channel and clip analytics:** [YouTube Growth setup](docs/youtube-growth.md). This connection cannot upload.
- **Contribute or trace a request:** [Architecture and checks](docs/architecture.md).

## Repository map

```text
backend/
  api/            FastAPI routes and server startup
  editing/        Generation CLI, selection, framing, captions, export checks
  replay/         Bounded replay transfers and checkpoints
  live/           Live capture, rolling buffer, and highlight export
  publishing/     Local packs, YouTube approvals, scheduling, and Growth
  integrations/   Gemini failover, UGC, S3, and social distribution adapters
  ops/            Local service control, process inspection, and backups
dashboard/        React dashboard and in-browser preview/rendering
remotion/         Compositions used by the native renderer
render-service/   Optional Node.js service for native Remotion rendering
fonts/            Native caption font and license
tests/            Python regressions using synthetic media and fake services
docs/             Features, setup, architecture, and operating limits
```

## Local use and license

Keep services on loopback. This is not a hardened public or multi-user deployment. Review which services receive your media or transcripts before enabling integrations. The public repo includes no account data, API keys, media, or publishing history. Put the Gemini key in the backend `.env`; legacy dashboard keys stored in browser storage are not encrypted at rest. See [local data and credentials](docs/operations.md#local-data-and-credentials).

OpenShorts-derived code retains the [MIT notice](LICENSE). The bundled Noto Serif font uses the [SIL Open Font License](fonts/OFL.txt). Dependencies and separately downloaded models have their own terms. Report Shorts-Clipper issues in [this repo](https://github.com/Lalith2007/Shorts-Clipper/issues) without attaching secrets, private media, or ledgers.
