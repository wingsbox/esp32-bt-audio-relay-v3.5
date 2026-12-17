# ESP32 蓝牙音频中继站 (WAV 稳定版) / ESP32 Bluetooth Audio Relay (Stable WAV)

> 中英文双语说明 · Bilingual documentation · **V3.5 — WAV 稳定版**

基于 **ESP32-WROOM-32D** 的蓝牙音频中继系统:从 HTTP 服务器拉取 **WAV** 音频流,经 **A2DP Source** 推送到蓝牙耳机/音箱;支持 **HFP AG** 麦克风录音上传。配备 OLED 显示屏、三键控制、耳机配对记忆与设置页。V3.5 是经过长时间验证的稳定版本(12kHz 单声道上采样链路),不含 Opus 压缩。

A Bluetooth audio relay built on **ESP32-WROOM-32D**: streams **WAV** audio from an HTTP server to Bluetooth headphones via **A2DP Source**, with **HFP AG** microphone capture and upload. It features an OLED display, three-button control, and headset pairing memory. V3.5 is a long-validated stable release (12kHz mono upsample path) without Opus compression.

> 💡 想要 Opus 44.1kHz 双声道真立体声,见姊妹仓库 `esp32-bt-audio-relay-v4.5`。
> *For Opus 44.1kHz true stereo, see sibling repo `esp32-bt-audio-relay-v4.5`.*

---

## 功能特性 / Features

| 功能 Feature | 说明 Description |
|---|---|
| WAV 音频拉流 / Streaming | TCP 长连接分块读取,协作式退出 / Chunked TCP reads, cooperative exit |
| A2DP Source | 音频推送至蓝牙耳机/JBL / Push audio to BT headphones |
| HFP AG + SCO | 耳机麦克风录音,mSBC/CVSD / Headset mic capture |
| 录音上传 / Upload | 录音经 HTTP POST 上传 / Recordings posted to server |
| 音频处理 / Audio | 12kHz 单声道上采样至 44.1kHz 双声道 / 12kHz mono → 44.1kHz stereo upsample |
| OLED 显示 / Display | 黄蓝双色,IP/播放时间/WAIT/PREV/NEXT / Dual-color OLED |
| 三键控制 / Keys | GPIO12 模式 / GPIO13 上一首·录音 / GPIO14 下一首·耳机设置 |
| 耳机设置页 / Setup | GPIO14 扫描待配对耳机,OLED 列表,12/13 上下·14 确认,NVS 记忆 / Scan & select, NVS memory |
| 切歌缓冲 / Buffering | PREV/NEXT 3 秒静默缓冲 / 3s silent buffer on track change |
| 不断链切换 / Seamless | 播放/录音切换仅 A2DP SUSPEND/resume / No ACL reconnect on switch |
| 汉字过滤 / ASCII filter | 设备名只显示英文/数字 / Device names filtered to ASCII |

---

## 硬件 / Hardware

> 硬件接线示意图 / Hardware wiring diagram:
>
> ![ESP32 蓝牙音频中继接线图](images/project-wiring-diagram.svg)

- **MCU**: ESP32-WROOM-32D (双核 Xtensa LX6, 520KB SRAM, 无 PSRAM)
- **OLED**: SSD1306 128×64, I2C0 (SDA=GPIO22, SCL=GPIO23), 0x3C
- **按键 Keys**: GPIO12 (MODE), GPIO13 (PREV/REC), GPIO14 (NEXT/SETUP)
- **网络 Network**: WiFi STA 2.4GHz + ESP-NOW

---

## 软件架构 / Architecture

```
[HTTP Server /audio.wav] --TCP--> [ESP32]
                                    |
                    +---------------+---------------+
                    |                               |
              WAV 解码 + 上采样                 HFP AG 录音
              (12k mono → 44.1k stereo)             |
                    |                          HTTP POST 上传
              环形缓冲 ring                         |
                    |                          [HTTP Server]
              A2DP Source (SBC) --> [耳机]

控制面: OLED + 三键 + 耳机设置页(NVS 记忆)
```

**关键设计 / Key design decisions:**

1. **协作式退出 / Cooperative exit**: fetch 任务通过 stop 标志与 epoch 世代隔离自行清理退出,不硬杀任务、不软重启。
   *Fetch task self-terminates via stop flags/epoch isolation; never hard-killed, no soft reboot.*
2. **不断链切换 / Seamless switch**: 播放⇄录音仅 A2DP SUSPEND/resume,不重建 ACL 连接。
   *Play⇄record only suspends/resumes A2DP; no ACL reconnect.*
3. **长跑堆管理 / Long-run heap**: 修复长时间运行的堆耗尽问题,REC INIT 稳定在 2 秒。
   *Fixed long-run heap exhaustion; REC INIT stabilized at 2s.*

---

## 目录结构 / Repository Layout

```
├── firmware/          # ESP-IDF 工程 / ESP-IDF project
│   ├── main/          # 应用源码 / application source
│   ├── patches/       # IDF 组件补丁 / IDF patches
│   ├── CMakeLists.txt
│   ├── sdkconfig / sdkconfig.defaults
│   └── partitions.csv
├── server/            # Python HTTP 音频服务端 / audio server
├── tools/             # 串口抓包脚本 / serial tools
├── binaries/          # 预编译固件 / prebuilt firmware
│   ├── bootloader.bin
│   ├── partition-table.bin
│   └── bt_audio_relay.bin
└── README.md
```

---

## 编译与烧录 / Build & Flash

**环境 Environment**: ESP-IDF **v5.4.5**, Python 3.12, IDF 路径 `D:\esp-idf`。

```powershell
$env:IDF_TOOLS_PATH = "D:\.espressif"
$env:IDF_PATH = "D:\esp-idf"
Set-Location "D:\esp-idf"; . .\export.ps1
Set-Location <firmware 目录>
idf.py build
idf.py -p COM5 flash monitor
```

**配置 / Config**: 在 `main/app_config.h` 确认 WiFi SSID/密码、`APP_AUDIO_URL`(`/audio.wav`)、耳机 BDA。服务端需先生成 12kHz WAV 缓存。
*Confirm WiFi, `/audio.wav` URL, headset BDA; server must pre-generate 12kHz WAV cache.*

**直接烧录 / Flash prebuilt**: `binaries/` 三个 bin 偏移 `0x1000`/`0x8000`/`0x10000`。
*Flash three bins at offsets 0x1000 / 0x8000 / 0x10000.*

---

## 版本历史 / Version History

| 版本 | 说明 Description |
|---|---|
| V2.0 | TCP 稳定版基线 / Stable TCP baseline |
| V3.0 | OLED 状态增强、切歌缓冲 / OLED status, buffering |
| **V3.5** | 耳机设置页、NVS 记忆、汉字过滤 / Headset setup, NVS, ASCII filter |

V4.5 在本版基础上引入 Opus 立体声与三项稳定性修复。
*V4.5 adds Opus stereo and stability fixes on top of this version.*

---

## 许可 / License

个人学习项目,音乐文件版权归原作者所有,未包含在仓库中。
*Personal learning project. Music files not included; copyright belongs to owners.*
