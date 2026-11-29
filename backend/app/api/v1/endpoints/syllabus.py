import hashlib
import ipaddress
import logging
import os
import uuid
from datetime import datetime
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, BackgroundTasks
from app.core.deps import get_current_user
from app.core.supabase import supabase_admin
from app.schemas.billing import CreditOperation
from app.services.billing.billing_guard import billing_guard
from app.services.storage_service import storage_service
from app.services.syllabus_service import syllabus_service
from app.services.event_service import event_service
from app.schemas.syllabus import (
    SyllabusListResponse,
    SyllabusResponse,
    SyllabusReuploadUrlRequest,
    SyllabusStatus,
    SyllabusStatusResponse,
    SyllabusUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/syllabi", tags=["Syllabus"])

MAX_SYLLABUS_FILE_BYTES = 10 * 1024 * 1024  # 10 MB


def _get_learner_id(user_id: str) -> str:
    learner_res = supabase_admin.table("learner_profiles").select("id").eq("user_id", user_id).execute()
    if not learner_res.data:
        raise HTTPException(status_code=404, detail="Learner profile not found")
    return learner_res.data[0]["id"]


def _get_owned_syllabus(syllabus_id: str, user_id: str, columns: str = "*") -> dict:
    res = supabase_admin.table("syllabus_documents").select(columns).eq("id", syllabus_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Syllabus not found")

    doc = res.data[0]
    learner_res = supabase_admin.table("learner_profiles").select("user_id").eq("id", doc["learner_id"]).execute()
    if not learner_res.data or learner_res.data[0]["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    return doc


def _validate_syllabus_upload(file: UploadFile, file_bytes: bytes) -> tuple[str, str]:
    """Validates file size and magic bytes before storing or dispatching background OCR."""
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(file_bytes) > MAX_SYLLABUS_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File size exceeds the 10 MB limit.")

    if file_bytes.startswith(b"%PDF-"):
        normalized_type, default_ext = "application/pdf", ".pdf"
    elif file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        normalized_type, default_ext = "image/png", ".png"
    elif file_bytes.startswith(b"\xff\xd8\xff"):
        normalized_type, default_ext = "image/jpeg", ".jpg"
    else:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file format. Please upload a PDF, PNG, or JPG syllabus.",
        )

    raw_name = (file.filename or "").strip()
    if not raw_name:
        resolved_name = f"syllabus{default_ext}"
    elif "." not in raw_name:
        resolved_name = f"{raw_name}{default_ext}"
    else:
        resolved_name = raw_name

    return resolved_name, normalized_type


def _validate_remote_url(raw_url: str) -> str:
    """Allows only public HTTPS URLs to prevent SSRF during KIE remote fetch."""
    cleaned = (raw_url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise HTTPException(status_code=400, detail="file_url must be a valid public HTTPS URL.")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="file_url must not contain embedded credentials.")

    host = parsed.hostname.lower().strip("[]")
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="Private or local URLs are not allowed.")

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise HTTPException(status_code=400, detail="Private IP addresses are not allowed.")
    except ValueError:
        pass  # Hostname (not an IP literal)

    return cleaned


def _ensure_credits_if_uncached(learner_id: str, file_hash: str, exclude_syllabus_id: str | None = None) -> None:
    """Skips credit pre-check on cache hit; otherwise validates quota synchronously (429)."""
    query = (
        supabase_admin.table("syllabus_documents")
        .select("parsed_content")
        .eq("learner_id", learner_id)
        .eq("file_hash", file_hash)
    )
    if exclude_syllabus_id:
        query = query.neq("id", exclude_syllabus_id)

    cached = query.not_.is_("parsed_content", "null").order("created_at", desc=True).limit(1).execute()
    if getattr(cached, "data", None) and isinstance(cached.data, list) and cached.data[0].get("parsed_content"):
        return

    billing_guard.check_can_consume(learner_id, CreditOperation.SYLLABUS_ANALYSIS)


def _delete_old_storage_file(old_storage_key: str | None) -> None:
    if not old_storage_key or old_storage_key.startswith(("http://", "https://")):
        return
    try:
        storage_service.delete_files([old_storage_key])
    except Exception as exc:
        logger.warning(f"Failed to delete previous storage object {old_storage_key}: {exc}")


async def _perform_file_reupload(
    syllabus_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile,
    current_user: dict,
) -> dict:
    doc = _get_owned_syllabus(syllabus_id, current_user["user_id"])
    file_bytes = await file.read()
    resolved_name, normalized_type = _validate_syllabus_upload(file, file_bytes)
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    _ensure_credits_if_uncached(doc["learner_id"], file_hash, exclude_syllabus_id=syllabus_id)

    storage_key = storage_service.upload_file(file_bytes, resolved_name, normalized_type)
    _delete_old_storage_file(doc.get("storage_key"))

    next_version = (doc.get("version") or 1) + 1
    supabase_admin.table("syllabus_documents").update({
        "file_name": resolved_name,
        "storage_key": storage_key,
        "file_type": normalized_type,
        "file_hash": file_hash,
        "parsed_content": None,
        "error_message": None,
        "confirmed_at": None,
        "status": "PROCESSING",
        "version": next_version,
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", syllabus_id).execute()

    background_tasks.add_task(
        syllabus_service.process_syllabus_background,
        syllabus_id,
        file_bytes,
        file_hash,
        resolved_name,
        normalized_type,
    )
    return {"id": syllabus_id, "status": SyllabusStatus.PROCESSING, "error_message": None}


@router.post("", response_model=SyllabusStatusResponse)
async def upload_syllabus(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    learner_id = _get_learner_id(current_user["user_id"])

    file_bytes = await file.read()
    resolved_name, normalized_type = _validate_syllabus_upload(file, file_bytes)
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    _ensure_credits_if_uncached(learner_id, file_hash)

    storage_key = storage_service.upload_file(file_bytes, resolved_name, normalized_type)

    doc_id = str(uuid.uuid4())
    db_data = {
        "id": doc_id,
        "learner_id": learner_id,
        "file_name": resolved_name,
        "storage_key": storage_key,
        "file_type": normalized_type,
        "file_hash": file_hash,
        "error_message": None,
        "status": "PROCESSING",
        "version": 1,
    }
    supabase_admin.table("syllabus_documents").insert(db_data).execute()

    background_tasks.add_task(
        syllabus_service.process_syllabus_background,
        doc_id,
        file_bytes,
        file_hash,
        resolved_name,
        normalized_type,
    )
    return {"id": doc_id, "status": SyllabusStatus.PROCESSING, "error_message": None}


@router.get("", response_model=SyllabusListResponse)
async def list_syllabi(current_user: dict = Depends(get_current_user)):
    learner_id = _get_learner_id(current_user["user_id"])
    res = (
        supabase_admin.table("syllabus_documents")
        .select("id, file_name, file_type, status, error_message, version, created_at")
        .eq("learner_id", learner_id)
        .order("created_at", desc=True)
        .execute()
    )
    return {"syllabi": res.data or []}


@router.get("/{id}", response_model=SyllabusResponse)
async def get_syllabus(id: str, current_user: dict = Depends(get_current_user)):
    return _get_owned_syllabus(id, current_user["user_id"])


@router.get("/{id}/status", response_model=SyllabusStatusResponse)
async def get_syllabus_status(id: str, current_user: dict = Depends(get_current_user)):
    return _get_owned_syllabus(id, current_user["user_id"], columns="id, status, error_message, learner_id")


@router.put("/{id}/file", response_model=SyllabusStatusResponse)
async def replace_syllabus_file(
    id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    return await _perform_file_reupload(id, background_tasks, file, current_user)


@router.post("/{id}/reupload", response_model=SyllabusStatusResponse)
async def reupload_syllabus_file(
    id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    return await _perform_file_reupload(id, background_tasks, file, current_user)


@router.put("/{id}/url", response_model=SyllabusStatusResponse)
async def replace_syllabus_url(
    id: str,
    payload: SyllabusReuploadUrlRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    doc = _get_owned_syllabus(id, current_user["user_id"])
    validated_url = _validate_remote_url(payload.file_url)
    url_hash = hashlib.sha256(validated_url.encode("utf-8")).hexdigest()

    billing_guard.check_can_consume(doc["learner_id"], CreditOperation.SYLLABUS_ANALYSIS)
    _delete_old_storage_file(doc.get("storage_key"))

    inferred_name = os.path.basename(urlparse(validated_url).path) or "remote_syllabus.pdf"
    resolved_name = (payload.file_name or "").strip() or inferred_name
    next_version = (doc.get("version") or 1) + 1

    supabase_admin.table("syllabus_documents").update({
        "file_name": resolved_name,
        "storage_key": validated_url,
        "file_type": "text/uri-list",
        "file_hash": url_hash,
        "parsed_content": None,
        "error_message": None,
        "confirmed_at": None,
        "status": "PROCESSING",
        "version": next_version,
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", id).execute()

    background_tasks.add_task(
        syllabus_service.reprocess_syllabus_by_url_background,
        id,
        validated_url,
        url_hash,
    )
    return {"id": id, "status": SyllabusStatus.PROCESSING, "error_message": None}


@router.put("/{id}/parsed-content")
async def update_parsed_content(id: str, payload: SyllabusUpdate, current_user: dict = Depends(get_current_user)):
    _get_owned_syllabus(id, current_user["user_id"])

    supabase_admin.table("syllabus_documents").update({
        "parsed_content": payload.parsed_content.model_dump(),
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", id).execute()

    return {"message": "Syllabus updated successfully"}


@router.post("/{id}/reprocess")
async def reprocess_syllabus(
    id: str,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    doc = _get_owned_syllabus(id, current_user["user_id"])
    billing_guard.check_can_consume(doc["learner_id"], CreditOperation.SYLLABUS_ANALYSIS)

    supabase_admin.table("syllabus_documents").update({
        "status": "PROCESSING",
        "error_message": None,
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", id).execute()

    background_tasks.add_task(syllabus_service.reprocess_syllabus_background, id, doc["storage_key"])
    return {"message": "Reprocessing started", "status": "PROCESSING"}


@router.post("/{id}/confirm")
async def confirm_syllabus(id: str, current_user: dict = Depends(get_current_user)):
    doc = _get_owned_syllabus(id, current_user["user_id"])

    if doc["status"] == "CONFIRMED":
        return {"message": "Already confirmed"}

    supabase_admin.table("syllabus_documents").update({
        "status": "CONFIRMED",
        "confirmed_at": datetime.utcnow().isoformat(),
        "updated_at": datetime.utcnow().isoformat(),
    }).eq("id", id).execute()

    event_service.record_event(
        learner_id=doc["learner_id"],
        event_type="SYLLABUS_CONFIRMED",
        entity_type="SYLLABUS",
        entity_id=id,
    )

    return {"message": "Syllabus confirmed successfully"}
