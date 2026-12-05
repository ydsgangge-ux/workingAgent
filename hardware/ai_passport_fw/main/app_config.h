// 编译期配置：真实凭据放在 secrets.h（不入库），这里只给可运行的默认值。
#pragma once

#if __has_include("secrets.h")
#include "secrets.h"
#endif

#ifndef APP_WIFI_SSID
#define APP_WIFI_SSID ""
#endif

#ifndef APP_WIFI_PASS
#define APP_WIFI_PASS ""
#endif

#ifndef APP_SERVER_HOST
// 留空表示只走局域网自动发现；需要固定地址时在 secrets.h 里覆盖。
#define APP_SERVER_HOST ""
#endif

#ifndef APP_SERVER_PORT
#define APP_SERVER_PORT 18768
#endif

// 局域网自动发现端口；服务端在该端口应答广播。
#ifndef APP_DISCOVERY_PORT
#define APP_DISCOVERY_PORT 18769
#endif

// 设备在共享记忆里的称呼；留空则使用服务端配置里的用户。
#ifndef APP_USER_ID
#define APP_USER_ID ""
#endif

#ifndef APP_USER_NAME
#define APP_USER_NAME ""
#endif
