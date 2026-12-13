#pragma once

#include <Arduino.h>

constexpr char LAB_NET_KEY[] = "labk";
constexpr uint8_t ESPNOW_CHANNEL = 1;
constexpr uint32_t SERIAL_BRIDGE_BAUD = 921600;
constexpr size_t MAX_PACKET_LEN = 250;

constexpr uint8_t BIN_MAGIC_0 = 0xAA;
constexpr uint8_t BIN_MAGIC_1 = 0x55;
constexpr size_t MAX_JPG_BYTES = 28000;
constexpr size_t MAX_ESPNOW_CHUNK_DATA = 236;
constexpr uint8_t MAX_JPG_CHUNKS = 120;

constexpr uint8_t LCD_BRIGHT_ACTIVE = 200;
constexpr uint8_t LCD_BRIGHT_DIM = 28;
constexpr uint32_t AUTO_DIM_MS = 60000;

struct __attribute__((packed)) JpgChunkHeader {
  uint8_t magic0;
  uint8_t magic1;
  uint8_t frame_id;
  uint8_t flags;
  uint8_t chunk_idx;
  uint8_t total_chunks;
  uint16_t chunk_len;
};

struct SystemStateMsg {
  char mode[12] = "NORMAL";
  int count = 0;
  int fps = 0;
  bool bt_ok = false;
  int snooze_rem = 0;
};
