// 设备与 PC 服务端的二进制协议：
//   [1 字节类型][4 字节大端长度][payload]
// 类型 0x01 = UTF-8 JSON，0x02 = 上行 16k 单声道 s16le PCM，
//      0x03 = 下行 16k 单声道 s16le PCM。
#pragma once

#include <stdint.h>

#define PROTO_JSON      0x01
#define PROTO_PCM_UP    0x02
#define PROTO_PCM_DOWN  0x03

#define PROTO_MAX_PAYLOAD (16 * 1024)

// 20ms @ 16kHz 单声道 16bit
#define PCM_CHUNK_BYTES 640

static inline uint32_t proto_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}
