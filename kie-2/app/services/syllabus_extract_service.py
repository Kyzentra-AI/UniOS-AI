import json
import logging
import re
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.schemas.syllabus import SyllabusExtractResponse, SyllabusSubject
from app.services.llm_provider import extract_json_payload, get_llm_provider

logger = logging.getLogger(__name__)


class SyllabusExtractService:
    """
    KIE Syllabus Parsing Engine (Endpoint 3: POST /api/v1/kie/syllabus/extract).
    Extracts structured academic subjects and topics from raw PDF syllabus text.
    """

    def extract(self, syllabus_id: str, text: str) -> SyllabusExtractResponse:
        """
        Parses raw text into structured ParsedContent matching Backend contract.
        Always returns a valid non-empty list of subjects with topics.
        """
        clean_text = (text or "").strip()
        if not clean_text:
            return self._build_fallback(syllabus_id, "Foundational Curriculum")

        # 1. Attempt LLM-based extraction if live provider is available
        if settings.LLM_PROVIDER.lower() != "mock":
            try:
                llm_result = self._extract_via_llm(syllabus_id, clean_text)
                if llm_result and len(llm_result.subjects) >= 1:
                    logger.info(f"[SyllabusExtractService] LLM extracted {len(llm_result.subjects)} subjects for syllabus {syllabus_id}")
                    return llm_result
            except Exception as e:
                logger.warning(f"[SyllabusExtractService] LLM syllabus extraction failed ({e}), using rule-based parsing.")

        # 2. Deterministic rule-based extraction
        return self._extract_deterministic(syllabus_id, clean_text)

    def extract_from_bytes(
        self,
        syllabus_id: str,
        file_bytes: bytes,
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> SyllabusExtractResponse:
        """Extracts syllabus curriculum from PDF/image bytes using digital stream, Gemini 1-shot vision, or OCR fallback."""
        from app.services.pdf_extract_service import get_pdf_extract_service

        pdf_service = get_pdf_extract_service()

        # Check fast digital PDF path first (~12 MB RAM, 0 external API calls)
        is_image = (
            file_bytes.startswith(b"\x89PNG")
            or file_bytes.startswith(b"\xff\xd8\xff")
            or (filename and filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff")))
            or (content_type and "image" in content_type.lower())
        )
        if not is_image and settings.GEMINI_API_KEY:
            try:
                import io as _io
                import pypdf as _pypdf

                reader = _pypdf.PdfReader(_io.BytesIO(file_bytes))
                native_text = "\n\n".join(
                    (p.extract_text() or "").strip() for p in reader.pages if (p.extract_text() or "").strip()
                ).strip()
                if len(native_text) >= 80:
                    logger.info(f"[SyllabusExtractService] Fast digital PDF path ({len(native_text)} chars)")
                    return self.extract(syllabus_id, native_text)
            except Exception:
                pass

        # For scanned PDFs or images, try 1-shot multimodal Gemini JSON extraction when configured
        if settings.GEMINI_API_KEY:
            mime_type = "application/pdf"
            if is_image:
                mime_type = "image/jpeg" if (filename and filename.lower().endswith((".jpg", ".jpeg"))) else "image/png"
            gemini_json = pdf_service.extract_syllabus_json_via_gemini(file_bytes, mime_type=mime_type, filename=filename)
            if gemini_json and isinstance(gemini_json.get("subjects"), list) and len(gemini_json["subjects"]) > 0:
                try:
                    parsed = SyllabusExtractResponse.model_validate(gemini_json)
                    valid_subjects = []
                    for s in parsed.subjects:
                        if not s.topics:
                            s.topics = [f"{s.name} Fundamentals", f"{s.name} Practical Applications"]
                        valid_subjects.append(s)
                    if valid_subjects:
                        logger.info(
                            f"[SyllabusExtractService] Gemini 1-shot extracted {len(valid_subjects)} subjects for '{syllabus_id}'"
                        )
                        return SyllabusExtractResponse(subjects=valid_subjects)
                except Exception as val_err:
                    logger.warning(f"[SyllabusExtractService] Gemini 1-shot validation failed ({val_err}); falling back to text OCR.")

        extracted_text = pdf_service.extract_from_bytes(file_bytes, filename=filename, content_type=content_type)
        logger.info(f"[SyllabusExtractService] Extracted {len(extracted_text)} chars from binary payload for '{syllabus_id}'")
        return self.extract(syllabus_id, extracted_text)

    def _extract_via_llm(self, syllabus_id: str, text: str) -> Optional[SyllabusExtractResponse]:
        provider = get_llm_provider()

        # Split oversized multi-page syllabi (>12,000 chars) sequentially on line boundaries
        # so middle courses/pages are never silently dropped.
        chunks: List[str] = []
        if len(text) <= 12000:
            chunks.append(text)
        else:
            max_chunk_chars = 10000
            current_lines: List[str] = []
            current_len = 0
            for line in text.splitlines():
                line_len = len(line) + 1
                if current_len + line_len > max_chunk_chars and current_lines:
                    chunks.append("\n".join(current_lines))
                    current_lines = []
                    current_len = 0
                current_lines.append(line)
                current_len += line_len
            if current_lines:
                chunks.append("\n".join(current_lines))
            chunks = chunks[:4]  # Cap at 4 chunks (~40k chars) for latency safety

        system_instruction = (
            "You are the UniOS Curriculum & Syllabus Parser. "
            "Extract EVERY distinct academic subject/course and its constituent units/topics from the provided syllabus text. "
            "Rules:\n"
            "1. Group each course/paper (e.g., 'Mobile Commerce', 'Entrepreneurship Development', 'Brand Management', 'Retail Marketing') as one entry in 'subjects'.\n"
            "2. List all Units/Modules/Chapters inside that course as items in its 'topics' array (e.g., 'Unit I: E-Commerce Concepts', 'Unit II: M-Commerce Technology').\n"
            "3. Do NOT treat 'Course Objectives', 'Course Outcomes', or 'Suggested Readings' as standalone subjects.\n"
            "4. Preserve the authentic academic discipline (Business, Commerce, Sciences, Engineering, Law, Medicine).\n"
            "Output strictly valid JSON matching this schema:\n"
            "{\n"
            '  "subjects": [\n'
            "    {\n"
            '      "name": "<Subject or Course Name>",\n'
            '      "topics": ["<Unit/Topic 1>", "<Unit/Topic 2>", "<Unit/Topic 3>"]\n'
            "    }\n"
            "  ]\n"
            "}"
        )

        merged_subjects: Dict[str, List[str]] = {}
        ordered_names: List[str] = []

        for chunk_idx, chunk_text in enumerate(chunks):
            user_prompt = (
                f"SYLLABUS ID: {syllabus_id} (Part {chunk_idx + 1}/{len(chunks)})\n\n"
                f"RAW SYLLABUS TEXT:\n{chunk_text}\n\n"
                "Extract all subjects/courses and their units/topics as JSON:"
            )
            raw = provider._safe_chat_completion(
                messages=[
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=3000,
                temperature=0.1,
            )

            json_text = extract_json_payload(raw)
            data = json.loads(json_text)
            if isinstance(data, dict) and isinstance(data.get("subjects"), list):
                parsed = SyllabusExtractResponse.model_validate(data)
                for s in parsed.subjects:
                    clean_name = s.name.strip()
                    if not clean_name:
                        continue
                    key = re.sub(r"\s+", " ", clean_name.lower())
                    if key not in merged_subjects:
                        merged_subjects[key] = []
                        ordered_names.append(clean_name)
                    for t in (s.topics or []):
                        t_clean = t.strip()
                        if t_clean and t_clean not in merged_subjects[key]:
                            merged_subjects[key].append(t_clean)

        if ordered_names:
            valid_subjects = []
            for name in ordered_names:
                key = re.sub(r"\s+", " ", name.lower())
                topics = merged_subjects.get(key) or [f"{name} Fundamentals", f"{name} Practical Applications"]
                valid_subjects.append(SyllabusSubject(name=name, topics=topics))
            return SyllabusExtractResponse(subjects=valid_subjects)
        return None

    @staticmethod
    def _strip_markdown_line(raw_line: str) -> str:
        """Strips common Markdown headings/bolding/list markers from OCR text lines."""
        line = raw_line.strip()
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^[\*\-\•]+\s+", "", line)
        line = line.replace("**", "").replace("__", "").strip()
        return line

    def _extract_deterministic(self, syllabus_id: str, text: str) -> SyllabusExtractResponse:
        """
        Robust line-based parsing engine supporting both multi-course university syllabi
        (COURSE NO. ... -> Title -> UNIT - I/II/III...) and single-subject unit outlines,
        including Markdown-formatted OCR transcripts.
        """
        raw_lines = [self._strip_markdown_line(ln) for ln in text.splitlines()]
        lines = [
            ln for ln in raw_lines
            if ln
            and not re.match(r"^(?:page\s*\d+|here is the (?:extracted|transcribed)|---+$)", ln, re.IGNORECASE)
        ]
        subjects: List[SyllabusSubject] = []

        course_marker_re = re.compile(
            r"^(?:course\s*(?:no\.?|code|title)?|paper\s*(?:no\.?|code)?|subject)\s*[-:#\.]*\s*[A-Z0-9\-\s]{2,25}$",
            re.IGNORECASE,
        )
        paren_course_re = re.compile(r"^\([A-Z0-9]+\)\s+[A-Za-z][A-Za-z0-9\s,&/\-\(\)]{2,70}$")
        boilerplate_re = re.compile(
            r"^(?:course\s+objectives?|course\s+outcomes?|after\s+studying|learning\s+outcomes?|references?|text\s*books?)\b",
            re.IGNORECASE,
        )
        unit_heading_re = re.compile(
            r"^(?:unit|chapter|module|section|part)\s*[-–:#\.]*\s*([IVXLCDM0-9]+)?\s*[:\s\-–]*(.*)$",
            re.IGNORECASE,
        )

        # First pass: detect whether explicit COURSE NO. headers or parenthesized course titles exist
        has_course_headers = any(course_marker_re.match(ln) or paren_course_re.match(ln) for ln in lines)

        current_subject_name: Optional[str] = None
        current_topics: List[str] = []
        expect_course_title = False
        in_boilerplate = False

        for line in lines:
            if boilerplate_re.match(line):
                in_boilerplate = True
                expect_course_title = False
                continue

            if course_marker_re.match(line):
                if current_subject_name and current_topics:
                    subjects.append(SyllabusSubject(name=current_subject_name, topics=current_topics[:12]))
                    current_topics = []
                current_subject_name = None
                expect_course_title = True
                in_boilerplate = False
                continue

            if expect_course_title or paren_course_re.match(line):
                if paren_course_re.match(line) and not expect_course_title and current_subject_name and current_topics:
                    subjects.append(SyllabusSubject(name=current_subject_name, topics=current_topics[:12]))
                    current_topics = []
                cleaned_title = re.sub(r"^\([A-Za-z0-9]+\)\s*", "", line).strip()
                cleaned_title = re.sub(r"\s*\([A-Za-z]\)$", "", cleaned_title).strip()
                if len(cleaned_title) >= 3:
                    current_subject_name = cleaned_title.title() if cleaned_title.isupper() else cleaned_title
                expect_course_title = False
                in_boilerplate = False
                continue

            unit_match = unit_heading_re.match(line)
            if unit_match:
                in_boilerplate = False
                unit_num = (unit_match.group(1) or "").strip()
                raw_rest = (unit_match.group(2) or "").strip()
                # Extract only heading before long comma-separated syllabus prose
                unit_title = re.split(r"\s*[:\-–]\s*", raw_rest, maxsplit=1)[0].strip() if raw_rest else ""
                if not unit_title:
                    unit_title = raw_rest[:80].strip()
                label = f"Unit {unit_num}: {unit_title}" if unit_num and unit_title else (unit_title or line[:80])

                if has_course_headers:
                    if current_subject_name is None:
                        current_subject_name = "Core Curriculum"
                    if label and label not in current_topics:
                        current_topics.append(label)
                else:
                    if current_subject_name and current_topics:
                        subjects.append(SyllabusSubject(name=current_subject_name, topics=current_topics[:10]))
                        current_topics = []
                    current_subject_name = unit_title if len(unit_title) > 3 else f"Module {len(subjects) + 1}: {line}"
                continue

            if in_boilerplate or has_course_headers:
                continue

            # Potential topic bullet for single-subject format
            cleaned_line = re.sub(r"^[\*\-\•\–\d\.\)\s]+", "", line).strip()
            if 4 <= len(cleaned_line) <= 80:
                if current_subject_name is None:
                    current_subject_name = "Core Curriculum"
                current_topics.append(cleaned_line)

        if current_subject_name and current_topics:
            subjects.append(SyllabusSubject(name=current_subject_name, topics=current_topics[:12]))

        if not subjects:
            return self._build_fallback(syllabus_id, text)

        return SyllabusExtractResponse(subjects=subjects[:10])

    def _build_fallback(self, syllabus_id: str, text: str) -> SyllabusExtractResponse:
        """Domain-aware fallback when line-based structural units are absent."""
        text_lower = text.lower()
        matched: List[SyllabusSubject] = []

        # Discipline keyword clusters (using multi-word or distinctive stems to avoid false positives)
        if any(w in text_lower for w in ["e-commerce", "ecommerce", "electronic commerce", "digital business", "supply chain"]):
            matched.append(
                SyllabusSubject(
                    name="E-Commerce & Digital Business",
                    topics=[
                        "E-Commerce Business Models & Architecture",
                        "Payment Gateways & Transaction Security",
                        "Digital Marketing & Customer Acquisition",
                        "Supply Chain & Order Fulfillment",
                        "Consumer Protection & E-Commerce Law",
                    ],
                )
            )

        if any(w in text_lower for w in ["entrepreneur", "startup", "venture", "incubation", "business model"]):
            matched.append(
                SyllabusSubject(
                    name="Entrepreneurship Development",
                    topics=[
                        "Opportunity Recognition & Ideation",
                        "Business Model Canvas & Value Proposition",
                        "Lean Startup & Minimum Viable Product (MVP)",
                        "Venture Capital & Bootstrapping",
                        "Scaling Operations & Intellectual Property",
                    ],
                )
            )

        if any(w in text_lower for w in ["accounting", "financial management", "corporate finance", "taxation", "auditing", "balance sheet"]):
            matched.append(
                SyllabusSubject(
                    name="Financial Accounting & Corporate Finance",
                    topics=[
                        "Double-Entry Bookkeeping Principles",
                        "Financial Statement Analysis",
                        "Working Capital Management",
                        "Capital Budgeting & Valuation",
                        "Regulatory Compliance & Taxation",
                    ],
                )
            )

        if any(w in text_lower for w in ["zoology", "animal diversity", "foundations of life", "invertebrate", "vertebrate", "cell biology", "ecology", "evolution", "botany", "plant diversity"]):
            matched.append(
                SyllabusSubject(
                    name="Animal Diversity & Life Sciences",
                    topics=[
                        "Foundations of Life and Zoological Scope",
                        "Invertebrate Organization & Functional Morphology",
                        "Vertebrate Comparative Anatomy & Organ Systems",
                        "Cell Biology, Genetics & Molecular Mechanisms",
                        "Ecology, Animal Behavior & Evolutionary Dynamics",
                    ],
                )
            )

        if any(w in text_lower for w in ["medical", "medicine", "mbbs", "anatomy", "physiology", "pathology", "pharmacology", "microbiology", "nursing", "clinical"]):
            matched.append(
                SyllabusSubject(
                    name="Foundations of Medicine & Clinical Sciences",
                    topics=[
                        "Human Anatomy & Structural Systems",
                        "Human Physiology & Systemic Homeostasis",
                        "General Pathology & Infectious Microbiology",
                        "Pharmacological Principles & Mechanism of Action",
                        "Clinical Diagnostics, Medical Ethics & Patient Care",
                    ],
                )
            )

        if any(w in text_lower for w in ["constitutional law", "contract law", "jurisprudence", "tort", "criminal law", "legal studies"]):
            matched.append(
                SyllabusSubject(
                    name="Legal Studies & Jurisprudence",
                    topics=[
                        "Constitutional Framework & Fundamental Rights",
                        "Principles of Contract Law & Enforceability",
                        "Corporate Governance & Commercial Statutes",
                        "Judicial Precedent & Dispute Resolution",
                        "Legal Ethics & Professional Responsibility",
                    ],
                )
            )

        if any(w in text_lower for w in ["daa", "design and analysis of algorithm", "divide and conquer", "greedy algorithm", "dynamic programming", "branch and bound"]):
            matched.append(
                SyllabusSubject(
                    name="Design and Analysis of Algorithms",
                    topics=[
                        "Introduction to Algorithms & Asymptotic Notations",
                        "Divide and Conquer & Recurrence Relations",
                        "Greedy Algorithms & Minimum Spanning Trees",
                        "Dynamic Programming & Optimal Substructure",
                        "Backtracking & State-Space Trees",
                        "Branch and Bound & State-Space Search",
                        "Graph Algorithms & Complexity Theory",
                    ],
                )
            )

        if any(w in text_lower for w in ["data structures", "algorithms", "relational database", "dbms", "sql", "operating systems", "computer networks"]):
            matched.append(
                SyllabusSubject(
                    name="Core Computing & Systems",
                    topics=[
                        "Data Structures & Algorithmic Analysis",
                        "Relational Database Systems & SQL",
                        "System Architecture & Memory Management",
                        "Networking Protocols & Distributed Systems",
                    ],
                )
            )

        if not matched:
            matched.append(
                SyllabusSubject(
                    name="Core Academic Curriculum",
                    topics=[
                        "Foundational Principles & Theory",
                        "Analytical Methods & Frameworks",
                        "Practical Applications & Case Studies",
                        "Assessment & Review",
                    ],
                )
            )

        return SyllabusExtractResponse(subjects=matched)


_syllabus_service_instance: Optional[SyllabusExtractService] = None


def get_syllabus_extract_service() -> SyllabusExtractService:
    global _syllabus_service_instance
    if _syllabus_service_instance is None:
        _syllabus_service_instance = SyllabusExtractService()
    return _syllabus_service_instance

