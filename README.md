# NotebookLM Desktop (Linux)

A lightweight, **true-frameless** Linux desktop shell for **Google NotebookLM** built on **system Chromium + local CDP + X11 `_MOTIF_WM_HINTS`**, with integrated local **Bert-VITS2 v2.3 (`soyo_zh`) ORT-CPU** auto-read TTS.

Linux counterpart to [`caly250/notebooklm-desktop-webview2`](https://github.com/caly250/notebooklm-desktop-webview2). Tested on Debian 12 ARM64 (XFCE / `xfwm4`, including PRoot Linux environments without GPU/NPU).

> Unofficial community tool. Not affiliated with or endorsed by Google.

## Why Chromium + CDP (instead of Electron / QtWebEngine)?

- **Passes Google Sign-In natively**: Uses your system Chromium directly (unlike older QtWebEngine builds that Google blocks as insecure).
- **Zero Electron bloat**: No bundled Chromium (~200 MB); reuses system `/usr/bin/chromium` with an isolated profile (`~/.config/notebooklm-app-profile`).
- **True frameless window on X11 / XFCE**: Disables Chromium's client-side title bar (`browser.custom_chrome_frame = false`) and sets X11 `_MOTIF_WM_HINTS` with the exact `_MOTIF_WM_HINTS` atom type via `libX11.so.6` (`xfwm4` ignores `xprop`'s `CARDINAL` type).
- **Embedded flat top-right bar**: Injects the same flat header bar as the Windows `NotebookLM.cs` version (`#nlm-wco-bar`, zero floating capsule, Trusted-Types-safe pure DOM/SVG, top-frame only) via local CDP (`Runtime.addBinding` + `Page.addScriptToEvaluateOnNewDocument`) — no browser extension required.
- **Smooth audio under PRoot / PulseAudio**: Streams synthesized 48 kHz WAVs directly into Chromium's native **Web Audio API** (`AudioContext({ latencyHint: 'playback' })` + sample-accurate `AudioBufferSourceNode` scheduling), avoiding `paplay` pipe jitter.

## Features

- **True frameless window** with blank top-bar drag to move and double-click to maximize/restore
- **Integrated top-right controls**: Auto-read toggle, Read selection, Minimize (`—`), Maximize (`□`), Close (`×`)
- **On-demand local Soyo Bert-VITS2 v2.3 ORT-CPU TTS (`127.0.0.1:18765`)**:
  - Starts automatically when NotebookLM opens and shuts down cleanly on window close (no idle background daemon)
  - Pure ONNX Runtime CPU (`vits_enc_dp.onnx`, `vits_flow.onnx`, `vits_dec.onnx`) with optional real Chinese RoBERTa-large BERT (`zh_bert.onnx` FP16) or zero-BERT fallback
  - Resamples output to 48 kHz to match standard Linux PulseAudio / PipeWire sinks
  - Measured on ARM64 (8-core mobile SoC, CPU-only, 4 threads): **RTF ≈ 0.37–0.64** (faster than real-time), Peak RSS ~1.16 GB with FP16 BERT (~574 MB in zero-BERT mode)
- **Built-in localhost debug endpoint (`127.0.0.1:18766/debug/status`)** for inspecting window decoration state, CDP status, and TTS logs
- **Persistent login** stored in `~/.config/notebooklm-app-profile` (never committed to git)

## Quick Start

### 1. Install system dependencies (Debian / Ubuntu)

```bash
sudo apt-get update
sudo apt-get install -y chromium wmctrl xdotool curl unzip python3-venv python3-websockets
```

### 2. Run the one-click installer

```bash
git clone https://github.com/caly250/notebooklm-desktop-linux.git
cd notebooklm-desktop-linux
chmod +x install.sh
./install.sh
```

Options:
- `./install.sh --no-bert` — Skip downloading the ~572 MB `zh_bert.onnx` FP16 model (uses lightweight zero-BERT mode, ~574 MB RAM).
- `./install.sh --no-shortcut` — Do not write `.desktop` files to `~/.local/share/applications/` and `~/Desktop/`.

### 3. Launch

Double-click **NotebookLM** on your desktop / app menu, or run:

```bash
./launch_notebooklm.sh
```

### Environment Variables (Optional)

| Variable | Default | Description |
| --- | --- | --- |
| `NLM_TTS_DIR` | `./tts` | Directory containing `soyo_ort_server.py`, `venv/`, `model/`, and `config.json` |
| `NLM_PROFILE_DIR` | `~/.config/notebooklm-app-profile` | Isolated Chromium profile directory |
| `NLM_CHROMIUM_BIN` | auto-detected | Override path to `chromium` / `google-chrome` |
| `NLM_NO_SANDBOX` | `1` | Set to `0` on standard Linux desktops if you want Chromium's sandbox enabled |

## 中文简介

Windows 版 [`notebooklm-desktop-webview2`](https://github.com/caly250/notebooklm-desktop-webview2) 的 **Linux 独立移植版**，针对 Debian / XFCE / ARM64（含平板 Linux 实验室 PRoot 环境）实测优化：

- **真正无边框窗口**：关闭 Chromium 自绘标题栏并通过 `libX11.so.6` 写入正确 atom 类型的 `_MOTIF_WM_HINTS`，彻底去掉 `xfwm4` 外层灰色顶栏；
- **原汁原味平铺式内嵌金刚键**：通过本地 CDP (`127.0.0.1:18768`) 注入与 Windows 版一致的右上角无胶囊平铺控制栏（自动朗读开关、朗读选中、最小化、最大化、关闭），支持拖动顶栏空白处移动窗口、双击最大化；
- **原生 Chromium 登录**：直接复用系统 Chromium，完美通过 Google 登录安全校验，无需 Electron 打包；
- **内置素世 (`soyo_zh`) Bert-VITS2 v2.3 ORT-CPU 本地语音**：纯 CPU 运行（支持真实 `zh_bert.onnx` FP16 韵律模型与零 BERT 回退），通过 Chromium 原生 Web Audio API 无缝排程播放，随窗口启动与退出，不留后台常驻进程；
- **一键部署**：运行 `./install.sh` 自动创建隔离 Python 虚拟环境、拉取 `v0.3.0-soyo-zh` ONNX 权重与中文前端并生成桌面快捷方式。

> 注意：仓库不包含任何个人登录数据、缓存、模型权重、自定义参考音频或第三方品牌图标文件。如需自定义桌面图标，可将自己的 SVG 放到 `~/.local/share/icons/notebooklm.svg` 后重新运行 `./install.sh`。

## License

Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)**. See [LICENSE](LICENSE).
