#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <esp_log.h>
#include "port_shtc3.h"
#include "epaper_config.h"

#define TAG "shtc3"

#define SHTC3_CMD_WAKEUP 0x3517
#define SHTC3_CMD_SLEEP  0xB098

static esp_err_t send_command(I2cMasterBus *bus, i2c_master_dev_handle_t dev, uint16_t command) {
    uint8_t buf[2] = {(uint8_t)(command >> 8), (uint8_t)(command & 0xff)};
    return (esp_err_t)bus->i2c_write_buff(dev, -1, buf, sizeof(buf));
}

void Shtc3_PowerDown(I2cMasterBus *bus) {
    i2c_device_config_t dev_cfg = {};
    dev_cfg.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    dev_cfg.device_address = I2C_SHTC3_DEV_Address;
    dev_cfg.scl_speed_hz = 400000;
    i2c_master_dev_handle_t dev = NULL;
    esp_err_t err = i2c_master_bus_add_device(bus->Get_I2cBusHandle(), &dev_cfg, &dev);
    if (err == ESP_OK) {
        // A sensor that is already asleep only acknowledges the wakeup command.
        send_command(bus, dev, SHTC3_CMD_WAKEUP);
        vTaskDelay(pdMS_TO_TICKS(10));
        err = send_command(bus, dev, SHTC3_CMD_SLEEP);
        i2c_master_bus_rm_device(dev);
    }
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "could not put the sensor to sleep: %s", esp_err_to_name(err));
    }
}
