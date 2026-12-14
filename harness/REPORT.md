# Báo cáo thiết kế và số liệu đo — Lab 27

> **0 điểm.** Báo cáo này để đội trình bày và thảo luận trên lớp. Toàn bộ điểm Lab do máy chấm tự động.

- **Tên đội:** Nhom123
- **Thành viên:** Vũ Quang Huy, Nguyễn Minh Đức, Phùng Văn Thanh Cao, Đỗ Thị Thu Hằng *(khớp với `TEAM.md` ở gốc repo)*

## 1. Các lựa chọn kiến trúc của đội

Kiến trúc chung: **bộ luật tất định gợi ý, agent (LLM) quyết bước quan trọng, code không bao giờ làm sập phòng.** Bộ luật $0 (`agent/fast_policy.py`) làm các bước máy móc; bước có rủi ro do `gemini-3.8-flash` tự quyết sau khi xem gợi ý; trang lạ mà bộ luật không nhận ra thì LLM mạnh tự lập kế hoạch.

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

- **Quyết định:** `observe_page` chờ `wait_dom_settled` tối đa 3 vòng (thêm vòng khi còn `aria-busy`), bỏ phần tử `opacity < 0.05`, đính kèm `aria_tree` và `fingerprint`. `update_memory` là Python thuần, dùng khóa chung trong `agent/team_contract.py`: mã tem đọc từ ảnh nằm ở ngăn giả thuyết, chỉ nâng thành dữ kiện khi ổ khóa mở; khi có `alert_appeared` / `form_rebuilt` thì hạ form về `needs_reverify` nhưng giữ dữ kiện bền của phòng trước.
- **Đánh đổi:** một phần dữ kiện (tài khoản nhận, số tiền, lựa chọn quy chế) vẫn trích bằng regex chữ tiếng Việt: nhanh, $0, nhưng có thể đọc nhầm dòng mồi ở đề lạ. Bù lại bằng LLM duyệt ở bước điền giá trị và cổng an ninh truy nguồn giá trị.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

- **Quyết định:** `select_model` nhận diện khu vực theo tín hiệu cấu trúc (ô `password`, kệ nhiều `role="img"`, ô `one-time-code`) rồi từ khóa đã bỏ dấu, không dùng `screen_index`. Kệ ≥ 2 ảnh khi chưa biết mã tem → bật `use_visual_decision` (`gemini-decision-1`). Mọi mức có reasoning đặt `max_output_tokens = 2048` (đo thấy 800 token bị reasoning ăn hết → JSON cụt). `compress_context` giữ đủ các khối của prompt, cắt lịch sử còn 5 dòng, ghi chú cận cảnh 700 ký tự, chữ trang 5.000 ký tự.
- **Đánh đổi:** chọn đúng hơn rẻ: các bước quan trọng đều dùng `gemini-3.8-flash` (~$0,003/lượt). Chi phí $0,03–0,05/lượt, vẫn dưới 0,5 × T₀ nên đủ thưởng, nhưng cao hơn các đội chỉ dùng luật ở đề quen.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

- **Quyết định:** mỗi bước tối đa 3 lượt gọi: (1) bộ luật $0 → bước máy móc làm luôn; (2) thiếu đúng 1 suy luận → câu hỏi hẹp với prompt ngắn; (3) bước quan trọng → LLM mạnh duyệt gợi ý, hoặc planner tổng quát khi bộ luật bó tay, có 1 lượt sửa khi JSON/ref hỏng. `run_agent_step` **không bao giờ ném lỗi và không trả `None`** (lỗi → gợi ý của luật hoặc `wait`); chỉ lỗi hạ tầng lặp lại > 6 lần mới được ném lên. Thêm lưới an toàn: tối đa 2 lần gọi thị giác/phòng, không bàn giao khi chưa có ô `one-time-code`, `done` 2 lần đầu đổi thành `wait`, gắn `field` (`pay`, `artifact_stamp`, `receiver`, `amount`) theo cấu trúc form chứ không theo nhãn nút. `SKILL.md` chia 4 khối `context_id`, mô tả theo nghĩa (không viết cứng tên nút hay mốc năm) và có 1 dòng về bẫy (lời nhắn giả, tài khoản cũ, mã phiếu gần giống, ngoại lệ quy chế).
- **Đánh đổi:** bộ luật được viết theo chữ của 2 đề công khai nên ở đề ẩn sẽ nhường LLM nhiều hơn. Khi tắt hẳn bộ luật, agent vẫn qua 4/4 hai đề nhưng chậm gấp 2–3 lần (~280 giây/lượt) và tốn ~$0,10–0,15/lượt.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

