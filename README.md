# ChatBox

ChatBox là ứng dụng chat chạy cục bộ, có thể trả lời thông thường hoặc dựa trên tài liệu bạn tải lên. Ứng dụng dùng FastAPI, HTML/CSS/JavaScript, SQLite với FTS5, ChromaDB và Ollama. Qwen 2.5 tạo câu trả lời, còn BGE-M3 lập chỉ mục ngữ nghĩa.

## Tính năng

- Đăng ký, đăng nhập và đăng xuất. Mỗi tài khoản có tài liệu, Memory, lịch sử chat, cache và quy tắc riêng.
- Nhận biết tài liệu trùng nội dung. Với tài liệu cùng tên nhưng khác nội dung, bạn chọn cập nhật bản hiện có hoặc tạo tài liệu độc lập.
- Khi cập nhật, phiên bản cũ được loại khỏi nguồn truy xuất. Khi xóa, hệ thống đồng bộ Memory, chỉ mục và cache liên quan.
- Data Inspector cho developer xem tài liệu, Memory, chỉ mục, cache và các bước thực tế của lượt trả lời. Ứng dụng đóng client và giải phóng khóa ChromaDB khi tắt để có thể mở lại kho khi khởi động.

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

## Data Inspector dành cho developer

Đặt `$env:CHATBOX_DEVELOPER_INSPECTOR = "1"` trước khi chạy lệnh Uvicorn. Đăng nhập từ máy chạy ứng dụng và mở **Memory → Inspector dành cho developer**. Inspector chỉ đọc dữ liệu thuộc tài khoản hiện tại. Debug mặc định tắt. Để tắt lại, đặt biến về `"0"` và khởi động lại.

## Hạn chế

Email đăng ký chưa được xác minh. Chế độ dựa trên tài liệu đôi khi yêu cầu làm rõ câu hỏi nhiều vế dù tài liệu có đủ thông tin. Khi mô hình embedding chưa sẵn sàng, truy xuất dùng từ khóa. PDF scan cần Tesseract với gói `vie` và `eng`. Tệp Word `.doc` cũ cần LibreOffice.
