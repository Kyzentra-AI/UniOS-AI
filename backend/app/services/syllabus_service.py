import hashlib
import logging
from fastapi import HTTPException
from pydantic import ValidationError
from app.core.supabase import supabase_admin
from app.services.pdf_service import extract_text_from_pdf
from app.services.kie_service import kie_service
from app.services.storage_service import StorageService
from app.schemas.billing import CreditOperation
from app.schemas.syllabus import ParsedContent
from app.services.billing.billing_guard import billing_guard

logger = logging.getLogger(__name__)

MIN_DIGITAL_PDF_TEXT_CHARS = 50


def _is_image_file(file_bytes: bytes, file_name: str, file_type: str) -> bool:
    """Detects PNG/JPEG inputs via content-type, extension, or magic bytes."""
    lowered_name = (file_name or "").lower()
    lowered_type = (file_type or "").lower()
    if lowered_type.startswith("image/") or lowered_name.endswith((".png", ".jpg", ".jpeg")):
        return True
    return file_bytes.startswith(b"\x89PNG\r\n\x1a\n") or file_bytes.startswith(b"\xff\xd8\xff")


class SyllabusService:
    @staticmethod
    def _save_failure(syllabus_id: str, error_message: str) -> None:
        supabase_admin.table("syllabus_documents").update({
            "status": "FAILED",
            "error_message": error_message,
        }).eq("id", syllabus_id).execute()

    @staticmethod
    def _save_success(
        syllabus_id: str,
        validated_content: ParsedContent,
        file_hash: str | None = None,
    ) -> None:
        payload = {
            "parsed_content": validated_content.model_dump(),
            "status": "WAITING_FOR_CONFIRMATION",
            "error_message": None,
        }
        if file_hash:
            payload["file_hash"] = file_hash
        supabase_admin.table("syllabus_documents").update(payload).eq("id", syllabus_id).execute()

    @staticmethod
    def _finalize_and_charge(
        syllabus_id: str,
        learner_id: str | None,
        parsed_data: dict | None,
        file_hash: str | None = None,
    ) -> None:
        """
        Validates extracted syllabus content first and charges LEARN credits only
        after valid subjects are produced, protecting free users from losing credits
        on unprocessable files.
        """
        if not parsed_data:
            raise ValueError(
                "Could not extract syllabus structure from the file. "
                "Please upload a clearer PDF or image, or update the file URL."
            )

        validated_content = ParsedContent(**parsed_data)
        if not validated_content.subjects:
            raise ValueError(
                "No subjects or topics could be identified in this syllabus. "
                "Please upload a clearer syllabus document."
            )

        ledger_id = (
            billing_guard.authorize_and_consume(
                learner_id=learner_id,
                operation=CreditOperation.SYLLABUS_ANALYSIS,
                reference_id=syllabus_id,
            )
            if learner_id
            else None
        )
        try:
            SyllabusService._save_success(syllabus_id, validated_content, file_hash)
        except Exception:
            if learner_id:
                billing_guard.refund(
                    ledger_id,
                    learner_id=learner_id,
                    operation=CreditOperation.SYLLABUS_ANALYSIS,
                )
            raise

    @staticmethod
    def _handle_processing_error(syllabus_id: str, exc: Exception) -> None:
        if isinstance(exc, HTTPException):
            msg = str(exc.detail)
        elif isinstance(exc, ValidationError):
            logger.error(f"Validation error for syllabus {syllabus_id}: {exc}")
            msg = "Extracted syllabus format was incomplete. Please try re-uploading a clearer file."
        elif isinstance(exc, ValueError):
            msg = str(exc)
        else:
            logger.error(f"Error processing syllabus {syllabus_id}: {exc}")
            msg = "Failed to process syllabus due to an extraction error. Please re-upload or try again."
        SyllabusService._save_failure(syllabus_id, msg)

    @staticmethod
    async def process_syllabus_background(
        syllabus_id: str,
        file_bytes: bytes,
        file_hash: str | None = None,
        file_name: str | None = None,
        file_type: str | None = None,
    ):
        try:
            sha256_hash = file_hash or hashlib.sha256(file_bytes).hexdigest()

            doc_res = (
                supabase_admin.table("syllabus_documents")
                .select("learner_id, file_name, file_type")
                .eq("id", syllabus_id)
                .execute()
            )
            doc_row = doc_res.data[0] if doc_res.data else {}
            learner_id = doc_row.get("learner_id")
            resolved_name = file_name or doc_row.get("file_name") or "syllabus.pdf"
            resolved_type = file_type or doc_row.get("file_type") or "application/pdf"

            if learner_id:
                cached = (
                    supabase_admin.table("syllabus_documents")
                    .select("parsed_content")
                    .eq("learner_id", learner_id)
                    .eq("file_hash", sha256_hash)
                    .neq("id", syllabus_id)
                    .not_.is_("parsed_content", "null")
                    .order("created_at", desc=True)
                    .limit(1)
                    .execute()
                )
                if cached.data and cached.data[0].get("parsed_content"):
                    cached_content = ParsedContent(**cached.data[0]["parsed_content"])
                    SyllabusService._save_success(syllabus_id, cached_content, sha256_hash)
                    logger.info(f"Reused cached parsed syllabus for hash {sha256_hash}")
                    return

            if _is_image_file(file_bytes, resolved_name, resolved_type):
                parsed_data = await kie_service.extract_syllabus_file(
                    syllabus_id, file_bytes, resolved_name, resolved_type
                )
            else:
                try:
                    text = extract_text_from_pdf(file_bytes)
                except Exception as pdf_exc:
                    logger.warning(f"pypdf extraction failed for {syllabus_id}, falling back to OCR: {pdf_exc}")
                    text = ""

                if len((text or "").strip()) >= MIN_DIGITAL_PDF_TEXT_CHARS:
                    parsed_data = await kie_service.extract_syllabus(syllabus_id, text)
                else:
                    logger.info(
                        f"Syllabus {syllabus_id} appears scanned/image-based ({len((text or '').strip())} chars); routing to KIE-2 OCR"
                    )
                    parsed_data = await kie_service.extract_syllabus_file(
                        syllabus_id, file_bytes, resolved_name, resolved_type or "application/pdf"
                    )

            SyllabusService._finalize_and_charge(syllabus_id, learner_id, parsed_data, sha256_hash)

        except Exception as exc:
            SyllabusService._handle_processing_error(syllabus_id, exc)

    @staticmethod
    async def reprocess_syllabus_by_url_background(
        syllabus_id: str,
        file_url: str,
        file_hash: str | None = None,
    ):
        try:
            doc_res = (
                supabase_admin.table("syllabus_documents")
                .select("learner_id")
                .eq("id", syllabus_id)
                .execute()
            )
            learner_id = doc_res.data[0].get("learner_id") if doc_res.data else None
            parsed_data = await kie_service.extract_syllabus_from_url(syllabus_id, file_url)
            SyllabusService._finalize_and_charge(syllabus_id, learner_id, parsed_data, file_hash)
        except Exception as exc:
            SyllabusService._handle_processing_error(syllabus_id, exc)

    @staticmethod
    async def reprocess_syllabus_background(syllabus_id: str, storage_key_or_url: str):
        try:
            if storage_key_or_url.startswith(("http://", "https://")):
                await SyllabusService.reprocess_syllabus_by_url_background(syllabus_id, storage_key_or_url)
                return

            file_bytes = supabase_admin.storage.from_(StorageService.BUCKET_NAME).download(storage_key_or_url)
            await SyllabusService.process_syllabus_background(syllabus_id, file_bytes)
        except Exception as exc:
            SyllabusService._handle_processing_error(syllabus_id, exc)
            # Keep previous valid content if we fail to reprocess, or mark failed if there was none.
            # "Do not replace a valid existing confirmed syllabus because of a failed re-processing attempt."

syllabus_service = SyllabusService()
