#include "role_door.h"

#include <ArduinoJson.h>
#include <M5Unified.h>

#include "audio_engine.h"
#include "auto_rotate.h"
#include "espnow_link.h"
#include "protocol.h"

namespace {
enum SerialRxState : uint8_t {
  RX_IDLE = 0,
  RX_JSON,
  RX_BIN_MAGIC1,
  RX_BIN_HDR,
  RX_BIN_DATA,
  RX_BIN_CRC,
};

SystemStateMsg s_state;
char s_banner[28] = "READY";
char s_sub_banner[28] = "";
uint16_t s_banner_color = 0x2589;
uint32_t s_banner_until = 0;
uint32_t s_vibe_until = 0;
uint32_t s_last_hb_ms = 0;
uint32_t s_last_nuc_rx_ms = 0;
uint32_t s_last_activity_ms = 0;
uint32_t s_last_seq = 0;
bool s_local_spk_parallel = true;
bool s_is_dimmed = false;
bool s_prev_nuc_ok = false;
bool s_prev_guard_ok = false;
bool s_ui_dirty = true;

String s_serial_buf;
SerialRxState s_rx_state = RX_IDLE;
uint32_t s_bin_start_ms = 0;
uint8_t s_bin_hdr[4] = {0};
uint8_t s_bin_hdr_pos = 0;
uint16_t s_bin_len = 0;
uint16_t s_bin_pos = 0;
uint8_t s_bin_xor = 0;
uint8_t* s_jpg_tx_buf = nullptr;

void wakeScreen() {
  s_last_activity_ms = millis();
  if (s_is_dimmed) {
    s_is_dimmed = false;
    M5.Display.setBrightness(LCD_BRIGHT_ACTIVE);
  }
}

void pulseVibe(uint32_t ms, uint8_t strength = 180) {
  M5.Power.setVibration(strength);
  s_vibe_until = millis() + ms;
}

void sendCmdToNuc(const char* cmd, const char* val) {
  JsonDocument doc;
  doc["k"] = LAB_NET_KEY;
  doc["t"] = "cmd";
  doc["src"] = "DOOR";
  doc["cmd"] = cmd;
  doc["val"] = val;
  String out;
  serializeJson(doc, out);
  Serial.println(out);
}

void sendDoorHeartbeat() {
  JsonDocument doc;
  doc["k"] = LAB_NET_KEY;
  doc["t"] = "hb";
  doc["src"] = "DOOR";
  doc["guard_ok"] = g_espnow.isPeerAlive() ? 1 : 0;
  doc["lspk"] = s_local_spk_parallel ? 1 : 0;
  String out;
  serializeJson(doc, out);
  Serial.println(out);

  if (g_espnow.hasPeer()) {
    g_espnow.sendToPeer(out.c_str());
  }
}

void relayJpgToGuard(uint8_t frame_id, uint8_t flags, const uint8_t* jpg, uint16_t len) {
  if (!g_espnow.hasPeer() || !jpg || len == 0 || len > MAX_JPG_BYTES) return;
  uint8_t total_chunks = static_cast<uint8_t>((len + MAX_ESPNOW_CHUNK_DATA - 1) / MAX_ESPNOW_CHUNK_DATA);
  if (total_chunks == 0 || total_chunks > MAX_JPG_CHUNKS) return;

  uint8_t pkt[sizeof(JpgChunkHeader) + MAX_ESPNOW_CHUNK_DATA];
  for (uint8_t idx = 0; idx < total_chunks; ++idx) {
    size_t offset = static_cast<size_t>(idx) * MAX_ESPNOW_CHUNK_DATA;
    uint16_t clen = static_cast<uint16_t>(min<size_t>(MAX_ESPNOW_CHUNK_DATA, len - offset));

    JpgChunkHeader hdr = {};
    hdr.magic0 = BIN_MAGIC_0;
    hdr.magic1 = BIN_MAGIC_1;
    hdr.frame_id = frame_id;
    hdr.flags = flags;
    hdr.chunk_idx = idx;
    hdr.total_chunks = total_chunks;
    hdr.chunk_len = clen;

    memcpy(pkt, &hdr, sizeof(hdr));
    memcpy(pkt + sizeof(hdr), jpg + offset, clen);
    g_espnow.sendBytesToPeer(pkt, sizeof(hdr) + clen);
    delayMicroseconds(1800);
  }
}

void handleNucJson(const String& line) {
  JsonDocument doc;
  if (deserializeJson(doc, line)) return;
  const char* key = doc["k"] | "";
  if (strcmp(key, LAB_NET_KEY) != 0) return;

  s_last_nuc_rx_ms = millis();
  const char* type = doc["t"] | "";

  if (g_espnow.hasPeer()) {
    g_espnow.sendToPeer(line.c_str());
  }

  if (strcmp(type, "ev") == 0) {
    uint32_t seq = doc["seq"] | 0;
    if (seq != 0 && seq == s_last_seq) return;
    s_last_seq = seq;

    wakeScreen();
    const char* ev = doc["ev"] | "ENTER";
    const char* snd = doc["snd"] | "none";
    const char* who = doc["who"] | "GUEST";
    bool bt_ok = (doc["bt"] | 0) != 0;
    s_state.count = doc["cnt"] | s_state.count;
    s_state.bt_ok = bt_ok;
    s_sub_banner[0] = '\0';

    if (strcmp(ev, "INTRUDER") == 0) {
      snprintf(s_banner, sizeof(s_banner), "INTRUDER!");
      if (strcmp(who, "GUEST") != 0) {
        snprintf(s_sub_banner, sizeof(s_sub_banner), "%s", who);
      }
      s_banner_color = TFT_RED;
      s_banner_until = millis() + 4500;
      pulseVibe(400, 255);
      g_audio.playSound("siren", true);
    } else if (strcmp(ev, "ENTER") == 0) {
      if (strcmp(who, "GUEST") != 0 && who[0] != '\0') {
        snprintf(s_banner, sizeof(s_banner), "HI %s!", who);
        snprintf(s_sub_banner, sizeof(s_sub_banner), "WELCOME TO LAB");
      } else {
        snprintf(s_banner, sizeof(s_banner), "WELCOME!");
      }
      s_banner_color = 0x1E87;
      s_banner_until = millis() + 3200;
      pulseVibe(140, 180);
      if (strcmp(snd, "none") != 0 && (!bt_ok || s_local_spk_parallel)) {
        g_audio.playSound(snd, !bt_ok);
      }
    } else if (strcmp(ev, "EXIT") == 0) {
      snprintf(s_banner, sizeof(s_banner), "GOODBYE");
      s_banner_color = 0x1B9F;
      s_banner_until = millis() + 2000;
      if (strcmp(snd, "none") != 0 && (!bt_ok || s_local_spk_parallel)) {
        g_audio.playSound(snd, false);
      }
    } else if (strcmp(ev, "TEST") == 0) {
      snprintf(s_banner, sizeof(s_banner), "TEST CHIME");
      s_banner_color = 0xFD20;
      s_banner_until = millis() + 2200;
      pulseVibe(120, 160);
      if (strcmp(snd, "none") != 0 && (!bt_ok || s_local_spk_parallel)) {
        g_audio.playSound(snd, true);
      }
    }
    s_ui_dirty = true;
  } else if (strcmp(type, "st") == 0) {
    char next_mode[12];
    strlcpy(next_mode, doc["mode"] | s_state.mode, sizeof(next_mode));
    int next_cnt = doc["cnt"] | s_state.count;
    int next_fps = doc["fps"] | s_state.fps;
    bool next_bt = (doc["bt"] | 0) != 0;
    int next_snz = doc["snz"] | 0;

    bool changed = strcmp(next_mode, s_state.mode) != 0 || next_cnt != s_state.count ||
                   next_bt != s_state.bt_ok || (next_snz / 60) != (s_state.snooze_rem / 60);
    strlcpy(s_state.mode, next_mode, sizeof(s_state.mode));
    s_state.count = next_cnt;
    s_state.fps = next_fps;
    s_state.bt_ok = next_bt;
    s_state.snooze_rem = next_snz;
    if (changed) {
      s_ui_dirty = true;
    }
  }
}

void processSerialByte(uint8_t b) {
  switch (s_rx_state) {
    case RX_IDLE:
      if (b == '{') {
        s_serial_buf = "{";
        s_rx_state = RX_JSON;
      } else if (b == BIN_MAGIC_0) {
        s_bin_start_ms = millis();
        s_rx_state = RX_BIN_MAGIC1;
      }
      break;

    case RX_JSON:
      if (b == '\n') {
        if (s_serial_buf.length() > 1) {
          handleNucJson(s_serial_buf);
        }
        s_serial_buf = "";
        s_rx_state = RX_IDLE;
      } else if (b != '\r') {
        if (s_serial_buf.length() < MAX_PACKET_LEN) {
          s_serial_buf += static_cast<char>(b);
        } else {
          s_serial_buf = "";
          s_rx_state = RX_IDLE;
        }
      }
      break;

    case RX_BIN_MAGIC1:
      if (b == BIN_MAGIC_1) {
        s_bin_hdr_pos = 0;
        s_rx_state = RX_BIN_HDR;
      } else {
        s_rx_state = RX_IDLE;
      }
      break;

    case RX_BIN_HDR:
      s_bin_hdr[s_bin_hdr_pos++] = b;
      if (s_bin_hdr_pos == 4) {
        s_bin_len = static_cast<uint16_t>(s_bin_hdr[2]) | (static_cast<uint16_t>(s_bin_hdr[3]) << 8);
        if (s_bin_len == 0 || s_bin_len > MAX_JPG_BYTES || !s_jpg_tx_buf) {
          s_rx_state = RX_IDLE;
        } else {
          s_bin_xor = s_bin_hdr[0] ^ s_bin_hdr[1] ^ s_bin_hdr[2] ^ s_bin_hdr[3];
          s_bin_pos = 0;
          s_rx_state = RX_BIN_DATA;
        }
      }
      break;

    case RX_BIN_DATA:
      s_jpg_tx_buf[s_bin_pos++] = b;
      s_bin_xor ^= b;
      if (s_bin_pos == s_bin_len) {
        s_rx_state = RX_BIN_CRC;
      }
      break;

    case RX_BIN_CRC:
      if (b == s_bin_xor) {
        s_last_nuc_rx_ms = millis();
        relayJpgToGuard(s_bin_hdr[0], s_bin_hdr[1], s_jpg_tx_buf, s_bin_len);
      }
      s_rx_state = RX_IDLE;
      break;
  }
}

void handleEspNowPacket(const RawPacket& pkt) {
  if (pkt.isBinaryJpg()) return;
  JsonDocument doc;
  if (deserializeJson(doc, pkt.asCStr())) return;
  const char* key = doc["k"] | "";
  if (strcmp(key, LAB_NET_KEY) != 0) return;

  const char* type = doc["t"] | "";
  if (strcmp(type, "hello") == 0) {
    g_espnow.setPeer(pkt.src_mac, true);
    g_espnow.touchPeerSeen();

    JsonDocument ack;
    ack["k"] = LAB_NET_KEY;
    ack["t"] = "hello_ack";
    ack["src"] = "DOOR";
    String out;
    serializeJson(ack, out);
    g_espnow.sendToPeer(out.c_str());
    s_ui_dirty = true;
    return;
  }

  g_espnow.setPeer(pkt.src_mac, true);
  g_espnow.touchPeerSeen();

  if (strcmp(type, "cmd") == 0 || strcmp(type, "hb") == 0) {
    Serial.println(pkt.asCStr());
  }
}

void drawDoorUi() {
  auto& d = M5.Display;
  int w = d.width();
  int h = d.height();
  bool portrait = h > w;
  int cx = w / 2;
  int footer_h = portrait ? 36 : 32;
  int footer_y = h - footer_h;
  int mid_y = 30 + (footer_y - 30) / 2;

  bool banner_active = s_banner_until > millis();
  uint16_t bg = banner_active ? s_banner_color : 0x0841;

  d.startWrite();
  d.fillScreen(bg);

  d.fillRect(0, 0, w, 30, 0x10A2);
  d.setTextSize(1);
  d.setTextDatum(middle_left);
  d.setTextColor(TFT_WHITE, 0x10A2);
  d.drawString("M5 #1 DOOR", 8, 15);

  bool nuc_ok = s_last_nuc_rx_ms > 0 && (millis() - s_last_nuc_rx_ms) < 20000;
  bool guard_ok = g_espnow.isPeerAlive();
  s_prev_nuc_ok = nuc_ok;
  s_prev_guard_ok = guard_ok;

  d.setTextDatum(middle_right);
  char status_str[48];
  snprintf(status_str, sizeof(status_str), "NUC:%s BT:%s G:%s",
           nuc_ok ? "OK" : "--",
           s_state.bt_ok ? "CR7" : "FBK",
           guard_ok ? "OK" : "--");
  d.setTextColor(nuc_ok ? 0x56E9 : 0xFBE0, 0x10A2);
  d.drawString(status_str, w - 8, 15);

  d.setTextDatum(middle_center);
  if (banner_active) {
    d.setTextColor(TFT_WHITE, bg);
    size_t blen = strlen(s_banner);
    uint8_t bsize = 3;
    if (portrait) {
      if (blen > 18) bsize = 1;
      else if (blen > 11) bsize = 2;
    } else if (blen > 12) {
      bsize = 2;
    }
    int banner_y = portrait ? (s_sub_banner[0] ? mid_y - 38 : mid_y - 22)
                            : (s_sub_banner[0] ? 86 : 98);
    int sub_y = portrait ? (mid_y + 4) : 126;
    int cnt_y = portrait ? (mid_y + 48) : 164;

    d.setTextSize(bsize);
    d.drawString(s_banner, cx, banner_y);
    if (s_sub_banner[0]) {
      d.setTextSize((portrait && strlen(s_sub_banner) > 18) ? 1 : 2);
      d.drawString(s_sub_banner, cx, sub_y);
    }
    d.setTextSize(2);
    char cnt_line[24];
    snprintf(cnt_line, sizeof(cnt_line), "IN LAB: %d", s_state.count);
    d.drawString(cnt_line, cx, cnt_y);
  } else {
    int label_y = portrait ? (mid_y - 68) : 56;
    int count_y = portrait ? (mid_y - 8) : 114;
    int mode_y = portrait ? (mid_y + 62) : 174;

    d.setTextColor(0xAD55, bg);
    d.setTextSize(2);
    d.drawString("IN LAB", cx, label_y);

    d.setTextColor(TFT_WHITE, bg);
    d.setTextSize(6);
    d.drawString(String(s_state.count), cx, count_y);

    uint16_t mode_col = 0x2E87;
    if (strcmp(s_state.mode, "MUTE") == 0) mode_col = 0xFD20;
    else if (strcmp(s_state.mode, "NIGHT") == 0) mode_col = TFT_RED;

    char mode_line[36];
    if (s_state.snooze_rem > 0) {
      snprintf(mode_line, sizeof(mode_line), "%s  SNZ %dm", s_state.mode, (s_state.snooze_rem + 59) / 60);
    } else {
      snprintf(mode_line, sizeof(mode_line), "%s  SPK:%s", s_state.mode, s_local_spk_parallel ? "ON" : "FBK");
    }
    d.setTextColor(mode_col, bg);
    d.setTextSize((portrait && strlen(mode_line) > 18) ? 1 : 2);
    d.drawString(mode_line, cx, mode_y);
  }

  int col1 = w / 3;
  int col2 = (w * 2) / 3;
  int footer_cy = footer_y + footer_h / 2;
  d.fillRect(0, footer_y, w, footer_h, 0x18E3);
  d.drawFastVLine(col1, footer_y, footer_h, 0x39E7);
  d.drawFastVLine(col2, footer_y, footer_h, 0x39E7);
  d.setTextSize(1);
  d.setTextColor(TFT_WHITE, 0x18E3);
  d.setTextDatum(middle_center);
  d.drawString("TEST", col1 / 2, footer_cy);
  d.drawString("SNOOZE 15m", cx, footer_cy);
  d.drawString(s_local_spk_parallel ? "SPK:SYNC" : "SPK:FBK", (col2 + w) / 2, footer_cy);
  d.endWrite();
}
}  // namespace

