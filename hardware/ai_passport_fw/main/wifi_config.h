#pragma once

#include <stdbool.h>
#include <stddef.h>

// Wi-Fi 凭据存在 NVS，换地方不用重新编译固件。
bool wifi_config_load(char *ssid, size_t ssid_len, char *pass, size_t pass_len);
void wifi_config_save(const char *ssid, const char *pass);
void wifi_config_clear(void);

// 是否已经播过种（首次开机写入编译期默认值）。清空配置不会重置该标记，
// 因此清空后重启会进入配网模式，而不是又回到默认网络。
bool wifi_config_seeded(void);
void wifi_config_mark_seeded(void);
