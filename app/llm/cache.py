"""LLM response cache keyed by (content hash, task type, model, prompt version).

Backed by the ``llm_cache`` table so reruns of the same day are cheap and
idempotent."""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database.models import LLMCacheEntry


def make_cache_key(content_hash: str, task_type: str, model: str, prompt_version: str) -> str:
    raw = f"{content_hash}|{task_type}|{model}|{prompt_version}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cache_get[M: BaseModel](session: Session, key: str, schema: type[M]) -> M | None:
    entry = session.get(LLMCacheEntry, key)
    if entry is None:
        return None
    try:
        return schema.model_validate_json(entry.response_json)
    except Exception:
        # Schema drift: treat as a miss and let the caller regenerate.
        session.delete(entry)
        return None


def cache_put(
    session: Session,
    key: str,
    value: BaseModel,
    *,
    model: str,
    task_type: str,
    prompt_version: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> None:
    existing = session.get(LLMCacheEntry, key)
    payload = json.dumps(value.model_dump(mode="json"), ensure_ascii=False)
    if existing is not None:
        existing.response_json = payload
        return
    session.add(
        LLMCacheEntry(
            cache_key=key,
            response_json=payload,
            model=model,
            task_type=task_type,
            prompt_version=prompt_version,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    )
