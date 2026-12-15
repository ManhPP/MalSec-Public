# MalSec – Nhật ký sửa lỗi và thay đổi

Repo: `ManhPP/MalSec-Public` · Nhánh: `NhDat` · Gốc trước khi sửa: `d40498e`
Người thực hiện: Đạt (HE172362)

Quy ước: mỗi lần sửa code hoặc thay đổi môi trường/dữ liệu thì thêm một mục mới, ghi mới nhất ở trên cùng mỗi phần.

---

## 1. Thay đổi code

### 2026-12-11 · TC-059 – Answers sai kiểu và lộ stack trace
- **Commit:** `83a683f` – fix(TC-059): reject non-object answers and hide internal error details
- **Request fail:** R01–R04
- **Nguyên nhân:**
  - `save_draft` lưu `answers` dạng list/chuỗi mà không kiểm tra kiểu.
  - Sau đó `GET /my` trả 500 vì `SubmissionOut.answers` yêu cầu dict.
  - Handler lỗi chung trả nguyên nội dung exception, lộ đường dẫn `/app/app/routers/submissions.py`.
- **Thay đổi:**
  - `backend/app/routers/submissions.py` – `save_draft`: trả 400 nếu `answers` không phải object.
  - `backend/app/schemas.py` – `SubmissionOut`: thêm `field_validator` chuyển `answers` sai kiểu (dữ liệu cũ) thành `{}`.
  - `backend/app/main.py` – `unhandled_exception_handler`: chỉ trả `"Internal server error"`, chi tiết ghi log server.
- **Kết quả test local:** R01, R03 → 400; R02, R04 → 200, không 5xx; dữ liệu hỏng cũ vẫn đọc được.

### 2026-12-11 · TC-058 – CSV export trung hòa ô công thức
- **Commit:** `b2abb3b` – fix(TC-058): neutralize formula cells in lab score CSV export
- **Request fail:** R04
- **Nguyên nhân:** `export_grades_csv` ghi nguyên giá trị, ô `=1+1` chạy như công thức khi mở bằng Excel.
- **Thay đổi:** `backend/app/routers/submissions.py` – thêm `_csv_safe()`. Ô text bắt đầu bằng `= + - @ TAB CR` được thêm `'` ở đầu; áp dụng cho dòng tiêu đề và mọi dòng dữ liệu.
- **Kết quả test local:** họ tên `=1+1` xuất ra `'=1+1`.
- **Ghi chú:** export gradebook phía frontend (`InstructorDashboard.jsx`) chưa sửa, không thuộc TC-058.

### 2026-12-11 · TC-038 – Chat ngoài quan hệ lớp
- **Commit:** `dee4640` – fix(TC-038): enforce class relationship for direct messages
- **Request fail:** R06 (sec_s1 nhắn cho sec_l2 khác lớp → 200)
- **Nguyên nhân:** `send_direct_message` chỉ chặn sinh viên nhắn cho sinh viên, không kiểm tra quan hệ lớp.
- **Thay đổi:** `backend/app/routers/messages.py` – thêm `_can_message()`:
  - Sinh viên chỉ nhắn được cho giảng viên/admin cùng lớp.
  - Giảng viên chỉ nhắn được cho sinh viên lớp mình.
  - Admin nhắn được cho tất cả.
  - Được trả lời người đã nhắn trước.
  - Giảng viên vẫn nhắn được cho giảng viên/admin như cũ.
- **Kết quả test local:** S1→L2 khác lớp 403; S1→L1 200; L1→S1 200; L1→S3 khác lớp 403; S1→S2 403.

### 2026-12-11 · TC-037 – Điểm ngoài thang
- **Commit:** `308b897` – fix(TC-037): restrict grade score to the 0-10 scale
- **Request fail:** R02 (điểm −1), R04 (điểm 11)
- **Nguyên nhân:** `GradeSubmissionSchema.score` là `float` không giới hạn; frontend có `max="10"` nhưng API không kiểm tra.
- **Thay đổi:** `backend/app/schemas.py` – `score: float = Field(..., ge=0, le=10, allow_inf_nan=False)`.
- **Kết quả test local:** −1 → 422; 11 → 422; 7 → 200.

