"""
应用配置和常量
"""
import os
import sys
import json
from pathlib import Path

# ── 路径 ──────────────────────────────────────────
APP_NAME    = "workingAgent"
APP_VERSION = "1.0.0"

# 数据目录（跨平台）
if sys.platform == "win32":
    DATA_ROOT = Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
else:
    DATA_ROOT = Path.home() / ".workingagent"

DATA_ROOT.mkdir(parents=True, exist_ok=True)

CONFIG_FILE      = DATA_ROOT / "config.json"
PERSONALITY_FILE = DATA_ROOT / "personality.json"
DB_FILE          = str(DATA_ROOT / "memory.db")
LOG_FILE         = DATA_ROOT / "workingagent.log"

# ── 默认配置 ──────────────────────────────────────
DEFAULT_CONFIG = {
    "api_key":           "",
    "api_keys":          {},                # 按厂家分别保存的 Key：{provider: key}
    "api_provider":      "deepseek",        # "deepseek" | "ollama" | "custom"
    "ollama_url":        "http://localhost:11434",
    "ollama_model":      "qwen3.8",
    "custom_url":        "http://127.0.0.1:8080/v1",
    "custom_model":      "",
    "hotkey_activate":   "ctrl+shift+space",
    "hotkey_screenshot": "ctrl+shift+s",
    "autostart":         False,
    "tray_minimize":     True,
    "float_opacity":     0.95,
    "theme":             "dark",
    "window_geometry":   None,
    "ocr_language":      "chi_sim+eng",
    "verbose":           True,
    "newsapi_key":       "",     # NewsAPI.org API Key（可选，用于新闻工具）
    # ── 联网搜索（DeepSeek 官方 Search / Fetch）──
    "deepseek_search_enabled": True,   # web_search 优先走 DeepSeek 官方搜索
    "deepseek_search_api_key": "",     # 专用 Key；留空且主模型为 DeepSeek 时复用主 Key
    # ── 主动学习（网页端 / 定时）──
    "learn_enabled":      False,  # 是否启用每天定时学习（重启生效）
    "learn_hour":         8,      # 每天几点学习（0-23）
    "learn_topics":       "AI人工智能\n科技新闻\n世界新闻",  # 学习主题，每行一个
    # ── 多模态模型配置（Vision）──
    "vision_provider":   "",     # 空则自动继承主 LLM，可设 "openai"/"claude"/"gemini"/"qwen"/"zhipu"/"ollama"
    "vision_model":      "",     # 空则用 provider 默认 vision 模型
    "vision_api_key":    "",     # 空则继承主 API Key
    "vision_base_url":   "",     # 自定义 API 地址（一般不用填）
    # ── VRM 虚拟形象模块 ──
    "vrm_enabled":       True,   # 是否启用 VRM 虚拟形象面板
    "vrm_width":         220,    # VRM 面板宽度 (px)
    "vrm_height":        220,    # VRM 面板高度 (px)
    # ── 桌面宠物（素材驱动，独立浮窗）──
    "pet_enabled":       True,   # 是否显示桌面宠物（启动即加载，可在输入框 🐾 按钮关闭）
    "pet_size":          220,    # 窗口边长 (px)：120/160/220/300
    "pet_pos_x":         None,   # 上次位置，None 表示默认右下角
    "pet_pos_y":         None,
    # ── 语音识别（STT）──
    "stt_provider":      "mimo",      # "mimo" | "xunfei" | "whisper_local" | "faster_whisper"
    "stt_language":      "zh",        # 识别语言
    "stt_mimo_model":    "mimo-v2.6-flash",              # 多模态大模型直接听音频
    "stt_mimo_api_key":  "",                             # 留空继承主 LLM / vision key
    "stt_mimo_base_url": "",                             # 留空用 https://api.xiaomimimo.com/v1
    "xunfei_app_id":     "",          # 讯飞开放平台 APPID
    "xunfei_api_key":    "",          # 讯飞 API Key
    "xunfei_api_secret": "",          # 讯飞 API Secret
    "whisper_model":     "base",      # 本地 Whisper 模型：tiny/base/small/medium/large
    # ── 语音合成（TTS）──
    "tts_enabled":       False,       # 桌面端是否启用语音播放
    "tts_provider":      "edge",      # "edge"（微软，免费）| "mimo"（小米，支持唱歌/克隆）
    "tts_voice":         "zh-CN-XiaoxiaoNeural",         # edge 音色
    "tts_rate":          0,                              # edge 语速偏移（-50 ~ +50）
    "tts_mimo_model":    "mimo-v2.5-tts",                # mimo-v2.5-tts / -voicedesign / -voiceclone
    "tts_mimo_voice":    "冰糖",                          # 预置音色：冰糖/茉莉/苏打/白桦/Mia/Chloe/Milo/Dean
    "tts_mimo_style":    "",                             # 自然语言风格指令，如"慵懒，语速慢一点"
    "tts_mimo_sing":     False,                          # 唱歌模式：合成文本开头自动加 (唱歌)
    "tts_mimo_api_key":  "",                             # 留空继承主 LLM / vision key
    "tts_mimo_base_url": "",                             # 留空用 https://api.xiaomimimo.com/v1
    "tts_mimo_sample":   "",                             # 音色复刻样本（mp3/wav 路径）
    # ── 运行模式 ──
    "mode":              "screen",  # "screen"（屏幕模式，SimLife运行） | "hardware"（硬件模式，真实传感器+视觉）
    # ── 传感器模块（Sensor Agent）──
    "sensor_enabled":    False,  # 是否启用传感器模块
    "sensor_mock":       True,   # 模拟模式（无硬件时使用模拟数据）
    "sensor_type":       "robot_dog",  # "robot_dog" | "robot_arm" | "custom"
    "sensor_mqtt_host":  "localhost",
    "sensor_mqtt_port":  1883,
    "sensor_push_interval": 30,  # 推送间隔（秒）
    # ── 思考模式（Thinking Mode）──
    "thinking_mode":      "auto",  # "auto" / "always_on" / "always_off"
    "thinking_effort":    "high", # 思考深度：low/medium/high/max
    "thinking_budget":    8000,   # 思考 token 预算（Claude/Gemini/通义/智谱）
    # ── 企业微信机器人 ──
    "wecom_bot_id":       "",
    "wecom_bot_secret":   "",
    "wecom_voice_enable": False,  # 回复时附带语音（TTS → AMR）
    "wecom_voice_emotion": 0.8,   # 情绪强度达到该值才主动发语音（0~1）
    # ── 飞书机器人 ──
    "lark_app_id":        "",
    "lark_app_secret":    "",
    # ── QQ 机器人（OneBot 11 / NapCat）──
    "qq_enable":          False,                        # 是否启用
    "qq_ws_url":          "ws://127.0.0.1:3001",        # NapCat 的 WebSocket 服务器地址
    "qq_access_token":    "",                            # OneBot 鉴权 Token（可空）
    "qq_allowed_uids":    "",                            # QQ 号白名单（逗号分隔，空=不响应任何人）
    "qq_group_whitelist": "",                            # 群号白名单（逗号分隔，空=不接受群聊）
    "qq_show_thinking":   True,                          # 收到消息先发"正在思考…"
    "qq_reply_length":    "normal",                      # 回复长度：short / normal / long
    "qq_split_long":      True,                          # 长回复拆成多条发送
    "qq_voice_enable":    False,                         # 是否允许发语音
    "qq_voice_emotion":   0.7,                           # 情绪强度达到该值才主动发语音（0~1）
    "qq_voice_cooldown":  600,                           # 同一人语音冷却（秒）
    "qq_voice_group":     False,                         # 群聊里是否也发语音
    # ── QQ 官方机器人（QQ 开放平台 v2，WebSocket 长连接，无反外挂风险）──
    "qq_official_enable":  False,                        # 是否启用官方 QQ 机器人通道
    "qq_official_appid":   "",                           # 机器人 AppID
    "qq_official_secret":  "",                           # 机器人 AppSecret
    "qq_official_sandbox": False,                        # 是否使用沙箱环境
    # ── 内嵌可见浏览器（CDP 同源驱动）──
    "use_embedded_browser":  False,   # 开启后主程序内嵌浏览器 Tab，AI 通过 CDP 操作同一页面（保留登录态）
    "embedded_browser_port": 9222,    # QtWebEngine CDP 调试端口
    # ── 记忆联想增强（检索时相似记忆联想）──
    "assoc_enable":       True,   # 联想总开关：false 则恢复纯原检索
    "assoc_temp":         0.15,   # 联想温度：越小越精/越少，越大越多但杂
    "assoc_k":            3,      # 每次最多联想条数（封顶，防命中率爆炸）
    "edge_sim_threshold": 0.8,    # 标签相似度建边阈值：≥此值两个标签视为同一实体并连边
    # ── 高风险工具授权等级 ──
    # strict=每次确认 / smart=只读命令自动放行（默认）/ full=全部自动放行
    "tool_permission_level": "smart",
    # ── 外部编码智能体（Qoder CLI）──
    "qoder_cli_path":       "qoder",        # 可执行文件路径，默认从 PATH 找
    "qoder_token":          "",             # PAT，留空复用本机 qoder login
    "qoder_default_repo":   "",             # 默认仓库目录，留空自动使用 workspace/default
    "qoder_permission_mode": "auto",  # default/accept_edits/auto/bypass_permissions
    "qoder_model":          "",             # 留空用账号默认模型；填 -m 的模型名
    "qoder_max_turns":      20,             # 单次最大轮数
    "qoder_timeout":        900,            # 超时秒数
}


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            # utf-8-sig：兼容记事本等编辑器保存时写入的 BOM，避免解析失败静默回退到默认配置
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            cfg = DEFAULT_CONFIG.copy()
            cfg.update(saved)
            cfg["api_keys"] = dict(cfg.get("api_keys") or {})
            # 迁移旧配置：只有单个 api_key 时，归到当前厂家
            _prov = str(cfg.get("api_provider") or "deepseek")
            if cfg.get("api_key") and not cfg["api_keys"].get(_prov):
                cfg["api_keys"][_prov] = cfg["api_key"]
            return cfg
        except Exception as e:
            print(f"[配置] 读取失败（已回退默认配置）: {e}")
    cfg = DEFAULT_CONFIG.copy()
    cfg["api_keys"] = {}
    return cfg


