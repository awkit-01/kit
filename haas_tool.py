#!/usr/bin/env python3
"""haas_tool.py - 「VoiceOn mini」の聞き取りを Haas-ja-v1.5 でもできるようにする（Windows・Python 3.11 用）

先に voice_check.py と voice_tool.py が入っていること。部品は足さない（前に入れた物だけで動く）。
使い方（作業フォルダの直下で）:
  python _inbox\\haas_tool.py        認識モデル（約680MB）を取り、tools\\voice に自分を置き、この PC での速さを測る。まだ替えない
  python _inbox\\haas_tool.py --on   「話す」を Haas に替える
  python _inbox\\haas_tool.py --off  「話す」を前の reazon に戻す
替えた後は、VoiceOn mini の窓を1回閉じて、印から開き直す。会議の文字起こしは替わらない（reazon のまま）。

通信するのは、認識モデル（huggingface.co）を取る時だけ。声は外へ出さない。

聞き取りの所（Mel・Decoder・join_pieces）は、Third Intelligence の Haas-ASR の ondevice/common と ondevice/onnx
（https://github.com/third-intelligence/Haas-ASR ・Apache License 2.0）を、要る所だけに縮めて1つのファイルに書き直した物。
認識モデル Haas-ja-v1.5 も同じ所の物（Apache License 2.0）。 http://www.apache.org/licenses/LICENSE-2.0
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import traceback

RATE = 16000
WINDOWS = os.name == "nt"
THIS = os.path.abspath(__file__)
REPO, COMMIT = "third-intelligence/Haas-ja-v1.5-ONNX", "c456bae7792f550169e40c6141ce311f112795c7"
FILES = [       # (ファイル, 大きさ, SHA-256)  小さい順に取る
    ("config.json", 829, "e3ccbbed7eb0e69088bfe80bf33a5daa1784875af8fda99095614c22bcd5c7b9"),
    ("mel_window.f32", 1600, "6a66c2c694505b41b8987c4885a618e1a32612b43a4935a208a3c9c956b22d02"),
    ("vocab.json", 23661, "156c91933e9297a962ace483cf6a82af744e973c68ed6087b9b283ea0ed5c0d0"),
    ("mel_filterbank.f32", 131584, "eb5cf9eb93b8038062ebc849b14ec85098abe1c915bc22262be8ad336bcf563a"),
    ("encoder.onnx", 1046376, "b273cdd8d185dfcac1814fde5bf7065af3f0f98fd699ddc6eb796c31fbbd80a1"),
    ("decoder.bin", 25019004, "204b6001f3b2e7b7bd0e1092f74b2ce65eac72ba6fb7016ea93a9c59aa74a02a"),
    ("encoder_weights.bin", 655100928, "5bdc29727071800d5164282b04024703d8bda5e4eeae5b8d5db9a57f3fc9072d")]


# ==== 聞き取り（voice_tool.py が読み込んで使う） ====
class Mel:
    """音（float32・16000Hz）を、認識モデルに渡す形（[128, こま]）にする。"""

    def __init__(self, folder, c):
        import numpy as np
        self.np, self.c = np, c
        window = np.fromfile(os.path.join(folder, "mel_window.f32"), "<f4")
        self.bank = np.fromfile(os.path.join(folder, "mel_filterbank.f32"), "<f4").reshape(c["n_mels"], c["n_fft"] // 2 + 1)
        self.window = np.zeros(c["n_fft"], np.float32)
        left = (c["n_fft"] - window.size) // 2
        self.window[left:left + window.size] = window

    def __call__(self, x):
        np, c = self.np, self.c
        frames, half = len(x) // c["hop"], c["n_fft"] // 2
        sig = np.zeros(len(x) + 2 * half, np.float32)
        sig[half] = x[0]
        sig[half + 1:half + len(x)] = x[1:] - c["preemph"] * x[:-1]
        rows = np.lib.stride_tricks.sliding_window_view(sig, c["n_fft"])[::c["hop"]][:frames]
        spec = np.fft.rfft(rows * self.window, axis=1)
        power = spec.real.astype(np.float32) ** 2 + spec.imag.astype(np.float32) ** 2
        mel = np.log(self.bank @ power.T + np.float32(c["log_guard"])).astype(np.float64)
        mean = mel.mean(axis=1, keepdims=True)
        std = np.sqrt(((mel - mean) ** 2).sum(axis=1, keepdims=True) / max(1, frames - 1))
        return ((mel - mean) / (std + c["std_eps"])).astype(np.float32)


class Decoder:
    """decoder.bin の重みで、認識モデルの出力（[こま, 640]）を語の番号の列にする（いちばん確からしい物を順に選ぶ）。"""
    HEAD = "<4s12I2f"

    def __init__(self, path, durations, most):
        import numpy as np
        self.np, self.durations, self.most = np, durations, most
        with open(path, "rb") as f:
            raw = f.read()
        magic, ver, layers, D, H, K, V, W, last, J, self.blank, nd, modes, self.eps, self.qk = struct.unpack_from(self.HEAD, raw)
        if (magic, ver) != (b"HKDA", 1):
            raise ValueError("decoder.bin の形が違う")
        buf, at = np.frombuffer(raw, "<f4", offset=struct.calcsize(self.HEAD)), 0

        def take(*shape):
            nonlocal at
            n = math.prod(shape)
            at += n
            return np.ascontiguousarray(buf[at - n:at].reshape(shape), np.float32)
        HK, HV = H * K, H * V
        self.shape = H, K, V, W, HK, HV
        self.embed, self.modes = take(self.blank + 1, D), take(modes, D)
        self.layers = [dict(nw=take(D), nb=take(D), inp=take(2 * HK + HV + 2 * V + H, D), q=take(HK, W), k=take(HK, W), v=take(HV, W),
                            f1=take(HK, V), a=np.exp(take(H))[:, None], dt=take(HK), g1=take(HV, V), gb=take(HV), on=take(V), o=take(D, HV))
                       for _ in range(layers)]
        self.last = (take(D), take(D)) if last else None
        self.pw, self.pb = take(J, D), take(J)
        self.ow, self.ob = take(self.blank + 1 + nd, J), take(self.blank + 1 + nd)
        if at != len(buf):
            raise ValueError("decoder.bin の長さが違う")

    def norm(self, x, w, b):
        d = x - x.mean()
        return d * self.np.float32(1 / math.sqrt(float(d @ d) / x.size + self.eps)) * w + b

    def step(self, state, label, mode):
        """語を1つ進めた後の、次を選ぶための値。state（層ごとの覚え）は中で書き換える。"""
        np = self.np
        H, K, V, W, HK, HV = self.shape

        def sig(x):
            return np.float32(1) / (np.float32(1) + np.exp(-x))

        def conv(x, keep, w):
            keep[:, :-1] = keep[:, 1:]
            keep[:, -1] = x
            y = (keep * w).sum(axis=1)
            return y * sig(y)
        x = self.embed[label] + self.modes[mode]
        for L, (cq, ck, cv, S) in zip(self.layers, state):
            p = L["inp"] @ self.norm(x, L["nw"], L["nb"])
            q = conv(p[:HK], cq, L["q"]).reshape(H, K)
            k = conv(p[HK:2 * HK], ck, L["k"]).reshape(H, K)
            v = conv(p[2 * HK:2 * HK + HV], cv, L["v"]).reshape(H, V)
            rest = p[2 * HK + HV:]
            g = (L["f1"] @ rest[:V] + L["dt"]).reshape(H, K)
            gate = sig(L["g1"] @ rest[V:2 * V] + L["gb"]).reshape(H, V)
            beta = sig(rest[2 * V:])
            q = q * (np.float32(1 / math.sqrt(K)) / np.sqrt((q * q).sum(axis=1, keepdims=True) + self.qk))
            k = k / np.sqrt((k * k).sum(axis=1, keepdims=True) + self.qk)
            soft = np.where(g > 20, g, np.log1p(np.exp(np.minimum(g, 20))))
            S *= np.exp(-L["a"] * soft)[:, :, None]
            delta = (v - (k[:, None, :] @ S)[:, 0, :]) * beta[:, None]
            S += k[:, :, None] * delta[:, None, :]
            o = (q[:, None, :] @ S)[:, 0, :]
            o = o / np.sqrt((o * o).mean(axis=1, keepdims=True) + np.float32(self.eps)) * L["on"][None, :] * gate
            x = x + L["o"] @ o.reshape(HV)
        if self.last:
            x = self.norm(x, *self.last)
        return self.pw @ x + self.pb

    def __call__(self, frames, mode):
        np = self.np
        H, K, V, W, HK, HV = self.shape
        state = [(np.zeros((HK, W), np.float32), np.zeros((HK, W), np.float32), np.zeros((HV, W), np.float32),
                  np.zeros((H, K, V), np.float32)) for _ in self.layers]
        pred, out, t, last, again = self.step(state, self.blank, mode), [], 0, -1, 0
        while t < len(frames):
            here = t
            z = self.ow @ np.maximum(frames[t] + pred, np.float32(0)) + self.ob
            label, wide = int(np.argmax(z[:self.blank + 1])), self.durations[int(np.argmax(z[self.blank + 1:]))]
            if label == self.blank:
                t += max(1, wide)
                continue
            t += wide
            out.append(label)
            again = again + 1 if last == here else 1
            last = here
            if self.most is not None and again >= self.most and t == here:      # 同じ所で出し続けない
                t += 1
            pred = self.step(state, label, mode)
        return out


BYTE = re.compile(r"<0x([0-9A-Fa-f]{2})>")


def join_pieces(pieces, marks):
    """語のかけらを文にする。<0xNN> の並びは UTF-8 の文字に戻す。"""
    out, run = [], bytearray()
    for p in list(pieces) + [None]:
        m = BYTE.fullmatch(p) if p else None
        if m:
            run.append(int(m.group(1), 16))
            continue
        if run:
            out.append(run.decode("utf-8", "replace"))
            run.clear()
        if p and p not in ("<s>", "</s>", "<pad>", "<unk>"):
            out.append(p.replace("\u2581", " "))
    s = "".join(out)
    return "".join(c for i, c in enumerate(s) if not (c.isspace() and s[i + 1:i + 2] in marks)).strip()


NAMES = {w.lower(): w for w in (
    "AI API URL PDF SQL USB CPU GPU BI CSV HTML CSS JSON XML PC OS DB ETL DDL DML DWH PR UAT SAP ADF VPN IP OK NG "
    "Excel PowerPoint Word Outlook Teams Windows Python Azure Databricks Synapse Spark Git GitHub Copilot Chrome Edge PowerBI").split()}
SMALL = re.compile(r"(?<![A-Za-z0-9./@_\\-])(?<![A-Za-z0-9.,] )[a-z]+(?![A-Za-z0-9/@_\\-]|\.[A-Za-z0-9]| [A-Za-z0-9])")


def big_names(s):
    """Haas は英字を小文字で書く。よく使う語だけ、いつもの書き方にする（英文・コマンド・ファイル名の中は触らない）。"""
    return SMALL.sub(lambda m: NAMES.get(m.group(), m.group()), s)


class HaasEngine:
    """voice_tool.py の認識の部品と同じ口（joins・silence・fit・run）を持つ。"""
    joins = False
    silence = 700           # この長さ（ミリ秒）の間で声を切って渡す（300 だと、文の途中で切れて誤りが増えた）
    mode = "intended"       # えっと・まあ・あの を省いた文にする（"verbatim" なら言ったまま）

    def __init__(self, folder, threads):
        import numpy as np
        import onnxruntime as ort
        self.np = np
        with open(os.path.join(folder, "config.json"), encoding="utf-8") as f:
            c = json.load(f)
        with open(os.path.join(folder, "vocab.json"), encoding="utf-8") as f:
            self.vocab = json.load(f)
        if c["format"] != 1:
            raise ValueError("認識モデルの形が違う")
        self.mel, self.marks, self.which = Mel(folder, c["mel"]), set(c["punctuation"]), c["modes"].index(self.mode)
        self.decoder = Decoder(os.path.join(folder, "decoder.bin"), c["durations"], c["max_symbols"])
        o = ort.SessionOptions()
        o.intra_op_num_threads, o.inter_op_num_threads = threads, 1
        self.encoder = ort.InferenceSession(os.path.join(folder, "encoder.onnx"), o, providers=["CPUExecutionProvider"])
        n = c["speaker_embedding_dim"]
        self.plain = {"speaker_embedding": np.zeros((1, n), np.float32), "speaker_weight": np.zeros(1, np.float32)}

    def fit(self, hint):
        return ""

    def text(self, x):
        out, n = self.encoder.run(None, dict(mel=self.mel(x)[None], **self.plain))
        frames = self.np.ascontiguousarray(out[0, :int(n[0])], self.np.float32)
        return join_pieces([self.vocab[i] for i in self.decoder(frames, self.which)], self.marks)

    def run(self, samples, hint="", words=False):
        """samples: int16・16000Hz（30秒まで）。[(始まり, 終わり, 文)]"""
        np = self.np
        x = np.concatenate([samples.astype(np.float32) / 32768, np.zeros(int(0.5 * RATE), np.float32)])     # 語尾が切れないように
        return [(0.0, len(samples) / RATE, big_names(self.text(x)))]


# ==== 入れる・替える ====
def verify_self(path):
    """保存が途中で切れていないかを、末尾の行で確かめる。合わなければ理由を出して終わる。"""
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    data = data.replace(b"\r\n", b"\n").rstrip(b"\n") + b"\n"
    cut = data[:-1].rfind(b"\n") + 1
    last = data[cut:].decode("ascii", "replace").strip()
    if last == "# sha256: " + hashlib.sha256(data[:cut]).hexdigest():
        return last[10:16]
    print("動かしません: 末尾の照合が合わない（保存が途中で切れたか、書き換わっている）")
    print("ブラウザで Raw を開き直し、Ctrl+S でもう一度保存してください: " + os.path.basename(path))
    sys.exit(2)


def say(text="", end="\n"):
    print(text, end=end, flush=True)


def one_line(text, limit=300):
    return re.sub(r"\s+", " ", str(text)).strip()[:limit]


def error_text(e):
    return one_line("%s: %s" % (type(e).__name__, e), 600)


def page_text(data):
    """止めるページ（HTML）から、人が読む文だけを取り出す。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp932", "replace")
    text = re.sub(r"(?is)<(script|style)\b.*?(</\1>|$)", " ", text)
    return one_line(re.sub(r"<[^>]*>?", " ", text), 200) or "（文字なし）"


