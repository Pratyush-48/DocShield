import base64
import io
import math
import uuid
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional, Union

import fitz
import numpy as np
from PIL import Image, ImageDraw, ImageOps
from rapidocr_onnxruntime import RapidOCR

from .docx_tools import extract_paragraphs, redact_package
from .patterns import find_matches
from .redaction_service import (
    DocumentNeedsReviewError,
    DocumentProcessingError,
    Identifier,
    RedactionService,
    UnsupportedDocumentError,
    ai_configured,
)
from .vision_detection import AiHit, Box, find_image_identifiers

PDF_PREVIEW_ZOOM = 1.6
MAX_PDF_PAGES = 60
MAX_IMAGE_PIXELS = 60_000_000
PREVIEW_MAX_SIDE = 2000
PREVIEW_JPEG_QUALITY = 82
OCR_MIN_SIDE = 1600
OCR_BOX_PAD_CHARS = 1.0
OCR_ROW_OVERLAP = 0.6
OCR_MERGE_GAP = 0.6
OCR_JOIN_GAP = 0.15
AI_PAGE_WORKERS = 4
DUPLICATE_OVERLAP = 0.6
AI_ERRORS = (DocumentProcessingError, DocumentNeedsReviewError)


@lru_cache(maxsize=1)
def ocr_engine() -> RapidOCR:
    return RapidOCR()


@dataclass
class Detection:
    page: int
    text: str
    category: str
    box: Optional[tuple[float, float, float, float]] = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "page": self.page,
            "text": self.text,
            "category": self.category,
            "box": list(self.box) if self.box else None,
        }


@dataclass
class Page:
    index: int
    width: int
    height: int
    image: str

    def as_dict(self) -> dict[str, object]:
        return {"index": self.index, "width": self.width, "height": self.height, "image": self.image}


def load_image(data: bytes) -> Image.Image:
    """Upright RGB copy with no metadata. Preview, OCR and export all use this one geometry."""
    source = Image.open(io.BytesIO(data))
    if source.width * source.height > MAX_IMAGE_PIXELS:
        raise UnsupportedDocumentError("The image has too many pixels. Resize it and try again.")
    source.load()
    rgba = ImageOps.exif_transpose(source).convert("RGBA")
    canvas = Image.new("RGB", rgba.size, (255, 255, 255))
    canvas.paste(rgba, mask=rgba.getchannel("A"))
    return canvas


def _pixmap_image(pixmap: fitz.Pixmap) -> Image.Image:
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)


