<p align="center">
  <img src="https://img.shields.io/badge/workingAgent-工作智能体-neon?style=for-the-badge&logo=openai&logoColor=white&labelColor=0d1117&color=00f0ff" alt="workingAgent">
</p>

<p align="center">
  <b>这不是聊天机器人。这是把你手上的活，一件件干完的工作搭档。</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/License-Apache_2.0-blue" alt="License">
  <img src="https://img.shields.io/badge/平台-Win%20%7C%20Linux%20%7C%20macOS-lightgrey" alt="Platform">
  <img src="https://img.shields.io/badge/LLM-12%20供应商-purple" alt="LLMs">
  <img src="https://img.shields.io/badge/工具-30+-orange" alt="Tools">
  <img src="https://img.shields.io/badge/企业微信-集成-success" alt="WeCom">
  <img src="https://img.shields.io/badge/飞书-集成-blue" alt="Lark">
  <img src="https://img.shields.io/badge/QQ-集成-ffcc00" alt="QQ">
  <img src="https://img.shields.io/badge/状态-活跃-success" alt="Status">
</p>

<p align="center">
  简体中文 | <a href="README_EN.md">English</a>
</p>

---

## 📹 演示视频

<video src="https://github.com/user-attachments/assets/a98dfdc5-9a1f-42cf-9d2d-47a40bcc7606" controls width="100%" style="max-width:720px;border-radius:12px;"></video>

