# Netflix Cookie Checker - gói bàn giao

Thư mục này là bản bàn giao đã được làm sạch từ trạng thái làm việc ngày
2026-08-16. `service_api.py` giữ nguyên snapshot hiện tại; `main.py` dựa trên
snapshot đó và đã được loại bỏ nội dung quảng bá, updater không thiết yếu,
comment/code chết và log response NFToken. Cookie, proxy có xác thực, API
token, webhook, log/debug, virtualenv và thông tin máy chủ triển khai của môi
trường cũ không được đưa vào gói.

Chỉ sử dụng công cụ với tài khoản và cookie mà đơn vị vận hành có quyền kiểm
tra. Cookie Netflix và NFToken có thể cấp quyền truy cập tài khoản, vì vậy phải
được xử lý như thông tin xác thực.

## Thành phần chính

- `main.py`: chương trình CLI đa luồng, đọc cookie từ `cookies/`.
- `service_api.py`: FastAPI với các route `/health`, `/check-cookie` và
  `/login-link`; Selenium/Chromium được dùng cho luồng kích hoạt TV.
- `config.example.yml`: cấu hình an toàn, không chứa secret.
- `.env.example`: danh sách biến môi trường của API/Selenium.
- `docker-compose.yml`: cấu hình chạy API bằng Docker.
- `docs/HANDOVER.md`: kiến trúc, dữ liệu, vận hành và các điểm cần xử lý.
- `docs/SOURCE_STATE.md`: nguồn của snapshot và checksum source.
- `docs/VERIFICATION.md`: các kiểm tra đã thực hiện và giới hạn kiểm thử.

## Khởi tạo cấu hình

PowerShell:

```powershell
Copy-Item .env.example .env
Copy-Item config.example.yml config.yml
Copy-Item proxy.example.txt proxy.txt
```

Linux/macOS:

```bash
cp .env.example .env
cp config.example.yml config.yml
cp proxy.example.txt proxy.txt
```

Đổi `API_TOKEN` trong `.env` thành chuỗi bí mật đủ dài. Không commit `.env`,
`config.yml`, `proxy.txt` hoặc dữ liệu trong các thư mục runtime.

## Chạy bằng Python 3.11

```bash
python -m venv .venv
```

Kích hoạt virtualenv, sau đó:

```bash
python -m pip install -r requirements.txt
```

Chạy API:

```bash
uvicorn service_api:app --host 0.0.0.0 --port 8000
```

Kiểm tra health:

```bash
curl http://127.0.0.1:8000/health \
  -H "Authorization: Bearer <API_TOKEN>"
```

Chạy CLI:

```bash
python main.py
```

Trước khi chạy CLI, đặt file cookie `.txt` hoặc `.json` được phép sử dụng vào
`cookies/`. Kết quả được ghi vào `output/`, `failed/` và `broken/`.

## Chạy API bằng Docker

Sau khi tạo `.env`:

```bash
docker compose up --build
```

`Dockerfile` không khai báo lệnh mặc định; `docker-compose.yml` cung cấp lệnh
khởi động Uvicorn. Nếu chạy image trực tiếp, thêm lệnh:

```bash
docker run --rm -p 8000:8000 --env-file .env \
  netflix-cookie-checker-handover \
  uvicorn service_api:app --host 0.0.0.0 --port 8000
```

## Trước khi đưa vào production

Đọc toàn bộ `docs/HANDOVER.md`, đặc biệt các mục về proxy công cộng, dữ liệu
nhạy cảm trong log/API response, xác thực API và sai lệch giữa tài liệu cũ với
source. Gói này là snapshot bàn giao, không phải chứng nhận production-ready.
