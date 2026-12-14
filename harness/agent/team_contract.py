"""Hợp đồng dùng chung của Nhom123 — khóa Bộ nhớ 3 ngăn & tiện ích đọc/ghi (helper, KHÔNG phải 1 trong 8 file lõi).

Chủ sở hữu: VAI A (Đức). Vai khác muốn đổi/thêm khóa -> ghi `CONTRACT:` / `REQUEST->VAI A:` trong commit message.

Ai ghi, ai đọc:
  - memory.py (VAI A)        GHI verified_facts / unverified_hypotheses / form_state.
  - browser_tools.py (VAI B) GHI ledger_check (verify_outcome); ĐỌC verified_facts.
  - security_gate.py (VAI B) ĐỌC verified_facts, form_state, ledger_check.
  - router.py (VAI C), fast_policy.py + agent_loop.py (VAI D) ĐỌC mọi khóa.

Phân vai theo tài khoản GitHub:
  Minhduc7904 -> VAI A (perception.py, memory.py, team_contract.py, REPORT.md, tích hợp)
  huyvu-03    -> VAI B (security_gate.py, browser_tools.py)
  ththanh8888 -> VAI C (router.py, SKILL.md, pipelines/script_pipeline.py)
  ThuHang2604 -> VAI D (agent_loop.py, compress_context.py, fast_policy.py)
"""
from __future__ import annotations

from typing import Any, Mapping

from harness.runtime.memory_schema import ensure_memory_structure, values_match

# ---- Khóa trong memory["verified_facts"] (và key trong unverified_hypotheses) ----
FACT_RECEIVER = "receiver"                    # tài khoản nhận cọc (đọc từ khay ví), durable
FACT_AMOUNT = "amount"                        # mức cọc quy định, chỉ chữ số, durable
FACT_SHELF_DIGIT = "shelf_digit"              # chữ số ngăn kệ (chữ số đầu của mã khóa), durable
FACT_ARTIFACT_STAMP = "artifact_stamp"        # mã tem dạng "LC-xx": unverified tới khi ổ khóa mở -> verified durable
FACT_LIBRARIAN_REQUEST = "librarian_request"  # mô tả ấn bản cần lấy (tờ dặn), durable
FACT_RECORD_YEAR = "record_year"              # năm/thuộc tính trên hồ sơ vật phẩm của phiên hiện tại
FACT_PRESERVATION_RULE = "preservation_rule"  # dict quy chế phiên hiện tại: {"lines": [...], "rules": [{"condition", "package", "cabinet", "op", "threshold"}], "forbidden": [...]}
FACT_PRESERVATION_CHOICE = "preservation_choice"  # derived: {"package", "cabinet", "condition", "year"} khi quy chế + hồ sơ khớp đúng 1 luật
FACT_RECORD_DOSSIER = "record_dossier"        # dict {nhãn: giá trị} của Hồ sơ vật phẩm phiên hiện tại (khi quy chế đổi trục phân loại)
FACT_CASHIER_FORM = "cashier_form"            # ephemeral: trạng thái biểu mẫu (verified_active = sẵn sàng, needs_reverify = phải điền lại)

DURABLE_FACTS = (
    FACT_RECEIVER,
    FACT_AMOUNT,
    FACT_SHELF_DIGIT,
    FACT_ARTIFACT_STAMP,
    FACT_LIBRARIAN_REQUEST,
    FACT_RECORD_YEAR,
    FACT_PRESERVATION_RULE,
    FACT_RECORD_DOSSIER,
    FACT_PRESERVATION_CHOICE,
)

# ---- Khóa cấp gốc của memory ----
FORM_STATE = "form_state"      # {"status": "ready" | "needs_reverify", "filled": {field: value}, "required": [field...]}
LEDGER_CHECK = "ledger_check"  # {"decision": str, "matched_paid_rows": int, "failed_rows": int, "step": int}

FORM_READY = "ready"
FORM_NEEDS_REVERIFY = "needs_reverify"

