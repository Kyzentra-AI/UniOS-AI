"""
Lightweight Google Gemini REST Client (Zero SDK / Zero local RAM overhead).
Supports multimodal PDF/Image OCR via inline_data and text generation fallback.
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
    "gemini-2.0-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-2.0-flash-lite",
]

_cached_discovered_models: Optional[List[str]] = None


def _redact_api_key(text: str) -> str:
    """Masks any API key query parameter in logs or error messages."""
    return re.sub(r"([?&]key=)[^&\s\"']+", r"\1[REDACTED]", str(text))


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
                ):
                    discovered.append(name)
        if discovered:
            # Prefer newer versions first (higher version numbers sort later lexicographically)
            discovered.sort(reverse=True)
            _cached_discovered_models = discovered
            logger.info(f"[GeminiClient] Discovered active Flash models: {discovered[:5]}")
    except Exception as err:
        logger.warning(f"[GeminiClient] Could not list Gemini models: {_redact_api_key(str(err))}")

    return discovered


def call_gemini_generate_content(
    parts: list,
    temperature: float = 0.1,
    max_output_tokens: int = 8192,
    timeout: float = 60.0,
) -> Optional[str]:
    """
    Calls Google Gemini generateContent REST API using configured GEMINI_API_KEY.
    Automatically handles model rotation / discovery if a model ID returns 404.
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

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        },
    }

    tried = set()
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
                    # Discover active models from API on first 404
                    for discovered_m in discover_active_flash_models(api_key):
                        if discovered_m not in tried and discovered_m not in candidates:
                            candidates.insert(idx, discovered_m)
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
        except httpx.HTTPStatusError as http_err:
            logger.warning(
                f"[GeminiClient] HTTP {http_err.response.status_code} on '{model_name}': "
                f"{_redact_api_key(http_err.response.text[:300])}"
            )
            if http_err.response.status_code in (400, 401, 403):
                # Invalid API key or malformed request; no point retrying other models with same key/payload
                break
        except Exception as err:
            logger.warning(f"[GeminiClient] Request failed on '{model_name}': {_redact_api_key(str(err))}")

    return None
