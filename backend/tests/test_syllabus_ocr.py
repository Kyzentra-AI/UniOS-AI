"""
Unit tests for Syllabus OCR routing, KIE-2 integration, credit protection on failure,
synchronous file/URL validation, and syllabus re-upload endpoints.
"""
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.deps import get_current_user
from app.main import app
from app.schemas.billing import CreditOperation
from app.services.kie_service import KIEService
from app.services.syllabus_service import SyllabusService

client = TestClient(app)

TEST_USER_ID = "user-syl-1"
TEST_LEARNER_ID = "learner-syl-1"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
KIE2_PARSED_RESPONSE = {
    "syllabus_id": "syl-1",
    "subjects": [
        {
            "name": "General Zoology and Animal Diversity",
            "topics": ["Cell Structure", "Animal Taxonomy"],
        }
    ],
    "total_subjects": 1,
    "total_topics": 2,
    "extraction_metadata": {
        "engine": "kie-extract-v2-ocr",
        "source_type": "pdf_ocr",
        "pages_processed": 2,
    },
}


@pytest.fixture
def mock_auth():
    prev = app.dependency_overrides.get(get_current_user)
    user = {"user_id": TEST_USER_ID, "email": "syl@kyzentra.ai", "role": "learner"}
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    if prev is None:
        app.dependency_overrides.pop(get_current_user, None)
    else:
        app.dependency_overrides[get_current_user] = prev


def _make_exec_result(data):
    return type("ExecResult", (), {"data": data})()


# ---------------------------------------------------------------------------
# 1. KIEService unit tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_kie_fail_fast_on_422_no_retries():
    request = httpx.Request("POST", "http://localhost:8002/api/v1/kie/syllabus/extract")
    response_422 = httpx.Response(422, text='{"detail":"Unprocessable syllabus"}', request=request)
    post_mock = AsyncMock(return_value=response_422)

    mock_client = MagicMock()
    mock_client.post = post_mock
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.kie_service.httpx.AsyncClient", return_value=mock_client):
        result = await KIEService.extract_syllabus("syl-1", "bad text")

    assert result is None
    assert post_mock.call_count == 1  # Fails fast instead of 3 retries


@pytest.mark.asyncio
async def test_kie_extract_syllabus_file_uses_multipart():
    request = httpx.Request("POST", "http://localhost:8002/api/v1/kie/syllabus/extract-file")
    response_ok = httpx.Response(200, json=KIE2_PARSED_RESPONSE, request=request)
    post_mock = AsyncMock(return_value=response_ok)

    mock_client = MagicMock()
    mock_client.post = post_mock
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.kie_service.httpx.AsyncClient", return_value=mock_client):
        result = await KIEService.extract_syllabus_file("syl-1", PNG_BYTES, "scan.png", "image/png")

    assert result == KIE2_PARSED_RESPONSE
    _, kwargs = post_mock.call_args
    assert kwargs["files"]["file"][0] == "scan.png"
    assert kwargs["data"] == {"syllabus_id": "syl-1"}
    assert kwargs["timeout"] == 120.0


# ---------------------------------------------------------------------------
# 2. SyllabusService routing & credit-on-success protection
# ---------------------------------------------------------------------------

def _mock_syllabus_db_for_background(learner_id=TEST_LEARNER_ID):
    table_mock = MagicMock()
    # Select doc metadata (eq -> execute)
    doc_chain = MagicMock()
    doc_chain.eq.return_value.execute.return_value = _make_exec_result(
        [{"learner_id": learner_id, "file_name": "notes.pdf", "file_type": "application/pdf"}]
    )
    # Cache lookup returns empty
    doc_chain.eq.return_value.eq.return_value.neq.return_value.not_.is_.return_value.order.return_value.limit.return_value.execute.return_value = _make_exec_result([])
    table_mock.select.return_value = doc_chain
    table_mock.update.return_value.eq.return_value.execute.return_value = _make_exec_result([])
    return table_mock


