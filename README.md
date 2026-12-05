# ChatBox

ChatBox là ứng dụng chat chạy cục bộ, có thể trả lời thông thường hoặc dựa trên tài liệu bạn tải lên. Ứng dụng dùng FastAPI, HTML/CSS/JavaScript, SQLite với FTS5, ChromaDB và Ollama. Qwen 2.5 tạo câu trả lời, còn BGE-M3 lập chỉ mục ngữ nghĩa.

## Tính năng

### Tài khoản và tài liệu

- **Tài khoản và bảo mật.** Đăng ký, đăng nhập và đăng xuất bằng session. Mật khẩu được băm bằng Argon2id. Các tài khoản dùng chung Qwen và BGE-M3 cục bộ, với kho tài liệu, Memory, lịch sử chat, cache và quy tắc riêng.
- **Xử lý tài liệu.** PyMuPDF và pdfplumber trích xuất văn bản, bố cục và bảng từ PDF. Tesseract đọc PDF scan bằng tiếng Việt và tiếng Anh. python-docx đọc đoạn văn, tiêu đề và bảng trong DOCX. LibreOffice chạy headless để chuyển DOC sang DOCX. Trình đọc Markdown UTF-8 giữ tiêu đề, danh sách, bảng và khối code.
- **Chuẩn hóa và kiểm tra nguồn.** Hệ thống xử lý dòng bị ngắt, nhận diện một số bố cục nhiều cột và giữ quan hệ ô bảng, thông tin trang và tiêu đề khi trích được. Trang cần kiểm tra được gắn cảnh báo và loại khỏi bằng chứng truy xuất. Các trang đủ tin cậy trong cùng PDF vẫn có thể được dùng.
- **Quản lý phiên bản.** SHA-256 nhận diện byte trùng và dùng lại bản đã lưu. Với tệp cùng tên và khác nội dung, bạn có thể cập nhật hoặc tạo bản độc lập. Khi thay thế thành công, revision cũ rời phạm vi truy xuất. Hệ thống đồng bộ Memory, chỉ mục từ khóa, chỉ mục vector và cache khi cập nhật hoặc xóa tài liệu.

### Memory và tìm kiếm kiến thức

- **External Knowledge Memory.** Hệ thống chia tài liệu thành các đoạn có ngữ cảnh và dùng BGE-M3 tạo embedding. SQLite lưu dữ liệu có cấu trúc, metadata và liên kết với tệp gốc, chunk và revision. ChromaDB lưu và tìm vector. JSON Knowledge Snapshots giúp kiểm tra kiến thức đã xử lý. RAG đưa đoạn truy xuất vào lượt trả lời với trọng số Qwen giữ nguyên.
- **Phân tích và phân loại câu hỏi.** Qwen kết hợp quy tắc xác định để nhận diện đối tượng, thuộc tính, điều kiện và ngữ cảnh. Hệ thống tách câu hỏi nhiều vế, giải tham chiếu từ lịch sử và hỏi lại khi thiếu thông tin cần thiết. Taxonomy song ngữ có version dùng nhãn lĩnh vực cho tài liệu và từng yêu cầu. Qwen đề xuất metadata tài liệu, sau đó hệ thống kiểm tra tín hiệu trong nội dung để xác định domain. Một tài liệu có thể có nhiều domain, chủ đề, loại tài liệu và từ khóa.
- **Tìm kiếm từ khóa và ngữ nghĩa.** SQLite FTS5 dùng BM25 để xếp hạng kết quả từ khóa. BGE-M3 biểu diễn câu hỏi bằng vector để ChromaDB tìm đoạn gần nhất theo cosine similarity. Hybrid Search dùng Weighted Reciprocal Rank Fusion để hợp nhất hai thứ hạng trên toàn kho đủ điều kiện của tài khoản hoặc trong tài liệu đã chọn. Hệ thống chuyển sang từ khóa khi chỉ mục vector chưa sẵn sàng và kiểm tra đối tượng, thuộc tính, điều kiện trước khi dùng một đoạn làm bằng chứng.

### Trả lời, kiểm chứng và kiểm tra

