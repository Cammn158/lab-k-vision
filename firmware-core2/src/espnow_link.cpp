#include "espnow_link.h"

#include <Preferences.h>
#include <WiFi.h>
#include <esp_idf_version.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>

EspNowLink g_espnow;

namespace {
constexpr uint8_t BROADCAST_MAC[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
QueueHandle_t s_rx_queue = nullptr;
Preferences s_prefs;

void enqueueIncoming(const uint8_t* mac, const uint8_t* data, int len) {
  if (!s_rx_queue || !mac || !data || len <= 0) return;
  RawPacket pkt = {};
  memcpy(pkt.src_mac, mac, 6);
  size_t copy_len = static_cast<size_t>(len);
  if (copy_len > MAX_PACKET_LEN) copy_len = MAX_PACKET_LEN;
  memcpy(pkt.data, data, copy_len);
  pkt.data[copy_len] = 0;
  pkt.len = static_cast<uint16_t>(copy_len);
  xQueueSend(s_rx_queue, &pkt, 0);
}

#if ESP_IDF_VERSION_MAJOR >= 5
void onEspNowRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  if (!info) return;
  enqueueIncoming(info->src_addr, data, len);
}
#else
void onEspNowRecv(const uint8_t* mac, const uint8_t* data, int len) {
  enqueueIncoming(mac, data, len);
}
#endif

String macToStr(const uint8_t mac[6]) {
  char buf[18];
  snprintf(buf, sizeof(buf), "%02X:%02X:%02X:%02X:%02X:%02X",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  return String(buf);
}
}  // namespace

bool EspNowLink::begin(bool is_bridge, bool clear_saved_peer) {
  _is_bridge = is_bridge;
  if (!s_rx_queue) {
    s_rx_queue = xQueueCreate(48, sizeof(RawPacket));
  }

  WiFi.mode(WIFI_STA);
  WiFi.disconnect(false, true);
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_set_promiscuous(true);
  esp_wifi_set_channel(ESPNOW_CHANNEL, WIFI_SECOND_CHAN_NONE);
  esp_wifi_set_promiscuous(false);
  WiFi.setTxPower(WIFI_POWER_19_5dBm);

  if (esp_now_init() != ESP_OK) {
    return false;
  }
  esp_now_register_recv_cb(onEspNowRecv);
  _addPeerToDriver(BROADCAST_MAC);

  s_prefs.begin("labk_espnow", false);
  if (clear_saved_peer) {
    s_prefs.remove("peer_mac");
  } else if (s_prefs.getBytesLength("peer_mac") == 6) {
    uint8_t saved[6];
    if (s_prefs.getBytes("peer_mac", saved, 6) == 6) {
      setPeer(saved, false);
    }
  }
  return true;
}

bool EspNowLink::_addPeerToDriver(const uint8_t mac[6]) {
  if (esp_now_is_peer_exist(mac)) {
    return true;
  }
  esp_now_peer_info_t info = {};
  memcpy(info.peer_addr, mac, 6);
  info.channel = ESPNOW_CHANNEL;
  info.encrypt = false;
  return esp_now_add_peer(&info) == ESP_OK;
}

void EspNowLink::setPeer(const uint8_t mac[6], bool persist) {
  if (memcmp(mac, BROADCAST_MAC, 6) == 0) return;
  if (_has_peer && memcmp(_peer_mac, mac, 6) == 0) {
    return;
  }
  if (_has_peer && esp_now_is_peer_exist(_peer_mac)) {
    esp_now_del_peer(_peer_mac);
  }
  memcpy(_peer_mac, mac, 6);
  _has_peer = _addPeerToDriver(_peer_mac);
  if (_has_peer && persist) {
    s_prefs.putBytes("peer_mac", _peer_mac, 6);
  }
}

void EspNowLink::clearPeer() {
  if (_has_peer && esp_now_is_peer_exist(_peer_mac)) {
    esp_now_del_peer(_peer_mac);
  }
  _has_peer = false;
  memset(_peer_mac, 0, sizeof(_peer_mac));
  s_prefs.remove("peer_mac");
}

void EspNowLink::touchPeerSeen(int rssi) {
  _last_rx_ms = millis();
  if (rssi != 0) _last_rssi = rssi;
}

bool EspNowLink::isPeerAlive(uint32_t timeout_ms) const {
  return _has_peer && _last_rx_ms > 0 && (millis() - _last_rx_ms) < timeout_ms;
}

bool EspNowLink::sendBytesToPeer(const uint8_t* data, size_t len) {
  if (!_has_peer || !data || len == 0 || len > MAX_PACKET_LEN) return false;
  return esp_now_send(_peer_mac, data, len) == ESP_OK;
}

bool EspNowLink::sendToPeer(const char* json_str) {
  if (!json_str) return false;
  return sendBytesToPeer(reinterpret_cast<const uint8_t*>(json_str), strlen(json_str));
}

bool EspNowLink::broadcast(const char* json_str) {
  if (!json_str) return false;
  size_t len = strlen(json_str);
  if (len == 0 || len > MAX_PACKET_LEN) return false;
  return esp_now_send(BROADCAST_MAC, reinterpret_cast<const uint8_t*>(json_str), len) == ESP_OK;
}

bool EspNowLink::poll(RawPacket& out_pkt) {
  if (!s_rx_queue) return false;
  return xQueueReceive(s_rx_queue, &out_pkt, 0) == pdTRUE;
}

String EspNowLink::ownMacString() const {
  uint8_t mac[6];
  esp_wifi_get_mac(WIFI_IF_STA, mac);
  return macToStr(mac);
}

String EspNowLink::peerMacString() const {
  if (!_has_peer) return String("UNPAIRED");
  return macToStr(_peer_mac);
}
