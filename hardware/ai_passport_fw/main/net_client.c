#include "net_client.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>

#include "app_config.h"
#include "cJSON.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"
#include "proto.h"

static const char *TAG = "net";

#define TX_QUEUE_DEPTH   24   // 24 x 640B ≈ 480ms 的麦克风缓冲
#define PLAY_BUFFER_SIZE (32 * 1024)
#define RX_BUFFER_SIZE   2048

static StreamBufferHandle_t s_down;
static QueueHandle_t s_tx;
static volatile bool s_connected;
static volatile bool s_reconnect;
static volatile bool s_irq;
static volatile int s_sock = -1;
static char s_ctl[64];
static volatile bool s_ctl_pending;
static portMUX_TYPE s_ctl_mux = portMUX_INITIALIZER_UNLOCKED;
static char s_mode[8] = "fast";
static net_event_cb_t s_cb;
static char s_host[64];
static uint16_t s_port;

static void emit(const char *type, const char *value) {
    if (s_cb) s_cb(type, value ? value : "");
}

static int send_all(int sock, const void *data, size_t len) {
    const uint8_t *p = (const uint8_t *)data;
    while (len > 0) {
        int n = send(sock, p, len, 0);
        if (n > 0) {
            p += n;
            len -= (size_t)n;
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            vTaskDelay(pdMS_TO_TICKS(2));
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        return -1;
    }
    return 0;
}

static int send_frame(int sock, uint8_t type, const void *payload, size_t len) {
    uint8_t head[5];
    head[0] = type;
    head[1] = (uint8_t)(len >> 24);
    head[2] = (uint8_t)(len >> 16);
    head[3] = (uint8_t)(len >> 8);
    head[4] = (uint8_t)len;
    if (send_all(sock, head, sizeof(head)) != 0) return -1;
    if (len > 0 && send_all(sock, payload, len) != 0) return -1;
    return 0;
}

// 局域网广播发现：向 255.255.255.255:APP_DISCOVERY_PORT 询问，
// 运行 workingAgent 的电脑会应答，用应答包的源地址作为服务端 IP。
static bool discover_server(char *out, size_t out_len) {
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) return false;

    int one = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &one, sizeof(one));

    struct sockaddr_in target = {0};
    target.sin_family = AF_INET;
    target.sin_port = htons(APP_DISCOVERY_PORT);
    target.sin_addr.s_addr = INADDR_BROADCAST;

    const char *probe = "PASSPORT/1";
    if (sendto(sock, probe, strlen(probe), 0,
               (struct sockaddr *)&target, sizeof(target)) < 0) {
        close(sock);
        return false;
    }

    fd_set rf;
    FD_ZERO(&rf);
    FD_SET(sock, &rf);
    struct timeval tv = { .tv_sec = 1, .tv_usec = 0 };
    if (select(sock + 1, &rf, NULL, NULL, &tv) <= 0) {
        close(sock);
        return false;
    }

    char reply[64];
    struct sockaddr_in from;
    socklen_t from_len = sizeof(from);
    int n = recvfrom(sock, reply, sizeof(reply) - 1, 0,
                     (struct sockaddr *)&from, &from_len);
    close(sock);
    if (n <= 0) return false;
    if (n >= 10 && strncmp(reply, "PASSPORT/1", 10) != 0) return false;

    const char *ip = inet_ntoa(from.sin_addr);
    if (!ip || ip[0] == '\0') return false;
    snprintf(out, out_len, "%s", ip);
    return true;
}

static int tcp_connect(const char *host) {
    char port_str[8];
    snprintf(port_str, sizeof(port_str), "%u", (unsigned)s_port);

    struct addrinfo hints = {0};
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    struct addrinfo *res = NULL;
    if (getaddrinfo(host, port_str, &hints, &res) != 0 || !res) {
        ESP_LOGW(TAG, "解析服务端地址失败: %s", host);
        return -1;
    }

    int sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (sock < 0) {
        freeaddrinfo(res);
        return -1;
    }

    int flags = fcntl(sock, F_GETFL, 0);
    fcntl(sock, F_SETFL, flags | O_NONBLOCK);

    int r = connect(sock, res->ai_addr, res->ai_addrlen);
    freeaddrinfo(res);
    if (r != 0 && errno != EINPROGRESS) {
        close(sock);
        return -1;
    }
    if (r != 0) {
        fd_set wf;
        FD_ZERO(&wf);
        FD_SET(sock, &wf);
        struct timeval tv = { .tv_sec = 5, .tv_usec = 0 };
        r = select(sock + 1, NULL, &wf, NULL, &tv);
        int so_err = 0;
        socklen_t so_len = sizeof(so_err);
        if (r <= 0 || getsockopt(sock, SOL_SOCKET, SO_ERROR, &so_err, &so_len) != 0 ||
            so_err != 0) {
            close(sock);
            return -1;
        }
    }

    int one = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    return sock;
}

