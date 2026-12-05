#include "wifi_config.h"

#include <string.h>

#include "esp_log.h"
#include "nvs.h"

static const char *TAG = "wifi_cfg";
static const char *NS = "wa_cfg";

static bool read_str(nvs_handle_t h, const char *key, char *out, size_t len) {
    size_t need = len;
    if (nvs_get_str(h, key, out, &need) != ESP_OK) return false;
    return out[0] != '\0';
}

bool wifi_config_load(char *ssid, size_t ssid_len, char *pass, size_t pass_len) {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READONLY, &h) != ESP_OK) return false;
    bool ok = read_str(h, "ssid", ssid, ssid_len);
    if (ok) {
        pass[0] = '\0';
        read_str(h, "pass", pass, pass_len);
    }
    nvs_close(h);
    if (!ok) ESP_LOGW(TAG, "还没有保存过 Wi-Fi 配置");
    return ok;
}

void wifi_config_save(const char *ssid, const char *pass) {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READWRITE, &h) != ESP_OK) {
        ESP_LOGE(TAG, "打开 NVS 失败");
        return;
    }
    nvs_set_str(h, "ssid", ssid);
    nvs_set_str(h, "pass", pass ? pass : "");
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGI(TAG, "已保存 Wi-Fi: %s", ssid);
}

void wifi_config_clear(void) {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_erase_key(h, "ssid");
    nvs_erase_key(h, "pass");
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGW(TAG, "已清除 Wi-Fi 配置");
}

bool wifi_config_seeded(void) {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READONLY, &h) != ESP_OK) return false;
    uint8_t value = 0;
    bool seeded = nvs_get_u8(h, "seeded", &value) == ESP_OK && value == 1;
    nvs_close(h);
    return seeded;
}

void wifi_config_mark_seeded(void) {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_u8(h, "seeded", 1);
    nvs_commit(h);
    nvs_close(h);
}