### 2026-12-11 · TC-036 – Gia hạn với hạn không hợp lệ
- **Commit:** `5c35dab` – fix(TC-036): reject invalid extension deadlines and re-processing of handled requests
- **Request fail:** R02 (`DEADLINE_INVALID` → 200, đã duyệt)
- **Nguyên nhân:**
  - `respond_extension_request` và `batch_respond_extension_requests` không kiểm tra `granted_deadline`.
  - `respond` cho phép xử lý lại request đã duyệt/từ chối.
- **Thay đổi:** `backend/app/routers/labs.py`:
  - Thêm `_validate_granted_deadline()`: hạn mới phải ở tương lai và sau hạn gốc của lab.
  - `respond`: chỉ xử lý request `pending`, còn lại trả 400.
  - `batch-respond`: dùng cùng hàm kiểm tra hạn.
- **Kết quả test local:** hạn quá khứ 400; request đã rejected 400; batch hạn quá khứ 400; hạn hợp lệ 200.
- **Giả định:** "hạn trái quy định" = quá khứ hoặc sớm hơn hạn gốc. Cần xác nhận lại giá trị `DEADLINE_INVALID` trong Postman env.

### 2026-12-11 · TC-035 – Nộp bài thiếu câu hỏi bắt buộc
- **Commit:** `a4e96e1` – fix(TC-035): validate required fields server-side on lab submission
- **Request fail:** R02 (thiếu q1, f1 → 200), R05 (thiếu f1 → 200)
- **Nguyên nhân:**
  - `submit_lab` không kiểm tra trường `required`; chỉ frontend kiểm tra (`StudentDashboard.jsx` dòng 974–980).
  - `save_draft` ghi đè `answers` làm lệch với `file_attachments`.
- **Thay đổi:** `backend/app/routers/submissions.py`:
  - Thêm `_find_missing_required_fields()`, `_sync_file_answers()`, `_attachment_field_ids()`.
  - `submit_lab`: trả 400 kèm danh sách trường thiếu.
  - `save_draft`: trường file lấy từ `file_attachments`, không lấy từ client.
- **Kết quả test local:** R02 400; R04 200 (f1 giả bị bỏ); R05 400; R08 200.
- **Lưu ý retest:** phải xóa attachment f1 cũ của sec_s1 (hoặc reset seed), nếu không R05 trả 200 đúng logic.

### Cách đã kiểm tra (áp dụng cho 6 commit trên)
- Chạy backend thật (FastAPI TestClient + PostgreSQL 16 tạm) với 22 ca: các request fail cũ và các ca hợp lệ để kiểm tra hồi quy. Kết quả 22/22 đạt.
- Chưa test qua giao diện frontend, chưa retest trên server.

---

## 2. Thay đổi môi trường / dữ liệu

### 2026-12-11 · Máy local
- Thêm `.vs/` vào `.git/info/exclude` của clone `D:\1.KLTN_Fall2026\Malsec\MalSec-Public\MalSec-Public` (chỉ local, không commit) để GitHub Desktop không hiện file `.vs/`.

### 2026-12 · Server test-dev `34.126.96.209` (trong đợt chạy TC-031 → TC-060)
- Thêm nhiều file upload vào lab MUT-C1; SUB04 bị chấm lại.
- Tạo mới và duyệt extension request.
- Tạo post, comment và tin nhắn có markup.
- Mô tả và label form của lab MUT-C1 chứa markup (chưa khôi phục).
- TC-040 tạo rồi xóa post id 13.
- Biến môi trường Postman `TOKEN_S1` đã refresh.
- → Cần reset seed bằng `init_data.py` trước khi retest.

---

## 3. Việc còn lại
- [ ] Deploy backend từ nhánh `NhDat` lên server test-dev.
- [ ] Reset seed data.
- [ ] Retest TC-035, 036, 037, 038, 058, 059 và chụp chứng cứ (`TC-0xx_Rxx_retest.png`).
- [ ] Regression functional TC: SUB-01, SUB-05, GRD-02, LAB-11, LAB-12, COM-07.
- [ ] Xác nhận giả định TC-036 (`DEADLINE_INVALID`).
