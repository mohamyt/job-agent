"""Local text extraction for PDFs used by the applier.

Text extraction and OCR stay on this machine. Callers must exclude sensitive
identity and residence documents before passing a path here.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path

logger = logging.getLogger(__name__)
_OCR_ENGINE = None


def extract_pdf_text(path: str | Path, *, max_chars: int = 12000, max_pages: int = 12) -> str:
    """Extract embedded text, falling back to local RapidOCR for scanned pages."""
    path = Path(path)
    extracted = ""
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = reader.pages[:max_pages]
        extracted = "\n".join((page.extract_text() or "") for page in pages).strip()
    except Exception:
        logger.exception("PDF text extraction failed for %s", path.name)

    if len(extracted) >= 120:
        return extracted[:max_chars]

    try:
        import pymupdf
        from PIL import Image
        from rapidocr import RapidOCR

        global _OCR_ENGINE
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        doc = pymupdf.open(str(path))
        chunks = []
        try:
            for page in doc[:max_pages]:
                pixmap = page.get_pixmap(dpi=180, alpha=False)
                image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                result = _OCR_ENGINE(image)
                recognized = getattr(result, "txts", None)
                if recognized:
                    chunks.append("\n".join(str(line) for line in recognized if line))
                if sum(map(len, chunks)) >= max_chars:
                    break
        finally:
            doc.close()
        ocr_text = "\n".join(chunks).strip()
        if len(ocr_text) > len(extracted):
            extracted = ocr_text
    except Exception:
        logger.exception("Local PDF OCR failed for %s", path.name)
    return extracted[:max_chars]
