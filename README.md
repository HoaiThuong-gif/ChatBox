# ChatBox · Hỏi đáp tài liệu và thao tác trên bảng

ChatBox đọc bảng từ tài liệu, tìm dữ liệu theo hàng và cột, rồi dùng Python tính chênh lệch giữa hai năm. Người dùng có thể tiếp tục chỉnh bảng trong cùng hội thoại. Mỗi kết quả tính toán lưu kèm công thức và các ô nguồn để đối chiếu.

## 1. Pipeline

### Nạp tài liệu

```text
DOCX / Markdown / PDF có đường kẻ
  → Đọc văn bản và giữ ranh giới hàng, cột, trang
  → Kiểm tra tiêu đề và số ô trên từng hàng
  → Lưu cấu trúc bảng vào SQLite
  → Tạo đoạn tìm kiếm cho từng hàng, kèm tên cột và đơn vị
  → Lập chỉ mục từ khóa bằng FTS5 và vector bằng BGE-M3 + ChromaDB
```

[document_chunks.py](app/services/document_chunks.py) nhận bảng đơn giản có ít nhất hai cột, tiêu đề đầy đủ, không trùng tên và số ô nhất quán. Bảng Markdown cần dòng phân cách tiêu đề. Với PDF, hệ thống chỉ dùng các trang đạt kiểm tra chất lượng. Bảng gộp ô hoặc có nhiều tầng tiêu đề nên được chuyển về một hàng tiêu đề trước khi nhập.

Khi mở kho dữ liệu, [table_migration.py](app/services/table_migration.py) quét nền các tệp cũ theo phiên bản bộ đọc. Nếu thiếu tệp gốc, sai mã SHA-256 hoặc kết quả đọc cần xem lại, hệ thống ghi cảnh báo và giữ bản cũ. Khi cập nhật thành công, hệ thống giữ `document_id` và liên kết ghim, tăng `revision`, cập nhật chỉ mục và loại các bản ghi cache liên quan.

### Xử lý một lượt chat

```text
Câu hỏi + tài liệu ghim + quy tắc hội thoại
  → Nhận diện đối tượng, năm, thao tác và định dạng
  ├─ Chỉnh bảng hiện tại → kiểm tra trạng thái và nguồn → thao tác bằng Python
  ├─ Hỏi tiếp cần dữ liệu mới → kế thừa chủ đề → tra cứu theo năm
  └─ Câu hỏi mới → Exact Cache → Semantic Cache nếu đủ điều kiện
                      └─ Trượt cache → Hybrid RAG → đối chiếu bảng hoặc đoạn trích
  → Tính toán, đánh dấu dữ liệu thiếu, sắp xếp nếu được yêu cầu
  → Kiểm chứng nhận xét của Qwen nếu có
  → Áp dụng quy tắc đầu ra → lưu câu trả lời, nguồn và trạng thái → hiển thị
```

## 2. Thuật toán và công cụ

