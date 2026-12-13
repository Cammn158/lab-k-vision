# Kế Hoạch Chi Tiết (Đã Chốt Thông Số): "Lab-K Vision" — Giai Đoạn 1

Toàn bộ thông số thực tế từ máy và mạng Tailscale đã được điền sẵn. Kiến trúc Giai đoạn 1 tinh gọn tuyệt đối: **không cần MQTT Broker, không phụ thuộc Wi-Fi lab, không FaceID/Telegram**, tập trung vào 3 trụ cột hoạt động ổn định 24/7: **Đếm người vào/ra chuẩn -> Chuông Circle K cực lớn qua OLLI Maika -> Cảnh báo & Điều khiển 2 chiều trên 2 con M5Stack Core2**.

---

## Phần 1: Thông Số Thực Tế Đã Thu Thập & Khóa Cấu Hình

> [!abstract]+ Thông số phần cứng & mạng đã xác nhận
> - **Linux NUC (tại cửa)**:
>   - Tailscale Hostname: `aclab-1.tail700392.ts.net`
>   - Tailscale IP: `100.122.150.16` (đang `active`), có Bluetooth tích hợp
>   - Máy quản trị Windows hiện tại: `eimecheie` (`100.80.56.103`)
>   - Camera: Camera USB cắm trực tiếp vào NUC (`/dev/video0`)
> - **Loa cửa kêu lớn — OLLI Maika**:
>   - Tên Bluetooth thực tế: `CR7` (`Speakers (CR7)`)
>   - Địa chỉ MAC Bluetooth: `E3:B3:E9:06:81:C2`
>   - VID / PID: `1D6B:0246` (BlueZ Linux)
>   - Công suất & Nguồn: **15W (4Ω)** + 2 màng rung thụ động, nguồn rời **12V-2A** (cắm 24/7)
>   - Bluetooth Profiles xác nhận: **A2DP Audio Sink (`0x110B`)** + **AVRCP (`0x110C`, `0x110E`)** — *không có profile Hands-Free HFP/HSP*, cực tốt cho Linux vì không bao giờ bị tự chuyển sang chế độ âm thanh đàm thoại bị rè.
>   - Không có cổng AUX 3.5 mm; bật ghép nối bằng nút cứng: giữ **Nút Kích hoạt (chấm tròn) + Nút `+`** trong 2 giây -> vòng LED xanh dương xoay vòng.
> - **2× M5Stack Core2**:
>   - Phần cứng: `ESP32-D0WDQ6-V3` (16 MB Flash, 8 MB PSRAM), cảm ứng 320×240 FT6336U, loa 1W-0928 (`NS4168` I2S), motor rung.
>   - Thư viện bắt buộc: **`M5Unified`** (tự tương thích cả Core2 v1.0 `AXP192` và v1.1 `AXP2101`).
>   - Nguồn: Cấp nguồn USB-C 24/7 cho cả 2 node (M5 #1 cắm thẳng vào cổng USB của NUC).
> - **Kiến trúc truyền thông đã chốt**: **`SERIAL_ESPNOW`** (NUC <-> USB-Serial <-> M5 #1 <-> ESP-NOW <-> M5 #4).
> - **Phạm vi Giai đoạn 1**: Đếm người vào/ra (YOLO OpenVINO + ByteTrack + LineZone) + Chuông lớn OLLI Maika + M5 #1 dự phòng/hiển thị + M5 #4 cảnh báo góc sâu/điều khiển + Web Calibration qua Tailscale. (Chừa sẵn kiến trúc mở cho FaceID & Telegram ở Giai đoạn 2).

---

## Phần 2: Kiến Trúc Hệ Thống `SERIAL_ESPNOW` + Bluetooth Audio

```mermaid
flowchart TD
    ADMIN["Laptop / Điện thoại quản trị (Tailscale)"]
    TS["Tailscale (100.122.150.16:8000)"]
    CAM["Camera USB (/dev/video0)"]
    NUC["Linux NUC aclab-1: Vision AI + FastAPI + SQLite + Audio Manager"]
    MAIKA["Loa OLLI Maika 'CR7' (15W, BT MAC E3:B3:E9:06:81:C2)"]
    M1["M5 Core2 #1: DOOR_CHIME (Cửa - USB-Serial /dev/m5_door + ESP-NOW Bridge)"]
    M4["M5 Core2 #4: DESK_GUARD (Góc sâu / Bàn quản lý - Thuần ESP-NOW)"]

    ADMIN -->|"Web UI vẽ vạch / Test chuông / Log"| TS
    TS <-->|"FastAPI bind tailscale0"| NUC
    CAM -->|"OpenCV 15-30 FPS"| NUC
    NUC -->|"Bluetooth 5.0 A2DP (Chuông Circle K 15W)"| MAIKA
    NUC <-->|"USB-Serial 115200 NDJSON"| M1
    M1 <-->|"ESP-NOW Ch.1 Unicast + ACK (độ trễ < 10ms)"| M4
```

### 1. Điểm mạnh của kiến trúc này
- **Không cần cài Mosquitto MQTT, không cấu hình Wi-Fi trên ESP32**: Không lo Wi-Fi trường chặn LAN (AP Isolation / 802.1X), không lo đổi IP LAN, mất điện có lại tự phục hồi hoàn toàn.
- **Kêu lớn chuẩn Circle K + không bao giờ bị câm**:
  - **Kênh chính (15W)**: NUC phát trực tiếp file WAV Circle K / Siren chất lượng cao qua Bluetooth A2DP sang loa OLLI Maika `CR7`.
  - **Kênh đồng bộ / dự phòng tự động (1W)**: M5 #1 lưu sẵn bản WAV đã master (boost 1.8–3.5 kHz, volume `255` trong LittleFS). Khi Maika đang kết nối tốt, có thể chọn `M5 #1 chỉ hiển thị + rung` hoặc `phát phụ trợ`; nếu watchdog phát hiện Bluetooth tới `CR7` tạm rớt -> **tự động bật M5 #1 kêu max công suất** để không bỏ sót lượt khách nào.
- **Trị triệt để bệnh "nuốt đầu tiếng" trên loa Bluetooth Linux**:
  - Chèn `150 ms` khoảng lặng nhẹ trước nốt nhạc đầu tiên của file WAV + tắt `suspend-on-idle` của PipeWire/PulseAudio (hoặc chạy luồng keepalive yên lặng), đồng thời chạy watchdog tự `bluetoothctl connect E3:B3:E9:06:81:C2` nếu loa mất kết nối.
  - Bấm nút **tắt micro (mute mic)** trên đỉnh loa Maika để tránh kích hoạt trợ lý ảo ngoài ý muốn.

> [!warning]+ Lưu ý trước khi ghép nối OLLI Maika vào NUC `aclab-1`
> Hiện tại loa `CR7` (`E3:B3:E9:06:81:C2`) đang kết nối với máy Windows `eimecheie`. Trước khi chạy script ghép nối trên NUC Linux, hãy **Disconnect / Remove `CR7` khỏi Windows** để Windows không tự giật lại kết nối Bluetooth khi bật máy.

---

### 2. Phân vai chi tiết 2 con M5Stack Core2

- **M5 #1 — `DOOR_CHIME` (Cắm USB-C trực tiếp vào NUC tại cửa)**:
  - Đóng vai trò kép: **Màn hình chào & loa dự phòng tại cửa** + **Cầu nối USB-Serial <-> ESP-NOW** cho M5 #4.
  - Màn hình 320×240: Hiện cỡ chữ lớn `"WELCOME!"` (xanh lá khi vào) / `"GOODBYE"` (xanh dương khi ra) / `"ALERT!"` (nháy đỏ khi `NIGHT_ARMED`), kèm sĩ số `IN LAB: N` và trạng thái kết nối tới M5 #4 (`LINK OK / LOST`).
  - 3 nút cảm ứng dưới màn hình:
    - `BtnA`: Gửi lệnh `TEST_CHIME` lên NUC (test cả loa Maika + M5 #1 + M5 #4).
    - `BtnB`: `SNOOZE 15m` (tạm tắt tiếng 15 phút, tự mở lại).
    - `BtnC`: Bật/tắt chế độ M5 #1 kêu song song với Maika (`LOCAL SPK ON/OFF`).
- **M5 #4 — `DESK_GUARD` (Góc sâu / Bàn quản lý, cấp nguồn USB-C rời)**:
  - **Báo khách cho người đeo tai nghe**: Khi nhận `ENTER` từ ESP-NOW -> chớp sáng toàn màn hình 3 nhịp + rung motor tích hợp 2 lần + tiếng bíp nhẹ (tắt hẳn khi ở chế độ `MUTE`).
  - **Bảng điều khiển trung tâm**: Hiện sĩ số `IN LAB`, chế độ (`NORMAL` / `MUTE` / `NIGHT`), trạng thái kết nối NUC/M5 #1 + trạng thái loa Maika (`BT OK/ERR`), và 4 sự kiện gần nhất.
  - 3 nút cảm ứng + chạm màn hình:
    - `BtnA`: Đổi Mode tuần hoàn `NORMAL -> MUTE -> NIGHT` (đồng bộ ngược về M5 #1 & NUC ngay lập tức).
    - `BtnB`: Chỉnh sĩ số (`+1` nhấn ngắn, `-1` nhấn giữ 0.8s; hoặc vùng chạm `+1 / -1 / Reset 0` trên màn hình).
    - `BtnC`: Bấm `ACK` tắt cảnh báo đang nháy / ping kiểm tra kết nối.
  - **Last-Person-Out Checklist**: Khi sĩ số chuyển từ `1 -> 0` (hoặc bấm sang `NIGHT`), hiện màn hình vàng nhắc kiểm tra: *Mỏ hàn — Nguồn DC — Máy in 3D — Điều hòa — Đèn*.

---

### 3. Giao thức NDJSON & ESP-NOW (Payload < 200 byte)

Dùng cùng một cấu trúc JSON ngắn cho cả USB-Serial (kết thúc bằng `\n`) và ESP-NOW (giới hạn 250 byte/gói), kèm khóa mạng `"k":"labk"` và số thứ tự `"seq"` để chống xử lý trùng:

- **NUC -> M5 #1 -> M5 #4 (Sự kiện cửa)**:
  ```json
  {"k":"labk","t":"ev","seq":42,"ev":"ENTER","cnt":3,"snd":"circle_k","bt":1}
  ```
  - `ev`: `"ENTER"` | `"EXIT"` | `"INTRUDER"` | `"TEST"`
  - `bt`: `1` (Maika đang kết nối) | `0` (Maika rớt -> M5 #1 tự động phát loa 1W mức max thay thế!)
- **NUC -> M5 #1 -> M5 #4 (Đồng bộ trạng thái mỗi 5s & ngay khi đổi)**:
  ```json
  {"k":"labk","t":"st","mode":"NORMAL","cnt":3,"fps":20,"bt":1,"snz":0}
  ```
- **M5 #4 / M5 #1 -> NUC (Lệnh điều khiển)**:
  ```json
  {"k":"labk","t":"cmd","src":"GUARD","cmd":"SET_MODE","val":"MUTE"}
  ```
  - `cmd`: `"SET_MODE"` (`NORMAL`/`MUTE`/`NIGHT`) | `"ADJ_CNT"` (`+1`/`-1`/`0`) | `"TEST_CHIME"` | `"SNOOZE"` (`900`)
- **ESP-NOW Auto-Discovery (Không cần tra MAC thủ công)**:
  - Cả 2 con cố định chạy trên **Wi-Fi Channel 1** (`WIFI_MODE_STA`, không nối AP).
  - Khi chưa có peer lưu trong NVS (`Preferences`), M5 #4 gửi gói broadcast `{"k":"labk","t":"hello"}` mỗi 2 giây; M5 #1 nhận được sẽ tự thêm MAC của M5 #4 làm **Unicast Peer** và gửi trả `"hello_ack"`, cả 2 lưu MAC vào NVS để dùng Unicast có hardware ACK từ các lần khởi động sau (hỗ trợ giữ `BtnA + BtnC` khi boot để xóa ghép nối cũ nếu đổi máy).

---

### 4. Cấu trúc dự án tại `D:\01_Workspace\lab-k-vision`

```text
lab-k-vision/
├── PLAN.md
├── .gitignore
├── nuc-server/
│   ├── config.yaml                   # Tham số camera, vạch đếm, Bluetooth CR7, Serial, Tailscale
│   ├── requirements.txt
│   ├── scripts/
│   │   ├── generate_audio_assets.py  # Tạo & master WAV (có bản 150ms pad cho BT Maika + bản max-RMS cho Core2)
│   │   └── setup_maika_bt.sh         # Script pair/trust/auto-reconnect E3:B3:E9:06:81:C2 + tắt suspend-on-idle
│   ├── app/
│   │   ├── main.py                   # Khởi chạy Vision, Serial Bridge, BT Audio Watchdog, FastAPI
│   │   ├── config.py                 # Đọc/ghi config.yaml an toàn (cập nhật vạch đếm từ Web UI)
│   │   ├── vision/
│   │   │   └── counter.py            # OpenCV watchdog + YOLO OpenVINO + ByteTrack + LineZone + debounce
│   │   ├── audio/
│   │   │   └── maika_player.py       # Phát WAV không chặn ra A2DP sink CR7 + watchdog reconnect
│   │   ├── transport/
│   │   │   └── serial_bridge.py      # PySerial NDJSON đọc/ghi /dev/m5_door + auto-reconnect USB
│   │   ├── storage/
│   │   │   └── db.py                 # SQLite lưu lịch sử ra/vào & khôi phục count khi reboot
│   │   └── web/
│   │       ├── api.py                # FastAPI (bind 100.122.150.16:8000): MJPEG on-demand, REST, WS
│   │       └── static/index.html     # Giao diện kéo thả vạch cửa, test chuông, xem log & trạng thái BT/M5
│   └── deploy/
│       ├── lab-k-vision.service      # systemd unit chạy nền 24/7
│       └── 99-m5-door.rules          # udev rule gắn cố định /dev/m5_door cho M5Stack Core2 (CP2104/CH9102)
└── firmware-core2/
    ├── platformio.ini                # 2 env: [env:m5_door] & [env:m5_guard], lib M5Unified + ArduinoJson
    ├── data/                         # LittleFS chứa WAV đã master cho Core2
    └── src/
        ├── main.cpp
        ├── protocol.h                # Struct & helper JSON dùng chung
        ├── espnow_link.cpp           # ESP-NOW Ch.1 + Auto-Discovery + Unicast ACK + Heartbeat
        ├── audio_engine.cpp          # M5.Speaker volume 255 phát WAV LittleFS + fallback tone
        ├── role_door.cpp             # M5 #1: Serial <-> ESP-NOW Bridge + UI cửa + 3 nút A/B/C
        └── role_guard.cpp            # M5 #4: UI bàn quản lý + nháy/rung + Last-Out checklist
```

---

## Phần 3: Master Prompt Đã Khóa Thông Số (Sẵn Sàng Kiểm Tra & Thực Thi)

```text
Hãy triển khai Giai đoạn 1 (gọn, ổn định 24/7) cho dự án quản lý phòng lab "Lab-K Vision" bên trong workspace `D:\01_Workspace\lab-k-vision`.

=== 1. THÔNG SỐ THỰC TẾ ĐÃ CHỐT ===
- Mục tiêu Giai đoạn 1: Đếm người vào/ra chính xác qua Camera USB -> phát chuông Circle K cực lớn qua loa Bluetooth OLLI Maika (kết hợp M5 #1 dự phòng/hiển thị) -> nháy màn hình, rung và điều khiển 2 chiều trên M5 #4 -> cân chỉnh vạch cửa qua Web UI trên Tailscale. CHƯA triển khai FaceID và Telegram/Discord ở giai đoạn này (chừa hook sạch cho Giai đoạn 2).
- Server Linux NUC:
  + Tailscale Host: `aclab-1.tail700392.ts.net` (IP: `100.122.150.16`), chạy Linux, có Bluetooth tích hợp, gắn Camera USB tại cửa (`/dev/video0`).
  + Web Dashboard & Calibration UI (FastAPI) chỉ bind vào IP Tailscale `100.122.150.16:8000` (hoặc cấu hình linh hoạt trong `config.yaml`).
- Loa cửa công suất lớn:
  + Loa thông minh OLLI Maika (15W 4Ω, nguồn 12V-2A, A2DP-only, không có AUX).
  + Tên Bluetooth: `CR7` | MAC: `E3:B3:E9:06:81:C2`.
  + Bật `NUC_AUDIO_ENABLED=true`: phát âm thanh chính qua Bluetooth A2DP sink tới `E3:B3:E9:06:81:C2`, có watchdog tự reconnect khi rớt Bluetooth, chống nuốt đầu tiếng (150ms silence pad + script tắt `suspend-on-idle` trên PipeWire/PulseAudio).
  + Nếu Bluetooth tới `CR7` tạm thời rớt (`bt=0`), NUC gửi cờ `bt:0` để M5 #1 tự động phát loa 1W ở mức tối đa làm dự phòng.
- 2x M5Stack Core2 (dùng chung thư viện `M5Unified` tương thích cả v1.0 AXP192 và v1.1 AXP2101, nguồn USB-C 24/7):
  + M5 #1 (`DOOR_CHIME`): gắn tại cửa, cắm USB-C thẳng vào NUC (`/dev/m5_door`), làm cầu nối USB-Serial (115200 NDJSON) <-> ESP-NOW sang M5 #4, hiển thị chào cỡ lớn, loa 1W lưu WAV đã master trong LittleFS (volume 255).
  + M5 #4 (`DESK_GUARD`): đặt góc sâu/bàn quản lý, giao tiếp thuần ESP-NOW với M5 #1 (không cần Wi-Fi lab), nháy sáng màn hình + rung motor khi có khách, hiển thị sĩ số/log/trạng thái BT & kết nối, điều khiển 1 chạm Mode (`NORMAL`/`MUTE`/`NIGHT`), chỉnh sĩ số (`+1`/`-1`/`Reset 0`), và màn hình vàng nhắc tắt thiết bị (Last-Person-Out Checklist) khi sĩ số giảm từ 1 -> 0.
- Truyền thông nội bộ: `SERIAL_ESPNOW` (KHÔNG cần Mosquitto MQTT). ESP-NOW cố định Wi-Fi Channel 1, có cơ chế Auto-Discovery ghép nối Unicast lưu vào NVS (`Preferences`) để không cần hardcode MAC thủ công.

=== 2. YÊU CẦU KỸ THUẬT & CHẤT LƯỢNG ===
1. Viết `nuc-server/scripts/generate_audio_assets.py` tự tổng hợp và master 2 bộ WAV từ code Python (numpy/scipy hoặc thuần wave/math):
   - Bộ cho OLLI Maika (44100Hz 16-bit mono, chèn 150ms pad đầu tránh Bluetooth cắt nốt, giai điệu Circle K / FamilyMart rõ sắc nét, exit nhẹ, night siren mạnh).
   - Bộ cho M5Stack Core2 LittleFS (22050Hz 16-bit mono, nén dải động + boost vùng 1.8-3.5kHz + limiter -0.5 dBFS để đạt âm lượng lớn nhất trên loa 1W NS4168).
2. Vision pipeline (`nuc-server/app/vision/counter.py`):
   - Dùng `ultralytics` (YOLO11n/YOLOv8n tự export sang OpenVINO cho CPU Intel) + `supervision` (`ByteTrack` + `LineZone`).
   - Tách riêng bộ đếm người (luôn cộng đúng từng người cắt vạch) và audio cooldown (mặc định 1.5s chống réo chuông chồng chéo).
   - Chỉ encode MJPEG stream khi có client mở trang Calibration trên Web UI để tiết kiệm CPU khi chạy nền 24/7.
   - Có watchdog tự mở lại Camera USB nếu bị rớt kết nối.
   - Web UI hỗ trợ kéo thả/click đặt 2 điểm vạch cửa (`x1,y1 -> x2,y2`), đảo chiều VÀO/RA, lưu ngay vào `config.yaml` không cần restart.
3. Firmware PlatformIO (`firmware-core2/`):
   - 1 codebase duy nhất với 2 environment `[env:m5_door]` và `[env:m5_guard]` chọn bằng macro `-D NODE_ROLE_DOOR` / `-D NODE_ROLE_GUARD`.
   - Giao thức NDJSON / ESP-NOW payload < 200 byte, có `seq` chống trùng gói và heartbeat phát hiện mất kết nối M5 #4 hoặc NUC.
4. Kèm sẵn `setup_maika_bt.sh`, `99-m5-door.rules`, và `lab-k-vision.service` (systemd) + hướng dẫn triển khai từng bước lên NUC `aclab-1` qua SSH Tailscale.
5. Code gọn sạch (Clean Code), không comment thừa, kiểm chứng build/test cục bộ sau mỗi chặng.

=== 3. THỨ TỰ THỰC HIỆN ===
- Chặng 1: Dựng khung dự án + `generate_audio_assets.py` (chạy tạo & kiểm chứng file WAV thật ngay trên máy) + scripts cấu hình Linux NUC (`setup_maika_bt.sh`, `udev`, `systemd`).
- Chặng 2: Hoàn thiện `nuc-server/` (Vision OpenVINO + Serial Bridge + Maika BT Audio Player + SQLite + FastAPI Web Calibration UI) và chạy unit/smoke test.
- Chặng 3: Hoàn thiện `firmware-core2/` (PlatformIO `M5Unified` cho M5 #1 và M5 #4) và kiểm tra biên dịch (hoặc dry-run cấu trúc nếu máy chưa cài PlatformIO).
```
