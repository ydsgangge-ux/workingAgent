"""高风险工具授权策略与转述

授权等级（配置项 tool_permission_level）：
  strict  严格：每次高风险操作都确认
  smart   智能：只读/无副作用的命令自动放行，危险操作确认（默认）
  full    完全信任：全部自动放行（危险）

只对本机桌面、网页聊天生效；QQ / 企微 / 飞书等远端渠道仍走各自的逐次确认。
"""

from __future__ import annotations

import json
import re
from typing import Dict, List

LEVELS = {
    "strict": "严格：每次高风险操作都确认",
    "smart": "智能：只读命令自动放行，危险操作确认",
    "full": "完全信任：全部自动放行（危险）",
}
DEFAULT_LEVEL = "smart"

# 只读命令白名单（整条命令必须只匹配这一个动词，且不含元字符）
_SAFE_VERBS = re.compile(
    r"(?i)^\s*("
    r"dir|ls|type|cat|echo|where|which|whoami|hostname|pwd|cd|"
    r"more|find|findstr|head|tail|wc|sort|uniq|grep|"
    r"git\s+(status|log|diff|branch|show|rev-parse)|"
    r"python(3)?\s+--version|pip\s+list|node\s+--version|npm\s+list|"
    r"get-childitem|get-content|get-location|get-process|get-service|test-path|select-string"
    r")\b"
)

# cmd /c、powershell -Command 这类外壳前缀，判断前先剥掉
_WRAPPER = re.compile(
    r"(?i)^\s*(?:cmd(?:\.exe)?\s+/c|powershell(?:\.exe)?\s+(?:-command|-c))\s+(.+)$",
    re.S,
)


def _unwrap(cmd: str) -> str:
    m = _WRAPPER.match((cmd or "").strip())
    return m.group(1).strip() if m else (cmd or "").strip()


def get_level() -> str:
    """读取授权等级；读取失败回退默认值。"""
    try:
        from desktop.config import load_config
        cfg = load_config() or {}
        level = str(cfg.get("tool_permission_level") or DEFAULT_LEVEL).strip().lower()
    except Exception:
        level = DEFAULT_LEVEL
    return level if level in LEVELS else DEFAULT_LEVEL


# ── 命令转述 ────────────────────────────────────────────

def _args_after(cmd: str, verb: str) -> List[str]:
    """取动词后面的参数（去掉开关），用于告诉用户到底删/装/下载了什么。"""
    m = re.search(verb, cmd, re.I)
    if not m:
        return []
    rest = re.split(r"[;&|]", cmd[m.end():], maxsplit=1)[0]
    tokens = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', rest)
    out: List[str] = []
    for tok in tokens:
        raw = tok.strip("\"'")
        if not raw:
            continue
        # 跳过 /s /q -rf 这类开关，但保留 /home/x 这种路径
        if re.fullmatch(r"[-/][A-Za-z?]{1,3}", raw):
            continue
        out.append(raw)
    return out


def _fmt_targets(targets: List[str], limit: int = 6) -> str:
    if not targets:
        return ""
    shown = "、".join(targets[:limit])
    if len(targets) > limit:
        shown += f" 等 {len(targets)} 项"
    return shown


