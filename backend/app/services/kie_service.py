import httpx
from typing import Dict, Any
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

class KIEService:
    @staticmethod
    async def analyze_context(context_payload: Dict[str, Any]) -> None:
        """
        Sends the assembled context to KIE for analysis asynchronously.
        KIE will process this and send questions to the webhook endpoint.
        """
        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    f"{settings.KIE_BASE_URL}/api/v1/kie/context/analyze",
                    json=context_payload,
                    timeout=10.0
                )
                response.raise_for_status()
            except httpx.RequestError as exc:
                logger.error(f"An error occurred while requesting KIE analyze: {exc}")
                KIEService._reset_status_on_failure(context_payload.get("learner_id"))
            except httpx.HTTPStatusError as exc:
                logger.error(f"Error response {exc.response.status_code} while requesting KIE analyze.")
                KIEService._reset_status_on_failure(context_payload.get("learner_id"))

    @staticmethod
    def _reset_status_on_failure(learner_id: str | None) -> None:
        if not learner_id:
            return
        try:
            from app.core.supabase import supabase_admin
            from datetime import datetime
            supabase_admin.table("learner_profiles").update({
                "onboarding_status": "IN_PROGRESS",
                "updated_at": datetime.utcnow().isoformat()
            }).eq("id", learner_id).execute()
        except Exception as e:
            logger.error(f"Failed to reset onboarding status for learner {learner_id}: {e}")

    @staticmethod
    def _reset_status_on_failure_by_user_id(user_id: str | None) -> None:
        if not user_id:
            return
        try:
            from app.core.supabase import supabase_admin
            from datetime import datetime
            supabase_admin.table("learner_profiles").update({
                "onboarding_status": "IN_PROGRESS",
                "updated_at": datetime.utcnow().isoformat()
            }).eq("user_id", user_id).execute()
        except Exception as e:
            logger.error(f"Failed to reset onboarding status for user {user_id}: {e}")

    @staticmethod
    async def resolve_context(user_id: str, answers: list) -> None:
        """
        Sends the user answers to KIE for resolution asynchronously.
        KIE will process this and send the resolved context to the webhook endpoint.
        """
        payload = {
            "user_id": user_id,
            "answers": [answer.model_dump() for answer in answers]
        }
        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    f"{settings.KIE_BASE_URL}/api/v1/kie/context/resolve",
                    json=payload,
                    timeout=10.0
                )
                response.raise_for_status()
            except httpx.RequestError as exc:
                logger.error(f"An error occurred while requesting KIE resolve: {exc}")
                KIEService._reset_status_on_failure_by_user_id(user_id)
            except httpx.HTTPStatusError as exc:
                logger.error(f"Error response {exc.response.status_code} while requesting KIE resolve.")
                KIEService._reset_status_on_failure_by_user_id(user_id)

    @staticmethod
    def _syllabus_base_url() -> str:
        """Uses KIE AI-2 base URL for syllabus OCR/extraction, falling back to KIE_BASE_URL."""
        return (settings.KIE_AI2_BASE_URL or settings.KIE_BASE_URL).rstrip("/")

    @staticmethod
    async def _post_syllabus_request(
        path: str,
        *,
        json_payload: Dict[str, Any] | None = None,
        files: Dict[str, Any] | None = None,
        data: Dict[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> dict | None:
        """
        Shared HTTP client helper for KIE syllabus extraction endpoints.
        Fails fast on client validation errors (400/422) without retrying.
        """
        url = f"{KIEService._syllabus_base_url()}{path}"
        async with httpx.AsyncClient() as client:
            for attempt in range(1, 4):
                try:
                    response = await client.post(
                        url,
                        json=json_payload,
                        files=files,
                        data=data,
                        timeout=timeout,
                    )
                    response.raise_for_status()
                    return response.json()
                except httpx.HTTPStatusError as exc:
                    body = exc.response.text if exc.response is not None else ""
                    logger.error(
                        f"Attempt {attempt} failed for {path} ({exc.response.status_code}): {body}"
                    )
                    if exc.response.status_code in (400, 422):
                        return None
                except Exception as exc:
                    logger.error(f"Attempt {attempt} failed for {path}: {exc}")
            return None

    @staticmethod
    async def extract_syllabus(syllabus_id: str, text: str) -> dict | None:
        """Sends raw PDF text to KIE for syllabus extraction."""
        return await KIEService._post_syllabus_request(
            "/api/v1/kie/syllabus/extract",
            json_payload={"syllabus_id": syllabus_id, "text": text},
            timeout=120.0,
        )

    @staticmethod
    async def extract_syllabus_file(
        syllabus_id: str,
        file_bytes: bytes,
        filename: str,
        content_type: str = "application/pdf",
    ) -> dict | None:
        """Sends raw scanned PDF or image bytes to KIE-2 OCR extraction endpoint."""
        return await KIEService._post_syllabus_request(
            "/api/v1/kie/syllabus/extract-file",
            files={"file": (filename or "syllabus.pdf", file_bytes, content_type or "application/octet-stream")},
            data={"syllabus_id": syllabus_id},
            timeout=120.0,
        )

    @staticmethod
    async def extract_syllabus_from_url(syllabus_id: str, file_url: str) -> dict | None:
        """Sends a remote HTTPS syllabus file URL to KIE-2 for OCR/text extraction."""
        return await KIEService._post_syllabus_request(
            "/api/v1/kie/syllabus/extract",
            json_payload={"syllabus_id": syllabus_id, "file_url": file_url},
            timeout=120.0,
        )

    @staticmethod
    async def generate_roadmap(context_payload: Dict[str, Any]) -> dict | None:
        """
        Requests AI/ML-1 to generate a roadmap.
        """
        async with httpx.AsyncClient() as client:
            for attempt in range(1, 4):
                try:
                    response = await client.post(
                        f"{settings.KIE_BASE_URL}/api/v1/kie/roadmap/generate",
                        json=context_payload,
                        timeout=120.0
                    )
                    response.raise_for_status()
                    return response.json()
                except Exception as exc:
                    logger.error(f"Attempt {attempt} failed for roadmap generation: {exc}")
            return None

    @staticmethod
    async def get_memory_summary(events: list) -> Dict[str, Any]:
        """
        Requests a memory summary from AI/ML-2.
        """
        payload = {"events": events}
        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    f"{settings.KIE_BASE_URL}/api/v1/kie/memory/summary",
                    json=payload,
                    timeout=30.0
                )
                response.raise_for_status()
                return response.json()
            except Exception as exc:
                logger.error(f"Failed to fetch memory summary: {exc}")
                return {}

kie_service = KIEService()