@pytest.mark.asyncio
async def test_digital_pdf_routes_to_json_extract_and_charges_after_success():
    table_mock = _mock_syllabus_db_for_background()
    digital_text = "Unit 1: Algorithms and Data Structures\n" + ("Topic detail line\n" * 5)

    with patch("app.services.syllabus_service.supabase_admin.table", return_value=table_mock), \
         patch("app.services.syllabus_service.extract_text_from_pdf", return_value=digital_text), \
         patch("app.services.syllabus_service.kie_service.extract_syllabus", new=AsyncMock(return_value=KIE2_PARSED_RESPONSE)) as mock_extract_json, \
         patch("app.services.syllabus_service.kie_service.extract_syllabus_file", new=AsyncMock()) as mock_extract_file, \
         patch("app.services.syllabus_service.billing_guard.authorize_and_consume", return_value="ledger-1") as mock_charge:
        await SyllabusService.process_syllabus_background("syl-1", PDF_BYTES, file_name="notes.pdf", file_type="application/pdf")

    mock_extract_json.assert_awaited_once_with("syl-1", digital_text)
    mock_extract_file.assert_not_awaited()
    mock_charge.assert_called_once_with(
        learner_id=TEST_LEARNER_ID,
        operation=CreditOperation.SYLLABUS_ANALYSIS,
        reference_id="syl-1",
    )
    update_payload = table_mock.update.call_args[0][0]
    assert update_payload["status"] == "WAITING_FOR_CONFIRMATION"
    assert update_payload["error_message"] is None
    assert update_payload["parsed_content"]["extraction_metadata"]["engine"] == "kie-extract-v2-ocr"


@pytest.mark.asyncio
async def test_scanned_pdf_routes_to_ocr_extract_file():
    table_mock = _mock_syllabus_db_for_background()

    with patch("app.services.syllabus_service.supabase_admin.table", return_value=table_mock), \
         patch("app.services.syllabus_service.extract_text_from_pdf", return_value="  "), \
         patch("app.services.syllabus_service.kie_service.extract_syllabus", new=AsyncMock()) as mock_extract_json, \
         patch("app.services.syllabus_service.kie_service.extract_syllabus_file", new=AsyncMock(return_value=KIE2_PARSED_RESPONSE)) as mock_extract_file, \
         patch("app.services.syllabus_service.billing_guard.authorize_and_consume", return_value="ledger-2") as mock_charge:
        await SyllabusService.process_syllabus_background("syl-1", PDF_BYTES, file_name="scan.pdf", file_type="application/pdf")

    mock_extract_json.assert_not_awaited()
    mock_extract_file.assert_awaited_once()
    mock_charge.assert_called_once()


@pytest.mark.asyncio
async def test_image_file_routes_directly_to_ocr_extract_file():
    table_mock = _mock_syllabus_db_for_background()

    with patch("app.services.syllabus_service.supabase_admin.table", return_value=table_mock), \
         patch("app.services.syllabus_service.extract_text_from_pdf") as mock_pypdf, \
         patch("app.services.syllabus_service.kie_service.extract_syllabus_file", new=AsyncMock(return_value=KIE2_PARSED_RESPONSE)) as mock_extract_file, \
         patch("app.services.syllabus_service.billing_guard.authorize_and_consume", return_value="ledger-3") as mock_charge:
        await SyllabusService.process_syllabus_background("syl-1", PNG_BYTES, file_name="photo.png", file_type="image/png")

    mock_pypdf.assert_not_called()
    mock_extract_file.assert_awaited_once_with("syl-1", PNG_BYTES, "photo.png", "image/png")
    mock_charge.assert_called_once()


@pytest.mark.asyncio
async def test_unprocessable_syllabus_charges_zero_credits_and_saves_error_message():
    table_mock = _mock_syllabus_db_for_background()

    with patch("app.services.syllabus_service.supabase_admin.table", return_value=table_mock), \
         patch("app.services.syllabus_service.extract_text_from_pdf", return_value=""), \
         patch("app.services.syllabus_service.kie_service.extract_syllabus_file", new=AsyncMock(return_value=None)), \
         patch("app.services.syllabus_service.billing_guard.authorize_and_consume") as mock_charge:
        await SyllabusService.process_syllabus_background("syl-1", PDF_BYTES, file_name="scan.pdf", file_type="application/pdf")

    mock_charge.assert_not_called()
    update_payload = table_mock.update.call_args[0][0]
    assert update_payload["status"] == "FAILED"
    assert update_payload["error_message"]


@pytest.mark.asyncio
async def test_empty_subjects_response_charges_zero_credits():
    table_mock = _mock_syllabus_db_for_background()
    empty_parsed = {"subjects": []}

    with patch("app.services.syllabus_service.supabase_admin.table", return_value=table_mock), \
         patch("app.services.syllabus_service.extract_text_from_pdf", return_value=""), \
         patch("app.services.syllabus_service.kie_service.extract_syllabus_file", new=AsyncMock(return_value=empty_parsed)), \
         patch("app.services.syllabus_service.billing_guard.authorize_and_consume") as mock_charge:
        await SyllabusService.process_syllabus_background("syl-1", PDF_BYTES, file_name="blank.pdf", file_type="application/pdf")

    mock_charge.assert_not_called()
    update_payload = table_mock.update.call_args[0][0]
    assert update_payload["status"] == "FAILED"
    assert "No subjects" in update_payload["error_message"]