def digest_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


class WrongPage(Exception):
    """頼んだファイルではない物が返ってきた（会社の止めるページなど）。やり直さない。"""


def check_answer(res, head, rest):
    """返ってきた物が、頼んだファイルの続き（rest バイト）かを、書き込む前に見る。"""
    kind = (res.headers.get("Content-Type") or "") if getattr(res, "headers", None) else ""
    length = (res.headers.get("Content-Length") or "") if getattr(res, "headers", None) else ""
    start = head[:300].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if kind.lower().startswith("text/html") or start.startswith((b"<html", b"<!doctype")):
        raise WrongPage("別のページが返ってきた（%s %sバイト）: %s" % (kind, length or len(head), page_text(head)))
    if length.isdigit() and int(length) != rest:
        raise WrongPage("大きさの違う物が返ってきた（%s・%s バイト、待っていたのは %d バイト）。頭の文字: %s" % (
            kind, length, rest, one_line(head[:100].decode("utf-8", "replace"), 100)))


def fetch(url, path, size, digest, label, log, opener=None, waits=(3, 10, 20, 30, 60)):
    """1つのファイルを取って照合する。途中まで取れていれば続きから。取り先は url の1つだけ。"""
    import http.client
    import ssl
    import urllib.error
    import urllib.request
    opener = opener or urllib.request.urlopen
    if os.path.exists(path):
        if os.path.getsize(path) == size and digest_of(path) == digest:
            say("   %s … 前に取った物が使える" % label)
            return
        os.remove(path)
    part, again = path + ".part", 0
    for turn in range(len(waits) + 1):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have > size:
            os.remove(part)
            have = 0
        try:
            if have < size:
                req = urllib.request.Request(url, headers={"Range": "bytes=%d-" % have} if have else {})
                with opener(req, timeout=60) as res:
                    if have and getattr(res, "status", 200) != 206:
                        have = 0                        # 続きからに応じない相手。最初から取り直す
                    data = res.read(1 << 18)
                    check_answer(res, data, size - have)
                    shown, begin, start = 0, time.monotonic(), have
                    with open(part, "ab" if have else "wb") as f:
                        while data:
                            f.write(data)
                            have += len(data)
                            if have > size:
                                raise WrongPage("待っていた物（%d バイト）より大きい物が来た" % size)
                            now = time.monotonic()
                            if now - shown > 1:
                                shown = now
                                say("   %s … %d%% （%.1f MB/秒）   " % (label, have * 100 // size, (have - start) / 1e6 / max(0.1, now - begin)), end="\r")
                            data = res.read(1 << 18)
                if have < size:
                    raise ConnectionError("途中で切れた（%d / %d バイト）" % (have, size))
            if digest_of(part) != digest:
                head = open(part, "rb").read(120)
                os.remove(part)
                again += 1
                if again >= 2:
                    raise ValueError("中身の照合が合わない。頭の文字: " + one_line(head.decode("utf-8", "replace"), 100))
                continue
            os.replace(part, path)
            say("   %s … 取れた                          " % label)
            return
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code not in (408, 429):
                try:
                    body = page_text(e.read(5000))
                except Exception:
                    body = ""
                raise WrongPage("断られた HTTP %s %s: %s" % (e.code, e.reason, body))    # 別の取り先は試さない
            last = e
        except urllib.error.URLError as e:
            if "CERTIFICATE" in str(e).upper() or re.search(r"Tunnel connection failed: 4\d\d", str(e)):
                raise                                   # 証明書が合わない・会社の出口が断った
            last = e
        except ssl.SSLCertVerificationError:
            raise
        except (ssl.SSLError, ConnectionError, TimeoutError, http.client.HTTPException) as e:
            last = e
        log("%s %d回目: %s" % (label, turn + 1, error_text(last)))
        if turn == len(waits):
            raise last
        say("   %s … 切れたので、%d秒あとに続きから取ります" % (label, waits[turn]))
        time.sleep(waits[turn])
    raise ValueError("中身の照合が合わない")


class Home:
    """道具の置き場 <作業フォルダ>\\tools\\voice"""

    def __init__(self, root):
        self.root = root
        self.base = os.path.join(root, "tools", "voice")
        self.models = os.path.join(self.base, "models", "haas")
        self.tool = os.path.join(self.base, "haas_tool.py")
        self.settings = os.path.join(self.base, "settings.json")
        self.speed = os.path.join(self.base, "haas.json")
        self.python = os.path.join(self.base, ".venv", "Scripts" if WINDOWS else "bin", "python.exe" if WINDOWS else "python")

    def log(self, text):
        with open(os.path.join(self.base, "haas_tool.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%m-%d %H:%M:%S ") + text.rstrip() + "\n")

    def whole(self):
        """認識モデルがそろっているか（大きさだけを見る。中身は取った時に照合してある）。"""
        return all(os.path.exists(os.path.join(self.models, f)) and os.path.getsize(os.path.join(self.models, f)) == n for f, n, _ in FILES)


def find_root():
    """作業フォルダ。_inbox に置いた時はその1つ上・tools\\voice に置いた時は2つ上・ほかは今いるフォルダ。"""
    here = os.path.dirname(THIS)
    if os.path.basename(here).lower() == "_inbox":
        return os.path.dirname(here)
    if os.path.basename(here).lower() == "voice" and os.path.basename(os.path.dirname(here)).lower() == "tools":
        return os.path.dirname(os.path.dirname(here))
    return os.getcwd()


def read_settings(path):
    """settings.json の中身。無ければ空。読めない・形が違う時は、消してしまわないように止まる。"""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8-sig") as f:
        own = json.load(f)
    if not isinstance(own, dict):
        raise ValueError("settings.json の形が違う")
    return own


def put(path, data):
    """書いてから付け替える。ほかのソフトが一瞬つかんでいる時は、少し待ってやり直す。"""
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    for turn in range(20):
        try:
            os.replace(path + ".tmp", path)
            return
        except PermissionError:
            if turn == 19:
                raise
            time.sleep(0.1)


def read_speed(home):
    """前に測った結果。測れていない・reazon が動かなかった時は空（この時は替えさせない）。"""
    try:
        with open(home.speed, encoding="utf-8") as f:
            r = json.load(f)
        return r if isinstance(r, dict) and r.get("reazon") and r.get("threads") else {}
    except (OSError, ValueError):
        return {}


def switch(home, on):
    speed = read_speed(home)
    if on and not (home.whole() and os.path.exists(home.tool) and speed):
        say("× まだ替えられません。先に、何も付けずに動かして、最後の「○ 10秒の声を…」まで出してください:  python _inbox\\haas_tool.py")
        return 1
    if on:
        with open(os.path.join(home.base, "voice_tool.py"), encoding="utf-8", errors="replace") as f:
            if "haas_tool" not in f.read():
                say("× voice_tool.py が前の版です。先に、新しい voice_tool.py を入れてください")
                return 1
    try:
        own = read_settings(home.settings)
    except (OSError, ValueError) as e:
        say("× settings.json が読めないので、触りませんでした（%s）: %s" % (error_text(e), home.settings))
        return 1
    try:
        if on:
            if own.get("talk") != "haas":                   # 戻す時のために、前の選び方を覚えておく
                put(home.speed, json.dumps(dict(speed, before=own.get("talk"))).encode())
            own["talk"] = "haas"
        elif own.get("talk") == "haas":
            own["talk"] = speed["before"] if speed.get("before") in ("small", "turbo") else "reazon"
        put(home.settings, json.dumps(dict(own, talk=own.get("talk") or "reazon"), ensure_ascii=False, indent=1).encode("utf-8"))
    except OSError as e:
        say("× 書けませんでした。少し待って、同じ1行をもう一度動かしてください（%s）" % error_text(e))
        return 1
    own["talk"] = own.get("talk") or "reazon"
    say("○ 「話す」を %s に替えました（会議は替わりません）" % own["talk"])
    say("  VoiceOn mini の窓を1回閉じて、印から開き直してください")
    return 0


def time_main():
    """tools\\voice の Python で動かす子。10秒の音を文字にする秒を、今の部品と比べる。声の代わりに、強さの変わる雑音を使う（目安）。"""
    import numpy as np
    sys.path.insert(0, os.getcwd())
    x = np.random.default_rng(1).normal(0, 1, 10 * RATE)
    x = (x * (np.sin(np.arange(len(x)) / RATE * 9) + 1.1) * 2500).clip(-30000, 30000).astype(np.int16)

    def best(engine):
        engine.run(x[:RATE])
        took = []
        for _ in range(3):
            t = time.perf_counter()
            engine.run(x)
            took.append(time.perf_counter() - t)
        return round(sorted(took)[1], 2)
    cores = os.cpu_count() or 4
    base = 0
    try:
        with open("check.json", encoding="utf-8") as f:
            base = int(json.load(f).get("threads") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    base = base or min(8, max(1, cores // 2))
    tried = {n: best(HaasEngine(os.path.join("models", "haas"), n)) for n in sorted({min(4, cores), min(8, cores), base})}
    out = dict(threads=min(tried, key=lambda n: (tried[n], n)), tried=tried, reazon=None)
    try:
        import voice_tool
        out["reazon"] = best(voice_tool.load_engine("reazon", "models", base))
    except Exception as e:
        out["why"] = error_text(e)
    print("RESULT " + json.dumps(out), flush=True)
    return 0


def setup(home, mark):
    say("haas_tool.py 版 " + mark)
    if not os.path.exists(home.python) or not os.path.exists(os.path.join(home.base, "voice_tool.py")):
        say("まだ使えません。先に voice_check.py と voice_tool.py を入れてください: " + home.base)
        return 1
    os.makedirs(home.models, exist_ok=True)
    before = None
    try:                                                    # 測り終わるまでは、替えられないようにしておく（前の選び方だけ覚える）
        with open(home.speed, encoding="utf-8") as f:
            before = json.load(f).get("before")
    except (OSError, ValueError, AttributeError):
        pass
    if os.path.exists(home.speed):
        os.remove(home.speed)
    left = sum(n for f, n, _ in FILES if not os.path.exists(os.path.join(home.models, f)))
    free = shutil.disk_usage(home.models).free
    if left and free < left + 2 * 10 ** 9:
        say("× 空きが足りません（空き %.1fGB・要る %.1fGB）" % (free / 1e9, (left + 2 * 10 ** 9) / 1e9))
        return 1
    say("[1/3] 認識モデルを取ります（約680MB。切れたら、もう一度動かすと続きから）")
    for file, size, digest in FILES:
        try:
            fetch("https://huggingface.co/%s/resolve/%s/Haas-ja-v1.5-int8/%s" % (REPO, COMMIT, file), os.path.join(home.models, file),
                  size, digest, file, home.log)
        except Exception as e:
            home.log(traceback.format_exc())
            say("× %s が取れませんでした: %s" % (file, error_text(e)))
            say("  前の部品のまま使えます。時間を置いて、同じ1行をもう一度動かしてください")
            return 1
    say("[2/3] 自分を置きます")
    try:
        if THIS != os.path.abspath(home.tool):
            with open(THIS, "rb") as f:
                put(home.tool, f.read())
        ignore = os.path.join(home.base, ".gitignore")
        if os.path.exists(ignore):
            with open(ignore, encoding="utf-8", errors="replace") as f:
                old = f.read()
            more = [x for x in ("haas.json", "__pycache__/") if x not in old.split()]
            if more:
                put(ignore, (old.rstrip("\n") + "\n" + "\n".join(more) + "\n").encode("utf-8"))
    except OSError as e:
        say("× 置けませんでした。VoiceOn mini の窓を閉じて、もう一度動かしてください（%s）" % error_text(e))
        return 1
    say("○ " + home.tool)
    say("[3/3] この PC での速さを測ります（1分ほど）")
    try:
        p = subprocess.run([home.python, home.tool, "--time"], cwd=home.base, capture_output=True, timeout=600, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1"))
        rows = [r for r in p.stdout.decode("utf-8", "replace").splitlines() if r.startswith("RESULT ")]
        if not rows:
            home.log(p.stderr.decode("utf-8", "replace"))
            raise RuntimeError("番号 %s %s" % (p.returncode, one_line(p.stderr.decode("utf-8", "replace")[-300:])))
        r = json.loads(rows[-1][7:])
        if not r["reazon"]:                                 # Haas の後に前の部品を読めない PC では、失敗した時に戻れない
            raise RuntimeError("前の部品 reazon を一緒に使えない: " + r.get("why", ""))
    except Exception as e:
        home.log(traceback.format_exc())
        say("× 動きませんでした: %s" % error_text(e))
        say("  前の部品のまま使えます。この画面を写真で送ってください")
        return 1
    put(home.speed, json.dumps(dict(r, before=before)).encode())
    now = r["tried"][str(r["threads"])]
    say("○ 10秒の声を文字にする秒（目安）: 前の reazon %.2f・Haas %.2f（同時に使う数 %d）" % (r["reazon"], now, r["threads"]))
    say("  話している間に先に文字にするので、間を置いて話せば、止めた後の待ちはこれより短くなります")
    say("替える時:  python _inbox\\haas_tool.py --on     戻す時:  python _inbox\\haas_tool.py --off")
    return 0


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="VoiceOn mini の聞き取りに Haas を足す")
    ap.add_argument("--on", action="store_true", help="「話す」を Haas に替える")
    ap.add_argument("--off", action="store_true", help="「話す」を reazon に戻す")
    ap.add_argument("--time", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.time:
        return time_main()
    mark = verify_self(THIS)
    home = Home(find_root())
    if a.on or a.off:
        if not os.path.isdir(home.base):
            say("× tools\\voice がありません。作業フォルダの直下で動かしてください")
            return 1
        return switch(home, a.on)
    return setup(home, mark)


if __name__ == "__main__":
    sys.exit(main())
# sha256: 72462704456d6acb0b7b527e17989657f7b8850b4b26ca9c95a5b4f815d29019
