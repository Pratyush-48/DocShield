import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, TypeVar

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .extraction import extract_pages
from .limits import RateLimiter, client_key
from .patterns import CATEGORIES, parse_keywords
from .processors import (
    analyze_docx,
    analyze_image,
    analyze_pdf,
    ocr_engine,
    parse_regions,
    redact_docx,
    redact_image,
    redact_pdf,
)
from .redaction_service import (
    DocumentNeedsReviewError,
    DocumentProcessingError,
    RedactionService,
    UnsupportedDocumentError,
    ai_configured,
    render_document,
    verify_redaction,
)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_BODY_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SIGNATURES = {"pdf": b"%PDF", "docx": b"PK\x03\x04"}
METERED_PATHS = frozenset({"/api/analyze", "/api/redact", "/api/redact-text"})
READ_FAILURE = "Could not read this file. It may be corrupted or protected."

logger = logging.getLogger("redactor")
rate_limiter = RateLimiter(int(os.environ.get("RATE_LIMIT_PER_MINUTE", "30")), window_seconds=60)
job_slots = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_JOBS", "2")))

T = TypeVar("T")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await run_in_threadpool(ocr_engine)
    yield


app = FastAPI(title="Redactor API", lifespan=lifespan)


def _error(status_code: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": message}, headers=headers)


@app.middleware("http")
async def guard_uploads(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.method != "POST" or request.url.path not in METERED_PATHS:
        return await call_next(request)

    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _error(413, "File is larger than 25 MB.")

    wait_seconds = rate_limiter.retry_after(client_key(request))
    if wait_seconds:
        return _error(429, "Too many requests. Try again shortly.", {"Retry-After": str(wait_seconds)})
    return await call_next(request)


def _cors_origins() -> list[str]:
    raw = os.environ.get("CORS_ORIGINS", "http://localhost:3000")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    expose_headers=["Content-Disposition", "X-Redaction-Counts"],
)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return _error(exc.status_code, str(exc.detail))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, _exc: RequestValidationError) -> JSONResponse:
    return _error(422, "The request is missing a file or has invalid fields.")


def _file_kind(filename: str) -> str:
    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        return "pdf"
    if extension == ".docx":
        return "docx"
    if extension in IMAGE_EXTENSIONS:
        return "image"
    raise HTTPException(status_code=415, detail="Unsupported file type. Use PDF, DOCX, PNG, JPG or WEBP.")


async def _load_upload(upload: UploadFile) -> tuple[str, bytes]:
    kind = _file_kind(upload.filename or "")
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is larger than 25 MB.")
    signature = SIGNATURES.get(kind)
    if signature and signature not in data[:1024]:
        raise HTTPException(status_code=415, detail="The file content does not match its extension.")
    return kind, data


def _parse_json_list(raw: str, label: str) -> list[object]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail=f"{label} must be valid JSON.")
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{label} must be a list.")
    return value


async def _run_job(endpoint: str, kind: str, failure_message: str, work: Callable[..., T], *args: object) -> T:
    """Run CPU-bound work off the event loop, a few at a time, and map failures to the API error shape."""
    try:
        async with job_slots:
            return await run_in_threadpool(work, *args)
    except UnsupportedDocumentError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except DocumentNeedsReviewError as error:
        raise HTTPException(status_code=422, detail=f"NEEDS_REVIEW: {error}")
    except DocumentProcessingError as error:
        raise HTTPException(status_code=502, detail=str(error))
    except Exception as error:
        logger.error("%s failed for a %s upload: %s", endpoint, kind, type(error).__name__)
        raise HTTPException(status_code=422, detail=failure_message)


def _redact_to_text(data: bytes, kind: str) -> tuple[str, dict[str, int]]:
    pages = extract_pages(data, kind)
    result = RedactionService().redact_pages(pages)
    failure = verify_redaction(pages, result.pages, result.page_identifiers)
    if failure:
        raise DocumentNeedsReviewError(failure)
    return render_document([], result.pages), dict(result.counts)


@app.get("/api/health")
async def health() -> dict[str, object]:
    return {"status": "ok", "ai": ai_configured()}


@app.post("/api/redact-text")
async def redact_text(file: UploadFile = File(...)) -> Response:
    kind, data = await _load_upload(file)
    output, counts = await _run_job("redact-text", kind, READ_FAILURE, _redact_to_text, data, kind)
    stem = Path(file.filename or "document").stem
    return Response(
        content=output,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{stem}-redacted.txt"',
            "X-Redaction-Counts": json.dumps(counts),
        },
    )


ANALYZERS: dict[str, Callable[[bytes, set[str], list[str], bool], dict[str, object]]] = {
    "pdf": analyze_pdf,
    "docx": analyze_docx,
    "image": analyze_image,
}


@app.post("/api/analyze")
async def analyze(
    file: UploadFile = File(...),
    categories: str = Form(",".join(CATEGORIES)),
    keywords: str = Form(""),
    use_ai: bool = Form(False),
) -> dict[str, object]:
    kind, data = await _load_upload(file)
    selected = {item for item in categories.split(",") if item in CATEGORIES}
    return await _run_job(
        "analyze", kind, READ_FAILURE, ANALYZERS[kind], data, selected, parse_keywords(keywords), use_ai
    )


@app.post("/api/redact")
async def redact(
    file: UploadFile = File(...),
    boxes: str = Form("[]"),
    terms: str = Form("[]"),
) -> Response:
    kind, data = await _load_upload(file)
    parsed_terms = [str(term) for term in _parse_json_list(terms, "terms")]
    try:
        regions = parse_regions(_parse_json_list(boxes, "boxes"))
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid redaction regions.")

    if kind == "pdf":
        job: Callable[[], tuple[bytes, str, str]] = lambda: redact_pdf(data, regions)
    elif kind == "docx":
        job = lambda: redact_docx(data, parsed_terms)
    else:
        job = lambda: redact_image(data, regions)

    output, mime, extension = await _run_job("redact", kind, "Redaction failed for this file.", job)
    stem = Path(file.filename or "document").stem
    return Response(
        content=output,
        media_type=mime,
        headers={"Content-Disposition": f'attachment; filename="{stem}-redacted.{extension}"'},
    )