@pytest.mark.asyncio
async def test_reprocess_downloads_from_private_supabase_storage():
    mock_admin = MagicMock()
    mock_admin.storage.from_.return_value.download.return_value = PDF_BYTES

    with patch("app.services.syllabus_service.supabase_admin", mock_admin), \
         patch("app.services.syllabus_service.SyllabusService.process_syllabus_background", new=AsyncMock()) as mock_proc:
        await SyllabusService.reprocess_syllabus_background("syl-1", "syllabi/uuid_scan.pdf")

    mock_admin.storage.from_.return_value.download.assert_called_once_with("syllabi/uuid_scan.pdf")
    mock_proc.assert_awaited_once_with("syl-1", PDF_BYTES)


# ---------------------------------------------------------------------------
# 3. API Endpoint tests (validation, 429 gate, list, PUT /file, PUT /url)
# ---------------------------------------------------------------------------

def test_upload_rejects_unsupported_file_format_400(mock_auth):
    with patch("app.api.v1.endpoints.syllabus.supabase_admin.table") as mock_table, \
         patch("app.api.v1.endpoints.syllabus.storage_service.upload_file") as mock_upload:
        mock_table.return_value.select.return_value.eq.return_value.execute.return_value = _make_exec_result(
            [{"id": TEST_LEARNER_ID}]
        )
        res = client.post(
            "/api/v1/syllabi",
            files={"file": ("notes.txt", b"plain text not pdf", "text/plain")},
        )

    assert res.status_code == 400
    mock_upload.assert_not_called()


def test_upload_returns_429_when_credits_exhausted_uncached(mock_auth):
    def _mock_table(name):
        t = MagicMock()
        if name == "learner_profiles":
            t.select.return_value.eq.return_value.execute.return_value = _make_exec_result([{"id": TEST_LEARNER_ID}])
        elif name == "syllabus_documents":
            t.select.return_value.eq.return_value.eq.return_value.not_.is_.return_value.order.return_value.limit.return_value.execute.return_value = _make_exec_result([])
        return t

    with patch("app.api.v1.endpoints.syllabus.supabase_admin.table", side_effect=_mock_table), \
         patch(
             "app.api.v1.endpoints.syllabus.billing_guard.check_can_consume",
             side_effect=HTTPException(status_code=429, detail={"message": "Insufficient LEARN credits"}),
         ), \
         patch("app.api.v1.endpoints.syllabus.storage_service.upload_file") as mock_upload:
        res = client.post(
            "/api/v1/syllabi",
            files={"file": ("scan.pdf", PDF_BYTES, "application/pdf")},
        )

    assert res.status_code == 429
    mock_upload.assert_not_called()


