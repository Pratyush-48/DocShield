import fitz
from PIL import Image

from .docx_tools import extract_paragraphs
from .processors import PDF_PREVIEW_ZOOM, _ocr_lines, _pixmap_image, load_image, open_pdf
from .redaction_service import DocumentNeedsReviewError, count_real_words


def _ocr_text(image: Image.Image) -> str:
    return "\n".join(text for _box, text in _ocr_lines(image) if text)


def _pdf_pages(data: bytes) -> list[str]:
    document = open_pdf(data)
    try:
        matrix = fitz.Matrix(PDF_PREVIEW_ZOOM, PDF_PREVIEW_ZOOM)
        pages: list[str] = []
        for pdf_page in document:
            text = pdf_page.get_text("text")
            if count_real_words(text) == 0:
                text = _ocr_text(_pixmap_image(pdf_page.get_pixmap(matrix=matrix, alpha=False)))
            pages.append(text)
        return pages
    finally:
        document.close()


def _docx_pages(data: bytes) -> list[str]:
    return ["\n".join(extract_paragraphs(data))]


def _image_pages(data: bytes) -> list[str]:
    return [_ocr_text(load_image(data))]


def extract_pages(data: bytes, kind: str) -> list[str]:
    extractors = {"pdf": _pdf_pages, "docx": _docx_pages, "image": _image_pages}
    pages = extractors[kind](data)
    if not any(count_real_words(page) for page in pages):
        raise DocumentNeedsReviewError("No readable text could be extracted.")
    return pages