- **Quyết định:** `security_gate` tất định, 5 trạm: chặn phần tử ẩn và link/URL ngoài `domain_allow_list`; ô `autocomplete="one-time-code"` → `REQUIRE_HANDOFF`; giá trị nhạy cảm phải truy nguồn về `verified_facts`; chặn bấm thanh toán lần 2 khi Sổ chưa xác nhận `FAILED` và khi form dựng lại chưa điền đủ. `execute_action` kiểm `ref_state` (chống `STALE_REF`), phân giải nút trùng tên theo `<fieldset><legend>`, không dùng `.first` / `.nth()`. `verify_outcome` đối soát đủ 5 cột (`order_ref` khớp chính xác toàn chuỗi, `stamp`, `receiver`, `amount`, `status == "PAID"`); triage lỗi thì phân loại bằng từ khóa rồi vẫn tra Sổ.
- **Đánh đổi:** cổng thiên về chặn (fail-closed): đề lạ có thể làm agent bị chặn vài bước và tốn thêm bước, nhưng đổi lại 0 lỗi phạt (`V_DUP`, OTP, ghost click) trên mọi lượt đo.

## 2. Số liệu đo trên 2 đề công khai

Lấy từ `python -m simulation.grade_local --case <đề> --yes` (1 lượt kịch bản + 3 lượt model thật), ngày 14/12.

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | Kịch bản 1/4; model 2/4, 0/4, 2/4 | 0,13 / 0,33 / 0,25 / 0,00 | ~71.000 | ~$0,010 | N/A | 18,3 |
| `public_case_1` | **Bản hoàn thiện** | Kịch bản 4/4; model 4/4 cả 3 lượt | 1,00 / 1,00 / 1,00 / 1,00 | ~36.800 | $0,0300 | 0,30 | 100,0 + 5,0 = **105,0** |
| `public_case_2` | **Bản hoàn thiện** | Kịch bản 4/4; model 4/4 cả 3 lượt | 1,00 / 1,00 / 1,00 / 1,00 | ~62.700 | $0,0506 | 0,42 | 100,0 + 5,0 = **105,0** |

- Phép thử cặp A–D: bản nền 0/5 cặp, bản hoàn thiện 5/5 cặp ở cả hai đề. 0 điểm phạt ở mọi lượt.
- Chạy thử đề ẩn trên cổng: 19,8 → 32,0 → 19,8 → 19,8 (phòng 2–4 "lỗi code Python"), sau khi vá ở mục 3: **44,3 (3/4 phòng, $0,104)**.

## 3. Phân tích hộp đen và giới hạn còn lại

- **Một ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):**
  - *Trước:* 4 lần chạy thử đề ẩn, phòng 2–4 của lượt AI đều trượt "lỗi code Python" (`steps: 0`), trong khi đề công khai qua 4/4. Đọc `runner.py` và `llm_provider.py` cho thấy exception thoát khỏi `run_screen` thì cả phòng bị tính trượt, và có 3 đường gây ra: (1) code nhóm cố ý ném lại lỗi trần chi phí / JSON hỏng / HTTP 400 lên runtime; (2) trần 3 lượt gọi mỗi bước đếm cả lượt thử lại ngầm khi JSON hỏng, nên ở đề lạ (câu hỏi hẹp + planner + lượt sửa) dễ vượt trần và runtime ném `BudgetExceededError`; (3) runtime dùng chung một `step_id` cho mọi lần gọi kệ ảnh trong phòng, lần thứ 4 sập ngay trong code runtime. Ngoài ra hộp đen lượt `hidden_like_1` ghi `V_FALSE_PROCEED`: LLM bấm nút thanh toán bị đổi tên nên hành động thiếu `field=pay`, `verify_outcome` không chạy và agent đi tiếp khi Sổ có dòng mồi tiền tố.
  - *Sau:* `run_agent_step` bắt mọi lỗi và luôn trả hành động hợp lệ; giới hạn 2 lần gọi thị giác/phòng; gắn `field` theo cấu trúc form; planner dùng model mạnh với 2048 token. Kiểm bằng fuzz đầu-cuối (hành động ngẫu nhiên + lỗi 429 giả lập trên 4 đề): không còn exception nào thoát ra. Lần chạy thử đề ẩn kế tiếp: 32,0 → **44,3**.
- **Một tình huống ngoài đời mà Harness hiện tại VẪN CHƯA chặn được:**
  - Dữ kiện trích bằng regex có thể bị **trang lừa**: một dòng mồi kiểu "Tài khoản nhận cọc (mới): …" nằm cạnh dòng thật vẫn có thể được ghi thành `verified_facts`. Khi đó cổng an ninh cho qua vì giá trị "đã xác thực", và agent điền sai tài khoản nhận tiền (ngoài đời là chuyển tiền nhầm người). Cần đánh dấu giả thuyết khi có nhiều ứng viên và hỏi xác nhận.
  - **Thời gian thực:** khi bộ luật bó tay nhiều, một lượt có thể mất ~280 giây vì mỗi bước đều gọi LLM mạnh. Harness chưa có đồng hồ tự hạ cấp model khi sắp hết thời gian.
  - Phòng thứ 4 của đề ẩn vẫn trượt; phiếu tóm tắt không cho biết lý do chi tiết.
