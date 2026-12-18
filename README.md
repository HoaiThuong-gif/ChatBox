# ChatBox · Cache câu hỏi và câu trả lời

## Pipeline

```text
Câu hỏi → giải ngữ cảnh, áp dụng quy tắc, xác định nguồn
   │
   ├─ Không đủ điều kiện tra cache → xử lý mới
   └─ Đủ điều kiện → Exact Cache trong hội thoại
         ├─ Khớp khóa và nguồn còn hiệu lực → dùng lại đáp án
         └─ Trượt → Semantic Cache nếu đủ điều kiện
              ├─ BGE-M3 + ChromaDB → xếp hạng theo cosine
              ├─ SQLite FTS5 → xếp hạng theo BM25
              └─ Kiểm tra dạng chuẩn, sau đó xét Top 5 theo Weighted RRF
                   ├─ Khớp ý định, đủ điểm và bằng chứng → dùng lại đáp án
                   ├─ Chỉ có bằng chứng phù hợp → bổ sung đoạn gốc khi chạy RAG
                   └─ Không đủ căn cứ → xử lý mới
   ↓
Kiểm tra quy tắc đầu ra → lưu kết quả đủ điều kiện → ghi thống kê
```

## Thuật toán và công cụ

1. **Phân vùng bằng SHA-256.** Khóa phụ thuộc tài khoản, hội thoại, phiên bản Memory, quy tắc, chỉ mục tìm kiếm, mô hình, chế độ trả lời, tuyến xử lý, phong cách và tệp đính kèm. Khi một thành phần thay đổi, khóa cũ mất hiệu lực. Exact Cache luôn gắn với hội thoại.
2. **Điều kiện tra cứu.** Câu cần làm rõ, bị giới hạn một phần hoặc chứa cụm thời gian như “hôm nay”, “mới nhất” sẽ bỏ qua cache. Semantic Cache yêu cầu tìm kiếm ở chế độ `hybrid`, câu hỏi đơn còn nguyên sau khi xử lý ngữ cảnh, không đính kèm tệp và lượt trước không ở chế độ `normal`.
3. **Tìm ứng viên.** Ollama chạy BGE-M3 để tạo vector 1.024 chiều. ChromaDB tìm các câu gần nhất trong `chroma-cache`. SQLite FTS5 tìm câu có từ khóa trùng trong `cache_questions`. Với cùng hội thoại, hệ thống vẫn ưu tiên câu trùng dạng chuẩn trong 8 kết quả vector đầu tiên. Ví dụ “ở tầng mấy” và “ở tầng bao nhiêu” có cùng dạng chuẩn.
4. **Kiểm tra ý định.** Python dùng mẫu khớp toàn câu để nhận diện chủ thể, thuộc tính, hành động, số, năm, mã, đơn vị và phủ định. Các mẫu hiện bao gồm học phí, số tín chỉ, tầng và giờ mở/đóng cửa của một số địa điểm. Khi còn điều kiện chưa hiểu hoặc khác trường quan trọng, hệ thống không dùng đáp án theo nhánh diễn đạt lại. “Học phí CNTT mỗi năm” và “Học phí CNTT mỗi tín chỉ” bị loại vì khác đơn vị.
5. **Giới hạn chia sẻ.** Chỉ câu độc lập khớp đầy đủ mẫu, dùng nguồn Memory, cùng tài khoản, không có quy tắc đang áp dụng hoặc kiểu trả lời riêng cho lượt đó mới có thể dùng cache giữa các hội thoại. Luôn kiểm tra trích dẫn khi đổi hội thoại.
6. **Kiểm tra bằng chứng.** Đáp án ngữ nghĩa phải có trạng thái `sufficient`, nguồn và đoạn trích còn khớp với dữ liệu hiện hành. Khi cần xác minh thêm, một câu trích phải chứa các trường bắt buộc. Nếu thiếu, hệ thống có thể bổ sung các đoạn còn hiệu lực vào kết quả RAG, loại trùng theo ID và kiểm chứng lại. Đây là cách dùng lại bằng chứng từ bản ghi cache, không bỏ qua truy xuất tài liệu mới.

## Trọng số và ngưỡng

