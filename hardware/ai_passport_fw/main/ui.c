#include "ui.h"

#include <string.h>

#include "bsp_display.h"
#include "lvgl.h"

#define C_BG     0x070B10
#define C_PANEL  0x101A24
#define C_TEXT   0xE8F0F6
#define C_DIM    0x62717F
#define C_GREEN  0x5BE0A8
#define C_BLUE   0x5AB8FF
#define C_AMBER  0xF2B84B
#define C_PURPLE 0xB98CFF
#define C_RED    0xFF6B6B

static lv_obj_t *s_scr;
static lv_obj_t *s_mode_label;
static lv_obj_t *s_state_label;
static lv_obj_t *s_volume_label;
static lv_obj_t *s_battery_label;
static lv_obj_t *s_orb_outer;
static lv_obj_t *s_orb_inner;
static lv_obj_t *s_level_fill;
static lv_obj_t *s_dot;

static ui_state_t s_state = UI_WIFI;
static int s_level = -1;
static int s_battery = -2;
static int s_inner_size = 96;
static uint32_t s_accent = C_DIM;

static const char *state_text(ui_state_t state) {
    switch (state) {
        case UI_LINKING:   return "LINKING";
        case UI_READY:     return "READY";
        case UI_LISTENING: return "LISTENING";
        case UI_SPEAKING:  return "SPEAKING";
        case UI_OFFLINE:   return "OFFLINE";
        case UI_WIFI:
        default:           return "WIFI";
    }
}

static uint32_t state_color(ui_state_t state) {
    switch (state) {
        case UI_READY:     return C_GREEN;
        case UI_LISTENING: return C_BLUE;
        case UI_SPEAKING:  return C_AMBER;
        case UI_OFFLINE:   return C_RED;
        case UI_LINKING:   return C_PURPLE;
        case UI_WIFI:
        default:           return C_DIM;
    }
}