| Thành phần | Cách hoạt động |
|---|---|
| [Query Planner](app/services/query_plan.py) | Python nhận diện lệnh theo vị trí cụm từ và ngữ cảnh. “Kẻ bảng giúp mình” là lệnh định dạng. “Hướng dẫn cách kẻ bảng trong Word” giữ nguyên nội dung cần tìm. |
| [Giải ngữ cảnh](app/services/conversation_context.py) | Với các vế cần bổ sung chủ ngữ hoặc năm, Qwen 2.5 3B qua Ollama trả mảng JSON các câu hỏi độc lập. Python kiểm tra số vế, đối tượng, số liệu và phủ định. Nếu không đạt, hệ thống giữ câu gốc hoặc hỏi lại. Phạm vi tài liệu do backend quản lý. |
| [Hybrid RAG](app/services/semantic_search.py) | SQLite FTS5 xếp hạng từ khóa bằng BM25. ChromaDB tìm vector BGE-M3 gần nhất theo cosine. Weighted RRF hợp nhất hai danh sách. Khi vector chưa sẵn sàng, hệ thống có thể tìm bằng từ khóa. |
| [Truy vấn bảng](app/services/table_answers.py) | Đối chiếu tiêu đề và hàng đã trích xuất. Khi tìm trong Memory, hệ thống có thể đọc thêm các hàng thuộc bảng được tìm thấy để tránh bỏ sót do giới hạn số kết quả truy xuất. |
| [Tính toán](app/services/table_math.py) | Python dùng `Decimal`, nhận đơn vị từ ô hoặc tiêu đề, quy đổi về cùng đơn vị trước khi trừ và xếp hạng. Mỗi ô lưu tài liệu, phiên bản, bảng, tọa độ, nhãn hàng, nhãn cột và giá trị gốc. |
| [Nhận xét](app/services/table_commentary.py) | Kiểm tra nguồn còn hiệu lực, tính và xác định thứ hạng bằng Python, rồi cho Qwen chọn lời mở đầu và nhận xét từ các dữ kiện đã xác minh. Một số cách diễn đạt lại cần `quotes_support` xác nhận. Nếu kiểm tra thất bại, giữ bảng và ghi lý do loại nhận xét vào Debug Trace. |
| [Hiển thị](app/views/static/chat.js) | FastAPI trả `blocks` dạng văn bản hoặc bảng, kèm bản Markdown. JavaScript dựng ô bằng `textContent`, hỗ trợ lịch sử cũ, cuộn ngang và sao chép TSV để dán vào Excel. |

### Công thức và dữ liệu thiếu

Với `A` là giá trị năm trước và `B` là giá trị năm sau đã quy đổi về cùng đơn vị, hệ thống tính như sau.

```text
Chênh lệch = B − A
Tỷ lệ thay đổi (%) = (B − A) / A × 100
```

- Chênh lệch dương biểu thị tăng, âm biểu thị giảm. Tỷ lệ hiển thị được làm tròn đến hai chữ số thập phân bằng `ROUND_HALF_UP`.
- Nếu `A = 0`, vẫn tính chênh lệch và để trống tỷ lệ. Nếu thiếu một năm hoặc không xác minh được đơn vị tương thích, phép tính tương ứng hiển thị `—`.
- Khi sắp xếp, các dòng thiếu giá trị cần so sánh nằm cuối bảng và không tham gia xác định mức cao nhất. Dữ liệu gốc và công thức được lưu trong `provenance` của câu trả lời.

### Trạng thái hội thoại và cache

[table_session.py](app/services/table_session.py) lưu trạng thái theo từng hội thoại trong SQLite. Trước khi sử dụng lại, hệ thống đối chiếu tài liệu ghim, phiên bản Memory, quy tắc và hiệu lực nguồn.

| Dữ liệu | Ý nghĩa và cách dùng |
|---|---|
| `active_topic`, `active_entities`, `active_years`, `active_metric` | Kế thừa chủ đề, đối tượng, năm và chỉ tiêu khi hỏi “Còn Kế toán?” hoặc “So sánh cả 3 với năm 2025”. |
| `active_table`, `rendered_items` | Lưu bảng và thứ tự đang hiển thị. “Bỏ dòng thứ 2” dùng thứ tự sau khi sắp xếp. |
| `last_table_state` | Khôi phục bảng khi người dùng yêu cầu “Chuyển lại thành bảng” sau một bản tóm tắt. |
| `removed_stack`, `history_snapshots` | “Thêm lại ngành lúc nãy” lấy dòng vừa bỏ. “Quay lại bảng trước” phục hồi trạng thái trước thao tác chỉnh bảng. |

[Exact Cache và Semantic Cache](app/services/memory_service.py) phân biệt định dạng, độ chi tiết, thao tác, yêu cầu ghi nguồn, phiên bản tài liệu và chữ ký ngữ cảnh. Câu hỏi dạng văn bản và yêu cầu kẻ bảng có khóa riêng. Các lệnh chỉnh bảng đang hoạt động bỏ qua cả hai loại cache.

Exact Cache tra theo khóa trong hội thoại. Semantic Cache chỉ xét câu độc lập đủ điều kiện khi tìm kiếm ở chế độ `hybrid`, không có tài liệu ghim hoặc đính kèm và câu hỏi vẫn nguyên sau bước xử lý ngữ cảnh. Hệ thống kiểm tra dạng chuẩn, ý định và nguồn trước khi dùng lại đáp án.

