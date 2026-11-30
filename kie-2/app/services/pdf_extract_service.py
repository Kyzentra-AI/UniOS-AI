"""
UniOS PDF & Low-RAM Cloud Vision Extraction Service
Extracts text from digital PDFs, scanned/image-based PDFs, and syllabus images.
Designed for memory-constrained cloud environments (< 500 MB free RAM):
  1. Direct text stream extraction via pypdf (fast, lossless for digital PDFs, ~12 MB RAM).
  2. Cloud vision OCR fallback via Google Gemini Flash Free Tier (1,500 req/day, < 10 MB RAM).
  3. Cloud OCR fallback via OCR.space API (< 5 MB RAM).
  4. Best-effort local OCR fallback if Tesseract is available.
  5. Remote URL download extraction via httpx.
"""

import base64
import io
import logging
import re
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)


class PDFExtractService:
    """Service for extracting plain text from PDF documents and images with low-RAM cloud OCR fallback."""

    def extract_text_from_pdf_bytes(
        self, pdf_bytes: bytes, filename: Optional[str] = None
    ) -> str:
        """
        Extracts text from PDF bytes.
        First attempts native text stream extraction (pypdf, uses ~12 MB RAM).
        If the PDF contains negligible text (< 80 chars), attempts Cloud Vision / OCR.
        """
        if not pdf_bytes:
            return ""

        extracted_text_parts = []
        total_pages = 0
        try:
            import pypdf

            reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
            total_pages = len(reader.pages)
            logger.info(f"[PDFExtractService] Reading PDF ({total_pages} pages, {len(pdf_bytes)} bytes)")

            for page_num, page in enumerate(reader.pages):
                try:
                    page_text = page.extract_text() or ""
                    if page_text.strip():
                        extracted_text_parts.append(page_text.strip())
                except Exception as p_err:
                    logger.debug(f"[PDFExtractService] Page {page_num} text extraction error: {p_err}")

        except Exception as pdf_err:
            logger.warning(f"[PDFExtractService] Failed to parse PDF with pypdf: {pdf_err}")

        combined_text = "\n\n".join(extracted_text_parts).strip()

        # If digital text extraction extracted sufficient content (>= 80 chars), return it directly
        if len(combined_text) >= 80:
            logger.info(f"[PDFExtractService] Digital text extraction succeeded ({len(combined_text)} chars from {total_pages} pages)")
            return combined_text

        # If text is minimal or 0, the PDF is likely scanned / image-based. Run Cloud Vision / OCR.
        logger.info(f"[PDFExtractService] Minimal text found ({len(combined_text)} chars). Attempting Cloud Vision / OCR...")
        ocr_text = self._ocr_cloud_vision(pdf_bytes, mime_type="application/pdf", filename=filename)
        if ocr_text and len(ocr_text.strip()) >= 50:
            logger.info(f"[PDFExtractService] OCR extraction succeeded ({len(ocr_text)} chars)")
            return ocr_text.strip()

        if combined_text:
            return combined_text

        # If completely empty, return filename context so downstream domain fallbacks can infer
        clean_name = re.sub(r"\.[a-zA-Z0-9]+$", "", filename or "").replace("_", " ").replace("-", " ")
        logger.warning(f"[PDFExtractService] Zero text extracted via native or OCR for '{filename}'")
        return f"Syllabus Document: {clean_name}" if clean_name else ""

    def _ocr_cloud_vision(
        self, file_bytes: bytes, mime_type: str = "application/pdf", filename: Optional[str] = None
    ) -> str:
        """
        Low-RAM OCR strategy:
        1. Calls Google Gemini Flash API if GEMINI_API_KEY is configured (1,500 req/day free, < 10 MB RAM).
        2. Calls OCR.space free REST API if OCR_SPACE_API_KEY is configured.
        3. Attempts local pytesseract only if present in environment (guarded against crash).
        """
        # 1. Google Gemini Flash (Multimodal OCR)
        if settings.GEMINI_API_KEY:
            try:
                gemini_text = self._call_gemini_vision(file_bytes, mime_type)
                if gemini_text and len(gemini_text.strip()) >= 50:
                    return gemini_text.strip()
            except Exception as g_err:
                logger.warning(f"[PDFExtractService] Gemini Vision OCR failed: {g_err}")

        # 2. OCR.space REST API
        if settings.OCR_SPACE_API_KEY:
            try:
                ocr_space_text = self._call_ocr_space(file_bytes, filename or "syllabus.pdf")
                if ocr_space_text and len(ocr_space_text.strip()) >= 50:
                    return ocr_space_text.strip()
            except Exception as ocr_err:
                logger.warning(f"[PDFExtractService] OCR.space API failed: {ocr_err}")

        # 3. Best-effort local Tesseract fallback (safe import)
        try:
            return self._ocr_local_tesseract_fallback(file_bytes)
        except Exception as local_err:
            logger.debug(f"[PDFExtractService] Local Tesseract unavailable or failed: {local_err}")

        return ""

    def _call_gemini_vision(self, file_bytes: bytes, mime_type: str) -> str:
        """Streams document directly to Google Gemini Flash API (Zero local server RAM spike)."""
        import httpx

        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={settings.GEMINI_API_KEY}"
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Transcribe and extract all academic syllabus content from this document. "
                                "Output the full course names, subject titles, modules, units, and topic outlines. "
                                "Keep original terminology accurately."
                            )
                        },
                        {
                            "inline_data": {
                                "mime_type": mime_type,
                                "data": b64_data,
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 4096,
            },
        }

        with httpx.Client(timeout=45.0) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                return "".join([p.get("text", "") for p in parts if "text" in p])
        return ""

    def _call_ocr_space(self, file_bytes: bytes, filename: str) -> str:
        """Sends document to OCR.space REST API (< 5 MB RAM)."""
        import httpx

        url = "https://api.ocr.space/parse/image"
        headers = {"apikey": settings.OCR_SPACE_API_KEY}
        files = {"file": (filename, file_bytes)}
        data = {"isOverlayRequired": False, "detectOrientation": True, "scale": True}

        with httpx.Client(timeout=45.0) as client:
            resp = client.post(url, files=files, data=data, headers=headers)
            resp.raise_for_status()
            result = resp.json()
            parsed_results = result.get("ParsedResults", [])
            text_pieces = [p.get("ParsedText", "") for p in parsed_results if p.get("ParsedText")]
            return "\n\n".join(text_pieces).strip()

    def _ocr_local_tesseract_fallback(self, pdf_bytes: bytes) -> str:
        """Lightweight local Tesseract fallback for environments where installed."""
        try:
            import pypdf
            from PIL import Image
            import pytesseract

            ocr_results = []
            reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
            for page in reader.pages:
                images = getattr(page, "images", [])
                for img in images:
                    try:
                        pil_img = Image.open(io.BytesIO(img.data))
                        text = pytesseract.image_to_string(pil_img)
                        if text and text.strip():
                            ocr_results.append(text.strip())
                    except Exception:
                        pass
            return "\n\n".join(ocr_results).strip()
        except Exception:
            return ""

    def extract_text_from_image_bytes(
        self, image_bytes: bytes, filename: Optional[str] = None
    ) -> str:
        """Performs OCR on raw image bytes (PNG, JPG, JPEG) using cloud vision or fallback."""
        if not image_bytes:
            return ""

        mime_type = "image/png"
        if filename and filename.lower().endswith((".jpg", ".jpeg")):
            mime_type = "image/jpeg"

        cloud_text = self._ocr_cloud_vision(image_bytes, mime_type=mime_type, filename=filename)
        if cloud_text and len(cloud_text.strip()) >= 30:
            logger.info(f"[PDFExtractService] Image OCR extracted {len(cloud_text)} chars")
            return cloud_text.strip()

        clean_name = re.sub(r"\.[a-zA-Z0-9]+$", "", filename or "").replace("_", " ").replace("-", " ")
        return f"Syllabus Image Document: {clean_name}" if clean_name else ""

    def extract_text_from_base64(
        self, base64_str: str, filename: Optional[str] = None
    ) -> str:
        """Decodes base64 string and extracts text based on file signature."""
        if not base64_str:
            return ""

        # Strip data URL prefix if present (e.g. 'data:application/pdf;base64,JVBERi...')
        if "," in base64_str and ";base64" in base64_str:
            base64_str = base64_str.split(",", 1)[1]

        try:
            file_bytes = base64.b64decode(base64_str.strip())
        except Exception as b64_err:
            logger.error(f"[PDFExtractService] Invalid Base64 payload: {b64_err}")
            return ""

        return self.extract_from_bytes(file_bytes, filename=filename)

    def extract_from_url(self, url: str, filename: Optional[str] = None) -> str:
        """Downloads document from public / pre-signed URL and extracts text."""
        if not url:
            return ""

        try:
            import httpx

            logger.info(f"[PDFExtractService] Downloading syllabus from URL: {url[:80]}...")
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                resp = client.get(url)
                resp.raise_for_status()
                file_bytes = resp.content

            target_filename = filename or url.split("?")[0].split("/")[-1]
            return self.extract_from_bytes(file_bytes, filename=target_filename)
        except Exception as dl_err:
            logger.error(f"[PDFExtractService] Failed to download document from URL: {dl_err}")
            return ""

    def extract_from_bytes(
        self, file_bytes: bytes, filename: Optional[str] = None, content_type: Optional[str] = None
    ) -> str:
        """Routes file bytes to PDF or image extractor based on magic header / filename."""
        if not file_bytes:
            return ""

        # PDF magic bytes: %PDF-
        if file_bytes.startswith(b"%PDF") or (filename and filename.lower().endswith(".pdf")) or (content_type and "pdf" in content_type.lower()):
            return self.extract_text_from_pdf_bytes(file_bytes, filename=filename)

        # Image magic bytes or extensions
        is_image = (
            file_bytes.startswith(b"\x89PNG")
            or file_bytes.startswith(b"\xff\xd8\xff")  # JPEG
            or file_bytes.startswith(b"GIF")
            or (filename and any(filename.lower().endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"]))
            or (content_type and "image" in content_type.lower())
        )
        if is_image:
            return self.extract_text_from_image_bytes(file_bytes, filename=filename)

        # Attempt UTF-8 plain text decode fallback
        try:
            decoded = file_bytes.decode("utf-8")
            if len(decoded.strip()) >= 20:
                return decoded.strip()
        except Exception:
            pass

        return self.extract_text_from_pdf_bytes(file_bytes, filename=filename)


_pdf_service_instance: Optional[PDFExtractService] = None


def get_pdf_extract_service() -> PDFExtractService:
    global _pdf_service_instance
    if _pdf_service_instance is None:
        _pdf_service_instance = PDFExtractService()
    return _pdf_service_instance
