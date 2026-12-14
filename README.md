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

- **Trả lời cục bộ bằng Qwen2.5:3B qua Ollama.** **Tự động** (Auto) chọn giữa Memory, kiến thức nền hoặc hỏi làm rõ. Chế độ Normal qua API ưu tiên kiến thức nền và xử lý yêu cầu dùng nguồn theo phạm vi đã chọn. **Chỉ dùng tài liệu** (Grounded) dựa trên tài liệu đủ điều kiện. Chế độ tài liệu đã chọn giới hạn nguồn theo tài liệu và revision đang dùng. Câu hỏi nhiều vế có thể được trả lời từng phần, kèm phần thiếu căn cứ và trích dẫn.
- **Kiểm chứng câu trả lời.** Hệ thống đối chiếu câu trích với đoạn gốc và kiểm tra các dấu hiệu về đối tượng, thuộc tính, năm, giờ, điều kiện và số liệu. Nó phát hiện một số mâu thuẫn cùng phạm vi, kiểm tra tài liệu và revision khi trích dẫn, rồi từ chối hoặc hỏi lại khi thiếu căn cứ. Các phép tính được hỗ trợ dùng Python Decimal.
- **Cache và quy tắc.** Exact Cache tái sử dụng câu trả lời khớp. Semantic Cache dùng embedding để tìm ứng viên và kiểm tra điều kiện tái sử dụng, gồm nguồn và phiên bản kiến thức còn hiệu lực. Thay đổi tài liệu hoặc quy tắc làm mất hiệu lực cache liên quan. Câu trả lời lấy từ cache vẫn giữ nguồn ban đầu. Bạn có thể đặt quy tắc giới hạn chủ đề, yêu cầu nguồn và phong cách trả lời theo tài khoản hoặc hội thoại.
- **Data Inspector.** Công cụ chỉ đọc dành cho developer hiển thị dữ liệu của tài khoản hiện tại, gồm tài liệu gốc, văn bản trích xuất, chunk, nhãn, revision, snapshot, chỉ mục FTS và vector, cache và liên kết nguồn. Debug Trace ghi các bước phân tích câu hỏi, định tuyến, BM25, cosine similarity, RRF, kiểm chứng và tính toán khi có. Ứng dụng đóng client và giải phóng khóa ChromaDB khi tắt.

### Luồng xử lý

1. **Nạp tài liệu.** Backend xác định tài khoản, kiểm tra tệp và nội dung trùng, trích xuất rồi chia đoạn theo cấu trúc. Memory lưu liên kết đến nguồn và phiên bản. Hệ thống cập nhật FTS5, lập chỉ mục vector và bổ sung metadata. Taxonomy có 10 nhãn, gồm 8 lĩnh vực chuyên môn, Tổng hợp và Chưa xác định.
2. **Phân tích yêu cầu.** Backend kiểm tra Dynamic Rules ở đầu vào, giải tham chiếu theo ngữ cảnh rồi kiểm tra lại câu hỏi đã diễn giải, từng vế và dữ liệu dùng cho phép tính. Khi có thể tách vế, hệ thống giữ phần được phép để trả lời.
3. **Chọn cách trả lời.** Giao diện có **Tự động** và **Chỉ dùng tài liệu**. Sau khi định tuyến, với yêu cầu đủ điều kiện, hệ thống kiểm tra exact cache rồi semantic cache theo tài khoản, hội thoại và phiên bản dữ liệu, quy tắc, model.
4. **Chọn bằng chứng.** Khi cần truy xuất, hệ thống hợp nhất thứ hạng từ khóa và ngữ nghĩa, lập danh sách rút gọn rồi đối chiếu từng yêu cầu. Với các thuộc tính được hỗ trợ, hệ thống chuẩn hóa đơn vị, gom fact tương đương, giữ nguồn hỗ trợ và kiểm tra mâu thuẫn trong cùng phạm vi.
5. **Xác minh và lưu.** Backend có thể trả lời trực tiếp từ fact đã xác minh, tính toán hoặc dùng Qwen đề xuất câu trích hay sinh phần kiến thức chung. Hệ thống kiểm tra câu trích, nguồn, phiên bản và quy tắc đầu ra, kể cả khi dùng cache. Lượt chat lưu lịch sử và ghi trace nếu bật Inspector. Phần bị chặn hoặc bị giữ lại theo quy tắc không được ghi làm câu trả lời cache đầy đủ.

