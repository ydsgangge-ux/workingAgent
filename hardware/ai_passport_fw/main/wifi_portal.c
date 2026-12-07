#include "wifi_portal.h"

#include <stdlib.h>
#include <string.h>

#include "esp_http_server.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "ui.h"
#include "wifi_config.h"

static const char *TAG = "wifi_portal";

#define AP_SSID "workingAgent-Setup"
#define AP_PASS "12345678"

static const char PAGE_ROOT[] =
    "<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>workingAgent 配网</title>"
    "<style>body{font-family:system-ui,-apple-system,sans-serif;margin:0;background:#0f1115;"
    "color:#e8eaed;display:flex;min-height:100vh;align-items:center;justify-content:center}"
    ".card{width:340px;background:#1a1d24;border-radius:16px;padding:24px}"
    "h2{margin:0 0 8px;font-size:20px}p{color:#9aa0a6;font-size:13px;line-height:1.6}"
    "label{display:block;margin:14px 0 6px;font-size:13px;color:#9aa0a6}"
    "input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:10px;border:1px solid #2c3038;"
    "background:#11141a;color:#e8eaed;font-size:15px}"
    "button{width:100%;margin-top:20px;padding:11px;border:0;border-radius:10px;"
    "background:#4c8dff;color:#fff;font-size:15px}"
    "</style></head><body><div class=card>"
    "<h2>workingAgent 配网</h2>"
    "<p>当前热点：<b>" AP_SSID "</b><br>密码：" AP_PASS "</p>"
    "<form method=post action=/save>"
    "<label>Wi-Fi 名称 (SSID)</label>"
    "<input name=ssid maxlength=32 required autocomplete=off>"
    "<label>Wi-Fi 密码</label>"
    "<input name=pass type=password maxlength=64 autocomplete=off>"
    "<button type=submit>保存并连接</button></form>"
    "<p>只支持 2.4GHz Wi-Fi。保存后设备会自动重启。</p>"
    "</div></body></html>";

static const char PAGE_OK[] =
    "<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
    "<style>body{font-family:system-ui,sans-serif;background:#0f1115;color:#e8eaed;"
    "display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}"
    "</style></head><body><div><h2>已保存</h2><p>设备正在重启并连接 Wi-Fi…</p></div></body></html>";

static void restart_cb(void *arg) {
    (void)arg;
    esp_restart();
}

static void url_decode(char *s) {
    char *out = s;
    for (char *in = s; *in; in++) {
        if (*in == '+') {
            *out++ = ' ';
        } else if (*in == '%' && in[1] && in[2]) {
            char hex[3] = {in[1], in[2], 0};
            *out++ = (char)strtol(hex, NULL, 16);
            in += 2;
        } else {
            *out++ = *in;
        }
    }
    *out = '\0';
}

static bool form_value(const char *body, const char *key, char *out, size_t out_len) {
    char pattern[24];
    snprintf(pattern, sizeof(pattern), "%s=", key);
    const char *p = strstr(body, pattern);
    if (!p) return false;
    p += strlen(pattern);
    const char *end = strchr(p, '&');
    size_t n = end ? (size_t)(end - p) : strlen(p);
    if (n >= out_len) n = out_len - 1;
    memcpy(out, p, n);
    out[n] = '\0';
    url_decode(out);
    return out[0] != '\0';
}

