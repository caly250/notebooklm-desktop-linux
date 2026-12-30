#!/usr/bin/env python3
"""Pure ORT-CPU MyGO / Soyo Bert-VITS2 v2.3 TTS HTTP Server (ARM64/Linux friendly).

Adapted from caly250/notebooklm-desktop-webview2 tts/mygo_ov_server.py:
  - vits_enc_dp.onnx : ORT CPU (dynamic exact length)
  - vits_flow.onnx   : ORT CPU (dynamic exact length, zero padding leak)
  - vits_dec.onnx    : ORT CPU (replaces OpenVINO GPU for ARM64 / headless Linux)
  - zh_bert.onnx     : optional ORT CPU (auto-fallback to zero-BERT if absent)

HTTP API:
  GET  /health  -> JSON status
  POST /tts     -> JSON {"text": "...", "speaker": "...", "length_scale": ...} -> audio/wav
  POST /cancel  -> interrupts pending synthesis requests
"""

import argparse
import io
import json
import os
import re
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import onnxruntime as ort

TTS_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(TTS_DIR, "config.json")


def load_server_config():
    cfg = {
        "model_dir": "model",
        "speaker": "soyo_zh",
        "num_threads": 6,
        "length_scale": 0.95,
        "noise_scale": 0.3,
        "port": 18765,
        "use_bert": True,
        "clarity_db": 3.5,
        "output_sr": 48000,
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k in list(cfg.keys()):
                if k in data and data[k] is not None:
                    cfg[k] = data[k]
        except Exception as e:
            print(f"[soyo_ort] config load warning: {e}", flush=True)
    return cfg


SERVER_CFG = load_server_config()
MODEL_DIR = (
    SERVER_CFG["model_dir"]
    if os.path.isabs(SERVER_CFG["model_dir"])
    else os.path.join(TTS_DIR, SERVER_CFG["model_dir"])
)
if os.path.isdir(MODEL_DIR) and MODEL_DIR not in sys.path:
    sys.path.insert(0, MODEL_DIR)

from text.symbols import symbols
from text import chinese as zh_frontend

SYMBOL_TO_ID = {s: i for i, s in enumerate(symbols)}

LETTER_ZH = {
    "A": "诶", "B": "必", "C": "西", "D": "迪", "E": "一", "F": "艾夫", "G": "吉",
    "H": "艾尺", "I": "艾", "J": "杰", "K": "开", "L": "艾勒", "M": "艾姆", "N": "恩",
    "O": "欧", "P": "批", "Q": "丘", "R": "阿尔", "S": "艾丝", "T": "踢", "U": "优",
    "V": "维", "W": "达布溜", "X": "艾克斯", "Y": "歪", "Z": "贼",
}

WORD_ZH = {
    "NOTEBOOKLM": "笔记本",
    "NOTEBOOK": "笔记本",
    "INTEL": "英特尔",
    "WINDOWS": "温斗斯",
    "LINUX": "里纳克斯",
    "PYTHON": "派森",
    "PDF": "批、迪、艾夫",
    "API": "诶、批、艾",
    "AI": "诶、艾",
    "GPU": "吉、批、优",
    "CPU": "西、批、优",
    "NPU": "恩、批、优",
}


def ascii_to_zh(text):
    def repl(m):
        w = m.group(0)
        up = w.upper()
        if up in WORD_ZH:
            return WORD_ZH[up]
        if len(w) <= 5:
            return "，" + "，".join(LETTER_ZH.get(ch, ch) for ch in up) + "，"
        return ""

    s = re.sub(r"[A-Za-z]+", repl, text)
    s = re.sub(r"[，、]+", lambda m: "，" if "，" in m.group(0) else m.group(0), s)
    s = re.sub(r"([，。、！？；])\1+", r"\1", s)
    s = re.sub(r"^，+|，+$", "", s)
    return s


def intersperse(lst, item):
    result = [item] * (len(lst) * 2 + 1)
    result[1::2] = lst
    return result


def clean_and_encode_zh(text, add_blank=True):
    text = text.strip()
    if not text:
        return [], [], [], "", None

    spoken = ascii_to_zh(text)
    norm = zh_frontend.text_normalize(spoken)
    if not norm:
        return [], [], [], "", None

    w2p_raw = None
    try:
        phs, tns, w2p_raw = zh_frontend.g2p(norm)
    except Exception:
        phs, tns, _ = zh_frontend._g2p([norm])
        phs = ["_"] + phs + ["_"]
        tns = [0] + tns + [0]

    phone_ids = [SYMBOL_TO_ID[x] for x in phs if x in SYMBOL_TO_ID]
    tone_ids = [tn for x, tn in zip(phs, tns) if x in SYMBOL_TO_ID]
    lang_ids = [0] * len(phone_ids)

    if len(phone_ids) <= 2:
        return [], [], [], "", None

    w2p_blank = None
    if add_blank:
        phone_ids = intersperse(phone_ids, 0)
        tone_ids = intersperse(tone_ids, 0)
        lang_ids = intersperse(lang_ids, 0)
        if w2p_raw is not None and len(w2p_raw) == len(norm) + 2:
            cand = [w * 2 for w in w2p_raw]
            cand[0] += 1
            if sum(cand) == len(phone_ids):
                w2p_blank = cand
    elif w2p_raw is not None and len(w2p_raw) == len(norm) + 2 and sum(w2p_raw) == len(phone_ids):
        w2p_blank = list(w2p_raw)

    return phone_ids, tone_ids, lang_ids, norm, w2p_blank


def generate_path_np(duration, mask):
    b, _, t_y, t_x = mask.shape
    cum_dur = np.cumsum(duration, axis=-1).reshape(b * t_x)
    idx = np.arange(t_y, dtype=np.float32)[None, :]
    path = (idx < cum_dur[:, None]).astype(np.float32)
    path = path.reshape(b, t_x, t_y).transpose(0, 2, 1)
    path[:, :, 1:] = path[:, :, 1:] - path[:, :, :-1]
    return path[:, None, :, :] * mask


def apply_vocal_clarity(audio, sr=44100, shelf_hz=3200.0, gain_db=3.5, hp_hz=85.0):
    arr = np.asarray(audio, dtype=np.float32)
    if arr.size < 64 or gain_db <= 0.0:
        return arr
    x = arr.astype(np.float64)
    n = x.size
    freqs = np.fft.rfftfreq(n, d=1.0 / float(sr))
    hp = 1.0 / np.sqrt(1.0 + (hp_hz / np.maximum(freqs, 1.0)) ** 4)
    hp[0] = 0.0
    g_lin = 10.0 ** (gain_db / 20.0)
    t = (freqs / shelf_hz) ** 2
    shelf = 1.0 + (g_lin - 1.0) * (t / (1.0 + t))
    spec = np.fft.rfft(x) * (hp * shelf)
    y = np.fft.irfft(spec, n=n)
    pk = float(np.max(np.abs(y)))
    if pk > 0.95:
        y = y * (0.95 / pk)
    return y.astype(np.float32)


def pcm_to_wav_bytes(audio, sr):
    arr = np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0)
    pcm = (arr * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class SoyoOrtEngine:
    def __init__(self, cfg, model_dir):
        self.cfg = cfg
        self.model_dir = model_dir
        self.num_threads = int(cfg.get("num_threads", 6))
        self.want_bert = bool(cfg.get("use_bert", True))
        self.default_speaker = cfg.get("speaker", "soyo_zh")
        self.default_length_scale = float(cfg.get("length_scale", 0.95))
        self.default_noise_scale = float(cfg.get("noise_scale", 0.3))
        self.clarity_db = float(cfg.get("clarity_db", 3.5))
        self.output_sr = int(cfg.get("output_sr", 48000))

        self.ready = False
        self.error = None
        self.active_device = "ORT_CPU"
        self.bert_device = "disabled"
        self.sample_rate = 44100
        self.add_blank = True
        self.hop_length = 512
        self.inter_channels = 192
        self.gin_channels = 512
        self.spk2id = {}
        self.vocab = None
        self.unk_id = 100
        self.cls_id = 101
        self.sep_id = 102
        self.sess_enc = None
        self.sess_flow = None
        self.sess_dec = None
        self.sess_bert = None
        self.lock = threading.Lock()
        self.cancel_gen = 0
        self.recent_stats = []

    def _make_opts(self):
        so = ort.SessionOptions()
        so.intra_op_num_threads = self.num_threads
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        return so

    def _load_bert(self):
        if not self.want_bert:
            self.bert_device = "disabled"
            return
        bert_path = os.path.join(self.model_dir, "zh_bert.onnx")
        vocab_path = os.path.join(self.model_dir, "vocab.txt")
        if not (os.path.exists(bert_path) and os.path.exists(vocab_path)):
            print("[soyo_ort] zh_bert.onnx or vocab.txt not found; using zero-BERT", flush=True)
            self.bert_device = "zero"
            return
        try:
            vocab = {}
            with open(vocab_path, "r", encoding="utf-8") as f:
                for idx, line in enumerate(f):
                    vocab[line.rstrip("\n")] = idx
            self.vocab = vocab
            self.unk_id = vocab.get("[UNK]", 100)
            self.cls_id = vocab.get("[CLS]", 101)
            self.sep_id = vocab.get("[SEP]", 102)
            self.sess_bert = ort.InferenceSession(
                bert_path, sess_options=self._make_opts(), providers=["CPUExecutionProvider"]
            )
            self.bert_device = "ORT_CPU"
        except Exception as e:
            print(f"[soyo_ort] zh_bert load error (falling back to zero-BERT): {e}", flush=True)
            self.sess_bert = None
            self.bert_device = "zero"

    def _compute_zh_bert(self, norm_text, w2p_blank, T):
        if self.sess_bert is None or not w2p_blank or self.vocab is None:
            return np.zeros((1, 1024, T), dtype=np.float32)
        try:
            ids = (
                [self.cls_id]
                + [self.vocab.get(ch.lower(), self.unk_id) for ch in norm_text]
                + [self.sep_id]
            )
            n = len(ids)
            inp = np.array([ids], dtype=np.int64)
            mask = np.ones((1, n), dtype=np.int64)
            ttype = np.zeros((1, n), dtype=np.int64)
            raw_hid = np.asarray(
                self.sess_bert.run(
                    None,
                    {"input_ids": inp, "attention_mask": mask, "token_type_ids": ttype},
                )[0],
                dtype=np.float32,
            )
            hid = raw_hid[0, :n, :] if raw_hid.ndim == 3 else raw_hid[:n, :]
            if not np.isfinite(hid).all():
                return np.zeros((1, 1024, T), dtype=np.float32)
            feats = [np.repeat(hid[i : i + 1], w2p_blank[i], axis=0) for i in range(len(w2p_blank))]
            out = np.concatenate(feats, axis=0).T[None, :, :].astype(np.float32)
            if out.shape[2] != T:
                return np.zeros((1, 1024, T), dtype=np.float32)
            return out
        except Exception as e:
            print(f"[soyo_ort] zh_bert infer warning: {e}", flush=True)
            return np.zeros((1, 1024, T), dtype=np.float32)

    def load(self):
        t0 = time.time()
        try:
            hps_path = os.path.join(self.model_dir, "config.json")
            enc_path = os.path.join(self.model_dir, "vits_enc_dp.onnx")
            flow_path = os.path.join(self.model_dir, "vits_flow.onnx")
            dec_path = os.path.join(self.model_dir, "vits_dec.onnx")

            with open(hps_path, "r", encoding="utf-8") as f:
                hps = json.load(f)
            self.sample_rate = int(hps["data"]["sampling_rate"])
            self.add_blank = bool(hps["data"].get("add_blank", True))
            self.hop_length = int(hps["data"].get("hop_length", 512))
            self.inter_channels = int(hps["model"].get("inter_channels", 192))
            self.gin_channels = int(hps["model"].get("gin_channels", 512))
            self.spk2id = {k: int(v) for k, v in hps["data"]["spk2id"].items()}

            print("[soyo_ort] warming jieba...", flush=True)
            _ = zh_frontend.g2p(zh_frontend.text_normalize("你好。"))

            print(f"[soyo_ort] loading ONNX models on ORT CPU ({self.num_threads} threads)...", flush=True)
            so = self._make_opts()
            self.sess_enc = ort.InferenceSession(enc_path, sess_options=so, providers=["CPUExecutionProvider"])
            self.sess_flow = ort.InferenceSession(flow_path, sess_options=so, providers=["CPUExecutionProvider"])
            self.sess_dec = ort.InferenceSession(dec_path, sess_options=so, providers=["CPUExecutionProvider"])
            self._load_bert()

            _ = self._synth_one("你好。", self.default_speaker, self.default_length_scale)

            self.ready = True
            self.error = None
            print(
                f"[soyo_ort] READY in {time.time() - t0:.2f}s device={self.active_device} "
                f"bert={self.bert_device} spk={self.default_speaker} spk2id={self.spk2id}",
                flush=True,
            )
        except Exception as e:
            self.error = str(e)
            self.ready = False
            print(f"[soyo_ort] LOAD ERROR: {e}", flush=True)

    def _synth_one(self, text, speaker, length_scale):
        phone, tone, language, norm_text, w2p_blank = clean_and_encode_zh(
            text, add_blank=self.add_blank
        )
        if not phone:
            return np.zeros((0,), dtype=np.float32)

        sid_val = self.spk2id.get(speaker, next(iter(self.spk2id.values()), 0))
        sid = np.array([sid_val], dtype=np.int64)
        T = len(phone)
        x = np.array([phone], dtype=np.int64)
        x_lengths = np.array([T], dtype=np.int64)
        tone_arr = np.array([tone], dtype=np.int64)
        lang_arr = np.array([language], dtype=np.int64)
        zeros_b = np.zeros((1, 1024, T), dtype=np.float32)
        zh_bert = self._compute_zh_bert(norm_text, w2p_blank, T)

        m_p, logs_p, x_mask, logw, g = self.sess_enc.run(
            None,
            {
                "x": x,
                "x_lengths": x_lengths,
                "sid": sid,
                "tone": tone_arr,
                "language": lang_arr,
                "bert": zh_bert,
                "ja_bert": zeros_b,
                "en_bert": zeros_b,
            },
        )
        w = np.exp(logw) * x_mask * float(length_scale)
        w_ceil = np.ceil(w)
        y_len = max(1, int(np.sum(w_ceil)))

        y_mask = np.ones((1, 1, y_len), dtype=np.float32)
        attn_mask = (x_mask[:, :, None, :] * y_mask[:, :, :, None]).astype(np.float32)
        attn = generate_path_np(w_ceil, attn_mask).squeeze(1)

        m_p_y = np.matmul(attn, m_p.transpose(0, 2, 1)).transpose(0, 2, 1)
        logs_p_y = np.matmul(attn, logs_p.transpose(0, 2, 1)).transpose(0, 2, 1)
        z_p = (
            m_p_y
            + np.random.randn(*m_p_y.shape).astype(np.float32)
            * np.exp(logs_p_y)
            * self.default_noise_scale
        ).astype(np.float32)

        z = self.sess_flow.run(None, {"z_p": z_p, "y_mask": y_mask, "g": g})[0]
        audio = self.sess_dec.run(None, {"z": z, "g": g})[0]
        return np.asarray(audio, dtype=np.float32)[0, 0]

    def synthesize(self, text, speaker=None, length_scale=None, req_gen=None):
        spk = speaker if speaker in self.spk2id else self.default_speaker
        ls = float(length_scale) if length_scale is not None else self.default_length_scale
        with self.lock:
            if req_gen is not None and req_gen != self.cancel_gen:
                return None, 0.0
            t0 = time.time()
            audio = self._synth_one(text, spk, ls)
            if self.clarity_db > 0.0 and audio is not None and len(audio) > 0:
                audio = apply_vocal_clarity(audio, sr=self.sample_rate, gain_db=self.clarity_db)
            elapsed = time.time() - t0
            dur = float(len(audio)) / float(self.sample_rate) if audio is not None else 0.0
            rtf = elapsed / dur if dur > 0 else 0.0
            self.recent_stats.append({"dur": round(dur, 3), "elapsed": round(elapsed, 3), "rtf": round(rtf, 3), "text": text[:30]})
            self.recent_stats = self.recent_stats[-10:]
            return audio, elapsed


ENGINE = SoyoOrtEngine(SERVER_CFG, MODEL_DIR)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send_json(
                200,
                {
                    "ok": True,
                    "ready": ENGINE.ready,
                    "engine": "soyo_ort_cpu",
                    "device": ENGINE.active_device,
                    "threads": ENGINE.num_threads,
                    "use_bert": bool(ENGINE.sess_bert is not None),
                    "bert_device": ENGINE.bert_device,
                    "speaker": ENGINE.default_speaker,
                    "spk2id": ENGINE.spk2id,
                    "sample_rate": ENGINE.sample_rate,
                    "recent_stats": ENGINE.recent_stats,
                    "error": ENGINE.error,
                },
            )
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path.startswith("/cancel"):
            ENGINE.cancel_gen += 1
            self._send_json(200, {"ok": True})
            return

        if self.path.startswith("/tts"):
            if not ENGINE.ready:
                self._send_json(503, {"ok": False, "error": ENGINE.error or "model loading"})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json(400, {"ok": False, "error": f"bad json: {e}"})
                return

            text = str(data.get("text", "")).strip()
            if not text:
                self._send_json(400, {"ok": False, "error": "empty text"})
                return
            speaker = data.get("speaker")
            length_scale = data.get("length_scale")
            my_gen = ENGINE.cancel_gen

            try:
                audio, elapsed = ENGINE.synthesize(
                    text, speaker=speaker, length_scale=length_scale, req_gen=my_gen
                )
            except Exception as e:
                print(f"[soyo_ort] synth error: {e}", flush=True)
                self._send_json(500, {"ok": False, "error": str(e)})
                return

            if audio is None or audio.size == 0:
                self._send_json(204, {"ok": False, "error": "cancelled or empty"})
                return

            dur = float(len(audio)) / float(ENGINE.sample_rate)
            rtf = elapsed / dur if dur > 0 else 0.0
            print(
                f"[soyo_ort] bert={ENGINE.bert_device} dur={dur:.2f}s el={elapsed:.3f}s rtf={rtf:.3f} text={text[:40]}",
                flush=True,
            )
            out_sr = ENGINE.output_sr if ENGINE.output_sr > 0 else ENGINE.sample_rate
            if out_sr != ENGINE.sample_rate and len(audio) > 1:
                n_out = int(round(len(audio) * out_sr / ENGINE.sample_rate))
                xp = np.linspace(0.0, 1.0, len(audio), dtype=np.float64)
                x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float64)
                audio_out = np.interp(x_new, xp, audio.astype(np.float64)).astype(np.float32)
            else:
                audio_out = audio
                out_sr = ENGINE.sample_rate
            wav_bytes = pcm_to_wav_bytes(audio_out, out_sr)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.send_header("X-Audio-Duration", f"{dur:.3f}")
                self.send_header("X-Synth-Elapsed", f"{elapsed:.3f}")
                self.send_header("X-RTF", f"{rtf:.3f}")
                self.end_headers()
                self.wfile.write(wav_bytes)
            except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
                pass
            return

        self._send_json(404, {"ok": False, "error": "not found"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(SERVER_CFG.get("port", 18765)))
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    loader = threading.Thread(target=ENGINE.load, daemon=True)
    loader.start()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[soyo_ort] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