### Công nghệ và thông số

| Thành phần | Công nghệ trong lần kiểm thử cuối |
|---|---|
| Frontend và backend | HTML, CSS, JavaScript, FastAPI 0.165.0, Python 3.12.10 |
| Dữ liệu và tìm kiếm từ khóa | SQLite 3.49.1, FTS5, BM25 |
| Vector và embedding | ChromaDB 1.5.9, BGE-M3 |
| Mô hình và runtime cục bộ | Qwen 2.5 3B, Ollama 0.40.22 |
| Xếp hạng và đánh giá | Weighted RRF, kiểm tra fact có cấu trúc và cosine similarity |

| Thông số | Giá trị |
|---|---:|
| Giới hạn mỗi tệp / số ký tự văn bản / số trang PDF | 5 MiB / 250.000 / 60 |
| Kích thước chunk / phần chồng lấn theo cấu hình | 650 / 108 ký tự |
| Số chiều embedding | 1024 |
| Cosine tối thiểu khi truy xuất / cửa sổ tương đối | 0,40 / 0,12 |
| Semantic Top-K / giới hạn hợp nhất từ khóa | 24 / 40 |
| Trọng số từ khóa / ngữ nghĩa / hằng số RRF | 1,0 / 1,35 / 20 |
| Điểm cộng metadata mỗi từ khớp / tối đa | 0,001 / 0,003 |
| Shortlist / giới hạn lô bằng chứng | 5 / 8 |
| Ngưỡng hỗ trợ câu trích / thử lại khi kiểm chứng | 0,48 / 0,54 |
| Cache policy / TTL semantic cache | 3 / 604800 giây |

BM25 xếp hạng theo từ khóa, cosine đo độ gần về nghĩa. Với một đoạn có cả hai thứ hạng, điểm hợp nhất là `1.0 / (20 + rank_keyword) + 1.35 / (20 + rank_semantic) + boost`. Hạng bắt đầu từ 1. Nhánh không có kết quả đóng góp 0. Boost dựa trên từ khớp trong lĩnh vực, chủ đề và từ khóa của tài liệu.

Ví dụ, đoạn đứng đầu cả hai nhánh và không có điểm cộng đạt `0.047619 + 0.064286 = 0.111905` sau làm tròn. Semantic cache tìm tối đa 8 ứng viên trong cùng phân vùng rồi đối chiếu câu hỏi đã chuẩn hóa. Ngưỡng đánh giá câu trả lời ở phần kiểm thử không dùng để quyết định cache hit.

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

