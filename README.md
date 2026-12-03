# Reply Assistant

Hộp thư riêng cho Telegram và hai tài khoản Zalo, chạy bằng Docker Compose.

- **Cần anh trả lời** gom tin chưa đọc và gợi ý đang chờ từ cả ba hộp thư.
- **Đồng bộ từ điện thoại** hỗ trợ yêu cầu 7, 30 hoặc 90 ngày tin chữ của chat riêng. Zalo có thể trả ít hơn khoảng yêu cầu; cần xác nhận trên điện thoại. Tin nhập không kích hoạt Tự chat.

Để triển khai, cấu hình mạng trong compose.yaml, cung cấp .env riêng chứa TG_API_ID, TG_API_HASH, PROXY_URL và PROXY_API_KEY, rồi chạy docker compose up -d --build. Giữ volume dữ liệu và phiên đăng nhập ở máy chủ, ngoài Git.
