#!/usr/bin/env bash
set -euo pipefail

# One-click installer for NotebookLM Desktop (Linux) + Soyo Bert-VITS2 v2.3 ORT-CPU TTS
# Usage:
#   ./install.sh                  # Install TTS venv, models, and .desktop shortcuts
#   ./install.sh --no-bert        # Skip 572 MB zh_bert.onnx download (zero-BERT mode)
#   ./install.sh --no-shortcut    # Skip creating Desktop/Application .desktop files

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TTS_DIR="$SCRIPT_DIR/tts"
MODEL_DIR="$TTS_DIR/model"
VENV_DIR="$TTS_DIR/venv"

WITH_BERT=1
WITH_SHORTCUT=1

for arg in "$@"; do
  case "$arg" in
    --no-bert) WITH_BERT=0 ;;
    --no-shortcut) WITH_SHORTCUT=0 ;;
    -h|--help)
      echo "Usage: $0 [--no-bert] [--no-shortcut]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

echo "==> Checking system dependencies..."
MISSING=()
if ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1 && ! command -v google-chrome >/dev/null 2>&1; then
  MISSING+=("chromium")
fi
for bin in python3 wmctrl xdotool curl unzip; do
  command -v "$bin" >/dev/null 2>&1 || MISSING+=("$bin")
done
if ! python3 -c "import websockets" >/dev/null 2>&1; then
  MISSING+=("python3-websockets")
fi

if [ ${#MISSING[@]} -gt 0 ]; then
  echo "Missing system packages: ${MISSING[*]}"
  echo "On Debian/Ubuntu, install them with:"
  echo "  sudo apt-get update && sudo apt-get install -y chromium wmctrl xdotool curl unzip python3-venv python3-websockets"
  exit 1
fi

echo "==> Setting up Python venv in $VENV_DIR..."
if [ ! -x "$VENV_DIR/bin/python" ]; then
  python3 -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install -r "$TTS_DIR/requirements.txt"

mkdir -p "$MODEL_DIR/text"

echo "==> Downloading Soyo Bert-VITS2 v2.3 ONNX weights (v0.3.0-soyo-zh)..."
if [ ! -f "$MODEL_DIR/vits_dec.onnx" ]; then
  ZIP_PATH="$TTS_DIR/soyo_zh_v23_onnx.zip"
  curl -fL "https://github.com/caly250/notebooklm-desktop-webview2/releases/download/v0.3.0-soyo-zh/soyo_zh_v23_onnx.zip" -o "$ZIP_PATH"
  unzip -o "$ZIP_PATH" -d "$MODEL_DIR"
  rm -f "$ZIP_PATH"
else
  echo "    Already present, skipping."
fi

echo "==> Downloading zero-PyTorch Bert-VITS2 Chinese text frontend..."
BV2_COMMIT="76653b5494c052882d16552f55551a892f7b11a5"
BV2_BASE="https://raw.githubusercontent.com/fishaudio/Bert-VITS2/${BV2_COMMIT}/text"
for f in symbols.py chinese.py tone_sandhi.py opencpop-strict.txt; do
  if [ ! -f "$MODEL_DIR/text/$f" ]; then
    curl -fL "$BV2_BASE/$f" -o "$MODEL_DIR/text/$f"
  fi
done
touch "$MODEL_DIR/text/__init__.py"

if [ "$WITH_BERT" -eq 1 ]; then
  echo "==> Downloading Chinese RoBERTa-large BERT ONNX FP16 (~572 MB)..."
  HF_BASE="https://huggingface.co/litagin/chinese-roberta-wwm-ext-large-onnx/resolve/main"
  if [ ! -f "$MODEL_DIR/zh_bert.onnx" ]; then
    curl -fL "$HF_BASE/model_fp16.onnx" -o "$MODEL_DIR/zh_bert.onnx"
  else
    echo "    zh_bert.onnx already present, skipping."
  fi
  if [ ! -f "$MODEL_DIR/vocab.txt" ]; then
    curl -fL "$HF_BASE/vocab.txt" -o "$MODEL_DIR/vocab.txt"
  fi
fi

if [ ! -f "$TTS_DIR/config.json" ]; then
  cp "$TTS_DIR/config.example.json" "$TTS_DIR/config.json"
  if [ "$WITH_BERT" -eq 0 ]; then
    sed -i 's/"use_bert": true/"use_bert": false/' "$TTS_DIR/config.json"
  fi
fi

chmod +x "$SCRIPT_DIR/launch_notebooklm.sh" "$SCRIPT_DIR/notebooklm_app.py" "$TTS_DIR/soyo_ort_server.py"

if [ "$WITH_SHORTCUT" -eq 1 ]; then
  echo "==> Creating desktop shortcut..."
  ICON_PATH="$HOME/.local/share/icons/notebooklm.svg"
  mkdir -p "$HOME/.local/share/applications" "$HOME/.local/share/icons"
  ICON_ENTRY="web-browser"
  if [ -f "$ICON_PATH" ]; then
    ICON_ENTRY="$ICON_PATH"
  fi

  DESKTOP_CONTENT="[Desktop Entry]
Type=Application
Name=NotebookLM
Comment=Frameless NotebookLM Desktop with Soyo Local TTS
Exec=$SCRIPT_DIR/launch_notebooklm.sh
Icon=$ICON_ENTRY
Terminal=false
Categories=Office;Network;Education;
StartupWMClass=notebooklm.google.com
"
  printf '%s' "$DESKTOP_CONTENT" > "$HOME/.local/share/applications/NotebookLM.desktop"
  chmod +x "$HOME/.local/share/applications/NotebookLM.desktop"

  if [ -d "$HOME/Desktop" ]; then
    printf '%s' "$DESKTOP_CONTENT" > "$HOME/Desktop/NotebookLM.desktop"
    chmod +x "$HOME/Desktop/NotebookLM.desktop"
  fi
fi

echo "==> Done! Launch with: $SCRIPT_DIR/launch_notebooklm.sh"
