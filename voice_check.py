#!/usr/bin/env python3
"""voice_check.py - 声を文字にする道具が、この PC で動くかを確かめる（Windows・Python 3.11 用）

使い方（作業フォルダの直下で）:  python _inbox\\voice_check.py

すること: 専用の部品置き場を tools\\voice\\.venv に作る → 部品を入れる → マイクと PC から出る音を短く録る →
認識モデルを3つ取る → 速さと文を並べる → 録音を消す → 結果の表を出す（reports\\voice_check_result.txt にも残す）。

通信するのは、部品（pypi.org）と認識モデル（huggingface.co）を取る時だけ。録った音は外へ出さず、最後に消す。
どこかで失敗しても、その言葉を表に入れて最後まで進む。取得や実行が止められた時は、別の取り先を試さずに終わる。
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata


# ==== 共通0 照合 ここから（2つのファイルで同じ中身） ====
def verify_self(path):
    """保存が途中で切れていないかを、末尾の行で確かめる。合わなければ理由を出して終わる。"""
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    data = data.replace(b"\r\n", b"\n").rstrip(b"\n") + b"\n"
    cut = data[:-1].rfind(b"\n") + 1
    last = data[cut:].decode("ascii", "replace").strip()
    mark = "# sha256: "
    if not last.startswith(mark):
        why = "末尾の照合の行が無い（保存が途中で切れている）"
    elif hashlib.sha256(data[:cut]).hexdigest() != last[len(mark):]:
        why = "末尾の照合が合わない（途中が欠けたか、書き換わっている）"
    else:
        return
    print("動かしません: " + why)
    print("ブラウザで Raw を開き直し、Ctrl+S でもう一度保存してください: " + os.path.basename(path))
    sys.exit(2)


verify_self(os.path.abspath(__file__))
# ==== 共通0 照合 ここまで ====


# ==== 共通1 録音 ここから（2つのファイルで同じ中身） ====
RATE = 16000


class Resampler:
    """機器の音（int16・何チャンネルでも）を 16000Hz・1チャンネルにする。続きもののまま少しずつ渡せる。"""

    def __init__(self, rate, channels):
        import numpy as np
        self.np, self.rate, self.channels = np, int(rate), int(channels)
        n = 63
        cutoff = min(0.5, 7200.0 / self.rate)
        k = np.arange(n) - (n - 1) / 2
        h = 2 * cutoff * np.sinc(2 * cutoff * k) * np.hamming(n)
        self.h = (h / h.sum()).astype(np.float32)
        self.tail = np.zeros(n - 1, np.float32)
        self.last = np.zeros(1, np.float32)   # 前の区切りの最後の1点
        self.seen = 0                         # これまでに受け取った点の数
        self.made = 0                         # これまでに出した点の数

    def feed(self, data):
        np = self.np
        x = np.frombuffer(data, np.int16).astype(np.float32)
        if self.channels > 1:
            x = x[: len(x) // self.channels * self.channels].reshape(-1, self.channels).mean(axis=1)
        if not len(x):
            return np.zeros(0, np.int16)
        if self.rate == RATE:
            return np.clip(np.rint(x), -32768, 32767).astype(np.int16)
        joined = np.concatenate([self.tail, x])
        y = np.convolve(joined, self.h, "valid")
        self.tail = joined[-(len(self.h) - 1):]
        src = np.concatenate([self.last, y])            # src[0] は、前の区切りの最後の1点
        base = self.seen - 1
        self.seen += len(x)
        end = ((self.seen - 1) * RATE) // self.rate     # 出せる最後の点
        idx = np.arange(self.made, end + 1, dtype=np.float64)
        out = np.interp(idx * self.rate / RATE - base, np.arange(len(src)), src)
        self.made = end + 1
        self.last = y[-1:]
        return np.clip(np.rint(out), -32768, 32767).astype(np.int16)


class TrackWriter:
    """1本の声を、時計どおりの長さで、決まった長さごとのファイル（16000Hz・int16・頭の情報なし）に書く。

    PC から出る音は、だれも鳴らしていない間は1つも届かない。届かなかった分は時計を見て無音で埋めるので、
    「自分」と「相手」の2本は、いつも同じ時刻の所に同じ出来事が入る。途中で作り直しても続きから書ける。
    """
    GAP = int(0.3 * RATE)     # これより大きく空いたら無音を入れる
    IDLE = int(1.5 * RATE)    # 何も届かないまま、これだけ遅れたら埋める
    KEEP = int(0.7 * RATE)    # 埋める時も、遅れて届く分のために空けておく長さ

    def __init__(self, folder, name, t0, chunk_sec=300):
        self.folder, self.name, self.t0 = folder, name, t0
        self.chunk = int(chunk_sec * RATE)
        self.level = 0.0
        self.blocks = 0           # 機器から届いた回数（0 なら、1つも届いていない）
        self.file = None
        self.file_no = -1
        self.written = 0
        self.ended = None         # 録り終えた時刻
        no = 0
        while os.path.exists(self.path(no)):
            size = os.path.getsize(self.path(no))
            if size % 2:                                # 書きかけで落ちた半端な1バイトを除く
                with open(self.path(no), "r+b") as f:
                    f.truncate(size - 1)
            self.written = no * self.chunk + size // 2
            no += 1

    def path(self, no):
        return os.path.join(self.folder, "%s_%04d.pcm" % (self.name, no))

    def _put(self, samples):
        i = 0
        while i < len(samples):
            no, pos = divmod(self.written, self.chunk)
            if no != self.file_no:
                if self.file:
                    self.file.close()
                self.file, self.file_no = open(self.path(no), "ab"), no
            part = samples[i:i + self.chunk - pos]
            self.file.write(part.tobytes())
            self.written += len(part)
            i += len(part)
        if self.file:
            self.file.flush()

    def _silence(self, n):
        import numpy as np
        while n > 0:
            k = min(n, 60 * RATE)
            self._put(np.zeros(k, np.int16))
            n -= k

    def feed(self, samples, t_end):
        """samples の最後の点が、時刻 t_end（time.monotonic）に鳴った。"""
        import numpy as np
        self.blocks += 1
        if not len(samples):
            return
        gap = int((t_end - self.t0) * RATE) - len(samples) - self.written
        if gap > self.GAP:
            self._silence(gap)
        self._put(samples)
        self.level = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768

    def tick(self, now):
        late = int((now - self.t0) * RATE) - self.written
        if late > self.IDLE:
            self._silence(late - self.KEEP)
            self.level = 0.0

    def close(self, now):
        self.ended = now
        self._silence(int((now - self.t0) * RATE) - self.written)
        if self.file:
            self.file.close()
            self.file, self.file_no = None, -1


def default_endpoint_id(flow):
    """Windows の「既定の機器」の印（flow: 0=出る音 1=マイク）。分からなければ None。替わったことに気づくために使う。"""
    if os.name != "nt":
        return None
    import ctypes
    try:
        ole = ctypes.OleDLL("ole32")

        class GUID(ctypes.Structure):
            _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

        def guid(s):
            g = GUID()
            ole.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g))
            return g

        def method(obj, no, *types):
            table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[no])

        try:
            ole.CoInitializeEx(None, 0)
        except OSError:
            pass                                        # 別の形で始めてある時。そのまま使える
        pp = ctypes.POINTER(ctypes.c_void_p)
        enum, dev, text = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        clsid = guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")   # MMDeviceEnumerator
        iid = guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")     # IMMDeviceEnumerator
        ole.CoCreateInstance(ctypes.byref(clsid), None, 23, ctypes.byref(iid), ctypes.byref(enum))
        try:
            method(enum, 4, ctypes.c_int, ctypes.c_int, pp)(enum, flow, 0, ctypes.byref(dev))   # GetDefaultAudioEndpoint
            try:
                method(dev, 5, pp)(dev, ctypes.byref(text))                                     # GetId
                value = ctypes.wstring_at(text.value)
                ole.CoTaskMemFree.restype = None
                ole.CoTaskMemFree(text)
                return value
            finally:
                method(dev, 2)(dev)                                                             # Release
        finally:
            method(enum, 2)(enum)
    except Exception:
        return None


class DeviceChanged(Exception):
    """機器が替わった・止まった。作り直せば続けられる。"""


def open_input(pa, p, kind, callback):
    """kind: me=マイク / them=PC から出る音。開けた (stream, 機器の情報, rate, channels) を返す。"""
    found, errors = [], []

    def look(get):
        try:
            info = get()
            if info["index"] not in [i["index"] for i in found]:
                found.append(info)
        except Exception as e:
            errors.append("%s: %s" % (type(e).__name__, e))

    if kind == "them":
        look(p.get_default_wasapi_loopback)
    else:
        look(lambda: p.get_default_wasapi_device(d_in=True))
        look(p.get_default_input_device_info)
    for info in found:
        rate, most = int(info["defaultSampleRate"]), max(1, int(info["maxInputChannels"]))
        for ch in dict.fromkeys([most, 2, 1]):
            try:
                st = p.open(format=pa.paInt16, channels=ch, rate=rate, input=True, input_device_index=info["index"],
                            frames_per_buffer=1024, stream_callback=callback)
                return st, info, rate, ch
            except Exception as e:
                errors.append("%s(%dch %dHz): %s" % (info["name"], ch, rate, e))
    raise OSError(" / ".join(errors) or "機器が見つからない")


def record(kind, writer, should_stop, report=None, pa=None, watch=default_endpoint_id):
    """should_stop() が真になるまで録る。音が届くのを待って固まることはない（届いた分を受け取り、残りは時計で埋める）。

    機器が替わった・止まった時は DeviceChanged。部品は始めた時の機器しか見えないので、呼ぶ側が別のプロセスで作り直す。
    """
    import queue
    if pa is None:
        import pyaudiowpatch as pa
    q = queue.Queue()

    def callback(data, frames, info, status):
        q.put((data, time.monotonic()))
        return None, pa.paContinue

    flow = 0 if kind == "them" else 1
    first_id = watch(flow)
    p = pa.PyAudio()
    stream = None
    try:
        stream, info, rate, ch = open_input(pa, p, kind, callback)
        change = Resampler(rate, ch)
        heard = looked = time.monotonic()
        if report:
            report(dict(event="open", device=info["name"], rate=rate, channels=ch))
        while not should_stop():
            try:
                data, t = q.get(timeout=0.1)
                writer.feed(change.feed(data), t)
                heard = t
            except queue.Empty:
                pass
            now = time.monotonic()
            if q.empty():
                writer.tick(now)
            if now - looked >= 2:
                looked = now
                new_id = watch(flow)
                if first_id and new_id and new_id != first_id:
                    raise DeviceChanged("既定の機器が替わった")
                if not stream.is_active():
                    raise DeviceChanged("録音が止まった")
                if kind == "me" and now - heard > 5:
                    raise DeviceChanged("マイクから音が来なくなった")
        while not q.empty():
            data, t = q.get()
            writer.feed(change.feed(data), t)
        writer.close(time.monotonic())
    finally:
        # 閉じる所で固まる機器があっても、先へ進めるようにする
        def shut():
            try:
                if stream:
                    stream.stop_stream()
                    stream.close()
                p.terminate()
            except Exception:
                pass
        th = threading.Thread(target=shut, daemon=True)
        th.start()
        th.join(3)


def read_pcm(path):
    import numpy as np
    with open(path, "rb") as f:
        data = f.read()
    return np.frombuffer(data[: len(data) // 2 * 2], np.int16)
# ==== 共通1 録音 ここまで ====


# ==== 共通2 文字にする ここから（2つのファイルで同じ中身） ====
MIN_AUDIO_SEC = 0.4      # これより短い音は押し間違い
MIN_VOICED_SEC = 0.2     # 声のある時間がこれより短ければ無音とみなす
MIN_HINT_SEC = 3.0       # これより短い音には手がかりを渡さない（手がかりの語がそのまま出るため）
MAX_PIECE_SEC = 28.0     # 1回に渡す長さの上限
CUT_SEARCH_SEC = 6.0     # 切る所（いちばん静かな所）を探す範囲
STYLE = "えっと、今日は天気がいいですね。そうですね、少し歩きましょうか。"   # 句読点を付けさせるための見本


def voiced_sec(samples, rate=RATE):
    """声のある時間（秒）。静かな所（下から1割の大きさ）より 12dB 以上大きい 20ms の区切りを数える。"""
    import numpy as np
    step = rate // 50
    n = len(samples) // step
    if n == 0:
        return 0.0
    x = np.asarray(samples[: n * step], np.float64).reshape(n, step)
    e = (x ** 2).mean(axis=1)
    db = np.where(e > 0, 20 * np.log10(np.sqrt(np.maximum(e, 1e-12)) / 32768), -120.0)
    floor = np.sort(db)[n // 10]
    if floor > -50:                     # ずっとうるさい音は見分けられないので、全部を声とみなす
        return n * step / rate
    return float((db > max(floor, -80) + 12).sum()) * step / rate


def lift_quiet(samples):
    """小さく録れた声だけを持ち上げる（上限 18dB・山は -12dB まで）。"""
    import numpy as np
    peak = int(np.abs(samples.astype(np.int32)).max()) if len(samples) else 0
    if peak == 0 or peak >= 4096:
        return samples
    return np.rint(samples.astype(np.float64) * min(8.0, 8192.0 / peak)).astype(np.int16)


def tidy(s):
    """前後の空白を取り、無音の時に出る印だけの文と、動画の締めの決まり文句だけの文を空にする。"""
    t = s.strip()
    for p in (r"^[\(（\[【][^\)）\]】]{1,12}[\)）\]】]$",
              r"^(最後まで)?ご(視聴|清聴)(いただき|頂き)?、?ありがとうございま(した|す)[。！!]?$",
              r"^チャンネル登録.{0,12}お願い(いた)?します[。！!]?$"):
        if re.search(p, t):
            t = ""
    return t


def strip_fillers(s):
    """言いよどみを落とす。意味のある語（まあ・なんか・うん）は落とさない。"""
    t = re.sub(r"(えーっとね|えーっと|えーとね|えーと|えっとね|えっと|あのー|あのう|うーんと|うーん)[、,]?\s*", "", s)
    return t.lstrip("、,。 ").strip()


def punctuate(s):
    """半角の ? ! を全角にし、問いかけの形で終わる文に「？」を付ける。"""
    t = re.sub(r"\?(?![A-Za-z0-9=&])", "？", s)
    t = re.sub(r"!(?![A-Za-z0-9=&])", "！", t)
    return re.sub(r"(ですか|ますか|でしょうか|っけ|もらっていい)(。|$)", r"\1？", t)


def normalize(s):
    """比べるための形: 全角英数を半角に・小文字・空白と記号を除く。"""
    t = unicodedata.normalize("NFKC", s).lower()
    return "".join(c for c in t if not c.isspace() and unicodedata.category(c)[0] not in "PSZ")


def bigrams(s):
    c = normalize(s)
    if len(c) == 1:
        return {c: 1}
    m = {}
    for i in range(len(c) - 1):
        m[c[i:i + 2]] = m.get(c[i:i + 2], 0) + 1
    return m


def containment(a, b):
    """a の文字2つ組のうち、b にもある物の割合。"""
    x, y = bigrams(a), bigrams(b)
    total = sum(x.values())
    return sum(min(c, y.get(k, 0)) for k, c in x.items()) / total if total else 0.0


def dice(a, b):
    x, y = bigrams(a), bigrams(b)
    total = sum(x.values()) + sum(y.values())
    return 2.0 * sum(min(c, y.get(k, 0)) for k, c in x.items()) / total if total else 0.0


def overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def strip_style_leak(text, hint):
    """手がかりの見本の文（最初の「。」より後ろ）にそっくりな文が結果に混ざったら落とす。"""
    parts = [p for p in hint.split("。") if p]
    if len(parts) < 2 or not text:
        return text
    samples = []
    for p in parts[1:]:
        samples.append(normalize(p))
        samples += [normalize(q) for q in p.split("、") if q]
    samples = [s for s in samples if len(s) >= 7]
    if not samples:
        return text
    out = ""
    for cur in re.findall(r"[^。？！?!]*[。？！?!]|[^。？！?!]+$", text):
        n = normalize(cur)
        if not (len(n) >= 7 and any(len(n) <= len(s) * 1.5 and dice(n, s) >= 0.7 for s in samples)):
            out += cur
    return out.strip()


def parse_terms(text):
    """用語メモを (語の並び, 置き換えの並び) にする。1行1語。「間違い => 正しい」も書ける。# の行は説明。"""
    words, pairs = [], []
    for line in text.lstrip("﻿").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        right = line
        if "=>" in line:
            wrong, right = [x.strip() for x in line.split("=>", 1)]
            if wrong and right and wrong != right:
                pairs.append((wrong, right))
        if right and right not in words:
            words.append(right)
    return words, pairs


