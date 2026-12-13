#include "role_guard.h"

#include <ArduinoJson.h>
#include <M5Unified.h>

#include "audio_engine.h"
#include "auto_rotate.h"
#include "espnow_link.h"
#include "protocol.h"

namespace {
constexpr int MAX_LOGS = 4;
constexpr uint32_t SNAPSHOT_VIEW_MS = 6500;
constexpr uint32_t LIVE_CAM_MAX_MS = 32000;

SystemStateMsg s_state;
char s_logs[MAX_LOGS][36] = {"", "", "", ""};
char s_last_who[18] = "GUEST";
uint32_t s_last_seq = 0;

bool s_checklist_active = false;
bool s_live_cam_active = false;
uint32_t s_live_cam_until = 0;
bool s_snap_view_active = false;
uint32_t s_snap_view_until = 0;
bool s_cam_chrome_drawn = false;

int s_flash_ticks = 0;
uint16_t s_flash_color = TFT_GREEN;
uint32_t s_next_flash_ms = 0;
bool s_flash_on = false;

uint32_t s_vibe_until = 0;
int s_vibe_pulses_left = 0;
uint32_t s_next_vibe_ms = 0;

uint32_t s_last_hello_ms = 0;
uint32_t s_last_hb_ms = 0;
uint32_t s_last_activity_ms = 0;
bool s_is_dimmed = false;
bool s_prev_link_ok = false;
bool s_btnb_hold_handled = false;
bool s_ui_dirty = true;

// Static PSRAM JPEG reassembly buffer (allocated once on boot -> zero heap churn)
uint8_t* s_jpg_buf = nullptr;
size_t s_last_jpg_len = 0;
uint8_t s_rx_frame_id = 0;
uint8_t s_rx_flags = 0;
uint8_t s_rx_total_chunks = 0;
uint8_t s_rx_got_chunks = 0;
uint16_t s_rx_chunk_lens[MAX_JPG_CHUNKS] = {0};
bool s_rx_chunk_got[MAX_JPG_CHUNKS] = {false};

void wakeScreen() {
  s_last_activity_ms = millis();
  if (s_is_dimmed) {
    s_is_dimmed = false;
    M5.Display.setBrightness(LCD_BRIGHT_ACTIVE);
  }
}

void pushLog(const char* entry) {
  for (int i = MAX_LOGS - 1; i > 0; --i) {
    strlcpy(s_logs[i], s_logs[i - 1], sizeof(s_logs[i]));
  }
  strlcpy(s_logs[0], entry, sizeof(s_logs[0]));
}

void triggerAlertPattern(uint16_t color, int flashes, int vibes) {
  s_flash_color = color;
  s_flash_ticks = flashes * 2;
  s_flash_on = true;
  s_next_flash_ms = millis() + 240;

  s_vibe_pulses_left = vibes;
  s_next_vibe_ms = millis();
  s_ui_dirty = true;
}

void sendCmdToDoor(const char* cmd, const char* val) {
  JsonDocument doc;
  doc["k"] = LAB_NET_KEY;
  doc["t"] = "cmd";
  doc["src"] = "GUARD";
  doc["cmd"] = cmd;
  doc["val"] = val;
  String out;
  serializeJson(doc, out);
  g_espnow.sendToPeer(out.c_str());
}

void sendGuardHeartbeat() {
  if (!g_espnow.hasPeer()) return;
  JsonDocument doc;
  doc["k"] = LAB_NET_KEY;
  doc["t"] = "hb";
  doc["src"] = "GUARD";
  doc["up"] = millis() / 1000;
  String out;
  serializeJson(doc, out);
  g_espnow.sendToPeer(out.c_str());
}

void stopCameraView(bool notify_nuc) {
  if (s_live_cam_active && notify_nuc) {
    sendCmdToDoor("CAM_LIVE", "0");
  }
  s_live_cam_active = false;
  s_live_cam_until = 0;
  s_snap_view_active = false;
  s_snap_view_until = 0;
  s_cam_chrome_drawn = false;
  s_last_jpg_len = 0;
  s_ui_dirty = true;
}

void startLiveCam() {
  wakeScreen();
  s_checklist_active = false;
  s_flash_ticks = 0;
  s_snap_view_active = false;
  s_live_cam_active = true;
  s_live_cam_until = millis() + LIVE_CAM_MAX_MS;
  s_cam_chrome_drawn = false;
  sendCmdToDoor("CAM_LIVE", "1");
  s_ui_dirty = true;
}

void cycleMode() {
  const char* next = "NORMAL";
  if (strcmp(s_state.mode, "NORMAL") == 0) next = "MUTE";
  else if (strcmp(s_state.mode, "MUTE") == 0) next = "NIGHT";
  else next = "NORMAL";

  strlcpy(s_state.mode, next, sizeof(s_state.mode));
  if (strcmp(next, "NIGHT") == 0) {
    s_checklist_active = true;
  }
  sendCmdToDoor("SET_MODE", next);
  s_ui_dirty = true;
}

void drawCameraChrome(bool is_snapshot) {
  auto& d = M5.Display;
  int w = d.width();
  int h = d.height();
  bool portrait = h > w;
  int footer_h = portrait ? 36 : 32;
  int footer_y = h - footer_h;

  d.startWrite();
  d.fillScreen(TFT_BLACK);
  d.fillRect(0, 0, w, 28, is_snapshot ? 0x1B9F : 0x10A2);
  d.setTextSize(1);
  d.setTextDatum(middle_left);
  d.setTextColor(TFT_WHITE, is_snapshot ? 0x1B9F : 0x10A2);
  char title[42];
  if (is_snapshot) {
    snprintf(title, sizeof(title), "DOOR SNAP: %s", s_last_who);
  } else if (portrait) {
    snprintf(title, sizeof(title), "LIVE CAM  IN LAB:%d", s_state.count);
  } else {
    snprintf(title, sizeof(title), "LIVE DOOR CAM  IN LAB:%d", s_state.count);
  }
  d.drawString(title, 8, 14);

  d.fillRect(0, footer_y, w, footer_h, 0x18E3);
  d.setTextDatum(middle_center);
  d.setTextColor(TFT_WHITE, 0x18E3);
  const char* hint = is_snapshot
                         ? (portrait ? "TAP SCREEN TO CLOSE" : "TAP SCREEN OR BtnC TO CLOSE")
                         : (portrait ? "TAP SCREEN TO STOP LIVE" : "TAP SCREEN OR BtnC TO STOP LIVE");
  d.drawString(hint, w / 2, footer_y + footer_h / 2);
  d.endWrite();
  s_cam_chrome_drawn = true;
}

void drawJpgCentered(size_t total_len) {
  auto& d = M5.Display;
  int w = d.width();
  int h = d.height();
  int footer_h = (h > w) ? 36 : 32;
  int avail_h = h - 28 - footer_h;
  int img_x = (w - 240) / 2;
  int img_y = 28 + (avail_h - 180) / 2;
  if (img_x < 0) img_x = 0;
  if (img_y < 28) img_y = 28;

  d.startWrite();
  // 160x120 scaled 1.5x -> 240x180 centered cleanly between header and footer
  d.drawJpg(s_jpg_buf, total_len, img_x, img_y, 240, 180, 0, 0, 1.5f, 1.5f);
  d.endWrite();
}

void renderReceivedJpg(size_t total_len, bool is_snapshot) {
  wakeScreen();
  s_checklist_active = false;
  s_flash_ticks = 0;
  s_last_jpg_len = total_len;

  if (is_snapshot) {
    s_snap_view_active = true;
    s_snap_view_until = millis() + SNAPSHOT_VIEW_MS;
    s_cam_chrome_drawn = false;
  } else {
    if (!s_live_cam_active) {
      s_live_cam_active = true;
      s_live_cam_until = millis() + LIVE_CAM_MAX_MS;
      s_cam_chrome_drawn = false;
    }
  }

  if (!s_cam_chrome_drawn) {
    drawCameraChrome(is_snapshot);
  }

  drawJpgCentered(total_len);
}

void handleBinaryJpgChunk(const RawPacket& pkt) {
  if (!s_jpg_buf) return;
  JpgChunkHeader hdr;
  memcpy(&hdr, pkt.data, sizeof(hdr));
  if (hdr.total_chunks == 0 || hdr.total_chunks > MAX_JPG_CHUNKS) return;
  if (hdr.chunk_idx >= hdr.total_chunks) return;
  if (hdr.chunk_len == 0 || sizeof(hdr) + hdr.chunk_len > pkt.len) return;

  size_t offset = static_cast<size_t>(hdr.chunk_idx) * MAX_ESPNOW_CHUNK_DATA;
  if (offset + hdr.chunk_len > MAX_JPG_BYTES) return;

  if (hdr.frame_id != s_rx_frame_id || hdr.total_chunks != s_rx_total_chunks) {
    s_rx_frame_id = hdr.frame_id;
    s_rx_flags = hdr.flags;
    s_rx_total_chunks = hdr.total_chunks;
    s_rx_got_chunks = 0;
    s_last_jpg_len = 0;
    memset(s_rx_chunk_got, 0, sizeof(s_rx_chunk_got));
    memset(s_rx_chunk_lens, 0, sizeof(s_rx_chunk_lens));
  }

  if (!s_rx_chunk_got[hdr.chunk_idx]) {
    memcpy(s_jpg_buf + offset, pkt.data + sizeof(hdr), hdr.chunk_len);
    s_rx_chunk_got[hdr.chunk_idx] = true;
    s_rx_chunk_lens[hdr.chunk_idx] = hdr.chunk_len;
    s_rx_got_chunks++;
  }

  if (s_rx_got_chunks == s_rx_total_chunks) {
    size_t total_len = 0;
    for (uint8_t i = 0; i < s_rx_total_chunks; ++i) {
      total_len += s_rx_chunk_lens[i];
    }
    bool is_snap = (s_rx_flags & 1) != 0;
    s_rx_got_chunks = 0;
    s_rx_total_chunks = 0;
    if (total_len > 100 && total_len <= MAX_JPG_BYTES) {
      renderReceivedJpg(total_len, is_snap);
    }
  }
}

void handleEspNowPacket(const RawPacket& pkt) {
  g_espnow.setPeer(pkt.src_mac, true);
  g_espnow.touchPeerSeen();

  if (pkt.isBinaryJpg()) {
    handleBinaryJpgChunk(pkt);
    return;
  }

  JsonDocument doc;
  if (deserializeJson(doc, pkt.asCStr())) return;
  const char* key = doc["k"] | "";
  if (strcmp(key, LAB_NET_KEY) != 0) return;

  const char* type = doc["t"] | "";
  if (strcmp(type, "hello_ack") == 0) {
    pushLog("PAIRED WITH M5 #1");
    s_ui_dirty = true;
    return;
  }

  if (strcmp(type, "ev") == 0) {
    uint32_t seq = doc["seq"] | 0;
    if (seq != 0 && seq == s_last_seq) return;
    s_last_seq = seq;

    wakeScreen();
    int prev_cnt = s_state.count;
    const char* ev = doc["ev"] | "ENTER";
    const char* snd = doc["snd"] | "none";
    const char* who = doc["who"] | "GUEST";
    strlcpy(s_last_who, who, sizeof(s_last_who));
    s_state.count = doc["cnt"] | s_state.count;
    s_state.bt_ok = (doc["bt"] | 0) != 0;

    char line[36];
    if (strcmp(who, "GUEST") != 0 && strcmp(who, "TEST") != 0 && who[0] != '\0') {
      snprintf(line, sizeof(line), "%s %s (%d)", ev, who, s_state.count);
    } else {
      snprintf(line, sizeof(line), "%s -> cnt=%d", ev, s_state.count);
    }
    pushLog(line);

    if (strcmp(ev, "INTRUDER") == 0) {
      s_checklist_active = false;
      triggerAlertPattern(TFT_RED, 5, 4);
      g_audio.playSound("siren", true);
    } else if (strcmp(ev, "ENTER") == 0) {
      s_checklist_active = false;
      triggerAlertPattern(0x1E87, 2, 2);
      if (strcmp(snd, "none") != 0) {
        g_audio.playSoftBeep();
      }
    } else if (strcmp(ev, "EXIT") == 0) {
      if (prev_cnt > 0 && s_state.count == 0) {
        s_checklist_active = true;
        triggerAlertPattern(0xFD20, 2, 2);
        g_audio.playSoftBeep();
      }
    } else if (strcmp(ev, "TEST") == 0) {
      triggerAlertPattern(0x1B9F, 2, 1);
      g_audio.playSoftBeep();
    }
    s_ui_dirty = true;
  } else if (strcmp(type, "st") == 0) {
    int prev_cnt = s_state.count;
    char next_mode[12];
    strlcpy(next_mode, doc["mode"] | s_state.mode, sizeof(next_mode));
    int next_cnt = doc["cnt"] | s_state.count;
    int next_fps = doc["fps"] | s_state.fps;
    bool next_bt = (doc["bt"] | 0) != 0;
    int next_snz = doc["snz"] | 0;

    bool changed = strcmp(next_mode, s_state.mode) != 0 || next_cnt != s_state.count ||
                   next_bt != s_state.bt_ok || abs(next_fps - s_state.fps) >= 2;
    strlcpy(s_state.mode, next_mode, sizeof(s_state.mode));
    s_state.count = next_cnt;
    s_state.fps = next_fps;
    s_state.bt_ok = next_bt;
    s_state.snooze_rem = next_snz;

    if (prev_cnt > 0 && s_state.count == 0) {
      s_checklist_active = true;
      changed = true;
    }
    if (changed && !s_live_cam_active && !s_snap_view_active) {
      s_ui_dirty = true;
    }
  }
}

void drawChecklistScreen() {
  auto& d = M5.Display;
  int w = d.width();
  int h = d.height();
  bool portrait = h > w;

  d.startWrite();
  d.fillScreen(0xC440);
  d.setTextColor(TFT_BLACK, 0xC440);
  d.setTextDatum(top_center);
  d.setTextSize(2);
  d.drawString("LAST PERSON OUT?", w / 2, portrait ? 20 : 14);

  d.setTextDatum(top_left);
  if (portrait) {
    d.setFont(&fonts::Font2);
    d.setTextSize(1);
    d.drawString("[ ] Tat mo han & DC", 16, 74);
    d.drawString("[ ] Tat may in 3D", 16, 114);
    d.drawString("[ ] Tat dieu hoa", 16, 154);
    d.drawString("[ ] Tat den & khoa cua", 16, 194);
    d.setFont(&fonts::Font0);

    d.fillRect(0, 276, w, 44, 0x10A2);
    d.setTextColor(TFT_WHITE, 0x10A2);
    d.setTextDatum(middle_center);
    d.setTextSize(2);
    d.drawString("TAP HERE (ACK)", w / 2, 298);
  } else {
    d.drawString("[ ] Tat mo han & DC", 26, 54);
    d.drawString("[ ] Tat may in 3D", 26, 84);
    d.drawString("[ ] Tat dieu hoa", 26, 114);
    d.drawString("[ ] Tat den & khoa cua", 26, 144);

    d.fillRect(0, 204, w, 36, 0x10A2);
    d.setTextColor(TFT_WHITE, 0x10A2);
    d.setTextDatum(middle_center);
    d.setTextSize(2);
    d.drawString("Press BtnC (ACK) to close", w / 2, 222);
  }
  d.endWrite();
}

void drawGuardUi() {
  auto& d = M5.Display;
  int w = d.width();
  int h = d.height();
  bool portrait = h > w;

  if (s_live_cam_active || s_snap_view_active) {
    if (!s_cam_chrome_drawn) {
      drawCameraChrome(s_snap_view_active);
    }
    return;
  }

  if (s_flash_ticks > 0 && s_flash_on) {
    int cx = w / 2;
    int cy = h / 2;
    d.startWrite();
    d.fillScreen(s_flash_color);
    d.setTextDatum(middle_center);
    d.setTextColor(TFT_WHITE, s_flash_color);
    char banner[28];
    if (s_flash_color == TFT_RED) {
      snprintf(banner, sizeof(banner), "INTRUDER!");
    } else if (strcmp(s_last_who, "GUEST") != 0 && s_last_who[0] != '\0') {
      snprintf(banner, sizeof(banner), "%s", s_last_who);
    } else {
      snprintf(banner, sizeof(banner), "DOOR ALERT!");
    }
    d.setTextSize((portrait && strlen(banner) > 11) ? 2 : 3);
    d.drawString(banner, cx, cy - 24);
    d.setTextSize(2);
    char buf[24];
    snprintf(buf, sizeof(buf), "IN LAB: %d", s_state.count);
    d.drawString(buf, cx, cy + 28);
    d.endWrite();
    return;
  }

  if (s_checklist_active) {
    drawChecklistScreen();
    return;
  }

  d.startWrite();
  d.fillScreen(0x0841);

  d.fillRect(0, 0, w, 28, 0x10A2);
  d.setTextSize(1);
  d.setTextDatum(middle_left);
  d.setTextColor(TFT_WHITE, 0x10A2);
  d.drawString("M5 #4 GUARD", portrait ? 6 : 8, 14);

  bool link_ok = g_espnow.isPeerAlive();
  s_prev_link_ok = link_ok;
  char hdr[48];
  if (portrait) {
    snprintf(hdr, sizeof(hdr), "L:%s BT:%s F:%d",
             link_ok ? "OK" : (g_espnow.hasPeer() ? "LOST" : "PAIR"),
             s_state.bt_ok ? "CR7" : "OFF",
             s_state.fps);
  } else {
    snprintf(hdr, sizeof(hdr), "LINK:%s BT:%s FPS:%d",
             link_ok ? "OK" : (g_espnow.hasPeer() ? "LOST" : "PAIR"),
             s_state.bt_ok ? "CR7" : "OFF",
             s_state.fps);
  }
  d.setTextDatum(middle_right);
  d.setTextColor(link_ok ? 0x56E9 : 0xFBE0, 0x10A2);
  d.drawString(hdr, w - (portrait ? 6 : 8), 14);

  uint16_t mode_col = 0x1E87;
  if (strcmp(s_state.mode, "MUTE") == 0) mode_col = 0xC440;
  else if (strcmp(s_state.mode, "NIGHT") == 0) mode_col = 0xC800;

  if (portrait) {
    d.drawRoundRect(8, 36, 108, 88, 8, 0x39E7);
    d.setTextDatum(top_center);
    d.setTextSize(1);
    d.setTextColor(0xAD55, 0x0841);
    d.drawString("IN LAB", 62, 44);
    d.setTextSize(5);
    d.setTextColor(TFT_WHITE, 0x0841);
    d.drawString(String(s_state.count), 62, 64);

    d.fillRoundRect(124, 36, 108, 88, 8, mode_col);
    d.setTextDatum(middle_center);
    d.setTextSize(1);
    d.setTextColor(0xDEFB, mode_col);
    d.drawString("MODE", 178, 54);
    d.setTextSize(2);
    d.setTextColor(TFT_WHITE, mode_col);
    d.drawString(s_state.mode, 178, 88);

    d.fillRoundRect(8, 132, 108, 38, 6, 0x2124);
    d.fillRoundRect(124, 132, 108, 38, 6, 0x1B9F);
    d.setTextSize(1);
    d.setTextColor(TFT_WHITE, 0x2124);
    d.drawString("RESET 0", 62, 151);
    d.setTextColor(TFT_WHITE, 0x1B9F);
    d.drawString("LIVE CAM", 178, 151);

    d.drawFastHLine(8, 178, w - 16, 0x2945);
    d.setTextDatum(top_left);
    d.setTextSize(1);
    for (int i = 0; i < MAX_LOGS; ++i) {
      d.setTextColor(i == 0 ? TFT_WHITE : 0x8410, 0x0841);
      d.drawString(s_logs[i][0] ? s_logs[i] : "-", 10, 188 + i * 22);
    }

    int col1 = w / 3;
    int col2 = (w * 2) / 3;
    d.fillRect(0, 284, w, 36, 0x18E3);
    d.drawFastVLine(col1, 284, 36, 0x39E7);
    d.drawFastVLine(col2, 284, 36, 0x39E7);
    d.setTextDatum(middle_center);
    d.setTextColor(TFT_WHITE, 0x18E3);
    d.drawString("MODE", col1 / 2, 302);
    d.drawString("+1/HOLD -1", w / 2, 302);
    d.drawString("CAM / ACK", (col2 + w) / 2, 302);
  } else {
    d.drawRoundRect(8, 36, 134, 88, 8, 0x39E7);
    d.setTextDatum(top_center);
    d.setTextSize(1);
    d.setTextColor(0xAD55, 0x0841);
    d.drawString("IN LAB", 75, 44);
    d.setTextSize(5);
    d.setTextColor(TFT_WHITE, 0x0841);
    d.drawString(String(s_state.count), 75, 64);

    d.fillRoundRect(152, 36, 160, 44, 8, mode_col);
    d.setTextDatum(middle_center);
    d.setTextSize(2);
    d.setTextColor(TFT_WHITE, mode_col);
    d.drawString(s_state.mode, 232, 58);

    d.fillRoundRect(152, 88, 76, 36, 6, 0x2124);
    d.fillRoundRect(236, 88, 76, 36, 6, 0x1B9F);
    d.setTextSize(1);
    d.setTextColor(TFT_WHITE, 0x2124);
    d.drawString("RESET 0", 190, 106);
    d.setTextColor(TFT_WHITE, 0x1B9F);
    d.drawString("LIVE CAM", 274, 106);

    d.drawFastHLine(8, 132, 304, 0x2945);
    d.setTextDatum(top_left);
    d.setTextSize(1);
    for (int i = 0; i < MAX_LOGS; ++i) {
      d.setTextColor(i == 0 ? TFT_WHITE : 0x8410, 0x0841);
      d.drawString(s_logs[i][0] ? s_logs[i] : "-", 12, 138 + i * 16);
    }

    d.fillRect(0, 208, 320, 32, 0x18E3);
    d.drawFastVLine(106, 208, 32, 0x39E7);
    d.drawFastVLine(213, 208, 32, 0x39E7);
    d.setTextDatum(middle_center);
    d.setTextColor(TFT_WHITE, 0x18E3);
    d.drawString("MODE", 53, 224);
    d.drawString("+1 / HOLD -1", 160, 224);
    d.drawString("CAM / ACK", 267, 224);
  }
  d.endWrite();
}

void handleTouchButtons() {
  auto t = M5.Touch.getDetail();
  if (t.wasPressed()) {
    wakeScreen();
  }
  if (!t.wasClicked()) return;

  int w = M5.Display.width();
  int h = M5.Display.height();
  if (t.x < 0 || t.x >= w || t.y < 0 || t.y >= h) return;

  if (s_live_cam_active || s_snap_view_active) {
    stopCameraView(true);
    return;
  }

  if (s_flash_ticks > 0) {
    s_flash_ticks = 0;
    s_vibe_pulses_left = 0;
    M5.Power.setVibration(0);
    g_audio.stop();
    s_ui_dirty = true;
    return;
  }

  bool portrait = h > w;
  if (s_checklist_active) {
    int ack_y = portrait ? 270 : 196;
    if (t.y >= ack_y) {
      s_checklist_active = false;
      s_ui_dirty = true;
    }
    return;
  }

  if (portrait) {
    if (t.y >= 36 && t.y <= 124 && t.x >= 124 && t.x <= 232) {
      cycleMode();
    } else if (t.y >= 132 && t.y <= 170) {
      if (t.x >= 8 && t.x <= 116) {
        sendCmdToDoor("ADJ_CNT", "0");
        pushLog("LOCAL RESET 0");
        s_ui_dirty = true;
      } else if (t.x >= 124 && t.x <= 232) {
        startLiveCam();
      }
    } else if (t.y >= 280) {
      int col1 = w / 3;
      int col2 = (w * 2) / 3;
      if (t.x < col1) {
        cycleMode();
      } else if (t.x < col2) {
        sendCmdToDoor("ADJ_CNT", "+1");
        pushLog("LOCAL +1");
        s_ui_dirty = true;
      } else {
        startLiveCam();
      }
    }
  } else {
    if (t.y >= 36 && t.y <= 80 && t.x >= 152 && t.x <= 312) {
      cycleMode();
    } else if (t.y >= 88 && t.y <= 124) {
      if (t.x >= 152 && t.x <= 228) {
        sendCmdToDoor("ADJ_CNT", "0");
        pushLog("LOCAL RESET 0");
        s_ui_dirty = true;
      } else if (t.x >= 236 && t.x <= 312) {
        startLiveCam();
      }
    } else if (t.y >= 200) {
      if (t.x < 107) {
        cycleMode();
      } else if (t.x <= 213) {
        sendCmdToDoor("ADJ_CNT", "+1");
        pushLog("LOCAL +1");
        s_ui_dirty = true;
      } else {
        startLiveCam();
      }
    }
  }
}
}  // namespace

