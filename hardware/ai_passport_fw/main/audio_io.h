#pragma once

#include <stdbool.h>

// 启动麦克风上行与扬声器下行两个任务（音频格式由 main 先设好）。
void audio_io_start(void);

// 0..100
void audio_volume_set(int percent);
void audio_volume_step(int delta);
int audio_volume_get(void);

// 最近是否在播放服务端音频。
bool audio_is_playing(void);
// 最近是否检测到用户说话。
bool audio_recent_voice(void);
// 当前麦克风电平 0..100（给 UI 动画用）。
int audio_level(void);

// 手动对讲：点一下开始收音，再点一下结束并交给服务端处理。
void audio_talk_toggle(void);
void audio_talk_cancel(void);
bool audio_is_listening(void);
