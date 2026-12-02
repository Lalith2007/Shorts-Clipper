# Architecture and development

This is the public Shorts-Clipper derivative of [mutonby/OpenShorts](https://github.com/mutonby/openshorts). See the [README](../README.md#what-comes-from-openshorts-and-what-i-added) for attribution and the [feature guide](features.md) for behavior and limits.

## Where changes belong

| Directory | Entry points and responsibilities |
| --- | --- |
| [`backend/api/`](../backend/api/) | `server.py` starts Uvicorn and drains owned work on shutdown. `app.py` defines FastAPI routes, the ordinary job queue and the bridge from completed jobs to packs. |
| [`backend/editing/`](../backend/editing/) | `main.py` runs the worker: fetch/open source, transcribe, select, frame and render. Focused modules implement editorial scoring, trims, captions, branding and media checks. |
| [`backend/replay/`](../backend/replay/) | `segmented_jobs.py` orchestrates leases, checkpoints, window render and archive. `segmented_vod.py` handles window planning/HLS and `segmented_mp4.py` handles bounded indexed MP4 transfers. `youtube_auth.py` handles supported URL and local browser auth options. |
| [`backend/live/`](../backend/live/) | Capture subprocesses feed a bounded rolling buffer; `live_clipper.py` manages sessions and highlights, and `live_processing.py` prepares exports. |
| [`backend/publishing/`](../backend/publishing/) | Pack schema and revisions, metadata drafting, channel manager, exact approvals, YouTube schedules and receipts, and separate read-only Growth auth/cache. |
| [`backend/integrations/`](../backend/integrations/) | Gemini model failover, optional S3 gallery/backup, AI Shorts/UGC and distribution bridges. |
| [`backend/ops/`](../backend/ops/) | Local process ownership checks, resource sampling and SQLite backups. `backend/paths.py` keeps installation-local state and assets outside the package. |
| [`dashboard/`](../dashboard/) | React/Vite UI, job controls, clip/caption/hook editors, browser preview and browser render. |
| [`remotion/`](../remotion/) and [`render-service/`](../render-service/) | Native Remotion compositions and the optional Node worker used for server renders. Coordinate changes to caption/hook props with the dashboard’s browser compositions. |
| [`tests/`](../tests/) | Python offline regressions for framing, retention, captions, resumable jobs and publishing. |

## Request and state flow

```text
Dashboard -> FastAPI -> owned ordinary worker -> render -> local pack
                    -> replay window -> render -> local pack -> checkpoint
                    -> live buffer -> marked range -> render -> local pack

local pack -> draft -> exact preview -> human approval -> publisher -> receipt
local link + read-only OAuth -> YouTube Growth -> dated evidence
```

Do not join the generation and approval paths. Ordinary jobs can stage metadata, and replay windows can stage drafts, but selecting a source is not permission to publish. The editor’s rendered artifact, its editable layers, and any verified clean version belong together. Fixture runs should not use real OAuth, model keys, or a running installation’s state.

## Run checks

From a clean checkout with the [local prerequisites](../README.md#quick-start):

```sh
.venv/bin/python -m unittest discover -s tests
(cd dashboard && npm ci && npm run lint && npm run build)
(cd remotion && npm ci && npm run build)
(cd render-service && npm ci && npm run build)
docker compose config --services
```

Tests use FFmpeg for synthetic media and fake provider calls; they don't require connecting a channel. Framing tests load the face detector, so the first run may fetch `yolov8n.pt`. Pre-cache the weights before running on a network-isolated machine. Never run test fixtures in a working directory containing a real ledger or clips. Compose configuration validation is not a full container smoke test or a real publishing acceptance test.

For a structure-only change, verify all of the following: API startup, the worker module entry points, local guide endpoints, root media/state paths, JavaScript builds, and Docker configuration. When editing a feature, add tests at the narrowest matching domain and keep existing behavior on unsupported inputs.