Ứng dụng tự khởi tạo SQLite khi khởi động. Mở [ChatBox trên máy này](http://127.0.0.1:8000), tạo tài khoản rồi đăng nhập. Cấu hình cookie trong ví dụ dành cho HTTP trên máy này. Khi chạy qua HTTPS, giữ `CHATBOX_SECURE_COOKIE=1` và đặt `CHATBOX_PUBLIC_ORIGIN` theo địa chỉ HTTPS. Sao lưu dữ liệu trước khi nâng cấp. Dữ liệu lưu mặc định trong `data/` hoặc tại đường dẫn đặt bằng `CHATBOX_DATA_DIR`. Mỗi thư mục dữ liệu Chroma nhúng chỉ dùng với một tiến trình ứng dụng.

Để đọc PDF scan, cài Tesseract với dữ liệu ngôn ngữ `vie` và `eng`. Để đọc tệp `.doc`, cài LibreOffice. Nếu ứng dụng chưa tìm thấy chương trình, đặt `TESSERACT_PATH` tới `tesseract.exe` và `LIBREOFFICE_PATH` tới `soffice.com` hoặc `soffice.exe` trong phiên PowerShell chạy Uvicorn.

## Data Inspector dành cho developer

Đặt `$env:CHATBOX_DEVELOPER_INSPECTOR = "1"` trước khi chạy lệnh Uvicorn. Đăng nhập từ máy chạy ứng dụng và mở **Memory → Inspector dành cho developer**. Inspector chỉ đọc dữ liệu thuộc tài khoản hiện tại. Debug mặc định tắt. Để tắt lại, đặt biến về `"0"` và khởi động lại.

- **Evidence Selection Trace** hiển thị ứng viên, điểm, thứ hạng, lý do giữ hoặc loại, kết quả kiểm chứng và trích dẫn cuối. Khi dùng trực tiếp cache, Inspector không tạo một lượt tìm kiếm giả.
- **Dynamic Rules Trace** lưu trạng thái quy tắc tại thời điểm xử lý. Sửa hoặc tắt quy tắc sau đó không thay đổi snapshot lịch sử.

[Xem ảnh Data Inspector](tests/evaluation/review/final-inspector.png)

## Kết quả kiểm thử

### Các mốc cải tiến

| Mốc | Nội dung |
|---|---|
| Phase 02–05 | Cách ly tài khoản, Document Versioning & Delete, Data Inspector và debug trace |
| Phase 06B–07B | Phân tích câu hỏi, Context Resolution, Document Processing, OCR và kiểm tra độ trung thực của nội dung |
| Phase 08–08B | Đánh giá truy xuất trên chunk, Hybrid Retrieval và taxonomy |
| Phase 09–09B | Grounding, Evidence Selection, chuẩn hóa đơn vị, đối chiếu nguồn trùng và mâu thuẫn |
| Phase 10A | Dynamic Rules Enforcement, kiểm tra cache, trả lời từng phần và giữ lịch sử quy tắc |
| Phase 10B.2–10B.3 | Evaluation Framework, chốt policy, bộ tham chiếu riêng và đánh giá E2E |
| Phase 10B.4–10B.4.1 | Targeted Quality Fix và Final Quality Closure, kiểm tra thuộc tính, phép tính, metadata và phiên bản nguồn |
| Final Revalidation | Chạy lại regression, E2E, browser demo, chẩn đoán đa định dạng và benchmark 10 người dùng |

### Đánh giá bộ chấm và truy xuất

[Bộ đánh giá](tests/evaluation/README.md) Phase 10B.2 có 48 nhóm tham chiếu và 192 câu trả lời mẫu do AI biên soạn, gồm 136 mẫu hiệu chỉnh và 56 mẫu held-out. [Policy cố định](tests/evaluation/policy.json) đặt ngưỡng tương đương ngữ nghĩa ở `0.9380241385256708`. Một mẫu có nhãn đúng/sai mơ hồ được loại khỏi ma trận nhị phân.

| Metric trên 55 mẫu đủ điều kiện | Phân loại tương đương ngữ nghĩa | Kiểm tra fact có cấu trúc |
|---|---:|---:|
| TP / FP / TN / FN | 27 / 20 / 8 / 0 | 24 / 0 / 31 / 0 |
| Precision / Recall | 57,45% / 100% | 100% / 100% |
| F1-score / Accuracy | 72,97% / 63,64% | 100% / 100% |
| False Positive Rate / False Negative Rate | 71,43% / 0% | 0% / 0% |

Bộ chấm fact tự quyết định 55/56 mẫu và chuyển 1/56 sang đánh giá thủ công. Hai cột dùng nhãn đích khác nhau. Các chỉ số này chỉ mô tả bộ chấm trên dữ liệu có kiểm soát. Cosine cao vẫn có thể đi kèm sai số liệu hoặc sai thuộc tính.

**Truy xuất.** README trước ghi nhận Recall@5 đạt 100% trên các corpus kiểm thử tương ứng và 28/28 ca nghiệp vụ bổ sung Phase 09. Final Revalidation không đo lại Recall@K, Precision@K, MRR hay NDCG. Recall trong bảng trên đo khả năng nhận diện mẫu dương của bộ chấm.

### Đánh giá E2E

Hai bộ chấm dùng chung câu trả lời thực tế của [60 ca V2](tests/baseline/cases/v2.json) và [11 ca demo](demo/cau-hoi-kiem-thu.md). Ground truth lịch sử giữ nguyên. Cột cuối dùng kết quả Final Revalidation với bộ chấm 10B.4.1.

| Chỉ số | Phase 10B.3 | Kết quả cuối |
|---|---:|---:|
| Legacy PASS / FAIL / MANUAL_REVIEW | 64 / 5 / 2 | 68 / 1 / 2 |
| Legacy PASS trên 71 ca | 90,14% | 95,77% |
| Legacy PASS trên ca tự động | 92,75% | 98,55% |
| Bộ chấm mới PASS / FAIL / MANUAL_REVIEW | 19 / 3 / 49 | 67 / 1 / 3 |
| Bộ chấm mới tự quyết định | 30,99% | 95,77% |
| Fact bắt buộc được xác minh | 12/69 | 68/69 (98,55%) |
| Trích dẫn hỗ trợ đúng nhận định | 10/66 | 64/66 (96,97%) |

- **Kết quả cuối.** 71 ca, 0 lỗi runtime. Bộ chấm mới đạt 67/71 PASS (94,37%). Tỷ lệ cần xem xét thủ công của Legacy là 2/71 (2,82%), của bộ chấm mới là 3/71 (4,23%). Mức tăng phản ánh cả thay đổi trong ChatBox và khả năng nhận diện câu trả lời tự nhiên của bộ chấm.
- **Bằng chứng.** 65/66 nhận định có kết luận tự động về trích dẫn (98,48%), gồm 64 đúng và 1 không khớp. Còn 1 fact và 1 nhận định về trích dẫn chưa xác minh. Hệ thống từ chối đúng 12/12 ca lịch sử.
- **Độ tương đồng.** 58 ca đủ điều kiện, 13 ca không áp dụng và 0 ca chưa đo. Cosine trung bình 0,970982, trung vị 1,000000, thấp nhất 0,576577 và cao nhất 1,000000. Đây là độ tương đồng với câu tham chiếu, không phải tỷ lệ trả lời đúng.
- **V2-048.** Tên tệp không khớp assertion lịch sử dù ID tài liệu, hash nội dung, revision và nguồn trích dẫn đúng theo quy ước hiện tại. Giữ FAIL lịch sử. Kết quả xem xét riêng V2-048, V2-050, V2-058 và V2-060 không được cộng vào PASS tự động.

### Regression và độ ổn định

| Bộ kiểm thử | Đạt | Bộ kiểm thử | Đạt |
|---|---:|---|---:|
| Authentication | 70/70 | Document lifecycle | 55/55 |
| Baseline Unit | 54/54 | Evaluator Unit | 16/16 |
| Inspector API | 33/33 | Inspector Browser | 47/47 |
| Dynamic Rules | 42/42 | Integration / Rule Acceptance | 27/27 |
| Expanded Validation | 83/83 | NV Evidence | 16/16 |
| Orion | 10/10 | DEMO-03 | 5/5 |
| Cache Probes | 6/6 | Narrowed Citation Cache Miss | 5/5 |
| Diagnostics | 6/6 | Metadata Live | 15/15 |
| Classifier Probes | 9/9 | Quote verifier (fault injection) | 7/7 |
| Stability | 30/30 | Stability của 4 ca đã sửa | 20/20 |

Một số suite dùng chung tình huống, gồm Integration và Rule Acceptance. Bốn ca V2-028, V2-030, V2-036 và V2-043 được đo riêng, mỗi ca 5 lượt cache miss.

### Nhiều người dùng đồng thời

[Benchmark HTTP](tests/evaluation/resume_load.py) chạy trên Windows 11, AMD Ryzen 5 7535HS, RAM khoảng 16 GB, RTX 4050 Laptop 6 GB, một Uvicorn worker và Ollama cục bộ. Mỗi tài khoản có session riêng. Barrier đồng bộ thời điểm gửi, mỗi nhóm chạy 3 đợt ở từng mức tải.

- **Cách ly.** 10 tài khoản, 50 tài liệu ban đầu và 90 chunk đã lập chỉ mục. Backend từ chối 100/100 lần truy cập chéo bằng ID. Không quan sát thấy rò rỉ giữa tài khoản.
- **Tổng cả bốn mức tải.** 702/702 request thành công về HTTP, 693/702 đạt tiêu chí chức năng (98,72%), 0 lỗi runtime và 0 timeout. Chín lượt sai trạng thái cache vẫn bị tính là không đạt.

**Mixed Workload** gồm cache, kiến thức chung, hỏi tài liệu, quy tắc và trả lời kết hợp. Đạt 369/378 (97,62%).

| Người dùng | Request | Đạt | Median (s) | P95 (s) | Max (s) | Req/s |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 21 | 21/21 | 0,277 | 2,132 | 2,834 | 1,557 |
| 2 | 42 | 42/42 | 0,342 | 4,317 | 4,540 | 1,780 |
| 5 | 105 | 102/105 | 0,657 | 10,325 | 10,700 | 1,859 |
| 10 | 210 | 204/210 | 1,518 | 20,343 | 21,257 | 1,803 |

**Concurrent Grounded QA** gồm một fact, nhiều thuộc tính, nhiều vế, phép tính, mâu thuẫn và trả lời từng phần. Đạt 324/324 (100%), tất cả đều cache miss.

| Người dùng | Request | Đạt | Median (s) | P95 (s) | Max (s) | Req/s |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 18 | 18/18 | 0,466 | 2,802 | 2,802 | 1,242 |
| 2 | 36 | 36/36 | 0,553 | 4,449 | 4,676 | 1,617 |
| 5 | 90 | 90/90 | 1,161 | 10,356 | 10,614 | 1,746 |
| 10 | 180 | 180/180 | 2,519 | 20,453 | 21,444 | 1,689 |

Req/s bằng số request chia tổng thời gian các đợt, mỗi đợt tính từ lúc gửi request đầu đến khi nhận xong response cuối. P95 dùng nearest-rank. Kết quả chỉ áp dụng cho tải và cấu hình đã đo.

### Thời gian phản hồi

Mỗi nhóm đo tuần tự 10 lượt khi model đã nạp. Với 10 mẫu, P95 theo nearest-rank bằng giá trị lớn nhất.

| Yêu cầu | Median (s) | P95 (s) |
|---|---:|---:|
| Kiến thức chung | 0,220 | 0,281 |
| Một fact | 0,288 | 0,374 |
| Nhiều thuộc tính | 2,127 | 2,658 |
| Nhiều vế | 0,379 | 0,442 |
| Phép tính | 0,599 | 0,793 |
| Từ chối | 0,514 | 0,930 |
| Dynamic Rules | 0,069 | 0,084 |
| Trả lời từng phần | 0,723 | 1,010 |
| Xác minh metadata | 1,193 | 1,363 |
| Exact cache | 0,110 | 0,143 |
| Semantic cache | 0,230 | 0,288 |

Một lượt kiến thức chung khi chưa nạp model mất 5,296 giây. Trên 71 ca E2E, trung vị là 0,935 giây, P95 là 1,778 giây và tối đa 2,230 giây. Không thể quy chênh lệch giữa các môi trường chạy cho riêng thuật toán.

## Hạn chế

**Final Revalidation chưa đạt toàn bộ tiêu chí nghiệm thu do FR-002 (High).** Nhóm đóng băng phiên bản hiện tại và giữ các hạn chế dưới đây.

- Email đăng ký chưa được xác minh.
- Qwen vẫn có thể hiểu sai câu hỏi phức tạp, thiếu ngữ cảnh hoặc nhiều vế. Phân loại tài liệu và câu hỏi có thể nhầm lĩnh vực. Nhãn hỗ trợ phân tích, còn phạm vi tìm kiếm do tài khoản hoặc tài liệu được chọn quyết định.
- OCR phụ thuộc vào chất lượng bản scan và cần Tesseract với `vie`, `eng`. Tệp `.doc` cần LibreOffice.
- **FR-001.** Qwen có thể tự thêm dấu vào câu trích không dấu (ví dụ `co` thành `có`), khiến backend từ chối dù tài liệu có đáp án. Đã tái hiện trên PDF, DOCX và Markdown.
- **FR-002 (High).** Hỏi mã thiết bị có thể nhận mã biên nhận hoặc mã hồ sơ dù câu trích đúng nguyên văn. Lỗi tái hiện 12/12 lượt [kiểm tra bổ sung](tests/evaluation/resume_attributes.py).
- **FR-003.** Khi hai nguồn có mã biên nhận khác nhau, câu trả lời có thể chưa nêu đủ cả hai nguồn.
- **CACHE-001.** Dưới tải có 2 semantic miss và 7 exact hit thay cho semantic hit sau đó. Các lượt này vẫn trả đúng fact.
- **META-EXTRA.** Hai trong bốn ca kiểm tra tên tệp bổ sung trả `insufficient` thay vì `system`. Không phát hiện lộ giá trị bị cấm trong các ca này.
- **PERF-001.** Câu hỏi nhiều thuộc tính có trung vị 20,028 giây ở mức 10 người đồng thời.
- **UI-001.** Điểm cộng metadata bằng 0 đôi khi hiển thị trống trong Inspector.
- Chưa có đánh giá độc lập của con người và chưa benchmark trên kho tài liệu quy mô lớn.
