#!/usr/bin/env python3
"""Frameless Chromium 147 + CDP embedded shell for NotebookLM + Soyo ORT-CPU TTS.

Why Chromium 147 + CDP instead of QtWebEngine / --load-extension:
  - Chromium 147 passes Google Sign-In natively (reuses ~/.config/notebooklm-app-profile)
  - Sets browser.custom_chrome_frame=false + X11 _MOTIF_WM_HINTS=0 -> TRUE frameless (zero top bar)
  - Uses local CDP (127.0.0.1:18768) Runtime.addBinding + Page.addScriptToEvaluateOnNewDocument
    to inject the exact Windows NotebookLM.cs flat top-right header bar (no floating capsule, no extension)
  - Auto-manages Soyo ORT-CPU TTS (127.0.0.1:18765) and localhost debug port (127.0.0.1:18766)
"""

import asyncio
import base64
import ctypes
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import websockets

TARGET_URL = "https://notebooklm.google.com/"
TTS_PORT = 18765
DEBUG_PORT = 18766
CDP_PORT = 18768
APP_DIR = os.path.dirname(os.path.abspath(__file__))
TTS_DIR = os.environ.get("NLM_TTS_DIR") or os.path.join(APP_DIR, "tts")
PROFILE_DIR = os.path.expanduser(os.environ.get("NLM_PROFILE_DIR", "~/.config/notebooklm-app-profile"))


def find_chromium_bin() -> str:
    env_bin = os.environ.get("NLM_CHROMIUM_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return "/usr/bin/chromium"


def _port_open(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.25)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5)


def ensure_system_frame_pref():
    """Disable Chromium's own client-side titlebar so _MOTIF_WM_HINTS produces a true frameless window."""
    pref_path = os.path.join(PROFILE_DIR, "Default", "Preferences")
    os.makedirs(os.path.dirname(pref_path), exist_ok=True)
    data = {}
    if os.path.exists(pref_path):
        try:
            with open(pref_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    browser = data.setdefault("browser", {})
    if browser.get("custom_chrome_frame") is not False:
        browser["custom_chrome_frame"] = False
        tmp = pref_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, pref_path)


