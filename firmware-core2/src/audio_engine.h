#pragma once

#include <Arduino.h>

class AudioEngine {
 public:
  bool begin(uint8_t initial_volume = 255);
  void setVolume(uint8_t volume);
  uint8_t volume() const { return _volume; }
  void playSound(const char* key, bool force_max = false);
  void playSoftBeep();
  void stop();
  void update();

 private:
  struct WavSlot {
    const char* key;
    const char* path;
    uint8_t* data;
    size_t size;
  };

  bool _loadSlot(WavSlot& slot);
  void _playFallbackTone(const char* key);

  WavSlot _slots[4] = {
      {"circle_k", "/circle_k.wav", nullptr, 0},
      {"exit_soft", "/exit_soft.wav", nullptr, 0},
      {"siren", "/siren.wav", nullptr, 0},
      {"test_ping", "/test_ping.wav", nullptr, 0},
  };
  uint8_t _volume = 255;
  bool _fs_ready = false;
};

extern AudioEngine g_audio;
