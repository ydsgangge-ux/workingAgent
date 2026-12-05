"""桌面端快速语音对话框（级联流式）。

VAD 判停 → STT → 流式 LLM → 句级 TTS，目标是更快的第一声。
复用主配置里的 LLM / STT / TTS，不单独填 Key。
"""

from __future__ import annotations

import asyncio

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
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
    ("晓晓（默认，女声）", "zh-CN-XiaoxiaoNeural"),
    ("云希（男声）", "zh-CN-YunxiNeural"),
    ("云健（男声）", "zh-CN-YunjianNeural"),
    ("晓伊（女声）", "zh-CN-XiaoyiNeural"),
]

MIMO_VOICE_OPTIONS = [
    ("冰糖（女，默认）", "冰糖"),
    ("茉莉（女）", "茉莉"),
    ("苏打（男）", "苏打"),
    ("白桦（男）", "白桦"),
]


class _FastVoiceThread(QThread):
    event = pyqtSignal(str, str)
    failed = pyqtSignal(str)

    def __init__(self, settings, agent=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.agent = agent
        self.session = None

    def run(self):
        from fast_voice.pipeline import FastVoiceSession

        session = FastVoiceSession(
            self.settings, agent=self.agent, on_event=self._relay
        )
        self.session = session
        try:
            asyncio.run(session.run())
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            self.session = None

    def _relay(self, kind: str, text: str):
        self.event.emit(kind, text)

    def stop(self):
        session = self.session
        if session is not None:
            session.request_stop()


class FastVoiceDialog(QDialog):
    def __init__(self, parent=None, agent=None):
        super().__init__(parent)
        self.setWindowTitle("快速语音（级联流式）")
        self.setMinimumWidth(520)
        self._thread: _FastVoiceThread | None = None
        self._agent = agent
        self._build_ui()
        self._load_settings()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        tip = QLabel(
            "VAD 判停后流式生成、逐句合成，第一声更快。"
            "使用主设置里的 LLM / 语音识别 / TTS，不单独填 Key。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#8b949e;font-size:11px;")
        layout.addWidget(tip)

        self._main_info = QLabel("")
        self._main_info.setWordWrap(True)
        self._main_info.setStyleSheet("color:#58a6ff;font-size:11px;")
        layout.addWidget(self._main_info)

        form = QFormLayout()
        form.setSpacing(8)

        self._input = QComboBox()
        self._output = QComboBox()
        self._mode = QComboBox()
        self._mode.addItem("快速对话（推荐）", "fast")
        self._mode.addItem("全能 Agent（全部工具，较慢）", "agent")
        self._populate_devices()
        form.addRow("模式：", self._mode)
        form.addRow("麦克风：", self._input)
        form.addRow("扬声器：", self._output)

        self._vad = QSpinBox()
        self._vad.setRange(50, 5000)
        self._vad.setSingleStep(50)
        self._vad.setSuffix(" RMS")
        form.addRow("VAD 阈值：", self._vad)

        self._silence = QDoubleSpinBox()
        self._silence.setRange(0.2, 3.0)
        self._silence.setSingleStep(0.1)
        self._silence.setSuffix(" 秒")
        form.addRow("静音判停：", self._silence)

        self._min_speech = QDoubleSpinBox()
        self._min_speech.setRange(0.1, 2.0)
        self._min_speech.setSingleStep(0.05)
        self._min_speech.setSuffix(" 秒")
        form.addRow("最短说话：", self._min_speech)

        self._voice = QComboBox()
        self._voice.setEditable(True)
        for name, vid in VOICE_OPTIONS:
            self._voice.addItem(name, vid)
        form.addRow("音色（自动匹配 TTS）：", self._voice)

        self._rate = QSpinBox()
        self._rate.setRange(-50, 50)
        self._rate.setSuffix(" %")
        form.addRow("语速偏移：", self._rate)

        self._greeting = QLineEdit()
        self._greeting.setPlaceholderText("留空则不主动说话")
        form.addRow("开场白：", self._greeting)

        self._filler = QLineEdit()
        self._filler.setPlaceholderText("例如：嗯；留空关闭")
        form.addRow("等待填充语：", self._filler)

        self._rounds = QSpinBox()
        self._rounds.setRange(0, 20)
        self._rounds.setSuffix(" 轮")
        form.addRow("预载历史：", self._rounds)

        self._memory = QCheckBox("读取 memory.db，挂断后写回")
        form.addRow("长期记忆：", self._memory)

        self._interrupt = QCheckBox("AI 说话时允许打断")
        form.addRow("打断：", self._interrupt)

        layout.addLayout(form)

        self._status = QLabel("未接通")
        self._status.setStyleSheet("color:#58a6ff;font-size:12px;font-weight:600;")
        layout.addWidget(self._status)

        self._level = QLabel("麦克风电平：--")
        self._level.setStyleSheet("color:#8b949e;font-size:11px;")
        layout.addWidget(self._level)

        self._transcript = QTextEdit()
        self._transcript.setReadOnly(True)
        self._transcript.setMinimumHeight(170)
        self._transcript.setPlaceholderText("通话文字会显示在这里…")
        layout.addWidget(self._transcript)

        btn_row = QHBoxLayout()
        self._btn_start = QPushButton("⚡  接通")
        self._btn_start.clicked.connect(self._start_call)
        self._btn_stop = QPushButton("挂断")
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

    def _populate_devices(self):
        self._input.addItem("系统默认", "")
        self._output.addItem("系统默认", "")
        try:
            import sounddevice as sd

            for index, info in enumerate(sd.query_devices()):
                label = f"{index} · {info['name']}"
                if info["max_input_channels"] > 0:
                    self._input.addItem(label, str(index))
                if info["max_output_channels"] > 0:
                    self._output.addItem(label, str(index))
        except Exception:
            pass

    def _load_settings(self):
        from fast_voice.config import load_settings

        s = load_settings()
        main = s.main or {}
        provider = main.get("api_provider") or "deepseek"
        model = main.get("llm_model") or "默认模型"
        self._main_info.setText(
            f"当前 LLM：{provider} / {model}；"
            f"STT：{main.get('stt_provider') or '未配置'}；"
            f"TTS：{main.get('tts_provider') or 'edge'}"
        )
        self._vad.setValue(int(s.vad_threshold))
        self._silence.setValue(float(s.silence_seconds))
        self._min_speech.setValue(float(s.min_speech_seconds))
        for combo, value in (
            (self._input, s.input_device),
            (self._output, s.output_device),
        ):
            idx = combo.findData(str(value or ""))
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._mode.findData(str(getattr(s, "mode", "fast") or "fast"))
        self._mode.setCurrentIndex(idx if idx >= 0 else 0)
        tts_provider = str(main.get("tts_provider") or "edge").lower()
        self._voice.clear()
        if tts_provider == "mimo":
            for name, vid in MIMO_VOICE_OPTIONS:
                self._voice.addItem(name, vid)
            valid = {vid for _, vid in MIMO_VOICE_OPTIONS}
            voice = (
                s.tts_voice
                if s.tts_voice in valid
                else str(main.get("tts_mimo_voice") or "冰糖")
            )
        else:
            for name, vid in VOICE_OPTIONS:
                self._voice.addItem(name, vid)
            voice = s.tts_voice or str(
                main.get("tts_voice") or "zh-CN-XiaoxiaoNeural"
            )
        idx = self._voice.findData(voice)
        if idx >= 0:
            self._voice.setCurrentIndex(idx)
        else:
            self._voice.setEditText(voice)
        self._rate.setValue(int(s.tts_rate or main.get("tts_rate") or 0))
        self._greeting.setText(s.greeting)
        self._filler.setText(s.filler)
        self._rounds.setValue(int(s.preload_rounds))
        self._memory.setChecked(bool(s.memory_enabled))
        self._interrupt.setChecked(bool(s.interrupt))

    def _collect(self) -> dict:
        return {
            "mode": self._mode.currentData() or "fast",
            "vad_threshold": float(self._vad.value()),
            "silence_seconds": float(self._silence.value()),
            "min_speech_seconds": float(self._min_speech.value()),
            "input_device": self._input.currentData() or "",
            "output_device": self._output.currentData() or "",
            "tts_voice": self._voice.currentData() or self._voice.currentText().strip(),
            "tts_rate": int(self._rate.value()),
            "greeting": self._greeting.text().strip(),
            "filler": self._filler.text().strip(),
            "preload_rounds": int(self._rounds.value()),
            "memory_enabled": self._memory.isChecked(),
            "interrupt": self._interrupt.isChecked(),
        }

    def _persist(self) -> bool:
        try:
            from fast_voice.config import save_settings

            save_settings(self._collect())
            return True
        except Exception as exc:
            QMessageBox.warning(self, "快速语音", f"保存设置失败：{exc}")
            return False

    def _save_clicked(self):
        if self._persist():
            self._status.setText("✅ 设置已保存")

    def _build_settings(self):
        from fast_voice.config import load_settings

        s = load_settings()
        data = self._collect()
        for key, value in data.items():
            setattr(s, key, value)
        return s

    def _start_call(self):
        if self._thread is not None:
            return
        self._persist()
        self._transcript.clear()
        self._level.setText("麦克风电平：--")
        self._status.setText("准备中…")
        self._set_busy(True)

        thread = _FastVoiceThread(self._build_settings(), self._agent, self)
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
        for widget in (
            self._btn_start,
        ):
            widget.setEnabled(not busy)
        self._btn_stop.setEnabled(busy)
        for widget in (
            self._vad,
            self._silence,
            self._min_speech,
            self._mode,
            self._input,
            self._output,
            self._voice,
            self._rate,
            self._greeting,
            self._filler,
            self._rounds,
            self._memory,
            self._interrupt,
        ):
            widget.setEnabled(not busy)

    def _on_event(self, kind: str, text: str):
        if kind == "user":
            self._transcript.append(f"<b style='color:#58a6ff'>你：</b>{_esc(text)}")
        elif kind == "ai":
            self._transcript.append(f"<b style='color:#3fb950'>AI：</b>{_esc(text)}")
        elif kind == "level":
            self._level.setText(f"麦克风电平：{text}（实时 / 阈值）")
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
