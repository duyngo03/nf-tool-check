# Tài liệu bàn giao kỹ thuật

## 1. Phạm vi snapshot

Snapshot được tạo từ source đang chạy ở workspace tại ngày 2026-08-16. Các
thay đổi chưa commit trong `main.py` và `service_api.py` đã được giữ lại.
`main.py` sau đó được làm sạch cho mục đích bàn giao: bỏ nội dung quảng bá,
updater được mã hóa/ẩn, comment và code chết, footer tác giả, tên tác giả trong
filename và log response NFToken. `new.py` không được source nào import và có
nội dung cũ hơn nên không đưa vào gói.

Các file/dữ liệu bị loại có chủ đích:

- `config.yml`: có API token và thông tin notification thật.
- `proxy.txt`: có proxy kèm thông tin xác thực.
- `cookies/`, `output/`, `failed/`, `broken/`, `debug/`: dữ liệu phiên, kết quả
  tài khoản hoặc artefact điều tra.
- `test.json`: dữ liệu thử nghiệm chưa được chứng minh là đã ẩn danh.
- `venv/`, `__pycache__/`, `.DS_Store`: dependency/cache cục bộ.
- `release.sh`: chứa user, host, port và đường dẫn máy chủ cũ.

## 2. Kiến trúc và luồng dữ liệu

```mermaid
flowchart LR
    C["CLI: main.py"] --> I["cookies/*.txt hoặc *.json"]
    C --> N["Netflix account/NFToken endpoints"]
    C --> R["output, failed, broken"]
    C --> M["Discord/Telegram nếu bật"]

    A["FastAPI: service_api.py"] --> T["Bearer API token"]
    A --> P["Proxy request/local/fallback"]
    P --> N
    A --> S["Selenium + Chromium cho TV"]
    S --> V["Netflix /tv2"]
    A --> D["debug/ khi có lỗi TV"]
```

`main.py` chịu trách nhiệm parse cookie, chuẩn hóa proxy, truy vấn trang tài
khoản, trích xuất thông tin, phân loại gói thuê bao, tạo NFToken, ghi kết quả và
gửi notification. `service_api.py` import trực tiếp `main` để tái sử dụng các
hàm này.

## 3. Giao diện vận hành

### CLI

- Entry point: `python main.py`.
- Input: `.txt` Netscape hoặc `.json` trong `cookies/`.
- Tạo/đọc: `config.yml`, `proxy.txt`, `output/`, `failed/`, `broken/`.
- Luồng CLI yêu cầu tối thiểu `NetflixId`; một số cookie còn lại là tùy chọn.

### API

- Entry point: `uvicorn service_api:app --host 0.0.0.0 --port 8000`.
- Xác thực hiện tại chỉ đọc header `Authorization: Bearer <token>`.
- `GET /health`: health check có xác thực.
- `POST /check-cookie`: nhận `cookies`, `proxy`, `include_config_info`.
- `POST /login-link`: nhận `cookies`, `proxy`, `nftoken_attempts`,
  `active_device` và `TV_code` khi thiết bị là TV.
- API yêu cầu cả `NetflixId` và `SecureNetflixId`, khác với CLI.

Mẫu request tối thiểu:

```json
{
  "cookies": {
    "NetflixId": "<redacted>",
    "SecureNetflixId": "<redacted>"
  }
}
```

## 4. Cấu hình

Ưu tiên API token:

1. Biến môi trường `API_TOKEN`.
2. `service_api.token` trong `config.yml`.

Các biến Selenium:

- `SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS` (mặc định 30).
- `SELENIUM_MAX_CONCURRENT` (mặc định 2).
- `SELENIUM_QUEUE_TIMEOUT_SECONDS` (mặc định 120).
- `CHROME_BINARY`, `CHROMEDRIVER_PATH` (tùy chọn).

`config.example.yml` chứa đầy đủ các nhóm `txt_fields`, `notifications`,
`display`, `retries` và `performance` mà source hiện tại sử dụng.

## 5. Kết nối outbound

Tùy luồng và cấu hình, ứng dụng kết nối tới:

- Netflix account, NFToken và `/tv2`.
- ProxyScrape để lấy danh sách proxy fallback khi không có proxy request/local.
- Discord webhook và Telegram API khi notification được bật.

Hạ tầng production nên allowlist theo chính sách của đơn vị vận hành và ghi rõ
chủ sở hữu cho từng kết nối.

## 6. Các điểm cần xử lý trước production

1. **Proxy công cộng:** API tự tải free proxy và gửi request có cookie Netflix
   qua proxy đó khi không có proxy cục bộ. Nên vô hiệu hóa fallback này hoặc
   thay bằng proxy tin cậy do đơn vị quản lý.
2. **Log chứa secret:** `/login-link` đang in account info, toàn bộ cấu trúc
   NFToken và login link ra stdout. Cần bỏ hoặc redaction trước khi gom log tập
   trung.
3. **Dữ liệu trả về:** response có thể trả lại cookie/header/login link. Chỉ
   truyền qua TLS, áp dụng retention ngắn và không lưu request/response body ở
   reverse proxy/APM.
4. **Debug TV:** HTML, JSON và screenshot được ghi vào `debug/`. Redaction hiện
   tại là best-effort; coi toàn bộ thư mục là dữ liệu nhạy cảm.
5. **API schema:** `CookieCheckResponse` không khai báo `cookie_header` và
   `info_lines`, trong khi handler/tài liệu cũ có sử dụng hoặc mô tả chúng.
   Cần thống nhất contract và bổ sung test schema.
6. **Sai lệch tài liệu cũ:** README cũ nói hỗ trợ `X-API-Token`, nhưng source
   hiện tại chỉ nhận `Authorization`. Không dựa vào `docs/UPSTREAM_README.md`
   cho contract production nếu chưa đối chiếu code.
7. **Bảo vệ API:** chưa có rate limit, audit chuẩn hóa, secret rotation hay cơ
   chế so sánh token constant-time. Đặt API sau gateway/reverse proxy có TLS và
   policy phù hợp.
8. **TLS:** luồng NFToken có `verify=False` và tắt cảnh báo chứng chỉ. Cần đánh
   giá lại và bật xác minh TLS nếu endpoint hỗ trợ.
9. **Kiểm thử:** repository chưa có test suite/CI có thể chạy lại. Bổ sung test
   cho parser, proxy normalization, response schema và các nhánh lỗi trước khi
   refactor lớn.
10. **Docker:** Dockerfile chỉ build runtime, không có `CMD`/`HEALTHCHECK` và
    chạy bằng user mặc định của image. Compose trong gói giúp khởi động nhưng
    hardening image vẫn còn là việc cần làm.

## 7. Checklist tiếp nhận

- [ ] Đổi toàn bộ secret; không tái sử dụng secret của hệ thống cũ.
- [ ] Chọn proxy tin cậy và tắt fallback proxy công cộng.
- [ ] Chạy sau HTTPS gateway; giới hạn IP/client và thêm rate limit.
- [ ] Tắt/redact log account, cookie, NFToken, login link.
- [ ] Xác nhận chính sách retention cho `output/`, `failed/`, `broken/`,
      `debug/` và log nền tảng.
- [ ] Chốt API contract rồi tạo integration test.
- [ ] Chạy smoke test bằng dữ liệu giả hoặc tài khoản test được ủy quyền.
- [ ] Chốt quy trình build, registry, rollback và secret rotation.