def apply_terms(text, pairs):
    """長い間違いから順に、左から1回だけ置き換える（置き換えた後の文字は、もう一度は見ない）。"""
    if not pairs or not text:
        return text
    table = dict(reversed(list(pairs)))
    keys = sorted(table, key=lambda k: (-len(k), k))
    return re.sub("|".join(re.escape(k) for k in keys), lambda m: table[m.group(0)], text)


def split_quiet(samples, start, end, rate=RATE):
    """start〜end（秒）を 28 秒以内に切る。切る所は、上限の手前 6 秒のうちいちばん静かな所。"""
    import numpy as np
    step, out = rate // 50, []
    while end - start > MAX_PIECE_SEC:
        hi = start + MAX_PIECE_SEC
        k0, k1 = int((hi - CUT_SEARCH_SEC) * rate), min(len(samples), int(hi * rate))
        n = (k1 - k0) // step
        best = hi
        if n > 0:
            e = (np.asarray(samples[k0:k0 + n * step], np.float64).reshape(n, step) ** 2).sum(axis=1)
            i = n - 1 - int(np.argmin(e[::-1]))             # 同じ静かさなら後ろ
            best = (k0 + i * step + step // 2) / rate
        out.append((start, best))
        start = best
    if end > start:
        out.append((start, end))
    return out


def to_float(samples):
    import numpy as np
    return samples.astype(np.float32) / 32768


class WhisperEngine:
    beam = 5            # 文の候補をいくつ並べて選ぶか
    loop_limit = 2.4    # 同じ言葉のくり返しとみなして、やり直す線（faster-whisper の元の値）
    joins = True        # 短い声をまとめて1回で渡した方が速い（1回ごとに30秒ぶんの手間がかかるため）

    def __init__(self, folder, threads):
        import faster_whisper
        self.model = faster_whisper.WhisperModel(folder, device="cpu", compute_type="int8", cpu_threads=threads,
                                                 local_files_only=True)

    def fit(self, hint):
        """手がかりが長すぎる時は、後ろの語から落とす（上限より長いと、前の方が黙って捨てられるため）。"""
        head, dot, tail = hint.partition("。")
        words = head.split("、")
        while len(words) > 1 and len(self.model.hf_tokenizer.encode("、".join(words) + dot + tail).ids) > 200:
            words.pop()
        return "、".join(words) + dot + tail

    def run(self, samples, hint="", words=False):
        """[(始まり, 終わり, 文)]。words=True なら語ごとの時刻で返す（まとめて渡した声を、元の時刻へ戻すため）。"""
        segs, _ = self.model.transcribe(to_float(samples), language="ja", beam_size=self.beam, condition_on_previous_text=False,
                                        initial_prompt=hint or None, temperature=[0.0, 0.4],
                                        compression_ratio_threshold=self.loop_limit, word_timestamps=words)
        out, total = [], len(samples) / RATE
        for s in segs:
            out += [(w.start, w.end, w.word) for w in s.words] if words and s.words else [(s.start, s.end, s.text)]
            if total - s.end < 0.5:         # 終わりまで来た。残りの無音のために、もう1回動かさない
                break
        return out


class ReazonEngine:
    joins = False

    def __init__(self, folder, threads):
        import sherpa_onnx
        f = {k: os.path.join(folder, k + "-epoch-99-avg-1.int8.onnx") for k in ("encoder", "decoder", "joiner")}
        self.model = sherpa_onnx.OfflineRecognizer.from_transducer(
            f["encoder"], f["decoder"], f["joiner"], os.path.join(folder, "tokens.txt"), num_threads=threads)

    def fit(self, hint):
        return ""

    def run(self, samples, hint="", words=False):
        import numpy as np
        pad = np.zeros(int(0.9 * RATE), np.float32)         # 前後に無音が無いと、頭の語が落ちる
        st = self.model.create_stream()
        st.accept_waveform(RATE, np.concatenate([pad, to_float(samples), pad]))
        self.model.decode_stream(st)
        return [(0.0, len(samples) / RATE, st.result.text)]


def load_engine(name, models, threads):
    """models はフォルダの場所。通信はしない（フォルダの中のファイルだけを読む）。"""
    return (ReazonEngine if name == "reazon" else WhisperEngine)(os.path.join(models, name), threads)


def make_hint(words, style=False):
    """認識の手がかり。style=True は「話す」用（句読点を付けさせる見本の文を足す）。"""
    if style:
        return "、".join(words or ["口述の文"]) + "。" + STYLE
    return "、".join(words)


def dictate(samples, engine, words=(), pairs=()):
    """「話す」の音（int16・16000Hz）を1つの文にする。声が無ければ空の文。"""
    sec = len(samples) / RATE
    if sec < MIN_AUDIO_SEC or voiced_sec(samples) < MIN_VOICED_SEC:
        return ""
    samples = lift_quiet(samples)
    hint = engine.fit(make_hint(list(words), True)) if sec >= MIN_HINT_SEC else ""
    raw = ""
    for a, b in split_quiet(samples, 0.0, sec):
        raw += "".join(t for _, _, t in engine.run(samples[int(a * RATE):int(b * RATE)], hint))
    return apply_terms(punctuate(strip_fillers(strip_style_leak(tidy(raw), hint))), pairs)


def speech_regions(samples):
    """声のある所（秒）。faster-whisper に入っている声の見分けを使う。"""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    got = get_speech_timestamps(to_float(samples), VadOptions(min_silence_duration_ms=600, speech_pad_ms=200,
                                                              min_speech_duration_ms=200))
    return [(g["start"] / RATE, g["end"] / RATE) for g in got]


def transcribe_track(samples, engine, words=(), pairs=()):
    """会議の1本を [(始まり秒, 終わり秒, 文)] にする。声の無い所は渡さない。"""
    import numpy as np
    if not len(samples) or not samples.any():
        return []
    samples = lift_quiet(samples)
    pieces = [p for a, b in speech_regions(samples) for p in split_quiet(samples, a, b)]
    rest = 1.0                                              # まとめる時に間へ入れる無音（秒）
    packs, size = [], 0.0
    for a, b in pieces:
        if packs and engine.joins and size + rest + b - a <= MAX_PIECE_SEC:
            packs[-1].append((a, b))
            size += rest + b - a
        else:
            packs.append([(a, b)])
            size = b - a
    hint, out = engine.fit(make_hint(list(words), True)), []
    for pack in packs:
        audio, spots, at = [], [], 0.0
        for a, b in pack:
            if audio:
                audio.append(np.zeros(int(rest * RATE), np.int16))
                at += rest
            audio.append(samples[int(a * RATE):int(b * RATE)])
            spots.append((at, at + b - a, a))
            at += b - a
        near, rows = hint if at >= MIN_HINT_SEC else "", []
        for s, e, text in engine.run(np.concatenate(audio), near, engine.joins):
            # まとめた中での時刻を、会議の時刻に戻す（いちばん重なる声の所に置く）。文の切れ目と声の切れ目で分ける
            k = max(range(len(spots)), key=lambda i: (overlap(s, e, *spots[i][:2]), -abs(s + e - spots[i][0] - spots[i][1])))
            p0, p1, a = spots[k]
            s1 = a + min(max(s, p0), p1) - p0
            e1 = max(s1, a + min(max(e, p0), p1) - p0)
            if rows and rows[-1][0] == k and not re.search(r"[。？！?!]\s*$", rows[-1][3]):
                rows[-1][2:] = [e1, rows[-1][3] + text]
            else:
                rows.append([k, s1, e1, text])
        for _, s, e, text in rows:
            text = apply_terms(punctuate(strip_fillers(strip_style_leak(tidy(text), near))), pairs)
            if text:
                out.append((s, e, text))
    return out


def drop_echo(me, them):
    """スピーカーから回り込んだ相手の声を「自分」から落とす。(残した物, 落とした物)"""
    kept, removed = [], []
    for m in me:
        hits = [t for t in them if overlap(m[0], m[1], t[0], t[1]) > 0]
        length = m[1] - m[0]
        share = min(1.0, sum(overlap(m[0], m[1], t[0], t[1]) for t in hits) / length) if length > 0 else 1.0
        same = hits and share >= 0.5 and containment(m[2], "".join(t[2] for t in hits)) >= 0.6
        (removed if same else kept).append(m)
    return kept, removed


def to_turns(segments):
    """(話者, 始まり, 終わり, 文) を時刻順に並べ、同じ人で間が 1.5 秒未満ならまとめる（1つは 20 秒まで）。"""
    turns = []
    for who, s, e, text in sorted(segments, key=lambda x: (x[1], 0 if x[0] == "me" else 1)):
        text = text.strip()
        if not text:
            continue
        last = turns[-1] if turns else None
        if last and last[0] == who and s - last[2] < 1.5 and e - last[1] <= 20.0:
            gap = " " if re.search(r"[A-Za-z0-9]$", last[3]) and re.match(r"[A-Za-z0-9]", text) else ""
            last[2], last[3] = max(last[2], e), last[3] + gap + text
        else:
            turns.append([who, s, e, text])
    return turns


def clock(sec):
    sec = int(sec)
    h, m, s = sec // 3600, sec // 60 % 60, sec % 60
    return "%d:%02d:%02d" % (h, m, s) if h else "%02d:%02d" % (m, s)


def meeting_text(started, length_sec, me, them, note=""):
    """会議ファイルの中身。started は datetime。"""
    kept, _ = drop_echo(me, them)
    turns = to_turns([("me",) + tuple(x) for x in kept] + [("them",) + tuple(x) for x in them])
    when = started.strftime("%Y-%m-%d %H:%M")
    lines = ["# 会議の記録 " + when, "",
             "- 始まり: " + when,
             "- 長さ: %d分%02d秒" % (int(length_sec) // 60, int(length_sec) % 60),
             "- 「自分」はこの PC のマイクの声、「相手」は PC から出た音（何人いても「相手」。通知の音なども入る）"]
    if note:
        lines.append("- " + note)
    lines += ["", "まとめ方（Copilot へ）:", "",
              "- 下の「## まとめ」の所に「決まったこと」「自分の宿題（期限つき）」「未決」の3つを箇条書きで書く。無ければ「なし」と書く。",
              "- 機械が聞き取った文なので、用語メモ（terms.txt）と前後の文で読み替える。自信が無い語と、数字・番号には「要確認」と付ける。",
              "- 文字起こしに無いことは書かない。「## 文字起こし」の文は変えない。",
              "", "## まとめ", "", "", "## 文字起こし", ""]
    names = {"me": "自分", "them": "相手"}
    lines += ["[%s] %s: %s" % (clock(s), names[who], text) for who, s, e, text in turns] or ["（声が入っていなかった）"]
    return "\n".join(lines) + "\n"


def save_new(path, text):
    """一時ファイルに書いてから名前を付け替え、読み直して確かめる。前からあるファイルは上書きしない。"""
    if os.path.exists(path):
        raise FileExistsError("前からある: " + path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if os.name == "nt":
        os.rename(tmp, path)            # Windows では、相手があると失敗する＝上書きしない
    else:
        os.link(tmp, path)
        os.remove(tmp)
    with open(path, encoding="utf-8", newline="") as f:
        if f.read() != text:
            raise OSError("保存した中身が合わない: " + path)
# ==== 共通2 文字にする ここまで ====


READ_ALOUD = "デプロイする前に、DDLの差分をgrepで確かめて、排他制御のテストを足してください。結果は表にまとめてください。"
MAC_SAY = READ_ALOUD.replace("DDL", "ディーディーエル").replace("grep", "グレップ")
WINDOWS = os.name == "nt"
NEED_GB = 5

# 入れる部品。版と中身（SHA-256）を固定する。Windows・64bit・Python 3.11 用
PACKAGES = """
anyio==4.16.0 --hash=sha256:c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026
av==18.1.1 --hash=sha256:2f93f859e0705abe2958889ef08699db44a3ff11964e1bbe2a6beb95a680e248
click==8.5.1 --hash=sha256:8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37
colorama==0.4.6 --hash=sha256:4f1d9991f5acc0ca119f9d443620b77f9d6b33703e51011c16baf57afb285fc6
ctranslate2==4.9.3 --hash=sha256:cec393cff08f33a8cd2b382921f818e8caa2a7e9b8ba7a3d1a56e7dd75ec95da
faster-whisper==1.2.1 --hash=sha256:79a66ad50688c0b794dd501dc340a736992a6342f7f95e5811be60b5224a26a7
filelock==4.6.1 --hash=sha256:0f1ee9110f1af1516e3261b747b6b0e37329f441130399837c305e1d1344a091
flatbuffers==26.12.11 --hash=sha256:d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3
fsspec==2026.9.0 --hash=sha256:8dd6e646e99ea382bd85f97a45e6b526a442d79423a7dc673f1e2756d05fcb5f
h11==0.16.0 --hash=sha256:63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86
hf-xet==1.8.2 --hash=sha256:314b8ad7f03acfa754cbe42f4e3776da9b5f5e53ee833a5de529ed098cceaaa2
httpcore2==2.18.1 --hash=sha256:7efa2a2bb6ee1c499859276252e65083b7ac434f9781a96c9a6d7178b9eec252
httpx2==2.18.1 --hash=sha256:72412b3d2491b60287ed0d261b197e3b1b884212a2054925cc486a8f3d878372
huggingface-hub==2.7.0 --hash=sha256:25ba03433b07d6283d9e2e44dec70dc81995018c2800d72653dcb2ec2a2f8ad6
idna==3.22 --hash=sha256:31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4
numpy==2.4.6 --hash=sha256:1e254a00cdf42b1e4d5b3d68d33af63268d41340d8885df2ab6470f2e1500147
onnxruntime==1.32.0 --hash=sha256:d7e0c45cc5f456ad7805e6dd256a7662736cda9c2fd17becae194eb3c2f6df72
packaging==26.4 --hash=sha256:81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2
protobuf==7.37.0 --hash=sha256:ede61b5c93df06bbb412067ea5b07cd150e1eddafe368a4434186947a4ae4522
pyaudiowpatch==0.2.12.9 --hash=sha256:46aacc940069157b80d5ba07159f2d86c3a560ae8c1878091802f8b223377f7a
pyyaml==6.0.5 --hash=sha256:7a96540ef91a14000deb0c261d0cd4e4c8c68615bcee32fbfbcdf3a61cee7b89
sherpa-onnx==2.0.4 --hash=sha256:1c2299520ce51c73f6e3a3911837645dd43fd66cb2e13dbb2d4e4f90248861f4
sherpa-onnx-core==2.0.4 --hash=sha256:c4ae7a06bedc35b52f1278c2dbddd5d33758ae0573a11357bcf87577c8502574
tokenizers==0.23.3 --hash=sha256:1f0823bb00c5fdc98e487354d54dd55a03848d61a1a0bf29a68c77f24f3b26c3
tqdm==4.70.2 --hash=sha256:5420da0446299e28e4ffacbf567e78f76c304202c830ce2d8333284137ec592e
truststore==0.10.5 --hash=sha256:9aaaedaefaf06d8b206278cf8b5012bc897f485a874503501e12d776df78951c
typing-extensions==4.16.0 --hash=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8
""".strip()

# 読み込みを確かめる部品（下の物ほど、上の物を使う）
IMPORTS = ["numpy", "pyaudiowpatch", "onnxruntime", "ctranslate2", "av", "faster_whisper", "sherpa_onnx"]

# 認識モデル: (名前, 置き場, 版, [(ファイル, 大きさ, SHA-256)])  小さい順に取る
MODELS = [
    ("reazon", "reazon-research/reazonspeech-k2-v2", "291488c8151be24d7da4bf7af26e533fad96e407", [
        ("tokens.txt", 45754, "2c3ac659818a48a0c04010e0593bbc4d7c8a24a054340b01131499c05fd52def"),
        ("decoder-epoch-99-avg-1.int8.onnx", 2959337, "8f0bff94d38797b03b762634ed03211a8e303d06cc4603cdd0cf4199d6eb1485"),
        ("joiner-epoch-99-avg-1.int8.onnx", 2696970, "49cc7ea1d3d35a40a27442db5e89996da64bf0e683a903dce76e99e57a12e4de"),
        ("encoder-epoch-99-avg-1.int8.onnx", 154670139, "2c7bd08a8a99f9ddd0d9e458456577b1f6279214e51426f114f9eced44c54e1d"),
    ]),
    ("small", "Systran/faster-whisper-small", "536b0662742c02347bc0e980a01041f333bce120", [
        ("config.json", 2370, "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828"),
        ("vocabulary.txt", 459861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
        ("tokenizer.json", 2203239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
        ("model.bin", 483546902, "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671"),
    ]),
    ("turbo", "dropbox-dash/faster-whisper-large-v3-turbo", "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf", [
        ("config.json", 2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
        ("preprocessor_config.json", 340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
        ("vocabulary.json", 1068114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
        ("tokenizer.json", 2710337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
        ("model.bin", 1617884929, "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
    ]),
]


class Stop(Exception):
    """ここから先へ進めない。表を出して終わる。"""


def say(text="", end="\n"):
    print(text, end=end, flush=True)


def one_line(text, limit=300):
    return re.sub(r"\s+", " ", str(text)).strip()[:limit]


def error_text(e):
    """失敗の言葉。長い案内文が付く物（numpy）は、元の原因だけを取り出す。"""
    text = str(e)
    if "Original error was:" in text:
        text = text.split("Original error was:")[1].strip().splitlines()[0]
    return one_line("%s: %s" % (type(e).__name__, text), 1500)


def width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in s)


def pad(s, n):
    return s + " " * max(0, n - width(s))


def wrap(text, n):
    lines, cur = [], ""
    for c in text:
        if width(cur + c) > n:
            lines.append(cur)
            cur = ""
        cur += c
    return lines + [cur] if cur or not lines else lines


# ---- 子の中で動く所（部品を使う所は、落ちても表が残るように、全部ここ＝別のプロセスで動かす） ----

def step_import(args, put):
    done = {}
    for name in IMPORTS:
        if name == "pyaudiowpatch" and not WINDOWS:
            continue
        put(dict(now=name, done=done))          # ここで落ちても、どの部品だったかが残る
        try:
            m = __import__(name)
            done[name] = "ok " + str(getattr(m, "__version__", ""))
        except BaseException as e:
            done[name] = error_text(e)
    put(dict(now="", done=done))


def step_mic(args, put):
    sec = args["sec"]
    writer = TrackWriter(args["folder"], "me", time.monotonic())
    state = {"begin": None, "shown": -1, "opened": None}

    def opened(info):
        state["opened"] = info
        say("   使うマイク: " + info["device"])
        for n in (3, 2, 1):
            say("   %d..." % n, end="\r")
            time.sleep(0.6)
        say("   どうぞ、読んでください")
        state["begin"] = time.monotonic()

    def stop():
        gone = time.monotonic() - state["begin"]
        if int(gone) != state["shown"]:
            state["shown"] = int(gone)
            say("   録音中 %2d / %d 秒" % (gone, sec), end="\r")
        return gone >= sec

    record("me", writer, stop, opened)
    say("   録音を終わりました          ")
    import numpy as np
    pcm = read_pcm(writer.path(0))[-int((sec + 0.3) * RATE):]
    with open(os.path.join(args["folder"], "voice.pcm"), "wb") as f:
        f.write(pcm.tobytes())
    put(dict(device=state["opened"]["device"], rate=state["opened"]["rate"], channels=state["opened"]["channels"],
             sec=len(pcm) / RATE, blocks=writer.blocks, peak=int(np.abs(pcm.astype(np.int32)).max()) if len(pcm) else 0,
             voiced=voiced_sec(pcm)))


def step_speaker(args, put):
    """小さい音を2秒鳴らして、PC から出る音として録る。前後の静かな時間も、時計どおりに埋まるかを見る。"""
    import numpy as np
    import wave
    import winsound
    tone = os.path.join(args["folder"], "tone.wav")
    t = np.arange(2 * 48000) / 48000
    sig = (np.sin(2 * np.pi * 700 * t) * 0.08 * 32767 * np.minimum(1, np.minimum(t, 2 - t) / 0.05)).astype(np.int16)
    with wave.open(tone, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(np.repeat(sig, 2).tobytes())
    state = {"begin": None, "opened": None, "played": "まだ鳴らしていない"}

    def play():
        time.sleep(1.5)
        try:
            winsound.PlaySound(tone, winsound.SND_FILENAME)
            state["played"] = ""
        except Exception as e:
            state["played"] = error_text(e)

    def opened(info):
        state["opened"], state["begin"] = info, time.monotonic()
        threading.Thread(target=play, daemon=True).start()

    t0 = time.monotonic()
    writer = TrackWriter(args["folder"], "them", t0)
    record("them", writer, lambda: time.monotonic() - state["begin"] >= 6, opened)
    took = writer.ended - t0                    # 機器を閉じるのにかかる時間は入れない
    pcm = read_pcm(writer.path(0))
    n = RATE // 10
    x = pcm[: len(pcm) // n * n].astype(np.float64).reshape(-1, n) / 32768
    power = np.abs(np.fft.rfft(x * np.hanning(n), axis=1)) ** 2     # 1目盛り 10Hz
    hit = (power[:, 65:76].sum(axis=1) > 0.5 * power.sum(axis=1)) & (np.sqrt((x ** 2).mean(axis=1)) > 0.0005)
    put(dict(device=state["opened"]["device"], rate=state["opened"]["rate"], channels=state["opened"]["channels"],
             blocks=writer.blocks, peak=int(np.abs(pcm.astype(np.int32)).max()) if len(pcm) else 0,
             tone=float(hit.sum()) / 10, sec=len(pcm) / RATE, took=took, played=state["played"],
             watch=bool(default_endpoint_id(0)) and bool(default_endpoint_id(1))))


def make_meeting(voice, both):
    """10秒の声から、自分と相手が交互に話す60秒の2本を作る。both=True は、相手の声がマイクにも回り込む時。"""
    import numpy as np
    n = 10 * RATE
    v = np.zeros(n, np.int16)
    v[: min(n, len(voice))] = voice[:n]
    quiet = np.zeros(n, np.int16)
    me, them = np.concatenate([v, quiet] * 3), np.concatenate([quiet, v] * 3)
    if both:
        me = np.clip(me.astype(np.int32) + (them * 0.4).astype(np.int32), -32768, 32767).astype(np.int16)
    return me, them


def step_speed(args, put):
    voice = read_pcm(os.path.join(args["folder"], "voice.pcm"))
    out, best = {}, None
    for th in args["threads"]:
        t = time.perf_counter()
        engine = load_engine(args["model"], "models", th)
        load = time.perf_counter() - t
        dictate(voice[: 4 * RATE], engine)                  # 1回目は遅いので、ならしてから測る
        t = time.perf_counter()
        text = dictate(voice, engine)
        sec = time.perf_counter() - t
        out.setdefault("tried", {})[str(th)] = round(sec, 2)
        if best is None or sec < best[0]:
            best = (sec, engine, th)
            out.update(load=load, talk=sec, text=text, threads=th)
        put(out)
    engine = best[1]
    engine.loop_limit = None        # 同じ声を3回ならべて作った会議なので、くり返しの見張りだけ外す（本物の会議では見張る）
    for key, both in (("meet", False), ("both", True)):
        me, them = make_meeting(voice, both)
        for name, pcm in (("me", me), ("them", them)):
            with open(os.path.join(args["folder"], key + "_" + name + ".pcm"), "wb") as f:
                f.write(pcm.tobytes())
        path = os.path.join(args["folder"], "%s_%s.md" % (key, args["model"]))
        if os.path.exists(path):
            os.remove(path)
        t = time.perf_counter()
        got = {n: transcribe_track(read_pcm(os.path.join(args["folder"], key + "_" + n + ".pcm")), engine) for n in ("me", "them")}
        save_new(path, meeting_text(datetime.datetime.now(), 60, got["me"], got["them"]))
        out[key] = time.perf_counter() - t
        out[key + "_lines"] = [len(got["me"]), len(got["them"])]
        put(out)


STEPS = {"import": step_import, "mic": step_mic, "speaker": step_speaker, "speed": step_speed}


def child_main(name, box):
    with open(box + ".in.json", encoding="utf-8") as f:
        args = json.load(f)

    def put(data):
        with open(box + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(box + ".tmp", box + ".out.json")

    try:
        STEPS[name](args, put)
    except BaseException as e:
        traceback.print_exc()
        with open(box + ".err.txt", "w", encoding="utf-8") as f:
            f.write(error_text(e))
        sys.stderr.flush()
        sys.stdout.flush()
        os._exit(1)
    sys.stdout.flush()
    os._exit(0)                                 # 音の部品が閉じる所で固まっても、ここで終わる


# ---- 親（標準ライブラリだけで動く） ----

class Check:
    def __init__(self, root, dry):
        self.root, self.dry = root, dry
        self.base = os.path.join(root, "tools", "voice")
        self.work = os.path.join(self.base, "work", "check")
        self.log_path = os.path.join(self.base, "voice_check.log")
        self.report = os.path.join(root, "reports", "voice_check_result.txt")
        self.python = os.path.join(self.base, ".venv", "Scripts" if WINDOWS else "bin", "python.exe" if WINDOWS else "python")
        self.rows, self.speed, self.pc, self.voice_ok, self.threads = [], {}, "", False, None
        self.error = ""

    # 記録と表
    def log(self, text):
        with open(self.log_path, "a", encoding="utf-8", errors="replace") as f:
            f.write(time.strftime("%H:%M:%S ") + text + "\n")

    def row(self, name, mark, detail=""):
        """detail は、改行で分けると表でも別の行になる。原因を先頭の行に置く。"""
        detail = "\n".join(x for x in (one_line(y, 3000) for y in detail.split("\n")) if x)
        self.rows = [r for r in self.rows if r[0] != name] + [(name, mark, detail)]
        self.log("%s %s %s" % (name, mark, detail))
        say("   → %s %s" % (mark, detail.replace("\n", "\n     ")))
        self.save()

    def table(self):
        """写真1枚に収まる表（45行まで）。× の説明は8行まで出し、入らない時だけ縮めて、縮めた印を付ける。"""
        for most in range(8, 2, -1):
            out = self.draw(most)
            if len(out) <= 42:
                break
        return out

    def draw(self, most):
        line = "=" * 76
        self.cut = False
        out = [line, " 声の道具の試し 結果  %s%s" % (time.strftime("%Y-%m-%d %H:%M"), "  （Mac の試し）" if self.dry else ""),
               " PC: " + self.pc, "-" * 76]
        for name, mark, detail in self.rows:
            parts, cut = fold(detail.split("\n"), 52, most if mark in "×△" else 4)
            self.cut = self.cut or cut
            out.append(" %s%s %s" % (pad(name, 19), pad(mark, 2), parts[0]))
            out += [" " * 23 + p for p in parts[1:]]
        if self.speed:
            out.append("-" * 76)
            out.append(" 速さ    読み込み   10秒の声（5秒まで）  60秒の会議（30秒まで）  両方に声")
            for name, _, _, _ in MODELS:
                r = self.speed.get(name)
                if not r:
                    continue
                cell = lambda k, good, ok: ("%s %.1f秒" % ("○" if r[k] <= good else "△" if r[k] <= ok else "×", r[k])) if k in r else "−"
                out.append(" %s%s%s%s%s" % (pad(name, 8), pad("%.1f秒" % r["load"] if "load" in r else "−", 11),
                                            pad(cell("talk", 5, 10), 21), pad(cell("meet", 30, 30), 24),
                                            "%.1f秒" % r["both"] if "both" in r else "−"))
                if r.get("error"):
                    parts, cut = fold(r["error"].split("\n"), 70, 4)
                    self.cut = self.cut or cut
                    out += ["    " + p for p in parts]
            out += [(" 読む文  " if i == 0 else "         ") + p for i, p in enumerate(wrap(READ_ALOUD, 64))]
            for name, _, _, _ in MODELS:
                text = self.speed.get(name, {}).get("text")
                if text is not None:
                    out += [(" " + pad(name, 8) if i == 0 else "         ") + p for i, p in enumerate(wrap(text or "（空）", 64)[:3])]
        out += [line]
        return out

    def save(self, final=False):
        try:
            os.makedirs(os.path.dirname(self.report), exist_ok=True)
            tail = [] if final else ["（途中まで。まだ終わっていない）"]
            table = self.table()
            if self.cut:                            # 表で縮めた物は、下に切らない全文を置く
                tail += ["", "---- 切らない全文 ----"] + ["%s %s\n%s\n" % r for r in self.rows if r[1] in "×△"]
                tail += ["%s\n%s\n" % (k, r["error"]) for k, r in self.speed.items() if r.get("error")]
            with open(self.report, "w", encoding="utf-8") as f:
                f.write("\n".join(table + tail) + "\n")
        except OSError as e:
            self.error = error_text(e)

    # 別のプロセスを動かす
    def run(self, cmd, timeout, label, show=False):
        """(終わりの番号, 出た文) を返す。番号が None なら、時間切れか、始められなかった。"""
        env = dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
        out_path = os.path.join(self.work, "out.txt")
        self.log("$ " + " ".join(cmd))
        begin = time.monotonic()
        with open(out_path, "wb") as out:
            try:
                p = subprocess.Popen(cmd, cwd=self.base, env=env, stdin=subprocess.DEVNULL,
                                     stdout=None if show else out, stderr=out)
            except OSError as e:
                self.log("始められない: " + error_text(e))
                return None, "実行できない: " + error_text(e)
            try:
                while True:
                    try:
                        code = p.wait(timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        gone = time.monotonic() - begin
                        if gone > timeout:
                            p.kill()
                            code = None
                            break
                        if label:
                            say("   %s … %d秒" % (label, gone), end="\r")
            except BaseException:
                p.kill()
                raise
        if label:
            say(" " * 70, end="\r")
        with open(out_path, "rb") as f:
            text = f.read().decode("utf-8", "replace")
        self.log(text)
        if code is None:
            text += "\n%d秒待っても終わらないので止めた" % timeout
        return code, text

    def step(self, name, args, timeout, label="", show=False):
        """部品を使う仕事を1つ、仮想環境の python で動かす。(結果, 失敗の言葉)"""
        box = os.path.join(self.work, name)
        for tail in (".out.json", ".err.txt", ".tmp"):
            if os.path.exists(box + tail):
                os.remove(box + tail)
        with open(box + ".in.json", "w", encoding="utf-8") as f:
            json.dump(args, f)
        code, text = self.run([self.python, os.path.abspath(__file__), "--step", name, "--box", box], timeout, label, show)
        result, why = {}, ""
        try:
            with open(box + ".out.json", encoding="utf-8") as f:
                result = json.load(f)
        except (OSError, ValueError):
            pass
        if code != 0:
            if os.path.exists(box + ".err.txt"):
                with open(box + ".err.txt", encoding="utf-8") as f:
                    why = f.read()
            else:
                number = "" if code is None else "急に終わった（番号 0x%X）\n" % (code & 0xFFFFFFFF)
                why = number + tail_of(text)
        return result, why

    # 1〜8
    def look_pc(self):
        info = pc_info()
        self.pc = info["text"]
        self.cores = info["cores"]
        say("   " + self.pc)
        free = shutil.disk_usage(self.base).free / 1e9
        have = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(self.base) for f in fs) / 1e9
        v = "%d.%d.%d" % sys.version_info[:3]
        detail = "空き %.0fGB / Python %s（%s）" % (free, v, "64bit" if sys.maxsize > 2 ** 32 else "32bit")
        store = "WindowsApps" in sys.executable or "PythonSoftwareFoundation" in (sys.base_prefix + sys.executable)
        if WINDOWS:
            detail += " Store版" if store else " Store版ではない"
            if len(self.base) > 130:
                detail += " / 場所の名前が長い（%d字）" % len(self.base)
        bad = []
        if free + have < NEED_GB:
            bad.append("空きが %dGB 要る" % NEED_GB)
        if sys.version_info[:2] != (3, 11):
            bad.append("Python 3.11 が要る")
        if WINDOWS and platform.machine().upper() != "AMD64":
            bad.append("この CPU の種類（%s）用の部品が無い" % platform.machine())
        self.row("1 空きと Python", "×" if bad else "○", " / ".join(bad + [detail]))
        if bad:
            raise Stop

    def make_venv(self):
        code, text = self.run([sys.executable, "-m", "venv", os.path.join(self.base, ".venv")], 600, "部品の置き場を作っています")
        if code == 0:
            code, text = self.run([self.python, "-c", "import sys; print(sys.version)"], 120, "動くかを見ています")
        if code != 0:
            self.row("2 部品を入れる", "×", "部品の置き場が作れない\n" + tail_of(text))
            raise Stop

    def install(self):
        lines = [x.strip() for x in PACKAGES.splitlines() if x.strip()]
        if not WINDOWS:
            lines = [x.split()[0] for x in lines if not x.startswith(("pyaudiowpatch", "colorama"))]
        want = os.path.join(self.work, "packages.txt")
        with open(want, "w", encoding="ascii") as f:
            f.write("\n".join(lines) + "\n")
        t = time.monotonic()
        # truststore = Windows に入っている証明書で相手を確かめる（確かめを切るのではない）
        code, text = self.run([self.python, "-m", "pip", "install", "--use-feature=truststore", "--index-url", "https://pypi.org/simple",
                               "--only-binary", ":all:", "--progress-bar", "off", "-r", want], 1800, "部品を入れています（数分）")
        if code != 0:
            self.row("2 部品を入れる", "×", pip_reason(text))
            raise Stop
        self.row("2 部品を入れる", "○", "%d個 / %d秒" % (len(lines), time.monotonic() - t))

    def imports(self):
        got, why = self.step("import", {}, 600, "部品を読み込んでいます（初回は時間がかかる）")
        done = got.get("done", {})
        bad = import_reasons(done)
        if why:
            bad.insert(0, "%s で止まった: %s" % (got.get("now") or "始める所", why))
        self.reazon_ok = done.get("sherpa_onnx", "").startswith("ok")
        need = [k for k in IMPORTS if k != "sherpa_onnx" and (WINDOWS or k != "pyaudiowpatch")]
        fine = all(done.get(k, "").startswith("ok") for k in need)
        if bad and WINDOWS:
            dll = {n: has_dll(n) for n in ("msvcp140", "vcruntime140_1")}
            bad.insert(len(bad) if all(dll.values()) else 0, "Windows の部品: " + " ".join("%s=%s" % (n, "あり" if x else "なし") for n, x in dll.items()))
        self.row("3 部品を読み込む", "○" if fine and not bad else "△" if fine else "×", "\n".join(bad) or "%d個とも読めた" % len(done))
        if not fine:
            raise Stop

    def mic(self):
        if self.dry:
            self.row("4 マイク", "−", "飛ばした（Windows だけ。声は Mac の say で作った）")
            mac_voice(self.work)
            self.voice_ok = True
            return
        say()
        say("   " + "-" * 60)
        say("   次の文を、ふだんの声で10秒読んでください（途中で切れても大丈夫）")
        say()
        say("     「" + READ_ALOUD + "」")
        say()
        for turn in (1, 2):
            ask("   準備ができたら Enter を押す ＞ ")
            r, why = self.step("mic", dict(folder=self.work, sec=10), 60, show=True)
            self.voice_ok = not why and r.get("voiced", 0) >= 2
            if self.voice_ok or why or turn == 2:
                break
            say("   声が入っていません（大きさ %s）。マイクが消音になっていないかを見て、もう一度読んでください。" % r.get("peak"))
        if why:
            self.row("4 マイク", "×", why + "\n" + mic_permission())
            return
        detail = "%s / %dHz %dch / 声 %.1f秒 / 大きさ %d" % (r["device"], r["rate"], r["channels"], r["voiced"], r["peak"])
        if self.voice_ok:
            self.row("4 マイク", "○", detail)
        else:
            what = "1つも届かない" if not r["blocks"] else "全部0（止められている）" if r["peak"] == 0 else "声が小さい・無い"
            self.row("4 マイク", "×", what + "\n" + mic_permission() + "\n" + detail)

    def speaker(self):
        if self.dry:
            self.row("5 PC から出る音", "−", "飛ばした（Windows だけ）")
            return
        say("   PC の消音を外してください（小さい音が2秒鳴ります）")
        time.sleep(3)
        r, why = self.step("speaker", dict(folder=self.work), 60, "録っています")
        if why:
            self.row("5 PC から出る音", "×", why)
            return
        fine = r["tone"] >= 1.2
        drift = abs(r["sec"] - r["took"])
        detail = "%s / %dHz %dch / 録れた音 %.1f秒 / 無音の埋め%s / 替わりの見張り%s" % (
            r["device"], r["rate"], r["channels"], r["tone"], "○" if drift < 0.6 else "×（%.1f秒ずれ）" % drift, "○" if r["watch"] else "×")
        if not fine:
            what = "鳴らせない: " + r["played"] if r["played"] else "1つも届かない" if not r["blocks"] else "確かめの音が入っていない（大きさ %d）" % r["peak"]
            detail = what + "\n" + detail
        self.row("5 PC から出る音", "○" if fine else "×", detail)

    def models(self):
        done = []
        for name, repo, commit, files in MODELS:
            if name == "reazon" and not self.reazon_ok:
                continue
            folder = os.path.join(self.base, "models", name)
            os.makedirs(folder, exist_ok=True)
            for file, size, digest in files:
                try:
                    fetch("https://huggingface.co/%s/resolve/%s/%s" % (repo, commit, file), os.path.join(folder, file), size, digest,
                          "%s %s" % (name, file), self.log)
                except Exception as e:
                    self.log(traceback.format_exc())
                    self.row("6 認識モデル", "×", "%s\n止まった所: %s の %s / 取れた物: %s" % (error_text(e), name, file, "・".join(done) or "なし"))
                    self.have = done
                    return
            done.append(name)
        self.have = done
        self.row("6 認識モデル", "○", "・".join(done) + "（中身の照合も合った）")

    def speeds(self):
        if not self.voice_ok:
            self.row("7 速さ", "−", "測れない（声が録れなかったため）")
            return
        if not self.have:
            self.row("7 速さ", "−", "測れない（認識モデルが1つも取れなかったため）")
            return
        n = self.cores or 4
        tries = sorted({min(4, n), min(8, n), min(16, n)})
        for name in sorted(self.have, key=["small", "reazon", "turbo"].index):
            r, why = self.step("speed", dict(folder=self.work, model=name, threads=[self.threads] if self.threads else tries),
                               900, name + " で測っています")
            if why:
                r["error"] = why
            elif not self.threads:
                self.threads = r["threads"]
            self.speed[name] = r
            self.save()
        bad = [k for k, r in self.speed.items() if r.get("error")]
        first = self.speed.get("small", {}).get("tried", {})
        if len(bad) == len(self.speed):
            self.row("7 速さ", "×", "1つも測れなかった（下の表）")
            return
        self.row("7 速さ", "△" if bad else "○", "測れた（下の表）/ 同時に使う数 %s%s" % (
            self.threads, "（" + " ".join("%s=%.1f秒" % x for x in first.items()) + "）" if len(first) > 1 else ""))
        with open(os.path.join(self.base, "check.json"), "w", encoding="utf-8") as f:
            json.dump(dict(threads=self.threads, speed=self.speed), f, ensure_ascii=False, indent=1)

    def clean(self):
        for _ in range(5):
            shutil.rmtree(self.work, ignore_errors=True)
            if not os.path.exists(self.work):
                break
            time.sleep(1)
        left = [f for _, _, fs in os.walk(self.work) for f in fs if f.endswith((".pcm", ".wav", ".aiff"))]
        self.row("8 録音を消す", "×" if left else "○", "残っている: " + " ".join(left) if left else "消した")

    def main(self):
        os.makedirs(self.base, exist_ok=True)
        shutil.rmtree(self.work, ignore_errors=True)        # 前の回が途中で終わっていた時の残り
        os.makedirs(self.work, exist_ok=True)
        ignore = os.path.join(self.base, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="ascii") as f:
                f.write(".gitignore\n.venv/\nmodels/\nwork/\n*.log\ncheck.json\n")
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("voice_check " + time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
        stay_awake()
        plan = [("[1/8] 空きと Python を見ます", self.look_pc), ("[2/8] 部品を入れます（3〜10分。そのままお待ちください）", self.make_venv),
                ("", self.install), ("[3/8] 部品が動くかを見ます", self.imports), ("[4/8] マイク", self.mic),
                ("[5/8] PC から出る音", self.speaker),
                ("[6/8] 認識モデルを取ります（約2.3GB）\n\n   ★ ここから先は、席を離れて大丈夫です。画面は閉じないでください ★\n", self.models),
                ("[7/8] 速さを測ります（数分）", self.speeds)]
        try:
            for title, work in plan:
                if title:
                    say("\n" + title)
                work()
        except Stop:
            pass
        except KeyboardInterrupt:
            self.row("途中で止めた", "−", "Ctrl+C")
        except Exception as e:
            self.log(traceback.format_exc())
            at = traceback.extract_tb(e.__traceback__)[-1]
            self.row("道具の中の失敗", "×", "%s（%d行目）" % (error_text(e), at.lineno))
        say("\n[8/8] 録音を消します")
        try:
            self.clean()
        except Exception as e:
            self.row("8 録音を消す", "×", error_text(e))
        self.save(final=True)
        say("\n\n" + "\n".join(self.table()))
        say(" 次にすること: ターミナルを上まで広げて、この表を写真に撮って送る")
        say("（入りきらない時は reports の voice_check_result.txt を開いて撮る%s）" % ("・保存できなかった: " + self.error if self.error else ""))
        return 1 if any(r[1] == "×" for r in self.rows) else 0


def fold(lines, n, most):
    """表の幅 n に折り、most 行に収める。入らない時は、長い行から縮めて「…」を付ける。(行, 縮めたか)"""
    parts = [wrap(x, n) for x in lines] or [[""]]
    cut = False
    while sum(len(p) for p in parts) > most and max(len(p) for p in parts) > 1:
        p = max(parts, key=len)
        p.pop()
        p[-1] = clip(p[-1], n)
        cut = True
    out = [x for p in parts for x in p]
    if len(out) > most:
        out, cut = out[:most - 1] + [clip(out[most - 1], n)], True
    return out, cut


def clip(text, n):
    while width(text) > n - 2:
        text = text[:-1]
    return text.rstrip("…") + "…"


def import_reasons(done):
    """読めなかった部品を、同じ原因ごとに1行にまとめる。多い原因から。"""
    groups = {}
    for name, text in done.items():
        if text.startswith("ok"):
            continue
        text = re.sub(r"DLL load failed while importing \w+: ", "", text)
        text = re.sub(r"'[^']*[\\/]([^'\\/]+)'", r"\1", text)              # 長い道は、最後の名前だけにする
        kind, _, rest = text.partition(": ")
        groups.setdefault(re.sub(r"^\[WinError \d+\] ", "", rest) or kind, []).append((name, text))
    out = []
    for same in sorted(groups.values(), key=len, reverse=True):
        out.append("%s ← %s" % (max((t for _, t in same), key=len), "・".join(n for n, _ in same)))
    return out


def pip_reason(text):
    """pip の長い出力から、元の原因（通信・証明書・拒否）を先に、最後の ERROR の行を後に出す。"""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    causes = {}
    for x in lines:
        if not re.search(r"proxy|ssl|certificate|connection|timed? ?out|forbidden|denied|blocked|WinError|\b40[37]\b|拒否|ブロック", x, re.I):
            continue
        if not re.match(r"WARNING|ERROR|Could not|OSError|PermissionError|実行できない", x):
            continue
        x = re.sub(r"^WARNING: Retrying \(Retry\(.*?\)\) after connection broken by ", "", x)
        x = re.sub(r"<[\w.]+ object at 0x\w+>: ", "", x)
        x = re.sub(r": /[\w./-]*$", "", x).strip("'")
        x = re.sub(r"^Could not fetch URL .*?\(Caused by (.*)\) - skipping$", r"\1", x)
        causes[x] = causes.get(x, 0) + 1
    out = sorted(causes, key=causes.get, reverse=True)[:3]
    out += [x for x in lines if x.startswith("ERROR")][-1:]
    if not causes:
        out += lines[-3:]
    return "\n".join(dict.fromkeys(out)) or "言葉が何も出なかった"


def tail_of(text):
    return "\n".join([x for x in text.splitlines() if x.strip()][-4:])


def page_text(data):
    """止めるページ（HTML）から、人が読む文だけを取り出す。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("cp932", "replace")
    text = re.sub(r"(?is)<(script|style)\b.*?(</\1>|$)", " ", text)
    return one_line(re.sub(r"<[^>]*>?", " ", text), 200) or "（文字なし）"


def ask(text):
    try:
        import msvcrt
        while msvcrt.kbhit():                   # 待っている間に打たれた分を捨てる
            msvcrt.getwch()
    except Exception:
        pass
    try:
        input(text)
    except EOFError:
        say()


def stay_awake():
    """終わるまで、PC が自動で眠らないようにする（設定は変えない。この道具が終わると元に戻る）。"""
    if WINDOWS:
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        except Exception:
            pass


def has_dll(name):
    try:
        import ctypes
        ctypes.WinDLL(name + ".dll")
        return True
    except OSError:
        return False


def mic_permission():
    """Windows の「マイクを使ってよいか」の設定を読む（変えない）。"""
    try:
        import winreg
    except ImportError:
        return ""
    top = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    out = []
    for label, root, key in (("PC全体", winreg.HKEY_LOCAL_MACHINE, top), ("利用者", winreg.HKEY_CURRENT_USER, top),
                             ("普通のアプリ", winreg.HKEY_CURRENT_USER, top + r"\NonPackaged"),
                             ("Store版Python", winreg.HKEY_CURRENT_USER, top + r"\PythonSoftwareFoundation.Python.3.11_qbz5n2kfra8p0")):
        try:
            with winreg.OpenKey(root, key) as k:
                out.append("%s=%s" % (label, winreg.QueryValueEx(k, "Value")[0]))
        except OSError:
            out.append(label + "=印なし")
    return "マイクの許可 " + " ".join(out)


def pc_info():
    name, cores, mem, power = platform.processor() or platform.machine(), None, None, ""
    if WINDOWS:
        import ctypes
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            pass
        try:
            class Memory(ctypes.Structure):
                _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(k, ctypes.c_ulonglong) for k in "abcdefg"]
            m = Memory()
            m.size = ctypes.sizeof(m)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                mem = (m.a / 2 ** 30, m.b / 2 ** 30)
        except Exception:
            pass
        try:
            class Core(ctypes.Structure):
                _fields_ = [("mask", ctypes.c_size_t), ("kind", ctypes.c_int), ("rest", ctypes.c_ulonglong * 2)]
            size = ctypes.c_ulong(0)
            ctypes.windll.kernel32.GetLogicalProcessorInformation(None, ctypes.byref(size))
            box = (Core * (size.value // ctypes.sizeof(Core)))()
            if ctypes.windll.kernel32.GetLogicalProcessorInformation(box, ctypes.byref(size)):
                cores = sum(1 for c in box if c.kind == 0) or None
        except Exception:
            pass
        try:
            class Power(ctypes.Structure):
                _fields_ = [("ac", ctypes.c_ubyte), ("rest", ctypes.c_ubyte * 3), ("more", ctypes.c_ulong * 2)]
            s = Power()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
                power = {0: "電池で動いている（遅くなる）", 1: "電源につないでいる"}.get(s.ac, "")
        except Exception:
            pass
    logical = os.cpu_count()
    text = "%s / コア %s（同時 %s）" % (name, cores or "?", logical)
    if mem:
        text += " / メモリ %.0fGB（空き %.0fGB）" % mem
    return dict(text=text + (" / " + power if power else ""), cores=cores or (logical and max(1, logical // (2 if WINDOWS else 1))))


def mac_voice(folder):
    """Mac の試しだけで使う。画面の文を say に読ませて、マイクの代わりにする。"""
    import wave
    a, b = os.path.join(folder, "say.aiff"), os.path.join(folder, "say.wav")
    subprocess.run(["say", "-v", "Kyoko", "-o", a, MAC_SAY], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", a, b], check=True)
    with wave.open(b) as w:
        data = w.readframes(min(w.getnframes(), 10 * 16000))
    with open(os.path.join(folder, "voice.pcm"), "wb") as f:
        f.write(data)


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


def find_root(dry):
    """作業フォルダ＝このファイルを置いた _inbox の1つ上。_inbox でない時は、今いるフォルダ。"""
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(here).lower() == "_inbox":
        return os.path.dirname(here)
    if dry:
        return os.path.join(tempfile.gettempdir(), "voice_check_mac")
    return os.getcwd()


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="声の道具の試し")
    ap.add_argument("--mac-dry-run", action="store_true", help="Windows だけの項目を飛ばして Mac で通す")
    ap.add_argument("--root", help="作業フォルダ（ふだんは要らない）")
    ap.add_argument("--step", help=argparse.SUPPRESS)
    ap.add_argument("--box", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.step:
        child_main(a.step, a.box)
    if not WINDOWS and not a.mac_dry_run:
        say("Windows 用です。Mac では --mac-dry-run を付けてください。")
        return 2
    return Check(os.path.abspath(a.root or find_root(a.mac_dry_run)), a.mac_dry_run).main()


if __name__ == "__main__":
    sys.exit(main())
# sha256: f2f845564e7bdd6f7b966df01e9e840011cd01ba4803b7ba1c341727dde35fa3
