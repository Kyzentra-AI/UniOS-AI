import base64
import io
import unittest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.services.pdf_extract_service import get_pdf_extract_service
from app.services.syllabus_extract_service import get_syllabus_extract_service


def create_sample_pdf_bytes(content_text: str = "") -> bytes:
    """Helper to create a minimal blank PDF in memory using pypdf."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def create_scanned_image_pdf_bytes() -> bytes:
    """Creates a multi-page scanned image-only PDF (>5 KB, zero text stream)."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (600, 200), color="white")
    d = ImageDraw.Draw(img)
    d.text((20, 40), "COURSE NO. GE -501\nMOBILE COMMERCE\nUNIT - I: E-COMMERCE CONCEPTS", fill="black")
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=(600, 200))
    c.drawImage(ImageReader(img_buf), 0, 0, width=600, height=200)
    c.save()
    return pdf_buf.getvalue()


BBA_4PAGE_OCR_TEXT = """
COURSE NO. GE -501
MOBILE COMMERCE
COURSE OBJECTIVES:
1. To acquaint the students with the Mobile Commerce concepts and environment.
UNIT - I : E-COMMERCE CONCEPTS : Anytime commerce, dimensions of e-commerce, M-commerce business models.
UNIT - II : M-COMMERCE TECHNOLOGY : Types of Mobile clients, Device location technology, GPS, WAP.
UNIT - III : WIRELESS COMMUNICATIONS TECHNOLOGY : WWAN, 2G, 3G, 4G, WLAN, WMAN, WPAN.
UNIT - IV : M-COMMERCE APPLICATIONS : Mobile financial services, advertising, inventory management.

COURSE NO. DSE - 501
(A) ENTREPRENEURSHIP DEVELOPMENT
COURSE OBJECTIVES:
2. To make the students learn the importance of Entrepreneurship.
UNIT - I: ENTREPRENEUR AND ENTREPRENEURSHIP - Understanding Concept of Entrepreneurship, Evolution, Types.
UNIT - II: FACTORS AFFECTING ENTREPRENEURIAL GROWTH - Economic, Non-Economic and Psychological factors.
UNIT - III: SMALL, MICRO, MEDIUM SCALE ENTERPRISES - Definition, Characteristics, MSMEs problems.
UNIT - IV: INSTITUTIONAL FINANCE FOR ENTREPRENEURS - Commercial Banks, IFCI, ICICI, IDBI, SIDBI.
UNIT - V: VENTURE CAPITAL FINANCING - Concept, Regulatory framework, Growth in India.

COURSE NO. DSE - 502
(B) BRAND MANAGEMENT (M)
COURSE OUTCOMES:
1. Demonstrate knowledge of the nature and processes of branding.
UNIT - I: INTRODUCTION TO BRAND MANAGEMENT - Concept of Branding, Significance, Brand Building.
UNIT - II: BRAND AWARENESS - Branding and Advertisement, AIDA Model, Brand Communication.
UNIT - III: BRAND EXTENSION - Brand Line Extension, Horizontal Extension.
UNIT - IV: BRAND PERSONALITY - Brand Positioning, Re-Positioning Strategies.
UNIT - V: BRAND EQUITY - Brand Awareness, Enhancing Brand Equity.

COURSE NO. DSE - 503
(B) RETAIL MARKETING (M)
COURSE OBJECTIVES:
1. This course introduces the role of retailing and various formats and theories.
UNIT - I : INTRODUCTION TO RETAIL MANAGEMENT : Retailing, Role, Relevance and Trends, FDI in Retailing.
UNIT - II : RETAIL FORMATS AND THEORIES : Traditional retail formats, Franchising, Retail Development.
UNIT - III : MERCHANDISE MANAGEMENT : Merchandise planning, buying, Analyzing performance.
UNIT - IV : RETAIL STORE DESIGN : Store layout, Visual Merchandising, POP Displays.
"""


