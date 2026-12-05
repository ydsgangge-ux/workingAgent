#include "audio_io.h"

#include <math.h>
#include <string.h>

#include "bsp_audio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net_client.h"
#include "proto.h"

static const char *TAG = "audio_io";

#define MIC_CHUNK       PCM_CHUNK_BYTES          // 20ms
#define VOICE_RMS_MIN   600
#define VOICE_HOLD_US   700000
#define PLAY_HOLD_US    180000
#define PREROLL_CHUNKS  6                        // 120ms 预录，避免第一个字被吞

static volatile int s_volume = 80;
static volatile int s_level;
static volatile int64_t s_last_voice_us;
static volatile int64_t s_play_until_us;
static volatile bool s_listening;

static int16_t s_mic[MIC_CHUNK / 2];
static int16_t s_spk[MIC_CHUNK / 2];
static int16_t s_preroll[PREROLL_CHUNKS][MIC_CHUNK / 2];
static int s_preroll_pos;
static int s_preroll_count;

static void mic_task(void *arg) {
    (void)arg;
    for (;;) {
        if (bsp_audio_read(s_mic, sizeof(s_mic)) != ESP_OK) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        memcpy(s_preroll[s_preroll_pos], s_mic, sizeof(s_mic));
        s_preroll_pos = (s_preroll_pos + 1) % PREROLL_CHUNKS;
        if (s_preroll_count < PREROLL_CHUNKS) s_preroll_count++;

        if (net_is_connected() && s_listening && !audio_is_playing()) {
            // 设备没有回声消除，播放回复时暂不上行，避免把自己的声音当成打断。
            net_send_mic(s_mic, sizeof(s_mic));
        }

        int64_t sum = 0;
        for (size_t i = 0; i < sizeof(s_mic) / sizeof(s_mic[0]); i++) {
            int32_t v = s_mic[i];
            sum += v * v;
        }
        double rms = sqrt((double)sum / (sizeof(s_mic) / sizeof(s_mic[0])));
        int level = (int)(rms / 11.0);
        if (level > 100) level = 100;
        s_level = level;
        if (rms >= VOICE_RMS_MIN) {
            s_last_voice_us = esp_timer_get_time();
        }
    }
}

static void speaker_task(void *arg) {
    (void)arg;
    for (;;) {
        size_t got = net_read_playback(s_spk, sizeof(s_spk), 20);
        if (got == 0) continue;

        if (got & 1) got -= 1;   // 只播整采样，避免半字节导致爆音
        if (got == 0) continue;

        if (bsp_audio_write(s_spk, got) != ESP_OK) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        int64_t hold = (int64_t)got * 1000000 / (16000 * 2);
        s_play_until_us = esp_timer_get_time() + hold + PLAY_HOLD_US;
    }
}

void audio_io_start(void) {
    bsp_audio_set_volume((uint8_t)s_volume);
    if (xTaskCreate(mic_task, "passport_mic", 4096, NULL, 7, NULL) != pdPASS) {
        ESP_LOGE(TAG, "麦克风任务创建失败");
    }
    if (xTaskCreate(speaker_task, "passport_spk", 4096, NULL, 7, NULL) != pdPASS) {
        ESP_LOGE(TAG, "扬声器任务创建失败");
    }
}

void audio_volume_set(int percent) {
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    s_volume = percent;
    bsp_audio_set_volume((uint8_t)percent);
}

void audio_volume_step(int delta) {
    audio_volume_set(s_volume + delta);
}

int audio_volume_get(void) {
    return s_volume;
}

bool audio_is_playing(void) {
    return esp_timer_get_time() < s_play_until_us;
}

bool audio_recent_voice(void) {
    return esp_timer_get_time() - s_last_voice_us < VOICE_HOLD_US;
}

int audio_level(void) {
    return s_level;
}

void audio_talk_toggle(void) {
    if (s_listening) {
        s_listening = false;
        net_send_talk(false);
        return;
    }
    net_send_talk(true);
    s_listening = true;
    // 补发按钮按下前的 120ms，避免开头第一个字丢掉。
    int start = (s_preroll_pos - s_preroll_count + PREROLL_CHUNKS) % PREROLL_CHUNKS;
    for (int i = 0; i < s_preroll_count; i++) {
        int idx = (start + i) % PREROLL_CHUNKS;
        net_send_mic(s_preroll[idx], MIC_CHUNK);
    }
}

void audio_talk_cancel(void) {
    s_listening = false;
}

bool audio_is_listening(void) {
    return s_listening;
}
