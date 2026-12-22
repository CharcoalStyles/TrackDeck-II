#include "device_config.h"

#include <string.h>

static uint32_t read_u32(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint32_t crc32(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; bit++) {
            crc = (crc >> 1) ^ ((crc & 1) ? 0xEDB88320u : 0);
        }
    }
    return ~crc;
}

// Copies the string at *cursor and moves past its NUL. False if it isn't
// terminated before `end` or doesn't fit.
static bool take_string(const uint8_t **cursor, const uint8_t *end, char *out, size_t out_size) {
    const uint8_t *nul = memchr(*cursor, 0, (size_t)(end - *cursor));
    if (!nul) {
        return false;
    }
    size_t size = (size_t)(nul - *cursor) + 1;
    if (size > out_size) {
        return false;
    }
    memcpy(out, *cursor, size);
    *cursor = nul + 1;
    return true;
}

static bool parse_payload(const uint8_t *cursor, const uint8_t *end, device_config_t *out) {
    if (!take_string(&cursor, end, out->backend_url, sizeof(out->backend_url)) ||
        !take_string(&cursor, end, out->api_token, sizeof(out->api_token))) {
        return false;
    }
    while (cursor < end) {
        if (out->network_count == DEVICE_CONFIG_MAX_NETWORKS) {
            return false;
        }
        device_config_network_t *network = &out->networks[out->network_count];
        if (!take_string(&cursor, end, network->ssid, sizeof(network->ssid)) ||
            !take_string(&cursor, end, network->password, sizeof(network->password))) {
            return false;
        }
        out->network_count++;
    }
    return out->backend_url[0] && out->api_token[0] && out->network_count > 0;
}

bool device_config_parse(const uint8_t *data, size_t len, device_config_t *out) {
    memset(out, 0, sizeof(*out));
    if (len < DEVICE_CONFIG_HEADER_SIZE || memcmp(data, "TDC1", 4) != 0) {
        return false;
    }
    uint32_t payload_len = read_u32(data + 4);
    const uint8_t *payload = data + DEVICE_CONFIG_HEADER_SIZE;
    if (payload_len > len - DEVICE_CONFIG_HEADER_SIZE || crc32(payload, payload_len) != read_u32(data + 8)) {
        return false;
    }
    if (!parse_payload(payload, payload + payload_len, out)) {
        memset(out, 0, sizeof(*out));
        return false;
    }
    return true;
}
