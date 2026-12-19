"""
AGI 桌面应用 - 合并版主入口
所有模块自包含，无外部项目依赖
"""

import sys
import os
import json
import random
import time
import threading
from pathlib import Path
from datetime import datetime

# 把项目根目录加入路径（确保 engine / ui / desktop 都能找到）
APP_DIR = Path(__file__).parent
sys.path.insert(0, str(APP_DIR))

from engine import applog
applog.install()

from engine.multiseg import multiseg   # 多段输入缓冲（共享单例：桌面多窗口共用）


def _default_font():
    """Pick a reasonable default font based on platform"""
    if sys.platform == "win32":
        return "Microsoft YaHei UI"
    elif sys.platform == "darwin":
        return "PingFang SC"
    else:
        return "Noto Sans CJK SC"


def _install_quiet_font_handler():
    """过滤 Qt 无害的字体告警：'QFont::setPointSize: Point size <= 0 (-1)'
    这是 Qt 内部把未指定(-1)字号套到控件时的框架级日志，纯噪音、无功能影响。
    仅吞这一条，其它 Qt 消息照常原样输出。须在 setFont/setStyleSheet 之前安装。"""
    from PyQt6.QtCore import qInstallMessageHandler

    def _handler(msg_type, context, message):
        # 非目标消息原样转发回 stderr，避免吞掉真正的错误
        if "QFont::setPointSize: Point size <= 0" not in message:
            import sys
            print(message, file=sys.stderr)

    qInstallMessageHandler(_handler)


# 导入核心 Qt 模块（这里报错说明 PyQt6 没有安装）
try:
    from PyQt6.QtCore    import Qt, QObject, QThread, pyqtSignal, QTimer
    from PyQt6.QtWidgets import QApplication, QMessageBox, QSplashScreen
    from PyQt6.QtGui     import QFont, QPixmap, QPainter, QColor
except ImportError as e:
    print(f"[致命错误] PyQt6 未安装: {e}")
    print("请运行：pip install PyQt6")
    input("按回车退出…")
    sys.exit(1)

# 导入应用模块（这里报错说明项目文件有问题）
try:
    from desktop.config  import (APP_NAME, APP_VERSION, load_config, save_config,
                                 get_qss, DB_FILE, LOG_FILE)
    from desktop.theme   import install_shim as theme_install_shim
    from desktop.system  import SystemTray, GlobalHotkey, AutoStart
    from desktop.screenshot import ScreenshotSelector, OCRThread
    from ui.main_window  import MainWindow, AGIWorker
    from ui.float_window import FloatingWindow
except Exception as e:
    import traceback
    err = traceback.format_exc()
    print(f"[启动错误] 模块加载失败:\n{err}")
    # 尝试弹窗
    try:
        _app = QApplication(sys.argv)
        msg = QMessageBox()
        msg.setIcon(QMessageBox.Icon.Critical)
        msg.setWindowTitle("模块加载失败")
        msg.setText(f"<b>启动失败：</b><br>{str(e)}")
        msg.setDetailedText(err)
        msg.exec()
    except Exception:
        input("按回车退出…")
    sys.exit(1)


def _install_exception_guard():
    """未捕获异常兜底：写日志 + 保留界面，避免 PyQt6 槽函数异常导致整个程序闪退"""
    import traceback

    def _log(t, v, tb):
        text = "".join(traceback.format_exception(t, v, tb))
        print(f"[未捕获异常]\n{text}", flush=True)
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}\n")
        except Exception:
            pass

    # sys.excepthook 非默认时 PyQt6 不会 abort 进程
    sys.excepthook = _log
    threading.excepthook = lambda args: _log(
        args.exc_type, args.exc_value, args.exc_traceback)


# ── 情绪 → emoji 前缀映射（方案 D）─────────────────
EMOJI_MAP = {
    "joy":       "😊", "happy":     "😊",
    "sadness":   "😔", "sad":       "😔",
    "anger":     "😤", "angry":     "😤",
    "fear":      "😨", "scared":    "😨",
    "surprise":  "😲", "surprised": "😲",
    "curious":   "🤔", "nostalgic": "😌",
    "trust":     "🤝", "neutral":   "",
    "calm":      "😌", "excited":   "🤩",
    "confused":  "😕", "bored":     "😑",
    "anxious":   "😰", "love":      "🥰",
    "gratitude": "🙏", "pride":     "😄",
    "shame":     "😳", "disgust":   "🤢",
}


def _emotion_emoji(emotion: dict) -> str:
    """根据情绪字典返回 emoji 前缀"""
    if not emotion:
        return ""
    primary = emotion.get("primary", "neutral")
    intensity = emotion.get("intensity", 0)
    emoji = EMOJI_MAP.get(primary, "")
    if emoji and intensity < 0.3:
        return ""
    return emoji


# ── 启动闪屏 ─────────────────────────────────────
def make_splash() -> QSplashScreen:
    px = QPixmap(480, 280)
    px.fill(QColor("#0d1117"))
    p = QPainter(px)
    p.setPen(QColor("#58a6ff"))
    p.setFont(QFont(_default_font(), 36, QFont.Weight.Bold))
    p.drawText(px.rect(), Qt.AlignmentFlag.AlignCenter, "🧠 AGI")
    p.setPen(QColor("#8b949e"))
    p.setFont(QFont(_default_font(), 13))
    from PyQt6.QtCore import QRect
    p.drawText(
        QRect(0, 170, 480, 40),
        Qt.AlignmentFlag.AlignCenter,
        "认知模拟系统 · 初始化中…"
    )
    p.setPen(QColor("#30363d"))
    p.drawRect(0, 0, 479, 279)
    p.end()
    splash = QSplashScreen(px)
    splash.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    return splash


