#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

// 服务端事件回调（在 net 任务里调用，不要阻塞）。
// type: "ready" / "state" / "clear"
typedef void (*net_event_cb_t)(const char *type, const char *value);

void net_start(const char *host, uint16_t port, const char *mode, net_event_cb_t cb);
void net_set_mode(const char *mode);
const char *net_mode(void);
bool net_mode_is_agent(void);

bool net_is_connected(void);
void net_interrupt(void);

// 手动对讲：通知服务端本轮说话开始 / 结束（结束会补一段静音，让 VAD 收尾）。
void net_send_talk(bool start);

// 把 20ms 的 16k 单声道 PCM 交给发送队列（队列满时丢最旧的一块）。
void net_send_mic(const void *pcm, size_t bytes);

// 取出待播放 PCM；timeout_ms=0 表示不等待。返回实际字节数。
size_t net_read_playback(void *dst, size_t max_bytes, uint32_t timeout_ms);
bool net_playback_pending(void);