def save_config(cfg: dict):
    CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


# ── 样式表 ────────────────────────────────────────
DARK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #0d1117;
    color: #e6edf3;
    font-family: 'Segoe UI', 'Microsoft YaHei', system-ui;
    font-size: 13px;
}
QSplitter::handle { background: #21262d; width: 1px; }

/* 输入框 */
QLineEdit, QTextEdit, QPlainTextEdit {
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 7px 10px;
    color: #e6edf3;
    selection-background-color: #1f6feb;
}
QLineEdit:focus, QTextEdit:focus { border-color: #58a6ff; }

/* 按钮 */
QPushButton {
    background: #21262d;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 7px 16px;
    color: #e6edf3;
    font-weight: 600;
}
QPushButton:hover  { background: #30363d; border-color: #58a6ff; }
QPushButton:pressed { background: #161b22; }
QPushButton#btn_primary {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
        stop:0 #1f6feb, stop:1 #7c3aed);
    border: none; color: white;
}
QPushButton#btn_primary:hover { opacity: 0.9; }
QPushButton#btn_danger {
    background: #da3633; border: none; color: white;
}

/* 列表 / 树 */
QListWidget, QTreeWidget {
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 6px;
    outline: none;
}
QListWidget::item { padding: 6px 10px; border-radius: 4px; }
QListWidget::item:selected { background: #1f6feb; }
QListWidget::item:hover    { background: #21262d; }

/* 滚动条 */
QScrollBar:vertical {
    width: 6px; background: transparent;
}
QScrollBar::handle:vertical {
    background: #30363d; border-radius: 3px; min-height: 20px;
}
QScrollBar::handle:vertical:hover { background: #58a6ff; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }

/* 标签页 */
QTabWidget::pane { border: 1px solid #30363d; border-radius: 6px; }
QTabBar::tab {
    background: #161b22; border: 1px solid #30363d;
    padding: 7px 16px; margin-right: 2px; border-radius: 4px 4px 0 0;
}
QTabBar::tab:selected { background: #21262d; border-bottom-color: #21262d; color: #58a6ff; }
QTabBar::tab:hover    { background: #21262d; }

/* 滑块 */
QSlider::groove:horizontal { height: 4px; background: #30363d; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -5px 0;
    background: #58a6ff; border-radius: 7px;
}

/* 复选框 */
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #30363d; border-radius: 3px; }
QCheckBox::indicator:checked { background: #1f6feb; border-color: #1f6feb; }

/* 分组框 */
QGroupBox {
    border: 1px solid #30363d; border-radius: 8px;
    margin-top: 10px; padding-top: 8px;
    font-weight: 600;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; color: #58a6ff; }

/* 状态栏 */
QStatusBar { background: #161b22; border-top: 1px solid #30363d; color: #8b949e; }

/* 工具提示 */
QToolTip { background: #21262d; border: 1px solid #58a6ff; color: #e6edf3; padding: 4px 8px; }

/* 菜单 */
QMenu { background: #161b22; border: 1px solid #30363d; border-radius: 6px; }
QMenu::item { padding: 6px 20px; }
QMenu::item:selected { background: #1f6feb; }
QMenu::separator { background: #30363d; height: 1px; margin: 4px 0; }
"""


# ── 浅色（白色主题）── 与 DARK_QSS 的 selector 逐一对应 ──
LIGHT_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #eef1f5;
    color: #24292f;
    font-family: 'Segoe UI', 'Microsoft YaHei', system-ui;
    font-size: 13px;
}
QSplitter::handle { background: #d6dbe1; width: 1px; }

/* 输入框 */
QLineEdit, QTextEdit, QPlainTextEdit {
    background: #ffffff;
    border: 1px solid #d6dbe1;
    border-radius: 6px;
    padding: 7px 10px;
    color: #1f2328;
    selection-background-color: #1f6feb;
}
QLineEdit:focus, QTextEdit:focus { border-color: #0969da; }

/* 按钮 */
QPushButton {
    background: #e2e6ec;
    border: 1px solid #d6dbe1;
    border-radius: 6px;
    padding: 7px 16px;
    color: #1f2328;
    font-weight: 600;
}
QPushButton:hover  { background: #dfe4e9; border-color: #0969da; }
QPushButton:pressed { background: #ffffff; }
QPushButton#btn_primary {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
        stop:0 #1f6feb, stop:1 #7c3aed);
    border: none; color: white;
}
QPushButton#btn_primary:hover { opacity: 0.9; }
QPushButton#btn_danger {
    background: #cf222e; border: none; color: white;
}

/* 列表 / 树 */
QListWidget, QTreeWidget {
    background: #ffffff;
    border: 1px solid #d6dbe1;
    border-radius: 6px;
    outline: none;
}
QListWidget::item { padding: 6px 10px; border-radius: 4px; }
QListWidget::item:selected { background: #1f6feb; color: white; }
QListWidget::item:hover    { background: #e2e6ec; }

/* 滚动条 */
QScrollBar:vertical {
    width: 6px; background: transparent;
}
QScrollBar::handle:vertical {
    background: #c8cdd3; border-radius: 3px; min-height: 20px;
}
QScrollBar::handle:vertical:hover { background: #0969da; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }

/* 标签页 */
QTabWidget::pane { border: 1px solid #d6dbe1; border-radius: 6px; }
QTabBar::tab {
    background: #ffffff; border: 1px solid #d6dbe1;
    padding: 7px 16px; margin-right: 2px; border-radius: 4px 4px 0 0;
}
QTabBar::tab:selected { background: #e2e6ec; border-bottom-color: #e2e6ec; color: #0969da; }
QTabBar::tab:hover    { background: #e2e6ec; }

/* 滑块 */
QSlider::groove:horizontal { height: 4px; background: #d6dbe1; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -5px 0;
    background: #0969da; border-radius: 7px;
}

/* 复选框 */
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #d6dbe1; border-radius: 3px; }
QCheckBox::indicator:checked { background: #1f6feb; border-color: #1f6feb; }

/* 分组框 */
QGroupBox {
    border: 1px solid #d6dbe1; border-radius: 8px;
    margin-top: 10px; padding-top: 8px;
    font-weight: 600;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; color: #0969da; }

/* 状态栏 */
QStatusBar { background: #ffffff; border-top: 1px solid #d6dbe1; color: #69717b; }

/* 工具提示 */
QToolTip { background: #e2e6ec; border: 1px solid #0969da; color: #1f2328; padding: 4px 8px; }

/* 菜单 */
QMenu { background: #ffffff; border: 1px solid #d6dbe1; border-radius: 6px; }
QMenu::item { padding: 6px 20px; }
QMenu::item:selected { background: #1f6feb; color: white; }
QMenu::separator { background: #d6dbe1; height: 1px; margin: 4px 0; }
"""


def get_qss(theme: str = "dark") -> str:
    """按主题返回对应样式表：'dark' 深色 | 'light' 浅色（默认深色）"""
    return LIGHT_QSS if theme == "light" else DARK_QSS
