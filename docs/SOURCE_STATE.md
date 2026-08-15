# Trạng thái source bàn giao

- Ngày tạo snapshot: 2026-08-16 (Asia/Saigon).
- Commit nền gần nhất: `d61e310` (`limit time out for selenium`).
- Snapshot nền có thay đổi chưa commit ở `main.py` và `service_api.py`.
- `service_api.py` là bản sao nguyên trạng. `main.py` là bản làm sạch có chủ
  đích từ snapshot hiện tại; phần xử lý nghiệp vụ được giữ, còn quảng bá,
  updater không thiết yếu, comment/code chết và log response nhạy cảm đã bỏ.

SHA-256 của source trong gói:

```text
main.py        F601CB73A6D54D50587E2A39F29BE2CBFFDB4DB6FD8ABB36D8FC41112C2D7E97
service_api.py 095D9016530EBD2B61EF5AD19375E34E4FB1369B221CE5A52176A14EC669A599
```

`docs/UPSTREAM_README.md` là tài liệu gốc để tham khảo lịch sử. Nếu nội dung
mâu thuẫn với `README.md`, `docs/HANDOVER.md` hoặc source, ưu tiên source và tài
liệu bàn giao.