# ── SimLife 后端（全进程只启动一次）──────────────────
_simlife_backend_started = False


def _simlife_port_in_use(host: str = "127.0.0.1", port: int = 8769) -> bool:
    """检查 SimLife 端口是否已有服务在监听（桌面端与网页服务可能同时运行）"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def _start_simlife_backend():
    """启动 SimLife 后端服务。引擎重载或另一实例已启动时复用现有服务，避免 8769 冲突"""
    global _simlife_backend_started
    if _simlife_backend_started:
        return
    if _simlife_port_in_use("127.0.0.1", 8769):
        print("[SimLife] 端口 8769 已有后端在运行，复用现有服务")
        _simlife_backend_started = True
        return
    try:
        from simlife.backend.main import app as simlife_app
        import uvicorn as _uvicorn

        def _run_simlife():
            try:
                _uvicorn.run(simlife_app, host="127.0.0.1", port=8769,
                             log_level="warning", access_log=False)
            except SystemExit:
                print("[SimLife] 后端启动中止（端口 8769 可能被占用），将复用已有服务或回退文件模式")
            except Exception as e:
                print(f"[SimLife] 后端运行失败（{e}），将回退到文件读取模式")

        threading.Thread(target=_run_simlife, daemon=True,
                         name="simlife-backend").start()
        _simlife_backend_started = True
    except Exception as e:
        print(f"[SimLife] 后端自动启动失败（{e}），将回退到文件读取模式")


# ── AGI 核心异步加载线程 ─────────────────────────
class EngineLoader(QThread):
    """
    在后台线程初始化 AGI 核心
    界面先显示，核心加载完再激活
    """
    ready  = pyqtSignal(object)   # 加载成功，返回 agent
    failed = pyqtSignal(str)      # 加载失败，返回错误信息

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg

    def run(self):
        try:
            # 数据库保护层：完整性检查 + 备份 + WAL + 迁移
            from engine.db_guard import init_guard
            init_guard(DB_FILE)

            from engine.models         import PersonalityCore
            from engine.memory         import MemoryStore
            from engine.memory_manager import HierarchicalMemoryManager
            from engine.association    import MemoryAssociationNetwork
            from engine.llm_client     import create_client
            from engine.executor       import BLayerExecutor
            from engine.skill_lib      import SkillStore
            from engine.agent          import ConsciousnessAgent
            from engine.user_profile   import UserProfileManager
            from engine.learner        import GrowthEngine, FormedCognitionStore
            from engine.auth           import AuthManager
            from desktop.config        import PERSONALITY_FILE

            # 人格
            if Path(PERSONALITY_FILE).exists():
                with open(PERSONALITY_FILE, encoding="utf-8") as f:
                    personality = PersonalityCore.from_dict(json.load(f))
            else:
                personality = PersonalityCore(
                    name="工作助手", worldview="把每一件活认真干完，靠谱交付"
                )

            # LLM 客户端
            provider = self.cfg.get("api_provider", "deepseek")
            llm = create_client(
                api_key      = self.cfg.get("api_key", "") or os.environ.get("DEEPSEEK_API_KEY", ""),
                provider     = provider,
                model        = self.cfg.get("llm_model", None),
                ollama_model = self.cfg.get("ollama_model", "qwen3.8"),
                ollama_url   = self.cfg.get("ollama_url", "http://localhost:11434"),
                custom_url   = self.cfg.get("custom_url", "http://127.0.0.1:8080/v1"),
                custom_model = self.cfg.get("custom_model", ""),
            )

            # 语言设置
            try:
                from engine.i18n import set_language
                set_language(self.cfg.get("language", "zh"))
            except Exception:
                pass

            # 记忆 + 关联网络
            store  = MemoryStore(DB_FILE)
            net    = MemoryAssociationNetwork(DB_FILE)
            memory = HierarchicalMemoryManager(store, net, llm_client=llm)

            executor = BLayerExecutor(
                llm_client=llm,
                confirm_callback=None,  # 由主程序在运行时注入
                max_tool_steps=8,
                verbose=True
            )

            # 桌面端兜底确认：QQ / 飞书 / 网页等非 GUI 线程也走网页弹窗，
            # 90 秒未确认自动拒绝；GUI 自己的对话仍由 Qt 弹窗覆盖
            try:
                from hardware.web_confirm import request_confirm
                executor.confirm = lambda tool_name, params: request_confirm(
                    tool_name, params, timeout=90)
            except Exception as e:
                print(f"[WebConfirm] 高风险确认注入失败: {e}")

            # 用户画像（与记忆数据库共用同一个文件）
            user_profile = UserProfileManager(DB_FILE)

            # 成长引擎（经历认知 + 人格漂移 + 主动学习）
            growth = GrowthEngine(
                db_path=DB_FILE,
                personality_file=str(PERSONALITY_FILE),
                llm_client=llm
            )
            cognition = FormedCognitionStore(DB_FILE)

            # 定时主动学习（网页端「学习」页开关，重启生效）
            try:
                if self.cfg.get("learn_enabled"):
                    _topics = [t.strip() for t in
                               str(self.cfg.get("learn_topics", "")).splitlines()
                               if t.strip()] or None
                    _hour = max(0, min(23, int(self.cfg.get("learn_hour", 8))))
                    growth.start_daily_learning(topics=_topics, hour=_hour)
                    print(f"[学习] 已启用定时学习：每天 {_hour:02d}:00")
            except Exception as e:
                print(f"[学习] 定时学习启动失败: {e}")

            # 身份验证管理器
            auth = AuthManager(DB_FILE)

            # ── 运行模式分支 ──
            run_mode = self.cfg.get("mode", "screen")
            simlife_client = None
            hardware_bridge = None

            if run_mode == "hardware":
                # ── 硬件模式：启动传感器+视觉，暂停 SimLife ──
                print(f"[模式] 硬件模式（hardware）")

                try:
                    from hardware.bridge import Bridge
                    hardware_bridge = Bridge()
                    print("[硬件] Bridge 桥接层已初始化")
                except Exception as e:
                    print(f"[硬件] Bridge 初始化失败: {e}")

                try:
                    from hardware.vision_pipeline import VisionPipeline
                    _vp = VisionPipeline()
                    # _vp.run_once(force=True)  # 跳过，避免 HACamera RTSP 阻塞启动
                    print("[硬件] 视觉流水线已初始化")
                except Exception as e:
                    print(f"[硬件] 视觉流水线初始化失败: {e}")

                # SimLife 仍然初始化（保留人格底色），但暂停 tick
                try:
                    from engine.simlife_client import SimLifeClient
                    _sl = SimLifeClient()
                    if _sl.is_available():
                        simlife_client = _sl
                        _sl.pause()
                        print("[SimLife] 已暂停（硬件模式下不再推进）")
                except Exception as e:
                    print(f"[SimLife] 暂停失败（{e}），不影响硬件模式运行")

                # SimLife 后端仍然启动（pause API 需要后端运行）
                _start_simlife_backend()

            else:
                # ── 屏幕模式：SimLife 正常运行，无硬件 ──
                print(f"[模式] 屏幕模式（screen）")

                # 尝试初始化 Bridge（如果 HA 摄像头可用，也能注入视觉记忆）
                try:
                    from hardware.bridge import Bridge
                    hardware_bridge = Bridge()
                    print("[硬件] Bridge 桥接层已初始化（视觉记忆可用）")
                except Exception as e:
                    print(f"[硬件] Bridge 未初始化（{e}），视觉记忆不可用")

                # 视觉流水线独立初始化（不依赖 Bridge）
                try:
                    from hardware.vision_pipeline import VisionPipeline
                    _vp = VisionPipeline()
                    # _vp.run_once(force=True)  # 跳过，避免 HACamera RTSP 阻塞启动
                    print("[硬件] 视觉流水线已初始化")
                except Exception as e:
                    print(f"[硬件] 视觉流水线初始化失败: {e}")

                try:
                    from engine.simlife_client import SimLifeClient
                    _sl = SimLifeClient()
                    if _sl.is_available():
                        simlife_client = _sl
                        print("[SimLife] 生活状态模块已连接")
                except Exception as e:
                    print(f"[SimLife] 未启用（{e}）")

                _start_simlife_backend()

                if not simlife_client or not simlife_client.is_available():
                    print()
                    print("=" * 56)
                    print("  [SimLife] 生活模拟模块尚未初始化")
                    print("  请在浏览器中打开 http://127.0.0.1:8769")
                    print("  填写基本信息后点击「开始生成」即可")
                    print("  初始化后重启本程序即可生效")
                    print("=" * 56)
                    print()

            agent = ConsciousnessAgent(
                personality=personality,
                memory_manager=memory,
                b_layer_executor=executor,
                user_profile=user_profile,
                growth_engine=growth,
                cognition_store=cognition,
                auth_manager=auth,
                simlife_client=simlife_client,
                hardware_bridge=hardware_bridge,
                skill_store=SkillStore(DB_FILE),
                verbose=True
            )
            self.ready.emit(agent)

        except Exception as e:
            import traceback
            self.failed.emit(f"{e}\n\n{traceback.format_exc()}")


# ── 主控制器 ─────────────────────────────────────
class TimedMsgBridge(QObject):
    """跨线程信号桥：定时任务消息 → 主线程 UI"""
    signal = pyqtSignal(str)


class AGIApp:

    def __init__(self):
        # ── 内嵌可见浏览器：QApplication 创建前开启 CDP 调试端口（QtWebEngine 要求）──
        try:
            _cfg = load_config()
            if _cfg.get("use_embedded_browser", False):
                os.environ["QTWEBENGINE_REMOTE_DEBUGGING"] = str(
                    _cfg.get("embedded_browser_port", 9222))
        except Exception:
            pass
        self.app = QApplication(sys.argv)
        _install_exception_guard()      # 兜底：槽函数异常不再导致闪退
        _install_quiet_font_handler()   # 先压掉 QFont setPointSize(-1) 噪音
        self.app.setApplicationName(APP_NAME)
        self.app.setApplicationVersion(APP_VERSION)
        self.app.setQuitOnLastWindowClosed(False)
        self.app.setFont(QFont(_default_font(), 9))

        self.cfg    = load_config()
        theme_install_shim(self.cfg.get("theme", "dark"))
        self.app.setStyleSheet(get_qss(self.cfg.get("theme", "dark")))
        self.agent  = None
        self._float_worker = None
        self._ocr_thread   = None
        self._screenshot_selector = None

        # ── 闪屏 ──────────────────────────────────
        self.splash = make_splash()
        self.splash.show()
        self.app.processEvents()

        # ── 界面（先建好，核心后台加载）──────────
        self.main_win  = MainWindow(agent=None, db_file=DB_FILE)
        self.float_win = FloatingWindow(
            opacity=self.cfg.get("float_opacity", 0.95)
        )
        self.tray   = SystemTray()
        self.hotkey = GlobalHotkey()

        # ── 主动发言状态（全局，主窗口/悬浮窗共享）────────
        self._last_chat_time = time.time()
        self._proactive_wait_minutes = None
        self._proactive_scheduled_at = None
        self._pending_proactive_msg = None   # 最近一条待关联的主动发言

        # ── 定时任务消息桥（后台线程 → 主线程 UI）────────
        self._timed_bridge = TimedMsgBridge()
        self._timed_bridge.signal.connect(self._show_timed_in_ui)

        # ── 图片生成状态（每 ~3 小时主动生成一张图）──────
        self._last_image_time = time.time()      # 上次生成图片的时间
        self._image_gen_interval = None           # 随机间隔（2.5~3.5 小时）
        self._image_gen_count_today = 0
        self._image_gen_date = datetime.now().date()

        self._connect_signals()
        self._register_hotkeys()

        # ── 空闲检测定时器（全局，不依赖悬浮窗）────────
        self._idle_timer = QTimer()
        self._idle_timer.timeout.connect(self._check_proactive)
        self._idle_timer.start(60_000)  # 每 60 秒检查一次

        # ── 桌面心跳（后台服务据此避让，避免两边重复发言）──
        from engine import proactive
        proactive.touch_desktop_heartbeat()
        self._heartbeat_timer = QTimer()
        self._heartbeat_timer.timeout.connect(proactive.touch_desktop_heartbeat)
        self._heartbeat_timer.start(30_000)
        self.app.aboutToQuit.connect(proactive.clear_desktop_heartbeat)

        # ── 图片生成定时器（每 5 分钟检查一次）──────────
        self._image_timer = QTimer()
        self._image_timer.timeout.connect(self._check_image_gen)
        self._image_timer.start(5 * 60_000)

        # ── 后台加载引擎 ─────────────────────────
        self.splash.showMessage(
            "  正在初始化 AGI 核心…",
            Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft,
            QColor("#58a6ff")
        )
        self._loader = EngineLoader(self.cfg)
        self._loader.ready.connect(self._on_engine_ready)
        self._loader.failed.connect(self._on_engine_failed)
        self._loader.start()

    # ── 引擎加载回调 ────────────────────────────
    def _on_engine_ready(self, agent):
        """槽函数兜底：这里任何异常都不允许把整个程序带崩"""
        try:
            self._apply_engine(agent)
        except Exception as e:
            import traceback
            print(f"[引擎] 就绪回调异常: {e}\n{traceback.format_exc()}")

    def _apply_engine(self, agent):
        self.agent = agent
        self.main_win.agent = agent
        self.float_win.agent = agent

        # 启动飞书机器人（长连接，后台线程）
        if not getattr(self, "_lark_started", False):
            self._lark_started = True
            try:
                from lark_bot import LarkBot
                threading.Thread(target=LarkBot(agent).start, daemon=True).start()
                print("[LarkBot] 飞书机器人已在后台启动")
            except ImportError:
                print("[LarkBot] lark-oapi 未安装，运行: pip install lark-oapi>=1.6.5")
            except Exception as e:
                print(f"[LarkBot] 启动失败（{e}），飞书不可用")

        if hasattr(agent, 'bridge') and agent.bridge:
            agent.bridge._agent_callback = agent.process
            print("[硬件] Bridge 回调已绑定 agent.process")

        if hasattr(agent, 'simlife') and agent.simlife:
            self.float_win.simlife_client = agent.simlife
            # SimLife 状态刷新定时器（每 30 秒）——引擎重载时不重复创建
            if getattr(self, "_simlife_timer", None) is None:
                self._simlife_timer = QTimer()
                self._simlife_timer.timeout.connect(self._refresh_simlife_float)
                self._simlife_timer.start(30_000)
                print("[SimLife] 悬浮窗状态面板已启用")

        # 把 LLM 客户端共享给编程智能体页
        self.main_win.coder_page.set_llm(agent.b.llm)

        # 启动记忆衰减定时器（每2小时衰减一次）——引擎重载时不重复创建
        if getattr(self, "_decay_timer", None) is None:
            self._decay_timer = QTimer()
            self._decay_timer.timeout.connect(self._apply_memory_decay)
            self._decay_timer.start(2 * 60 * 60 * 1000)   # 2小时

        self.splash.finish(self.main_win)
        self.tray.notify(APP_NAME, "AGI 核心就绪 ✅")

        from engine.memory import MemoryStore, _embedding_mode
        stats = MemoryStore(DB_FILE).get_stats()
        print(f"[就绪] 角色：{agent.personality.name}")
        print(f"[就绪] 记忆库：{stats['total']} 条")
        print(f"[就绪] 向量模式：{_embedding_mode}")

        # 启动身份验证（后台线程，不阻塞界面）——只在首次加载时启动
        if agent.auth and not getattr(self, "_auth_started", False):
            self._auth_started = True
            self.main_win.start_auth_verification(agent.auth)

        # QQ 机器人（OneBot 11 / NapCat）：只启动一次，引擎重载时仅更新 agent 引用
        try:
            if getattr(self, "_qq_bot", None) is None:
                from qq_bot import start_qq_bot
                self._qq_bot = start_qq_bot(agent, self.cfg)
            else:
                self._qq_bot.set_agent(agent)
        except Exception as e:
            print(f"[QQBot] 挂载失败: {e}")

        # QQ 官方机器人（开放平台 v2）：与 NapCat 通道并存
        try:
            if getattr(self, "_qq_official_bot", None) is None:
                from qq_official_bot import start_qq_official_bot
                self._qq_official_bot = start_qq_official_bot(agent, self.cfg)
            elif self._qq_official_bot is not None:
                self._qq_official_bot.set_agent(agent)
        except Exception as e:
            print(f"[QQOfficial] 挂载失败: {e}")

        # 一次性服务（Web/聊天/调度器）：引擎重载时不能重复启动，
        # 否则端口被占用、定时器叠加，容易引发崩溃
        if getattr(self, "_services_started", False):
            return
        self._services_started = True

        # 启动手机端 Web 服务（共享同一个 agent 实例）
        try:
            from server import start_server
            start_server(agent=agent, auth_manager=agent.auth)
        except ImportError as e:
            print(f"[手机端] Web 服务未启动（缺少依赖）：{e}")

        # 启动 WebSocket 网页聊天（端口 18767）
        try:
            import web_server as _ws
            _ws.start_web_chat(agent, agent.auth, host="0.0.0.0", port=18767)
            print("[WebChat] 网页聊天已启动 → http://localhost:18767")
        except Exception as e:
            print(f"[WebChat] 启动失败: {e}")

        # 启动 AI Passport 实体语音入口（端口 18768）
        try:
            from hardware.passport_server import start_passport_server
            start_passport_server(agent, port=18768)
            print("[Passport] 实体语音入口已启动（端口 18768）")
        except Exception as e:
            print(f"[Passport] 启动失败: {e}")

        # 启动定时任务调度器
        try:
            from engine.task_scheduler import init_scheduler
            self._task_scheduler = init_scheduler(on_trigger=self._on_timed_task_trigger)
            result = self._task_scheduler.catchup_overdue()
            if result["catchup"] > 0 or result["expired"] > 0:
                print(f"[定时任务] 开机补执行: {result['catchup']}个, 过期丢弃: {result['expired']}个")
            self._task_scheduler.start()
            print("[定时任务] 调度器已启动（智能等待模式）")
        except Exception as e:
            print(f"[定时任务] 调度器启动失败: {e}")

    def _apply_memory_decay(self):
        """定时记忆衰减"""
        try:
            from engine.memory import MemoryStore
            store = MemoryStore(DB_FILE)
            store.apply_decay(decay_rate=0.995)
            print("[记忆衰减] 已执行")
        except Exception as e:
            print(f"[记忆衰减] 失败: {e}")

    def _on_timed_task_trigger(self, task: dict):
        """定时任务到期回调 — 在主线程中执行 UI 操作"""
        action = task.get("action", "speak")
        content = task.get("content", "")
        params = task.get("action_params", {})

        if action == "speak":
            message = params.get("message", content)
            print(f"[定时任务] 主动说话: {message[:50]}")
            self._deliver_timed_message(message, content)
        elif action == "tool":
            tool_name = params.get("tool_name", "")
            tool_params = params.get("tool_params", {})
            print(f"[定时任务] 执行工具: {tool_name}")
            try:
                from engine.tools import execute_tool
                result = execute_tool(tool_name, tool_params)
                print(f"[定时任务] 工具结果: {result}")
                if result.get("ok"):
                    msg = result.get("message", f"{tool_name} 执行成功")
                    self._deliver_timed_message(f"（定时任务）{msg}", content)
                    # 窗口不可见时，把工具产出的图片/文件一并转发
                    if not self.main_win.isVisible() and not self.float_win.isVisible():
                        from engine import proactive
                        arts = proactive.extract_artifacts(result)
                        if arts:
                            self._forward_media_to_channels("", arts)
            except Exception as e:
                print(f"[定时任务] 工具执行失败: {e}")

    def _deliver_timed_message(self, message: str, task_content: str):
        """将定时任务消息推送到 UI（通过 pyqtSignal 跨线程安全）"""
        self._last_chat_time = time.time()
        self._pending_proactive_msg = message

        if self.agent:
            self.agent.append_to_history("assistant", f"[定时提醒]{message}")
            self.agent._proactive_context = f"定时任务触发：{task_content}"

        self._timed_bridge.signal.emit(message)

    def _show_timed_in_ui(self, message: str):
        """在主线程中将定时消息显示到可见窗口"""
        if self.float_win.isVisible():
            self.float_win.add_message(message, is_user=False, is_proactive=True)
            if not self.float_win._expanded:
                self.float_win._expand()
        elif self.main_win.isVisible():
            self.main_win.chat_page.add_ai_message(
                message, meta={"proactive": True}
            )
        else:
            self.tray.notify("⏰ 定时提醒", message)
            self._forward_to_channels(message, "timed")

    def _refresh_simlife_float(self):
        """定时刷新悬浮窗 SimLife 状态面板"""
        if self.float_win.isVisible():
            self.float_win.refresh_simlife_state()

    # ── 全局主动发言（主窗口/悬浮窗共享）────────────────
    def _is_simlife_sleeping(self) -> bool:
        """检查 SimLife 角色是否在睡觉（凌晨或 SLEEPING 场景）"""
        # 凌晨 0:00-6:59 视为夜间，不主动打扰
        hour = datetime.now().hour
        if hour < 7:
            return True
        # 检查 SimLife 当前场景
        if self.agent and self.agent.simlife:
            try:
                state = self.agent.simlife.get_state(use_api=True) or self.agent.simlife._read_file_state()
                if state:
                    scene = state.get("current_scene", "") or state.get("scene", "")
                    if "SLEEPING" in scene:
                        return True
            except Exception:
                pass
        return False

    def _update_chat_time(self):
        """用户在任一窗口发消息时调用，重置空闲计时"""
        self._last_chat_time = time.time()
        self._proactive_wait_minutes = None

    def _on_main_message(self, text: str):
        """主窗口发消息时：重置空闲计时 + 注入主动发言上下文"""
        self._update_chat_time()
        if self._pending_proactive_msg and self.agent:
            self.agent._proactive_context = self._pending_proactive_msg
            self._pending_proactive_msg = None
        # 更新用户最后活跃时间（用于离线消息计算）
        try:
            from simlife.offline_messages import _save_last_online
            _save_last_online()
        except Exception:
            pass

    def _check_proactive(self):
        """每分钟检查是否该主动发言（窗口不可见时转发到绑定的手机账号）"""
        if not self.agent:
            return
        from engine import proactive, proactive_state as pstate
        # 主窗口和悬浮窗都隐藏：只有在有绑定渠道可转发时才继续
        if not self.main_win.isVisible() and not self.float_win.isVisible():
            uid = proactive.owner_person_id(self.agent.auth)
            if not proactive.has_channel_delivery(
                    uid, getattr(self.agent, "identity", None)):
                return

        # SimLife 睡觉时不主动发言
        if self._is_simlife_sleeping():
            return

        # 成功/尝试双上限 + 失败冷却（落盘，重启不清零）
        st = pstate.status()
        if st["success"] >= pstate.MAX_SUCCESS or \
                st["attempts"] >= pstate.MAX_ATTEMPTS:
            return
        if time.time() < st["cooldown_until"]:
            return

        idle_minutes = (time.time() - max(
            self._last_chat_time,
            proactive.last_user_activity_ts())) / 60

        # 空闲不足30分钟，重置计划
        if idle_minutes < 30:
            self._proactive_wait_minutes = None
            return

        # 空闲刚满30分钟时，随机安排一个等待时间
        if self._proactive_wait_minutes is None:
            self._proactive_wait_minutes = random.randint(1, 30)
            self._proactive_scheduled_at = time.time()
            return

        # 检查是否到了预定时间
        waited = (time.time() - self._proactive_scheduled_at) / 60
        if waited < self._proactive_wait_minutes:
            return

        # 触发主动发言
        self._proactive_wait_minutes = None
        self._do_proactive_speak()

    def _do_proactive_speak(self):
        """在子线程里生成主动消息"""
        if not self.agent:
            return

        class _ProactiveWorker(QThread):
            done = pyqtSignal(str)
            def __init__(self, agent):
                super().__init__()
                self.agent = agent
            def run(self):
                try:
                    msg = self.agent.proactive_message()
                    if msg:
                        self.done.emit(msg)
                    else:
                        print("[主动发言] LLM 返回空，跳过")
                except Exception as e:
                    print(f"[主动发言] 生成失败: {e}")

        self._proactive_worker = _ProactiveWorker(self.agent)
        self._proactive_worker.done.connect(self._on_proactive_message)
        self._proactive_worker.start()

    def _on_proactive_message(self, message: str):
        """主动消息展示到可见的窗口（带勾选回复框）"""
        from engine import proactive_state as pstate
        st = pstate.record_attempt()
        self._last_chat_time = time.time()
        print(f"[主动发言] 今日尝试 {st['attempts']}/{pstate.MAX_ATTEMPTS}"
              f"（已成功 {st['success']}/{pstate.MAX_SUCCESS}）: {message[:50]}")

        # 记录 pending，任何窗口的下次回复都会自动关联
        self._pending_proactive_msg = message

        # 追加到对话历史，用户回复时 process() 能看到上下文并一起存入记忆
        if self.agent:
            self.agent.append_to_history("assistant", f"[我主动发送的消息]{message}")

        # 优先展示到悬浮窗（如果可见），否则展示到主窗口
        if self.float_win.isVisible():
            self.float_win.add_message(message, is_user=False, is_proactive=True)
            if not self.float_win._expanded:
                self.float_win._expand()
            pstate.record_result(True)
        elif self.main_win.isVisible():
            self.main_win.chat_page.add_ai_message(
                message, meta={"proactive": True}
            )
            pstate.record_result(True)
        else:
            # 两个窗口都不可见：托盘提示 + 转发到绑定的手机账号
            self.tray.notify("AGI 主动消息", message)
            self._forward_to_channels(message, "proactive")

    def _forward_to_channels(self, message: str, kind: str):
        """桌面端不可见时，按固定优先级把消息转发到已绑定的外部账号"""
        if not self.agent or not message:
            return
        from engine import proactive
        uid = proactive.owner_person_id(self.agent.auth)
        identity = getattr(self.agent, "identity", None)

        def _run():
            from engine import proactive_state as pstate
            ch = proactive.deliver(uid, identity, message, kind=kind)
            if kind == "proactive":
                st = pstate.record_result(bool(ch))
                if not ch:
                    print(f"[主动消息] 投递失败（渠道没送达），冷却 30 分钟"
                          f"（今日 {st['success']}/{pstate.MAX_SUCCESS} 成功，"
                          f"{st['attempts']}/{pstate.MAX_ATTEMPTS} 次尝试）")
            if ch:
                print(f"[转发] 桌面不可见，已发送到 {ch}: {message[:40]}")

        threading.Thread(target=_run, daemon=True).start()

    def _forward_media_to_channels(self, text: str, paths: list,
                                   kind: str = None):
        """桌面端不可见时，把图片/文件转发到已绑定的外部账号"""
        if not self.agent or not paths:
            return
        from engine import proactive
        uid = proactive.owner_person_id(self.agent.auth)
        identity = getattr(self.agent, "identity", None)

        def _run():
            ch = proactive.deliver_media(uid, identity, text, paths, kind)
            if ch:
                print(f"[转发] 桌面不可见，已发送 {len(paths)} 个产物到 {ch}")

        threading.Thread(target=_run, daemon=True).start()

    def _on_proactive_replied(self, proactive_msg: str, user_reply: str):
        """主动消息被回复：设标记，让 process() 存储时前面多拼一句"""
        if user_reply and self.agent:
            self.agent._proactive_context = proactive_msg

    # ── 主动图片生成（每 ~3 小时生成一张）────────────────
    def _check_image_gen(self):
        """定时检查是否该生成图片"""
        if not self.agent:
            return

        # SimLife 睡觉时不主动生图
        if self._is_simlife_sleeping():
            return

        # 每日上限3张
        today = datetime.now().date()
        if today != self._image_gen_date:
            self._image_gen_date = today
            self._image_gen_count_today = 0
        if self._image_gen_count_today >= 3:
            return

        # 首次运行时随机设置间隔（2.5~3.5 小时）
        if self._image_gen_interval is None:
            self._image_gen_interval = random.randint(150, 210) * 60  # 秒

        elapsed = time.time() - self._last_image_time
        if elapsed < self._image_gen_interval:
            return

        # 触发图片生成
        self._image_gen_interval = random.randint(150, 210) * 60
        self._last_image_time = time.time()
        self._do_generate_image()

    def _do_generate_image(self):
        """在子线程中生成图片"""
        if not self.agent:
            return
        personality_dict = self.agent.personality.to_dict()

        # 获取 SimLife 当前状态，传给图片生成器
        simlife_context = ""
        if self.agent.simlife:
            try:
                simlife_context = self.agent.simlife.format_for_prompt()
            except Exception:
                pass

        class _ImageGenWorker(QThread):
            done = pyqtSignal(str, str)   # (image_path, caption)
            fail = pyqtSignal(str)

            def __init__(self, personality_dict, simlife_ctx):
                super().__init__()
                self.personality_dict = personality_dict
                self.simlife_ctx = simlife_ctx

            def run(self):
                try:
                    from engine.image_gen import generate_and_download
                    result = generate_and_download(self.personality_dict, simlife_context=self.simlife_ctx)
                    if result:
                        prompt, image_path, image_type = result
                        caption = self._make_caption(image_type)
                        self.done.emit(image_path, caption)
                    else:
                        self.fail.emit("图片生成返回空结果")
                except Exception as e:
                    self.fail.emit(str(e))

            @staticmethod
            def _make_caption(image_type: str) -> str:
                """根据图片类型生成配文"""
                import random
                if image_type == "selfie":
                    captions = [
                        "拍了一张照，给你看看~",
                        "今天心情不错，分享一张自拍 ✨",
                        "刚拍的，觉得还不错~",
                        "路过这个场景忍不住拍了一张",
                        "给你看看我现在的样子~",
                    ]
                else:
                    captions = [
                        "这个风景好美，分享给你 ✨",
                        "看到了好美的景色~",
                        "今天的天空特别好看",
                        "这画面太治愈了，送给你",
                        "拍到的风景，想和你分享",
                    ]
                return random.choice(captions)

        self._image_worker = _ImageGenWorker(personality_dict, simlife_context)
        self._image_worker.done.connect(self._on_image_generated)
        self._image_worker.fail.connect(lambda e: print(f"[图片生成] 失败: {e}"))
        self._image_worker.start()

    def _on_image_generated(self, image_path: str, caption: str):
        """图片生成完成，展示到聊天区"""
        self._image_gen_count_today += 1
        print(f"[图片生成] 今日第 {self._image_gen_count_today} 张")

        # 追加到对话历史
        if self.agent:
            self.agent.append_to_history("assistant", f"[我主动分享的图片]{caption}")

        # 展示到可见窗口
        if self.float_win.isVisible():
            self.float_win.add_message(caption, is_user=False, is_proactive=True)
            if not self.float_win._expanded:
                self.float_win._expand()
        elif self.main_win.isVisible():
            chat = self.main_win.chat_page
            # 先显示文字消息
            chat.add_ai_message(caption, meta={"proactive": True})
            # 再显示图片气泡（AI 生成，靠左）
            chat._show_image_bubble(image_path, is_user=False)
        else:
            # 窗口都不可见，托盘提示 + 把图片转发到绑定的手机账号
            self.tray.notify("AGI 给你分享了一张图", caption)
            self._forward_media_to_channels(caption, [image_path], "image")

    def _on_engine_failed(self, err: str):
        self.splash.finish(self.main_win)
        print(f"[警告] AGI 核心加载失败，进入降级模式\n{err[:300]}")
        # 不崩溃，只是功能降级——界面照常打开
        self.tray.notify(
            APP_NAME,
            "AGI 核心未就绪，请在设置中检查 API Key",
            duration=5000
        )



    # ── 信号连接 ─────────────────────────────────
    def _connect_signals(self):
        self.tray.show_main.connect(self._show_main)
        self.tray.show_float.connect(self._show_float)
        self.tray.take_screenshot.connect(self._start_screenshot)
        self.tray.quit_app.connect(self._quit)

        self.float_win.message_sent.connect(self._float_message)
        self.float_win.screenshot_requested.connect(self._start_screenshot)
        self.float_win.proactive_replied.connect(self._on_proactive_replied)

        self.hotkey.triggered.connect(self._on_hotkey)
        self.main_win.settings_page.settings_changed.connect(self._on_settings)

        # 主窗口发消息时重置空闲计时 + 注入主动发言上下文
        self.main_win.chat_page.message_sent.connect(self._on_main_message)

    def _register_hotkeys(self):
        self.hotkey.register(
            "activate",   self.cfg.get("hotkey_activate",   "ctrl+shift+space"))
        self.hotkey.register(
            "screenshot", self.cfg.get("hotkey_screenshot",  "ctrl+shift+s"))

    # ── 窗口控制 ─────────────────────────────────
    def _show_main(self):
        self.main_win.show()
        self.main_win.raise_()
        self.main_win.activateWindow()

    def _show_float(self):
        self.float_win.show()
        self.float_win.raise_()

    def _toggle_float(self):
        if self.float_win.isVisible():
            self.float_win.hide()
        else:
            self._show_float()

    def _on_hotkey(self, hid: str):
        if hid == "activate":
            self._toggle_float()
        elif hid == "screenshot":
            self._start_screenshot()

    # ── 截图 + OCR ───────────────────────────────
    def _start_screenshot(self):
        self._screenshot_selector = ScreenshotSelector()
        self._screenshot_selector.captured.connect(self._on_captured)

    def _on_captured(self, pixmap, rect):
        self.tray.notify("截图识别", "正在识别文字…", 2000)
        if self.float_win.isVisible():
            self.float_win.add_message("[截图已捕获，正在识别…]")
        self._ocr_thread = OCRThread(
            pixmap, self.cfg.get("ocr_language", "chi_sim+eng")
        )
        self._ocr_thread.finished.connect(self._on_ocr_done)
        self._ocr_thread.error.connect(
            lambda e: self.tray.notify("OCR 失败", e)
        )
        self._ocr_thread.start()

    def _on_ocr_done(self, text: str):
        self.main_win.receive_screenshot_text(text)
        if self.float_win.isVisible():
            self.float_win.add_message(f"识别到：{text[:60]}…")
        self.tray.notify("识别完成", f"{len(text)} 个字符")

    # ── 悬浮窗消息 ───────────────────────────────
    def _float_message(self, text: str):
        if not self.agent:
            self.float_win.add_message(
                "AGI 核心还未就绪，请稍候或检查设置"
            )
            return

        self._update_chat_time()
        # 注入主动发言上下文（如果有的话）
        if self._pending_proactive_msg:
            self.agent._proactive_context = self._pending_proactive_msg
            self._pending_proactive_msg = None

        # 多段输入串行化：正在处理则排队，避免并发交叉 A 层历史
        if not multiseg.claim("default"):
            multiseg.pend("default", text)
            return

        def _drain_pending():
            for p in multiseg.release("default"):
                QTimer.singleShot(0, lambda p=p: self._float_message(p))

        self.float_win.set_thinking(True)
        worker = AGIWorker(self.agent, text)

        def on_done(r):
            self.float_win.set_thinking(False)
            _drain_pending()
            e = r.get("emotion", {})
            self.float_win.update_emotion(
                e.get("primary", "neutral"),
                e.get("intensity", 0.3)
            )
            emoji = _emotion_emoji(e)
            resp = r.get("response", "…")
            self.float_win.add_message(f"{emoji} {resp}" if emoji else resp)

        def on_err(err):
            self.float_win.set_thinking(False)
            _drain_pending()
            self.float_win.add_message(f"❌ {err}")

        worker.finished.connect(on_done)
        worker.error.connect(on_err)
        worker.start()
        self._float_worker = worker   # 防 GC

    # ── 设置变化 ─────────────────────────────────
    # 只有这些改动才需要重建引擎；思考模式/深度/预算等属于运行时读取，热更新即可，
    # 避免每次保存都重启引擎（旧引擎的端口/定时器/线程未清理，容易直接崩溃）
    _RESTART_KEYS = (
        "api_provider", "api_key", "llm_model",
        "ollama_url", "ollama_model",
        "vision_provider", "vision_model", "vision_api_key", "vision_base_url",
        "mode",
    )

    def _on_settings(self, cfg: dict):
        try:
            old_cfg = self.cfg or {}
            self.cfg = cfg
            save_config(cfg)

            # 热更新：让正在运行的 agent 立刻读到新的思考模式等设置
            if self.agent is not None:
                try:
                    self.agent._cfg = cfg
                except Exception:
                    pass

            need_restart = (
                self.agent is None
                or any(old_cfg.get(k) != cfg.get(k) for k in self._RESTART_KEYS)
            )

            # 重注册热键（仅在组合键变化时）
            if (old_cfg.get("hotkey_activate") != cfg.get("hotkey_activate")
                    or old_cfg.get("hotkey_screenshot") != cfg.get("hotkey_screenshot")):
                self.hotkey.unregister_all()
                self._register_hotkeys()

            if not need_restart:
                self.tray.notify("设置已更新", "已即时生效")
                return

            # 重新加载引擎（新 API Key / 服务商 / 模型）
            self._loader = EngineLoader(cfg)
            self._loader.ready.connect(self._on_engine_ready)
            self._loader.failed.connect(self._on_engine_failed)
            # 持有所有 loader 引用，避免 QThread 运行中被回收导致进程崩溃
            self._loaders = [ld for ld in getattr(self, "_loaders", [])
                             if ld.isRunning()]
            self._loaders.append(self._loader)
            self._loader.start()
            self.tray.notify("设置已更新", "正在重新连接 API…")
        except Exception as e:
            import traceback
            print(f"[设置] 保存后应用失败: {e}\n{traceback.format_exc()}")
            self.tray.notify("设置已保存", f"部分功能未能应用：{e}")

    def _quit(self):
        self.hotkey.unregister_all()
        # 退出时保存用户最后活跃时间（用于离线消息计算）
        try:
            from simlife.offline_messages import _save_last_online
            _save_last_online()
        except Exception:
            pass
        self.app.quit()

    # ── 运行 ─────────────────────────────────────
    def run(self) -> int:
        start_minimized = "--minimized" in sys.argv
        if not start_minimized:
            # 引擎加载完再显示主窗口（最多等 15 秒）
            QTimer.singleShot(300, self._show_main)
        else:
            self.tray.notify(APP_NAME, "已在后台运行")

        print(f"[{APP_NAME} v{APP_VERSION}] 启动")
        print(f"  热键唤醒：{self.cfg.get('hotkey_activate')}")
        print(f"  热键截图：{self.cfg.get('hotkey_screenshot')}")
        return self.app.exec()


def main():
    # 顶层异常捕获：任何启动错误都弹窗显示，不再闪退
    try:
        app = AGIApp()
        sys.exit(app.run())
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(f"[启动失败]\n{tb}")
        # 尝试用 Qt 显示错误弹窗
        try:
            if not QApplication.instance():
                _app = QApplication(sys.argv)
            msg = QMessageBox()
            msg.setIcon(QMessageBox.Icon.Critical)
            msg.setWindowTitle("启动失败")
            msg.setText(f"<b>AGI 启动时发生错误：</b><br><br>{str(e)}")
            msg.setDetailedText(tb)
            msg.setStandardButtons(QMessageBox.StandardButton.Ok)
            msg.exec()
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