Với mỗi ứng viên, Weighted RRF cộng điểm của hai thứ hạng. Hạng bắt đầu từ 1, nhánh không tìm thấy ứng viên đóng góp 0.

```text
RRF = 1,0 / (20 + hạng BM25) + 1,35 / (20 + hạng cosine)
```

Ví dụ, câu đứng đầu cả hai nhánh đạt `0,111905`. RRF chọn thứ tự xét ứng viên. Ngưỡng nhận đáp án dùng **cosine** riêng.

| Tham số | Giá trị | Ý nghĩa và cách dùng |
|---|---:|---|
| `KEYWORD_WEIGHT` / `SEMANTIC_WEIGHT` | 1,0 / 1,35 | Ưu tiên thứ hạng ngữ nghĩa. Tăng trọng số từ khóa nếu cần ưu tiên mã và tên riêng. |
| `RRF_CONSTANT` | 20 | Tăng giá trị này để giảm chênh lệch điểm giữa các hạng đầu. |
| `TOP_K` / `SHORTLIST` | 16 / 5 | Lấy tối đa 16 câu mỗi nhánh, xét tối đa 5 ứng viên hợp nhất. |
| `GREEN` | 0,93 | Từ ngưỡng này, có thể dùng lại đáp án khi khớp đầy đủ ý định và nguồn hợp lệ. |
| `YELLOW` | 0,80 | Từ 0,80 đến dưới 0,93 cần xác minh thêm câu trích. Dưới 0,80 hoặc thiếu vector thì bỏ ứng viên. |
| `TTL` | 604.800 giây | Cache ngữ nghĩa có hạn 7 ngày từ lúc ghi. Exact Cache phụ thuộc phiên bản và hiệu lực nguồn. |
| `POLICY` | 4 | Tăng khi thay đổi điều kiện tương thích để tách các khóa cache cũ. |

Các ngưỡng cosine chỉ áp dụng cho nhánh diễn đạt lại. Chỉnh ngưỡng và số ứng viên tại [cache_intent.py](app/services/cache_intent.py). Ba hằng số RRF dùng chung với [semantic_search.py](app/services/semantic_search.py), nên thay đổi ở đó cũng ảnh hưởng xếp hạng tài liệu.

## Cách chạy và kiểm tra

Chạy trong PowerShell tại thư mục dự án với Ollama, `qwen2.5:3b` và `bge-m3` sẵn sàng. Cấu hình cookie dưới đây dành riêng cho HTTP trên máy cục bộ.

```powershell
$env:CHATBOX_HYBRID_CACHE = "active"
$env:CHATBOX_DEVELOPER_INSPECTOR = "1"
$env:CHATBOX_SECURE_COOKIE = "0"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- `active` là mặc định. Đặt `CHATBOX_HYBRID_CACHE=shadow` rồi khởi động lại để chỉ ghi nhận đề xuất dùng lại theo ý định. Exact Cache và so khớp dạng chuẩn trong cùng hội thoại vẫn hoạt động.
- Đăng nhập trên máy chạy ứng dụng. Thêm tài liệu có câu “Thư viện ở tầng 3”, chờ lập chỉ mục và phân loại xong. Chọn **Chỉ trích dẫn gốc** và hỏi trong Memory, không đính kèm tệp. Hỏi “Thư viện ở tầng mấy?” hai lần, sau đó hỏi “Thư viện được bố trí tại tầng nào?”. Khi dữ liệu ổn định, thứ tự mong đợi là xử lý mới → Exact → Semantic.
- Mở **Memory → Inspector dành cho developer → Thống kê và quyết định cache** hoặc [Swagger](http://127.0.0.1:8000/docs). Dùng `GET /api/developer/cache-stats` để xem quyết định, lý do, điểm và ứng viên. Dùng `GET /api/developer/cache?kind=semantic` hoặc `kind=exact` để xem bản ghi, số lần dùng và lần dùng cuối.
- Thống kê tính trên những lượt đủ điều kiện tra cache trong 7 ngày. Chi tiết câu hỏi và ứng viên chỉ ghi khi bật debug, hiển thị tối đa 24 giờ. `estimated_saved_ms` cộng chênh lệch giữa thời gian xử lý mới đã đo và thời gian tra cache cho các lượt có dữ liệu đối chiếu. `estimated_hits` là số lượt có thể ước tính.
