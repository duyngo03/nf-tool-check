# Kết quả kiểm tra gói bàn giao

Ngày kiểm tra: 2026-08-16.

- `service_api.py`, `requirements.txt`, `Dockerfile` và `LICENSE` là bản sao
  byte-for-byte từ trạng thái workspace hiện tại. `main.py` là bản đã làm sạch
  có chủ đích; checksum và phạm vi thay đổi được ghi trong `SOURCE_STATE.md`.
- `main.py` và `service_api.py` compile thành công bằng Python 3.12.13 (không
  ghi bytecode vào gói). `main.py` được compile lại sau bước làm sạch.
- `docker compose --env-file .env.example config --quiet` hoàn tất thành công
  bằng Docker Compose trên máy tạo gói.
- Đã đối chiếu các giá trị thực trong `config.yml`, `proxy.txt`, `release.sh`
  và cookie đầu vào của workspace với toàn bộ file trong gói. Không có API
  token, URL notification, proxy credential, host/path triển khai hoặc giá trị
  cookie thực bị sao chép vào gói. Từ `root` xuất hiện trong source là từ ngữ
  chung, không phải thông tin host/user đã được bàn giao.
- Các thư mục runtime chỉ chứa `.gitignore` để giữ cấu trúc và chặn commit dữ
  liệu phát sinh.

Chưa chạy integration test gọi Netflix hoặc proxy bên thứ ba vì bước đó cần
cookie/tài khoản test được ủy quyền và kết nối ngoài. Smoke test import FastAPI
cũng không chạy trên host tạo gói vì runtime sạch không cài dependency của dự
án; bên nhận cần tạo virtualenv mới từ `requirements.txt` rồi chạy test trong
môi trường kiểm thử của mình.