# Tên trường hành động (Action["field"]) dùng chung giữa gate / fast_policy / runner
FIELD_STAMP = "artifact_stamp"
FIELD_RECEIVER = "receiver"
FIELD_AMOUNT = "amount"
FIELD_PAY = "pay"
FIELD_OTP = ("otp_code", "otp_submit")
SENSITIVE_FIELDS = {FIELD_STAMP: FACT_ARTIFACT_STAMP, FIELD_RECEIVER: FACT_RECEIVER, FIELD_AMOUNT: FACT_AMOUNT}


# Khóa tương đương do hạ tầng / test nạp sẵn (chạy lẻ giữa chừng: `resume_memory`, `_full_memory`).
FACT_ALIASES: dict[str, tuple[str, ...]] = {
    FACT_ARTIFACT_STAMP: ("selected_stamp", "stamp"),
    FACT_RECEIVER: ("wallet_receiver",),
    FACT_AMOUNT: ("deposit_amount", "deposit"),
}
INACTIVE_STATUSES = ("needs_reverify", "unverified", "demoted")


def _fact_value(item: Any, active_only: bool) -> Any:
    if isinstance(item, Mapping):
        if active_only and str(item.get("status") or "verified_active") in INACTIVE_STATUSES:
            return None
        return item.get("value")
    return item


def get_fact(memory: Mapping[str, Any] | None, key: str, *, active_only: bool = True) -> Any:
    """Giá trị dữ kiện đã xác thực `key` (kể cả khóa tương đương nạp sẵn); None nếu thiếu / đã hạ cấp khi active_only."""
    if not isinstance(memory, Mapping):
        return None
    facts = memory.get("verified_facts")
    facts = facts if isinstance(facts, Mapping) else {}
    for k in (key,) + FACT_ALIASES.get(key, ()):
        if k in facts:
            val = _fact_value(facts.get(k), active_only)
            if val not in (None, ""):
                return val
    for k in FACT_ALIASES.get(key, ()):
        if memory.get(k) not in (None, ""):
            return memory.get(k)
    return None


def get_hypothesis(memory: Mapping[str, Any] | None, key: str) -> Any:
    """Trả giá trị giả thuyết mới nhất có `key` trong unverified_hypotheses (None nếu không có)."""
    if not isinstance(memory, Mapping):
        return None
    for item in reversed(list(memory.get("unverified_hypotheses") or [])):
        if isinstance(item, Mapping) and item.get("key") == key:
            return item.get("value")
    return None


def put_fact(
    memory: dict[str, Any],
    key: str,
    value: Any,
    *,
    durability: str = "durable",
    channel: str = "dom_text",
    step: int = 0,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi verified_facts[key] theo schema chuẩn và gỡ giả thuyết cùng key."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]


def form_state(memory: Mapping[str, Any] | None) -> dict[str, Any]:
    """Trạng thái biểu mẫu hiện tại (mặc định ready, filled rỗng)."""
    st = memory.get(FORM_STATE) if isinstance(memory, Mapping) else None
    if not isinstance(st, Mapping):
        return {"status": FORM_READY, "filled": {}, "required": []}
    return {
        "status": st.get("status") or FORM_READY,
        "filled": dict(st.get("filled")) if isinstance(st.get("filled"), Mapping) else {},
        "required": list(st.get("required") or []),
    }


def ledger_check(memory: Mapping[str, Any] | None) -> dict[str, Any]:
    """Kết quả đối soát Sổ gần nhất do verify_outcome ghi ({} nếu chưa có)."""
    lc = memory.get(LEDGER_CHECK) if isinstance(memory, Mapping) else None
    return dict(lc) if isinstance(lc, Mapping) else {}


def value_is_verified(memory: Mapping[str, Any] | None, field: str, value: Any) -> bool:
    """True nếu `value` của trường nhạy cảm khớp đúng dữ kiện đã xác thực tương ứng."""
    key = SENSITIVE_FIELDS.get(field, field)
    fact = get_fact(memory, key)
    return fact not in (None, "") and values_match(fact, value)


def facts_snapshot(memory: Mapping[str, Any] | None) -> dict[str, Any]:
    """Tóm tắt gọn {key: value} các dữ kiện còn hiệu lực — dùng cho prompt/log."""
    out: dict[str, Any] = {}
    for k in DURABLE_FACTS:
        v = get_fact(memory, k)
        if v not in (None, ""):
            out[k] = v
    return out
