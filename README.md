# Lab-K Vision (Giai đoạn 1)

Hệ thống quản lý phòng lab kiểu chuông Circle K kết hợp **Intel NUC (`aclab-1`, Linux + Tailscale)** + **Camera USB** + **Loa Bluetooth OLLI Maika `CR7` (15W)** + **2× M5Stack Core2 (`SERIAL_ESPNOW`)**.

---

## 1. Nạp firmware & âm thanh cho 2 con M5Stack Core2 (trên Windows)

Cắm lần lượt từng con M5Stack Core2 qua USB-C rồi chạy PlatformIO trong thư mục `firmware-core2`:

```powershell
cd D:\01_Workspace\lab-k-vision\firmware-core2

# Nạp M5 #1 (đặt tại cửa, cắm USB vào NUC)
pio run -e m5_door -t uploadfs
pio run -e m5_door -t upload

# Tháo M5 #1, cắm M5 #4 (đặt góc sâu / bàn quản lý)
pio run -e m5_guard -t uploadfs
pio run -e m5_guard -t upload
```

> Cấp nguồn cho cả 2 con Core2 sau khi nạp: M5 #4 sẽ tự động tìm và ghép nối ESP-NOW Unicast với M5 #1 trong ~3 giây. Giữ đồng thời `BtnA + BtnC` khi bật nguồn để xóa ghép nối cũ nếu đổi thiết bị.

---

## 2. Triển khai lên Linux NUC (`aclab-1` — `100.122.150.16`)

### Bước 2.1: Ngắt loa Maika `CR7` khỏi Windows trước khi ghép vào NUC
Trong Windows Settings -> Bluetooth, chọn **Remove device** với `CR7` để Windows không tự giật lại kết nối Bluetooth.

### Bước 2.2: Chép `nuc-server` lên NUC qua Tailscale
```powershell
scp -r D:\01_Workspace\lab-k-vision\nuc-server <user>@100.122.150.16:~/lab-k-vision/
```

### Bước 2.3: Cài môi trường Python & ghép nối OLLI Maika trên NUC
SSH vào NUC (`ssh <user>@100.122.150.16`):

```bash
cd ~/lab-k-vision/nuc-server
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Bật pairing trên loa Maika (giữ nút Kích hoạt + nút '+' 2 giây tới khi vòng LED xanh dương xoay)
chmod +x scripts/setup_maika_bt.sh
./scripts/setup_maika_bt.sh E3:B3:E9:06:81:C2
```

### Bước 2.4: Cài udev rule cho `/dev/m5_door` & chạy dịch vụ 24/7
```bash
sudo cp deploy/99-m5-door.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo usermod -aG dialout,video "$USER"

mkdir -p ~/.config/systemd/user
cp deploy/lab-k-vision.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now lab-k-vision.service
systemctl --user status lab-k-vision.service
```

---

## 3. Cân chỉnh vạch cửa qua Tailscale

1. Mở trình duyệt trên laptop/điện thoại cùng mạng Tailscale: **`http://100.122.150.16:8088`**.
2. Bấm **Bật Preview**, kéo 2 chấm cam vạch ngang khung cửa, kiểm tra mũi tên **`IN`** hướng vào trong phòng lab (bấm **Đảo chiều IN / OUT** nếu ngược), rồi bấm **Lưu vạch cửa**.
3. Bấm **Test Circle K** để kiểm tra đồng bộ OLLI Maika `CR7` + M5 #1 + nháy/rung M5 #4.
4. Bấm **Tắt Preview** sau khi cân chỉnh xong để NUC chạy nền tiết kiệm CPU.