void guardRoleSetup(bool clear_pair) {
  s_jpg_buf = static_cast<uint8_t*>(ps_malloc(MAX_JPG_BYTES));
  if (!s_jpg_buf) {
    s_jpg_buf = static_cast<uint8_t*>(malloc(MAX_JPG_BYTES));
  }
  g_audio.begin(180);
  g_espnow.begin(false, clear_pair);
  s_last_activity_ms = millis();
  pushLog(g_espnow.hasPeer() ? "LOADED PEER" : "PAIRING...");
  s_ui_dirty = true;
}

void guardRoleLoop() {
  uint32_t now = millis();

  if (s_vibe_until > 0 && now >= s_vibe_until) {
    M5.Power.setVibration(0);
    s_vibe_until = 0;
  }
  if (s_vibe_pulses_left > 0 && s_vibe_until == 0 && now >= s_next_vibe_ms) {
    M5.Power.setVibration(240);
    s_vibe_until = now + 180;
    s_next_vibe_ms = now + 320;
    s_vibe_pulses_left--;
  }

  bool vibe_busy = s_vibe_until > 0 || s_vibe_pulses_left > 0;
  if (g_auto_rotate.update(vibe_busy)) {
    wakeScreen();
    if (s_live_cam_active || s_snap_view_active) {
      s_cam_chrome_drawn = false;
      drawCameraChrome(s_snap_view_active);
      if (s_last_jpg_len > 100 && s_jpg_buf) {
        drawJpgCentered(s_last_jpg_len);
      }
    } else {
      s_ui_dirty = true;
    }
  }

  if (s_snap_view_active && now >= s_snap_view_until) {
    stopCameraView(false);
  }
  if (s_live_cam_active && now >= s_live_cam_until) {
    stopCameraView(true);
  }

  if (s_flash_ticks > 0 && now >= s_next_flash_ms) {
    s_flash_ticks--;
    s_flash_on = !s_flash_on;
    s_next_flash_ms = now + 220;
    s_ui_dirty = true;
  }

  if (!s_is_dimmed && !s_live_cam_active && !s_snap_view_active && s_flash_ticks == 0 &&
      (now - s_last_activity_ms) >= AUTO_DIM_MS) {
    s_is_dimmed = true;
    M5.Display.setBrightness(LCD_BRIGHT_DIM);
  }

  if ((!g_espnow.hasPeer() || !g_espnow.isPeerAlive(30000)) && (now - s_last_hello_ms >= 2500)) {
    s_last_hello_ms = now;
    JsonDocument hello;
    hello["k"] = LAB_NET_KEY;
    hello["t"] = "hello";
    hello["src"] = "GUARD";
    String out;
    serializeJson(hello, out);
    g_espnow.broadcast(out.c_str());
  }

  RawPacket pkt;
  while (g_espnow.poll(pkt)) {
    handleEspNowPacket(pkt);
  }

  handleTouchButtons();

  if (M5.BtnA.wasPressed() || M5.BtnB.wasPressed() || M5.BtnC.wasPressed()) {
    wakeScreen();
  }

  auto& btn_left = g_auto_rotate.isUpsideDown() ? M5.BtnC : M5.BtnA;
  auto& btn_mid = M5.BtnB;
  auto& btn_right = g_auto_rotate.isUpsideDown() ? M5.BtnA : M5.BtnC;

  if (btn_left.wasClicked()) {
    if (s_live_cam_active || s_snap_view_active) {
      stopCameraView(true);
    }
    s_checklist_active = false;
    cycleMode();
  }

  if (btn_mid.pressedFor(750) && !s_btnb_hold_handled) {
    s_btnb_hold_handled = true;
    sendCmdToDoor("ADJ_CNT", "-1");
    pushLog("LOCAL -1");
    s_ui_dirty = true;
  }
  if (btn_mid.wasReleased()) {
    if (!s_btnb_hold_handled) {
      sendCmdToDoor("ADJ_CNT", "+1");
      pushLog("LOCAL +1");
      s_ui_dirty = true;
    }
    s_btnb_hold_handled = false;
  }

  if (btn_right.wasClicked()) {
    s_flash_ticks = 0;
    s_vibe_pulses_left = 0;
    M5.Power.setVibration(0);
    g_audio.stop();
    if (s_live_cam_active || s_snap_view_active) {
      stopCameraView(true);
    } else if (s_checklist_active) {
      s_checklist_active = false;
      s_ui_dirty = true;
    } else {
      startLiveCam();
    }
  }

  if (now - s_last_hb_ms >= 8000) {
    s_last_hb_ms = now;
    sendGuardHeartbeat();
    if (g_espnow.isPeerAlive() != s_prev_link_ok && !s_live_cam_active && !s_snap_view_active) {
      s_ui_dirty = true;
    }
  }

  if (s_ui_dirty) {
    s_ui_dirty = false;
    drawGuardUi();
  }
}
