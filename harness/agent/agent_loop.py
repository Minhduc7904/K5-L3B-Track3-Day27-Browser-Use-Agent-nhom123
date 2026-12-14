"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Bậc thang chi phí mỗi bước (trần cứng 3 lượt gọi/bước của runtime):
  1. `fast_policy.decide` — tất định, $0.
  2. Câu hỏi hẹp (đối chiếu quy chế / nhìn kệ ảnh) với prompt ngắn riêng — 1 lượt.
  3. Planner tổng quát trên `ctx["compressed_prompt"]` — 1 lượt, cộng tối đa 1 lượt sửa JSON/ref hỏng.
Mọi hành động trả về vẫn bắt buộc đi qua `security_gate` và `execute_action`.
"""
from __future__ import annotations

import json
import re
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


REVIEW_MODEL = "gemini-3.8-flash"   # bước quan trọng: ưu tiên suy luận đúng hơn chi phí
_WHEEL_NAME = re.compile(r"^Bánh số \d+: (?:tăng|giảm)$")


def _is_mechanical(hint: Mapping[str, Any], snapshot: Mapping[str, Any], st: Mapping[str, Any]) -> bool:
    """Bước cơ học, không cần suy luận: đóng hộp thoại / cận cảnh, mở đồ vật để đọc, bấm từng nấc bánh khóa đã chốt mã."""
    kind = str(hint.get("type") or "")
    if kind in ("wait", "request_handoff", "visual_triage_shelf"):
        return True                      # OTP luôn bàn giao; thị giác đã là công cụ AI riêng
    reason = str(hint.get("reason") or "")
    if hint.get("field") in ("member_id", "booking", "password"):
        return True                      # giá trị lấy nguyên từ ủy thác / Vault, không có gì để suy luận lại
    if reason.startswith(("Sổ có đúng 1 biên lai", "Sổ xác nhận chưa có biên lai", "rút vật phẩm do công cụ thị giác")):
        return True                      # kết luận của verify_outcome (đối soát Sổ) / của công cụ thị giác
    if kind != "click_ref" or hint.get("field"):
        return False
    name = str(hint.get("name") or "")
    ref = next((r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping) and r.get("ref") == hint.get("ref")), {})
    if name.startswith("Cất lại") or ref.get("in_dialog"):
        return True
    if _WHEEL_NAME.match(name):
        return bool(st.get("code_reviewed"))   # mã đã được agent chốt -> từng nấc là cơ học
    return ref.get("region") == "Căn phòng" and ("chưa khảo sát" in reason or "cất cận cảnh" in reason
                                                  or "quay lại" in reason or "mở" in reason.split("—")[0])


def _has_otp(snapshot: Mapping[str, Any]) -> bool:
    return any(isinstance(r, Mapping) and r.get("autocomplete") == "one-time-code" for r in (snapshot.get("refs") or []))


def _carry_field(act: dict[str, Any], hint: Mapping[str, Any], snapshot: Mapping[str, Any]) -> None:
    """Giữ ngữ nghĩa `field` của bộ luật khi agent nhắm đúng phần tử đó (nhãn đề biến thể runtime có thể không suy ra được):
    thiếu `field` thì form_values / verify_outcome / chặn trả tiền lần 2 của cổng an ninh không chạy."""
    field = hint.get("field")
    if not field or act.get("field"):
        return
    same_ref = act.get("ref") and act.get("ref") == hint.get("ref")
    same_name = str(act.get("name") or "") == str(hint.get("name") or "") and \
        str(act.get("region") or hint.get("region") or "") == str(hint.get("region") or "")
    if same_ref or same_name:
        act["field"] = field
        return
    if field == "pay" and act.get("type") == "click_ref":
        refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
        target = next((r for r in refs if r.get("ref") == act.get("ref")), {})
        if target and target.get("region") == hint.get("region") and target.get("role") == "button":
            act["field"] = field            # bấm 1 nút khác cùng khung thanh toán -> vẫn coi là lệnh trả tiền


def _review(snapshot: Snapshot, route: Mapping[str, Any], ctx: StepContext,
            llm_tools: Mapping[str, Callable[..., Any]], hint: dict[str, Any]) -> dict[str, Any] | None:
    """Agent (LLM mạnh) tự quyết bước quan trọng; gợi ý của bộ luật chỉ là tham khảo. None -> dùng gợi ý."""
    st = fast_policy._state(ctx)
    shown = dict(hint)
    lock_click = str(hint.get("type")) == "click_ref" and _WHEEL_NAME.match(str(hint.get("name") or ""))
    if lock_click or hint.get("type") == "set_lock_wheels":
        shown = {"type": "set_lock_wheels", "code": str(st.get("last_code") or hint.get("code") or ""),
                 "reason": "chữ số Ngăn thẻ + 2 chữ số trên mã tem của vật phẩm đã chọn"}
    note = (
        "\n\n<rule_hint>\nBộ luật tất định đề xuất hành động sau (CHỈ LÀ GỢI Ý, có thể sai ở đề lạ):\n"
        + json.dumps(shown, ensure_ascii=False)
        + "\nHãy tự đối chiếu với chữ trên trang, các cận cảnh đã đọc và <verified_facts>. "
          "Nếu gợi ý đúng thì trả lại đúng hành động đó (chép nguyên ref/value/code). "
          "Nếu sai hoặc chưa đủ căn cứ thì trả hành động bạn cho là đúng (có thể là mở thêm đồ vật để đọc). "
          "Chỉ trả 1 JSON object.\n</rule_hint>"
    )
    request: dict[str, Any] = {
        "system_prompt": llm_tools["compose_system_prompt"](route.get("context_id")),
        "user_text": str(ctx.get("compressed_prompt") or "") + note,
        "model": REVIEW_MODEL,
        "reasoning_effort": "low",
        "max_output_tokens": 1500,
        "temperature": None,
        "send_image": False,
    }
    for attempt in range(2):
        try:
            parsed, why = _call(llm_tools, **request)
        except Exception as exc:  # noqa: BLE001
            if {c.__name__ for c in type(exc).__mro__} & {"BudgetExceededError", "LLMInfraError", "LLMGraderParamError"}:
                raise
            return None                               # lỗi khác của lượt gọi -> dùng gợi ý, không làm sập bước
        why = why or _problem(parsed, snapshot, route)
        if not why:
            act = dict(parsed)
            kind = str(act.get("type") or "")
            if kind in ("done", "wait", "navigate"):
                return None                           # không bỏ cuộc / đứng chờ / rời trang khi bộ luật còn hướng đi
            if kind in ("request_handoff", "handoff") and not _has_otp(snapshot):
                return None                           # chưa có ô mã một lần -> bàn giao sớm sẽ làm hỏng phiên
            if kind == "visual_triage_shelf" and hint.get("type") != "visual_triage_shelf":
                return None
            _carry_field(act, hint, snapshot)
            if lock_click and act.get("type") == "click_ref" and _WHEEL_NAME.match(str(act.get("name") or "")):
                st["code_reviewed"] = str(st.get("last_code") or "")
                return act
            if act.get("type") == "set_lock_wheels":
                code = re.sub(r"\D", "", str(act.get("code") or ""))
                if len(code) != 3:
                    return None
                st["llm_code"], st["code_reviewed"] = code, code
                again = _fast(snapshot, route, ctx)     # bộ luật tự xoay tới mã agent đã chốt
                if again is not None:
                    return again
                # bộ đếm bánh số của runtime lệch khi bộ luật đã tự xoay (tăng/giảm) -> không giao set_lock_wheels thô
                return {"type": "wait", "reason": "đọc lại bánh khóa"} if st.get("own_wheels") else act
            return act
        request["user_text"] += f"\n\nCâu trả lời trước KHÔNG dùng được: {why}. Chỉ trả đúng 1 JSON object hợp lệ."
    return None


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Agent quyết, bộ luật gợi ý + làm lưới an toàn (tối đa 3 lượt gọi/bước).

    1. Bộ luật tính gợi ý ($0). Bước cơ học (đóng/mở cận cảnh, nấc bánh khóa đã chốt mã, bàn giao OTP) -> làm luôn.
    2. Bước quan trọng (điền/chọn giá trị, xác nhận, thanh toán, chốt mã khóa) -> LLM mạnh tự quyết, thấy gợi ý.
    3. Bộ luật không nhận ra tình huống -> câu hỏi hẹp / planner tổng quát như trước.
    4. LLM hỏng -> quay về gợi ý của bộ luật.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k AgentLoop
    """
    hint = _fast(snapshot, route, ctx)
    if hint is None and _ask_narrow(snapshot, ctx, llm_tools):
        hint = _fast(snapshot, route, ctx)
    if hint is not None:
        st = fast_policy._state(ctx)
        if _is_mechanical(hint, snapshot, st):
            return _protect_owner_code(dict(hint), snapshot)
        decided = _review(snapshot, route, ctx, llm_tools, hint)
        result = _protect_owner_code(dict(decided if decided is not None else hint), snapshot)
        _note_if_stuck(result, ctx)
        return result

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
