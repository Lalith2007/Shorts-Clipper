# Run and configure Shorts-Clipper

Start with the [native quick start](../README.md#quick-start). Run the Python commands from the repository root. Keep the app local and use the same saved-state directories when upgrading an installation.

## Command names after the restructure

| Old command | New command (from the repository root) |
| --- | --- |
| `python server.py` | `.venv/bin/python -m backend.api.server` |
| `python -m uvicorn app:app` | `.venv/bin/python -m backend.api.server` (or use the ASGI target `backend.api.app:app`) |
| `python main.py` | `.venv/bin/python -m backend.editing.main` |
| `python local.py status` | `.venv/bin/python -m backend.ops.local status` |
| `python youtube_auto_publish.py` | `.venv/bin/python -m backend.publishing.youtube_auto_publish` |

The file move does not relocate `generated/`, `output/`, `uploads/`, `fonts/`, `branding-assets/`, `.env`, replay state or publisher state. Back up your media and private state before upgrading. Finish work and stop your own services cleanly; don’t run a second instance on the same state directories.

## Optional native Remotion renderer

Basic clip generation does not require the renderer. For native edits/exports that use it, install Chrome/Chromium locally and run from the repository root:

```sh
(cd remotion && npm ci)
(cd render-service && npm ci && npm run build && npm start)
```

Check `http://127.0.0.1:3100/health`. If the browser is not found, set `REMOTION_BROWSER_EXECUTABLE` in the renderer process environment. The backend uses `RENDER_SERVICE_URL` (defaults to loopback); set `VITE_RENDERER_URL=http://127.0.0.1:3100` in the dashboard process environment if you override the Vite proxy target. `VITE_*` settings are public browser configuration, not a credential store. The native renderer is not for public exposure.

## Docker Compose

With Docker Compose installed, create `.env` as described in the quick start, then run `docker compose up --build` from the root. The dashboard is on [port 5175](http://127.0.0.1:5175/index.html#app). Compose keeps the published dashboard, API and renderer ports on loopback; services also communicate on the internal Compose network. It bind-mounts local source and working directories. Use the native installation for OS-keyring OAuth or optional local browser authentication. Availability of a loopback-only feature in the native app does not imply it works through a container proxy.

## Backend configuration

See [`.env.example`](../.env.example) for provider and service options. Useful controls:

| Variable | Behavior |
| --- | --- |
| `GEMINI_API_KEY` | Backend key for analysis. Required for resumable replays. |
| `OPENSHORTS_INTELLIGENT_EDITING=0` | Restores the prior editing defaults for future jobs. Does not change existing packs or publishing. |
| `OPENING_WEIGHT`, `LOOP_WEIGHT` | Defaults `0.25` and `0.15` when intelligent edits are on. Set either to `0` to disable its ranking contribution. |
| `OPENSHORTS_CONVERSATION_FRAMING=0` | Turns off the two-face layout. |
| `OPENSHORTS_NATIVE_CAPTION_SAFE_AREA=0` | Use legacy native margins; `1` uses the conservative defaults. |
| `OPENSHORTS_ANALYSIS_FALLBACKS=1` | Opt-in alternative analysis routing. Only enable it after configuring and trusting the gateway and upstream providers. It can send transcript and sampled frames to them. A safety refusal stops selection; ordinary local heuristics are review-only. |
| `OPENSHORTS_OUTPUT_ROOT` | Optional server-owned absolute destination for finished clip folders. The local catalog still has state under `generated/`. |
| `OPENSHORTS_EXPORT_QA=1` | Add a bounded advisory QA report. |
| `OPENSHORTS_COPY_KEYWORDS=1`, `OPENSHORTS_COPY_SERIES=1` | Opt into expanded hashtag or eligible series-copy suggestions. |
| `OPENSHORTS_EDITORIAL_METRICS=1` | Show editorial attributes on eligible verified exports; does not enable production rankings or correlations. |
| `MAX_CONCURRENT_JOBS=1` | Limit concurrent ordinary jobs on a low-memory machine. |

## Local data and credentials

- `output/` and `uploads/` are working data; `generated/` contains durable packs, local metadata and revisions. `.segmented-vod/` is replay state; `.live-clipper/` is rolling capture state. These aren't public assets.
- `.youtube-publisher/` and `.youtube-growth/` contain private state and cached evidence. The native OAuth connections keep tokens in the OS keyring. Do not move OAuth client JSON, ledgers or tokens into the frontend or Git.
- The inherited settings can write keys into browser local storage. Some are reversibly obfuscated, not encrypted. Prefer a backend `.env` for Gemini, don't enter keys in a shared browser, and clear site's data if needed. Clearing site data can also remove dashboard preferences and session state.
- Provider calls can send source evidence, transcripts, prompts, or samples outside the machine. Enable optional services only if you understand where data is sent and are permitted to share it. Keep them off for sensitive media. This is not an offline-only tool, a hosted privacy service, or a multi-user security boundary.

## Troubleshoot without losing work

| Symptom | First check |
| --- | --- |
| Dashboard can't reach backend | Check the API process, matching loopback host/port, and the Vite proxy target. Don't start a second backend on an occupied port. |
| Missing key or quota error | Verify `.env` in the repo root and the provider's quota. Retry only when the provider allows it; don't keep submitting the same job. |
| No candidates found | A job can finish with zero clips. Inspect the selection status before retrying. |
| Replay paused or failed | Check free disk and ordinary playback/access. Resume the same job if it is eligible; keep saved packs and checkpoints. |
| Native render unavailable | Confirm renderer health, browser path and output directory access. Keep the existing export. |
| Upload accepted but unverified | Check the same video ID in YouTube Studio. Do not start a replacement upload. |
