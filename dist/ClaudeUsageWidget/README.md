# Claude Usage Widget

Widget nhỏ luôn nổi trên desktop, hiển thị **usage limit** của một hoặc nhiều tài khoản:

- **Claude**: giống thẻ "Plan usage limits" trong app Claude (ví dụ *Weekly · all models 33%*, *Weekly · Fable 50%*, giờ reset)
- **ChatGPT**: limit **Codex** của gói ChatGPT Plus/Pro/Business (*5h limit*, *Weekly limit*). OpenAI không cung cấp số tin nhắn chat còn lại trên chatgpt.com.

Mỗi tài khoản hiện kèm **email** đang đăng nhập. Widget cũng hiện số token Claude Code đã dùng trên máy.

- Tự cập nhật mỗi 3 phút; nút **⟳** tải lại ngay
- Nút **>_** cạnh email mỗi tài khoản: mở terminal chạy Claude Code / Codex **bằng đúng tài khoản đó** (Windows Terminal hoặc PowerShell trên Windows, Terminal trên Ubuntu). Thoát CLI xong, cửa sổ vẫn giữ tài khoản đó: gõ `claude` / `codex` để mở lại.
- Nút **⚙** (khi mở rộng): cài đặt tài khoản (thêm / đặt tên / đăng nhập lại / bỏ theo dõi)
- Nút **—** thu nhỏ còn một thanh, **mỗi tài khoản một vòng tròn** (Claude: *Weekly · all models*; ChatGPT: limit cao nhất; rê chuột xem chi tiết); **▢** mở rộng lại
- Nút **✕** ẩn widget (Windows: vẫn chạy ở khay hệ thống; Ubuntu khi bật thanh trên cùng: chạy ngầm), tắt hẳn bằng **Thoát**; kéo để di chuyển (nhớ vị trí); **chuột phải** mở menu (kích thước hiển thị, luôn nổi trên cùng, tự chạy khi khởi động…)
- **Kích thước hiển thị** 80%–175%: chọn trong **⚙ Cài đặt** hoặc **chuột phải → Kích thước hiển thị**
- **Bố cục** (Ubuntu): nhiều tài khoản xếp thành lưới nằm ngang (Tự động: 1 tài khoản 1 cột, 2–4 → 2 cột, 5–9 → 3, từ 10 → 4; hoặc chọn 1–4 cột) trong **⚙ Cài đặt** hoặc **chuột phải → Bố cục**. Cao quá màn hình thì cuộn được.
- Màu: xanh → vàng (≥ 75%) → đỏ (≥ 90%)

---

## Thêm tài khoản & đăng nhập — widget tự lo

Bấm **⚙ → + Thêm tài khoản Claude** hoặc **+ Thêm tài khoản ChatGPT**. Widget mở cửa sổ PowerShell (Windows) / Terminal (Ubuntu):

1. Nếu máy chưa có CLI → tự cài (Claude Code từ `claude.ai`, Codex CLI từ `chatgpt.com/codex`)
2. Mở trình duyệt để đăng nhập. **Kiểm tra trình duyệt đang đăng nhập đúng tài khoản muốn thêm** (nếu không, đăng xuất / chuyển tài khoản rồi mở lại link)
3. Widget kiểm tra mỗi 3 giây, đăng nhập xong là **tự hiện limit và email**

Mỗi tài khoản lưu đăng nhập trong thư mục riêng:

| | Tài khoản đầu tiên | Tài khoản thêm |
|---|---|---|
| Claude | `~/.claude` (đăng nhập Claude Code thường dùng) | `~/.claude-accounts/account-N` |
| ChatGPT | `~/.codex` (đăng nhập Codex thường dùng) | `~/.codex-accounts/account-N` |

Khi một tài khoản chưa đăng nhập hoặc phiên đăng nhập không làm mới được, widget hiện nút **Đăng nhập Claude / Đăng nhập ChatGPT** cho tài khoản đó.
**Bỏ theo dõi** chỉ ẩn tài khoản khỏi widget: không đăng xuất, không xoá thư mục đăng nhập.