> 完整版：[下载演示视频](https://github.com/user-attachments/assets/a98dfdc5-9a1f-42cf-9d2d-47a40bcc7606)

---

## 🖼️ 精彩截图

| 18765 管理后台 | 18767 聊天页 | 企业微信集成 |
|:---:|:---:|:---:|
| ![管理后台](docs/screenshots/18765.png) | ![聊天页](docs/screenshots/18767.png) | ![企业微信](docs/screenshots/qiyeweixing.jpg) |

---

<p align="center">
  <i>不是聊天机器人，不是代码补全插件，不是"帮你写几行"的工具。<br>
  workingAgent 把你的工作记住、把你的活儿接过——<br>
  整理文件、写方案、做文档、盯任务、跨端随时响应，<br>
  每做完一件事，把结果整整齐齐地交回你手上。</i>
</p>

---

## 🧠 workingAgent 是什么？

workingAgent 是一个**为"把活干完"而生的桌面智能体**。它把「思考」和「执行」分开：你给目标，它负责把步骤一步步做完，再拿着真实结果回来交差，而不是用空话敷衍你。

它记得你的工作和项目上下文，能真正操作你的电脑、处理办公文档、调度定时任务，还能在桌面、网页、手机、企业微信、飞书和 QQ 里随时待命。

| 层级 | 角色 | 描述 |
|------|------|------|
| **A 层**（认知层） | 记忆 · 判断 · 人格 | 记住你做过的、你所在的项目的上下文。决定**做什么、怎么做**。 |
| **B 层**（执行层） | 工具 · LLM · 代码 | 调用 30+ 工具，写代码、生成文档、控制设备。负责**做完**。 |

这套"思考与执行分离"的双层结构，正是 workingAgent 区别于普通 AI 助手的地方——它不是回答完就停，而是**想清楚、计划好，然后真正动手做完**。

---

## ✨ 核心能力

### 🧠 为工作设计的记忆系统

模仿人类认知的三级分层记忆架构，但一切都围绕你的工作：

- **大纲层** — 你所有对话的语义摘要（10000+ 条）
- **细纲层** — 带标签的结构化摘要
- **细节层** — 完整的对话片段，含关联链接

记忆带有**重要性权重**，关键的工作里程碑更容易被想起；关联网络把不同时间的相关工作链接起来，让项目上下文跨会话延续——重启电脑也不会忘。

### 👁️ 视觉感知

通过你的手机摄像头或 RTSP 摄像头，它捕捉场景并存储带 GPS、时间戳和语义描述的图像，用于巡检、记录、对比。它可以：

- 识别人脸并记住谁是谁
- 描述摄像头前正在发生什么
- 对比当前和过去的场景
- 用自然语言搜索视觉记忆（"给我看上周二客厅的样子"）

### 🛠️ 30+ 内置工具 — 真正把活做完

workingAgent 能真正地**做事**，而不只是"说"：

| 分类 | 工具 |
|------|------|
| **文件系统** | 读取、写入、搜索、删除、列出目录 |
| **网络** | 搜索、抓取网页、提取文章、浏览器操作 |
| **系统** | 运行命令、执行 Python、剪贴板、系统信息 |
| **办公** | Word、Excel、PPT、PDF 生成与解析 |
| **金融** | 股票行情、股票搜索、新闻头条 |
| **图像** | AI 图片生成（ComfyUI SDXL/NoobAI 或 pollinations.ai） |
| **智能家居** | Home Assistant 集成——灯、空调、窗帘、咖啡机 |
| **桌面** | 截图、OCR、鼠标键盘控制、启动应用 |
| **外部智能体** | Qoder CLI 外包仓库级改代码 / 写脚本（点名或兜底时调用） |

### ⏰ 定时任务 — 无人值守的自动化

除了对话，workingAgent 还能按计划自动执行：

- 自然语言设定提醒与任务：`3 点提醒我开会`、`每天上午自动整理昨天的日报`
- 定时调用工具，到点把结果送到你手上
- 后台常驻，无人值守也能把活干完

> 注：定时任务调度器基于现有能力，属待完善模块。

### 📈 成长引擎 — 越用越懂你的做事套路

每次任务都在改变 workingAgent。**成长引擎**持续：

- 基于你的互动习惯**沉淀做事经验**
- 从一次次完成任务中**归纳可复用方法**
- **去重合并**认知，形成长期记忆，跨重启持久化

你用得越久，它越懂你的工作方式，越能自己把相似的活接着干。

### 🎙️ 12 个 LLM 后端

一个大脑，多种核心。选择你的供应商：

| 供应商 | 最佳场景 |
|--------|----------|
| **DeepSeek** | 深度推理，64K 上下文 |
| **OpenAI** | GPT-4o / GPT-4o-mini |
| **Claude** | 长文分析，扩展思维 |
| **Gemini** | Google 多模态模型 |
| **Groq** | 超快推理 |
| **通义千问 / 智谱 / 豆包 / Kimi** | 中文优化 |
| **文心一言 / 讯飞星火** | 企业级中文 |
| **Ollama** | 100% 本地，离线，隐私 |
| **自定义 OpenAI 兼容** | llama.cpp / LM Studio / vLLM 等本地或第三方网关，填地址和模型名即用 |

### 👤 VRM 3D 虚拟形象

一个会呼吸的全息虚拟形象，实时反映当前状态：

- 20 种情绪映射到面部表情
- 呼吸和眨眼动画
- 说话时唇形同步
- 全息视觉风格
- 支持 VRM 0.x 和 1.0 模型

### 🌐 双端口 Web 管理 — 一处大脑，处处可用

workingAgent 提供完整的多端接入，无需安装任何客户端：

**18765 端口 — 管理后台**
- 聊天对话、人格设定、硬件配置
- 记忆库查看与管理（按用户/层级/模态筛选）
- 系统设置、用户注册与权限管理
- 高德地图 GPS 地址解析配置

**18767 端口 — 网页聊天**
- WebSocket 实时聊天，支持图片发送
- 与桌面端共享同一个人格和记忆库
- 手机/平板自适应界面
- 随时随地安排它干活

### 💼 企业微信集成

已接入企业微信智能机器人，让工作指令直达你的聊天窗口：

- **长连接模式** — 实时接收消息，无需轮询
- **5 秒超时保障** — 占位消息+最终回复双段式响应
- **多用户识别** — 自动区分不同用户
- **自动重连** — 断网后 5 秒自动恢复
- 在企业微信管理后台创建智能机器人，填入 BotID 和 Secret 即可

### 🦜 飞书集成

同样接入飞书机器人，你可以在 **飞书 App 里直接找 workingAgent 干活**——发消息、发文件、发图片都行：

- **长连接（WebSocket）** — 机器人跑在你电脑上，**无需公网 IP/域名**，出门在外用手机 4G 也能遥控
- **支持文件 & 图片** — 把 Word/Excel/PPT/PDF/图片丢给它，AI 直接读取、识别、处理（企业微信机器人做不到的它都行）
- **多用户识别** — 按飞书用户隔离记忆
- 在飞书开放平台建一个「企业自建应用」，填 App ID 和 Secret 即可

📖 完整配置教程见下方 [配置飞书机器人](#-配置飞书机器人)。

### 🐧 QQ 集成

想让它住进 QQ 也行——通过 **NapCat + OneBot 11** 协议，把 QQ 变成它的"嘴和耳朵"：

- **私聊 / 群聊** — 群里 **@它** 才会回应，不打扰其他人
- **文字、图片、文件、表情** — 发图它能看，发表情它也能回；生成的文档、图片直接发回 QQ
- **多用户白名单** — 只响应你指定的 QQ 号和群，其他人发什么都不理
- **无需公网 IP** — 机器人跑在你自己电脑上，出门用手机 4G 也能指挥它
- **记忆隔离** — 每个 QQ 号一套独立记忆，群聊和私聊也各记各的

> ⚠️ 用的是第三方 QQ 协议（NapCat），不是官方接口，存在一定风控可能；建议用小号，别用主号高频群发。
> 语音消息目前只会提示"收到"，暂不支持听懂或发出。

📖 完整配置教程见下方 [配置 QQ 机器人](#-配置-qq-机器人)。

### 🤖 硬件扩展 — 把 agent 接到物理世界

workingAgent 不只活在屏幕里，它可以通过模块化传感器桥接层，真正进入物理世界：

**机器狗 / 机械臂（MQTT 协议）**
- 内置 **Sensor Agent（传感器代理）**，实时 MQTT 遥测
- 监控电量、IMU 姿态、电机温度、关节角度、GPS、超声波测距、障碍物检测
- 异常告警：电量过低、电机堵转、温度过高、30cm 内障碍物
- 支持 `robot_dog` / `robot_arm` / `custom` 三种配置，无硬件时可用模拟模式调试

**小智 ESP32 语音终端**
- 为 ESP32 语音设备提供 WebSocket 服务端
- 全双工链路：STT → A 层理解 → TTS → 设备播放
- Opus 音频编解码，低延迟无线语音，唤醒词监听

**FoloToy AI Passport 实体语音入口**
- 在 AI Passport（ESP32-C3）上按 **OK** 开始说话，直达 workingAgent 的快速语音链路：本地流式识别 → 流式 LLM → 句级 TTS，共用同一套记忆与人格
- **手动对讲**：按 OK 开始收音，再按 OK 结束并提交；回答中按 OK 立即打断
- **双模式**：长按 OK 在「快速对话」和「全能 Agent」间切换，快速模式覆盖日常闲聊与常用 Home Assistant 指令，全能模式走完整工具链
- **局域网自动发现**：设备广播查找正在运行 workingAgent 的电脑，换电脑或换 IP 不需要重新刷固件
- **实体按键**：OK 对讲/打断，长按 OK 切模式，上/下键调音量，长按上键重新配网，长按下键关机（任意键唤醒）
- **换地方联网**：长按上键开启热点 `workingAgent-Setup`（密码 `12345678`），浏览器打开 `http://192.168.4.1` 填写新的 2.4GHz Wi-Fi，保存后自动重启连接；连续联网失败也会自动进入配网
- 服务端随 `main.py` / `server_start.py` 自动启动（TCP `18768` 音频，UDP `18769` 发现）

<details>
<summary>AI Passport 固件编译与刷写</summary>

固件源码在 `hardware/ai_passport_fw/`，基于 ESP-IDF 5.5.3，目标芯片 ESP32-C3：

```bash
cd hardware/ai_passport_fw
# 可选：复制并填写首次联网用的 2.4GHz Wi-Fi；不创建则开机会自动进入配网热点
cp main/secrets.example.h main/secrets.h
idf.py set-target esp32c3
idf.py build
idf.py merge-bin -o workingAgent-Passport-full.bin
idf.py -p COM3 write_flash 0x0 workingAgent-Passport-full.bin
```

> 设备只支持 **2.4GHz Wi-Fi**（5GHz 同名网络无法连接）。刷写会覆盖设备原有固件；`secrets.h` 与构建产物均已加入 `.gitignore`。

</details>

**手机变身移动传感器阵列**
- 摄像头：RTSP + IP Webcam 实时画面
- 麦克风：远程音频采集
- 传感器：GPS、电量、光线、加速度计
- 状态机：待机 / 对话 / 任务三种模式自动切换

### 🧑 多用户身份

多引擎人脸识别（InsightFace / face_recognition / OpenCV），多用户身份。workingAgent 知道现在是谁在跟它说话，按人维护记忆与上下文。

---

## 📦 安装

### Windows 一键安装

```bash
# 1. 从 python.org 安装 Python 3.10+（勾选"Add to PATH"）
# 2. 双击 install.bat
# 3. 双击 launch.bat
# 4. 在 GUI 设置中配置你的 LLM API Key
# 5. 开始干活！
```

### 手动安装

```bash
git clone <本仓库地址>
cd <仓库目录名>
pip install -r requirements.txt
cp ha_config.example.json ha_config.json  # 编辑你的配置
python main.py
```

### 云服务器部署（独立模式）

```bash
# 安装服务器依赖
pip install -r requirements_server.txt

# 启动（同时启动 18765 管理后台 + 18767 聊天页）
python server_start.py

# 浏览器打开:
# http://localhost:18765  — 管理后台（对话、设置、记忆库）
# http://localhost:18767  — 网页聊天
```

### 📹 配置网络摄像头（RTSP 地址怎么来）

摄像头感知依赖 `ha_config.json` 里的 `rtsp_url`。**RTSP 是监控摄像头的标准取流协议**，格式如下：

```
rtsp://用户名:密码@摄像头IP:端口/取流路径
```

常见品牌默认路径（用户名/密码即摄像头后台登录账密）：

| 品牌 | RTSP 完整示例 |
|------|--------------|
| 海康威视 | `rtsp://admin:密码@192.168.1.10:554/Streaming/Channels/101` |
| 大华 | `rtsp://admin:密码@192.168.1.10:554/cam/realmonitor?channel=1&subtype=0` |
| 通用 ONVIF | `rtsp://admin:密码@192.168.1.10:554/h264/ch1/main/av_stream` |

**不确定路径？两种最省事的办法：**

1. **用手机验一下**（推荐）：装个免费的 **VLC** 播放器（手机/电脑都行），把上面猜测的地址粘进去播放，能出画面就说明地址对了，再把 `rtsp_url` 填进配置。
2. **读摄像头官方手册 / ONVIF 工具**：搜你的品牌 + "RTSP 地址"，或下载 ONVIF Device Manager 自动扫摄像头支持的流。

**关键前提（最容易踩的坑）：**
- 摄像头和 workingAgent 跑的那台设备**必须在同一局域网**，且能互相 ping 通。
- RTSP 默认端口 **554**，需要路由/防火墙放行。
- 有些摄像头默认**没开 RTSP**，要去摄像头后台把 "RTSP 使能" 打开。

写好后，在后台「📱 硬件」页填 RTSP URL，或在 `ha_config.json` 里设 `rtsp_url` 并重启即可。

---

## 🦜 配置飞书机器人

> 让用户在 **飞书 App** 里直接找 workingAgent 干活。机器人跑在你电脑上，走**长连接（WebSocket）**，**不需要公网 IP、不用配域名**——你在户外用手机 4G 也能发消息、发文件、发图片给它。

### 第一步：建一个「企业自建应用」

1. 用电脑浏览器打开 **飞书开发者后台**：`https://open.feishu.cn/app`
   - ⚠️ 别进错地方：带「组织架构/工作台/资产」菜单的是**企业管理后台**，不是这里。开发者后台的特征是左侧有「权限管理 / 事件与回调 / 凭证与基础信息」。
2. 首次使用先**创建测试企业**：左侧「测试企业和人员」→「创建测试企业」（填名称 + 手机号 + 验证码，个人即可）。
   - **测试企业的好处**：配置改完**即时生效、免审核**，最适合本地调试；正式上架再切回正式版。
3. 回到应用列表，点右上角「**创建企业自建应用**」，起个名（比如「AI人」），把它挂到测试企业下。

### 第二步：加机器人能力 + 开通权限

1. 左侧「**添加应用能力**」→ 添加「**机器人**」。
2. 左侧「**权限管理**」→ 搜索并开通这 4 个权限（页面会显示「已开通」绿色标签即可）：

   | 权限 | 作用 |
   |------|------|
   | `im:message:send_as_bot` | 以应用身份发消息（机器人能回你） |
   | `im:message.p2p_msg:readonly` | 读取单聊消息（能收到你发的话） |
   | `im:message.group_at_msg:readonly` | 群聊里 @ 机器人（可选） |
   | `im:resource` | **下载你发的文件/图片**（支持文件图片的关键，必开） |

### 第三步：添加「接收消息」事件

1. 左侧「**事件与回调**」→「添加事件」→ 搜「**接收消息**」→ 勾选 `im.message.receive_v1` → 保存。
2. **订阅方式选「使用长连接接收事件」**——这一步不要填 URL，因为走长连接，机器人自己反向连出。

### 第四步：拿到凭证并填进程序

1. 左侧「**凭证与基础信息**」→ 复制 **App ID**（形如 `cli_xxx`），并点「显示/复制」拿到 **App Secret**。
2. 打开 workingAgent **桌面 GUI → 系统设置 → 💬 飞书机器人**，把两个值填进去 → 保存。
   - 或直接用环境变量：`LARK_APP_ID` / `LARK_APP_SECRET`（程序读取顺序：环境变量 > ha_config > GUI 配置）。
3. 安装依赖：`pip install lark-oapi>=1.6.5`
4. 运行 `python server_start.py`，日志出现 `[LarkBot] 飞书长连接启动…` 即连接成功。

### 使用

- 在飞书里找到你的机器人，直接**发消息**就能对话、下指令干活。
- 直接**发 Word/Excel/PPT/PDF/图片**，AI 会自动读取、识别并处理。
- 单聊 @ 它、或拉它进群 @ 它，都行。

> 🔒 安全提示：**App Secret 等同密码**，只填在你自己电脑的配置里，不要提交到 GitHub 或发给别人（`.gitignore` 已挡掉配置文件）。

---

## 🐧 配置 QQ 机器人

> 让 workingAgent 住进 QQ：私聊直接说话，群里 @ 它干活。机器人跑在你电脑上，**不需要公网 IP**。

### 第一步：安装 NapCatQQ 并登录 QQ

1. 下载 [NapCatQQ](https://github.com/NapNeko/NapCatQQ)，用它的启动器登录一个 **QQ 小号**（建议专用号，别用主号）
2. 登录成功后，浏览器打开 `http://127.0.0.1:6099` 进入 NapCat WebUI

### 第二步：开启 WebSocket 服务器

1. WebUI →「网络配置」→ 新建「WebSocket 服务器」
2. 端口填 `3001`，Host 填 `127.0.0.1`，设置一个 Token（记下来）
3. 保存并重启 NapCat
4. 验证端口是否已监听（PowerShell）：

```powershell
Get-NetTCPConnection -LocalPort 3001 -State Listen
```

有输出就说明成功。如果程序报 `10061 积极拒绝` / `10054 连接被强制关闭`，通常是 NapCat 的 WS 服务没启用、配置改了没重启，或 QQ 掉线了。

### 第三步：填进程序设置

1. 桌面 GUI → 系统设置 →「🐧 QQ 机器人」
2. 勾选「启用 QQ 机器人」，填写：

   | 配置项 | 说明 |
   |--------|------|
   | WebSocket 地址 | `ws://127.0.0.1:3001` |
   | Token | 第二步设置的令牌（没设可留空） |
   | QQ 白名单 | 允许对话的 QQ 号，逗号分隔；**留空 = 谁都不理** |
   | 群白名单 | 允许使用的群号，逗号分隔；不用群可留空 |

3. 保存 → 重启程序，日志中出现 `[QQBot] 已连接 OneBot: ws://127.0.0.1:3001` 即连接成功

### 第四步：开始使用

- **私聊**：直接给它发消息，文字、图片、文件都行
- **群聊**：把它拉进群，**@它** 才会回应
- 它回复里的图片、生成的文件会直接发到 QQ 里，不用再点下载链接

> 🔒 安全提示：白名单为空时不会响应任何人；agent 具备工具执行能力，只把**可信的 QQ 号和群**加进白名单。
> ⚠️ NapCat 属于第三方协议，存在风控可能；建议用小号，避免高频群发。
> 📌 NapCat 和 QQ 必须保持在线，电脑关机或程序退出后机器人就不会回复了。

---

## 🤖 接入 Qoder CLI（可选）

把写代码这类"仓库级"的活外包给 **Qoder CLI**，用它的免费额度，省 B 层的 token。

**定位是兜底工具**：日常的文件处理、文档生成、图片处理仍然走内置工具；只有两种情况会调它——

1. 你**点名**要用："用 Qoder 把 `workspace/default` 里的页面改一下"
2. 任务确实需要写脚本 / 改多个文件 / 跑测试

你点名时它**必须执行**，不管任务大小；执行完再用其他工具检查验收。

### 一、拿到 CLI

安装 Qoder 官方客户端后，会自带一个命令行入口。程序会自动查找：

- PATH 里的 `qoder` 或 `qoderclicn`
- Windows 默认位置：`%USERPROFILE%\.qoder-cn\bin\qoderclicn\qoderclicn.exe`

先在本机登录一次：

```powershell
qoderclicn login
qoderclicn --list-models   # 看有哪些模型（部分免费）
```

### 二、填进设置

桌面 GUI → 系统设置 →「🤖 外部编码智能体（Qoder CLI）」，或 18765 后台 → 设置 → 同名卡片：

| 配置项 | 说明 |
|--------|------|
| CLI 路径 | 留空自动查找 |
| PAT Token | 留空直接复用本机 `qoder login` 的登录态 |
| 默认仓库目录 | **留空自动用 `workspace/default`**（推荐，程序会自动 `git init`） |
| 权限模式 | `auto`（推荐）；无 TTY 时 `default` 会卡在权限询问 |
| 模型 | 留空用账号默认；填 `--list-models` 里看到的名称 |
| 超时 / 最大轮数 | 单个任务的时间与轮数上限 |

### 三、怎么用

在任意渠道（桌面 / 网页 / 飞书 / 企微 / QQ）直接说：

```
用 Qoder 在 workspace/default 里做一个番茄钟页面
```

它会调用 `delegate_coding_task`，把任务交给 CLI 执行，然后把 **真实结果** 带回来：

- `repo` — 实际干活的目录
- `changed_files` — 本次真正改动的文件（运行时前后 `git status` 对比得出）
- `diff_stat` — 改动规模

产物路径就是它汇报的这些，你不用自己去全盘翻找。

### 四、几个注意点

- **不会自动 commit / push**：CLI 只改工作区文件，提交与否由你决定
- **一个项目一个目录**：大项目建议在 `workspace/default` 下再建子文件夹，避免互相污染
- **登录有效期**：`qoder login` 的登录态会过期，过期后任务会失败，重新登录一次即可
- **无 TTY 挂起**：headless 模式下如果权限模式是 `default`，CLI 会等一个永远不来的确认；程序已用 `stdin=DEVNULL` + 默认 `auto` 规避
- **同仓库并发**：同一个目录同时只跑一个 CLI 任务，别并行发起

> 内置工具 `check_qoder` 可检测 CLI 是否可用，`list_qoder_models` 可列出账号可用的模型。

---

## 🏗️ 系统架构

```
┌─────────────────────────────────────────────────────┐
│                  workingAgent 核心                    │
│                                                      │
│  ┌──────────────┐    ┌──────────────────────────┐   │
│  │   A 层（认知） │    │      B 层（执行）         │   │
│  │  记忆·判断·人格 │◄──►│  LLM 客户端（12 后端）    │   │
│  │  工作经验积累   │    │  工具执行器（30+ 工具）   │   │
│  └──────┬───────┘    └──────────┬───────────────┘   │
│         │                       │                    │
│  ┌──────▼───────────────────────▼───────────────┐   │
│  │              记忆系统                          │   │
│  │  大纲 → 细纲 → 细节（三级）                    │   │
│  │  重要性加权 + 关联网络                         │   │
│  └──────────────────────┬───────────────────────┘   │
│                         │                            │
│  ┌──────────────────────▼───────────────────────┐   │
│  │              成长引擎                          │   │
│  │  经验沉淀 + 做事方法归纳 + 长期认知             │   │
│  └──────────────────────────────────────────────┘   │
│                                                      │
│  ┌──────────┐ ┌──────────┐ ┌──────────────────┐    │
│  │ 多端接入  │ │ VRM 3D   │ │  硬件桥接          │    │
│  │ 桌面/Web/ │ │ 虚拟形象 │ │  手机/ESP32/HA    │    │
│  │ 企业微信  │ │          │ │                   │    │
│  └──────────┘ └──────────┘ └──────────────────┘    │
└─────────────────────────────────────────────────────┘
```

## 📁 项目结构

```
workingAgent/
├── engine/                  # 认知与执行核心
│   ├── agent.py             # A 层：记忆、判断、人格
│   ├── executor.py          # B 层：工具执行、LLM 编排
│   ├── memory.py            # SQLite + 向量记忆存储
│   ├── memory_manager.py    # 分层记忆检索
│   ├── learner.py           # 成长引擎与认知形成
│   ├── llm_client.py        # 12 个 LLM 供应商适配器
│   ├── tools.py             # 30+ 内置工具
│   ├── office_tools.py      # Word/Excel/PPT/PDF 工具
│   ├── qoder_cli.py         # 外部编码智能体（Qoder CLI）调用与结果采集
│   └── ...
├── hardware/                # 硬件集成
│   ├── bridge.py            # Home Assistant + RTSP 摄像头
│   ├── vision_pipeline.py   # 视觉记忆流水线
│   ├── phone_ws_server.py   # 手机 WebSocket 服务器
│   ├── passport_server.py   # AI Passport 实体语音入口（TCP 18768 / UDP 发现 18769）
│   ├── ai_passport_fw/      # AI Passport ESP32-C3 固件工程（ESP-IDF）
│   └── ...
├── simlife/                 # 虚拟生活模拟
├── ui/                      # PyQt6 桌面 UI
├── vrm_module/              # 3D VRM 虚拟形象
├── web/                     # 手机端 Web 客户端
├── server.py                # FastAPI REST 服务（端口 18765）
├── web_server.py            # WebSocket 聊天服务（端口 18767）
├── wecom_bot.py             # 企业微信智能机器人
├── lark_bot.py              # 飞书智能机器人（长连接，支持文件/图片）
├── qq_bot.py                # QQ 智能机器人（OneBot 11 / NapCat，图片/文件/表情）
├── main.py                  # 桌面应用入口
└── server_start.py          # 独立服务器入口
```

---

## 🚀 快速开始

```bash
# 克隆仓库
git clone <本仓库地址>
cd <仓库目录名>

# 安装依赖
pip install -r requirements.txt

# 启动桌面应用
python main.py
```

启动后你将看到：

1. **桌面 GUI** — 主聊天窗口，悬浮助手窗口
2. **18765 管理后台** → `http://localhost:18765`
3. **18767 网页聊天** → `http://localhost:18767`
4. 在 GUI 设置中配置企业微信后，消息将同步到企业微信

---

## ⭐ 支持项目

如果 workingAgent 让你觉得"这才是 AI 工作助手本该有的样子"——给它一颗星。这颗星比你想的更重要。

---

## 📜 许可证

Apache-2.0 © 2025 — 用热爱构建，不为资本。

---

<p align="center">
  <i>"复杂的事情，如果有没有、能不能只要它足够自动就好了。"</i>
</p>