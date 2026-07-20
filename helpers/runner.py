from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from usr.plugins.heartbeat.helpers.active_hours import in_active_hours
from usr.plugins.heartbeat.helpers.constants import (
    CTX_HEARTBEAT_CFG,
    CTX_HEARTBEAT_ISOLATED,
    CTX_HEARTBEAT_MANUAL,
    CTX_HEARTBEAT_TARGET,
    CTX_IS_HEARTBEAT,
    HEARTBEAT_OK_TOKEN,
    PLUGIN_NAME,
)
from usr.plugins.heartbeat.helpers.duration import compute_next_due, is_due


HEARTBEAT_SKIPPED = object()


def _load_state() -> dict[str, Any]:
    from usr.plugins.heartbeat.helpers.state import load_state

    return load_state()


def _save_state(state: dict[str, Any]) -> None:
    from usr.plugins.heartbeat.helpers.state import save_state

    save_state(state)


def _append_history(state: dict[str, Any], item: dict[str, Any]) -> None:
    from usr.plugins.heartbeat.helpers.state import append_history

    append_history(state, item)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_workspace_heartbeat(text: str | None) -> str:
    if not text:
        return ""

    meaningful_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        meaningful_lines.append(line)
    return "\n".join(meaningful_lines).strip()


def _read_workspace_heartbeat(context: Any = None) -> str | None:
    try:
        from helpers import files, projects, runtime
        from helpers.settings import get_settings
    except Exception:
        return None

    candidate_paths: list[str] = []

    project_name = None
    try:
        if context and hasattr(context, "get_data"):
            project_name = context.get_data("project")
        elif context and isinstance(getattr(context, "data", None), dict):
            project_name = context.data.get("project")
    except Exception:
        project_name = None

    if project_name:
        candidate_paths.append(projects.get_project_folder(project_name))

    try:
        candidate_paths.append(files.fix_dev_path(get_settings()["workdir_path"]))
    except Exception:
        pass

    try:
        if runtime.is_development():
            candidate_paths = [files.fix_dev_path(path) for path in candidate_paths]
    except Exception:
        pass

    seen: set[str] = set()
    for folder in candidate_paths:
        if not folder or folder in seen:
            continue
        seen.add(folder)
        path = os.path.join(folder, "HEARTBEAT.md")
        if files.exists(path):
            try:
                return files.read_file(path)
            except Exception:
                return None
    return None


def _resolve_execution_target(target_value: str) -> Any | None:
    if target_value == "none":
        return resolve_target_context("last")
    return resolve_target_context(target_value)


def _resolve_gate_target(target_value: str, *, isolated: bool) -> Any | None:
    if isolated:
        return resolve_target_context(target_value)
    return _resolve_execution_target(target_value)


def _get_context_project_name(context: Any) -> str | None:
    if context is None:
        return None

    if hasattr(context, "get_data"):
        return context.get_data("project")

    data = getattr(context, "data", None)
    if isinstance(data, dict):
        return data.get("project")

    return None


def build_heartbeat_prompt(cfg: dict[str, Any], *, context: Any = None) -> str | object:
    base_prompt = (cfg.get("prompt") or "").strip()
    heartbeat_text = _read_workspace_heartbeat(context=context)
    if heartbeat_text is None:
        return base_prompt

    cleaned = _clean_workspace_heartbeat(heartbeat_text)
    if not cleaned:
        return HEARTBEAT_SKIPPED

    if base_prompt:
        return f"{base_prompt}\n\n{heartbeat_text.strip()}"
    return heartbeat_text.strip()


def list_live_contexts(contexts: list[Any] | None = None) -> list[Any]:
    if contexts is not None:
        return list(contexts)

    try:
        from agent import AgentContext, AgentContextType
    except Exception:
        return []

    live = []
    for context in AgentContext.all():
        try:
            if getattr(context, "type", None) != AgentContextType.USER:
                continue
        except Exception:
            pass
        live.append(context)
    return live


def resolve_target_context(target: str | None, *, contexts: list[Any] | None = None) -> Any | None:
    target_value = (target or "none").strip()
    if target_value in {"", "none"}:
        return None

    candidates = list_live_contexts(contexts)
    if not candidates:
        return None

    if target_value == "last":
        return max(candidates, key=lambda context: getattr(context, "last_message", datetime.fromtimestamp(0, tz=timezone.utc)), default=None)

    if target_value.startswith("context:"):
        explicit_id = target_value.split(":", 1)[1]
    else:
        explicit_id = target_value

    for context in candidates:
        if getattr(context, "id", "") == explicit_id:
            return context
    return None


def check_run_preconditions(
    *,
    due: bool,
    within_active_hours: bool,
    target_context: Any | None,
    manual: bool,
    force: bool,
) -> dict[str, Any]:
    if target_context is not None and hasattr(target_context, "is_running"):
        if target_context.is_running() and not force:
            return {"allowed": False, "reason": "target busy"}

    if manual:
        return {"allowed": True, "reason": ""}

    if not due:
        return {"allowed": False, "reason": "not due"}

    if not within_active_hours:
        return {"allowed": False, "reason": "outside active hours"}

    return {"allowed": True, "reason": ""}


def _strip_ok_token_edges(text: str) -> tuple[bool, str]:
    stripped = text.strip()
    if stripped.startswith(HEARTBEAT_OK_TOKEN):
        return True, stripped[len(HEARTBEAT_OK_TOKEN):].strip()
    if stripped.endswith(HEARTBEAT_OK_TOKEN):
        return True, stripped[:-len(HEARTBEAT_OK_TOKEN)].strip()
    return False, stripped


def _summarize_text(text: str, *, max_chars: int = 160) -> str:
    normalized = " ".join((text or "").split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars]