## 3. Trọng số, ngưỡng và giới hạn

Weighted RRF dùng thứ hạng bắt đầu từ 1. Nhánh không tìm thấy ứng viên đóng góp 0 điểm.

```text
RRF = 1,0 / (20 + hạng BM25) + 1,35 / (20 + hạng cosine)
```

RRF quyết định thứ tự xét ứng viên. Cosine đo độ tương đồng ngữ nghĩa. Hai loại điểm được sử dụng ở các bước khác nhau.

| Tham số | Giá trị | Ý nghĩa và cách điều chỉnh |
|---|---:|---|
| `KEYWORD_WEIGHT` / `SEMANTIC_WEIGHT` | 1,0 / 1,35 | Ưu tiên thứ hạng ngữ nghĩa. Tăng trọng số từ khóa khi cần ưu tiên mã hoặc tên riêng. Hai trọng số dùng chung cho RAG và cache. |
| `RRF_CONSTANT` | 20 | Tăng để giảm chênh lệch điểm giữa các hạng đầu. |
| `LEXICAL_FUSION_LIMIT` / `SEMANTIC_TOP_K` | 40 / 24 | Giới hạn ứng viên từ khóa và vector khi tìm đoạn tài liệu. Tăng để xét nhiều đoạn hơn, đồng thời tăng chi phí xử lý. |
| `MIN_SIMILARITY` / `RELATIVE_WINDOW` | 0,40 / 0,12 | Nhánh vector tài liệu lọc theo ngưỡng tối thiểu, sau đó giữ kết quả cách điểm tốt nhất tối đa 0,12. |
| `METADATA_STEP` / `METADATA_MAX_MATCHES` | 0,001 / 3 | Cộng điểm cho từ khóa khớp nhãn tài liệu, tối đa 0,003 điểm. |
| `LIMITS` | 5 / 8 / 15 | Số đoạn tối đa ở mức ngắn gọn, bình thường và chi tiết trong luồng chọn bằng chứng văn bản. |
| `TOP_K` / `SHORTLIST` | 16 / 5 | Cache lấy tối đa 16 ứng viên mỗi nhánh, xét tối đa 5 ứng viên sau hợp nhất. |
| `YELLOW` / `GREEN` | 0,80 / 0,93 | Với câu diễn đạt lại, dưới 0,80 thì loại. Từ 0,80 đến dưới 0,93 cần xác minh thêm trích dẫn. Từ 0,93 vẫn phải khớp ý định và nguồn. Khi đổi hội thoại luôn kiểm tra thêm bằng chứng. |
| `TTL` | 7 ngày | Thời hạn của bản ghi Semantic Cache. Exact Cache phụ thuộc khóa và hiệu lực nguồn. |
| `HISTORY` | 8 | Số trạng thái gần nhất và số dòng vừa bỏ được giữ trong từng ngăn lịch sử. Tăng để có thể quay lại xa hơn, đồng thời tăng dung lượng SQLite. |

Chỉnh thông số tại [semantic_search.py](app/services/semantic_search.py), [semantic_repository.py](app/repositories/semantic_repository.py), [answer_depth.py](app/services/answer_depth.py), [cache_intent.py](app/services/cache_intent.py), [semantic_cache_repository.py](app/repositories/semantic_cache_repository.py) và [table_session.py](app/services/table_session.py). Khi thay đổi điều kiện tương thích của cache, tăng `POLICY` trong [semantic_cache.py](app/services/semantic_cache.py) để tách khóa cũ.

## 4. Cách chạy và kiểm tra

Chạy PowerShell tại thư mục dự án sau khi đã cài thư viện trong `.venv` và khởi động Ollama với `qwen2.5:3b` và `bge-m3`. Cấu hình cookie dưới đây chỉ dùng khi chạy HTTP trên máy cục bộ.

