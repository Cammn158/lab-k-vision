#include "auto_rotate.h"

#include <M5Unified.h>
#include <math.h>

AutoRotate g_auto_rotate;

namespace {
constexpr uint32_t SAMPLE_INTERVAL_MS = 80;
constexpr uint32_t HOLD_CONFIRM_MS = 350;
constexpr float MIN_PLANE_G = 0.48f;
constexpr float SWITCH_AXIS_G = 0.62f;
constexpr float AXIS_HYSTERESIS_RATIO = 1.45f;
constexpr float EMA_ALPHA = 0.28f;
constexpr float GRAVITY_SQ_MIN = 0.55f;
constexpr float GRAVITY_SQ_MAX = 1.55f;

#if defined(IMU_ROTATE_INVERT_X)
constexpr float IMU_SIGN_X = -1.0f;
#else
constexpr float IMU_SIGN_X = 1.0f;
#endif

#if defined(IMU_ROTATE_INVERT_Y)
constexpr float IMU_SIGN_Y = -1.0f;
#else
constexpr float IMU_SIGN_Y = 1.0f;
#endif
}  // namespace

void AutoRotate::begin(bool allow_portrait) {
  _allow_portrait = allow_portrait;
  _base_rot = M5.Display.getRotation() & 3;
  _rel_rot = 0;
  _cand_rot = 0;
  _cand_since_ms = 0;
  _last_sample_ms = millis();
  _has_filter = false;
  _has_cand = false;
  _enabled = M5.Imu.isEnabled();
  if (!_enabled) return;

  // Quick boot-time orientation check so mounted devices start right-side-up.
  float sum_x = 0.0f;
  float sum_y = 0.0f;
  int valid = 0;
  for (int i = 0; i < 4; ++i) {
    M5.Imu.update();
    float ax = 0.0f;
    float ay = 0.0f;
    float az = 0.0f;
    if (M5.Imu.getAccel(&ax, &ay, &az)) {
      float g2 = ax * ax + ay * ay + az * az;
      if (g2 >= GRAVITY_SQ_MIN && g2 <= GRAVITY_SQ_MAX) {
        sum_x += ax * IMU_SIGN_X;
        sum_y += ay * IMU_SIGN_Y;
        valid++;
      }
    }
    delay(5);
  }

  if (valid > 0) {
    _fx = sum_x / valid;
    _fy = sum_y / valid;
    _has_filter = true;
    int8_t initial = _detectOrientation(_fx, _fy);
    if (initial >= 0 && static_cast<uint8_t>(initial) != _rel_rot) {
      _applyRotation(static_cast<uint8_t>(initial));
    }
  }
}

int8_t AutoRotate::_detectOrientation(float ax, float ay) const {
  float plane_sq = ax * ax + ay * ay;
  if (plane_sq < MIN_PLANE_G * MIN_PLANE_G) {
    return -1;
  }

  float abs_x = fabsf(ax);
  float abs_y = fabsf(ay);

  if (abs_y >= SWITCH_AXIS_G && abs_y > abs_x * AXIS_HYSTERESIS_RATIO) {
    return (ay > 0.0f) ? 0 : 2;
  }

  if (_allow_portrait && abs_x >= SWITCH_AXIS_G && abs_x > abs_y * AXIS_HYSTERESIS_RATIO) {
    return (ax > 0.0f) ? 1 : 3;
  }

  return -1;
}

void AutoRotate::_applyRotation(uint8_t rel_rot) {
  _rel_rot = rel_rot & 3;
  _cand_rot = _rel_rot;
  _has_cand = false;
  _cand_since_ms = 0;
  M5.Display.setRotation((_base_rot + _rel_rot) & 3);
}

bool AutoRotate::update(bool pause_sampling) {
  if (!_enabled || _locked) return false;
  if (pause_sampling) {
    _has_cand = false;
    return false;
  }

  uint32_t now = millis();
  if (now - _last_sample_ms < SAMPLE_INTERVAL_MS) return false;
  _last_sample_ms = now;

  M5.Imu.update();
  float ax = 0.0f;
  float ay = 0.0f;
  float az = 0.0f;
  if (!M5.Imu.getAccel(&ax, &ay, &az)) return false;

  float g2 = ax * ax + ay * ay + az * az;
  if (g2 < GRAVITY_SQ_MIN || g2 > GRAVITY_SQ_MAX) {
    _has_cand = false;
    return false;
  }

  float sx = ax * IMU_SIGN_X;
  float sy = ay * IMU_SIGN_Y;
  if (!_has_filter) {
    _fx = sx;
    _fy = sy;
    _has_filter = true;
  } else {
    _fx += EMA_ALPHA * (sx - _fx);
    _fy += EMA_ALPHA * (sy - _fy);
  }

  int8_t detected = _detectOrientation(_fx, _fy);
  if (detected < 0 || static_cast<uint8_t>(detected) == _rel_rot) {
    _cand_rot = _rel_rot;
    _has_cand = false;
    return false;
  }

  uint8_t target = static_cast<uint8_t>(detected);
  if (!_has_cand || target != _cand_rot) {
    _cand_rot = target;
    _cand_since_ms = now;
    _has_cand = true;
    return false;
  }

  if (now - _cand_since_ms >= HOLD_CONFIRM_MS) {
    _applyRotation(target);
    return true;
  }

  return false;
}
