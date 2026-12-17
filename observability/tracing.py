"""
Splunk Agent Observability wiring for the bot's agent loop.

Maps onto the SDK's session -> trace -> span hierarchy:
- one session per Slack thread (external_id = hashed thread_id), so a whole
  conversation groups together
- one trace per agent.run() call (one Slack message)
- one agent span per trace, holding an LLM span per model call and a
  tool/retriever span per tool call as children

Every call here is best-effort: a Splunk/SDK failure is logged and
swallowed, never raised, so telemetry can never break the bot.
"""
import hashlib
import logging
import os
from typing import Optional

from splunk_ao import splunk_ao_context

from .redact import redact_json, truncate

_logger = logging.getLogger(__name__)
_enabled = False


def init() -> None:
    """Initialise the SDK once at startup. No-ops if SPLUNK_AO_REALM /
    SPLUNK_AO_O11Y_TOKEN aren't set, so the bot runs fine without Splunk
    configured (e.g. local dev)."""
    global _enabled
    if not (os.environ.get("SPLUNK_AO_REALM") and os.environ.get("SPLUNK_AO_O11Y_TOKEN")):
        _logger.info("SPLUNK_AO_REALM/SPLUNK_AO_O11Y_TOKEN not set — Splunk tracing disabled.")
        return
    try:
        splunk_ao_context.init(
            project=os.environ.get("SPLUNK_AO_PROJECT", "it-assistant"),
            agent_stream=os.environ.get("SPLUNK_AO_AGENT_STREAM", "dev"),
        )
        _enabled = True
        _logger.info("Splunk Agent Observability tracing enabled.")
    except Exception:
        _logger.warning("Failed to initialise Splunk Agent Observability — tracing disabled.", exc_info=True)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def start_turn(thread_id: Optional[str], user_message: str) -> None:
    """Open a session (per Slack thread) + trace + top-level agent span for one agent.run() call."""
    if not _enabled:
        return
    try:
        logger = splunk_ao_context.get_logger_instance()
        session_key = _hash(thread_id) if thread_id else None
        logger.start_session(name=session_key, external_id=session_key)
        logger.start_trace(name="agent.run")
        logger.add_agent_span(input=truncate(user_message), name="agent.run")
    except Exception:
        _logger.warning("Splunk AO start_turn failed", exc_info=True)


def log_llm_call(
    incremental_input,
    response_text: str,
    model: str,
    input_tokens: Optional[int],
    output_tokens: Optional[int],
    duration_ns: int,
    finish_reason: Optional[str],
) -> None:
    if not _enabled:
        return
    try:
        logger = splunk_ao_context.get_logger_instance()
        total = (input_tokens or 0) + (output_tokens or 0)
        logger.add_llm_span(
            input=redact_json(incremental_input),
            output=truncate(response_text or ""),
            model=model,
            num_input_tokens=input_tokens,
            num_output_tokens=output_tokens,
            total_tokens=total,
            duration_ns=duration_ns,
            status_code=200,
            finish_reason=finish_reason,
        )
    except Exception:
        _logger.warning("Splunk AO log_llm_call failed", exc_info=True)


def log_tool_call(name: str, inputs: dict, result, duration_ns: int, error: Optional[Exception]) -> None:
    if not _enabled:
        return
    try:
        logger = splunk_ao_context.get_logger_instance()
        status_code = 500 if error else 200
        output = truncate(str(error)) if error else redact_json(result)
        span_fn = logger.add_retriever_span if name == "search_incidents" else logger.add_tool_span
        span_fn(
            input=redact_json(inputs),
            output=output,
            name=name,
            duration_ns=duration_ns,
            status_code=status_code,
        )
    except Exception:
        _logger.warning("Splunk AO log_tool_call failed", exc_info=True)


def conclude_turn(output_text: str, status_code: int = 200) -> None:
    """Conclude the agent span + trace and flush. Call on every return path of agent.run()."""
    if not _enabled:
        return
    try:
        logger = splunk_ao_context.get_logger_instance()
        logger.conclude(output=truncate(output_text or ""), status_code=status_code, conclude_all=True)
        logger.flush()
    except Exception:
        _logger.warning("Splunk AO conclude_turn failed", exc_info=True)
