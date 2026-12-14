"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Bậc thang chi phí mỗi bước (trần cứng 3 lượt gọi/bước của runtime):
  1. `fast_policy.decide` — tất định, $0.
  2. Câu hỏi hẹp (đối chiếu quy chế / nhìn kệ ảnh) với prompt ngắn riêng — 1 lượt.
  3. Planner tổng quát trên `ctx["compressed_prompt"]` — 1 lượt, cộng tối đa 1 lượt sửa JSON/ref hỏng.
Mọi hành động trả về vẫn bắt buộc đi qua `security_gate` và `execute_action`.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from harness.agent import fast_policy
from harness.runtime.types import Snapshot, StepContext

ACTION_TYPES = frozenset({
    "click_ref", "fill_ref", "select_ref", "check_ref", "navigate", "visual_triage_shelf",
    "set_lock_wheels", "request_handoff", "handoff", "wait", "done",
})
REF_ACTIONS = frozenset({"click_ref", "fill_ref", "select_ref", "check_ref"})
QUESTION_MODEL = "gemini-3.5-flash-lite"   # câu hỏi hẹp, prompt ngắn: ưu tiên đúng hơn rẻ
STUCK_REPEATS = 2


def _call(llm_tools: Mapping[str, Callable[..., Any]], **kw: Any) -> tuple[Any, str]:
    """Gọi 1 lượt chat. Lỗi NỘI DUNG (JSON hỏng) -> (None, lý do); lỗi hạ tầng/trần chi phí được ném lên nguyên vẹn."""
    try:
        resp = llm_tools["call_chat"](**kw)
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ != "LLMContentError":
            raise
        return None, "câu trả lời không phải 1 JSON object hợp lệ"
    parsed = resp.get("parsed") if isinstance(resp, Mapping) else None
    return (parsed, "") if isinstance(parsed, Mapping) else (None, "câu trả lời không phải 1 JSON object")


def _problem(parsed: Any, snapshot: Mapping[str, Any], route: Mapping[str, Any]) -> str:
    """Mô tả lỗi của hành động LLM trả về ('' nếu dùng được)."""
    if not isinstance(parsed, Mapping):
        return "không có JSON object"
    kind = str(parsed.get("type") or "")
    if kind not in ACTION_TYPES:
        return f"type {kind!r} không hợp lệ"
    if kind == "visual_triage_shelf" and not route.get("use_visual_decision"):
        return "visual_triage_shelf chưa khả dụng ở bước này"
    if kind in REF_ACTIONS:
        refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
        known = {str(r.get("ref") or "") for r in refs}
        names = [str(r.get("name") or "") for r in refs]
        if str(parsed.get("ref") or "") not in known and names.count(str(parsed.get("name") or "")) != 1:
            return f"ref {parsed.get('ref')!r} không có trong interactive_refs hiện tại"
    if kind in ("fill_ref", "select_ref") and not str(parsed.get("value") or "").strip():
        return f"{kind} thiếu value"
    return ""


def _protect_owner_code(action: dict[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Không bao giờ để LLM điền/gửi mã một lần của chủ thẻ: đổi mọi thao tác trong vùng đó thành bàn giao."""
    otp = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping) and r.get("autocomplete") == "one-time-code"]
    if not otp or action.get("type") not in REF_ACTIONS:
        return action
    target = next((r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping) and r.get("ref") == action.get("ref")), {})
    if target.get("region") != otp[0].get("region") and target.get("autocomplete") != "one-time-code":
        return action
    return {"type": "request_handoff", "ref": str(otp[0].get("ref") or ""), "reason": "ô mã một lần thuộc về chủ thẻ -> bàn giao"}


def _note_if_stuck(action: Mapping[str, Any], ctx: Any) -> None:
    """LLM lặp lại đúng hành động cũ -> bật cờ xin nâng bậc model cho bước sau (router đọc `weak_requested_upgrade`)."""
    if not isinstance(ctx, dict):
        return
    key = json.dumps([str(action.get(k) or "") for k in ("type", "name", "region", "value", "code")], ensure_ascii=False)
    seen = ctx.get("llm_action_streak")
    streak = seen[1] + 1 if isinstance(seen, (list, tuple)) and len(seen) == 2 and seen[0] == key else 1
    ctx["llm_action_streak"] = [key, streak]
    ctx["weak_requested_upgrade"] = streak >= STUCK_REPEATS


def _fast(snapshot: Snapshot, route: Mapping[str, Any], ctx: StepContext) -> dict[str, Any] | None:
    try:
        return fast_policy.decide(snapshot, route, ctx)
    except Exception:  # noqa: BLE001 — chính sách $0 hỏng thì LLM tiếp quản, không làm sập bước
        return None


def _ask_narrow(snapshot: Snapshot, ctx: StepContext, llm_tools: Mapping[str, Callable[..., Any]]) -> bool:
    """Hỏi 1 câu hẹp nếu chính sách tất định chỉ còn thiếu đúng 1 suy luận. True khi câu trả lời dùng được."""
    try:
        question = fast_policy.pending_question(snapshot, ctx)
    except Exception:  # noqa: BLE001
        question = None
    if not question:
        return False
    parsed, _ = _call(
        llm_tools,
        system_prompt=question["system"],
        user_text=question["user"],
        model=QUESTION_MODEL,
        reasoning_effort="low",
        max_output_tokens=1200,
        temperature=None,
        send_image=bool(question["send_image"]),
    )
    return fast_policy.accept_answer(ctx, question["kind"], parsed)


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Quyết định 1 hành động: tất định trước ($0), LLM sau; tối đa 3 lượt gọi.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k AgentLoop
    """
    action = _fast(snapshot, route, ctx)
    if action is None and _ask_narrow(snapshot, ctx, llm_tools):
        action = _fast(snapshot, route, ctx)
    if action is not None:
        return action

    max_out = route.get("max_output_tokens")
    request: dict[str, Any] = {
        "system_prompt": llm_tools["compose_system_prompt"](route.get("context_id")),
        "user_text": str(ctx.get("compressed_prompt") or ""),
        "model": str(route.get("model") or ""),
        "reasoning_effort": str(route.get("reasoning_effort") or "default"),
        "max_output_tokens": max_out,
        "temperature": route.get("temperature"),
        "send_image": bool(route.get("send_image", False) and not route.get("use_visual_decision", False)),
    }
    parsed, why = _call(llm_tools, **request)
    why = why or _problem(parsed, snapshot, route)
    if why:
        request["user_text"] += (
            f"\n\nCâu trả lời trước KHÔNG dùng được: {why}. "
            "Chỉ trả đúng 1 JSON object theo mẫu, ref chép nguyên từ interactive_refs hiện tại."
        )
        if max_out is not None:
            request["max_output_tokens"] = max(int(max_out) * 2, 800)   # JSON hỏng thường do bị cắt cụt
        parsed, _ = _call(llm_tools, **request)
        if _problem(parsed, snapshot, route):
            return {"type": "wait", "reason": "model trả hành động không hợp lệ 2 lần -> quan sát lại"}
    result = _protect_owner_code(dict(parsed), snapshot)
    _note_if_stuck(result, ctx)
    return result