class TestSyllabusOCRExtraction(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.pdf_service = get_pdf_extract_service()

    def test_json_text_mode_backward_compatibility(self):
        """Mode 1: Verify existing JSON text payload extraction works seamlessly."""
        payload = {
            "syllabus_id": "syl_text_001",
            "text": (
                "Unit 1: Foundations of Zoology and Animal Taxonomy\n"
                "- Principles of Classification\n"
                "- Invertebrate Body Plans\n"
                "Unit 2: Cell Biology and Genetics\n"
                "- Cell Organelles\n"
                "- Mendelian Inheritance\n"
            ),
        }
        resp = self.client.post("/api/v1/kie/syllabus/extract", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("subjects", data)
        self.assertGreaterEqual(len(data["subjects"]), 1)
        for s in data["subjects"]:
            self.assertTrue(len(s["name"]) > 0)
            self.assertTrue(len(s["topics"]) > 0)

    def test_json_base64_mode(self):
        """Mode 2: Verify Base64-encoded PDF in JSON payload."""
        pdf_bytes = create_sample_pdf_bytes("Sample syllabus")
        b64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")

        payload = {
            "syllabus_id": "syl_b64_001",
            "file_base64": b64_pdf,
            "filename": "biology_syllabus.pdf",
        }
        resp = self.client.post("/api/v1/kie/syllabus/extract", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("subjects", data)
        self.assertGreaterEqual(len(data["subjects"]), 1)

    def test_multipart_file_upload_pdf(self):
        """Mode 3: Verify direct multipart PDF upload to /api/v1/kie/syllabus/extract-file."""
        pdf_bytes = create_sample_pdf_bytes("Unit 1: Principles of Management\nPlanning and Organizing")

        files = {
            "file": ("business_management_syllabus.pdf", pdf_bytes, "application/pdf")
        }
        data = {"syllabus_id": "syl_upload_001"}

        resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data=data)
        self.assertEqual(resp.status_code, 200)
        result = resp.json()
        self.assertIn("subjects", result)
        self.assertGreaterEqual(len(result["subjects"]), 1)
        # Verify first subject has non-empty topics
        self.assertTrue(len(result["subjects"][0]["topics"]) >= 1)

    def test_multipart_file_upload_image_without_ocr_key_returns_422(self):
        """Mode 4a: Image upload without OCR keys returns 422 instead of fabricating fake subjects."""
        png_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")

        files = {
            "file": ("scanned_zoology_syllabus.png", png_bytes, "image/png")
        }
        data = {"syllabus_id": "syl_img_001"}

        with patch("app.services.pdf_extract_service.settings.GEMINI_API_KEY", ""), \
             patch("app.services.pdf_extract_service.settings.OCR_SPACE_API_KEY", ""), \
             patch.object(self.pdf_service, "_ocr_local_tesseract_fallback", return_value=""):
            resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data=data)
        self.assertEqual(resp.status_code, 422)
        self.assertIn("OCR", resp.json().get("detail", ""))

    def test_scanned_4page_bba_pdf_with_gemini_vision_extracts_all_courses(self):
        """Mode 4b: Scanned BBA 4-page PDF extracts all 4 courses and units via Cloud OCR (no Marketing dummy fallback)."""
        pdf_bytes = create_scanned_image_pdf_bytes()
        files = {
            "file": ("BBA_Semester_5_Marketing_Syllabus.pdf", pdf_bytes, "application/pdf")
        }
        data = {"syllabus_id": "syl_bba_scanned"}

        with patch("app.services.pdf_extract_service.settings.GEMINI_API_KEY", "test-gemini-key"), \
             patch.object(self.pdf_service, "_call_gemini_vision", return_value=BBA_4PAGE_OCR_TEXT):
            resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data=data)

        self.assertEqual(resp.status_code, 200)
        result = resp.json()
        subject_names = " | ".join(s["name"].lower() for s in result["subjects"])
        self.assertGreaterEqual(len(result["subjects"]), 4)
        self.assertIn("mobile commerce", subject_names)
        self.assertIn("entrepreneurship", subject_names)
        self.assertIn("brand management", subject_names)
        self.assertIn("retail marketing", subject_names)

    def test_scanned_pdf_without_ocr_key_returns_422_instead_of_fake_marketing(self):
        """Verify scanned PDF fails cleanly with 422 when cloud OCR keys are unset (prevents credit charge on fake subjects)."""
        pdf_bytes = create_scanned_image_pdf_bytes()
        files = {
            "file": ("BBA_Semester_5_Marketing_Syllabus.pdf", pdf_bytes, "application/pdf")
        }
        data = {"syllabus_id": "syl_bba_no_key"}

        with patch("app.services.pdf_extract_service.settings.GEMINI_API_KEY", ""), \
             patch("app.services.pdf_extract_service.settings.OCR_SPACE_API_KEY", ""), \
             patch.object(self.pdf_service, "_ocr_local_tesseract_fallback", return_value=""):
            resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data=data)

        self.assertEqual(resp.status_code, 422)
        self.assertIn("GEMINI_API_KEY", resp.json().get("detail", ""))

    def test_deterministic_parser_groups_multi_course_bba_syllabus(self):
        """Verify deterministic fallback cleanly parses COURSE NO. headers + UNIT topics without COURSE OBJECTIVES."""
        svc = get_syllabus_extract_service()
        parsed = svc._extract_deterministic("syl_det_bba", BBA_4PAGE_OCR_TEXT)
        self.assertEqual(len(parsed.subjects), 4)
        names = [s.name.lower() for s in parsed.subjects]
        self.assertEqual(names, ["mobile commerce", "entrepreneurship development", "brand management", "retail marketing"])
        self.assertEqual(len(parsed.subjects[0].topics), 4)
        self.assertEqual(len(parsed.subjects[1].topics), 5)

    def test_deterministic_parser_handles_markdown_ocr_output(self):
        """Verify Markdown-decorated OCR text (### Page 1, **COURSE NO.**, **UNIT - I**) still parses cleanly."""
        svc = get_syllabus_extract_service()
        md_text = """
### Page 1
**COURSE NO. GE -501**
**MOBILE COMMERCE**
**UNIT - I : E-COMMERCE CONCEPTS :** Anytime commerce
**UNIT - II : M-COMMERCE TECHNOLOGY :** GPS, WAP

### Page 2
**(B) BRAND MANAGEMENT (M)**
**UNIT - I: INTRODUCTION TO BRAND MANAGEMENT** - Concept
**UNIT - II: BRAND AWARENESS** - AIDA Model
"""
        parsed = svc._extract_deterministic("syl_md_bba", md_text)
        names = [s.name.lower() for s in parsed.subjects]
        self.assertEqual(names, ["mobile commerce", "brand management"])
        self.assertEqual(len(parsed.subjects[0].topics), 2)
        self.assertEqual(len(parsed.subjects[1].topics), 2)

    def test_gemini_one_shot_json_extracts_scanned_pdf_even_in_mock_llm_mode(self):
        """Verify Gemini 1-shot multimodal JSON extracts full scanned PDF even when LLM_PROVIDER=mock."""
        pdf_bytes = create_scanned_image_pdf_bytes()
        files = {
            "file": ("BBA_Semester_5_Marketing_Syllabus.pdf", pdf_bytes, "application/pdf")
        }
        data = {"syllabus_id": "syl_oneshot"}
        gemini_payload = {
            "subjects": [
                {"name": "Mobile Commerce", "topics": ["Unit I: E-Commerce Concepts", "Unit II: M-Commerce Technology"]},
                {"name": "Entrepreneurship Development", "topics": ["Unit I: Entrepreneur and Entrepreneurship"]},
                {"name": "Brand Management", "topics": ["Unit I: Introduction to Brand Management"]},
                {"name": "Retail Marketing", "topics": ["Unit I: Introduction to Retail Management"]},
            ]
        }

        with patch("app.services.syllabus_extract_service.settings.GEMINI_API_KEY", "test-gemini-key"), \
             patch("app.services.syllabus_extract_service.settings.LLM_PROVIDER", "mock"), \
             patch.object(self.pdf_service, "extract_syllabus_json_via_gemini", return_value=gemini_payload):
            resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data=data)

        self.assertEqual(resp.status_code, 200)
        result = resp.json()
        self.assertEqual(len(result["subjects"]), 4)
        self.assertEqual(result["subjects"][0]["name"], "Mobile Commerce")

    def test_scanned_pdf_with_page_number_noise_returns_422_when_ocr_fails(self):
        """Verify scanned PDF with only 1-2 char page number ('4') does NOT fall back to fake 200 OK when OCR fails."""
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image

        img = Image.new("RGB", (600, 200), color="white")
        img_buf = io.BytesIO()
        img.save(img_buf, format="PNG")
        img_buf.seek(0)
        pdf_buf = io.BytesIO()
        c = canvas.Canvas(pdf_buf, pagesize=(600, 200))
        c.drawImage(ImageReader(img_buf), 0, 0, width=600, height=200)
        c.drawString(300, 10, "4")
        c.save()

        files = {"file": ("BBA_Semester_5_Marketing_Syllabus.pdf", pdf_buf.getvalue(), "application/pdf")}
        with patch("app.services.pdf_extract_service.settings.GEMINI_API_KEY", ""), \
             patch("app.services.pdf_extract_service.settings.OCR_SPACE_API_KEY", ""), \
             patch.object(self.pdf_service, "_ocr_local_tesseract_fallback", return_value=""):
            resp = self.client.post("/api/v1/kie/syllabus/extract-file", files=files, data={"syllabus_id": "syl_noise"})
        self.assertEqual(resp.status_code, 422)

    def test_gemini_client_rotates_past_404_model(self):
        """Verify Gemini REST client discovers active Flash models in priority order (full before lite) if primary 404s."""
        from app.services import gemini_client

        gemini_client._cached_discovered_models = None
        resp_404 = MagicMock(status_code=404, text="model not found")
        resp_models = MagicMock(
            status_code=200,
            json=lambda: {
                "models": [
                    {"name": "models/gemini-2.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                ]
            },
        )
        resp_models.raise_for_status = lambda: None
        resp_200 = MagicMock(
            status_code=200,
            json=lambda: {"candidates": [{"content": {"parts": [{"text": "COURSE NO. GE-501\nMOBILE COMMERCE"}]}}]},
        )
        resp_200.raise_for_status = lambda: None

        with patch("app.services.gemini_client.settings.GEMINI_API_KEY", "test-key"), \
             patch("app.services.gemini_client.httpx.Client") as mock_client_cls:
            client_inst = mock_client_cls.return_value.__enter__.return_value
            client_inst.post.side_effect = [resp_404, resp_200]
            client_inst.get.return_value = resp_models

            out = gemini_client.call_gemini_generate_content(parts=[{"text": "hi"}])

        # Verify gemini-3.8-flash (sorted first by priority) was called directly after primary 404, before -lite
        second_called_url = client_inst.post.call_args_list[1][0][0]
        self.assertIn("gemini-3.8-flash", second_called_url)
        self.assertEqual(out, "COURSE NO. GE-501\nMOBILE COMMERCE")

    def test_get_route_guidance(self):
        """Verify GET /api/v1/kie/syllabus/extract returns integration guidance."""
        resp = self.client.get("/api/v1/kie/syllabus/extract")
        self.assertEqual(resp.status_code, 200)
        info = resp.json()
        self.assertEqual(info["status"], "ready")
        self.assertIn("endpoints", info)
        self.assertIn("json_payload", info["endpoints"])
        self.assertIn("multipart_file_upload", info["endpoints"])
        self.assertIn("response_contract", info)


if __name__ == "__main__":
    unittest.main()
