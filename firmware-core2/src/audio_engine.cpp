#include "audio_engine.h"

#include <LittleFS.h>
#include <M5Unified.h>

AudioEngine g_audio;

bool AudioEngine::begin(uint8_t initial_volume) {
  _volume = initial_volume;
  M5.Speaker.end();
  auto spk_cfg = M5.Speaker.config();
  spk_cfg.sample_rate = 24000;
  spk_cfg.dma_buf_count = 8;
  spk_cfg.dma_buf_len = 512;
  spk_cfg.magnification = 22;
  spk_cfg.task_priority = 3;
  spk_cfg.task_pinned_core = 0;
  M5.Speaker.config(spk_cfg);
  M5.Speaker.begin();
  M5.Speaker.setVolume(_volume);
  M5.Speaker.setAllChannelVolume(255);

  _fs_ready = LittleFS.begin(false);
  if (_fs_ready) {
    for (auto& slot : _slots) {
      _loadSlot(slot);
    }
  }
  return _fs_ready;
}

bool AudioEngine::_loadSlot(WavSlot& slot) {
  if (!LittleFS.exists(slot.path)) return false;
  File f = LittleFS.open(slot.path, "r");
  if (!f) return false;

  size_t sz = f.size();
  if (sz < 44 || sz > 512 * 1024) {
    f.close();
    return false;
  }

  uint8_t* buf = static_cast<uint8_t*>(ps_malloc(sz));
  if (!buf) {
    buf = static_cast<uint8_t*>(malloc(sz));
  }
  if (!buf) {
    f.close();
    return false;
  }

  size_t read_n = f.read(buf, sz);
  f.close();
  if (read_n != sz) {
    free(buf);
    return false;
  }

  slot.data = buf;
  slot.size = sz;
  return true;
}

void AudioEngine::setVolume(uint8_t volume) {
  _volume = volume;
  M5.Speaker.setVolume(_volume);
}

void AudioEngine::stop() {
  M5.Speaker.stop();
}

void AudioEngine::playSound(const char* key, bool force_max) {
  if (!key || strcmp(key, "none") == 0) return;
  M5.Speaker.setVolume(force_max ? 255 : _volume);

  for (const auto& slot : _slots) {
    if (strcmp(slot.key, key) == 0 && slot.data != nullptr && slot.size > 44) {
      M5.Speaker.stop(0);
      M5.Speaker.playWav(slot.data, slot.size, 1, 0, true);
      return;
    }
  }
  _playFallbackTone(key);
}

void AudioEngine::playSoftBeep() {
  M5.Speaker.setVolume(min<uint8_t>(_volume, 140));
  M5.Speaker.tone(2400, 90, 0, true);
}

void AudioEngine::_playFallbackTone(const char* key) {
  if (strcmp(key, "siren") == 0) {
    M5.Speaker.tone(2800, 260, 0, true);
    M5.Speaker.tone(2100, 260, 0, false);
    M5.Speaker.tone(2900, 260, 0, false);
  } else if (strcmp(key, "exit_soft") == 0) {
    M5.Speaker.tone(1318, 120, 0, true);
    M5.Speaker.tone(988, 180, 0, false);
  } else {
    M5.Speaker.tone(1480, 150, 0, true);
    M5.Speaker.tone(1175, 150, 0, false);
    M5.Speaker.tone(880, 150, 0, false);
    M5.Speaker.tone(1175, 150, 0, false);
    M5.Speaker.tone(1318, 150, 0, false);
    M5.Speaker.tone(1760, 300, 0, false);
  }
}

void AudioEngine::update() {
  // M5Unified speaker runs asynchronously via I2S DMA task.
}