**Xoá tài khoản** (có hỏi xác nhận, không hoàn tác được) = đăng xuất trên máy + bỏ theo dõi + xoá file đăng nhập:
- Tài khoản thêm (`account-N`): xoá cả thư mục `account-N` đó.
- Tài khoản mặc định (`~/.claude`, `~/.codex`): chỉ xoá file đăng nhập (`.credentials.json` / `auth.json`), giữ nguyên lịch sử. Lưu ý: Claude Code / Codex trên máy cũng bị đăng xuất theo.

<details><summary>Muốn tự làm bằng tay?</summary>

| | Windows (PowerShell) | Ubuntu (Terminal) |
|---|---|---|
| Cài Claude Code | `irm https://claude.ai/install.ps1 \| iex` | `curl -fsSL https://claude.ai/install.sh \| bash` |
| Đăng nhập Claude | `claude auth login` | `claude auth login` |
| Cài Codex CLI | `irm https://chatgpt.com/codex/install.ps1 \| iex` | `curl -fsSL https://chatgpt.com/codex/install.sh \| sh` |
| Đăng nhập ChatGPT | `codex login` | `codex login` |

Tài khoản thêm: đặt biến `CLAUDE_CONFIG_DIR` / `CODEX_HOME` thành thư mục của tài khoản trước khi đăng nhập.

</details>

## Chạy widget

### Windows 10/11 — `Windows\ClaudeUsageWidget.exe`
- **Nhấp đúp** là chạy. Không cần cài đặt, không cần quyền admin.
- Lần đầu Windows có thể hiện *"Windows protected your PC"* (vì file chưa có chữ ký số) → bấm **More info → Run anyway**.
- Nên chép file exe vào một chỗ cố định (ví dụ `Documents`) rồi **chuột phải widget**:
  - **Tạo shortcut trên Desktop**
  - **Tự chạy khi khởi động Windows**
- **Khay hệ thống** (góc phải thanh tác vụ, có thể nằm trong mũi tên **^**): biểu tượng vòng tròn hiện % usage, rê chuột xem từng tài khoản. Bấm vào để mở menu: **Ẩn/Hiện widget**, **Tải lại limit ngay**, **Cài đặt tài khoản…**, **Thoát**.
  - Muốn biểu tượng luôn hiện ngoài thanh tác vụ: kéo nó từ ô **^** ra thanh tác vụ (hoặc Settings → Personalization → Taskbar → Other system tray icons → bật **Claude Usage Widget**).
  - Widget đang ẩn mà nhấp đúp file exe lần nữa thì widget hiện lại.
- Gỡ: tắt mục "Tự chạy…", thoát widget, xoá file exe (và thư mục `%LOCALAPPDATA%\ClaudeUsageWidget` nếu muốn).

### Ubuntu 22.04+ — `Ubuntu/ClaudeUsageWidget`
- **Giải nén file zip ngay trong Ubuntu** (chuột phải file zip → *Extract*), rồi **click đúp** file `Ubuntu/ClaudeUsageWidget`.
  - Đừng kéo thả riêng file `ClaudeUsageWidget` từ Windows vào: file sẽ mất quyền chạy.
  - Click đúp mà không chạy? Chuột phải file → *Properties* → bật **Executable as Program**, rồi click đúp lại.
  - Vẫn không được? Mở Terminal trong thư mục đó (chuột phải chỗ trống → *Open in Terminal*) và chạy
    `chmod +x ClaudeUsageWidget && ./ClaudeUsageWidget` để xem thông báo lỗi.
- Khi chạy lần đầu, widget **tự thêm vào menu ứng dụng**. Từ đó mở bằng phím **Super** → gõ *Claude Usage*,
  hoặc chuột phải icon trên dock → **Pin to Dash** để click 1 lần là mở.
