#include "wifi_sta.h"

#include <string.h>

#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"

static const char *TAG = "wifi_sta";

#define CONNECTED_BIT BIT0
#define FAIL_BIT      BIT1

static EventGroupHandle_t s_events;
static bool s_ready;
static bool s_configured;
static bool s_started;
static int s_retry;

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data) {
    (void)arg;
    (void)data;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_events, CONNECTED_BIT);
        if (s_retry < 8) {
            s_retry++;
            esp_wifi_connect();
        } else {
            xEventGroupSetBits(s_events, FAIL_BIT);
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        s_retry = 0;
        xEventGroupClearBits(s_events, FAIL_BIT);
        xEventGroupSetBits(s_events, CONNECTED_BIT);
        ESP_LOGI(TAG, "已连接 Wi-Fi 并获得 IP");
    }
}

static esp_err_t ensure_init(void) {
    if (s_ready) return ESP_OK;

    s_events = xEventGroupCreate();
    if (!s_events) return ESP_ERR_NO_MEM;

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));

    s_ready = true;
    return ESP_OK;
}

esp_err_t wifi_sta_connect(const char *ssid, const char *pass, uint32_t timeout_ms) {
    if (!ssid || ssid[0] == '\0') {
        ESP_LOGE(TAG, "没有配置 Wi-Fi SSID");
        return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = ensure_init();
    if (err != ESP_OK) return err;

    if (!s_configured) {
        wifi_config_t wc = {0};
        strncpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid) - 1);
        strncpy((char *)wc.sta.password, pass ? pass : "", sizeof(wc.sta.password) - 1);
        wc.sta.threshold.authmode = WIFI_AUTH_OPEN;
        err = esp_wifi_set_config(WIFI_IF_STA, &wc);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "wifi 配置失败: %s", esp_err_to_name(err));
            return err;
        }
        s_configured = true;
    }

    xEventGroupClearBits(s_events, CONNECTED_BIT | FAIL_BIT);
    s_retry = 0;

    if (!s_started) {
        esp_err_t start_err = esp_wifi_start();
        if (start_err == ESP_OK) {
            s_started = true;
        } else {
            ESP_LOGW(TAG, "wifi start: %s", esp_err_to_name(start_err));
        }
    } else {
        // 已启动但还没连上：显式再发起一次关联（已在连接中会返回状态错误，忽略）。
        esp_wifi_connect();
    }
    // 语音链路对时延敏感，关闭省电。
    esp_wifi_set_ps(WIFI_PS_NONE);

    EventBits_t bits = xEventGroupWaitBits(
        s_events, CONNECTED_BIT | FAIL_BIT, pdFALSE, pdFALSE, pdMS_TO_TICKS(timeout_ms));
    if (bits & CONNECTED_BIT) return ESP_OK;

    ESP_LOGW(TAG, "Wi-Fi 连接超时");
    return ESP_FAIL;
}

bool wifi_sta_connected(void) {
    if (!s_events) return false;
    return (xEventGroupGetBits(s_events) & CONNECTED_BIT) != 0;
}

void wifi_sta_kick(void) {
    if (!s_ready || !s_started || wifi_sta_connected()) return;
    s_retry = 0;
    xEventGroupClearBits(s_events, FAIL_BIT);
    // 已在连接中会返回 ESP_ERR_WIFI_STATE，忽略即可。
    esp_wifi_connect();
}