def describe_command(cmd: str, cwd: str = "") -> Dict:
    """把一条 shell 命令翻译成「做什么 + 影响什么」。"""
    c = _unwrap(cmd)
    low = c.lower()

    def _out(action: str, targets: List[str] = (), danger: bool = False):
        return {"action": action, "targets": list(targets), "danger": danger}

    # 关机 / 重启 / 注销
    if re.search(r"(?i)\b(shutdown|restart-computer|stop-computer|logoff)\b", c):
        return _out("关机 / 重启 / 注销电脑", [], True)
    # 格式化磁盘
    if re.search(r"(?i)\b(format|diskpart|clear-disk)\b", c):
        return _out("格式化或清空磁盘", [], True)
    # 注册表
    if re.search(r"(?i)\breg\s+(add|delete|import)\b|set-itemproperty.*registry", c):
        return _out("修改系统注册表", [], True)
    # 系统账户 / 服务
    if re.search(r"(?i)\bnet\s+(user|localgroup)\b", c):
        return _out("修改系统账户", [], True)
    if re.search(r"(?i)\b(sc\s+delete|stop-service|set-service)\b", c):
        return _out("修改系统服务", [], True)
    # 结束进程
    if re.search(r"(?i)\b(taskkill|stop-process)\b", c):
        return _out("结束指定进程", _args_after(c, r"(?i)\b(taskkill|stop-process)\b"))
    # 删除
    if (re.search(r"(?i)(^|[;&|]\s*)(del|erase|rmdir|rd)\b", c)
            or re.search(r"(?i)\brm\s+-[a-z]*[rf]", c)
            or re.search(r"(?i)\bremove-item\b", c)):
        return _out("删除文件 / 目录",
                    _args_after(c, r"(?i)\b(del|erase|rmdir|rd|remove-item)\b|rm\s+-[a-z]+"),
                    True)
    # 安装 / 卸载
    if re.search(r"(?i)\b(pip|pip3|npm|yarn|pnpm|winget|choco|apt|apt-get)\s+(install|uninstall|remove)\b", c):
        return _out("安装 / 卸载软件包",
                    _args_after(c, r"(?i)\b(pip|pip3|npm|yarn|pnpm|winget|choco|apt|apt-get)\s+(install|uninstall|remove)\b"))
    # 联网下载
    if re.search(r"(?i)\b(curl|wget|invoke-webrequest|iwr)\b", c):
        return _out("从网络下载内容", _args_after(c, r"(?i)\b(curl|wget|invoke-webrequest|iwr)\b"))
    # Git 改动
    if re.search(r"(?i)\bgit\s+(push|reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--)\b", c):
        return _out("修改 Git 仓库历史 / 工作区", [], True)
    # 移动 / 复制
    if re.search(r"(?i)\b(move|mv|xcopy|robocopy|copy)\b", c):
        return _out("移动 / 复制文件",
                    _args_after(c, r"(?i)\b(move|mv|xcopy|robocopy|copy)\b"))
    # 重定向写文件
    m = re.search(r">>?\s*([^\s;&|]+)", c)
    if m:
        return _out("写入 / 覆盖文件", [m.group(1)], True)

    # 常见只读操作的人话说明
    if re.match(r"(?i)^\s*(dir|ls|get-childitem)\b", c):
        return _out("查看目录内容", _args_after(c, r"(?i)^\s*(dir|ls|get-childitem)\b"))
    if re.match(r"(?i)^\s*(type|cat|get-content)\b", c):
        return _out("读取文件内容", _args_after(c, r"(?i)^\s*(type|cat|get-content)\b"))
    if re.match(r"(?i)^\s*(more|head|tail)\b", c):
        return _out("查看文件内容", _args_after(c, r"(?i)^\s*(more|head|tail)\b"))
    if re.match(r"(?i)^\s*(find|findstr|grep|select-string)\b", c):
        return _out("查找文件内容", _args_after(c, r"(?i)^\s*(find|findstr|grep|select-string)\b"))
    if re.match(r"(?i)^\s*wc\b", c):
        return _out("统计文件行数")
    if re.match(r"(?i)^\s*(sort|uniq)\b", c):
        return _out("排序 / 去重文本")
    if re.match(r"(?i)^\s*echo\b", c):
        return _out("输出一段文本")
    if re.match(r"(?i)^\s*(where|which)\b", c):
        return _out("查找程序位置", _args_after(c, r"(?i)^\s*(where|which)\b"))
    if re.match(r"(?i)^\s*git\s+(status|log|diff|branch|show)\b", c):
        return _out("查看 Git 状态 / 历史 / 差异")
    if re.match(r"(?i)^\s*pip3?\s+list\b", c):
        return _out("查看已安装的 Python 包")
    if re.match(r"(?i)^\s*python3?\s+--version\b", c):
        return _out("查看 Python 版本")
    if re.match(r"(?i)^\s*python3?\s+\S+", c):
        return _out("运行 Python 脚本", _args_after(c, r"(?i)^\s*python3?\b"))
    if re.match(r"(?i)^\s*powershell\b", c):
        return _out("调用 PowerShell 执行命令")

    return _out("执行系统命令", [])