static void handle_json(const uint8_t *data, size_t len) {
    char text[512];
    size_t n = len < sizeof(text) - 1 ? len : sizeof(text) - 1;
    memcpy(text, data, n);
    text[n] = '\0';

    cJSON *root = cJSON_Parse(text);
    if (!root) return;
    const cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    if (cJSON_IsString(type)) {
        if (strcmp(type->valuestring, "clear") == 0) {
            xStreamBufferReset(s_down);
            emit("clear", "");
        } else if (strcmp(type->valuestring, "ready") == 0) {
            const cJSON *mode = cJSON_GetObjectItemCaseSensitive(root, "mode");
            emit("ready", cJSON_IsString(mode) ? mode->valuestring : s_mode);
        } else if (strcmp(type->valuestring, "state") == 0) {
            const cJSON *value = cJSON_GetObjectItemCaseSensitive(root, "value");
            emit("state", cJSON_IsString(value) ? value->valuestring : "");
        }
    }
    cJSON_Delete(root);
}

static void handle_frame(uint8_t type, const uint8_t *payload, size_t len) {
    if (type == PROTO_PCM_DOWN) {
        if (len > 0) {
            xStreamBufferSend(s_down, payload, len, 0);
        }
    } else if (type == PROTO_JSON) {
        handle_json(payload, len);
    }
}

static void close_socket(int *sock) {
    if (*sock >= 0) {
        shutdown(*sock, SHUT_RDWR);
        close(*sock);
        *sock = -1;
    }
}

static void net_task(void *arg) {
    (void)arg;
    uint8_t rx[RX_BUFFER_SIZE];
    size_t rx_len = 0;

    for (;;) {
        s_connected = false;
        rx_len = 0;

        char host[64];
        if (discover_server(host, sizeof(host))) {
            ESP_LOGI(TAG, "局域网发现服务端: %s", host);
        } else {
            snprintf(host, sizeof(host), "%s", s_host);
        }

        int sock = tcp_connect(host);
        if (sock < 0) {
            vTaskDelay(pdMS_TO_TICKS(2000));
            continue;
        }
        s_sock = sock;

        char hello[192];
        int hello_len = snprintf(
            hello, sizeof(hello),
            "{\"type\":\"hello\",\"mode\":\"%s\",\"user\":\"%s\",\"name\":\"%s\"}",
            s_mode, APP_USER_ID, APP_USER_NAME);
        if (send_frame(sock, PROTO_JSON, hello, (size_t)hello_len) != 0) {
            close_socket(&sock);
            vTaskDelay(pdMS_TO_TICKS(2000));
            continue;
        }

        xStreamBufferReset(s_down);
        xQueueReset(s_tx);
        s_irq = false;
        s_reconnect = false;
        s_connected = true;
        ESP_LOGI(TAG, "已连接 %s:%u（模式 %s）", host, (unsigned)s_port, s_mode);
        emit("ready", s_mode);

        uint8_t chunk[PCM_CHUNK_BYTES];
        while (s_connected) {
            // 播放缓冲快满时暂停收包，让 TCP 窗口把服务端压住，避免丢音频。
            if (xStreamBufferSpacesAvailable(s_down) < 2048) {
                vTaskDelay(pdMS_TO_TICKS(5));
            } else {
                fd_set rf;
                FD_ZERO(&rf);
                FD_SET(sock, &rf);
                struct timeval tv = { .tv_sec = 0, .tv_usec = 20 * 1000 };
                int ready = select(sock + 1, &rf, NULL, NULL, &tv);

                if (ready > 0 && FD_ISSET(sock, &rf)) {
                    int n = recv(sock, rx + rx_len, sizeof(rx) - rx_len, 0);
                    if (n <= 0) {
                        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK ||
                                      errno == EINTR)) {
                            // 继续处理发送队列
                        } else {
                            ESP_LOGW(TAG, "连接已断开");
                            break;
                        }
                    } else {
                        rx_len += (size_t)n;
                        size_t off = 0;
                        while (rx_len - off >= 5) {
                            uint8_t type = rx[off];
                            uint32_t len = proto_be32(rx + off + 1);
                            if (len > PROTO_MAX_PAYLOAD) {
                                ESP_LOGW(TAG, "帧长度异常 %u，丢弃缓冲", (unsigned)len);
                                rx_len = 0;
                                off = 0;
                                break;
                            }
                            if (rx_len - off - 5 < len) break;
                            handle_frame(type, rx + off + 5, len);
                            off += 5 + len;
                        }
                        if (off > 0) {
                            memmove(rx, rx + off, rx_len - off);
                            rx_len -= off;
                        }
                    }
                }
            }

            if (s_irq) {
                s_irq = false;
                const char *msg = "{\"type\":\"interrupt\"}";
                if (send_frame(sock, PROTO_JSON, msg, strlen(msg)) != 0) break;
                xStreamBufferReset(s_down);
            }

            if (s_ctl_pending) {
                char msg[sizeof(s_ctl)];
                taskENTER_CRITICAL(&s_ctl_mux);
                memcpy(msg, s_ctl, sizeof(msg));
                s_ctl_pending = false;
                taskEXIT_CRITICAL(&s_ctl_mux);
                if (send_frame(sock, PROTO_JSON, msg, strlen(msg)) != 0) break;
            }

            while (xQueueReceive(s_tx, chunk, 0) == pdTRUE) {
                if (send_frame(sock, PROTO_PCM_UP, chunk, sizeof(chunk)) != 0) {
                    s_connected = false;
                    break;
                }
            }

            if (s_reconnect) break;
        }

        s_connected = false;
        s_sock = -1;
        close_socket(&sock);
        emit("link", "down");

        bool immediate = s_reconnect;
        s_reconnect = false;
        vTaskDelay(pdMS_TO_TICKS(immediate ? 300 : 2000));
    }
}

