#include <M5Unified.h>
#include "auto_rotate.h"
#include "protocol.h"

#if defined(NODE_ROLE_DOOR)
#include "role_door.h"
#elif defined(NODE_ROLE_GUARD)
#include "role_guard.h"
#else
#error "Define either NODE_ROLE_DOOR or NODE_ROLE_GUARD in platformio.ini"
#endif

void setup() {
  Serial.setRxBufferSize(8192);
  Serial.begin(SERIAL_BRIDGE_BAUD);

  auto cfg = M5.config();
  cfg.internal_spk = true;
  cfg.internal_imu = true;
  M5.begin(cfg);
  if (M5.Display.width() < M5.Display.height()) {
    M5.Display.setRotation(1);
  }
  g_auto_rotate.begin(true);
  M5.Display.setBrightness(LCD_BRIGHT_ACTIVE);

  M5.update();
  bool clear_pair = M5.BtnA.isPressed() && M5.BtnC.isPressed();

#if defined(NODE_ROLE_DOOR)
  doorRoleSetup(clear_pair);
#elif defined(NODE_ROLE_GUARD)
  guardRoleSetup(clear_pair);
#endif
}

void loop() {
  M5.update();
#if defined(NODE_ROLE_DOOR)
  doorRoleLoop();
#elif defined(NODE_ROLE_GUARD)
  guardRoleLoop();
#endif
  delay(4);
}
