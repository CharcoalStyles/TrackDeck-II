#ifndef PORT_SHTC3_H
#define PORT_SHTC3_H

#include "port_i2c.h"

// The board's temp/humidity sensor is unused (the screen shows the forecast
// from the sync snapshot), but it powers up idle, not asleep. Sending it to
// sleep once per power-on keeps it from draining the battery.
void Shtc3_PowerDown(I2cMasterBus *bus);

#endif
