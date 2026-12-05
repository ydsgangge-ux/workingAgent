// workingAgent 语音入口固件：Wi-Fi → PC 18768 → 16k 双向音频。
#include <string.h>

#include "app_config.h"
#include "audio_io.h"
#include "bsp_audio.h"
#include "bsp_battery.h"
#include "bsp_button.h"
#include "bsp_display.h"
#include "bsp_i2c.h"
#include "bsp_pins.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "net_client.h"
#include "nvs_flash.h"
#include "ui.h"
#include "wifi_config.h"
#include "wifi_portal.h"
#include "wifi_sta.h"

static const char *TAG = "app";

enum { ACT_OFF = 1, ACT_PORTAL };

static QueueHandle_t s_power_q;
static volatile bool s_off_armed;

static void do_power_off(void) {
    ESP_LOGW(TAG, "关机：进入深睡，按任意键唤醒");
    vTaskDelay(pdMS_TO_TICKS(150));

    int level = 0;
    if (bsp_button_prepare_deep_sleep(&level) != ESP_OK) {
        ESP_LOGE(TAG, "按键交回失败，重启");
        esp_restart();
        return;
    }
    esp_deep_sleep_enable_gpio_wakeup(1ULL << BSP_BTN_GPIO, ESP_GPIO_WAKEUP_GPIO_LOW);

    bsp_battery_sleep();
    bsp_audio_sleep();
    bsp_audio_prepare_deep_sleep();
    bsp_i2c_prepare_deep_sleep();

    if (!bsp_lvgl_lock(1000)) {
        ESP_LOGE(TAG, "无法停止刷屏，重启");
        esp_restart();
        return;
    }
    bsp_display_prepare_deep_sleep();
    esp_deep_sleep_start();
    esp_restart();
}

static void power_task(void *arg) {
    (void)arg;
    int action;
    for (;;) {
        if (xQueueReceive(s_power_q, &action, portMAX_DELAY) != pdTRUE) continue;
        if (action == ACT_OFF) {
            do_power_off();
        } else if (action == ACT_PORTAL) {
            ESP_LOGW(TAG, "清除 Wi-Fi 配置，重启进入配网");
            wifi_config_clear();
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
        }
    }
}

static void post_action(int action) {
    if (s_power_q) xQueueSend(s_power_q, &action, 0);
}

static void on_net_event(const char *type, const char *value) {
    if (strcmp(type, "ready") == 0 && value && value[0]) {
        ui_set_mode(value);
    }
}

static void on_key(bsp_btn_t btn, bsp_btn_ev_t ev, void *user) {
    (void)user;
    if (ev == BSP_BTN_CLICK) {
        if (btn == BSP_BTN_OK) {
            if (audio_is_playing()) {
                // 说话中按一下：先打断，不进入收音。
                net_interrupt();
                audio_talk_cancel();
            } else {
                audio_talk_toggle();
            }
        } else if (btn == BSP_BTN_UP) {
            audio_volume_step(10);
            ui_set_volume(audio_volume_get());
        } else if (btn == BSP_BTN_DOWN) {
            audio_volume_step(-10);
            ui_set_volume(audio_volume_get());
        }
    } else if (ev == BSP_BTN_LONG && btn == BSP_BTN_OK) {
        const char *next = net_mode_is_agent() ? "fast" : "agent";
        ui_set_mode(next);
        net_set_mode(next);
        ESP_LOGI(TAG, "切换模式: %s", next);
    } else if (ev == BSP_BTN_LONG && btn == BSP_BTN_DOWN) {
        // 长按下键：等松手后关机（按住时不能武装低电平唤醒）。
        s_off_armed = true;
    } else if (ev == BSP_BTN_RELEASE && btn == BSP_BTN_DOWN && s_off_armed) {
        s_off_armed = false;
        post_action(ACT_OFF);
    } else if (ev == BSP_BTN_LONG && btn == BSP_BTN_UP) {
        // 长按上键：清空 Wi-Fi 配置，重启进入配网。
        post_action(ACT_PORTAL);
    }
}

static void status_task(void *arg) {
    (void)arg;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(100));
        ui_set_level(audio_level());
        if (!wifi_sta_connected()) {
            ui_set_state(UI_OFFLINE);
        } else if (!net_is_connected()) {
            ui_set_state(UI_LINKING);
        } else if (audio_is_playing()) {
            ui_set_state(UI_SPEAKING);
        } else if (audio_is_listening() || audio_recent_voice()) {
            ui_set_state(UI_LISTENING);
        } else {
            ui_set_state(UI_READY);
        }
    }
}

void app_main(void) {
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }

    if (bsp_display_init() != ESP_OK || !bsp_lvgl_init()) {
        ESP_LOGE(TAG, "显示初始化失败");
        return;
    }
    bsp_display_backlight(100);
    ui_init();
    ui_set_mode("fast");
    ui_set_volume(80);
    ui_set_state(UI_WIFI);

    if (bsp_audio_init() != ESP_OK) {
        ESP_LOGE(TAG, "音频初始化失败");
        ui_set_state(UI_OFFLINE);
    } else if (bsp_audio_set_format(16000, 16, 1) != ESP_OK) {
        ESP_LOGE(TAG, "音频格式设置失败");
        ui_set_state(UI_OFFLINE);
    }

    if (bsp_button_init(on_key, NULL) != ESP_OK) {
        ESP_LOGE(TAG, "按键初始化失败");
    }

    s_power_q = xQueueCreate(4, sizeof(int));
    if (!s_power_q || xTaskCreate(power_task, "power", 3072, NULL, 4, NULL) != pdPASS) {
        ESP_LOGE(TAG, "电源任务创建失败");
    }

    char ssid[33] = {0};
    char pass[65] = {0};
    if (!wifi_config_load(ssid, sizeof(ssid), pass, sizeof(pass))) {
        if (!wifi_config_seeded()) {
            // 首次升级到本固件：沿用编译期默认网络，之后都从 NVS 读。
            snprintf(ssid, sizeof(ssid), "%s", APP_WIFI_SSID);
            snprintf(pass, sizeof(pass), "%s", APP_WIFI_PASS);
            wifi_config_save(ssid, pass);
            wifi_config_mark_seeded();
        } else {
            // 配置被清空：直接进配网，避免又回到默认网络。
            ui_set_state(UI_WIFI);
            wifi_portal_start();
            vTaskDelay(portMAX_DELAY);
        }
    }

    ESP_LOGI(TAG, "连接 Wi-Fi: %s", ssid);
    int fails = 0;
    while (wifi_sta_connect(ssid, pass, 15000) != ESP_OK) {
        ui_set_state(UI_OFFLINE);
        vTaskDelay(pdMS_TO_TICKS(3000));
        if (++fails >= 2) {
            ESP_LOGW(TAG, "连续连接失败，进入配网模式");
            wifi_portal_start();
            vTaskDelay(portMAX_DELAY);
        }
        ui_set_state(UI_WIFI);
    }

    net_start(APP_SERVER_HOST, APP_SERVER_PORT, "fast", on_net_event);
    audio_io_start();

    if (xTaskCreate(status_task, "ui_status", 3072, NULL, 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "状态任务创建失败");
    }

    ESP_LOGI(TAG, "就绪：%s:%d", APP_SERVER_HOST, APP_SERVER_PORT);
    vTaskDelay(portMAX_DELAY);
}
