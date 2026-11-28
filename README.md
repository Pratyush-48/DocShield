# Redactor

Upload an image, PDF or Word file, review what was detected, adjust it, and download a copy with the sensitive data removed.

- `frontend/`: Next.js (React, JavaScript), Tailwind, gsap
- `backend/`: FastAPI, PyMuPDF (PDF), RapidOCR (images and scanned pages), lxml (Word), optional LLM detection through LiteLLM

## Run

Backend:

    cd backend
    python -m venv .venv
    .venv\Scripts\activate
    pip install -r requirements.txt
    uvicorn app.main:app --reload --port 8000

Frontend:

    cd frontend
    npm install
    npm run dev

Open http://localhost:3000.

## Configuration

Backend environment variables (all optional):

| Variable | Default | Purpose |
|---|---|---|
| `REDACTION_MODEL` | unset | LiteLLM model string, for example `openai/gpt-4.1`. Unset disables AI detection completely. |
| `OPENAI_API_KEY` | unset | Key for the chosen provider |
| `REDACTION_REASONING_EFFORT` | `low` | Passed to the model |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma separated frontend origins |
| `RATE_LIMIT_PER_MINUTE` | `30` | Upload requests per client per minute. `0` disables. |
| `MAX_CONCURRENT_JOBS` | `2` | Uploads processed at once. OCR is memory heavy. |
| `TRUSTED_PROXY_HOPS` | `1` | How many reverse proxies sit in front, counted from the right of `X-Forwarded-For`. Used to find the real client for rate limiting. |
| `PORT` | `8000` | Port the container listens on. Render sets this itself. |

Frontend: `NEXT_PUBLIC_API_URL` (default `http://localhost:8000`). It is baked in at build time, so changing it needs a rebuild.

## Deploy on Render

`render.yaml` defines two services: `redactor-api` (Docker, from `backend/`) and `redactor-web` (Next.js, from `frontend/`).

1. Render dashboard, **New**, **Blueprint**, pick this repo (grant Render access to it if it is private).
2. When prompted, enter `CORS_ORIGINS` (the frontend URL, for example `https://redactor-web.onrender.com`) and `NEXT_PUBLIC_API_URL` (the backend URL, for example `https://redactor-api.onrender.com`).
3. If Render gave the services different URLs than you typed (the names are global, so a suffix may be added), correct both variables in the dashboard. Changing `NEXT_PUBLIC_API_URL` needs a redeploy of `redactor-web`.
4. To enable AI detection, add `REDACTION_MODEL` and the provider key (for example `OPENAI_API_KEY`) to `redactor-api`. Leave them unset to keep the service pattern and OCR only.

Notes:

- The backend peaked near 800 MB when processing large images, so it uses the 2 GB `standard` plan. The 512 MB plans would be killed for running out of memory.
- A free instance sleeps after 15 minutes idle and takes about a minute to wake.
- Render's proxy appends to `X-Forwarded-For`. If rate limiting seems to throttle everyone together, the last entry is a proxy and `TRUSTED_PROXY_HOPS` needs a higher value.

## Privacy model

- Detection by patterns and OCR runs on the server and sends nothing anywhere.
- AI detection is **opt-in per upload**. The UI shows the toggle only when the server has a model configured, and it is off by default. When it is on, the document text or page image is sent to the configured provider. Keyword searches never use AI.
- Uploads are held in memory, or in a temporary spool file that is deleted when the request ends. Nothing is persisted. Run the container with `--tmpfs /tmp` to keep the spool in RAM.
- Logs contain endpoint, file kind and exception type only, never document content.

## How redaction works

- **PDF:** regions are applied with PyMuPDF `apply_redactions`, which removes the underlying text and image pixels. Metadata, links, form values, embedded files and bookmarks are removed. Boxes drawn on rotated pages are converted to the page's unrotated space.
- **Image:** pixels are upright (EXIF orientation applied), painted black, and re-encoded as PNG. All metadata is dropped and transparency is flattened to white.
- **Word:** matched text is replaced in place with block characters of the same length, so formatting is untouched. This covers body, nested tables, text boxes, headers, footers, footnotes, endnotes, comments, tracked deletions and field codes. Hyperlink targets that contain a match are neutralised, reviewer names on comments and tracked changes are anonymised, and document properties are emptied. Drawing boxes is not available for Word files.

## Limits

- 25 MB per file. PDFs up to 60 pages, not password protected. Images up to 60 megapixels.
- Pictures embedded inside a Word file and SmartArt or chart text are not inspected.
- On PDFs that have a text layer, text inside embedded images is not detected. Draw a box over it.
- OCR can drop spaces or misread characters, so check the preview before sharing the result.