def _set_motif_no_decor(wid_hex: str) -> bool:
    """Set _MOTIF_WM_HINTS with exact atom type _MOTIF_WM_HINTS (required by xfwm4; xprop CARDINAL is ignored)."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XChangeProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
        ]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        try:
            wid = int(wid_hex, 16)
            atom = x11.XInternAtom(dpy, b"_MOTIF_WM_HINTS", 0)
            # MotifWmHints: 5 unsigned longs (flags=2 MWM_HINTS_DECORATIONS, decorations=0)
            hints = (ctypes.c_ulong * 5)(2, 0, 0, 0, 0)
            x11.XChangeProperty(dpy, wid, atom, atom, 32, 0, ctypes.byref(hints), 5)
            x11.XFlush(dpy)
            return True
        finally:
            x11.XCloseDisplay(dpy)
    except Exception:
        return False


class X11WindowController:
    def __init__(self):
        self.wid = None
        self.wm_class = ""
        self.undecorated = False
        self.lock = threading.Lock()

    def find_and_strip(self):
        try:
            r = _run(["wmctrl", "-lx"])
            if r.returncode != 0:
                return None
            found_wid = None
            for line in r.stdout.splitlines():
                parts = line.split(None, 4)
                if len(parts) < 3:
                    continue
                wid, _, wm_class = parts[0], parts[1], parts[2]
                cls_low = wm_class.lower()
                if "notebooklm.google.com" in cls_low or "notebook.google.com" in cls_low:
                    found_wid = wid
                    # Re-check if xfwm4/Chromium re-enabled decorations
                    need_strip = False
                    with self.lock:
                        if wid != self.wid or not self.undecorated:
                            need_strip = True
                    if not need_strip:
                        ext = _run(["xprop", "-id", wid, "_NET_FRAME_EXTENTS"])
                        if ext.returncode == 0 and "= 0, 0, 0, 0" not in ext.stdout:
                            need_strip = True
                    if need_strip:
                        ok = _set_motif_no_decor(wid)
                        with self.lock:
                            self.wid = wid
                            self.wm_class = wm_class
                            self.undecorated = ok
            return found_wid
        except Exception:
            pass
        return None

    def _get_wid(self):
        with self.lock:
            wid = self.wid
        return wid or self.find_and_strip()

    def minimize(self):
        wid = self._get_wid()
        if wid:
            _run(["xdotool", "windowminimize", wid])

    def toggle_maximize(self):
        wid = self._get_wid()
        if wid:
            _run(["wmctrl", "-i", "-r", wid, "-b", "toggle,maximized_vert,maximized_horz"])

    def close(self):
        wid = self._get_wid()
        if wid:
            _run(["wmctrl", "-i", "-c", wid])

    def move_by(self, dx: int, dy: int):
        wid = self._get_wid()
        if not wid:
            return
        r = _run(["xdotool", "getwindowgeometry", "--shell", wid])
        if r.returncode != 0:
            return
        geo = {}
        for line in r.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                try:
                    geo[k.strip()] = int(v.strip())
                except ValueError:
                    pass
        if "X" in geo and "Y" in geo:
            _run(["xdotool", "windowmove", wid, str(geo["X"] + dx), str(geo["Y"] + dy)])


class TtsWorker:
    """Prefetch synthesis worker that pushes WAVs over CDP to Chromium's native Web Audio API."""

    def __init__(self, on_wav_ready, on_stop_audio):
        self.on_wav_ready = on_wav_ready
        self.on_stop_audio = on_stop_audio
        self.server_proc = None
        self.text_q: queue.Queue = queue.Queue()
        self.cancel_gen = 0
        self.speaking = False
        self.synthesizing = False
        self.logs = []
        self._stop_event = threading.Event()
        threading.Thread(target=self._synth_loop, daemon=True).start()

    def _log(self, msg: str):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.logs.append(line)
        self.logs = self.logs[-60:]
        print(f"[nlm-tts] {msg}", flush=True)

    def ensure_server(self):
        if _port_open(TTS_PORT):
            self._log(f"reusing TTS server on 127.0.0.1:{TTS_PORT}")
            return
        py = os.path.join(TTS_DIR, "venv", "bin", "python")
        srv = os.path.join(TTS_DIR, "soyo_ort_server.py")
        if not (os.path.exists(py) and os.path.exists(srv)):
            self._log("soyo_ort_server.py or venv missing")
            return
        log_f = open("/tmp/soyo_tts_server.log", "wb")
        self.server_proc = subprocess.Popen(
            [py, srv, "--host", "127.0.0.1", "--port", str(TTS_PORT)],
            cwd=TTS_DIR,
            stdout=log_f,
            stderr=subprocess.STDOUT,
        )
        self._log(f"started soyo_ort_server.py pid={self.server_proc.pid}")

    def enqueue(self, text: str):
        text = (text or "").strip()
        if text:
            self.text_q.put((self.cancel_gen, text))

    def stop_all(self):
        self.cancel_gen += 1
        while not self.text_q.empty():
            try:
                self.text_q.get_nowait()
            except queue.Empty:
                break
        try:
            self.on_stop_audio()
        except Exception:
            pass
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{TTS_PORT}/cancel", method="POST")
            urllib.request.urlopen(req, timeout=1.0).close()
        except Exception:
            pass
        self.speaking = False

    def shutdown(self):
        self._stop_event.set()
        self.stop_all()
        if self.server_proc and self.server_proc.poll() is None:
            try:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=3)
            except Exception:
                try:
                    self.server_proc.kill()
                except Exception:
                    pass

    def _synth_loop(self):
        while not self._stop_event.is_set():
            try:
                gen, text = self.text_q.get(timeout=0.25)
            except queue.Empty:
                continue
            if gen != self.cancel_gen:
                continue
            self.synthesizing = True
            try:
                body = json.dumps({"text": text}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{TTS_PORT}/tts",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    if resp.status != 200 or gen != self.cancel_gen:
                        continue
                    wav_bytes = resp.read()
                if gen != self.cancel_gen or not wav_bytes:
                    continue
                b64 = base64.b64encode(wav_bytes).decode("ascii")
                if gen == self.cancel_gen:
                    self.speaking = True
                    self.on_wav_ready(gen, b64)
            except Exception as e:
                self._log(f"synth error: {e}")
            finally:
                self.synthesizing = False


# Exact Windows NotebookLM.cs flat top-right embedded header bar (NO floating rounded capsule!)
INJECT_JS = r"""
(function () {
  if (window !== window.top) return;
  if (window.__nlmEmbeddedBar) return;
  window.__nlmEmbeddedBar = true;

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const BAR_ID = 'nlm-wco-bar';
  const STYLE_ID = 'nlm-wco-style';
  const TTS_KEY = 'nlm_tts_auto';
  const IS_NLM = /notebook(lm)?\.google\.com/i.test(location.hostname);
  const BAR_WIDTH = IS_NLM ? 174 : 108;
  const TOP_DRAG_HEIGHT = 64;

  function post(msg) {
    try {
      if (typeof window.__nlmPost === 'function') {
        window.__nlmPost(String(msg));
      }
    } catch (e) {}
  }

  function isEnabled() {
    try {
      const v = localStorage.getItem(TTS_KEY);
      return v === null ? true : v === '1';
    } catch (e) {
      return true;
    }
  }

  function setEnabled(en) {
    try { localStorage.setItem(TTS_KEY, en ? '1' : '0'); } catch (e) {}
    syncTtsBtn();
    if (!en) post('tts:stop');
  }

  function isDarkColor(rgbStr) {
    if (!rgbStr) return false;
    const m = rgbStr.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
    if (!m) return false;
    const a = m[4] === undefined ? 1 : parseFloat(m[4]);
    if (a < 0.2) return false;
    const r = parseInt(m[1], 10), g = parseInt(m[2], 10), b = parseInt(m[3], 10);
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) < 128;
  }

  function getPageBg() {
    for (const el of [document.body, document.documentElement]) {
      if (!el) continue;
      const bg = getComputedStyle(el).backgroundColor;
      if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') return bg;
    }
    return 'rgb(255, 255, 255)';
  }

  function makeSvg(children, size) {
    const s = size || 12;
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 12 12');
    svg.setAttribute('width', String(s));
    svg.setAttribute('height', String(s));
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.25');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.style.pointerEvents = 'none';
    for (const [tag, attrs] of children) {
      const el = document.createElementNS(SVG_NS, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
      svg.appendChild(el);
    }
    return svg;
  }

  window.__nlmTtsSetSpeaking = function (speaking) {
    const btn = document.getElementById('nlm-tts-btn');
    if (btn) btn.setAttribute('data-speaking', speaking ? '1' : '0');
  };

  // Chromium native Web Audio API scheduler (sample-accurate, zero paplay/PRoot stutter)
  let audioCtx = null;
  let nextPlayTime = 0;
  let activeSources = [];
  let audioGen = 0;
  let decodeChain = Promise.resolve();

  function getAudioCtx() {
    if (!audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AC({ latencyHint: 'playback' });
    }
    if (audioCtx.state === 'suspended') {
      audioCtx.resume().catch(() => {});
    }
    return audioCtx;
  }

  window.__nlmStopAudio = function () {
    audioGen++;
    nextPlayTime = 0;
    for (const s of activeSources) {
      try { s.stop(); } catch (e) {}
    }
    activeSources = [];
    window.__nlmTtsSetSpeaking(false);
  };

  window.__nlmPlayWav = function (gen, b64) {
    const myGen = audioGen;
    decodeChain = decodeChain.then(async () => {
      if (myGen !== audioGen) return;
      const ctx = getAudioCtx();
      const bin = atob(b64);
      const len = bin.length;
      const bytes = new Uint8Array(len);
      for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
      const audioBuf = await ctx.decodeAudioData(bytes.buffer.slice(0));
      if (myGen !== audioGen) return;
      const src = ctx.createBufferSource();
      src.buffer = audioBuf;
      src.connect(ctx.destination);
      const now = ctx.currentTime;
      const startAt = Math.max(now + 0.04, nextPlayTime);
      nextPlayTime = startAt + audioBuf.duration + 0.08;
      activeSources.push(src);
      window.__nlmTtsSetSpeaking(true);
      src.onended = () => {
        activeSources = activeSources.filter(x => x !== src);
        if (activeSources.length === 0) window.__nlmTtsSetSpeaking(false);
      };
      src.start(startAt);
    }).catch(() => {});
  };

  function syncTtsBtn() {
    const btn = document.getElementById('nlm-tts-btn');
    if (!btn) return;
    const en = isEnabled();
    btn.setAttribute('data-enabled', en ? '1' : '0');
    btn.title = en ? '自动朗读：开（点击关闭）' : '自动朗读：关（点击开启）';
    while (btn.firstChild) btn.removeChild(btn.firstChild);
    if (en) {
      btn.appendChild(makeSvg([
        ['polygon', { points: '1.8,4.5 4.2,4.5 6.8,2.2 6.8,9.8 4.2,7.5 1.8,7.5', fill: 'currentColor', stroke: 'none' }],
        ['path', { d: 'M8.5,4.1 C9.5,5.1 9.5,6.9 8.5,7.9' }],
        ['path', { d: 'M10.1,2.6 C11.8,4.3 11.8,7.7 10.1,9.4' }],
      ], 13));
    } else {
      btn.appendChild(makeSvg([
        ['polygon', { points: '1.8,4.5 4.2,4.5 6.8,2.2 6.8,9.8 4.2,7.5 1.8,7.5', fill: 'currentColor', stroke: 'none', opacity: '0.55' }],
        ['line', { x1: 8.3, y1: 4.3, x2: 11.0, y2: 7.7 }],
        ['line', { x1: 11.0, y1: 4.3, x2: 8.3, y2: 7.7 }],
      ], 13));
    }
  }

  function splitChunks(text) {
    const cleaned = (text || '').replace(/\s+/g, ' ').trim();
    if (!cleaned) return [];
    const parts = cleaned.split(/(?<=[。！？；\n])/).map(s => s.trim()).filter(Boolean);
    const out = [];
    for (const p of parts) {
      if (p.length <= 70) {
        out.push(p);
      } else {
        const sub = p.split(/(?<=[，、：])/).map(s => s.trim()).filter(Boolean);
        let buf = '';
        for (const s of sub) {
          if (buf.length + s.length > 70 && buf) {
            out.push(buf);
            buf = s;
          } else {
            buf += s;
          }
        }
        if (buf) out.push(buf);
      }
    }
    return out;
  }

  function speakText(text) {
    for (const c of splitChunks(text)) {
      post('tts:speak:' + c);
    }
  }

  function ensureStyle() {
    const root = document.head || document.documentElement;
    if (!root || document.getElementById(STYLE_ID)) return;
    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = [
      `#${BAR_ID} {`,
      '  position: fixed; top: 0; right: 0;',
      `  width: ${BAR_WIDTH}px; height: ${TOP_DRAG_HEIGHT}px;`,
      '  display: flex; align-items: center; justify-content: flex-end; gap: 1px;',
      '  padding: 0 8px 0 6px; box-sizing: border-box;',
      '  z-index: 2147483647; user-select: none; pointer-events: auto;',
      '  font-family: system-ui, -apple-system, sans-serif;',
      '}',
      `#${BAR_ID}[data-theme="light"] { color: #202124; }`,
      `#${BAR_ID}[data-theme="dark"] { color: #e8eaed; }`,
      `#${BAR_ID} .nlm-wco-btn {`,
      '  width: 30px; height: 28px; border: none; border-radius: 6px;',
      '  background: transparent; color: inherit;',
      '  display: inline-flex; align-items: center; justify-content: center;',
      '  cursor: pointer; padding: 0; transition: background 0.12s, color 0.12s;',
      '}',
      `#${BAR_ID}[data-theme="light"] .nlm-wco-btn:hover { background: rgba(0,0,0,0.08); }`,
      `#${BAR_ID}[data-theme="dark"] .nlm-wco-btn:hover { background: rgba(255,255,255,0.10); }`,
      `#${BAR_ID} .nlm-wco-close:hover { background: #e81123 !important; color: #fff !important; }`,
      `#${BAR_ID} #nlm-tts-btn[data-speaking="1"] { color: #22c55e; }`,
      `#${BAR_ID} .nlm-sep { width: 1px; height: 16px; background: currentColor; opacity: 0.18; margin: 0 4px; }`,
      `page-header > .container { padding-right: ${BAR_WIDTH + 10}px !important; box-sizing: border-box !important; }`,
      `.boqOnegoogleliteOgbOneGoogleBar { right: ${BAR_WIDTH + 10}px !important; }`,
    ].join('\n');
    root.appendChild(style);
  }

  function updateTheme() {
    const bar = document.getElementById(BAR_ID);
    if (!bar) return;
    const bg = getPageBg();
    bar.setAttribute('data-theme', isDarkColor(bg) ? 'dark' : 'light');
    bar.style.backgroundColor = bg;
  }

  function isInteractive(target) {
    if (!target || !target.closest) return false;
    return Boolean(target.closest(
      'a, button, input, textarea, select, option, label, iframe, ' +
      '[role="button"], [role="link"], [role="tab"], [role="menuitem"], ' +
      '[role="combobox"], [role="searchbox"], [role="option"], ' +
      '[contenteditable="true"], .nlm-wco-btn, mat-form-field'
    ));
  }

  function ensureBar() {
    if (!document.documentElement) return;
    ensureStyle();
    if (document.getElementById(BAR_ID)) {
      updateTheme();
      return;
    }
    const bar = document.createElement('div');
    bar.id = BAR_ID;
    bar.style.position = 'fixed';
    bar.style.top = '0';
    bar.style.right = '0';
    bar.style.zIndex = '2147483647';

    const mkBtn = (cls, title, svgChildren, size, onClick) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'nlm-wco-btn ' + (cls || '');
      b.title = title;
      if (svgChildren) b.appendChild(makeSvg(svgChildren, size));
      if (onClick) b.addEventListener('click', onClick);
      return b;
    };

    if (IS_NLM) {
      const ttsBtn = mkBtn('', '自动朗读', null, 13, () => setEnabled(!isEnabled()));
      ttsBtn.id = 'nlm-tts-btn';

      const selBtn = mkBtn('', '朗读选中（右键停止）', [
        ['path', { d: 'M2.5,3.2 L9.5,3.2' }],
        ['path', { d: 'M2.5,6 L7.5,6' }],
        ['path', { d: 'M2.5,8.8 L5.8,8.8' }],
        ['polygon', { points: '7.8,7.0 10.6,8.6 7.8,10.2', fill: 'currentColor', stroke: 'none' }],
      ], 12, () => {
        const sel = String(window.getSelection() || '').trim();
        post('tts:stop');
        if (sel) speakText(sel);
      });
      selBtn.addEventListener('contextmenu', (e) => { e.preventDefault(); post('tts:stop'); });

      bar.appendChild(ttsBtn);
      bar.appendChild(selBtn);

      const sep = document.createElement('span');
      sep.className = 'nlm-sep';
      bar.appendChild(sep);
    }

    bar.appendChild(mkBtn('', '最小化', [['line', { x1: 2.0, y1: 6.2, x2: 10.0, y2: 6.2 }]], 11, () => post('win:min')));
    bar.appendChild(mkBtn('', '最大化 / 还原', [['rect', { x: 2.0, y: 2.0, width: 8.0, height: 8.0, rx: 0.8 }]], 11, () => post('win:max')));
    bar.appendChild(mkBtn('nlm-wco-close', '关闭', [
      ['line', { x1: 2.2, y1: 2.2, x2: 9.8, y2: 9.8 }],
      ['line', { x1: 9.8, y1: 2.2, x2: 2.2, y2: 9.8 }],
    ], 11, () => { post('tts:stop'); post('win:close'); }));

    document.documentElement.appendChild(bar);
    syncTtsBtn();
    updateTheme();
  }

  // Drag empty top 64px header strip like native Windows HTCAPTION
  let dragging = false, lastX = 0, lastY = 0, accX = 0, accY = 0, rafId = 0;
  document.addEventListener('mousedown', (e) => {
    if (e.button !== 0 || e.clientY > TOP_DRAG_HEIGHT || isInteractive(e.target)) return;
    dragging = true;
    lastX = e.screenX;
    lastY = e.screenY;
  }, true);
  document.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    accX += e.screenX - lastX;
    accY += e.screenY - lastY;
    lastX = e.screenX;
    lastY = e.screenY;
    if (!rafId) {
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        if (accX || accY) {
          post('win:move:' + Math.round(accX) + ',' + Math.round(accY));
          accX = 0;
          accY = 0;
        }
      });
    }
  }, true);
  document.addEventListener('mouseup', () => { dragging = false; }, true);
  document.addEventListener('dblclick', (e) => {
    if (e.clientY <= TOP_DRAG_HEIGHT && !isInteractive(e.target)) {
      post('win:max');
    }
  }, true);

  // Auto-read watcher
  const REPLY_SELECTORS = [
    'chat-message .to-user-message-card-content .message-text-content',
    'chat-message .to-user-container .message-text-content',
    'chat-message .to-user-message-card-content',
    'chat-message .to-user-container',
    '.to-user-message-card-content',
    '.to-user-container .message-content',
  ];
  const baseline = new WeakSet();
  const spokenMap = new WeakMap();
  let lastUrl = location.href;
  let baselineReady = false;
  let baselineTimer = null;
  let lastSpokenGlobal = '';
  let pendingEl = null;
  let pendingText = '';
  let stableTimer = null;

  function getReplyInfo() {
    for (const sel of REPLY_SELECTORS) {
      const list = document.querySelectorAll(sel);
      if (list && list.length > 0) return { selector: sel, nodes: Array.from(list) };
    }
    return { selector: '', nodes: [] };
  }

  function extractCleanText(el) {
    if (!el) return '';
    const clone = el.cloneNode(true);
    const drop = clone.querySelectorAll(
      'button, mat-icon, .citation-marker, source-inline-chip, sup, [aria-hidden="true"], [role="button"], .action-buttons, .message-actions, mat-expansion-panel, .thinking-container, .thought-container, .thoughts-container, [class*="thought"], [class*="thinking"], [class*="reasoning"]'
    );
    for (const d of drop) d.remove();
    return (clone.textContent || '')
      .replace(/\s+/g, ' ')
      .replace(/\s*([，。！？；：、,.!?;:])\s*/g, '$1')
      .trim();
  }

  function isStatusPlaceholder(txt) {
    if (!txt || txt.length < 2) return true;
    if (txt.length <= 45 && /^(正在|思考中|加载中|扫描|搜索|查找|分析|阅读|整理|生成|检索|梳理|总结中|Thinking|Searching|Scanning|Generating|Analyzing|Reading|Loading|Refining|Gathering)/i.test(txt)) return true;
    if (txt.length <= 30 && /(扫描文本|查找来源|搜索来源|思考中|生成中|正在思考|正在生成|正在检索|\.\.\.$|…$)/.test(txt)) return true;
    return false;
  }

  function snapshotBaseline() {
    const info = getReplyInfo();
    if (info.nodes.length === 0) {
      baselineReady = false;
      if (baselineTimer) clearTimeout(baselineTimer);
      baselineTimer = setTimeout(snapshotBaseline, 1200);
      return;
    }
    for (const n of info.nodes) baseline.add(n);
    baselineReady = true;
    pendingEl = null;
    pendingText = '';
    if (stableTimer) { clearTimeout(stableTimer); stableTimer = null; }
  }

  function tick() {
    ensureBar();
    if (!IS_NLM) return;
    if (location.href !== lastUrl) {
      lastUrl = location.href;
      baselineReady = false;
      lastSpokenGlobal = '';
      post('tts:stop');
      setTimeout(snapshotBaseline, 1200);
      return;
    }
    const info = getReplyInfo();
    if (!baselineReady) { snapshotBaseline(); return; }
    if (!isEnabled() || info.nodes.length === 0) return;

    const latest = info.nodes[info.nodes.length - 1];
    if (baseline.has(latest)) return;
    const txt = extractCleanText(latest);
    if (isStatusPlaceholder(txt)) {
      if (pendingEl === latest && stableTimer) { clearTimeout(stableTimer); stableTimer = null; }
      pendingEl = null;
      pendingText = '';
      return;
    }
    if (txt === (spokenMap.get(latest) || '')) return;
    if (latest !== pendingEl || txt !== pendingText) {
      pendingEl = latest;
      pendingText = txt;
      if (stableTimer) clearTimeout(stableTimer);
      stableTimer = setTimeout(() => {
        const targetEl = pendingEl;
        const finalTxt = extractCleanText(targetEl);
        pendingEl = null;
        pendingText = '';
        stableTimer = null;
        if (!targetEl || !isEnabled() || isStatusPlaceholder(finalTxt)) return;
        if (finalTxt === lastSpokenGlobal) return;
        lastSpokenGlobal = finalTxt;
        spokenMap.set(targetEl, finalTxt);
        speakText(finalTxt);
      }, 1800);
    }
  }

  setInterval(tick, 1000);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      try { ensureBar(); } catch (e) {}
      if (IS_NLM) snapshotBaseline();
    }, { once: true });
  } else {
    try { ensureBar(); } catch (e) {}
    if (IS_NLM) snapshotBaseline();
  }
})();
"""


class CdpBridge:
    def __init__(self, win: X11WindowController, tts: TtsWorker):
        self.win = win
        self.tts = tts
        self.active_ws = set()
        self.attached_targets = set()
        self.loop = None
        self.cdp_ok = False

    def push_wav(self, gen: int, b64: str):
        if not self.loop:
            return
        expr = f"window.__nlmPlayWav && window.__nlmPlayWav({int(gen)}, {json.dumps(b64)});"
        for ws in list(self.active_ws):
            asyncio.run_coroutine_threadsafe(self._eval_safe(ws, expr), self.loop)

    def stop_audio(self):
        if not self.loop:
            return
        expr = "window.__nlmStopAudio && window.__nlmStopAudio();"
        for ws in list(self.active_ws):
            asyncio.run_coroutine_threadsafe(self._eval_safe(ws, expr), self.loop)

    async def _eval_safe(self, ws, expr: str):
        try:
            await ws.send(json.dumps({"id": 9999, "method": "Runtime.evaluate", "params": {"expression": expr}}))
        except Exception:
            pass

    def _handle_post(self, payload: str):
        if payload == "win:min":
            threading.Thread(target=self.win.minimize, daemon=True).start()
        elif payload == "win:max":
            threading.Thread(target=self.win.toggle_maximize, daemon=True).start()
        elif payload == "win:close":
            threading.Thread(target=self.win.close, daemon=True).start()
        elif payload.startswith("win:move:"):
            try:
                dx_s, dy_s = payload[len("win:move:"):].split(",", 1)
                threading.Thread(target=self.win.move_by, args=(int(dx_s), int(dy_s)), daemon=True).start()
            except Exception:
                pass
        elif payload == "tts:stop":
            self.tts.stop_all()
        elif payload.startswith("tts:speak:"):
            self.tts.enqueue(payload[len("tts:speak:"):])

    async def _attach_target(self, target_id: str, ws_url: str):
        self.attached_targets.add(target_id)
        try:
            async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
                self.active_ws.add(ws)
                self.cdp_ok = True
                seq = 1

                async def send_cmd(method, params=None):
                    nonlocal seq
                    mid = seq
                    seq += 1
                    await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))

                await send_cmd("Page.enable")
                await send_cmd("Runtime.enable")
                await send_cmd("Runtime.addBinding", {"name": "__nlmPost"})
                await send_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": INJECT_JS})
                await send_cmd("Runtime.evaluate", {"expression": INJECT_JS})

                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    if msg.get("method") == "Runtime.bindingCalled":
                        p = msg.get("params", {})
                        if p.get("name") == "__nlmPost":
                            self._handle_post(str(p.get("payload", "")))
        except Exception:
            pass
        finally:
            self.active_ws = {w for w in self.active_ws if not w.closed}
            self.attached_targets.discard(target_id)

    async def run(self, stop_event: threading.Event):
        self.loop = asyncio.get_running_loop()
        while not stop_event.is_set():
            self.win.find_and_strip()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                for t in targets:
                    if t.get("type") != "page":
                        continue
                    tid = t.get("id")
                    ws_url = t.get("webSocketDebuggerUrl")
                    if tid and ws_url and tid not in self.attached_targets:
                        asyncio.create_task(self._attach_target(tid, ws_url))
            except Exception:
                pass
            await asyncio.sleep(0.6)


