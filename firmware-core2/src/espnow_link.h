#pragma once

#include <Arduino.h>
#include "protocol.h"

struct RawPacket {
  uint8_t src_mac[6];
  uint16_t len;
  uint8_t data[MAX_PACKET_LEN + 1];

  bool isBinaryJpg() const {
    return len >= sizeof(JpgChunkHeader) && data[0] == BIN_MAGIC_0 && data[1] == BIN_MAGIC_1;
  }
  const char* asCStr() const {
    return reinterpret_cast<const char*>(data);
  }
};

class EspNowLink {
 public:
  bool begin(bool is_bridge, bool clear_saved_peer = false);
  bool sendToPeer(const char* json_str);
  bool sendBytesToPeer(const uint8_t* data, size_t len);
  bool broadcast(const char* json_str);
  bool poll(RawPacket& out_pkt);

  bool hasPeer() const { return _has_peer; }
  bool isPeerAlive(uint32_t timeout_ms = 20000) const;
  int lastRssi() const { return _last_rssi; }
  String ownMacString() const;
  String peerMacString() const;

  void setPeer(const uint8_t mac[6], bool persist = true);
  void touchPeerSeen(int rssi = 0);
  void clearPeer();

 private:
  bool _addPeerToDriver(const uint8_t mac[6]);
  bool _has_peer = false;
  uint8_t _peer_mac[6] = {0};
  uint32_t _last_rx_ms = 0;
  int _last_rssi = 0;
  bool _is_bridge = false;
};

extern EspNowLink g_espnow;
