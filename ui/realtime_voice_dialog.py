"""桌面端实时语音通话对话框（豆包 Seeduplex）。

复用 realtime_voice 模块：本地麦克风采集、扬声器播放、记忆读写全部由客户端负责，
对话框只负责配置、开始/挂断和显示通话文字。
"""

from __future__ import annotations

import asyncio

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
)

VOICE_OPTIONS = [
    ("Vivi 2.0（默认，女声）", "zh_female_vv_uranus_bigtts"),
    ("小何 2.0（女声）", "zh_female_xiaohe_uranus_bigtts"),
    ("云舟 2.0（男声）", "zh_male_m191_uranus_bigtts"),
    ("小天 2.0（男声）", "zh_male_taocheng_uranus_bigtts"),
    ("甜美桃子 2.0", "zh_female_tianmeitaozi_uranus_bigtts"),
]


class _VoiceThread(QThread):
    """在后台线程跑 asyncio 客户端，事件通过信号回主线程。"""

    event = pyqtSignal(str, str)
    failed = pyqtSignal(str)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.client = None

    def run(self):
        from realtime_voice.client import RealtimeVoiceClient

        client = RealtimeVoiceClient(self.settings, on_event=self._relay)
        self.client = client
        try:
            asyncio.run(client.run())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            self.client = None

    def _relay(self, kind: str, text: str):
        self.event.emit(kind, text)

    def stop(self):
        client = self.client
        if client is not None:
            client.request_stop()


class RealtimeVoiceDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("实时语音通话")
        self.setMinimumWidth(520)
        self._thread: _VoiceThread | None = None
        self._build_ui()
        self._load_settings()

    # ── UI ────────────────────────────────────────────
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        tip = QLabel(
            "豆包 Seeduplex 电话式实时语音。建议戴耳机，避免回声被再次收音。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#8b949e;font-size:11px;")
        layout.addWidget(tip)

        form = QFormLayout()
        form.setSpacing(8)

        self._api_key = QLineEdit()
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setPlaceholderText("火山引擎语音控制台 API Key（不是方舟 Key）")
        form.addRow("API Key：", self._api_key)

        self._voice = QComboBox()
        self._voice.setEditable(True)
        for name, vid in VOICE_OPTIONS:
            self._voice.addItem(name, vid)
        form.addRow("音色：", self._voice)

        self._ring = QSpinBox()
        self._ring.setRange(0, 10)
        self._ring.setSuffix(" 秒")
        self._ring.setToolTip("0 表示秒接；2 秒更像真人接电话")
        form.addRow("响铃等待：", self._ring)

        self._greeting = QLineEdit()
        self._greeting.setPlaceholderText("留空则不主动说话")
        form.addRow("开场白：", self._greeting)

        self._rounds = QSpinBox()
        self._rounds.setRange(0, 20)
        self._rounds.setSuffix(" 轮")
        self._rounds.setToolTip("接通前预载最近多少轮对话，最多 20 轮")
        form.addRow("预载历史：", self._rounds)

        self._memory = QCheckBox("接通时读取 memory.db，挂断后写回")
        form.addRow("长期记忆：", self._memory)

        self._music = QCheckBox("允许唱歌（enable_music）")
        form.addRow("唱歌：", self._music)

        self._model = QLineEdit()
        self._model.setPlaceholderText("1.2.6.1")
        form.addRow("模型版本：", self._model)

        layout.addLayout(form)

        self._status = QLabel("未接通")
        self._status.setStyleSheet("color:#58a6ff;font-size:12px;font-weight:600;")
        layout.addWidget(self._status)

        self._transcript = QTextEdit()
        self._transcript.setReadOnly(True)
        self._transcript.setMinimumHeight(180)
        self._transcript.setPlaceholderText("通话文字会显示在这里…")
        layout.addWidget(self._transcript)

        btn_row = QHBoxLayout()
        self._btn_start = QPushButton("📞  接通")
        self._btn_start.setObjectName("btn_primary")
        self._btn_start.clicked.connect(self._start_call)
        self._btn_stop = QPushButton("挂断")
        self._btn_stop.setObjectName("btn_danger")
        self._btn_stop.setEnabled(False)
        self._btn_stop.clicked.connect(self._stop_call)
        btn_save = QPushButton("💾  保存设置")
        btn_save.clicked.connect(self._save_clicked)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.close)

        btn_row.addWidget(self._btn_start)
        btn_row.addWidget(self._btn_stop)
        btn_row.addStretch()
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

    # ── 配置 ──────────────────────────────────────────
    def _shared(self) -> dict:
        try:
            from realtime_voice.store import read_section

            return read_section()
        except Exception:
            return {}

    def _load_settings(self):
        from realtime_voice.config import load_settings

        s = load_settings()
        data = self._shared()
        self._api_key.setText(str(data.get("api_key") or s.api_key or ""))
        voice = str(data.get("voice") or s.voice or "")
        idx = self._voice.findData(voice)
        if idx >= 0:
            self._voice.setCurrentIndex(idx)
        else:
            self._voice.setEditText(voice)
        self._ring.setValue(int(round(float(data.get("ring_seconds", s.ring_seconds) or 0))))
        self._greeting.setText(str(data.get("greeting", s.greeting) or ""))
        self._rounds.setValue(int(data.get("preload_rounds", s.preload_rounds) or 0))
        self._memory.setChecked(bool(data.get("memory_enabled", s.memory_enabled)))
        self._music.setChecked(bool(data.get("enable_music", s.enable_music)))
        self._model.setText(str(data.get("model") or s.model or ""))

    def _collect(self) -> dict:
        voice = self._voice.currentData() or self._voice.currentText().strip()
        return {
            "api_key": self._api_key.text().strip(),
            "voice": voice,
            "ring_seconds": float(self._ring.value()),
            "greeting": self._greeting.text().strip(),
            "preload_rounds": int(self._rounds.value()),
            "memory_enabled": self._memory.isChecked(),
            "enable_music": self._music.isChecked(),
            "model": self._model.text().strip() or "1.2.6.1",
        }

    def _persist(self):
        try:
            from realtime_voice.store import write_section

            write_section(self._collect())
            return True
        except Exception as exc:
            QMessageBox.warning(self, "实时语音", f"保存设置失败：{exc}")
            return False

    def _save_clicked(self):
        if self._persist():
            self._status.setText("✅ 设置已保存（桌面端 / 18765 / 18767 共用）")

    def _build_settings(self):
        from realtime_voice.config import load_settings

        s = load_settings()
        data = self._collect()
        s.api_key = data["api_key"]
        s.voice = data["voice"]
        s.ring_seconds = data["ring_seconds"]
        s.greeting = data["greeting"]
        s.preload_rounds = data["preload_rounds"]
        s.memory_enabled = data["memory_enabled"]
        s.enable_music = data["enable_music"]
        s.model = data["model"]
        # 桌面端用本地声卡，共享配置里的浏览器设备字段不适用
        s.input_device = None
        s.output_device = None
        s.ringback = True
        return s

    # ── 通话 ──────────────────────────────────────────
    def _start_call(self):
        if self._thread is not None:
            return
        if not self._api_key.text().strip():
            QMessageBox.warning(
                self, "实时语音",
                "请先填写火山引擎语音控制台的 API Key。\n"
                "Key 只保存在本机 config.json，不会上传。",
            )
            return
        self._persist()
        self._transcript.clear()
        self._status.setText("准备中…")
        self._set_busy(True)

        thread = _VoiceThread(self._build_settings(), self)
        thread.event.connect(self._on_event)
        thread.failed.connect(self._on_failed)
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        thread.start()

    def _stop_call(self):
        if self._thread is not None:
            self._status.setText("正在挂断…")
            self._thread.stop()

    def _set_busy(self, busy: bool):
        self._btn_start.setEnabled(not busy)
        self._btn_stop.setEnabled(busy)
        self._api_key.setEnabled(not busy)
        self._voice.setEnabled(not busy)
        self._ring.setEnabled(not busy)
        self._greeting.setEnabled(not busy)
        self._rounds.setEnabled(not busy)
        self._memory.setEnabled(not busy)
        self._music.setEnabled(not busy)
        self._model.setEnabled(not busy)

    def _on_event(self, kind: str, text: str):
        if kind == "user":
            self._transcript.append(f"<b style='color:#58a6ff'>你：</b>{_esc(text)}")
        elif kind == "ai":
            self._transcript.append(f"<b style='color:#3fb950'>AI：</b>{_esc(text)}")
        elif kind == "error":
            self._transcript.append(f"<span style='color:#f85149'>⚠ {_esc(text)}</span>")
            self._status.setText("出错：" + text[:60])
        else:
            self._status.setText(text or "通话中")

    def _on_failed(self, message: str):
        self._transcript.append(
            f"<span style='color:#f85149'>启动失败：{_esc(message)}</span>"
        )
        self._status.setText("启动失败")

    def _on_thread_finished(self):
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.deleteLater()
        self._set_busy(False)
        self._status.setText("已挂断")

    def closeEvent(self, event):
        thread = self._thread
        if thread is not None:
            thread.stop()
            thread.wait(3000)
        super().closeEvent(event)


def _esc(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