def _setup_owned_doc_table(doc_row):
    def _mock_table(name):
        t = MagicMock()
        if name == "syllabus_documents":
            # Handles both _get_owned_syllabus (.eq("id", ...)) and cache query (.eq("learner_id", ...).eq("file_hash", ...).neq(...))
            sel = MagicMock()
            sel.eq.return_value.execute.return_value = _make_exec_result([doc_row])
            sel.eq.return_value.eq.return_value.neq.return_value.not_.is_.return_value.order.return_value.limit.return_value.execute.return_value = _make_exec_result([])
            t.select.return_value = sel
            t.update.return_value.eq.return_value.execute.return_value = _make_exec_result([doc_row])
        elif name == "learner_profiles":
            t.select.return_value.eq.return_value.execute.return_value = _make_exec_result(
                [{"id": TEST_LEARNER_ID, "user_id": TEST_USER_ID}]
            )
        return t

    return _mock_table


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/v1/syllabi/syl-failed-1/file"),
    ("POST", "/api/v1/syllabi/syl-failed-1/reupload"),
])
def test_reupload_file_endpoints_replace_failed_syllabus(mock_auth, method, path):
    failed_doc = {
        "id": "syl-failed-1",
        "learner_id": TEST_LEARNER_ID,
        "storage_key": "syllabi/old_bad.pdf",
        "status": "FAILED",
        "version": 1,
    }
    mock_table_fn = _setup_owned_doc_table(failed_doc)

    with patch("app.api.v1.endpoints.syllabus.supabase_admin.table", side_effect=mock_table_fn), \
         patch("app.api.v1.endpoints.syllabus.billing_guard.check_can_consume"), \
         patch("app.api.v1.endpoints.syllabus.storage_service.upload_file", return_value="syllabi/new_good.png"), \
         patch("app.api.v1.endpoints.syllabus.storage_service.delete_files") as mock_del, \
         patch("app.api.v1.endpoints.syllabus.syllabus_service.process_syllabus_background", new=AsyncMock()):
        res = client.request(
            method,
            path,
            files={"file": ("clear_scan.png", PNG_BYTES, "image/png")},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["id"] == "syl-failed-1"
    assert body["status"] == "PROCESSING"
    assert body["error_message"] is None
    mock_del.assert_called_once_with(["syllabi/old_bad.pdf"])


def test_replace_syllabus_url_rejects_ssrf_and_accepts_https(mock_auth):
    failed_doc = {
        "id": "syl-failed-2",
        "learner_id": TEST_LEARNER_ID,
        "storage_key": "syllabi/old.pdf",
        "status": "FAILED",
        "version": 1,
    }
    mock_table_fn = _setup_owned_doc_table(failed_doc)

    with patch("app.api.v1.endpoints.syllabus.supabase_admin.table", side_effect=mock_table_fn), \
         patch("app.api.v1.endpoints.syllabus.billing_guard.check_can_consume"), \
         patch("app.api.v1.endpoints.syllabus.storage_service.delete_files") as mock_del, \
         patch("app.api.v1.endpoints.syllabus.syllabus_service.reprocess_syllabus_by_url_background", new=AsyncMock()):
        bad_http = client.put("/api/v1/syllabi/syl-failed-2/url", json={"file_url": "http://localhost:8000/secret"})
        bad_ip = client.put("/api/v1/syllabi/syl-failed-2/url", json={"file_url": "https://127.0.0.1/secret.pdf"})
        good_res = client.put(
            "/api/v1/syllabi/syl-failed-2/url",
            json={"file_url": "https://cdn.example.com/syllabus_2026.pdf", "file_name": "syllabus_2026.pdf"},
        )

    assert bad_http.status_code == 400
    assert bad_ip.status_code == 400
    assert good_res.status_code == 200
    assert good_res.json()["status"] == "PROCESSING"
    mock_del.assert_called_once_with(["syllabi/old.pdf"])


def test_list_syllabi_and_status_include_error_message(mock_auth):
    docs = [
        {
            "id": "syl-1",
            "file_name": "scan.pdf",
            "file_type": "application/pdf",
            "status": "FAILED",
            "error_message": "Could not extract syllabus structure from the file.",
            "version": 1,
            "created_at": "2026-11-29T10:00:00Z",
            "learner_id": TEST_LEARNER_ID,
        }
    ]

    def _mock_table(name):
        t = MagicMock()
        if name == "learner_profiles":
            t.select.return_value.eq.return_value.execute.return_value = _make_exec_result(
                [{"id": TEST_LEARNER_ID, "user_id": TEST_USER_ID}]
            )
        elif name == "syllabus_documents":
            t.select.return_value.eq.return_value.order.return_value.execute.return_value = _make_exec_result(docs)
            t.select.return_value.eq.return_value.execute.return_value = _make_exec_result(docs)
        return t

    with patch("app.api.v1.endpoints.syllabus.supabase_admin.table", side_effect=_mock_table):
        list_res = client.get("/api/v1/syllabi")
        status_res = client.get("/api/v1/syllabi/syl-1/status")

    assert list_res.status_code == 200
    assert list_res.json()["syllabi"][0]["error_message"] == docs[0]["error_message"]
    assert status_res.status_code == 200
    assert status_res.json()["error_message"] == docs[0]["error_message"]


def test_cors_preflight_allows_unios_kyzentra():
    """Verifies that CORS preflight from https://unios.ai.kyzentra.in is permitted."""
    options_res = client.options(
        "/api/v1/syllabi",
        headers={
            "Origin": "https://unios.ai.kyzentra.in",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    )
    assert options_res.status_code == 200
    assert options_res.headers.get("access-control-allow-origin") == "https://unios.ai.kyzentra.in"
    assert options_res.headers.get("access-control-allow-credentials") == "true"


def test_storage_delete_files_dual_signature():
    """Verifies that storage_service.delete_files handles both 1-arg and 2-arg calls safely."""
    from app.services.storage_service import storage_service

    with patch("app.services.storage_service.supabase_admin.storage.from_") as mock_from:
        mock_bucket = MagicMock()
        mock_from.return_value = mock_bucket

        # 1-arg call: delete_files(["uploads/test.pdf"])
        storage_service.delete_files(["uploads/test.pdf"])
        mock_from.assert_called_with("syllabi")
        mock_bucket.remove.assert_called_with(["uploads/test.pdf"])

        # 2-arg call: delete_files("custom_bucket", ["uploads/test2.pdf"])
        storage_service.delete_files("custom_bucket", ["uploads/test2.pdf"])
        mock_from.assert_called_with("custom_bucket")
        mock_bucket.remove.assert_called_with(["uploads/test2.pdf"])