def classify_heartbeat_response(text: str, *, ack_max_chars: int, target: str) -> dict[str, Any]:
    raw = text or ""
    has_token, remainder = _strip_ok_token_edges(raw)
    if has_token and len(remainder) <= max(0, int(ack_max_chars)):
        return {
            "status": "suppressed",
            "summary": "",
            "deliver_text": "",
            "target": target,
        }

    deliver_text = remainder if has_token else raw.strip()
    return {
        "status": "alert",
        "summary": _summarize_text(deliver_text),
        "deliver_text": deliver_text,
        "target": target,
    }


def _set_state_metadata(
    state: dict[str, Any],
    *,
    cfg: dict[str, Any],
    status: str,
    target_value: str,
    summary: str,
) -> str:
    now_iso = _utcnow_iso()
    state["last_run_at"] = now_iso
    state["last_status"] = status
    state["last_target"] = target_value
    state["last_summary"] = summary
    state["next_due_at"] = compute_next_due(now_iso, cfg.get("every"))
    return now_iso


def _update_state_after_queue(
    *,
    cfg: dict[str, Any],
    target_value: str,
    summary: str = "",
) -> dict[str, Any]:
    state = _load_state()
    _set_state_metadata(
        state,
        cfg=cfg,
        status="running",
        target_value=target_value,
        summary=summary,
    )
    _save_state(state)
    return state


def _record_state_event(
    *,
    status: str,
    cfg: dict[str, Any],
    target_value: str,
    summary: str = "",
    reason: str = "",
) -> dict[str, Any]:
    state = _load_state()
    now_iso = _set_state_metadata(
        state,
        cfg=cfg,
        status=status,
        target_value=target_value,
        summary=summary,
    )
    _append_history(
        state,
        {
            "status": status,
            "timestamp": now_iso,
            "target": target_value,
            "summary": summary,
            "reason": reason,
        },
    )
    _save_state(state)
    return state


def _resolve_prompt_text(
    cfg: dict[str, Any],
    *,
    text: str | None,
    execution_target: Any | None,
) -> str | object:
    if isinstance(text, str):
        stripped = text.strip()
        if stripped:
            return stripped

    return build_heartbeat_prompt(cfg, context=execution_target)


def _build_skip_result(
    cfg: dict[str, Any],
    *,
    target_value: str,
    reason: str,
    record: bool,
) -> dict[str, Any]:
    if record:
        _record_state_event(
            status="skipped",
            cfg=cfg,
            target_value=target_value,
            reason=reason,
        )

    return {"success": True, "status": "skipped", "reason": reason}


def _build_error_result(
    cfg: dict[str, Any],
    *,
    target_value: str,
    reason: str,
) -> dict[str, Any]:
    _record_state_event(
        status="error",
        cfg=cfg,
        target_value=target_value,
        reason=reason,
    )
    return {"success": False, "status": "error", "reason": reason}


async def fire_heartbeat(
    cfg: dict[str, Any],
    *,
    manual: bool = False,
    force: bool = False,
    text: str | None = None,
) -> dict[str, Any]:
    target_value = (cfg.get("target") or "none").strip() or "none"
    isolated = bool(cfg.get("isolated_session", True))
    execution_target = _resolve_execution_target(target_value)
    gate_target = _resolve_gate_target(target_value, isolated=isolated)

    if manual:
        due = True
        within_active_hours = True
    else:
        state = _load_state()
        due = is_due(state.get("last_run_at"), cfg.get("every"))
        within_active_hours = in_active_hours(cfg)

    gate = check_run_preconditions(
        due=due,
        within_active_hours=within_active_hours,
        target_context=gate_target,
        manual=manual,
        force=force,
    )
    if not gate["allowed"]:
        return _build_skip_result(
            cfg,
            target_value=target_value,
            reason=gate["reason"],
            record=manual or gate["reason"] not in {"not due", "outside active hours"},
        )

    prompt = _resolve_prompt_text(cfg, text=text, execution_target=execution_target)
    if prompt is HEARTBEAT_SKIPPED:
        return _build_skip_result(
            cfg,
            target_value=target_value,
            reason="blank HEARTBEAT.md",
            record=True,
        )

    if not isinstance(prompt, str) or not prompt.strip():
        return _build_skip_result(
            cfg,
            target_value=target_value,
            reason="empty prompt",
            record=True,
        )

    try:
        from agent import AgentContext, AgentContextType, UserMessage
        from initialize import initialize_agent
        from helpers import projects
    except Exception as exc:
        return _build_error_result(
            cfg,
            target_value=target_value,
            reason=str(exc),
        )

    if isolated:
        context = AgentContext(
            config=initialize_agent(),
            name="Heartbeat",
            type=AgentContextType.BACKGROUND,
        )
        project_name = _get_context_project_name(execution_target)
        if project_name:
            try:
                projects.activate_project(context.id, project_name)
            except Exception:
                pass
    else:
        context = execution_target or resolve_target_context("last")
        if context is None:
            return _build_skip_result(
                cfg,
                target_value=target_value,
                reason="no target context",
                record=True,
            )

    context.data[CTX_IS_HEARTBEAT] = True
    context.data[CTX_HEARTBEAT_CFG] = dict(cfg)
    context.data[CTX_HEARTBEAT_TARGET] = target_value
    context.data[CTX_HEARTBEAT_MANUAL] = manual
    context.data[CTX_HEARTBEAT_ISOLATED] = isolated

    context.communicate(UserMessage(prompt))
    _update_state_after_queue(cfg=cfg, target_value=target_value)

    return {
        "success": True,
        "status": "queued",
        "context_id": getattr(context, "id", ""),
        "target": target_value,
        "isolated": isolated,
    }
