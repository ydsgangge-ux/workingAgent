// 复制为 secrets.h 后填写自己的本地配置；secrets.h 不会入库。
// 也可以完全不创建 secrets.h：设备开机会自动进入配网热点
// workingAgent-Setup（密码 12345678），连上后打开 http://192.168.4.1 填写 Wi-Fi。
#pragma once

#define APP_WIFI_SSID ""
#define APP_WIFI_PASS ""

// 可选：局域网自动发现失败时的固定服务端地址；留空则只用自动发现。
#define APP_SERVER_HOST ""

#define APP_SERVER_PORT 18768