void net_start(const char *host, uint16_t port, const char *mode, net_event_cb_t cb) {
    snprintf(s_host, sizeof(s_host), "%s", host ? host : "");
    s_port = port;
    s_cb = cb;
    if (mode && mode[0]) {
        strncpy(s_mode, mode, sizeof(s_mode) - 1);
    }

    s_down = xStreamBufferCreate(PLAY_BUFFER_SIZE, 1);
    s_tx = xQueueCreate(TX_QUEUE_DEPTH, PCM_CHUNK_BYTES);
    if (!s_down || !s_tx) {
        ESP_LOGE(TAG, "网络缓冲创建失败");
        return;
    }
    xTaskCreate(net_task, "passport_net", 6144, NULL, 6, NULL);
}

void net_set_mode(const char *mode) {
    if (!mode || mode[0] == '\0') return;
    strncpy(s_mode, mode, sizeof(s_mode) - 1);
    s_mode[sizeof(s_mode) - 1] = '\0';
    s_reconnect = true;
    if (s_sock >= 0) shutdown(s_sock, SHUT_RDWR);
}

const char *net_mode(void) {
    return s_mode;
}

bool net_mode_is_agent(void) {
    return strcmp(s_mode, "agent") == 0;
}

bool net_is_connected(void) {
    return s_connected;
}

void net_interrupt(void) {
    s_irq = true;
}

void net_send_talk(bool start) {
    const char *msg = start
        ? "{\"type\":\"talk_start\"}"
        : "{\"type\":\"talk_end\"}";
    taskENTER_CRITICAL(&s_ctl_mux);
    snprintf(s_ctl, sizeof(s_ctl), "%s", msg);
    s_ctl_pending = true;
    taskEXIT_CRITICAL(&s_ctl_mux);
}

void net_send_mic(const void *pcm, size_t bytes) {
    if (!s_tx || !pcm || bytes != PCM_CHUNK_BYTES) return;
    if (xQueueSend(s_tx, pcm, 0) != pdTRUE) {
        uint8_t drop[PCM_CHUNK_BYTES];
        xQueueReceive(s_tx, drop, 0);
        xQueueSend(s_tx, pcm, 0);
    }
}

size_t net_read_playback(void *dst, size_t max_bytes, uint32_t timeout_ms) {
    if (!s_down || !dst || max_bytes == 0) return 0;
    return xStreamBufferReceive(s_down, dst, max_bytes, pdMS_TO_TICKS(timeout_ms));
}

bool net_playback_pending(void) {
    if (!s_down) return false;
    return xStreamBufferBytesAvailable(s_down) > 0;
}