- **Trả lời cục bộ bằng Qwen2.5:3B qua Ollama.** Auto chọn giữa Memory, kiến thức nền hoặc hỏi làm rõ. Normal ưu tiên kiến thức nền và xử lý yêu cầu dùng nguồn theo phạm vi đã chọn. Grounded dựa trên tài liệu đủ điều kiện. Chế độ tài liệu đã chọn giới hạn nguồn theo tài liệu và revision đang dùng. Câu hỏi nhiều vế có thể được trả lời từng phần, kèm phần thiếu căn cứ và trích dẫn.
- **Kiểm chứng câu trả lời.** Hệ thống đối chiếu câu trích với đoạn gốc và kiểm tra các dấu hiệu về đối tượng, thuộc tính, năm, giờ, điều kiện và số liệu. Nó phát hiện một số mâu thuẫn cùng phạm vi, kiểm tra tài liệu và revision khi trích dẫn, rồi từ chối hoặc hỏi lại khi thiếu căn cứ. Các phép tính được hỗ trợ dùng Python Decimal.
- **Cache và quy tắc.** Exact Cache tái sử dụng câu trả lời khớp. Semantic Cache dùng embedding để tìm ứng viên và kiểm tra điều kiện tái sử dụng, gồm nguồn và phiên bản kiến thức còn hiệu lực. Thay đổi tài liệu hoặc quy tắc làm mất hiệu lực cache liên quan. Câu trả lời lấy từ cache vẫn giữ nguồn ban đầu. Bạn có thể đặt quy tắc giới hạn chủ đề, yêu cầu nguồn và phong cách trả lời theo tài khoản hoặc hội thoại.
- **Data Inspector.** Công cụ chỉ đọc dành cho developer hiển thị dữ liệu của tài khoản hiện tại, gồm tài liệu gốc, văn bản trích xuất, chunk, nhãn, revision, snapshot, chỉ mục FTS và vector, cache và liên kết nguồn. Debug Trace ghi các bước phân tích câu hỏi, định tuyến, BM25, cosine similarity, RRF, kiểm chứng và tính toán khi có. Ứng dụng đóng client và giải phóng khóa ChromaDB khi tắt.

## Cài đặt và chạy trên Windows

Cài Python 3.12 và Ollama. Mở Ollama, sau đó chạy trong PowerShell tại thư mục dự án.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen2.5:3b
ollama pull bge-m3
$env:CHATBOX_SECURE_COOKIE = "0"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Mở [ChatBox trên máy này](http://127.0.0.1:8000), tạo tài khoản rồi đăng nhập. Cấu hình cookie trong ví dụ dành cho HTTP trên máy này. Khi chạy qua HTTPS, giữ `CHATBOX_SECURE_COOKIE=1` và đặt `CHATBOX_PUBLIC_ORIGIN` theo địa chỉ HTTPS. Sao lưu dữ liệu trước khi nâng cấp. Dữ liệu lưu mặc định trong `data/` hoặc tại đường dẫn đặt bằng `CHATBOX_DATA_DIR`. Mỗi thư mục dữ liệu Chroma nhúng chỉ dùng với một tiến trình ứng dụng.

Để đọc PDF scan, cài Tesseract với dữ liệu ngôn ngữ `vie` và `eng`. Để đọc tệp `.doc`, cài LibreOffice. Nếu ứng dụng chưa tìm thấy chương trình, đặt `TESSERACT_PATH` tới `tesseract.exe` và `LIBREOFFICE_PATH` tới `soffice.com` hoặc `soffice.exe` trong phiên PowerShell chạy Uvicorn.

## Data Inspector dành cho developer

Đặt `$env:CHATBOX_DEVELOPER_INSPECTOR = "1"` trước khi chạy lệnh Uvicorn. Đăng nhập từ máy chạy ứng dụng và mở **Memory → Inspector dành cho developer**. Inspector chỉ đọc dữ liệu thuộc tài khoản hiện tại. Debug mặc định tắt. Để tắt lại, đặt biến về `"0"` và khởi động lại.

## Kết quả kiểm thử

| Bộ kiểm thử | Kết quả |
|---|---|
| Benchmark nghiệp vụ | 63/69 ca chấm tự động đạt (91,30%). 6 ca chưa đạt và 2 ca cần đánh giá thủ công. |
| Benchmark bổ sung Phase 09 | 28/28 |
| Hybrid Retrieval | Recall@5 đạt 100% trên các corpus kiểm thử tương ứng. |
| User Isolation / Document Lifecycle / Data Inspector API | 70/70, 55/55 và 33/33 |

Các số liệu trên áp dụng cho các bộ dữ liệu và điều kiện kiểm thử của dự án. Recall@5 đo độ bao phủ bằng chứng trong năm kết quả đầu.

## Hạn chế

- Email đăng ký chưa được xác minh.
- Qwen vẫn có thể hiểu sai câu hỏi phức tạp, thiếu ngữ cảnh hoặc nhiều vế. Phân loại tài liệu và câu hỏi có thể nhầm lĩnh vực. Nhãn hỗ trợ phân tích, còn phạm vi tìm kiếm do tài khoản hoặc tài liệu được chọn quyết định.
- OCR phụ thuộc vào chất lượng bản scan và cần Tesseract với `vie`, `eng`. Tệp `.doc` cần LibreOffice.
- Hiệu năng khi nhiều người dùng truy cập đồng thời chưa được đánh giá đầy đủ.
