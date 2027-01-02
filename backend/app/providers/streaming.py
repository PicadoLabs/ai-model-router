import json
from typing import Any, AsyncGenerator, Dict

import httpx

from app.config.settings import get_settings
from app.providers.base import StreamEvent

settings = get_settings()

PREMATURE_EOF_MESSAGE = "upstream stream ended before a terminal completion event"


def _extract_upstream_error(data: Any) -> str:
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error)


async def iter_openai_compatible_stream_events(
    *,
    endpoint: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    provider_label: str,
) -> AsyncGenerator[StreamEvent, None]:
    """
    Parses an OpenAI-compatible SSE chat completion stream into structured events.

    A stream only counts as complete when the upstream sends a `finish_reason` or the
    `[DONE]` sentinel. Non-2xx responses, upstream `error` payloads, transport failures,
    and EOF before a terminal event are reported as explicit error events so callers
    never mistake truncated output for a successful completion.
    """
    finish_reason = None
    completed = False
    try:
        async with httpx.AsyncClient(timeout=settings.PROVIDER_TIMEOUT_SECONDS) as client:
            async with client.stream("POST", endpoint, json=payload, headers=headers) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        completed = True
                        break
                    data = json.loads(data_str)
                    if isinstance(data, dict) and data.get("error"):
                        yield StreamEvent(
                            error=f"{provider_label} streaming error: {_extract_upstream_error(data)}"
                        )
                        return
                    choices = (data.get("choices") or []) if isinstance(data, dict) else []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = (choice.get("delta") or {}).get("content") or ""
                    if delta:
                        yield StreamEvent(delta=delta)
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                        completed = True
                        break
    except Exception as exc:
        if not completed:
            yield StreamEvent(
                error=f"{provider_label} streaming error: {str(exc) or type(exc).__name__}"
            )
            return

    if not completed:
        yield StreamEvent(error=f"{provider_label} streaming error: {PREMATURE_EOF_MESSAGE}")
        return
    yield StreamEvent(finish_reason=finish_reason or "stop")