```powershell
$env:CHATBOX_HYBRID_CACHE = "active"
$env:CHATBOX_DEVELOPER_INSPECTOR = "1"
$env:CHATBOX_SECURE_COOKIE = "0"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Thử tính toán và chỉnh bảng

Lưu dữ liệu giả lập sau thành `hoc-phi.md`. Mở [ChatBox](http://127.0.0.1:8000), đăng nhập, vào **Memory → Tài liệu**, tải tệp lên và chọn **Ghim vào hội thoại**.

```markdown
| Ngành | Học phí 2025 (triệu đồng) | Học phí 2026 (triệu đồng) |
|---|---|---|
| CNTT | 18 | 20 |
| Kế toán | 15 | 19 |
| Marketing | 17 | |
```

Chọn **Ưu tiên tài liệu** và gửi một tin nhắn. Nhấn **Enter** để gửi, **Shift + Enter** để xuống dòng.

> Cho t biết học phí CNTT, Kế toán và Marketing năm 2026, so với năm 2025 thì mỗi ngành tăng bao nhiêu, tính cả phần trăm, sắp xếp từ cao xuống thấp, kẻ bảng, ghi nguồn từng dòng rồi nhận xét chi tiết, ngành nào không có dữ liệu thì ghi rõ.

Kết quả cần đối chiếu, tính theo triệu đồng và sắp xếp theo mức tăng tuyệt đối.

| Ngành | 2025 | 2026 | Chênh lệch | Thay đổi | Dòng nguồn |
|---|---:|---:|---:|---:|---|
| Kế toán | 15 | 19 | 4 | 26,67% | 2 |
| CNTT | 18 | 20 | 2 | 11,11% | 1 |
| Marketing | 17 | — | — | — | 3 |

Gửi tiếp **“Bỏ ngành thứ 2 ra”**. Dòng bị bỏ phải là CNTT vì bảng đã được sắp xếp. Thử **“Thêm lại ngành lúc nãy”**, **“Tóm tắt thành 3 dòng”**, rồi **“Chuyển lại thành bảng”**. Tải lại trang để kiểm tra bảng và tệp ghim. Dùng **Sao chép bảng** để dán vào Excel.

Phép so sánh hiện hỗ trợ tối đa hai năm, một chỉ tiêu và 100 dòng mỗi lần đối chiếu. Nên ghi rõ năm và đơn vị trong tiêu đề cột. Chọn **Chỉ trích dẫn gốc** khi cần đối chiếu nguồn và bỏ phần nhận xét của Qwen.

### Kiểm tra cache và Debug Trace

Tạo hội thoại mới, để trống danh sách ghim và tệp đính kèm, chờ chỉ mục chuyển sang `hybrid`. Với tài liệu mẫu đã có trong Memory, lần lượt gửi các câu sau.

| Câu hỏi | Kết quả cần kiểm tra |
|---|---|
| Học phí CNTT năm 2026 bao nhiêu? | Trả lời bằng văn bản. Gửi lại nguyên câu để kiểm tra Exact Cache. |
| Kẻ bảng học phí CNTT năm 2026 | Trả về bảng với đúng học phí CNTT. |
| Học phí CNTT năm 2026 bao nhiêu | Kiểm tra Semantic Cache với biến thể bỏ dấu hỏi. Kết quả vẫn là văn bản. |
| Kẻ bảng học phí CNTT năm 2026? | Kiểm tra Semantic Cache với biến thể thêm dấu hỏi. Kết quả vẫn là bảng. |

Mở **Memory → Inspector dành cho developer** hoặc [Swagger](http://127.0.0.1:8000/docs) trên máy chạy ứng dụng.

| Mục kiểm tra | API và thông tin cần xem |
|---|---|
| Trạng thái tìm kiếm | `GET /api/search/status` hiển thị chế độ tìm kiếm và số đoạn đã lập chỉ mục. |
| Bản ghi cache | `GET /api/developer/cache?kind=exact` hoặc `kind=semantic` để đối chiếu câu hỏi và đáp án đã lưu. |
| Thống kê và quyết định cache | `GET /api/developer/cache-stats` hiển thị quyết định, lý do và ứng viên. |
| Debug lượt trả lời | `GET /api/developer/turns` và `GET /api/developer/turns/{turn_id}`. Xem `query_plan`, `planner_rewrite`, `table_verified`, `table_projection` và `table_commentary` để kiểm tra từng bước đã chạy. |