def start_debug_server(win: X11WindowController, tts: TtsWorker, cdp: CdpBridge):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/debug/status"):
                payload = {
                    "ok": True,
                    "wid": win.wid,
                    "wm_class": win.wm_class,
                    "undecorated": win.undecorated,
                    "cdp_connected": cdp.cdp_ok,
                    "attached_pages": len(cdp.attached_targets),
                    "tts_port_open": _port_open(TTS_PORT),
                    "speaking": tts.speaking,
                    "player": "chromium_webaudio",
                    "logs": tts.logs[-15:],
                }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    def run():
        try:
            ThreadingHTTPServer(("127.0.0.1", DEBUG_PORT), Handler).serve_forever()
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()


def main():
    ensure_system_frame_pref()

    win = X11WindowController()
    cdp_holder = [None]
    tts = TtsWorker(
        on_wav_ready=lambda gen, b64: cdp_holder[0] and cdp_holder[0].push_wav(gen, b64),
        on_stop_audio=lambda: cdp_holder[0] and cdp_holder[0].stop_audio(),
    )
    cdp = CdpBridge(win, tts)
    cdp_holder[0] = cdp

    tts.ensure_server()
    start_debug_server(win, tts, cdp)

    stop_event = threading.Event()
    cdp_thread = threading.Thread(target=lambda: asyncio.run(cdp.run(stop_event)), daemon=True)
    cdp_thread.start()

    chromium_cmd = [
        find_chromium_bin(),
        f"--app={TARGET_URL}",
        f"--user-data-dir={PROFILE_DIR}",
        f"--remote-debugging-port={CDP_PORT}",
        "--remote-debugging-address=127.0.0.1",
        "--class=NotebookLM",
        "--name=NotebookLM",
    ]
    if os.environ.get("NLM_NO_SANDBOX", "1") != "0":
        chromium_cmd.insert(1, "--no-sandbox")
    proc = subprocess.Popen(chromium_cmd)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
    finally:
        stop_event.set()
        tts.shutdown()


if __name__ == "__main__":
    main()