def _preview_data_url(image: Image.Image) -> str:
    preview = image
    longest = max(image.size)
    if longest > PREVIEW_MAX_SIDE:
        scale = PREVIEW_MAX_SIDE / longest
        preview = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    buffer = io.BytesIO()
    preview.save(buffer, format="JPEG", quality=PREVIEW_JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _ocr_lines(image: Image.Image) -> list[tuple[list[list[float]], str]]:
    rgb = image.convert("RGB")
    scale = max(1.0, OCR_MIN_SIDE / max(rgb.size))
    if scale > 1.0:
        rgb = rgb.resize((round(rgb.width * scale), round(rgb.height * scale)), Image.LANCZOS)
    result, _ = ocr_engine()(np.array(rgb))
    return [([[x / scale, y / scale] for x, y in box], text) for box, text, _score in (result or [])]


def _ai_allowed(use_ai: bool, warnings: list[str]) -> bool:
    if not use_ai:
        return False
    if not ai_configured():
        warnings.append("AI detection is not configured on this server.")
        return False
    return True


def open_pdf(data: bytes) -> fitz.Document:
    document = fitz.open(stream=data, filetype="pdf")
    if document.needs_pass:
        document.close()
        raise UnsupportedDocumentError("The PDF is password protected.")
    if document.page_count > MAX_PDF_PAGES:
        count = document.page_count
        document.close()
        raise UnsupportedDocumentError(f"The PDF has {count} pages. The limit is {MAX_PDF_PAGES}.")
    return document


def _visible_box(pdf_page: fitz.Page, rect: fitz.Rect) -> Box:
    """Text search works in unrotated page space, the preview in rotated space. Normalise into the preview's."""
    visible = fitz.Rect(rect) * pdf_page.rotation_matrix
    visible.normalize()
    bounds = pdf_page.rect
    return (visible.x0 / bounds.width, visible.y0 / bounds.height, visible.x1 / bounds.width, visible.y1 / bounds.height)


def _is_duplicate(box: Box, page: int, existing: list["Detection"]) -> bool:
    area = (box[2] - box[0]) * (box[3] - box[1])
    for other in existing:
        if other.page != page or other.box is None:
            continue
        width = min(box[2], other.box[2]) - max(box[0], other.box[0])
        height = min(box[3], other.box[3]) - max(box[1], other.box[1])
        if width <= 0 or height <= 0:
            continue
        other_area = (other.box[2] - other.box[0]) * (other.box[3] - other.box[1])
        if width * height / min(area, other_area) > DUPLICATE_OVERLAP:
            return True
    return False


def _hits_to_detections(
    hits: list[AiHit], page_index: int, existing: list["Detection"], warnings: list[str]
) -> list["Detection"]:
    detections: list[Detection] = []
    unlocated = 0
    for hit in hits:
        if not hit.boxes:
            unlocated += 1
            continue
        for box in hit.boxes:
            if _is_duplicate(box, page_index, existing + detections):
                continue
            detections.append(Detection(page=page_index, text=hit.text, category=hit.category.lower(), box=box))
    if unlocated:
        warnings.append(f"{unlocated} AI-detected item(s) could not be located. Draw boxes over them.")
    return detections


def _locate_text_identifiers(
    pdf_page: fitz.Page,
    page_index: int,
    identifiers: list[Identifier],
    existing: list["Detection"],
    warnings: list[str],
) -> list["Detection"]:
    unique: dict[str, str] = {}
    for identifier in identifiers:
        unique.setdefault(identifier.text, identifier.category)

    detections: list[Detection] = []
    missed = 0
    for text, category in unique.items():
        rects = pdf_page.search_for(text)
        if not rects:
            missed += 1
            continue
        for rect in rects:
            box = _visible_box(pdf_page, rect)
            if _is_duplicate(box, page_index, existing + detections):
                continue
            detections.append(Detection(page=page_index, text=text, category=category.lower(), box=box))
    if missed:
        warnings.append(f"{missed} AI-detected item(s) could not be located. Draw boxes over them.")
    return detections


@dataclass(frozen=True)
class _OcrBox:
    left: float
    top: float
    right: float
    bottom: float
    text: str

    @property
    def height(self) -> float:
        return self.bottom - self.top

    @property
    def char_width(self) -> float:
        return (self.right - self.left) / len(self.text)


def _ocr_boxes(lines: list[tuple[list[list[float]], str]]) -> list[_OcrBox]:
    boxes: list[_OcrBox] = []
    for points, text in lines:
        if not text:
            continue
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        boxes.append(_OcrBox(min(xs), min(ys), max(xs), max(ys), text))
    return boxes


def _same_row(first: _OcrBox, second: _OcrBox) -> bool:
    overlap = min(first.bottom, second.bottom) - max(first.top, second.top)
    return overlap >= OCR_ROW_OVERLAP * min(first.height, second.height)


def _reading_chains(boxes: list[_OcrBox]) -> list[list[_OcrBox]]:
    """Join OCR boxes on one visual line with only a small gap, so an identifier OCR split in two still matches."""
    rows: list[list[_OcrBox]] = []
    for box in sorted(boxes, key=lambda item: item.top):
        row = next((candidate for candidate in rows if _same_row(candidate[0], box)), None)
        if row is None:
            rows.append([box])
        else:
            row.append(box)

    chains: list[list[_OcrBox]] = []
    for row in rows:
        ordered = sorted(row, key=lambda item: item.left)
        chains.append([ordered[0]])
        for box in ordered[1:]:
            previous = chains[-1][-1]
            if box.left - previous.right <= OCR_MERGE_GAP * max(previous.height, box.height):
                chains[-1].append(box)
            else:
                chains.append([box])
    return chains


def _chain_text(chain: list[_OcrBox]) -> tuple[str, list[int]]:
    text = ""
    offsets: list[int] = []
    for index, box in enumerate(chain):
        if index and box.left - chain[index - 1].right > OCR_JOIN_GAP * max(chain[index - 1].height, box.height):
            text += " "
        offsets.append(len(text))
        text += box.text
    return text, offsets


def _detect_from_ocr(
    image: Image.Image,
    page_index: int,
    categories: set[str],
    keywords: list[str],
    lines: list[tuple[list[list[float]], str]],
) -> list[Detection]:
    width, height = image.size
    detections: list[Detection] = []
    for chain in _reading_chains(_ocr_boxes(lines)):
        text, offsets = _chain_text(chain)
        for match in find_matches(text, categories, keywords):
            first = bisect_right(offsets, match.start) - 1
            last = bisect_right(offsets, match.end - 1) - 1
            begin, finish = chain[first], chain[last]
            x0 = begin.left + begin.char_width * min(max(match.start - offsets[first], 0), len(begin.text))
            x1 = finish.left + finish.char_width * min(match.end - offsets[last], len(finish.text))
            x0 = max(x0 - begin.char_width * OCR_BOX_PAD_CHARS, 0.0)
            x1 = min(x1 + finish.char_width * OCR_BOX_PAD_CHARS, float(width))
            top = min(box.top for box in chain[first : last + 1])
            bottom = max(box.bottom for box in chain[first : last + 1])
            detections.append(
                Detection(
                    page=page_index,
                    text=match.text,
                    category=match.category,
                    box=(x0 / width, top / height, x1 / width, bottom / height),
                )
            )
    return detections


def analyze_image(data: bytes, categories: set[str], keywords: list[str], use_ai: bool) -> dict[str, object]:
    rgb = load_image(data)
    page = Page(0, rgb.width, rgb.height, _preview_data_url(rgb))
    lines = _ocr_lines(rgb)
    detections = _detect_from_ocr(rgb, 0, categories, keywords, lines)
    warnings: list[str] = []
    if _ai_allowed(use_ai, warnings):
        try:
            hits = find_image_identifiers(rgb, lines)
        except AI_ERRORS as error:
            warnings.append(f"AI detection failed: {error}")
        else:
            detections.extend(_hits_to_detections(hits, 0, detections, warnings))
    return _payload("image", [page], detections, warnings)


@dataclass
class _AiJob:
    index: int
    text: str
    image: Optional[Image.Image] = None
    lines: Optional[list[tuple[list[list[float]], str]]] = None


def analyze_pdf(data: bytes, categories: set[str], keywords: list[str], use_ai: bool) -> dict[str, object]:
    document = open_pdf(data)
    try:
        pages: list[Page] = []
        detections: list[Detection] = []
        jobs: list[_AiJob] = []
        matrix = fitz.Matrix(PDF_PREVIEW_ZOOM, PDF_PREVIEW_ZOOM)

        for index in range(document.page_count):
            pdf_page = document[index]
            image = _pixmap_image(pdf_page.get_pixmap(matrix=matrix, alpha=False))
            pages.append(Page(index, image.width, image.height, _preview_data_url(image)))
            page_detections, job = _detect_pdf_page(pdf_page, image, index, categories, keywords)
            detections.extend(page_detections)
            jobs.append(job)

        warnings: list[str] = []
        if _ai_allowed(use_ai, warnings):
            detections.extend(_run_pdf_ai(document, jobs, detections, warnings))
        return _payload("pdf", pages, detections, warnings)
    finally:
        document.close()


def _run_pdf_ai(
    document: fitz.Document, jobs: list[_AiJob], existing: list[Detection], warnings: list[str]
) -> list[Detection]:
    service = RedactionService()

    def work(job: _AiJob) -> Union[list[AiHit], list[Identifier], Exception]:
        try:
            if job.image is not None:
                return find_image_identifiers(job.image, job.lines or [])
            return service.identify_page(job.text)
        except AI_ERRORS as error:
            return error

    with ThreadPoolExecutor(max_workers=AI_PAGE_WORKERS) as pool:
        results = list(pool.map(work, jobs))

    found: list[Detection] = []
    for job, result in zip(jobs, results):
        if isinstance(result, Exception):
            warnings.append(f"AI detection failed on page {job.index + 1}: {result}")
        elif job.image is not None:
            found.extend(_hits_to_detections(result, job.index, existing + found, warnings))
        else:
            found.extend(
                _locate_text_identifiers(document[job.index], job.index, result, existing + found, warnings)
            )
    return found


def _detect_pdf_page(
    pdf_page: fitz.Page,
    image: Image.Image,
    index: int,
    categories: set[str],
    keywords: list[str],
) -> tuple[list[Detection], _AiJob]:
    text = pdf_page.get_text("text")
    if not text.strip():
        lines = _ocr_lines(image)
        return _detect_from_ocr(image, index, categories, keywords, lines), _AiJob(index, "", image, lines)

    detections: list[Detection] = []
    seen: set[str] = set()
    for match in find_matches(text, categories, keywords):
        needle = match.text
        if needle in seen:
            continue
        seen.add(needle)
        for rect in pdf_page.search_for(needle):
            detections.append(
                Detection(page=index, text=needle, category=match.category, box=_visible_box(pdf_page, rect))
            )
    return detections, _AiJob(index, text)


def analyze_docx(data: bytes, categories: set[str], keywords: list[str], use_ai: bool) -> dict[str, object]:
    preview = extract_paragraphs(data)
    detections: list[Detection] = []
    seen: set[str] = set()

    for text in preview:
        for match in find_matches(text, categories, keywords):
            if match.text in seen:
                continue
            seen.add(match.text)
            detections.append(Detection(page=0, text=match.text, category=match.category))

    warnings: list[str] = []
    if _ai_allowed(use_ai, warnings):
        try:
            identifiers = RedactionService().identify_page("\n".join(preview))
        except AI_ERRORS as error:
            warnings.append(f"AI detection failed: {error}")
        else:
            for identifier in identifiers:
                if identifier.text in seen:
                    continue
                seen.add(identifier.text)
                detections.append(Detection(page=0, text=identifier.text, category=identifier.category.lower()))

    payload = _payload("docx", [], detections, warnings)
    payload["paragraphs"] = preview
    return payload


def _payload(
    kind: str, pages: list[Page], detections: list[Detection], warnings: Optional[list[str]] = None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "kind": kind,
        "pages": [page.as_dict() for page in pages],
        "detections": [detection.as_dict() for detection in detections],
    }
    if warnings:
        payload["warning"] = " ".join(dict.fromkeys(warnings))
    return payload


@dataclass(frozen=True)
class Region:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float


def parse_regions(raw: list[object]) -> list[Region]:
    """Validate client-supplied boxes. Raises ValueError, KeyError or TypeError on malformed input."""
    regions: list[Region] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("A region must be an object.")
        x0, y0, x1, y1 = (float(item[key]) for key in ("x0", "y0", "x1", "y1"))
        if not all(math.isfinite(value) for value in (x0, y0, x1, y1)):
            raise ValueError("Region coordinates must be finite.")
        x0, y0, x1, y1 = (min(max(value, 0.0), 1.0) for value in (x0, y0, x1, y1))
        regions.append(Region(int(item.get("page", 0)), min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    return regions


def redact_image(data: bytes, regions: list[Region]) -> tuple[bytes, str, str]:
    image = load_image(data)
    draw = ImageDraw.Draw(image)
    for region in regions:
        draw.rectangle(
            [region.x0 * image.width, region.y0 * image.height, region.x1 * image.width, region.y1 * image.height],
            fill=(0, 0, 0),
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue(), "image/png", "png"


def _page_rect(pdf_page: fitz.Page, region: Region) -> fitz.Rect:
    """Boxes are drawn on the rotated preview. Redaction annotations live in unrotated page space."""
    bounds = pdf_page.rect
    visible = fitz.Rect(
        region.x0 * bounds.width, region.y0 * bounds.height, region.x1 * bounds.width, region.y1 * bounds.height
    )
    unrotated = visible * pdf_page.derotation_matrix
    unrotated.normalize()
    return unrotated


def redact_pdf(data: bytes, regions: list[Region]) -> tuple[bytes, str, str]:
    document = open_pdf(data)
    try:
        by_page: dict[int, list[Region]] = {}
        for region in regions:
            if 0 <= region.page < document.page_count:
                by_page.setdefault(region.page, []).append(region)

        for page_index, page_regions in by_page.items():
            pdf_page = document[page_index]
            for region in page_regions:
                pdf_page.add_redact_annot(_page_rect(pdf_page, region), fill=(0, 0, 0))
            pdf_page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS)

        document.set_metadata({})
        document.set_toc([])
        document.scrub()
        return document.tobytes(garbage=4, deflate=True), "application/pdf", "pdf"
    finally:
        document.close()


def redact_docx(data: bytes, terms: list[str]) -> tuple[bytes, str, str]:
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return redact_package(data, terms), mime, "docx"

