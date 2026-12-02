# Shorts-Clipper

Create vertical Shorts from videos you own or have permission to use. This local-first project is based on [OpenShorts](https://github.com/mutonby/openshorts).

New clips use evidence-backed opening and ending selection, subject-aware framing, and captions when speech timing is reliable. Ordinary file and URL jobs can trim verified pauses. Unsupported edits are skipped, and clean bases are kept for editable overlays. Set `OPENSHORTS_INTELLIGENT_EDITING=0` to restore the previous editing defaults.

## Run locally

Install Python 3.11, Node.js 20 or newer, and FFmpeg (including `ffprobe`). The first run can fetch the face detection and transcription models. Clip selection requires your own Gemini key and may incur provider charges.

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
# Set GEMINI_API_KEY in .env before generating clips.
.venv/bin/python server.py --host 127.0.0.1 --port 8000
```

In a second terminal:

```sh
cd dashboard
npm ci
npm run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173/index.html#app`. Finished clips and editable metadata go under `generated/`. Branding is off by default; add your own `branding-assets/logo.png` before enabling it. The optional native Remotion renderer is a separate service; the basic generation path does not require it.

Keep the services on loopback. This source release contains no connected accounts or publishing history. Generating clips does not authorize an upload. Optional third-party features require your own credentials and permissions; don't commit `.env` or generated files.

## Check the code

```sh
python -m unittest discover -s tests
cd dashboard && npm run lint && npm run build
```

OpenShorts-derived source retains its [MIT notice](LICENSE). The bundled Noto Serif font is covered by the [SIL Open Font License](fonts/OFL.txt). Third-party packages and downloaded models have their own licenses.
