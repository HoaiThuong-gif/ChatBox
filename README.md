# Chạy Chatbox trên Windows

## 1. Chuẩn bị

- Cài Git, Python 3.11 trở lên và Ollama. Mở Ollama từ menu Start.
- Nếu cần đọc PDF scan, cài Tesseract OCR với dữ liệu ngôn ngữ `vie` và `eng`.
- Nếu cần đọc tệp Word `.doc` cũ, cài LibreOffice.

## 2. Tải dự án

Mở PowerShell, thay `URL_GIT` bằng địa chỉ kho Git của dự án rồi chạy.

```powershell
git clone "URL_GIT" Chatbox
cd Chatbox
```

## 3. Cài thư viện và tải mô hình

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen2.5:3b
ollama pull bge-m3
```

## 4. Chạy ứng dụng

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Giữ PowerShell mở và truy cập [http://127.0.0.1:8000](http://127.0.0.1:8000).
