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


class SyllabusOCRExtractionError(Exception):
    """Raised when a scanned PDF or image yields no extractable text and OCR is unavailable or failed."""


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
        has_embedded_images = False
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
                    if not has_embedded_images and len(getattr(page, "images", [])) > 0:
                        has_embedded_images = True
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
        logger.info(
            f"[PDFExtractService] Minimal text found ({len(combined_text)} chars, "
            f"embedded_images={has_embedded_images}). Attempting Cloud Vision / OCR..."
        )
        ocr_text = self._ocr_cloud_vision(pdf_bytes, mime_type="application/pdf", filename=filename)
        if ocr_text and len(ocr_text.strip()) >= 30:
            logger.info(f"[PDFExtractService] OCR extraction succeeded ({len(ocr_text)} chars)")
            return ocr_text.strip()

        # Only return partial native text if substantial (>= 25 chars); ignore 1-2 digit page number noise ("4").
        if combined_text and len(combined_text) >= 25:
            return combined_text

        # Never fabricate fake subjects from filename for scanned/image PDFs when OCR fails or is unconfigured.
        is_scanned_document = has_embedded_images or len(pdf_bytes) > 4096
        if is_scanned_document:
            missing_keys = not settings.GEMINI_API_KEY and not settings.OCR_SPACE_API_KEY
            reason = (
                "Scanned/image-based PDF detected, but cloud OCR is not configured "
                "(set GEMINI_API_KEY or OCR_SPACE_API_KEY on KIE-2)."
                if missing_keys
                else f"Could not extract readable text from scanned PDF '{filename or 'document.pdf'}' via OCR."
            )
            logger.error(f"[PDFExtractService] {reason}")
            raise SyllabusOCRExtractionError(reason)

        # Tiny blank PDF without embedded images (e.g., synthetic empty container)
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
                if gemini_text and len(gemini_text.strip()) >= 30:
                    return gemini_text.strip()
            except Exception as g_err:
                logger.warning(f"[PDFExtractService] Gemini Vision OCR failed: {g_err}")

        # 2. OCR.space REST API
        if settings.OCR_SPACE_API_KEY:
            try:
                ocr_space_text = self._call_ocr_space(file_bytes, filename or "syllabus.pdf")
                if ocr_space_text and len(ocr_space_text.strip()) >= 30:
                    return ocr_space_text.strip()
            except Exception as ocr_err:
                logger.warning(f"[PDFExtractService] OCR.space API failed: {ocr_err}")

        # 3. Best-effort local Tesseract fallback (safe import)
        try:
            return self._ocr_local_tesseract_fallback(file_bytes, mime_type=mime_type)
        except Exception as local_err:
            logger.debug(f"[PDFExtractService] Local Tesseract unavailable or failed: {local_err}")

        return ""

    def extract_syllabus_json_via_gemini(
        self, file_bytes: bytes, mime_type: str = "application/pdf", filename: Optional[str] = None
    ) -> Optional[dict]:
        """
        Single-shot multimodal syllabus extraction via Gemini Flash.
        Reads all pages directly via inline_data and outputs structured JSON subjects/topics,
        eliminating double LLM hops and Groq token limits.
        """
        if not settings.GEMINI_API_KEY or not file_bytes:
            return None

        import json
        from app.services.gemini_client import call_gemini_generate_content
        from app.services.llm_provider import extract_json_payload

        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        parts = [
            {
                "text": (
                    "You are the UniOS Curriculum & Syllabus Parser. Read EVERY page of this document carefully "
                    "and extract ALL distinct academic courses/subjects and their constituent units/topics.\n"
                    "Rules:\n"
                    "1. Each Course/Paper (e.g. 'Mobile Commerce', 'Entrepreneurship Development', 'Brand Management', 'Retail Marketing') must be a separate entry in 'subjects'.\n"
                    "2. Each course's 'topics' list must contain its Units/Modules/Chapters (e.g. 'Unit I: E-Commerce Concepts', 'Unit II: M-Commerce Technology').\n"
                    "3. Do NOT include 'Course Objectives' or 'Course Outcomes' as standalone subjects.\n"
                    "4. Do NOT skip middle or trailing pages.\n"
                    'Return strictly valid JSON: {"subjects": [{"name": "<Course Name>", "topics": ["<Unit/Topic 1>", "..."]}]}'
                )
            },
            {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": b64_data,
                }
            },
        ]
        raw = call_gemini_generate_content(
            parts=parts,
            temperature=0.1,
            max_output_tokens=8192,
            timeout=60.0,
            response_mime_type="application/json",
        )
        if not raw:
            return None
        try:
            cleaned = extract_json_payload(raw)
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and isinstance(parsed.get("subjects"), list) and len(parsed["subjects"]) > 0:
                return parsed
        except Exception as parse_err:
            logger.warning(f"[PDFExtractService] Gemini structured JSON parse fallback for '{filename}': {parse_err}")
        return None

    def _call_gemini_vision(self, file_bytes: bytes, mime_type: str) -> str:
        """Streams document directly to Google Gemini Flash API (Zero local server RAM spike)."""
        from app.services.gemini_client import call_gemini_generate_content

        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        parts = [
            {
                "text": (
                    "Transcribe and extract all academic syllabus content from EVERY page of this document as plain text. "
                    "Do NOT wrap text in markdown bolding (**) or ### headings. "
                    "Preserve every Course Code/Number, Subject/Course Name, Unit/Module headings, and topic details. "
                    "Do not summarize or skip any pages or courses."
                )
            },
            {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": b64_data,
                }
            },
        ]
        return call_gemini_generate_content(parts=parts, temperature=0.1, max_output_tokens=8192, timeout=60.0) or ""

    def _post_ocr_space_chunk(self, chunk_bytes: bytes, filename: str) -> str:
        import httpx

        url = "https://api.ocr.space/parse/image"
        headers = {"apikey": settings.OCR_SPACE_API_KEY}
        files = {"file": (filename, chunk_bytes)}
        data = {"isOverlayRequired": False, "detectOrientation": True, "scale": True, "OCREngine": 2}

        with httpx.Client(timeout=45.0) as client:
            resp = client.post(url, files=files, data=data, headers=headers)
            resp.raise_for_status()
            result = resp.json()
            if result.get("IsErroredOnProcessing"):
                logger.warning(f"[PDFExtractService] OCR.space processing warning: {result.get('ErrorMessage')}")
            parsed_results = result.get("ParsedResults", [])
            text_pieces = [p.get("ParsedText", "") for p in parsed_results if p.get("ParsedText")]
            return "\n\n".join(text_pieces).strip()

    def _call_ocr_space(self, file_bytes: bytes, filename: str) -> str:
        """Sends document to OCR.space REST API (< 5 MB RAM), splitting >3-page or >950KB PDFs into page chunks."""
        is_pdf = file_bytes.startswith(b"%PDF") or filename.lower().endswith(".pdf")
        if is_pdf:
            try:
                import pypdf

                reader = pypdf.PdfReader(io.BytesIO(file_bytes))
                total_pages = len(reader.pages)
                # OCR.space free tier enforces max 3 pages and 1 MB per request
                if total_pages > 3 or len(file_bytes) > 950_000:
                    chunk_texts = []
                    for page_idx in range(total_pages):
                        writer = pypdf.PdfWriter()
                        writer.add_page(reader.pages[page_idx])
                        buf = io.BytesIO()
                        writer.write(buf)
                        single_page_bytes = buf.getvalue()
                        if len(single_page_bytes) > 980_000:
                            logger.warning(
                                f"[PDFExtractService] Page {page_idx + 1} ({len(single_page_bytes)} bytes) exceeds OCR.space 1 MB free limit."
                            )
                            continue
                        page_txt = self._post_ocr_space_chunk(single_page_bytes, f"page_{page_idx + 1}.pdf")
                        if page_txt:
                            chunk_texts.append(page_txt)
                    return "\n\n".join(chunk_texts).strip()
            except Exception as split_err:
                logger.warning(f"[PDFExtractService] Failed splitting PDF for OCR.space: {split_err}")

        return self._post_ocr_space_chunk(file_bytes, filename)

    def _ocr_local_tesseract_fallback(self, file_bytes: bytes, mime_type: str = "application/pdf") -> str:
        """Lightweight local Tesseract fallback for environments where installed."""
        try:
            from PIL import Image
            import pytesseract

            if mime_type.startswith("image/"):
                pil_img = Image.open(io.BytesIO(file_bytes))
                return (pytesseract.image_to_string(pil_img) or "").strip()

            import pypdf

            ocr_results = []
            reader = pypdf.PdfReader(io.BytesIO(file_bytes))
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
        if cloud_text and len(cloud_text.strip()) >= 20:
            logger.info(f"[PDFExtractService] Image OCR extracted {len(cloud_text)} chars")
            return cloud_text.strip()

        missing_keys = not settings.GEMINI_API_KEY and not settings.OCR_SPACE_API_KEY
        reason = (
            "Image syllabus uploaded, but cloud OCR is not configured (set GEMINI_API_KEY or OCR_SPACE_API_KEY on KIE-2)."
            if missing_keys
            else f"Could not extract readable text from image '{filename or 'image'}' via OCR."
        )
        raise SyllabusOCRExtractionError(reason)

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
