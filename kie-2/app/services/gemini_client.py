"""
Lightweight Google Gemini REST Client (Zero SDK / Zero local RAM overhead).
Supports multimodal PDF/Image OCR & structured extraction via inline_data.
Includes automatic model discovery/fallback so retired model snapshots never break OCR.
"""

import logging
import re
from typing import List, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# Ordered preference of Gemini Flash models supporting multimodal PDF/image & text
DEFAULT_GEMINI_FLASH_MODELS: List[str] = [
    "gemini-2.5-flash",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
    "gemini-2.0-flash",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-2.0-flash-lite",
]

_cached_discovered_models: Optional[List[str]] = None


def _redact_api_key(text: str) -> str:
    """Masks any API key query parameter in logs or error messages."""
    return re.sub(r"([?&]key=)[^&\s\"']+", r"\1[REDACTED]", str(text))


def _flash_model_sort_key(name: str) -> tuple:
    """Ranks newer full Flash models ahead of older or -lite variants."""
    lower = name.lower()
    is_lite = 1 if "lite" in lower else 0
    is_preview = 1 if ("preview" in lower or "exp" in lower) else 0
    ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", lower)
    ver_num = float(ver_match.group(1)) if ver_match else 0.0
    # Lower tuple sorts first: full models before lite, stable before preview, higher version first
    return (is_lite, is_preview, -ver_num, lower)


def discover_active_flash_models(api_key: str) -> List[str]:
    """Queries Gemini v1beta /models once to discover active Flash models for the provided key."""
    global _cached_discovered_models
    if _cached_discovered_models is not None:
        return _cached_discovered_models

    if not api_key:
        return []

    discovered: List[str] = []
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(url)
            resp.raise_for_status()
            models_data = resp.json().get("models", [])
            for m in models_data:
                name = str(m.get("name", "")).replace("models/", "")
                methods = m.get("supportedGenerationMethods", [])
                if (
                    "generateContent" in methods
                    and "flash" in name.lower()
                    and "tts" not in name.lower()
                    and "image" not in name.lower()
                    and "audio" not in name.lower()
                    and "live" not in name.lower()
                ):
                    discovered.append(name)
        if discovered:
            discovered.sort(key=_flash_model_sort_key)
            _cached_discovered_models = discovered
            logger.warning(f"[GeminiClient] Discovered Flash models: {discovered[:6]}")
    except Exception as err:
        logger.warning(f"[GeminiClient] Could not list Gemini models: {_redact_api_key(str(err))}")

    return discovered


def call_gemini_generate_content(
    parts: list,
    temperature: float = 0.1,
    max_output_tokens: int = 8192,
    timeout: float = 60.0,
    response_mime_type: Optional[str] = None,
) -> Optional[str]:
    """
    Calls Google Gemini generateContent REST API using configured GEMINI_API_KEY.
    Automatically handles model rotation / discovery if a model ID returns 404/429/503.
    """
    api_key = (settings.GEMINI_API_KEY or "").strip()
    if not api_key:
        return None

    configured_model = (getattr(settings, "GEMINI_MODEL", "") or "").strip()
    candidates: List[str] = []
    if configured_model:
        candidates.append(configured_model)
    for m in DEFAULT_GEMINI_FLASH_MODELS:
        if m not in candidates:
            candidates.append(m)

    gen_config: dict = {
        "temperature": temperature,
        "maxOutputTokens": max_output_tokens,
    }
    if response_mime_type:
        gen_config["responseMimeType"] = response_mime_type

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": gen_config,
    }

    tried = set()
    discovered_once = False
    idx = 0
    while idx < len(candidates):
        model_name = candidates[idx]
        idx += 1
        if model_name in tried:
            continue
        tried.add(model_name)

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(url, json=payload)
                if resp.status_code == 404:
                    logger.warning(f"[GeminiClient] Model '{model_name}' returned 404; checking active alternatives...")
                    if not discovered_once:
                        discovered_once = True
                        discovered_models = [
                            dm for dm in discover_active_flash_models(api_key)
                            if dm not in tried
                        ]
                        remaining = [
                            cm for cm in candidates[idx:]
                            if cm not in tried and cm not in discovered_models
                        ]
                        candidates = candidates[:idx] + discovered_models + remaining
                    continue
                if resp.status_code in (429, 503):
                    logger.warning(f"[GeminiClient] Model '{model_name}' returned {resp.status_code}; trying next Flash model...")
                    continue
                resp.raise_for_status()
                data = resp.json()
                resp_candidates = data.get("candidates", [])
                if resp_candidates:
                    out_parts = resp_candidates[0].get("content", {}).get("parts", [])
                    text = "".join([p.get("text", "") for p in out_parts if "text" in p]).strip()
                    if text:
                        logger.info(f"[GeminiClient] Successfully generated {len(text)} chars using '{model_name}'")
                        return text
                    finish_reason = resp_candidates[0].get("finishReason", "UNKNOWN")
                    logger.warning(f"[GeminiClient] Model '{model_name}' returned 200 with empty text (finishReason={finish_reason})")
                else:
                    block_reason = data.get("promptFeedback", {}).get("blockReason", "NONE")
                    logger.warning(f"[GeminiClient] Model '{model_name}' returned 200 with no candidates (blockReason={block_reason})")
        except httpx.HTTPStatusError as http_err:
            err_body = _redact_api_key(http_err.response.text[:300])
            logger.warning(f"[GeminiClient] HTTP {http_err.response.status_code} on '{model_name}': {err_body}")
            if http_err.response.status_code in (400, 401, 403):
                # If responseMimeType was rejected on an older model, retry without it before aborting
                if response_mime_type and http_err.response.status_code == 400 and "responseMimeType" in err_body:
                    gen_config.pop("responseMimeType", None)
                    continue
                break
        except Exception as err:
            logger.warning(f"[GeminiClient] Request failed on '{model_name}': {_redact_api_key(str(err))}")

    return None
