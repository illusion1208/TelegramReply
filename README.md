# Reply Assistant

Hộp thư riêng cho Telegram và hai tài khoản Zalo, chạy bằng Docker Compose.

- **Cần anh trả lời** gom tin chưa đọc và gợi ý đang chờ từ cả ba hộp thư.
- **Đồng bộ từ điện thoại** hỗ trợ yêu cầu 7, 30 hoặc 90 ngày tin chữ của chat riêng. Zalo có thể trả ít hơn khoảng yêu cầu; cần xác nhận trên điện thoại. Tin nhập không kích hoạt Tự chat.

- Gợi ý xem 50 tin gần nhất. App học giọng từ tối đa 60 tin chữ ngắn do anh tự nhập, sửa rồi gửi hoặc gửi từ ngoài app, nếu lịch sử nền tảng có đủ. Tin AI và tin cũ không rõ nguồn chỉ dùng làm ngữ cảnh.
- Trong **Bộ nhớ & giọng riêng cho người này**, bấm **AI đề xuất ghi chú**, sửa phần thông tin hoặc chủ đề nếu cần rồi bấm **Lưu bộ nhớ**. Đề xuất chưa lưu không thay đổi hồ sơ.
- Chat riêng có 4 gợi ý: tiếp nối, góc khác, sáng tạo cách nói và mở ý mới. **Hợp nhất lúc này** là đề xuất để anh chọn, kèm lý do; Tự chat vẫn dùng ô đầu khi đủ điều kiện.
- Gợi ý chat riêng có thể kèm nhận xét tâm trạng chỉ hiển thị trong app. Khi có dấu hiệu buồn, giận hoặc AI thiếu đánh giá hợp lệ, Tự chat giữ bản nháp để anh duyệt. Nhận xét không lưu vào hồ sơ.

Để triển khai, cấu hình mạng trong compose.yaml, cung cấp .env riêng chứa TG_API_ID, TG_API_HASH, PROXY_URL và PROXY_API_KEY, rồi chạy docker compose up -d --build. Giữ volume dữ liệu và phiên đăng nhập ở máy chủ, ngoài Git.