def _python_actions(code: str) -> List[str]:
    actions: List[str] = []
    if re.search(r"\b(os\.(remove|unlink|rmdir)|shutil\.rmtree|Path\([^)]*\)\.unlink)\b", code):
        actions.append("删除文件")
    if (re.search(r"\bopen\s*\(", code)
            or re.search(r"\.(write|write_text|write_bytes|writelines)\s*\(", code)):
        actions.append("写入文件")
    if re.search(r"\b(requests|urllib|httpx|socket|aiohttp)\b", code):
        actions.append("发起网络请求")
    if re.search(r"\b(subprocess|os\.system|os\.popen|pty\.spawn)\b", code):
        actions.append("调用系统命令")
    if re.search(r"\b(winreg|ctypes)\b", code):
        actions.append("调用系统底层接口")
    if re.search(r"\b(eval|exec|compile|__import__)\s*\(", code):
        actions.append("动态执行代码")
    return actions


_PY_DANGER = re.compile(
    r"(\bimport\s+(os|sys|subprocess|shutil|socket|requests|urllib|httpx|aiohttp|"
    r"ctypes|winreg|pathlib|tempfile|pickle|pty)\b"
    r"|\b(open|eval|exec|compile|__import__)\s*\("
    r"|\b(os\.(remove|unlink|rmdir|rename|system|popen|makedirs|environ)"
    r"|shutil\.|subprocess\.|socket\.|requests\.|ctypes\.|winreg\.)\b"
    r"|\.(write|write_text|write_bytes|writelines)\s*\()"
)


def is_safe(tool_name: str, params: Dict) -> bool:
    """智能等级下，是否属于可自动放行的只读操作。"""
    params = params or {}
    if tool_name == "run_command":
        cmd = _unwrap(str(params.get("command") or ""))
        if not cmd:
            return False
        # 写入/链式副作用一律不自动放行；允许 | 管道，但每一段都必须是只读命令
        if re.search(r"[<>&;`$\n\r]", cmd):
            return False
        if re.search(r"(?i)(-exec|-delete|-recurse|--output|-o\s)", cmd):
            return False
        segments = [s.strip() for s in cmd.split("|")]
        if not segments or any(not s for s in segments):
            return False
        return all(_SAFE_VERBS.match(s) for s in segments)
    if tool_name == "run_python":
        code = str(params.get("code") or "")
        return bool(code.strip()) and not _PY_DANGER.search(code)
    return False


def should_auto_allow(tool_name: str, params: Dict) -> bool:
    """按当前授权等级判断是否免确认。"""
    level = get_level()
    if level == "full":
        return True
    if level == "smart" and is_safe(tool_name, params):
        return True
    return False


def describe(tool_name: str, params: Dict) -> Dict:
    """生成人话转述：做什么、影响什么、原始命令/代码。"""
    params = params or {}

    if tool_name == "run_command":
        cmd = str(params.get("command") or "")
        cwd = str(params.get("cwd") or "").strip() or "当前工作目录"
        info = describe_command(cmd, cwd)
        targets = _fmt_targets(info["targets"])
        summary = info["action"] + (f"：{targets}" if targets else "")
        if info["danger"]:
            impact = f"工作目录：{cwd}。该操作可能不可恢复，请确认目标无误。"
        else:
            impact = f"工作目录：{cwd}。只会影响这条命令涉及的文件或进程。"
        return {
            "tool": tool_name,
            "title": "AI 请求执行系统命令",
            "summary": summary,
            "impact": impact,
            "raw_label": "将执行的完整命令",
            "raw": cmd,
            "language": "powershell",
        }

    if tool_name == "run_python":
        code = str(params.get("code") or "")
        actions = _python_actions(code)
        summary = ("运行 Python 代码：" + "、".join(actions)) if actions else \
                  "运行一段 Python 代码（未发现文件写入、网络或系统调用）"
        return {
            "tool": tool_name,
            "title": "AI 请求运行 Python 代码",
            "summary": summary,
            "impact": "代码会在本机 Python 解释器里执行；若包含文件或网络操作，可能修改本机数据。",
            "raw_label": "将运行的完整代码",
            "raw": code,
            "language": "python",
        }

    raw = json.dumps(params, ensure_ascii=False, indent=2)
    return {
        "tool": tool_name,
        "title": f"AI 请求执行高风险工具：{tool_name}",
        "summary": f"工具 {tool_name} 被标记为高风险",
        "impact": "该工具可能修改本机文件或系统状态。",
        "raw_label": "调用参数",
        "raw": raw,
        "language": "json",
    }
