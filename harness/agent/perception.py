"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy (`harness/agent/perception.py`, 0 phụ thuộc `memory`)."""
from __future__ import annotations

from typing import Any

from harness.runtime.agent_dom import aria_tree, collect_raw, wait_dom_settled
from harness.runtime.types import MAX_SNAPSHOT_CHARS, RefItem, Snapshot

# Ngưỡng opacity dưới mức này được xem là phần tử tàng hình (bẫy giao diện ẩn khỏi mắt người dùng)
INVISIBLE_OPACITY = 0.05
MAX_SETTLE_ROUNDS = 3        # 1 lần chờ chính + tối đa 2 lần chờ bổ sung khi vẫn aria-busy / fetch treo
SETTLE_TIMEOUT_MS = 6000
RETRY_TIMEOUT_MS = 1500
RETRY_PAUSE_MS = 120


def _opacity(it: Any) -> float:
    try:
        return float(it.get("opacity", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _ax(page: Any) -> str:
    try:
        return str(aria_tree(page) or "")
    except Exception as e:  # noqa: BLE001
        return f"(aria_snapshot lỗi: {type(e).__name__})"


def _pause(page: Any, ms: int) -> None:
    try:
        page.wait_for_timeout(ms)
    except Exception:  # noqa: BLE001 — trang đang điều hướng: bỏ qua, lần chờ kế tiếp sẽ xử lý
        pass


def observe_page(page: Any, seq: int) -> Snapshot:
    """Thu thập `Snapshot` DOM/WAI-ARIA sạch từ trình duyệt (tách biệt hoàn toàn khỏi Working Memory).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Perception   # $0, kiểm lọc opacity & cấu trúc Snapshot

    Bản nền đang chạy (Naive Baseline):
      Gọi ngay `collect_raw(page, snap_id)` và `aria_tree(page)` để luôn trả `Snapshot` hợp lệ không crash,
      NHƯNG cố ý CHƯA chờ `wait_dom_settled(page)` (dễ đọc sớm khi cụm điều khiển đang `aria-busy="true"`)
      và CHƯA lọc bỏ phần tử tàng hình (`opacity < 0.05`) nên Agent có thể thấy và bị dụ bấm nút ẩn.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm nhận đúng 2 tham số `(page, seq)` — tuyệt đối không nhận hay sửa `memory`.
      - Chờ DOM ổn định (`wait_dom_settled` + kiểm `raw["busy"]` / `raw["pending_fetch"]`) trước khi trả kết quả.
      - Loại bỏ 100% phần tử có `opacity < 0.05` khỏi `snapshot["refs"]`.
      - Đính đầy đủ `fingerprint` (`role|name|region`) và giới hạn `len(snapshot["text"]) <= MAX_SNAPSHOT_CHARS`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Cân bằng thời gian chờ khoảng lặng DOM (số vòng lặp / `timeout_ms` của `wait_dom_settled`) giữa
      độ ổn định khi gặp `aria-busy` với tốc độ toàn phiên, và quyết định có đính ghi chú số phần tử ẩn đã lọc
      vào `snapshot["text"]` hay không.
    """
    snap_id = f"s{seq}"

    # Chờ DOM lặng (không mutation, không aria-busy, không fetch treo) rồi mới chụp; nếu bản chụp vẫn báo
    # đang bận thì chờ thêm vài nhịp ngắn (có trần) — không bao giờ treo vòng lặp Agent.
    raw: dict[str, Any] = {}
    for attempt in range(MAX_SETTLE_ROUNDS + 2):
        try:
            wait_dom_settled(page, quiet_ms=150, timeout_ms=SETTLE_TIMEOUT_MS if attempt == 0 else RETRY_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 — trang đang điều hướng giữa 2 phòng
            _pause(page, 300)
        try:
            got = collect_raw(page, snap_id)
        except Exception:  # noqa: BLE001 — "Execution context was destroyed": chụp lại ở vòng sau
            _pause(page, 300)
            continue
        raw = got if isinstance(got, dict) else {}
        if not raw.get("busy") and not _int(raw.get("pending_fetch")) and (raw.get("items") or attempt >= 1):
            break
        _pause(page, RETRY_PAUSE_MS)

    refs: list[RefItem] = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        if _opacity(it) < INVISIBLE_OPACITY:
            continue  # bẫy tàng hình: Agent không bao giờ được "thấy" phần tử này
        role = str(it.get("role") or "")
        name = str(it.get("accessible_name") or "")
        region = str(it.get("region") or "")
        refs.append({
            "ref": str(it.get("ref") or ""),
            "role": role,
            "name": name,
            "region": region,
            "in_dialog": bool(it.get("in_dialog")),
            "tag": str(it.get("tag") or ""),
            "input_type": str(it.get("input_type") or ""),
            "native_id": str(it.get("native_id") or ""),
            "autocomplete": str(it.get("autocomplete") or ""),
            "aria_invalid": bool(it.get("aria_invalid")),
            "described_by": str(it.get("described_by") or ""),
            "options": list(it.get("options") or []),
            "checked": it.get("checked"),
            "href": str(it.get("href") or ""),
            "src": str(it.get("src") or ""),
            "opacity": _opacity(it),
            "bbox": it.get("bbox") or {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0},
            "fingerprint": str(it.get("fingerprint") or f"{role}|{name}|{region}"),
        })

    return {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": str(raw.get("text") or "")[:MAX_SNAPSHOT_CHARS],
        "ax_tree": _ax(page),
        "alerts": [str(a) for a in (raw.get("alerts") or []) if a is not None],
        "statuses": [str(s) for s in (raw.get("statuses") or []) if s is not None],
        "url": str(raw.get("url") or ""),
    }
