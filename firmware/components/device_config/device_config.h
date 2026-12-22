#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// The device's own settings (backend address, token, wifi networks), as
// written to the "config" partition by the dashboard's firmware card. The
// writer is backend/utils/firmware.py's encode_config(); change both together
// (backend/tests/test_firmware.py compiles this file and checks they agree).
//
// Layout, little-endian:
//   char     magic[4]  "TDC1"
//   uint32_t length    of the payload
//   uint32_t crc32     of the payload (zlib's)
//   payload            NUL-terminated strings: backend_url, api_token,
//                      then ssid, password for each network

#define DEVICE_CONFIG_MAX_NETWORKS 8
#define DEVICE_CONFIG_HEADER_SIZE 12
// Room for every field at its longest.
#define DEVICE_CONFIG_MAX_SIZE 1100

typedef struct {
    char ssid[33];
    char password[65];
} device_config_network_t;

typedef struct {
    char backend_url[129]; // no trailing slash
    char api_token[129];
    device_config_network_t networks[DEVICE_CONFIG_MAX_NETWORKS];
    size_t network_count;
} device_config_t;

// False, leaving *out zeroed, if the data is blank, damaged or incomplete.
bool device_config_parse(const uint8_t *data, size_t len, device_config_t *out);

#ifdef __cplusplus
}
#endif
