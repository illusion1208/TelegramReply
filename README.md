# Reply Assistant

Hộp thư riêng cho Telegram và hai tài khoản Zalo, chạy bằng Docker Compose.

- **Cần anh trả lời** gom tin chưa đọc và gợi ý đang chờ từ cả ba hộp thư.
- **Đồng bộ từ điện thoại** hỗ trợ yêu cầu 7, 30 hoặc 90 ngày tin chữ của chat riêng. Zalo có thể trả ít hơn khoảng yêu cầu; cần xác nhận trên điện thoại. Tin nhập không kích hoạt Tự chat.

- Gợi ý xem 50 tin gần nhất. App học giọng từ tối đa 60 tin chữ ngắn do anh tự nhập, sửa rồi gửi hoặc gửi từ ngoài app, nếu lịch sử nền tảng có đủ. Tin AI và tin cũ không rõ nguồn chỉ dùng làm ngữ cảnh.
- Trong **Bộ nhớ & giọng riêng cho người này**, bấm **AI đề xuất ghi chú**, sửa phần thông tin hoặc chủ đề nếu cần rồi bấm **Lưu bộ nhớ**. Đề xuất chưa lưu không thay đổi hồ sơ.
- Chat riêng có 4 gợi ý: tiếp nối, góc khác, sáng tạo cách nói và mở ý mới. **Hợp nhất lúc này** là đề xuất để anh chọn, kèm lý do; điểm % thể hiện mức phù hợp theo AI, không phải xác suất được trả lời. Tự chat đợi 15 giây yên lặng trước khi soạn, chọn ô điểm cao nhất từ 75% và kiểm tra lại sau 3 giây. Khi thiếu điểm, câu chuyện đã kết thúc hoặc có nội dung cần duyệt, app không tự gửi.
- Gợi ý chat riêng có thể kèm nhận xét tâm trạng chỉ hiển thị trong app. Khi có dấu hiệu buồn, giận hoặc AI thiếu đánh giá hợp lệ, Tự chat giữ bản nháp để anh duyệt. Nhận xét không lưu vào hồ sơ.

- **Đọc ý:** trên các gợi ý có ghi chú riêng: người kia muốn gì, câu nào của họ anh chưa trả lời, ẩn ý nếu có căn cứ. Ghi chú được hiển thị riêng. App kiểm tra nội dung trùng ghi chú trước khi đưa ra bản nháp.
- **Hướng trả lời:** AI đề xuất 3–4 nút như *Đồng ý · Từ chối khéo · Hỏi lại*. Bấm một nút là tạo lại 4 gợi ý theo hướng đó.
- **Học từ cách anh sửa:** tối đa 8 cặp "AI viết → anh sửa" gần nhất của mỗi người được đưa cho AI để tránh lặp lỗi cũ. App ghi lại anh hay chọn ô nào để "Hợp nhất lúc này" chọn sát dần.
- **Giờ hiện tại:** AI biết giờ Việt Nam và khoảng im lặng giữa các tin. Đổi múi giờ bằng biến `REPLY_TIMEZONE` (mặc định `Asia/Ho_Chi_Minh`).
- **Chat mới:** khi chat chưa đủ 15 tin mẫu và anh bật học từ chỉnh sửa, app chỉ tham khảo số liệu về độ dài, emoji, viết tắt và xuống dòng từ chat cùng tài khoản có cùng nhãn Quan hệ anh đã nhập. Các số liệu này nằm trong RAM và được xóa khi đặt lại hồ sơ.
- **Ảnh và sticker:** mặc định tắt. Bật *Cho AI xem ảnh* trong Cài đặt để gửi qua proxy AI tối đa 2 ảnh hoặc sticker người kia vừa gửi. Model không đọc được ảnh thì app tự soạn từ chữ. Tự chat vẫn chỉ trả lời tin chữ.
- **Mục tiêu:** ghi mục tiêu trong *Bộ nhớ & giọng riêng*, ví dụ "rủ đi cafe thứ 7". AI dẫn dắt qua nhiều lượt, nhớ lo ngại người kia đã nêu và gợi ý bước tiếp. Khi họ lưỡng lự, đã đồng ý hoặc nên dừng, Tự chat giữ bản nháp cho anh duyệt. Có thêm văn phong **Thuyết phục**: chỉ dùng lý do thật, không ép, không gây áy náy.
- **Hiệu quả gợi ý:** trang Cài đặt có thống kê 30 ngày: tỉ lệ gửi nguyên không sửa, ô hay chọn, "Hợp nhất lúc này" có trùng ý anh không, và người kia đáp lại tin từ gợi ý so với tin anh tự gõ. Mỗi lượt gửi liên tiếp trong 24 giờ chỉ tính tin cuối khi đo tỷ lệ phản hồi. Dữ liệu tính từ lúc cập nhật.

Để triển khai, cấu hình mạng trong compose.yaml, cung cấp .env riêng chứa TG_API_ID, TG_API_HASH, PROXY_URL và PROXY_API_KEY, rồi chạy docker compose up -d --build. Giữ volume dữ liệu và phiên đăng nhập ở máy chủ, ngoài Git.