- Nên chép file vào chỗ cố định (ví dụ `~/Apps`) trước khi chạy lần đầu. Nếu sau này di chuyển file, chạy lại 1 lần là menu tự cập nhật.
- Nếu máy thiếu thư viện GTK, widget sẽ hỏi cài (nhập mật khẩu là xong).
- **Chuột phải widget → Tự chạy khi đăng nhập** nếu muốn widget tự mở khi bật máy.
- **Hiện usage trên thanh trên cùng** (Ubuntu 24.04+): chuột phải widget (hoặc ⚙ Cài đặt) → tick **Hiện usage trên thanh trên cùng** → bấm OK.
  - Widget tự khởi động lại thanh GNOME để nạp tiện ích (thanh nháy khoảng 1 giây, cửa sổ giữ nguyên). Phiên Wayland thì cần đăng xuất rồi đăng nhập lại 1 lần.
  - Thanh trên cùng hiện vòng tròn % cho mỗi tài khoản (giống widget thu gọn). Bấm vào để xổ ra bảng giống hệt widget phóng to (cùng kích thước hiển thị và bố cục lưới), với các nút nhỏ trên đầu: ⬆ cập nhật, ⚙ cài đặt, ⟳ tải lại, ▢ mở widget (rê chuột lên nút để xem chú thích).
  - Khi cập nhật widget bản mới, widget tự hỏi để áp dụng bản mới cho thanh trên cùng.
  - Khi bật, nút ✕ của widget chỉ ẩn widget; widget vẫn chạy ngầm để cập nhật số liệu. Muốn tắt hẳn: chuột phải → **Thoát** (tiện ích sẽ tự chạy ngầm lại sau khoảng 1 phút).
  - Tắt: bỏ tick mục đó (tiện ích biến khỏi thanh ngay).
- Bản thân cửa sổ widget không kéo lên được thanh trên cùng: vùng đó GNOME giữ để nhận chuột cho chính nó.
- Gỡ: tắt "Tự chạy…" và "Hiện usage trên thanh trên cùng", xoá file, xoá `~/.local/share/applications/claude-usage-widget.desktop`, `~/.local/share/gnome-shell/extensions/claude-usage@claude-usage-widget` và `~/.config/claude-usage-widget`.
- Chạy trên Ubuntu 20.04 trở lên và các bản Linux khác có `python3` (Debian, Mint, Fedora, openSUSE, Arch…). Thiếu thư viện GTK thì widget tự hỏi cài.
- Máy ARM (Raspberry Pi, máy ảo trên Mac chip M…): click đúp không chạy được. Lần đầu mở Terminal ở thư mục chứa file và chạy `python3 ClaudeUsageWidget`; sau đó mở từ menu ứng dụng như bình thường.
- Nút đăng nhập tự cài Claude Code / Codex CLI nếu máy chưa có. Máy chỉ có curl bản Snap vẫn cài được: widget tự dùng curl thường hoặc wget, và thử lại bằng npm nếu cần.

---

## Lỗi thường gặp (dòng chữ đỏ trên widget)

| Lỗi | Cách xử lý |
|---|---|
| chưa đăng nhập / phiên đăng nhập hết hạn / không hợp lệ (401) | Bấm nút **Đăng nhập** của tài khoản đó trên widget |
| Cửa sổ đăng nhập báo cài CLI không thành công | Kiểm tra mạng, bấm **Mở lại cửa sổ đăng nhập**, hoặc cài thủ công ở mục "tự làm bằng tay" |
| tài khoản không có limit Codex | Gói ChatGPT Free không có limit Codex để hiển thị |
| gọi quá nhiều lần (429) | Đợi vài phút, widget tự thử lại |

Số liệu cũ hơn 15 phút hiện màu vàng.

## Quyền riêng tư & lưu ý

- Widget đọc file đăng nhập của từng tài khoản (`.credentials.json` của Claude Code, `auth.json` của Codex) và **chỉ gửi token tới chính nhà cung cấp đó** (`api.anthropic.com` / `platform.claude.com`, `chatgpt.com` / `auth.openai.com`).
- Khi phiên đăng nhập hết hạn, widget **tự làm mới** bằng refresh token và ghi token mới vào đúng file đăng nhập của tài khoản đó (như Claude Code / Codex tự làm), để theo dõi liên tục cả tài khoản ít dùng.
- Số liệu limit lấy từ các endpoint mà Claude Code / Codex dùng nội bộ — **không phải API công khai**; nhà cung cấp có thể thay đổi bất cứ lúc nào, khi đó widget sẽ báo lỗi.
- Dòng "Token Claude Code trên máy này" chỉ đếm từ log cục bộ của Claude Code, không gồm chat trên app/web.
- Công cụ cá nhân, không phải sản phẩm chính thức của Anthropic hay OpenAI.
