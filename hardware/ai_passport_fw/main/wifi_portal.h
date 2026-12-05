#pragma once

// 启动 SoftAP 配网页面（192.168.4.1），保存 Wi-Fi 后自动重启。
// 调用后原 STA 连接会断开。
void wifi_portal_start(void);
