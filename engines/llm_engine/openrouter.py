"""Evidence-grounded, optional OpenRouter review.

Local OCR remains authoritative for geometry. The remote model may correct the
text attached to an existing OCR block and classify declarations, but it is
never allowed to invent a value or create an unanchored bounding box.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from engines.cv_engine.schemas import OCRTextBlock


_ALLOWED_TYPES = {
    "mrp", "net_quantity", "mfg_date", "expiry_date", "best_before",
    "batch_number", "manufacturer", "packer", "importer", "consumer_care",
    "ingredients", "nutrition", "country_of_origin", "generic_name",
    "fssai_license", "caution_warning", "other",
}


@dataclass
class LLMReviewResult:
    enabled: bool = False
    applied: bool = False
    corrections: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    declarations: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _image_data_url(image_bytes: Optional[bytes], filename: str) -> Optional[str]:
    if not image_bytes or not _truthy(os.getenv("LLM_VISION_ENABLED", "true")):
        return None
    # Keep the request bounded. Local OCR still provides the exact geometry.
    if len(image_bytes) > int(os.getenv("LLM_MAX_IMAGE_BYTES", "4000000")):
        return None
    suffix = os.path.splitext(filename.lower())[1]
    mime = {".png": "image/png", ".webp": "image/webp", ".avif": "image/avif"}.get(suffix, "image/jpeg")
    return f"data:{mime};base64," + base64.b64encode(image_bytes).decode("ascii")


def _extract_json(content: Any) -> Optional[Dict[str, Any]]:
    if isinstance(content, dict):
        return content
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
    if not isinstance(content, str):
        return None
    cleaned = content.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None


def _normalise_payload(payload: Dict[str, Any], valid_ids: set[str]) -> tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    corrections: Dict[str, Dict[str, Any]] = {}
    for item in payload.get("corrections", []) or []:
        if not isinstance(item, dict):
            continue
        block_id = str(item.get("block_id", ""))
        text = str(item.get("corrected_text", "")).strip()
        try:
            confidence = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if block_id in valid_ids and text and 0.0 <= confidence <= 1.0 and confidence >= 0.70:
            corrections[block_id] = {"text": text, "confidence": confidence}

    declarations: List[Dict[str, Any]] = []
    for item in payload.get("declarations", []) or []:
        if not isinstance(item, dict):
            continue
        declaration_type = str(item.get("declaration_type", "")).strip().lower()
        source_ids = [str(v) for v in (item.get("source_block_ids") or []) if str(v) in valid_ids]
        raw_text = str(item.get("raw_text", "")).strip()
        try:
            confidence = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if declaration_type in _ALLOWED_TYPES and source_ids and raw_text and 0.0 <= confidence <= 1.0 and confidence >= 0.65:
            declarations.append({
                "declaration_type": declaration_type,
                "raw_text": raw_text,
                "source_block_ids": source_ids,
                "confidence": confidence,
                "notes": str(item.get("notes", "LLM review; source block IDs validated.")),
            })
    return corrections, declarations


def review_label(
    ocr_blocks: List[OCRTextBlock],
    image_bytes: Optional[bytes] = None,
    filename: str = "image.jpg",
) -> LLMReviewResult:
    """Review OCR text and declarations using a configurable free OpenRouter model."""
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    enabled = _truthy(os.getenv("LLM_ENABLED", "false")) or bool(api_key)
    result = LLMReviewResult(enabled=enabled)
    if not enabled:
        return result
    if not api_key:
        result.warnings.append("LLM review is enabled but OPENROUTER_API_KEY is not configured; local OCR/NLP was used.")
        return result
    if not ocr_blocks:
        result.warnings.append("LLM review skipped because local OCR returned no text blocks.")
        return result

    t0 = time.perf_counter()
    max_blocks = max(1, int(os.getenv("LLM_MAX_OCR_BLOCKS", "180")))
    compact_blocks = [
        {
            "block_id": block.block_id,
            "text": block.text,
            "confidence": round(block.confidence, 3),
            "bbox": block.bounding_box.model_dump(),
        }
        for block in ocr_blocks[:max_blocks]
    ]
    prompt = (
        "You are a packaging-label OCR correction and field extraction reviewer. "
        "Use only text visibly supported by the supplied image and OCR blocks. "
        "Do not guess, complete, or legally interpret missing values. "
        "Local OCR block geometry is authoritative: cite one or more existing block_id values; "
        "never create coordinates or a new block. Correct spelling/segmentation only when visually supported. "
        "For manufacturer, packer, address, FSSAI, MRP, quantity, dates, ingredients, nutrition, and consumer care, "
        "return source-backed declarations. If uncertain, omit the item. "
        "Return JSON only with this shape: "
        "{\"corrections\":[{\"block_id\":\"...\",\"corrected_text\":\"...\",\"confidence\":0.0}],"
        "\"declarations\":[{\"declaration_type\":\"manufacturer\",\"raw_text\":\"...\","
        "\"source_block_ids\":[\"...\"],\"confidence\":0.0,\"notes\":\"...\"}]}\n\n"
        + json.dumps({"ocr_blocks": compact_blocks}, ensure_ascii=False)
    )
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    image_url = _image_data_url(image_bytes, filename)
    if image_url:
        content.append({"type": "image_url", "image_url": {"url": image_url}})

    request_body = {
        "model": os.getenv("OPENROUTER_MODEL", "openrouter/free"),
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": int(os.getenv("LLM_MAX_TOKENS", "1800")),
    }
    request = urllib.request.Request(
        os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1") + "/chat/completions",
        data=json.dumps(request_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": os.getenv("APP_PUBLIC_URL", "https://labelintel.onrender.com"),
            "X-Title": "LabelIntel evidence-grounded label review",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(os.getenv("LLM_TIMEOUT_SECONDS", "12"))) as response:
            body = json.loads(response.read().decode("utf-8"))
        content_value = (((body.get("choices") or [{}])[0]).get("message") or {}).get("content")
        payload = _extract_json(content_value)
        if payload is None:
            raise ValueError("model response was not valid JSON")
        corrections, declarations = _normalise_payload(payload, {b.block_id for b in ocr_blocks})
        result.corrections = corrections
        result.declarations = declarations
        result.applied = bool(corrections or declarations)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        result.warnings.append(f"LLM review unavailable ({type(exc).__name__}); local OCR/NLP was used.")
    except Exception as exc:
        result.warnings.append(f"LLM review failed safely ({type(exc).__name__}); local OCR/NLP was used.")
    result.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return result