void ui_init(void) {
    if (!bsp_lvgl_lock(1000)) return;

    s_scr = lv_obj_create(NULL);
    lv_obj_set_style_bg_color(s_scr, lv_color_hex(C_BG), 0);
    lv_obj_set_style_bg_opa(s_scr, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(s_scr, 0, 0);
    lv_obj_remove_flag(s_scr, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *title = lv_label_create(s_scr);
    lv_obj_set_style_text_font(title, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(title, lv_color_hex(C_TEXT), 0);
    lv_label_set_text(title, "AI PASSPORT");
    lv_obj_set_pos(title, 16, 16);

    s_dot = lv_obj_create(s_scr);
    lv_obj_set_size(s_dot, 8, 8);
    lv_obj_set_style_radius(s_dot, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_border_width(s_dot, 0, 0);
    lv_obj_set_style_bg_color(s_dot, lv_color_hex(C_DIM), 0);
    lv_obj_set_pos(s_dot, 118, 20);

    s_volume_label = lv_label_create(s_scr);
    lv_obj_set_style_text_font(s_volume_label, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_volume_label, lv_color_hex(C_DIM), 0);
    lv_label_set_text(s_volume_label, "VOL 80");
    lv_obj_set_pos(s_volume_label, 156, 16);

    s_battery_label = lv_label_create(s_scr);
    lv_obj_set_style_text_font(s_battery_label, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_battery_label, lv_color_hex(C_DIM), 0);
    lv_label_set_text(s_battery_label, "BAT --");
    lv_obj_set_pos(s_battery_label, 16, 38);

    // 模式徽章
    lv_obj_t *badge = lv_obj_create(s_scr);
    lv_obj_set_size(badge, 64, 22);
    lv_obj_set_pos(badge, 160, 38);
    lv_obj_set_style_radius(badge, 11, 0);
    lv_obj_set_style_bg_color(badge, lv_color_hex(C_PANEL), 0);
    lv_obj_set_style_border_width(badge, 0, 0);
    lv_obj_set_style_pad_all(badge, 0, 0);
    lv_obj_remove_flag(badge, LV_OBJ_FLAG_SCROLLABLE);

    s_mode_label = lv_label_create(badge);
    lv_obj_set_style_text_font(s_mode_label, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_mode_label, lv_color_hex(C_GREEN), 0);
    lv_label_set_text(s_mode_label, "FAST");
    lv_obj_center(s_mode_label);

    // 中央光球
    s_orb_outer = lv_obj_create(s_scr);
    lv_obj_set_size(s_orb_outer, 150, 150);
    lv_obj_set_pos(s_orb_outer, 45, 74);
    lv_obj_set_style_radius(s_orb_outer, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_orb_outer, lv_color_hex(C_PANEL), 0);
    lv_obj_set_style_border_width(s_orb_outer, 3, 0);
    lv_obj_set_style_border_color(s_orb_outer, lv_color_hex(C_DIM), 0);
    lv_obj_remove_flag(s_orb_outer, LV_OBJ_FLAG_SCROLLABLE);

    s_orb_inner = lv_obj_create(s_orb_outer);
    lv_obj_set_size(s_orb_inner, s_inner_size, s_inner_size);
    lv_obj_set_style_radius(s_orb_inner, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_orb_inner, lv_color_hex(C_DIM), 0);
    lv_obj_set_style_bg_opa(s_orb_inner, LV_OPA_40, 0);
    lv_obj_set_style_border_width(s_orb_inner, 0, 0);
    lv_obj_remove_flag(s_orb_inner, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_center(s_orb_inner);

    s_state_label = lv_label_create(s_scr);
    lv_obj_set_style_text_font(s_state_label, &lv_font_montserrat_20, 0);
    lv_obj_set_style_text_color(s_state_label, lv_color_hex(C_TEXT), 0);
    lv_label_set_text(s_state_label, state_text(UI_WIFI));
    lv_obj_set_width(s_state_label, 240);
    lv_obj_set_style_text_align(s_state_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_pos(s_state_label, 0, 238);

    lv_obj_t *track = lv_obj_create(s_scr);
    lv_obj_set_size(track, 180, 4);
    lv_obj_set_pos(track, 30, 272);
    lv_obj_set_style_radius(track, 2, 0);
    lv_obj_set_style_bg_color(track, lv_color_hex(C_PANEL), 0);
    lv_obj_set_style_border_width(track, 0, 0);
    lv_obj_set_style_pad_all(track, 0, 0);
    lv_obj_remove_flag(track, LV_OBJ_FLAG_SCROLLABLE);

    s_level_fill = lv_obj_create(track);
    lv_obj_set_size(s_level_fill, 2, 4);
    lv_obj_set_pos(s_level_fill, 0, 0);
    lv_obj_set_style_radius(s_level_fill, 2, 0);
    lv_obj_set_style_bg_color(s_level_fill, lv_color_hex(C_BLUE), 0);
    lv_obj_set_style_border_width(s_level_fill, 0, 0);
    lv_obj_set_style_pad_all(s_level_fill, 0, 0);
    lv_obj_remove_flag(s_level_fill, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *hint = lv_label_create(s_scr);
    lv_obj_set_style_text_font(hint, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(hint, lv_color_hex(C_DIM), 0);
    lv_label_set_text(hint, "OK:TALK  HOLD OK:MODE\nHOLD UP:WIFI  HOLD DOWN:OFF");
    lv_obj_set_width(hint, 240);
    lv_obj_set_style_text_align(hint, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_pos(hint, 0, 286);

    lv_screen_load(s_scr);
    bsp_lvgl_unlock();
}

void ui_set_state(ui_state_t state) {
    if (state == s_state) return;

    uint32_t color = state_color(state);
    if (!bsp_lvgl_lock(50)) return;
    s_state = state;
    if (s_state_label) {
        lv_label_set_text(s_state_label, state_text(state));
        lv_obj_set_style_text_color(s_state_label, lv_color_hex(color), 0);
    }
    if (s_orb_outer && color != s_accent) {
        s_accent = color;
        lv_obj_set_style_border_color(s_orb_outer, lv_color_hex(color), 0);
        lv_obj_set_style_bg_color(s_orb_inner, lv_color_hex(color), 0);
    }
    if (s_dot) {
        lv_obj_set_style_bg_color(
            s_dot,
            lv_color_hex(state == UI_OFFLINE || state == UI_WIFI ? C_RED : C_GREEN), 0);
    }
    bsp_lvgl_unlock();
}

void ui_set_mode(const char *mode) {
    if (!mode) return;
    if (!bsp_lvgl_lock(50)) return;
    if (s_mode_label) {
        bool agent = strcmp(mode, "agent") == 0;
        lv_label_set_text(s_mode_label, agent ? "AGENT" : "FAST");
        lv_obj_set_style_text_color(
            s_mode_label, lv_color_hex(agent ? C_AMBER : C_GREEN), 0);
    }
    bsp_lvgl_unlock();
}

void ui_set_level(int level) {
    if (level < 0) level = 0;
    if (level > 100) level = 100;
    if (level == s_level) return;
    if (s_level >= 0 && level > s_level - 2 && level < s_level + 2) return;
    s_level = level;

    int size = 96 + level * 44 / 100;
    if (!bsp_lvgl_lock(20)) return;
    if (s_orb_inner && size != s_inner_size) {
        s_inner_size = size;
        lv_obj_set_size(s_orb_inner, size, size);
        lv_obj_center(s_orb_inner);
    }
    if (s_level_fill) {
        int w = level * 180 / 100;
        if (w < 2) w = 2;
        lv_obj_set_size(s_level_fill, w, 4);
    }
    bsp_lvgl_unlock();
}

void ui_set_volume(int volume) {
    if (!bsp_lvgl_lock(50)) return;
    if (s_volume_label) {
        lv_label_set_text_fmt(s_volume_label, "VOL %d", volume);
    }
    bsp_lvgl_unlock();
}

void ui_set_battery(int percent) {
    if (percent > 100) percent = -1;
    if (percent == s_battery) return;
    s_battery = percent;

    if (!bsp_lvgl_lock(50)) return;
    if (s_battery_label) {
        uint32_t color = C_DIM;
        if (percent < 0) {
            lv_label_set_text(s_battery_label, "BAT --");
        } else {
            lv_label_set_text_fmt(s_battery_label, "BAT %d%%", percent);
            color = percent <= 15 ? C_RED : (percent <= 30 ? C_AMBER : C_GREEN);
        }
        lv_obj_set_style_text_color(s_battery_label, lv_color_hex(color), 0);
    }
    bsp_lvgl_unlock();
}
