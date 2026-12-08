#pragma once

#include <stdbool.h>

typedef enum {
    UI_WIFI = 0,     // 正在连 Wi-Fi
    UI_LINKING,      // 正在连 PC 服务
    UI_READY,        // 已接通，空闲
    UI_LISTENING,    // 用户在说话
    UI_SPEAKING,     // 正在播放回复
    UI_OFFLINE,      // Wi-Fi 或服务端不可用
} ui_state_t;

void ui_init(void);
void ui_set_state(ui_state_t state);
void ui_set_mode(const char *mode);
void ui_set_level(int level);
void ui_set_volume(int volume);
void ui_set_battery(int percent);