void doorRoleSetup(bool clear_pair) {
  s_jpg_tx_buf = static_cast<uint8_t*>(ps_malloc(MAX_JPG_BYTES));
  if (!s_jpg_tx_buf) {
    s_jpg_tx_buf = static_cast<uint8_t*>(malloc(MAX_JPG_BYTES));
  }
  g_audio.begin(255);
  g_espnow.begin(true, clear_pair);
  s_serial_buf.reserve(256);
  s_last_activity_ms = millis();
  s_ui_dirty = true;
}

void doorRoleLoop() {
  uint32_t now = millis();

  if (s_rx_state >= RX_BIN_MAGIC1 && (now - s_bin_start_ms) > 500) {
    s_rx_state = RX_IDLE;
  }

  if (s_vibe_until > 0 && now >= s_vibe_until) {
    M5.Power.setVibration(0);
    s_vibe_until = 0;
  }

  if (g_auto_rotate.update(s_vibe_until > 0)) {
    wakeScreen();
    s_ui_dirty = true;
  }

  if (s_banner_until > 0 && now >= s_banner_until) {
    s_banner_until = 0;
    s_ui_dirty = true;
  }

  if (!s_is_dimmed && s_banner_until == 0 && (now - s_last_activity_ms) >= AUTO_DIM_MS) {
    s_is_dimmed = true;
    M5.Display.setBrightness(LCD_BRIGHT_DIM);
  }

  while (Serial.available()) {
    processSerialByte(static_cast<uint8_t>(Serial.read()));
  }

  RawPacket pkt;
  while (g_espnow.poll(pkt)) {
    handleEspNowPacket(pkt);
  }

  static uint32_t last_btn_ms = 0;
  auto touch = M5.Touch.getDetail();
  if (touch.wasPressed() || M5.BtnA.wasPressed() || M5.BtnB.wasPressed() || M5.BtnC.wasPressed()) {
    wakeScreen();
  }
  int w = M5.Display.width();
  int h = M5.Display.height();
  int col1 = w / 3;
  int col2 = (w * 2) / 3;
  int footer_hit_y = h - ((h > w) ? 44 : 40);
  bool touch_in_footer = touch.wasClicked() &&
                         touch.x >= 0 && touch.x < w &&
                         touch.y >= footer_hit_y && touch.y < h;
  auto& btn_left = g_auto_rotate.isUpsideDown() ? M5.BtnC : M5.BtnA;
  auto& btn_mid = M5.BtnB;
  auto& btn_right = g_auto_rotate.isUpsideDown() ? M5.BtnA : M5.BtnC;
  bool tap_left = btn_left.wasClicked() || (touch_in_footer && touch.x < col1);
  bool tap_mid = btn_mid.wasClicked() || (touch_in_footer && touch.x >= col1 && touch.x < col2);
  bool tap_right = btn_right.wasClicked() || (touch_in_footer && touch.x >= col2);

  if (now - last_btn_ms >= 300) {
    if (tap_left) {
      last_btn_ms = now;
      pulseVibe(60, 140);
      sendCmdToNuc("TEST_CHIME", "circle_k");
      g_audio.playSound("circle_k", true);
    } else if (tap_mid) {
      last_btn_ms = now;
      pulseVibe(60, 140);
      sendCmdToNuc("SNOOZE", s_state.snooze_rem > 0 ? "0" : "900");
    } else if (tap_right) {
      last_btn_ms = now;
      pulseVibe(60, 140);
      s_local_spk_parallel = !s_local_spk_parallel;
      s_ui_dirty = true;
    }
  }

  if (now - s_last_hb_ms >= 5000) {
    s_last_hb_ms = now;
    sendDoorHeartbeat();
    bool nuc_ok = s_last_nuc_rx_ms > 0 && (now - s_last_nuc_rx_ms) < 20000;
    bool guard_ok = g_espnow.isPeerAlive();
    if (nuc_ok != s_prev_nuc_ok || guard_ok != s_prev_guard_ok) {
      s_ui_dirty = true;
    }
  }

  if (s_ui_dirty) {
    s_ui_dirty = false;
    drawDoorUi();
  }
}