static esp_err_t root_get(httpd_req_t *req) {
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    return httpd_resp_send(req, PAGE_ROOT, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t save_post(httpd_req_t *req) {
    char body[384];
    int len = httpd_req_recv(req, body, sizeof(body) - 1);
    if (len <= 0) return httpd_resp_send_408(req);
    body[len] = '\0';

    char ssid[33] = {0};
    char pass[65] = {0};
    if (!form_value(body, "ssid", ssid, sizeof(ssid))) {
        httpd_resp_set_type(req, "text/plain; charset=utf-8");
        return httpd_resp_send(req, "缺少 Wi-Fi 名称", HTTPD_RESP_USE_STRLEN);
    }
    form_value(body, "pass", pass, sizeof(pass));

    wifi_config_save(ssid, pass);
    ESP_LOGI(TAG, "配网保存：%s，准备重启", ssid);

    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_send(req, PAGE_OK, HTTPD_RESP_USE_STRLEN);

    const esp_timer_create_args_t args = {
        .callback = restart_cb,
        .name = "portal_restart",
    };
    esp_timer_handle_t timer = NULL;
    if (esp_timer_create(&args, &timer) == ESP_OK) {
        esp_timer_start_once(timer, 1500 * 1000);
    } else {
        esp_restart();
    }
    return ESP_OK;
}

void wifi_portal_start(void) {
    ESP_LOGW(TAG, "进入配网模式：AP '%s' / %s", AP_SSID, AP_PASS);

    // 配网路径没有经过 wifi_sta 的初始化，必须先把 netif 和默认事件循环建好，
    // 否则 esp_netif_create_default_wifi_ap() 会因事件循环不存在而 abort。
    esp_err_t err = esp_netif_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "netif 初始化失败: %s", esp_err_to_name(err));
        ui_set_state(UI_OFFLINE);
        return;
    }
    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "事件循环创建失败: %s", esp_err_to_name(err));
        ui_set_state(UI_OFFLINE);
        return;
    }

    static esp_netif_t *s_ap_netif;
    if (s_ap_netif == NULL) {
        s_ap_netif = esp_netif_create_default_wifi_ap();
        if (s_ap_netif == NULL) {
            ESP_LOGE(TAG, "创建 AP 网络接口失败");
            ui_set_state(UI_OFFLINE);
            return;
        }
    }

    // 未初始化/未启动时 stop 会返回状态错误，忽略即可。
    esp_err_t stop_err = esp_wifi_stop();
    if (stop_err != ESP_OK && stop_err != ESP_ERR_WIFI_NOT_INIT &&
        stop_err != ESP_ERR_WIFI_NOT_STARTED) {
        ESP_LOGW(TAG, "wifi stop: %s", esp_err_to_name(stop_err));
    }

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    err = esp_wifi_init(&init_cfg);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "wifi init 失败: %s", esp_err_to_name(err));
        ui_set_state(UI_OFFLINE);
        return;
    }
    // AP 配置只放内存，避免反复写 NVS。
    esp_wifi_set_storage(WIFI_STORAGE_RAM);

    wifi_config_t ap = {0};
    snprintf((char *)ap.ap.ssid, sizeof(ap.ap.ssid), "%s", AP_SSID);
    ap.ap.ssid_len = strlen(AP_SSID);
    snprintf((char *)ap.ap.password, sizeof(ap.ap.password), "%s", AP_PASS);
    ap.ap.authmode = WIFI_AUTH_WPA2_PSK;
    ap.ap.max_connection = 4;
    ap.ap.channel = 1;

    err = esp_wifi_set_mode(WIFI_MODE_AP);
    if (err == ESP_OK) {
        err = esp_wifi_set_config(WIFI_IF_AP, &ap);
    }
    if (err == ESP_OK) {
        err = esp_wifi_start();
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "启动 AP 失败: %s", esp_err_to_name(err));
        ui_set_state(UI_OFFLINE);
        return;
    }

    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.lru_purge_enable = true;
    httpd_handle_t server = NULL;
    if (httpd_start(&server, &cfg) != ESP_OK) {
        ESP_LOGE(TAG, "HTTP 服务启动失败");
        return;
    }
    const httpd_uri_t uri_root = {
        .uri = "/", .method = HTTP_GET, .handler = root_get,
    };
    const httpd_uri_t uri_save = {
        .uri = "/save", .method = HTTP_POST, .handler = save_post,
    };
    httpd_register_uri_handler(server, &uri_root);
    httpd_register_uri_handler(server, &uri_save);
}
