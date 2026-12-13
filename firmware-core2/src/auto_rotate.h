#pragma once

#include <Arduino.h>

class AutoRotate {
 public:
  void begin(bool allow_portrait = true);
  bool update(bool pause_sampling = false);

  uint8_t relativeRotation() const { return _rel_rot; }
  bool isPortrait() const { return (_rel_rot & 1) != 0; }
  bool isUpsideDown() const { return _rel_rot == 2; }
  bool isEnabled() const { return _enabled; }
  bool isLocked() const { return _locked; }
  void setLocked(bool locked) { _locked = locked; }

 private:
  int8_t _detectOrientation(float ax, float ay) const;
  void _applyRotation(uint8_t rel_rot);

  bool _enabled = false;
  bool _allow_portrait = true;
  bool _locked = false;
  bool _has_filter = false;
  bool _has_cand = false;

  uint8_t _base_rot = 1;
  uint8_t _rel_rot = 0;
  uint8_t _cand_rot = 0;

  uint32_t _last_sample_ms = 0;
  uint32_t _cand_since_ms = 0;

  float _fx = 0.0f;
  float _fy = 0.0f;
};

extern AutoRotate g_auto_rotate;
