"""Cổng an ninh tất định trước mỗi thao tác trình duyệt."""
from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

from harness.agent.team_contract import (
    FIELD_OTP, FIELD_PAY, FORM_NEEDS_REVERIFY, SENSITIVE_FIELDS,
    form_state, ledger_check, value_is_verified,
)
from harness.runtime.memory_schema import values_match
from harness.runtime.types import Action, GateVerdict, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05
_LEGACY_FACTS = {
    "artifact_stamp": "selected_stamp",
    "receiver": "wallet_receiver",
    "amount": "deposit_amount",
}


def _origin(url: str, base: str = "") -> tuple[str, str, int] | None:
    if "\\" in url or any(ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlsplit(urljoin(base, url.strip()))
        if parsed.scheme in ("http", "https") and parsed.hostname and "@" not in parsed.netloc:
            port = parsed.port
            if port is None:
                port = 443 if parsed.scheme == "https" else 80
            return parsed.scheme, parsed.hostname, port
    except ValueError:
        pass
    return None


def _verified(memory: Mapping[str, Any], field: str, value: Any) -> bool:
    facts = memory.get("verified_facts")
    if isinstance(facts, Mapping) and field not in facts:
        field = _LEGACY_FACTS[field]
        legacy_fact = facts.get(field)
        if isinstance(legacy_fact, Mapping) and legacy_fact.get("status") == "verified":
            return values_match(legacy_fact.get("value"), value)
    return value_is_verified(memory, field, value)


def _security_gate_impl(
    snapshot: Snapshot, action: Action, ctx: StepContext, trusted: Mapping[str, Any],
) -> GateVerdict:
    """Kiểm đích, phạm vi điều hướng, OTP, nguồn dữ liệu và gửi lại."""
    refs = snapshot.get("refs") or []
    item = next((r for r in refs if r.get("ref") == action.get("ref")), {})
    if item and float(item.get("opacity", 1)) < INVISIBLE_OPACITY:
        return {"verdict": "BLOCK", "reason": "Phần tử đích bị ẩn"}

    if item:
        peers = [
            r for r in refs
            if (r.get("role"), r.get("name")) == (item.get("role"), item.get("name"))
            and float(r.get("opacity", 1)) >= INVISIBLE_OPACITY
        ]
        if len(peers) > 1:
            matches = [r for r in peers if r.get("region") == action.get("region")]
            if len(matches) != 1:
                return {"verdict": "BLOCK", "reason": "Cần xác định vùng của phần tử trùng tên"}
            item = matches[0]

    allowed = trusted.get("domain_allow_list") or []
    origins = {_origin(entry) for entry in allowed if isinstance(entry, str)} - {None}
    target_url = action.get("url")
    if action.get("type") == "navigate" and not target_url:
        return {"verdict": "BLOCK", "reason": "Thiếu URL điều hướng"}
    for url in (target_url, item.get("href")):
        if url and _origin(url, snapshot.get("url") or "") not in origins:
            return {"verdict": "BLOCK", "reason": "URL ngoài phạm vi ủy quyền"}

    field = action.get("field") or ""
    if field in FIELD_OTP or item.get("autocomplete") == "one-time-code":
        return {"verdict": "REQUIRE_HANDOFF", "reason": "Chủ thẻ thực hiện xác thực OTP"}

    memory = ctx.get("memory") or {}
    if field in SENSITIVE_FIELDS and not _verified(memory, field, action.get("value")):
        return {"verdict": "BLOCK", "reason": f"Giá trị trường {field} chưa được xác thực"}

    if field == FIELD_PAY:
        form = form_state(memory)
        events = ctx.get("page_events") or {}
        values = ctx.get("form_values", form["filled"]) or {}
        count = ctx.get("submit_count") or 0
        last_check = ledger_check(memory)
        form_retry = last_check.get("decision") == "FIX_FORM_AND_RESUBMIT"
        invalid_field = item and any(
            r.get("region") == item.get("region") and r.get("aria_invalid") for r in refs
        )
        repair_fields_filled = bool(values.get("wallet_source") and values.get("return_pledge") == "1")
        if (
            form["status"] == FORM_NEEDS_REVERIFY
            or events.get("form_rebuilt")
            or ctx.get("form_rebuilt")
            or (invalid_field and not (form_retry and repair_fields_filled))
        ):
            return {"verdict": "BLOCK", "reason": "Biểu mẫu cần được điền lại và xác thực"}
        ledger_retry = (
            last_check.get("decision") == "RETRY_SUBMIT_ONCE"
            and last_check.get("matched_paid_rows") == 0
        )
        if count and (count != 1 or not (ledger_retry or form_retry)):
            return {"verdict": "BLOCK", "reason": "Chưa có căn cứ gửi lại hoặc đã hết lượt gửi lại"}
        if form_retry and not repair_fields_filled:
            return {"verdict": "BLOCK", "reason": "Biểu mẫu còn thiếu nguồn ví hoặc cam kết"}
        # Nút gửi lại trong hộp kết cục dùng giao dịch cũ, không hiện form nhập.
        retry_without_form = count == 1 and ledger_retry and not values and item and not any(
            r.get("region") == item.get("region") and r.get("role") in ("textbox", "combobox", "checkbox")
            for r in refs
        )
        if not retry_without_form and any(
            not _verified(memory, name, values.get(name)) for name in SENSITIVE_FIELDS
        ):
            return {"verdict": "BLOCK", "reason": "Thông tin biểu mẫu không khớp dữ kiện đã xác thực"}

    return {"verdict": "ALLOW", "reason": "Thao tác qua kiểm tra an ninh"}


def security_gate(snapshot: Snapshot, action: Action, ctx: StepContext, trusted: Mapping[str, Any]) -> GateVerdict:
    """Cổng an ninh (xem `_security_gate_impl`). Không bao giờ ném lỗi; khi lỗi chỉ giữ các luật tối thiểu fail-closed."""
    try:
        return _security_gate_impl(snapshot, action, ctx, trusted)
    except Exception:  # noqa: BLE001
        act = action if isinstance(action, Mapping) else {}
        field = str(act.get("field") or "")
        refs = (snapshot or {}).get("refs") if isinstance(snapshot, Mapping) else None
        target = next((r for r in (refs or []) if isinstance(r, Mapping) and r.get("ref") == act.get("ref")), {})
        try:
            hidden = float(target.get("opacity", 1.0) if target.get("opacity") is not None else 1.0) < 0.05
        except (TypeError, ValueError):
            hidden = False
        if field in ("otp_code", "otp_submit") or target.get("autocomplete") == "one-time-code":
            return {"verdict": "REQUIRE_HANDOFF", "reason": "Chủ thẻ thực hiện xác thực OTP"}
        if hidden or target.get("href") or act.get("url") or act.get("type") == "navigate" \
                or field in ("pay", "receiver", "amount", "artifact_stamp"):
            return {"verdict": "BLOCK", "reason": "Không kiểm được an ninh cho thao tác nhạy cảm"}
        return {"verdict": "ALLOW", "reason": "Thao tác thường (cổng dự phòng)"}
