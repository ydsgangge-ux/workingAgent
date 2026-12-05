#pragma once

#include <stdbool.h>
#include "esp_err.h"

// 初始化并连接 Wi-Fi（阻塞到拿到 IP 或超时）。可重复调用，超时后再调会重试。
esp_err_t wifi_sta_connect(const char *ssid, const char *pass, uint32_t timeout_ms);

// 当前是否已拿到 IP。
bool wifi_sta_connected(void);

// 运行中掉线后重新发起连接（已连接或未启动时安全无操作）。
void wifi_sta_kick(void);
