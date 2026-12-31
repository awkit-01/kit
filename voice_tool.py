#!/usr/bin/env python3
"""voice_tool.py - 声を文字にする小さな窓「VoiceOn mini」（Windows・Python 3.11 用）

先に voice_check.py を1回動かしておく（部品と認識モデルは、その時に入った物を使う）。
最初の1回（作業フォルダの直下で）:  python _inbox\\voice_tool.py
  → tools\\voice に自分を置き、デスクトップに起動の印を作って、窓を開く。次からは印を押すだけ。

話す: 文字を入れたい所を押しておき、「話す」を押して話し、もう一度押す。数秒で文字が入る（送信はしない）。
      話している間は、途中の文字が窓に出る（見るだけ。入るのは止めた後の文。話している間に文字にした所は使い回し、
      止めた後は残りの分だけを文字にするので、長く話しても待ちが短い）。
      重い時は tools\\voice\\settings.json に {"live": false} と書くと、途中の文字を出さない。
      画面の下の中央にも、話している間だけ「準備中」「入力中」の帯が出る（{"band": false} と書くと出さない）。
F9:   「話す」を押すのと同じ。デスクトップの印「VoiceOn 話す」に、Windows の標準のショートカットキーとして付けてある
      （キーを替える・やめる時は、その印を右クリック → プロパティ → ショートカット キー）。
会議: 「会議」を押して始め、もう一度押して終える。裏で文字にして meetings に置き、録音は消す。

この道具は通信しない。キー操作を見張らない。文字を入れる時だけ、Ctrl+V を1回代わりに押す。
"""
import time
WOKE = time.time()      # このプロセスが動き始めた時刻。F9 の合図に書き、窓が気づくまでの秒を記録に残す（ほかの読み込みより先に取る）
import datetime
import faulthandler
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import traceback
import unicodedata

# 使う認識モデル（small / turbo / reazon / haas。haas は haas_tool.py で入れて --on で替える。会議も一緒に替わる）。試しの結果を見て、ここを1か所直せば変わる。
# 直さずに試す時は tools\voice\settings.json に {"talk": "small", "meet": "turbo"} のように書く。
DEFAULTS = {"talk": "reazon", "meet": "reazon", "threads": 0,     # threads 0 = 試しで速かった数を使う
            "live": True, "live_sec": 1.5,                      # 話している間の途中の文字（出すか・何秒ごとか）
            "band": True}                                       # 「話す」の間だけ、画面の下の中央に帯を出すか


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


# ==== 共通1 録音 ここから（voice_check.py とほぼ同じ中身） ====
# 違う所: TrackWriter は、決めた長さ（3時間）より後を書かない。
#         「話す」の録音の始まりは、最初の音が届いた時にする（下の MemoryTrack）。
#         「話す」の録音は、片づけを待たずに戻る（待つのと、済んだかを確かめるのは talk_main）。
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

    def __init__(self, folder, name, t0, chunk_sec=300, limit_sec=3 * 3600):
        self.folder, self.name, self.t0 = folder, name, t0
        self.limit = limit_sec    # これより後は書かない（PC が眠って起きた時に、何時間もの無音を書かないため）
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
        if not len(samples) or t_end - self.t0 > self.limit:
            return
        gap = int((t_end - self.t0) * RATE) - len(samples) - self.written
        if gap > self.GAP:
            self._silence(gap)
        self._put(samples)
        self.level = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768

    def tick(self, now):
        late = int(min(now - self.t0, self.limit) * RATE) - self.written
        if late > self.IDLE:
            self._silence(late - self.KEEP)
            self.level = 0.0

    def close(self, now):
        self.ended = now
        self._silence(int(min(now - self.t0, self.limit) * RATE) - self.written)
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
    start = time.monotonic()
    first_id = watch(flow)
    checked = time.monotonic()
    p = pa.PyAudio()
    prepared = time.monotonic()
    stream = None
    try:
        stream, info, rate, ch = open_input(pa, p, kind, callback)
        change = Resampler(rate, ch)
        heard = looked = time.monotonic()
        if report:
            took = [round(checked - start, 2), round(prepared - checked, 2), round(heard - prepared, 2)]
            report(dict(event="open", device=info["name"], rate=rate, channels=ch, took=took))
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
        ok = []

        def shut():
            try:
                if stream:
                    stream.stop_stream()
                    stream.close()
                p.terminate()
                ok.append(1)
            except Exception:
                pass
        th = threading.Thread(target=shut, daemon=True, name="shut")
        if hasattr(writer, "shut"):
            writer.shut = (th, ok)
            th.start()
        else:
            th.start()
            th.join(3)


def read_pcm(path):
    import numpy as np
    with open(path, "rb") as f:
        data = f.read()
    return np.frombuffer(data[: len(data) // 2 * 2], np.int16)
# ==== 共通1 録音 ここまで ====


# ==== 共通2 文字にする ここから（voice_check.py とほぼ同じ中身） ====
# 違う所: voiced_sec（声の秒の数え方）は、真っさらな 0 だけの区切りを除いて数える。
#         dictate は、話している間に文字にした区切りを、止めた後に使い回せる（sound_mark・Memo）。
MIN_AUDIO_SEC = 0.4      # これより短い音は押し間違い
MIN_VOICED_SEC = 0.2     # 声のある時間がこれより短ければ無音とみなす
MIN_HINT_SEC = 3.0       # これより短い音には手がかりを渡さない（手がかりの語がそのまま出るため）
MAX_PIECE_SEC = 28.0     # 1回に渡す長さの上限
CUT_SEARCH_SEC = 6.0     # 切る所（いちばん静かな所）を探す範囲
STYLE = "えっと、今日は天気がいいですね。そうですね、少し歩きましょうか。"   # 句読点を付けさせるための見本


def voiced_sec(samples, rate=RATE):
    """声のある時間（秒）。静かな所（下から1割の大きさ）より 12dB 以上大きい 20ms の区切りを数える。

    真っさらな 0 だけの区切りは、時計で埋めた所か、何も鳴っていない所。静かな所の見積もりに入れると、
    ただの雑音まで声に見えてしまうので、はじめに除く。
    """
    import numpy as np
    step = rate // 50
    n = len(samples) // step
    x = np.asarray(samples[: n * step], np.float64).reshape(n, step)
    e = (x ** 2).mean(axis=1)
    e = e[e > 0]
    if not len(e):
        return 0.0
    db = 20 * np.log10(np.sqrt(e) / 32768)
    floor = np.sort(db)[len(db) // 10]
    if floor > -50:                     # ずっとうるさい音は見分けられないので、全部を声とみなす
        return len(db) * step / rate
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


SENTENCE_END = re.compile(r"(です|ます|でした|ました|ません|ください|下さい|ですか|ますか|でしょうか|でしょう|ですね|ますね|ですよ|ますよ)$")


class ReazonEngine:
    joins = False       # 1文ずつの声で育った部品。間をはさんだ2文を1回で渡すと、片方が丸ごと消えることがある

    def __init__(self, folder, threads):
        import sherpa_onnx
        f = {k: os.path.join(folder, k + "-epoch-99-avg-1.int8.onnx") for k in ("encoder", "decoder", "joiner")}
        self.model = sherpa_onnx.OfflineRecognizer.from_transducer(
            f["encoder"], f["decoder"], f["joiner"], os.path.join(folder, "tokens.txt"), num_threads=threads)
        import numpy as np
        speech_regions(np.zeros(RATE, np.int16))            # 声の見分けを先に読み込む（最初の1回を待たせない）

    def fit(self, hint):
        return ""

    def run(self, samples, hint="", words=False):
        import numpy as np
        pad = np.zeros(int(0.9 * RATE), np.float32)         # 前後に無音が無いと、頭の語が落ちる
        st = self.model.create_stream()
        st.accept_waveform(RATE, np.concatenate([pad, to_float(samples), pad]))
        self.model.decode_stream(st)
        text = st.result.text.strip()
        if SENTENCE_END.search(text):                       # この部品は句読点を付けないので、言い切った所にだけ足す
            text += "。"
        return [(0.0, len(samples) / RATE, text)]


def load_engine(name, models, threads):
    """models はフォルダの場所。通信はしない（フォルダの中のファイルだけを読む）。"""
    if name == "haas":                                      # 隣に置いた haas_tool.py（無ければ ImportError＝呼ぶ側が reazon にする）
        from haas_tool import HaasEngine
        return HaasEngine(os.path.join(models, name), threads)
    return (ReazonEngine if name == "reazon" else WhisperEngine)(os.path.join(models, name), threads)


def make_hint(words, style=False):
    """認識の手がかり。style=True は「話す」用（句読点を付けさせる見本の文を足す）。"""
    if style:
        return "、".join(words or ["口述の文"]) + "。" + STYLE
    return "、".join(words)


def sound_mark(samples):
    """音そのものの印。1点でも違えば別の印になる。"""
    import numpy as np
    return hashlib.blake2b(np.ascontiguousarray(samples, np.int16).tobytes(), digest_size=16).digest()


class Memo:
    """「話す」で、声の区切りを文字にした結果を、区切りの音そのものを鍵にして覚えておく（話している間に作り、止めた後に使う）。

    使い回すのは、音が1点も違わない区切りだけ。音が違えば（切り方・持ち上げ方・長さが替わった時も）もう一度文字にするので、
    使い回しても、全部を最初から文字にした時と同じ文になる。
    """

    def __init__(self, known=None):
        self.known = known or {}    # 前に文字にした区切り {鍵: 文}
        self.kept = {}              # 今回使った区切り {鍵: 文}（次の回に渡す）
        self.hit = self.all = 0.0   # 使い回した音の秒・全部の音の秒

    def read(self, engine, piece, hint):
        key = (hint, len(piece), sound_mark(piece))
        sec = len(piece) / RATE
        self.all += sec
        if key in self.known:
            text = self.known[key]
            self.hit += sec
        else:
            text = "".join(t for _, _, t in engine.run(piece, hint))
        self.kept[key] = text
        return text


def dictate(samples, engine, words=(), pairs=(), memo=None, cut=None):
    """「話す」の音（int16・16000Hz）を1つの文にする。声が無ければ空の文。

    memo: 前に文字にした区切りを使い回す時の Memo（音の同じ区切りだけを使う）。cut: 真を返したら途中でやめて None を返す。
    """
    sec = len(samples) / RATE
    if sec < MIN_AUDIO_SEC or voiced_sec(samples) < MIN_VOICED_SEC:
        return ""
    samples = lift_quiet(samples)
    hint = engine.fit(make_hint(list(words), True)) if sec >= MIN_HINT_SEC else ""
    if cut and cut():                                   # 止められていたら、声の見分け（長い音では重い）にも進まない
        return None
    raw = ""
    # 1文ずつの部品には、短い間（0.3秒）でも切り、短い返事（はい）も拾って渡す
    for x, y in [(0.0, sec)] if engine.joins else speech_regions(samples, getattr(engine, "silence", 300), 50):
        text = ""
        for a, b in split_quiet(samples, x, y):
            if cut and cut():
                return None
            piece = samples[int(a * RATE):int(b * RATE)]
            text += memo.read(engine, piece, hint) if memo else "".join(t for _, _, t in engine.run(piece, hint))
        if raw and text and not engine.joins and raw[-1] not in "。、？！?!":
            raw += "、"                                     # 声の切れ目
        raw += text
    text = apply_terms(punctuate(strip_fillers(strip_style_leak(tidy(raw), hint))), pairs)
    return text if engine.joins else text.rstrip("、")


def speech_regions(samples, silence=600, shortest=200):
    """声のある所（秒）。faster-whisper に入っている声の見分けを使う。silence＝切れ目とみなす間、shortest＝声とみなす最短（ミリ秒）。"""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    got = get_speech_timestamps(to_float(samples), VadOptions(min_silence_duration_ms=silence, speech_pad_ms=200,
                                                              min_speech_duration_ms=shortest))
    return [(g["start"] / RATE, g["end"] / RATE) for g in got]


def transcribe_track(samples, engine, words=(), pairs=()):
    """会議の1本を [(始まり秒, 終わり秒, 文)] にする。声の無い所は渡さない。"""
    import numpy as np
    if not len(samples) or not samples.any():
        return []
    samples = lift_quiet(samples)
    # 切る間は Haas でも 0.3 秒。長くすると、回り込んだ相手の声と自分の返事が1つの区切りになり、drop_echo が返事ごと落とす
    pieces = [p for a, b in speech_regions(samples, 600 if engine.joins else 300) for p in split_quiet(samples, a, b)]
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


WINDOWS = os.name == "nt"
TITLE = "VoiceOn mini"
TALK_LINK, TALK_KEY = "VoiceOn 話す", 0x78       # 0x78 = F9
PUSH_GAP_SEC = 1.0                               # これより短い間に続けて来た F9 の合図は、押しっぱなしとみなす
PUSH_OLD_SEC = 2.0                               # これより前の合図では話し始めない（窓が固まっていた間に押した分で、勝手に録らない）
PUSH_LOOK_MS = 30                                # F9 の合図だけを、この間（ミリ秒）ごとに見る（ほかの見直しは 0.1秒ごとのまま）
TAKE_BACK_SEC = 2.0
BRING_WAIT_SEC, BRING_STEP_SEC = 0.15, 0.01
SHELL_KINDS = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow")
THIS = os.path.abspath(__file__)
CHUNK_SEC = 300                 # 録音のファイル1つの長さ
MAX_MEETING_SEC = 3 * 3600      # 押し忘れの時に、自動で止める
MAX_TALK_SEC = 300
LIVE_LINES = 3                  # 途中の文字を出す行数（窓の大きさを変えないよう決めておく。あふれた分は末尾を見せる）
LEVEL_SEC = 0.15                # 話している間、声の大きさをこの間ごとに窓へ送る
BAND_NOTE_SEC = 2.0             # 帯に出す結果の短い言葉を、これだけ見せてから消す
LOST_SEC = 5                    # 声がこれだけあるのに文が1つも出ない時は、失敗とみなして音を残す
QUIET_SEC = 20                  # 相手の音がこれだけ来なければ知らせる
LOAD_WAIT_SEC = 300             # 話す係が認識モデルを読み込み終えるのを、これだけ待つ
OPEN_WAIT_SEC = 60              # 「話す」を押してから、マイクが開くのをこれだけ待つ。過ぎたら話す係を作り直す
WORK_WAIT_SEC = 240             # 止めてから、文が届くのをこれだけ待つ。録った長さの3倍の方が長ければ、そちらを待つ
SHUT_WAIT_SEC = 5               # 止めた後のマイクの片づけが、文を送った後もこれだけ終わらなければ、話す係を作り直す
MODEL_FILES = {                 # 認識モデルの中で、いちばん大きいファイルとその大きさ
    "small": ("model.bin", 483546902), "turbo": ("model.bin", 1617884929),
    "reazon": ("encoder-epoch-99-avg-1.int8.onnx", 154670139),
    "haas": ("encoder_weights.bin", 655100928)}

TERMS_TEMPLATE = """# 用語メモ（声を文字にする時の、手がかりと直しに使う）
# 書き方:
#   1行に1語。よく使う物を上に書く（手がかりに使えるのは、上からおよそ50語まで）
#   聞き間違いを直す時は「間違い => 正しい」と書く。直しは何行でも効く
#   # で始まる行は説明。人の名前は入れない
# 例（先頭の # を取ると効く）:
#   DDL
#   排他制御
#   グレップ => grep
"""


class Place:
    """道具の置き場。base = <作業フォルダ>\\tools\\voice"""

    def __init__(self, base):
        self.base = base
        self.root = os.path.dirname(os.path.dirname(base))
        self.models = os.path.join(base, "models")
        self.terms = os.path.join(base, "terms.txt")
        self.audio = os.path.join(base, "work", "meetings")
        self.meetings = os.path.join(self.root, "meetings")
        self.log = os.path.join(base, "voice_tool.log")
        self.lock = os.path.join(base, "work", "window.lock")
        self.alive = os.path.join(base, "work", "window.alive")     # 窓が開いている間だけある印（閉じると消える）
        self.show = os.path.join(base, "work", "window.show")
        self.push = os.path.join(base, "work", "talk.push")
        self.python = os.path.join(base, ".venv", "Scripts" if WINDOWS else "bin", "python.exe" if WINDOWS else "python")


def trim_log(place):
    """記録が 1MB を超えたら .old に替える（前の .old は消える）。"""
    try:
        if os.path.exists(place.log) and os.path.getsize(place.log) > 1000000:
            os.replace(place.log, place.log + ".old")
    except OSError:
        pass                            # ほかのプロセスが開いている間は替えられない。次の機会に


def write_log(place, text):
    """失敗の言葉と、始まり・止めた・終わりの1行だけを残す（聞き取った文は書かない）。"""
    trim_log(place)
    try:
        with open(place.log, "a", encoding="utf-8", errors="replace") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


CRASH_FILES = []                # faulthandler に渡したファイル。プロセスが終わるまで閉じない


def watch_crash(place, role):
    """次に落ちた時に、原因が記録（voice_tool.log）に残るようにする。プロセスごとに1回。聞き取った文は書かない。

    faulthandler: Python の外の部品（音・認識・窓）がプロセスごと落ちた時も、各スレッドがどこにいたかを書く。
    捕まえていない例外は、本線もスレッドも書く（窓の呼び返しの例外は App が書く）。"""
    def hook(where, kind, value, tb):
        write_log(place, "%s: 捕まえていない例外（%s）\n%s" % (role, where, "".join(traceback.format_exception(kind, value, tb))))
    sys.excepthook = lambda kind, value, tb: hook("本線", kind, value, tb)
    threading.excepthook = lambda a: hook("スレッド " + (a.thread.name if a.thread else "?"), a.exc_type, a.exc_value, a.exc_traceback)
    try:
        os.makedirs(place.base, exist_ok=True)
        trim_log(place)                 # 開いたままにすると、Windows では替えられなくなるので、その前に
        f = open(place.log, "a", encoding="utf-8", errors="replace")
        faulthandler.enable(file=f, all_threads=True)
        CRASH_FILES.append(f)
    except (OSError, ValueError, RuntimeError):
        pass                            # 記録が開けなくても、道具は動かす


def booted_at():
    """PC が起動した時刻（time.time の秒）。Windows だけ。分からなければ 0。再起動をまたいだかを見るため。"""
    if not WINDOWS:
        return 0
    try:
        import ctypes
        f = ctypes.windll.kernel32.GetTickCount64
        f.restype = ctypes.c_ulonglong
        return round(time.time() - f() / 1000.0)
    except Exception:
        return 0


def crash_note(place, since=""):
    """記録の末尾から、最後に落ちた知らせ（faulthandler が書いた頭の1行と、落ちたスレッドの数行）を1行にして返す。

    since の行（前の回の窓が開いた時の行）より前の物は見ない。無ければ空。"""
    data = ""
    for path in (place.log + ".old", place.log):    # 替えた直後でも見つかるように、前の分も見る
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 300000))
                data += f.read().decode("utf-8", "replace")
        except OSError:
            pass
    if since and since in data:
        data = data[data.rfind("\n", 0, data.rfind(since)) + 1:]       # 前の回の窓が開いた行の頭から
    at = max(data.rfind("Fatal Python error"), data.rfind("fatal exception"))
    if at < 0:
        return ""
    who = re.findall(r"\d\d:\d\d:\d\d (\S+(?: \S+)?): (?:始まり|開いた 版 \S+) pid (\d+)", data[:at])
    head, _, rest = data[data.rfind("\n", 0, at) + 1:].partition("\n")     # その行の頭から
    lines = rest.splitlines()
    cur = ([i for i, x in enumerate(lines) if x.startswith("Current thread")] or     # 落ちたスレッド
           [i for i, x in enumerate(lines) if x.startswith("Thread 0x")])
    spot = lines[cur[0]:cur[0] + 5] if cur else lines[:5]
    by = "（直前に始まった係: %s pid %s。どの係の物かは、この知らせだけでは決まらない）" % who[-1] if who else ""
    return re.sub(r"\s+", " ", " / ".join([head.strip()] + [x.strip() for x in spot if x.strip()]) + by)[:700]


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    for turn in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:         # ほかのソフトが一瞬つかんでいる時
            if turn == 19:
                raise
            time.sleep(0.1)


def settings(place):
    s = dict(DEFAULTS)
    own = read_json(os.path.join(place.base, "settings.json"), {})
    if isinstance(own, dict):
        s.update({k: v for k, v in own.items() if k in s})
    for k in ("talk", "meet"):
        if s[k] not in MODEL_FILES:
            s[k] = DEFAULTS[k]
    if s["talk"] == "haas" and not (isinstance(own, dict) and own.get("meet") in MODEL_FILES):
        s["meet"] = "haas"          # 会議の部品を自分で選んでいなければ、「話す」にそろえる（haas_tool.py の --on と --off で両方が替わる）
    for k in ("live", "band"):
        if not isinstance(s[k], bool):
            s[k] = DEFAULTS[k]
    if isinstance(s["live_sec"], bool) or not isinstance(s["live_sec"], (int, float)) or not 0.5 <= s["live_sec"] <= 10:
        s["live_sec"] = DEFAULTS["live_sec"]
    if not s["threads"]:
        s["threads"] = (read_json(os.path.join(place.base, "check.json"), {}) or {}).get("threads") or min(8, max(1, (os.cpu_count() or 4) // 2))
    return s


def read_terms(place):
    try:
        with open(place.terms, "rb") as f:
            data = f.read()
    except OSError:
        return [], []
    try:
        return parse_terms(data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return parse_terms(data.decode("cp932", "replace"))


def has_model(place, name):
    file, size = MODEL_FILES[name]
    path = os.path.join(place.models, name, file)
    return os.path.exists(path) and os.path.getsize(path) == size


def ready_engine(place, name, threads):
    """認識モデルを読み込む。場所は相対で渡す（日本語の入った道でも読めるように、今いる所を tools\\voice にしておく）。"""
    if not has_model(place, name):
        raise OSError("認識モデル %s が無い。%s をもう一度動かすと入る" % (name, "haas_tool.py" if name == "haas" else "voice_check.py"))
    os.chdir(place.base)
    return load_engine(name, "models", threads)


class SafeEngine:
    """Haas（「話す」と会議）。失敗した時は、その場で reazon に替えて同じ声をやり直し、その係が終わるまで reazon のまま。
    声があるのに文が空の時は、その区切りだけ reazon で読み直す（短い返事が消えないように）。"""

    def __init__(self, engine, spare, note):
        self.engine, self.load, self.note, self.other = engine, spare, note, None
        self.joins, self.silence, self.name = False, engine.silence, "haas"
        self.lock = threading.Lock()        # 途中の回と、止めた後の回が同時に来ることがある

    def fit(self, hint):
        return ""

    def spare(self):
        with self.lock:
            if self.other is None:
                self.other = self.load()
            return self.other

    def again(self, samples):
        """reazon で読む。Haas より細かく切って渡す（間をはさんだ2文を1回で渡すと、片方が消えることがあるため）。"""
        other, total = self.spare(), len(samples) / RATE
        parts = [samples[int(a * RATE):int(b * RATE)] for a, b in speech_regions(samples, 300, 50)] or [samples]
        return [(0.0, total, "".join(t for p in parts for _, _, t in other.run(p)))]

    def run(self, samples, hint="", words=False):
        engine = self.engine
        if engine is not None:
            try:
                got = engine.run(samples, hint, words)
                if any(t.strip() for _, _, t in got) or voiced_sec(samples) < MIN_VOICED_SEC:
                    return got
            except Exception as e:
                engine = None
                with self.lock:
                    if self.engine is not None:
                        self.note("Haas で文字にできないので reazon に替える（%s）" % error_text(e))
                        self.engine, self.name, self.silence = None, "reazon", 300      # 先に手放す（メモリが足りない時のため）
        return self.again(samples)


def safe_engine(place, s, name, role, safe=False):
    """認識の部品。Haas が使えない時は、わけを記録に残して reazon にする。safe: Haas を使わない（前の回が落ちた時）。"""
    import numpy as np

    def reazon():
        return ready_engine(place, "reazon", s["threads"])

    def note(text):
        write_log(place, role + ": " + text)
    if name != "haas":
        return ready_engine(place, name, s["threads"])
    if safe:
        note("前の回が途中で終わったので、Haas を使わず reazon にする")
        return reazon()
    try:
        n = (read_json(os.path.join(place.base, "haas.json"), {}) or {}).get("threads")
        engine = ready_engine(place, "haas", n if isinstance(n, int) and 0 < n <= 64 else s["threads"])
        speech_regions(np.zeros(RATE, np.int16))            # 声の見分けを先に読み込む（最初の1回を待たせない）
        engine.run(np.zeros(RATE, np.int16))
        return SafeEngine(engine, reazon, note)
    except Exception as e:
        note("Haas が使えないので reazon にする（%s）" % error_text(e))
        return reazon()


def talk_engine(place, s, safe=False):
    return safe_engine(place, s, s["talk"], "話す係", safe)


def error_text(e):
    return re.sub(r"\s+", " ", "%s: %s" % (type(e).__name__, e))[:300]


# ---- 会議: 録った音を文字にして、ファイルに置き、音を消す ----
#
# 会議1つ = work\meetings\<始まりの時刻>\ のフォルダ1つ。中に 5 分ごとの音と、どこまで終わったかの state.json。
#   stage: recording（録っている）→ recorded（録った）→ saved（会議ファイルに保存し、読み直せた）→ フォルダごと消える
#   texts: 音のファイルごとの、文字にした結果。途中で落ちても、済んだ分はやり直さない

def state_path(folder):
    return os.path.join(folder, "state.json")


def audio_files(folder):
    """時刻順（同じ時刻なら自分が先）。"""
    names = [n for n in os.listdir(folder) if re.fullmatch(r"(me|them)_\d{4}\.pcm", n)]
    return sorted(names, key=lambda n: (n[-8:-4], n))


def new_meeting(place, now=None):
    now = now or datetime.datetime.now()
    folder = os.path.join(place.audio, now.strftime("%Y-%m-%d_%H%M%S"))
    os.makedirs(folder)
    write_json(state_path(folder), dict(stage="recording", started=now.isoformat(timespec="seconds"), texts={}, fails={}))
    return folder


def close_meeting(folder):
    state = read_json(state_path(folder))
    if state and state["stage"] == "recording":
        state["stage"] = "recorded"
        write_json(state_path(folder), state)


def pending_meetings(place):
    """まだ終わっていない会議のフォルダ（古い順）。"""
    if not os.path.isdir(place.audio):
        return []
    return [os.path.join(place.audio, n) for n in sorted(os.listdir(place.audio)) if os.path.isdir(os.path.join(place.audio, n))]


def read_state(folder):
    """state.json。壊れていて読めない時は None。"""
    s = read_json(state_path(folder))
    good = isinstance(s, dict) and s.get("stage") in ("recording", "recorded", "saved") and "started" in s
    return s if good and isinstance(s.get("texts"), dict) and isinstance(s.get("fails"), dict) else None


def rebuild_state(folder):
    """印が無い・壊れている会議を、フォルダの名前と音のファイルから作り直す。音が無ければ片づける。作り直したら True。"""
    files = audio_files(folder)
    if not files:
        shutil.rmtree(folder, ignore_errors=True)
        return False
    try:
        started = datetime.datetime.strptime(os.path.basename(folder), "%Y-%m-%d_%H%M%S")
    except ValueError:
        started = datetime.datetime.fromtimestamp(min(os.path.getmtime(os.path.join(folder, n)) for n in files))
    write_json(state_path(folder), dict(stage="recorded", started=started.isoformat(timespec="seconds"), texts={}, fails={}))
    return True


def recover(place):
    """道具を開いた時に1回だけ（錠を取った後・会議を始める前）。今録っている会議がある間は呼ばない。

    録っている途中で終わっていた会議は録り終えた物とし、飛ばしていた音もまた試せるようにする。
    印が壊れていて、音から作り直した会議の数を返す。印を作り直すのはここだけ。"""
    rebuilt = 0
    for folder in pending_meetings(place):
        try:
            state = read_state(folder)
            if state is None:
                rebuilt += rebuild_state(folder)
                continue
            close_meeting(folder)
            if state["fails"]:
                state = read_state(folder)
                state["fails"] = {}
                write_json(state_path(folder), state)
        except Exception:                       # 1つ駄目でも、窓は開いて、ほかの会議は進める
            write_log(place, "会議の片づけができない %s\n%s" % (os.path.basename(folder), traceback.format_exc()))
    return rebuilt


def free_name(place, stem):
    n = 1
    while True:
        path = os.path.join(place.meetings, stem + ("" if n == 1 else "_%d" % n) + ".md")
        if not os.path.exists(path):
            return path
        n += 1


def speech_sec(samples):
    """人の声の長さ（秒）。音の大きさではなく声の見分けで数える（打鍵やファンの音を声と数えないため）。"""
    return sum(b - a for a, b in speech_regions(lift_quiet(samples))) if samples.any() else 0.0


def same_text(path, text):
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read() == text
    except (OSError, UnicodeDecodeError):
        return False


def save_meeting(place, state, key, stem, text, keep):
    """会議ファイルを1つ置き、読み直して確かめる。state[key] は決めた名前。

    名前は先に決めて残す（保存の直後に落ちても、2つ目を作らない）。その名前に既にファイルがあっても、
    中身が自分の文と同じ時だけ自分の物とみなす。違えば別の会議の物なので、別の名前を取り直す。
    """
    waits = [0.3, 1, 2, 4]
    while True:
        if not state.get(key) or (os.path.exists(state[key]) and not same_text(state[key], text)):
            state[key] = free_name(place, stem)
            keep()
        if os.path.exists(state[key]):
            return                                      # 前の回に、保存だけは済んでいた
        try:
            save_new(state[key], text)
        except FileExistsError:
            continue                                    # 同じ時に、ほかの会議がその名前を使った
        except PermissionError:                         # ほかのソフトが一瞬つかんでいる時
            if not waits:
                raise
            time.sleep(waits.pop(0))
            continue
        if not same_text(state[key], text):
            raise OSError("保存した会議ファイルが読み直せない: " + state[key])
        return


def finish_meeting(place, folder, engine, tell=lambda d: None, read=read_pcm, transcribe=transcribe_track, last=True):
    """会議1つを最後まで進める。何度呼んでも、続きから進む。戻り値: saved / partial / empty / skipped

    last=False は「駄目ならすぐもう1回呼ぶ」時。途中の版をまだ書かない。
    印が読めない時と、まだ録っている時は、何も変えずに skipped を返す。"""
    state = read_state(folder)
    if state is None:
        write_log(place, "会議の印が読めないので飛ばした: " + os.path.basename(folder))
        tell(dict(event="unread"))
        return "skipped"
    if state["stage"] == "recording":
        return "skipped"

    def keep():
        write_json(state_path(folder), state)

    started = datetime.datetime.fromisoformat(state["started"])
    stem = started.strftime("%Y-%m-%d_%H%M")
    if state["stage"] != "saved":
        files = audio_files(folder)
        if not files:
            shutil.rmtree(folder)
            return "empty"
        if state.get("now"):                    # 前の回は、この音の途中で急に終わった
            state["fails"][state["now"]] = state["fails"].get(state["now"], 0) + 1
            state["now"] = ""
            keep()
        words, pairs = read_terms(place)
        errors = []
        if any(n not in state["texts"] for n in files):
            engine()                            # 認識モデルが読めない時は、ここで止まる（途中の版は書かない・音は残る）
        for i, name in enumerate(files):
            if name in state["texts"]:
                continue
            tell(dict(event="progress", done=i, all=len(files)))
            if state["fails"].get(name, 0) >= 2:
                errors.append(name)             # 2回急に終わった音は、今回は飛ばす（次に道具を開いた時にまた試す）
                continue
            state["now"] = name
            keep()
            try:
                shift = int(name[-8:-4]) * CHUNK_SEC
                samples = read(os.path.join(folder, name))
                rows = [x for x in transcribe(samples, engine(), words, pairs) if x[2].strip()]
                if not rows:
                    voiced = speech_sec(samples)
                    state.setdefault("voiced", {})[name] = round(voiced, 2)
                    if voiced >= LOST_SEC:
                        raise ValueError("声が %.0f 秒あるのに、文が1つも出ない" % voiced)
                state["texts"][name] = [[s + shift, e + shift, t] for s, e, t in rows]
            except Exception as e:
                errors.append(name)
                write_log(place, "文字にできない %s: %s\n%s" % (name, error_text(e), traceback.format_exc()))
            state["now"] = ""
            keep()
        for who in ("me", "them"):              # 短い声が散らばっている時は、1本ぶんを足して見る
            mine = [n for n in files if n.startswith(who + "_") and n in state["texts"]]
            heard = {n: state.get("voiced", {}).get(n, 0) for n in mine}
            if mine and not any(state["texts"][n] for n in mine) and sum(heard.values()) >= LOST_SEC:
                write_log(place, "声が %.0f 秒あるのに、文が1つも出ない: %s の全部" % (sum(heard.values()), who))
                for n in mine:
                    if heard[n]:
                        errors.append(n)
                        del state["texts"][n]
                keep()
        errors.sort(key=files.index)
        length = max(int(n[-8:-4]) * CHUNK_SEC + os.path.getsize(os.path.join(folder, n)) / 2 / RATE for n in files)
        tracks = {who: [row for n in files if n.startswith(who + "_") for row in state["texts"].get(n, [])] for who in ("me", "them")}
        names = {"me": "自分の声", "them": "相手の音"}
        notes = [names[w] + "は録れていない" for w in names if not any(n.startswith(w + "_") for n in files)]
        os.makedirs(place.meetings, exist_ok=True)
        if errors and not last:
            return "partial"
        if errors:
            notes.append("途中の版: 文字にできていない所がある（%s）。道具の窓を開き直すとやり直し、できたら別のファイルに全部を書く" % " ".join(
                "%s %s〜" % (names[n.split("_")[0]], clock(int(n[-8:-4]) * CHUNK_SEC)) for n in errors))
            if not state.get("partial_done"):   # 途中の版は1回だけ書く
                save_meeting(place, state, "partial", stem + "_途中",
                             meeting_text(started, length, tracks["me"], tracks["them"], "／".join(notes)).replace(
                                 "（声が入っていなかった）", "（まだ1つも文字にできていない）"), keep)
                state["partial_done"] = True
                keep()
            tell(dict(event="partial", path=state["partial"]))
            return "partial"
        save_meeting(place, state, "file", stem, meeting_text(started, length, tracks["me"], tracks["them"], "／".join(notes)), keep)
        state["stage"] = "saved"
        keep()
    # ここから先は、全部の音が文字になり、保存したファイルを読み直せた後だけ
    for name in audio_files(folder):
        os.remove(os.path.join(folder, name))
    shutil.rmtree(folder)
    tell(dict(event="saved", path=state["file"]))
    return "saved"


# ---- 子のプロセス（録る係・話す係・文字にする係）。親とは1行ずつの JSON でやり取りする ----

SEND_LOCK = threading.Lock()


def send(data):
    """1行ずつ送る。話す係では途中の文字の係も送るので、2つの行が混ざらないよう順番に書く。"""
    with SEND_LOCK:
        print(json.dumps(data, ensure_ascii=False), flush=True)


def watch_input(on_line, on_end):
    """親からの合図を1行ずつ受け取る。親が口を閉じたら on_end。

    Windows では、読んだまま待っている間にほかの部品を読み込むと、そこで固まることがある。
    そのため、届いているかを先に見て、ある時だけ読む。部品も、これを始める前に読み込んでおく。
    """
    if WINDOWS:
        import ctypes
        import msvcrt
        pipe, size = ctypes.c_void_p(msvcrt.get_osfhandle(0)), ctypes.c_ulong()
        peek = ctypes.WinDLL("kernel32").PeekNamedPipe
        peek.argtypes = [ctypes.c_void_p] * 2 + [ctypes.c_ulong] + [ctypes.c_void_p] * 3

    def go():
        box = b""
        try:
            while True:
                if WINDOWS:
                    if not peek(pipe, None, 0, None, ctypes.byref(size), None):
                        break                           # 親が口を閉じた
                    if not size.value:
                        time.sleep(0.03)
                        continue
                data = os.read(0, 4096)
                if not data:
                    break
                *lines, box = (box + data).split(b"\n")
                for x in lines:
                    on_line(x.decode("utf-8", "replace").strip())
        except OSError:
            pass
        on_end()
    threading.Thread(target=go, daemon=True, name="input").start()


def record_main(kind, folder, t0):
    """会議の1本を録る。機器が替わったら番号 3 で終わり、親がすぐ作り直す（続きから書く）。"""
    import numpy
    import pyaudiowpatch
    gone = threading.Event()
    watch_input(lambda line: None, gone.set)
    writer = TrackWriter(folder, kind, t0, CHUNK_SEC, MAX_MEETING_SEC)
    state = {"shown": 0.0, "top": 0.0}

    def stop():
        now = time.monotonic()
        state["top"] = max(state["top"], writer.level)
        if now - state["shown"] > 0.2:
            send(dict(event="level", level=round(state["top"], 5)))
            state["shown"], state["top"] = now, 0.0
        return gone.is_set() or now - t0 > MAX_MEETING_SEC
    try:
        record(kind, writer, stop, send, pyaudiowpatch)
    except DeviceChanged as e:
        send(dict(event="again", why=str(e)))
        return 3
    except Exception as e:
        traceback.print_exc()
        send(dict(event="again", why=error_text(e)))
        return 3
    return 0


class MemoryTrack(TrackWriter):
    """「話す」の音。ファイルには書かず、文字にしたら捨てる。

    最初の音が届いた時を始まりにする（マイクが開くまでの間を、無音として頭に足さない）。
    会議の2本は始まりをそろえる必要があるので、こうせずに、遅れた分を無音で埋めて時刻を合わせる。
    """
    shut = None

    def __init__(self, t0):
        self.t0, self.level, self.blocks, self.written, self.parts, self.file = t0, 0.0, 0, 0, [], None
        self.limit = MAX_TALK_SEC + 60
        self.first = None

    def feed(self, samples, t_end):
        if not self.written:
            self.t0 = t_end - len(samples) / RATE
            if len(samples):
                self.first = t_end
        super().feed(samples, t_end)

    def tick(self, now):
        if self.written:
            super().tick(now)

    def close(self, now):
        if self.written:
            super().close(now)

    def _put(self, samples):
        self.parts.append(samples)
        self.written += len(samples)


class Live:
    """話している間の途中の文字。every 秒ごとに、それまでに録れた音の全部を、止めた後と同じやり方（dictate）で文字にして
    tell で送る。画面に出すだけで、どこにも残さない（文字にした区切りは、この係の中で覚えておくだけ）。

    声の区切りを文字にした結果は、区切りの音そのものを鍵に覚えて（Memo）、次の回と止めた後に使い回す。
    言い終えた声は音が変わらないので、2回目からは認識モデルに渡さない。言っている途中の声は、伸びるたびに読み直す。
    止めた後は、最後の回のあとに伸びた所（たいてい最後の一息）だけを文字にすれば済む。
    1回が every より長くかかる時は、間の回を飛ばす（積み上げない）。stop は待たない。動いている回は、
    次に認識モデルへ渡す前に気づいて捨てる（止めた後の文字起こしは、この係の終わりを待たずに始める）。
    """

    def __init__(self, engine, parts, every, tell, pairs=(), words=()):
        self.engine, self.parts, self.every, self.tell, self.pairs, self.words = engine, parts, every, tell, pairs, words
        self.cut = threading.Event()
        self.memo = (0, b"", {})    # 終えた回が見た音の長さ（点）・その音の印・文字にした区切り（1つの組で替えるので、ずれない）
        self.failed = False         # 途中の回で失敗した。止めた後は全部を最初から文字にする
        self.shown = ""
        self.rounds = 0             # 終えた回の数

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True, name="live")
        self.thread.start()
        return self

    def stop(self):
        self.cut.set()

    def loop(self):
        due = time.monotonic() + self.every
        try:
            while not self.cut.wait(max(0.0, due - time.monotonic())):
                began = time.monotonic()
                text = self.round()
                if text is None or self.cut.is_set():
                    return
                self.rounds += 1
                if text != self.shown:
                    self.shown = text
                    self.tell(dict(event="live", text=text))
                took = time.monotonic() - began
                due = time.monotonic() + max(self.every - took, took)       # 追いつかない時は、間の回を飛ばし、かかった分だけ休む
        except Exception:
            self.failed = True
            traceback.print_exc()               # 途中の文字が出なくなるだけ。止めた後は全部を最初から文字にする

    def round(self):
        """いま見せる文（ここで止めたら入る文と同じ）。止められていたら None。"""
        import numpy as np
        parts = list(self.parts)                # 録る係が足していく。この時の写しだけを見る
        x = np.concatenate(parts) if parts else np.zeros(0, np.int16)
        memo = Memo(self.memo[2])
        text = dictate(x, self.engine, self.words, self.pairs, memo, self.cut.is_set)
        if text is None:
            return None
        self.memo = (len(x), sound_mark(x), memo.kept)
        return text

    def reuse(self, samples):
        """止めた後に使う Memo。少しでも不安がある時（途中の回が失敗した・最後の回が見た音と頭が合わない）は None＝全部やり直す。"""
        n, mark, known = self.memo
        if self.failed or not n or len(samples) < n or sound_mark(samples[:n]) != mark:
            return None
        return Memo(known)


def talk_main(place, safe=False):
    """話す係。認識モデルを読み込んだまま待ち、start で録り、stop で文にして返す。録っている間は、途中の文字も送る。"""
    import numpy as np
    import pyaudiowpatch
    s = settings(place)
    orders = queue.Queue()
    engine = talk_engine(place, s, safe)
    engine.run(np.zeros(RATE, np.int16))            # 1回目は遅いので、先にならしておく
    watch_input(orders.put, lambda: orders.put("quit"))
    live_on = s["live"] and not engine.joins        # まとめて渡す部品（small・turbo）は、途中の回が終わるまで次の呼び出しを待たせるので出さない
    send(dict(event="ready", model=getattr(engine, "name", s["talk"] if s["talk"] != "haas" else "reazon"), want=s["talk"], live=live_on))
    while True:
        order = orders.get()
        if order == "quit":
            return 0
        if order != "start":
            continue
        began = time.monotonic()
        track = MemoryTrack(began)
        shown = [0.0, 0.0]                              # 前に送った時刻・それからの、いちばん大きい音

        def stop():
            now = time.monotonic()
            shown[1] = max(shown[1], track.level)
            if now - shown[0] > LEVEL_SEC:
                send(dict(event="level", level=round(shown[1], 5)))
                shown[:] = now, 0.0
            return not orders.empty() or now - began > MAX_TALK_SEC
        opened_at = None

        def opened(d):
            nonlocal opened_at
            if d.get("event") == "open":                # 「始め」からマイクが開くまでの秒（記録の1行に使う）
                opened_at = time.monotonic()
                d = dict(d, after=round(opened_at - began, 2))
            send(d)
        before = set(threading.enumerate())
        live = None
        try:
            if live_on:
                words, pairs = read_terms(place)
                live = Live(engine, track.parts, s["live_sec"], send, pairs, words).start()
            why = ""
            try:
                record("me", track, stop, opened, pyaudiowpatch)
            except DeviceChanged as e:              # 途中でマイクが替わった。そこまでの声は文字にする
                why = str(e)
            finally:
                if live:
                    live.stop()                     # 途中の回は待たない
            sound = None
            if opened_at is not None and track.first is not None:
                sound = round(max(0.0, track.first - opened_at), 2)
            send(dict(event="working", full=time.monotonic() - began > MAX_TALK_SEC, why=why, sound=sound))
            begin = time.monotonic()
            samples = np.concatenate(track.parts) if track.parts else np.zeros(0, np.int16)
            track.parts = []
            # 話している間に文字にした区切りを使い回し、残り（たいてい最後の一息）だけを文字にする。
            # マイクが替わった時・途中の回に不安がある時は、今までどおり全部を最初から文字にする
            try:
                memo = live.reuse(samples) if live and not why else None
            except Exception:                           # 照合できない時も、全部を最初から文字にする（文は失わない）
                traceback.print_exc()
                memo = None
            text = dictate(samples, engine, *read_terms(place), memo=memo)
            done = dict(event="text", text=re.sub(r"\s*\n\s*", " ", text), sec=round(len(samples) / RATE, 1),
                        took=round(time.monotonic() - begin, 1), why=why)
            if s["talk"] == "haas":
                done.update(want="haas", model=getattr(engine, "name", "reazon"))
            if live:                                    # 先に文字にしてあった音の割合（途中の文字を出さない時は送らない＝前と同じ合図）
                done["known"] = round(memo.hit / memo.all, 2) if memo and memo.all else 0.0
            send(done)
            del samples
        except Exception as e:
            traceback.print_exc()
            send(dict(event="error", why=error_text(e)))
        # 止めた時のマイクの片づけ（record の中で別のスレッドが行う）が、文を送った後も終わっていない時は、
        # この係を終える。片づけの途中で次の録音の部品を作ると、Windows では部品の中で落ちることがあるため。
        # 窓がすぐ新しい係を作る（文はもう送ってあるので、落ちる物は無い）。
        end = time.monotonic() + SHUT_WAIT_SEC
        left = [t for t in threading.enumerate() if t not in before and t is not getattr(live, "thread", None)
                and not isinstance(t, threading._DummyThread)]     # 部品の中のスレッドの写しは待てない
        for t in left:
            try:
                t.join(max(0.0, end - time.monotonic()))
            except Exception:
                pass
        if any(t.is_alive() for t in left):
            write_log(place, "話す係: マイクの片づけが %d 秒で終わらないので、係を作り直す（%s）" % (
                SHUT_WAIT_SEC, ", ".join(t.name for t in left if t.is_alive())))
            return 5
        if track.shut and not track.shut[1]:
            write_log(place, "話す係: マイクの片づけが最後まで済まなかったので、係を作り直す")
            return 5


def work_main(place):
    """文字にする係。終わっていない会議を古い順に全部進めて、終わる。"""
    if not WINDOWS:
        os.nice(10)
    s = settings(place)
    box, heard = [], [0]                                    # heard は、この会議で読んだ音の長さ（点の数）
    mark = os.path.join(place.base, "work", "haas_on")      # Haas を読み込む前に置き、最後まで行ったら消す

    def engine():
        if not box:
            fell = s["meet"] == "haas" and os.path.exists(mark)     # 残っている＝前の回は途中で急に終わった。この回は reazon で進める
            if s["meet"] == "haas" and not fell:
                try:
                    with open(mark, "w"):
                        pass
                except OSError as e:
                    write_log(place, "文字にする係: 印が置けない（%s）" % error_text(e))
            box.append(safe_engine(place, s, s["meet"], "文字にする係", fell))
        return box[0]

    def read(path):
        samples = read_pcm(path)
        heard[0] += len(samples)
        return samples
    for folder in pending_meetings(place):
        begin, heard[0] = time.monotonic(), 0
        try:
            if finish_meeting(place, folder, engine, send, read, last=False) == "partial":
                finish_meeting(place, folder, engine, send, read)       # 駄目だった所を、その場で1回だけやり直す
            if box and heard[0]:
                write_log(place, "文字にする係: 音 %d 秒（自分と相手の合計）を %.0f 秒で文字にした（部品 %s）" % (
                    heard[0] / RATE, time.monotonic() - begin, getattr(box[0], "name", "reazon" if s["meet"] == "haas" else s["meet"])))
        except Exception as e:
            write_log(place, traceback.format_exc())
            send(dict(event="error", why=error_text(e)))
    try:
        if os.path.exists(mark):
            os.remove(mark)
    except OSError as e:                            # 残っても、次の回が reazon になるだけ
        write_log(place, "文字にする係: 印が消せない（%s）" % error_text(e))
    send(dict(event="end"))
    return 0


def file_main(place, path):
    """音のファイル（16bit の wav）を1つ、文字にして出す。"""
    import wave
    s = settings(place)
    with wave.open(path) as w:
        if w.getsampwidth() != 2:
            raise ValueError("16bit の wav だけ読める")
        samples = Resampler(w.getframerate(), w.getnchannels()).feed(w.readframes(w.getnframes()))
    print(dictate(samples, talk_engine(place, s), *read_terms(place)), flush=True)
    return 0


# ---- Windows の窓・貼り付け ----

class Desk:
    """前面の窓を見る・コピーする・Ctrl+V を1回送る。Windows でない時は何もしない。"""

    def __init__(self):
        self.ok = WINDOWS
        self.band = 0                       # 帯の窓の番号（Band が入れる）。文字を入れる先にしない
        self.box = None                     # クリップボードの持ち主にする、見えない窓（初めてコピーする時に作る）
        if not self.ok:
            return
        import ctypes
        from ctypes import wintypes as wt
        self.c = ctypes
        u, k = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
        self.u, self.k = u, k
        hs = ctypes.c_void_p
        for f, res, args in ((u.GetForegroundWindow, hs, []), (u.SetForegroundWindow, wt.BOOL, [hs]), (u.ShowWindow, wt.BOOL, [hs, ctypes.c_int]), (u.GetAncestor, hs, [hs, wt.UINT]),
                             (u.GetWindowTextW, ctypes.c_int, [hs, wt.LPWSTR, ctypes.c_int]),
                             (u.GetClassNameW, ctypes.c_int, [hs, wt.LPWSTR, ctypes.c_int]),
                             (u.GetWindowThreadProcessId, wt.DWORD, [hs, ctypes.POINTER(wt.DWORD)]),
                             (u.GetWindowLongPtrW, ctypes.c_ssize_t, [hs, ctypes.c_int]),
                             (u.SetWindowLongPtrW, ctypes.c_ssize_t, [hs, ctypes.c_int, ctypes.c_ssize_t]),
                             (u.OpenClipboard, wt.BOOL, [hs]), (u.EmptyClipboard, wt.BOOL, []), (u.CloseClipboard, wt.BOOL, []),
                             (u.SetClipboardData, hs, [wt.UINT, hs]),
                             (k.GlobalAlloc, hs, [wt.UINT, ctypes.c_size_t]), (k.GlobalLock, hs, [hs]),
                             (k.GlobalUnlock, wt.BOOL, [hs]), (k.GlobalFree, hs, [hs]),
                             (u.CreateWindowExW, hs, [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD] + [ctypes.c_int] * 4 + [hs] * 3 + [ctypes.c_void_p])):
            f.restype, f.argtypes = res, args

        class Key(ctypes.Structure):
            _fields_ = [("vk", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ctypes.c_size_t)]

        class Mouse(ctypes.Structure):              # 大きさを Windows の決まりに合わせるためだけに要る
            _fields_ = [("x", wt.LONG), ("y", wt.LONG), ("data", wt.DWORD), ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ctypes.c_size_t)]

        class Both(ctypes.Union):
            _fields_ = [("key", Key), ("mouse", Mouse)]

        class Input(ctypes.Structure):
            _fields_ = [("kind", wt.DWORD), ("body", Both)]
        self.Key, self.Both, self.Input = Key, Both, Input
        u.SendInput.restype, u.SendInput.argtypes = wt.UINT, [wt.UINT, ctypes.POINTER(Input), ctypes.c_int]

    def front(self):
        return (self.u.GetForegroundWindow() or 0) if self.ok else 0

    def name(self, h):
        if not self.ok or not h:
            return ""
        box = self.c.create_unicode_buffer(300)
        self.u.GetWindowTextW(h, box, 300)
        return box.value

    def class_name(self, h):
        if not self.ok or not h:
            return None
        box = self.c.create_unicode_buffer(256)
        return box.value if self.u.GetClassNameW(h, box, 256) else None

    def kind(self, h, ours=0):
        if not h:
            return "なし"
        if h == ours:
            return "この道具"
        if h == self.band:
            return "帯"
        name = (self.class_name(h) or "").split("[", 1)[0]
        return re.sub(r"[^A-Za-z0-9_.:-]", "", name)[:40] or "不明"

    def mark(self, h):
        from ctypes import wintypes as wt
        name = self.class_name(h)
        if not name:
            return None
        pid = wt.DWORD()
        thread = self.u.GetWindowThreadProcessId(h, self.c.byref(pid))
        return (pid.value, thread, name) if thread and pid.value else None

    def can_take(self, h):
        if not h or h == self.band:
            return False
        name = self.class_name(h)
        # True＝入れられる／False＝戻せる外れ／None＝読めない
        return None if name is None else name not in SHELL_KINDS

    def bring(self, h, wait=None, check=None):
        """頼むのは1回。戻り値がゼロでも、前面が本当に替わったかで決める。"""
        self.asked = None
        if not self.ok or not h:
            return False
        self.asked = bool(self.u.SetForegroundWindow(h))
        end = time.monotonic() + (BRING_WAIT_SEC if wait is None else wait)
        while True:
            front = self.front()
            if check and not check(front):
                return False
            if front == h:
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(BRING_STEP_SEC, left))

    def unfold(self, h):
        """しまってある窓を出す。前のアプリからカーソルは奪わない。"""
        if self.ok:
            self.u.ShowWindow(h, 4)                                 # SW_SHOWNOACTIVATE
        return self.ok

    def never_active(self, widget_id):
        """窓を押しても、前のアプリからカーソルを奪わないようにする。窓の番号を返す。"""
        if not self.ok:
            return 0
        h = self.u.GetAncestor(widget_id, 2)
        style = self.u.GetWindowLongPtrW(h, -20)
        want = 0x08000000 | 0x00040000                              # 奪わない（NOACTIVATE）・下の並びに出す（APPWINDOW）
        if style & want != want:
            self.u.SetWindowLongPtrW(h, -20, style | want)
        return h

    def band_quiet(self, widget_id):
        """帯の窓を、押しても前に来ない・下の並びと Alt+Tab に出ない窓にする。窓の番号を返す。できない時は例外（帯は出さない）。"""
        if not self.ok:
            return 0
        c, u = self.c, self.u
        h = u.GetAncestor(widget_id, 2)
        if not h:
            raise OSError("帯の窓が見つからない")
        on, off = 0x08000000 | 0x00000080, 0x00040000               # NOACTIVATE・TOOLWINDOW を付け、APPWINDOW を外す
        style = u.GetWindowLongPtrW(h, -20)
        if style & on != on or style & off:
            u.SetWindowLongPtrW(h, -20, (style | on) & ~off)
            u.SetWindowPos.restype, u.SetWindowPos.argtypes = c.c_int, [c.c_void_p] * 2 + [c.c_int] * 4 + [c.c_uint]
            u.SetWindowPos(h, None, 0, 0, 0, 0, 0x0037)             # 替えた形を効かせる（動かさない・大きさも順番も替えない・前に出さない）
            style = u.GetWindowLongPtrW(h, -20)
            if style & on != on or style & off:
                raise OSError("帯の窓の形を替えられない")
        return h

    def work_area(self, h):
        """窓 h がある画面（h が 0 なら主の画面）の、タスクバーを除いた場所 (左, 上, 右, 下)。分からなければ None。"""
        if not self.ok:
            return None
        c, u = self.c, self.u

        class Info(c.Structure):                                    # MONITORINFO
            _fields_ = [("size", c.c_uint32), ("whole", c.c_int32 * 4), ("work", c.c_int32 * 4), ("flags", c.c_uint32)]
        u.MonitorFromWindow.restype, u.MonitorFromWindow.argtypes = c.c_void_p, [c.c_void_p, c.c_uint32]
        u.GetMonitorInfoW.restype, u.GetMonitorInfoW.argtypes = c.c_int, [c.c_void_p, c.c_void_p]
        info = Info(size=c.sizeof(Info))
        screen = u.MonitorFromWindow(h or None, 1)                  # MONITOR_DEFAULTTOPRIMARY
        if not screen or not u.GetMonitorInfoW(screen, c.byref(info)):
            return None
        return tuple(info.work)

    def owner(self):
        """クリップボードの持ち主にする窓。Windows の説明では、持ち主なし（None）で開いて空にすると、
        持ち主の無い状態になり、SetClipboardData が失敗しうる。そのため、この道具だけの見えない窓（標準の
        STATIC の窓・画面に出ない・前に出ない）を1つ作って渡す。Tk の窓は渡さない（Tk が自分のクリップボードの
        知らせとして扱うため）。作れない時は None（前と同じ形）。窓の本線でだけ呼ぶ。"""
        if self.box is None:
            try:
                self.box = self.u.CreateWindowExW(0, "STATIC", TITLE, 0, 0, 0, 0, 0, None, None, None, None) or 0
            except Exception:
                self.box = 0
        return self.box or None

    def copy(self, text):
        """文をクリップボードに置く。メモリの扱いは Windows の説明のとおり:
        GMEM_MOVEABLE で取る／書く間だけ GlobalLock〜GlobalUnlock／SetClipboardData が成功したら、そのメモリは
        システムの物（自分で解放しない）／失敗した時と、置く前に止めた時だけ自分で解放する／開けた時は必ず CloseClipboard。"""
        if not self.ok:
            return False
        data = text.encode("utf-16-le") + b"\0\0"
        owner = self.owner()
        for _ in range(20):                                         # ほかのアプリが使っている間は待つ（0.05秒ずつ、1秒まで）
            if self.u.OpenClipboard(owner):
                break
            time.sleep(0.05)
        else:
            return False
        mem = None
        try:
            if not self.u.EmptyClipboard():
                return False
            mem = self.k.GlobalAlloc(0x0002, len(data))             # GMEM_MOVEABLE
            if not mem:
                return False
            spot = self.k.GlobalLock(mem)
            if not spot:
                return False
            try:
                self.c.memmove(spot, data, len(data))
            finally:
                self.k.GlobalUnlock(mem)
            if self.u.SetClipboardData(13, mem):                    # CF_UNICODETEXT。ここから先、mem はシステムの物
                mem = None
                return True
            return False
        finally:
            if mem:
                self.k.GlobalFree(mem)                              # 渡せなかった時だけ、自分で解放する
            self.u.CloseClipboard()

    def ctrl_v(self):
        """Ctrl+V を1回だけ送る。Enter は送らない。"""
        if not self.ok:
            return False
        keys = [(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)]         # Ctrl を押す・V を押す・V を離す・Ctrl を離す
        box = (self.Input * 4)(*[self.Input(1, self.Both(key=self.Key(vk, 0, flag, 0, 0))) for vk, flag in keys])
        return self.u.SendInput(4, box, self.c.sizeof(self.Input)) == 4

    def awake(self, on):
        """会議を録っている・文字にしている間、PC が自動で眠らないようにする（設定は変えない）。"""
        if self.ok:
            self.k.SetThreadExecutionState(self.c.c_uint(0x80000001 if on else 0x80000000))


def window_kind(desk, h, ours):
    try:
        return desk.kind(h, ours)
    except Exception:
        return "不明"


def away(desk, h, ours):
    """復帰可能な外れは True、通常の窓は False、判別できない窓は None。"""
    if not h or h == ours or h == desk.band:
        return True
    if desk.can_take(h):
        return False
    return True if desk.class_name(h) in SHELL_KINDS else None


class FrontCheck:
    """始め・止め・文の各場面で、前面なしの取り直しと復帰待ちの時間を合わせる。"""

    def __init__(self, desk, ours):
        self.desk, self.ours = desk, ours
        self.retries, self.end = 5, None
        self.other = 0
        self.result = "-"
        self.why = ""

    def left(self):
        if self.end is None:
            self.end = time.monotonic() + BRING_WAIT_SEC
        return max(0.0, self.end - time.monotonic())

    def read(self, h):
        while not h and self.retries:
            left = self.left()
            if not left:
                break
            self.retries -= 1
            time.sleep(min(BRING_STEP_SEC, left))
            h = self.desk.front()
        return h

    def matches(self, target, mark):
        current = self.desk.mark(target)
        if not current or not mark:
            self.why = "取得不能"
        elif current != mark:
            self.why = "窓が替わった"
        elif not self.desk.can_take(target):
            self.why = "入れられない窓"
        return not self.why

    def watch(self, h, target):
        if h != target:
            state = away(self.desk, h, self.ours)
            if state is None:
                self.why = "取得不能"
            elif not state:
                self.other = h
                self.why = "別の窓が前"
        return not self.why

    def settle(self, h, target, mark):
        if not self.watch(h, target) or not self.matches(target, mark):
            return False
        if h == target:
            return True
        # 印の照合中にも別の窓へ移りうる。呼び出す直前にも確かめる。
        h = self.read(self.desk.front())
        if not self.watch(h, target) or not self.matches(target, mark):
            return False
        if h == target:
            return True
        ok = self.desk.bring(target, self.left(), lambda f: self.watch(f, target))
        if self.why:
            self.result = "!"
            return False
        if not ok:
            denied = self.desk.asked is False
            self.result = "×断" if denied else "×時"
            self.why = "戻せない（断られた）" if denied else "戻せない（時間切れ）"
            return False
        self.result = "○"
        return self.matches(target, mark)


def put_text(desk, text, target, ours, note=None):
    """まとめは従来の4引数。「話す」だけ、止めた時の印と、その後の競合を照合する。"""
    if note is None:
        if not desk.copy(text):
            return "failed"
        front = desk.front()
        seen = desk.can_take(front) if target and front != ours else False
        if target and seen is not None and not seen:
            desk.bring(target)
        if not target or desk.front() != target or not desk.can_take(target):
            return "copied"
        return "pasted" if desk.ctrl_v() else "copied"

    check = FrontCheck(desk, ours)
    mark = note.get("mark")
    try:
        h = desk.front()
        if target and not note.get("why") and check.watch(h, target):
            check.matches(target, mark)
    except Exception as e:
        note["error"] = type(e).__name__
        check.why = "取得不能"
    if not desk.copy(text):
        note["why"] = "コピーできない"
        return "failed"
    try:
        front = note["front"] = desk.front()
        if not front or (front != ours and front != desk.band and front != target):
            note["separated"] = True
        if note.get("why"):
            return "copied"
        if not target:
            check.why = "入れる先なし"
        elif not check.why:
            if check.settle(check.read(front), target, mark) and check.matches(target, mark):
                h = desk.front()
                if h == target:
                    if desk.ctrl_v():
                        return "pasted"
                    check.why = "Ctrl+V を送れない"
                elif check.watch(h, target):
                    check.why = "前面が外れた"
    except Exception as e:
        note["error"] = type(e).__name__
        check.why = check.why or "例外"
    finally:
        if check.why:
            note.setdefault("why", check.why)
    return "copied"


def summary_order(place, path):
    """「まとめを頼む」で入れる文。途中で送られないように、改行は入れない。"""
    return ("会議の記録をまとめてください。会議ファイルは %s です。用語メモは %s です。"
            "会議ファイルの先頭にある「まとめ方」のとおりに、「## まとめ」の所へ、決まったこと・自分の宿題・未決を書いてください。"
            "「## 文字起こし」の文は変えないでください。書き終えたら、決まったことと宿題をここにも短く出してください。"
            % (os.path.abspath(path), os.path.abspath(place.terms)))


# ---- 窓 ----

def band_spot(work, size, scale=1.0):
    """帯を置く場所 (左, 上, 幅, 高さ)。work＝画面の使える場所 (左, 上, 右, 下)。下の中央に、はみ出さないように置く。"""
    x0, y0, x1, y1 = work
    w, h = min(size[0], x1 - x0), min(size[1], y1 - y0)
    return x0 + (x1 - x0 - w) // 2, max(y0, y1 - h - round(24 * scale)), w, h


class Band:
    """「話す」の間だけ、画面の下の中央に出る帯。窓の本線からだけ呼ぶ。窓は1つを使い回す。

    呼ぶ側に例外を出さない。どこかで失敗したら、記録に1回だけ書いてしまい、その後は出さない（「話す」はそのまま使える）。
    道具を開いた時に、画面の外で1回だけ窓を作っておく（「話す」を押した時に待たせない・その時に前のアプリへ触らない）。
    """
    LOOKS = {"opening": ("準備中…", "#4a4d52", "#ffc94d"),           # 言葉・地の色・言葉の色
             "recording": ("● 入力中", "#0b6b3a", "#ffffff"),
             "working": ("文字にしています…", "#1f4e8c", "#ffffff"),
             "note": ("", "#4a4d52", "#ffffff")}
    BARS = 16

    def __init__(self, app):
        self.app, self.desk, self.on, self.state = app, app.desk, True, ""
        self.until = 0.0            # 結果の短い言葉を消す時刻
        self.nudged = False         # 出しているのは「まだ準備中です」（使えない間に押された時の言葉）
        self.top = None
        self.guard(self.make)

    def guard(self, run, *args):
        if not self.on:
            return
        try:
            run(*args)
        except Exception as e:
            self.on, self.desk.band = False, 0
            why = type(e).__name__ if run == self.write else error_text(e)      # 途中の文字を扱う所の言葉には、文が混ざりうるので書かない
            write_log(self.app.place, "窓: 帯で失敗（%s）。この後は帯を出さない（「話す」はそのまま使える）\n%s" % (
                why, "".join(traceback.format_tb(e.__traceback__))))
            for clean in ("withdraw", "destroy"):               # 出たまま残さない
                try:
                    getattr(self.top, clean)()
                except Exception:
                    pass

    def make(self):
        if not settings(self.app.place)["band"]:
            self.on = False
            return
        tk = self.app.tk
        t = self.top = tk.Toplevel(self.app.root)
        t.withdraw()
        t.overrideredirect(True)                                # 枠なし。Windows の Tk は、この形の窓を出す時に前のアプリから奪わない
        t.attributes("-topmost", True)
        t.protocol("WM_DELETE_WINDOW", lambda: None)
        self.scale = max(1.0, t.winfo_fpixels("1i") / 96) if WINDOWS else 1.0       # 画面の拡大率（文字は Tk が合わせる）
        px = lambda n: round(n * self.scale)
        name = "Yu Gothic UI" if WINDOWS else "Hiragino Sans"
        f = self.box = tk.Frame(t, padx=px(18), pady=px(10))
        f.pack(fill="both", expand=True)
        row = self.row = tk.Frame(f)
        row.pack(fill="x")
        self.head = tk.Label(row, text=" ", font=(name, 15, "bold"), anchor="w")
        self.head.pack(side="left")
        self.tall = px(26)
        self.wave = tk.Canvas(row, width=px(8) * self.BARS, height=self.tall, highlightthickness=0)
        self.wave.pack(side="right")
        self.bars = [self.wave.create_rectangle(0, 0, 0, 0, fill="#ffffff", width=0) for _ in range(self.BARS)]
        self.body = tk.Text(f, height=2, width=1, wrap="char", font=(name, 12), fg="#ffffff", relief="flat", borderwidth=0,
                            highlightthickness=0, takefocus=0, cursor="arrow", state="disabled")
        self.body.pack(fill="x", pady=(px(4), 0))
        self.body.bindtags((str(self.body),))                   # 押しても何も起きない
        t.geometry("+-30000+-30000")                            # 画面の外で1回だけ出して、窓の形を決めてから、しまう
        t.deiconify()
        t.update_idletasks()
        self.desk.band = self.desk.band_quiet(t.winfo_id())
        self.size = px(560), t.winfo_reqheight()
        t.withdraw()

    # 窓（App）から呼ぶ所
    def follow(self, state, note=""):
        """「話す」の状態に合わせる。note は終わった時の短い言葉。"""
        self.guard(self.turn, state, note)

    def text(self, text):
        self.guard(self.write, text)

    def nudge(self, words):
        """「話す」を始められない間に押された時。短い言葉を BAND_NOTE_SEC だけ出し、その後は今の状態の帯に戻す（無ければ消す）。"""
        self.guard(self.flash, words)

    def tick(self, level):
        """0.1秒ごと。声の大きさは最後の値だけを使う。"""
        self.guard(self.step, level)

    def close(self):
        """窓を閉じる時。帯は親の窓と一緒に片づくので、もう触らない。何度呼んでもよい。"""
        self.on, self.desk.band = False, 0

    # 中身
    def turn(self, state, note):
        nudged, self.nudged = self.nudged, False
        if state in ("opening", "recording", "working"):
            self.until = 0.0
            self.show(state)
        elif note:
            self.until = time.monotonic() + BAND_NOTE_SEC
            self.show("note", note)
        elif nudged or not self.until:                          # 結果の短い言葉を見せている間は、時間で消えるのを待つ
            self.until = 0.0                                    # 「まだ準備中です」は、使えるようになったらすぐ消す
            self.hide()

    def flash(self, words):
        if self.until and not self.nudged and self.state == "note":
            return                                              # 結果の言葉（できませんでした等）を出している間は、上書きしない
        self.until = time.monotonic() + BAND_NOTE_SEC
        self.show("note", words)
        self.nudged = True

    def show(self, state, words=""):
        head, back, fore = self.LOOKS[state]
        self.head.config(text=head or words, fg=fore)
        for w in (self.top, self.box, self.row, self.head, self.wave, self.body):
            w.config(bg=back)
        self.write("話してください（もう一度押すと終わり）" if state == "recording" else "")
        self.levels = [0.0] * self.BARS
        self.draw(state == "recording")
        self.place()
        if not self.state:
            self.top.deiconify()
            self.desk.band = self.desk.band_quiet(self.top.winfo_id())
        self.state = state

    def place(self):
        """文字を入れる先の窓がある画面に置く。画面の場所が分からない時は、主の画面の下を広めに空ける。"""
        app, desk = self.app, self.desk
        h = (app.target if app.talk_state == "working" else 0) or app.pick_target()
        if not desk.can_take(h):                                # F9 の印が動いた一瞬だけ、前の窓が外れて見えることがある
            h = app.last_take
        work = desk.work_area(h if desk.can_take(h) else 0)
        if not work:
            work = 0, 0, self.top.winfo_screenwidth(), self.top.winfo_screenheight() - round(56 * self.scale)
        x, y, w, h = band_spot(work, self.size, self.scale)
        self.top.geometry("%dx%d+%d+%d" % (w, h, x, y))         # 左や上の画面では +-1200 の形になる（-1200 だと右端からの意味）

    def hide(self):
        if self.state:
            self.state = ""
            self.top.withdraw()

    def write(self, text):
        self.body.config(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("end", text)
        self.body.config(state="disabled")
        self.body.see("end")                                    # 2行からあふれた分は、末尾を見せる

    def step(self, level):
        if self.until and time.monotonic() >= self.until:
            self.until, self.nudged = 0.0, False
            back = self.app.talk_state                          # 短い言葉の後は、今の状態の帯に戻す（使えない間に押した時の言葉の後など）
            if back in ("opening", "recording", "working"):
                self.show(back)
            else:
                self.hide()
        elif self.state == "recording":
            self.levels = self.levels[1:] + [meter(level)]
            self.draw(True)

    def draw(self, on):
        wide = round(8 * self.scale)
        mid = self.tall / 2
        for i, (bar, v) in enumerate(zip(self.bars, self.levels)):
            half = max(1, v * mid)
            x = i * wide if on else -99                         # 印を出さない時は、欄の外へ
            self.wave.coords(bar, x, mid - half, x + wide // 2, mid + half)


class App:
    def __init__(self, place, tk, desk=None):
        self.place, self.tk, self.desk = place, tk, desk or Desk()
        self.events = queue.Queue()
        self.talk = self.work = None
        self.talk_state, self.talk_begin, self.talk_falls = "loading", 0.0, 0
        self.no_haas = False        # 話す係が途中で終わった（落ちた・固まった）。窓を開き直すまで Haas を使わない
        self.talk_model = ""        # いま使っている認識の部品
        self.talk_since, self.talk_lost = 0.0, False   # 今の状態になった時刻・使っている途中で係が終わったか
        self.work_falls, self.work_again, self.work_note = 0, False, ""
        self.meeting = None
        self.target = self.last_other = self.last_take = 0
        self.take_at, self.take_mark = -1e9, None
        self.talk_from, self.target_mark = 0.0, None
        self.win, self.blocked = {}, ""
        self.pushed = -9.0
        self.closing, self.hold, self.keep_note = False, 0.0, ""
        self.talk_level = 0.0                           # 話す係が最後に送ってきた、声の大きさ
        self.speed = {}                                 # 1回の「話す」の、どこで何秒かかったか（記録の1行に使う）
        self.push_failed = False                        # F9 の合図を見る所の失敗を、続けて何度も記録に書かない
        self.build()
        self.band = Band(self)
        self.look_last_end()
        if recover(place):
            self.stay("途中で壊れた会議の印を、残っている録音から作り直しました。続きから文字にします")
        self.start_talk()
        self.start_work()
        self.tick()
        self.watch_push()

    # 見た目
    def build(self):
        tk = self.tk
        r = self.root = tk.Tk()
        r.title(TITLE)
        r.attributes("-topmost", True)
        r.resizable(False, False)
        r.protocol("WM_DELETE_WINDOW", self.close)
        r.protocol("WM_SAVE_YOURSELF", self.session_end)     # Windows の終了・再起動・サインアウト（閉じるは来ない）
        font = ("Yu Gothic UI" if WINDOWS else "Hiragino Sans", 10)
        big = (font[0], 13, "bold")
        f = tk.Frame(r, padx=8, pady=6)
        f.pack()
        row = tk.Frame(f)
        row.pack(fill="x")
        self.talk_btn = tk.Button(row, text="話す", font=big, width=12 if WINDOWS else 9, takefocus=0, command=self.press_talk, state="disabled")
        self.talk_btn.pack(side="left")
        self.meet_btn = tk.Button(row, text="会議", font=big, width=12 if WINDOWS else 9, takefocus=0, command=self.press_meeting)
        self.meet_btn.pack(side="left", padx=(6, 0))
        self.meters = tk.Frame(f)
        self.bars = {}
        for who, name in (("me", "自分"), ("them", "相手")):
            line = tk.Frame(self.meters)
            line.pack(fill="x")
            tk.Label(line, text=name, font=font).pack(side="left")
            c = tk.Canvas(line, width=200, height=10, bg="#dddddd", highlightthickness=0)
            c.pack(side="left", padx=6)
            self.bars[who] = (c, c.create_rectangle(0, 0, 0, 10, fill="#2e8b57", width=0))
        self.status = tk.Label(f, text="準備しています…", font=font, anchor="w", justify="left", wraplength=270)
        self.status.pack(fill="x", pady=(4, 0))
        # 話している間の途中の文字。行数を決めておき（窓の大きさが跳ねない）、あふれた分は末尾を見せる。録っている間だけ出す
        self.live = tk.Text(f, height=LIVE_LINES, width=1, wrap="char", font=(font[0], 9), fg="#333333", bg=f.cget("bg"),
                            relief="flat", borderwidth=0, highlightthickness=0, takefocus=0, cursor="arrow", state="disabled")
        self.live.bindtags((str(self.live), str(r), "all"))     # 押されても、文字を選んだり入力先を移したりしない
        self.live_on = False                                    # 話す係が「出す」と言ってきたら出す（ready の合図）
        self.where = tk.Label(f, text="", font=(font[0], 9), fg="#555555", anchor="w", justify="left", wraplength=270)
        self.where.pack(fill="x")
        self.last = tk.Label(f, text="", font=(font[0], 9), fg="#1a4f8b", anchor="w", justify="left", wraplength=270)
        self.last.pack(fill="x")
        self.note = tk.Label(f, text="", font=(font[0], 9), fg="#a04000", anchor="w", justify="left", wraplength=270)
        self.note.pack(fill="x")
        self.sum_btn = tk.Button(f, text="まとめを頼む", font=font, takefocus=0, command=self.press_summary)
        self.sum_path = ""
        r.update_idletasks()
        r.report_callback_exception = lambda *e: write_log(self.place, "窓: 呼び返しの例外\n" + "".join(traceback.format_exception(*e)))
        self.ours = self.desk.never_active(r.winfo_id())

    def session_end(self):
        """Windows を終える時。窓はこの後、閉じるを通らずに終わるので、印だけ消す（途中で終わったと出さない）。"""
        write_log(self.place, "窓: Windows の終了・サインアウトで終わる")
        try:
            os.remove(self.place.alive)
        except OSError:
            pass

    def look_last_end(self):
        """前の回の窓が、閉じるを押さずに終わっていたら（印が残っていたら）、記録に書き、窓に1回だけ知らせる。今回の印を置く。"""
        place, mark, last = self.place, "窓: 開いた 版 ", None
        if os.path.exists(place.alive):
            last = read_json(place.alive, {})
            last = last if isinstance(last, dict) else {}
            boot = booted_at()
            if boot and isinstance(last.get("boot"), (int, float)) and abs(boot - last["boot"]) > 120:
                write_log(place, "窓: 前の回（pid %s）は、PC の再起動の前に開いていた。知らせは出さない" % last.get("pid", "?"))
                last = None
        if last is not None:
            seen = crash_note(place, last.get("line", ""))
            write_log(place, "窓: 前の回（pid %s・%s に開いた）は、閉じるを押さずに終わった。落ちた知らせ: %s" % (
                last.get("pid", "?"), last.get("at", "?"), seen or "記録に無い（外から終わらされたか、知らせを書く前に終わった）"))
            self.stay("前回は途中で終わりました。記録の最後の20行を写真で送ってください: " + place.log)
        line = mark + "%s pid %d" % (version(), os.getpid())
        write_log(place, line)
        try:
            os.makedirs(os.path.dirname(place.alive), exist_ok=True)
            write_json(place.alive, dict(hwnd=self.ours, pid=os.getpid(), at=time.strftime("%Y-%m-%d %H:%M:%S"), line=line, boot=booted_at()))
        except OSError as e:
            write_log(place, "窓: 開いている印を置けない " + error_text(e))

    def stay(self, text):
        """次の会議を始めるまで残しておく知らせ。"""
        if text not in self.keep_note:
            self.keep_note = (self.keep_note + "\n" + text).strip()
        self.notice("")

    def notice(self, text):
        self.note.config(text="\n".join(x for x in (self.keep_note, text) if x))

    def say(self, text):
        self.status.config(text=text)

    def show_live(self, text=""):
        """途中の文字の欄。出す間は、録っていない時も空のまま出しておく（話し始め・止めた時にも窓の大きさを変えない）。"""
        if not self.live_on:
            self.live.pack_forget()
            return
        if not self.live.winfo_manager():
            self.live.pack(fill="x", pady=(2, 0), before=self.where)
        self.live.config(state="normal")
        self.live.delete("1.0", "end")
        self.live.insert("end", text)
        self.live.config(state="disabled")
        self.live.see("end")

    # 子のプロセス
    def spawn(self, tag, args, low=False):
        env = dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1")
        flags = (0x08000000 | (0x00004000 if low else 0)) if WINDOWS else 0     # 黒い窓を出さない・優先度を下げる
        with open(self.place.log, "ab") as log:
            p = subprocess.Popen([self.place.python, THIS] + args, cwd=self.place.base, env=env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=log, creationflags=flags, text=True, encoding="utf-8",
                                 errors="replace")      # 部品が読めない文字を出しても、読む係が止まらない

        def read():
            """子の合図を窓のキューへ入れるだけ（tkinter には触らない）。何があっても、最後に exit を入れる。"""
            try:
                for line in p.stdout:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict) and isinstance(d.get("event"), str):
                        self.events.put((tag, p, d))
            except Exception:
                write_log(self.place, "窓: %s の係の合図が読めない\n%s" % (tag, traceback.format_exc()))
            finally:
                try:
                    code = p.wait()
                except Exception:
                    code = -1
                self.events.put((tag, p, dict(event="exit", code=code)))
        threading.Thread(target=read, daemon=True, name="read-" + tag).start()
        return p

    def order(self, p, text):
        try:
            p.stdin.write(text + "\n")
            p.stdin.flush()
        except (OSError, ValueError):
            pass                                    # もう終わっている・口を閉じてある。exit の知らせで扱う

    def hang_up(self, p):
        try:
            p.stdin.close()
        except OSError:
            pass

    # 話す
    def start_talk(self, note=""):
        self.set_talk("loading", note)
        self.talk_btn.config(state="disabled", text="話す")
        try:
            self.talk = self.spawn("talk", ["--talk"] + ["--safe"] * self.no_haas)
        except Exception as e:                      # 部品が無い・作れない。窓は残し、理由を出す
            write_log(self.place, "窓: 話す係を作れない\n" + traceback.format_exc())
            self.set_talk("dead", note)
            self.say("「話す」の係を作れません: " + error_text(e))

    def set_talk(self, state, note=""):
        """話すの状態を替え、替えた時刻を覚える（固まった時に気づくため）。帯も合わせる（note は帯に少しだけ出す言葉）。"""
        self.talk_state, self.talk_since = state, time.monotonic()
        self.band.follow(state, note)

    def restart_talk(self, why):
        """話す係が決めた時間を過ぎても返事をしない。終わらせて作り直す（exit の知らせで作り直す）。"""
        write_log(self.place, "窓: 話す係が %s。係を終わらせて作り直す" % why)
        self.talk_since = time.monotonic()          # 終わるまでの間に、何度も終わらせない
        try:
            self.talk.kill()
        except Exception:
            pass

    def remember(self, h, now, active):
        """通常の窓を採り直す。印が読めなければ以前の窓にも戻らない。"""
        self.last_other = h
        self.last_take, self.take_at, self.take_mark = 0, -1e9, None
        mark = self.desk.mark(h)
        if mark:
            self.last_take, self.take_at, self.take_mark = h, now, mark
        if active:
            self.target, self.target_mark = self.last_take, mark

    def window_error(self, e):
        write_log(self.place, "窓: 入れる先の確認で失敗（%s）" % type(e).__name__)

    def choose(self, when, now):
        check = FrontCheck(self.desk, self.ours)
        self.win[when] = "不明"
        try:
            raw = self.desk.front()
            self.win[when] = window_kind(self.desk, raw, self.ours)
            h = check.read(raw)
            state = away(self.desk, h, self.ours)
            if state is False:
                self.remember(h, now, True)
                if not self.target:
                    check.why = "取得不能"
            elif state is None:
                check.why = "取得不能"
            else:
                if when == "始め":
                    if self.last_take and now - self.take_at > TAKE_BACK_SEC:
                        self.win["始め戻す"] = "古"
                    else:
                        self.target, self.target_mark = self.last_take, self.take_mark
                elif not self.talk_from and not self.target and self.take_at >= self.talk_from:
                    self.target, self.target_mark = self.last_take, self.take_mark
                if self.target:
                    check.matches(self.target, self.target_mark)
        except Exception as e:
            self.window_error(e)
            self.win[when + "戻す"] = "!"
            check.why = "取得不能"
        if check.why:
            self.target, self.target_mark = 0, None
            self.last_take, self.take_mark = 0, None
            self.blocked = check.why
        elif self.target:
            self.blocked = ""
        return check

    def note_start(self, now):
        self.talk_from = now
        self.target, self.target_mark = 0, None
        self.win, self.blocked = {}, ""
        return self.choose("始め", now)

    def settle(self, when, check):
        key = when + "戻す"
        try:
            raw = self.win[when]
            h = check.read(self.desk.front())
            before = window_kind(self.desk, h, self.ours)
            want = window_kind(self.desk, self.target, self.ours)
            self.win[when] = raw + ("/" + before if raw != before else "") + "→" + want
            if when == "始め" and h != self.target:
                state = away(self.desk, h, self.ours)
                if state is not True:
                    self.observe(h, time.monotonic())
                    return
            if not self.target:
                self.win.setdefault(key, "無")
                return
            check.settle(h, self.target, self.target_mark)
            self.win[key] = check.result
            if when == "止め" and check.why in ("別の窓が前", "取得不能", "窓が替わった", "入れられない窓"):
                self.blocked = check.why
            elif when == "始め" and check.other:
                self.observe(check.other, time.monotonic())
        except Exception as e:
            self.window_error(e)
            self.win[key] = "!"
            if when == "止め":
                self.blocked = self.blocked or "例外"

    def press_talk(self, start=None):
        if self.talk_state == "idle":
            if start is None:
                start = self.note_start(time.monotonic())
            self.order(self.talk, "start")              # 復帰を待たず、帯より先に頼む
            self.speed = {}
            self.set_talk("opening")
            self.settle("始め", start)
            self.talk_btn.config(text="…")
            self.say("マイクを開いています…")
            write_log(self.place, "話す: 始め")
        elif self.talk_state == "recording":
            self.stop_talk()
        else:                                           # 使えない間（読み込み中・マイクを開いている間・文字にしている間）。録り始めない
            self.band.nudge("「話す」が動きません" if self.talk_state == "dead" else "まだ準備中です")

    def watch_push(self):
        """F9 の合図だけを PUSH_LOOK_MS ごとに見る（押してから気づくまでを短くする）。見直しの全部（refresh）は速く回さない。"""
        try:
            self.look_push()
            self.push_failed = False
        except Exception:
            if not self.push_failed:                # 続けて失敗しても、記録には1回だけ
                write_log(self.place, "窓: F9 の合図を見る所で失敗\n" + traceback.format_exc())
            self.push_failed = True
        if not self.closing:
            self.root.after(PUSH_LOOK_MS, self.watch_push)

    def look_push(self):
        """F9 の合図があれば、消してから動く。消せない時は動かない（消せるまで何度も始まるのを防ぐ）。"""
        try:
            at = os.path.getmtime(self.place.push)
        except OSError:                             # ふだんは「合図が無い」
            return
        woke, lent = None, ""
        try:
            with open(self.place.push, encoding="ascii") as f:
                parts = f.read(40).split()
                woke = float(parts[0]) if parts else None
                lent = {"1": "○", "0": "×"}.get(parts[1] if len(parts) > 1 else "", "")
        except (OSError, ValueError):
            pass
        try:
            os.remove(self.place.push)
        except OSError:                             # 消せない時も、ほかの仕事は止めない
            return
        self.push_talk(time.time() - at, woke, lent)

    def push_talk(self, age=0.0, woke=None, lent=""):
        """F9 の印から来た合図。「話す」を押したのと同じにする。押しっぱなしで続けて来た分は1回と数える。"""
        now = time.monotonic()
        before, self.pushed = self.pushed, now
        if now - before < PUSH_GAP_SEC:
            return
        lag = time.time() - woke if woke else None  # 合図のための Python が動き始めてから、窓が気づくまで
        if self.talk_state == "recording":
            self.stop_talk()
            self.win["権利止め"] = lent
            self.speed["stop_lag"] = lag
        elif age < PUSH_OLD_SEC:
            idle = self.talk_state == "idle"
            start = self.note_start(now) if idle else None
            if self.root.state() == "iconic" and not self.desk.unfold(self.ours):
                self.root.deiconify()               # しまってあっても、録っているのが見えるようにする
            self.press_talk(start)
            if idle:
                self.speed["start_lag"] = lag
                self.win["権利始め"] = lent

    def stop_talk(self):
        check = self.choose("止め", time.monotonic())
        self.order(self.talk, "stop")
        self.speed["stop"] = time.monotonic()
        self.set_talk("working")
        self.settle("止め", check)
        self.talk_btn.config(state="disabled", text="…")
        self.say("文字にしています…")
        write_log(self.place, "話す: 止めた（%.1f秒）" % (time.monotonic() - self.talk_begin))

    def log_speed(self, paste=None, known=None, arrived=None):
        """1回の「話す」の、どこで何秒かかったかを記録に1行だけ書く（数だけ。聞き取った文・音の大きさ・窓の名前は書かない）。
        呼ぶ側（文が届いた所）を止めないよう、ここでは例外を外へ出さない。"""
        sp, self.speed = self.speed, {}
        try:
            now = time.monotonic() if arrived is None else arrived
            num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e7
            two = lambda v: "%.2f" % max(0.0, v) if num(v) else "-"
            took = sp.get("took")
            if not isinstance(took, (list, tuple)) or len(took) != 3:
                took = (None, None, None)
            write_log(self.place, "話す: 秒 合図→窓 始め %s 止め %s・始め→マイク %s・止め→文 %s・貼る %s・先に文字 %s"
                      "・内訳 印 %s 準備 %s 開く %s 最初の音 %s" % (
                two(sp.get("start_lag")), two(sp.get("stop_lag")), two(sp.get("mic")),
                two(now - sp["stop"] if num(sp.get("stop")) else None), two(paste),
                "%d%%" % round(100 * min(1.0, max(0.0, known))) if num(known) else "-",
                two(took[0]), two(took[1]), two(took[2]), two(sp.get("sound"))))
        except Exception:
            pass
        self.log_window()

    def log_window(self):
        w, self.win = self.win, {}
        self.target, self.target_mark = 0, None
        self.blocked = ""
        try:
            fields = ("始め", "始め戻す", "止め", "止め戻す", "文", "理由", "権利始め", "権利止め")
            write_log(self.place, "話す: 窓 始め %s %s・止め %s %s・文 %s %s・権利 %s/%s" %
                      tuple(w.get(k) or "-" for k in fields))
        except Exception:
            pass

    def pick_target(self):
        """いま文字を入れる先。この道具（帯も）が前に来てしまっている時は、直前に前だった窓。"""
        h = self.desk.front()
        return self.last_other if h == self.ours or self.is_band(h) else h

    def is_band(self, h):
        return bool(h) and h == self.desk.band

    def talk_event(self, d):
        kind = d["event"]
        if kind == "working" and self.talk_state in ("recording", "working"):
            self.speed["sound"] = d.get("sound")
        if kind == "ready":
            self.live_on = bool(d.get("live"))
            self.talk_idle("準備ができました。さっきの1回は入っていません。もう一度押してください" if self.talk_lost
                           else None if time.monotonic() < self.hold else "使えます" + self.model_note(d))    # 結果の言葉を残している間は替えない
            write_log(self.place, "話す: 使える（部品 %s）" % d.get("model"))
            self.talk_falls, self.talk_lost = 0, False
        elif kind == "open":
            self.talk_level = 0.0
            self.speed["mic"] = d.get("after")                             # 話す係が測った「始め」からマイクが開くまで
            self.speed["took"] = d.get("took")
            self.set_talk("recording")
            self.talk_begin = self.talk_since
            self.talk_btn.config(text="終わる")
            self.show_live("（話すと、ここに途中の文字が出ます）")
        elif kind == "live":
            if self.talk_state == "recording" and self.live_on:            # 止めた後に遅れて届いた分は出さない
                self.show_live(d["text"])
                self.band.text(d["text"])
        elif kind == "level":
            self.talk_level = d["level"]                                   # 最後の値だけを使う（描くのは tick で1回）
        elif kind == "working" and self.talk_state == "recording":      # 長すぎる・マイクが替わった時は、自動で止まる
            self.target, self.target_mark = 0, None
            self.blocked = "自動停止"
            self.speed["stop"] = time.monotonic()
            self.set_talk("working")
            self.talk_btn.config(state="disabled", text="…")
            self.say("途中で止まりました。そこまでを文字にしています…")
            write_log(self.place, "話す: 自動で止まった %s" % (d.get("why") or ("長すぎる" if d.get("full") else "")))
        elif kind == "text":
            arrived = time.monotonic()                  # 文が届いた時刻（「止め→文」に貼る時間を入れない）
            if not d["text"]:
                write_log(self.place, "話す: 声なし（%s秒の音）" % d.get("sec"))
                self.log_speed(None, d.get("known"), arrived)
                self.talk_idle("声が入っていませんでした", "声が入っていませんでした")
                return
            began = time.monotonic()
            note = dict(mark=self.target_mark)
            if self.blocked:
                note["why"] = self.blocked
            try:
                got = put_text(self.desk, d["text"], self.target, self.ours, note)
            except Exception as e:
                write_log(self.place, "窓: 文を入れる所で失敗（%s）\n%s" %
                          (type(e).__name__, "".join(traceback.format_tb(e.__traceback__))))
                got, note["why"] = "failed", "例外"
            self.win["理由"] = note.get("why")
            if note.get("separated") and got != "pasted":
                self.take_at = -1e9
            if note.get("error"):
                write_log(self.place, "窓: 入れる先の確認で失敗（%s）" % note["error"])
            if "front" in note:
                self.win["文"] = window_kind(self.desk, note["front"], self.ours)
            try:
                self.last.config(text="直前: " + short(d["text"], 90))
            except Exception as e:
                write_log(self.place, "窓: 直前の表示で失敗（%s）" % type(e).__name__)
            write_log(self.place, "話す: %s（%s秒の音・%s秒で文字にした）" % (got, d.get("sec"), d.get("took")))
            self.log_speed(time.monotonic() - began, d.get("known"), arrived)
            changed = d.get("model") and d["model"] != self.talk_model
            self.talk_idle({"pasted": "入れました（%.1f秒）。読んでから送ってください" % d["took"],
                            "copied": "コピーしました。入れたい所で Ctrl+V を押してください",
                            "failed": "コピーできませんでした。もう一度話してください"}[got] + (self.model_note(d) if changed else ""),
                           {"copied": "コピーしました（入れたい所で Ctrl+V）", "failed": "できませんでした"}.get(got, ""))
        elif kind == "error":
            write_log(self.place, "話す: できなかった " + d.get("why", ""))
            self.log_speed()
            self.talk_idle("できませんでした: " + d.get("why", ""), "できませんでした")
        elif kind == "exit" and not self.closing:
            was = self.talk_state
            note = "できませんでした" if was in ("opening", "recording", "working") else ""
            write_log(self.place, "話す係: 終わった 番号 %s（%s の時）" % (d.get("code"), was))
            if was in ("opening", "recording", "working"):
                self.log_speed()                        # 使っている途中で終わった回も、どこまで進んだかを1行に残す
            self.show_live()
            if d.get("code") != 5 and self.wants_haas():      # 5 はマイクの片づけのための作り直し
                self.no_haas = True
            self.talk_falls += 1
            self.talk_lost = self.talk_lost or was in ("opening", "recording", "working")
            if self.talk_falls >= 3:
                self.set_talk("dead", note)
                self.talk_btn.config(state="disabled", text="話す")
                self.say("「話す」が動きません。tools\\voice の voice_tool.log を見てください")
            else:
                self.start_talk(note)
                if self.talk_state != "dead" and (self.talk_lost or time.monotonic() >= self.hold):
                    self.say("「話す」の係が途中で終わりました。準備ができたら、もう一度押してください" if self.talk_lost
                             else "「話す」をやり直しています…")

    def wants_haas(self):
        """設定で Haas を選んでいるか。読めない時は、選んでいない事にして先へ進む（窓を止めない）。"""
        try:
            return settings(self.place)["talk"] == "haas"
        except Exception:
            return False

    def model_note(self, d):
        """使っている部品を覚え、Haas を選んでいるのに前の部品で動いている時に添える言葉を返す。"""
        self.talk_model = d.get("model") or ""
        return "（Haas が動かないので、前の部品です）" if d.get("want") == "haas" != self.talk_model else ""

    def talk_idle(self, text, note=""):
        """使える状態に戻す。text が None なら、今出ている言葉をそのまま残す。note は帯に少しだけ出す言葉。"""
        self.show_live()
        self.set_talk("idle", note)
        self.talk_btn.config(state="normal", text="話す")
        if text is not None:
            self.say(text)
            self.hold = time.monotonic() + 8        # 結果の言葉を、しばらく残す

    # 会議
    def press_meeting(self):
        if self.meeting is None:
            try:
                folder = new_meeting(self.place)
            except OSError as e:
                self.notice("会議を始められません: " + error_text(e))
                return
            self.keep_note = ""
            self.notice("")
            now = time.monotonic()
            self.meeting = dict(folder=folder, t0=now, heard=now, level={"me": 0.0, "them": 0.0}, trouble={}, again={}, kids={}, stopping=False)
            write_log(self.place, "会議: 始め " + os.path.basename(folder))
            for who in ("me", "them"):
                self.start_track(who)
            self.meet_btn.config(text="会議を終える")
            self.meters.pack(fill="x", pady=(6, 0), before=self.status)
            self.desk.awake(True)
        elif not self.meeting["stopping"]:
            self.stop_meeting()

    def start_track(self, who):
        m = self.meeting
        m["again"].pop(who, None)
        m["kids"][who] = self.spawn(who, ["--record", who, "--folder", m["folder"], "--t0", repr(m["t0"])])

    def stop_by_itself(self):
        self.stay("%sで自動で止めました" % ("%d時間" % (MAX_MEETING_SEC // 3600) if MAX_MEETING_SEC >= 3600 else "%d秒" % MAX_MEETING_SEC))
        self.stop_meeting()

    def stop_meeting(self):
        m = self.meeting
        m["stopping"], m["stop_at"] = True, time.monotonic()
        m["again"].clear()
        write_log(self.place, "会議: 止めた（%d秒）" % (m["stop_at"] - m["t0"]))
        self.meet_btn.config(state="disabled", text="…")
        for p in m["kids"].values():
            self.hang_up(p)
        self.check_stopped()

    def check_stopped(self):
        """2本とも録り終えたら、文字にする係を呼ぶ。"""
        m = self.meeting
        if not m or not m["stopping"]:
            return
        alive = [p for p in m["kids"].values() if p.poll() is None]
        if alive and time.monotonic() - m["stop_at"] < 15:
            return
        for p in alive:
            p.kill()
        close_meeting(m["folder"])
        self.meeting = None
        self.meters.pack_forget()
        self.meet_btn.config(state="normal", text="会議")
        self.notice("")
        self.start_work()

    def track_event(self, who, p, d):
        m = self.meeting
        if not m or m["kids"].get(who) is not p:
            return
        if d["event"] == "level":
            m["level"][who] = d["level"]
            if who == "them" and d["level"] > 0.0005:
                m["heard"] = time.monotonic()
        elif d["event"] == "open":
            m["trouble"].pop(who, None)
        elif d["event"] == "again":
            m["trouble"][who] = d["why"]
            write_log(self.place, "録音の作り直し %s: %s" % (who, d["why"]))
        elif d["event"] == "exit":
            write_log(self.place, "録る係 %s: 終わった 番号 %s" % (who, d.get("code")))
            m["level"][who] = 0.0
            if not m["stopping"]:
                gone = time.monotonic() - m["t0"]
                if gone > MAX_MEETING_SEC - 5:
                    self.stop_by_itself()
                else:
                    m["trouble"].setdefault(who, "録音の係が急に終わった")
                    m["again"][who] = time.monotonic() + 0.3 if d["code"] == 3 and who not in m.get("often", {}) else time.monotonic() + 2
                    m.setdefault("often", {})[who] = True

    # 文字にする
    def start_work(self):
        if self.work is not None:
            self.work_again = True
            return
        if any((read_state(f) or {}).get("stage") != "recording" for f in pending_meetings(self.place)):
            self.work_note = "会議を文字にしています…"
            self.desk.awake(True)
            self.work = self.spawn("work", ["--work"], low=True)

    def work_event(self, d):
        kind = d["event"]
        if kind == "progress":
            self.work_note = "会議を文字にしています %d/%d" % (d["done"] + 1, d["all"])
        elif kind == "saved":
            self.work_falls = 0
            self.sum_path = d["path"]
            self.notice("")
            self.say("会議の記録ができました: " + os.path.basename(d["path"]))
            self.sum_btn.pack(fill="x", pady=(6, 0))
        elif kind == "partial":
            self.stay("会議の一部を文字にできませんでした（録音は残してあります）。窓を開き直すとやり直します: " + os.path.basename(d["path"]))
        elif kind == "error":
            self.stay("会議を文字にできませんでした（録音は残してあります）。窓を開き直すとやり直します: " + d["why"])
        elif kind == "unread":
            self.stay("会議の印が1つ読めないので、飛ばしました（録音は残してあります）。窓を開き直すとやり直します")
        elif kind == "exit":
            write_log(self.place, "文字にする係: 終わった 番号 %s" % d.get("code"))
            self.work, self.work_note = None, ""
            if not self.meeting:
                self.desk.awake(False)
            if d["code"] != 0:
                self.work_falls += 1                # 急に終わった。続きからやり直す
            if self.closing:
                return
            if self.work_falls >= 6:
                self.stay("会議を文字にする係が何度も止まりました（録音は残してあります）。窓を開き直すとやり直します")
                return
            if d["code"] != 0 or self.work_again:
                self.work_again = False
                self.start_work()

    def press_summary(self):
        target = self.pick_target()
        got = put_text(self.desk, summary_order(self.place, self.sum_path), target, self.ours)
        self.say({"pasted": "頼む文を入れました。読んでから送ってください", "copied": "頼む文をコピーしました。チャット欄で Ctrl+V を押してください",
                  "failed": "コピーできませんでした。もう一度押してください"}[got])

    # くり返し
    def tick(self):
        while True:                                 # 合図1つずつ。1つで失敗しても、残りの合図は扱う
            try:
                tag, p, d = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                if tag == "talk" and p is self.talk:
                    self.talk_event(d)
                elif tag == "work" and p is self.work:
                    self.work_event(d)
                elif tag in ("me", "them"):
                    self.track_event(tag, p, d)
            except Exception:
                write_log(self.place, "窓: %s の合図 %s で失敗\n%s" % (tag, d.get("event"), traceback.format_exc()))
        try:
            self.refresh()
        except Exception:
            write_log(self.place, "窓: 見直しで失敗\n" + traceback.format_exc())
        self.band.tick(self.talk_level)
        if not self.closing:
            self.root.after(100, self.tick)

    def observe(self, h, now):
        """録音中の選び直しは採用する。止めた後の競合は、その回が終わるまで消さない。"""
        active = self.talk_state in ("opening", "recording")
        working = self.talk_state == "working"
        if h and (h == self.ours or self.is_band(h)):
            if self.last_take and self.last_other == self.last_take and now - self.take_at <= TAKE_BACK_SEC:
                self.take_at = now
            return
        if not h:
            return
        self.last_other = h
        state = away(self.desk, h, self.ours)
        if state is True:
            return
        if working and self.target and not self.blocked:
            if state is None:
                self.blocked = "取得不能"
            elif h != self.target:
                self.blocked = "別の窓が前"
        if state is None:
            self.last_take, self.take_mark = 0, None
            if active:
                self.target, self.target_mark = 0, None
        else:
            self.remember(h, now, active)
            if working and h == self.target and not self.blocked:
                if not self.take_mark:
                    self.blocked = "取得不能"
                elif self.take_mark != self.target_mark:
                    self.blocked = "窓が替わった"
        if active:
            self.blocked = "" if self.target else "取得不能"

    def refresh(self):
        now = time.monotonic()
        wait = {"loading": LOAD_WAIT_SEC, "opening": OPEN_WAIT_SEC,     # 遅い認識モデル（small・turbo）の長い声でも待つ
                "working": max(WORK_WAIT_SEC, 3 * (self.talk_since - self.talk_begin))}.get(self.talk_state)
        if wait and now - self.talk_since > wait:   # 話す係が返事をしない（固まった）。作り直して、次の1回を使えるようにする
            self.restart_talk("%s のまま %d 秒たった" % (self.talk_state, now - self.talk_since))
        if os.path.exists(self.place.show):         # 印をもう一度押した時。小さくしまってあっても、前に出す
            try:
                os.remove(self.place.show)
            except OSError:
                pass                                # 消せなくても前に出す（次の回にまた消す）
            self.root.deiconify()
            self.root.lift()
        self.look_push()
        self.ours = self.desk.never_active(self.root.winfo_id())    # 窓が作り直されても効くように、毎回確かめる
        try:
            self.observe(self.desk.front(), now)
        except Exception as e:
            self.window_error(e)
            self.last_take, self.take_mark = 0, None
            if self.talk_state in ("opening", "recording", "working"):
                self.target, self.target_mark, self.blocked = 0, None, "取得不能"
        target = self.target if self.talk_state == "working" else self.pick_target()
        name = self.desk.name(target) if self.desk.can_take(target) else ""
        self.where.config(text="入れる先: " + (short(name, 40) or "（なし。コピーだけします）"))
        if self.talk_state == "recording":
            self.say("話してください %s（もう一度押すと終わり）" % clock(now - self.talk_begin))
        m = self.meeting
        if m:
            for who, (canvas, bar) in self.bars.items():
                canvas.coords(bar, 0, 0, 200 * meter(m["level"][who]), 10)
            for who, at in list(m["again"].items()):
                if now >= at:
                    self.start_track(who)
            if m["stopping"]:
                self.check_stopped()
                return
            self.meet_btn.config(text="終える " + clock(now - m["t0"]))
            notes = ["%sの音をつなぎ直しています（%s）" % ("自分" if w == "me" else "相手", short(y, 60)) for w, y in m["trouble"].items()]
            if not notes and now - m["heard"] > QUIET_SEC:
                notes = ["相手の音が%d秒来ていません。会議の音が、Windows の既定のスピーカーから出ているか見てください" % (now - m["heard"])]
            self.notice("\n".join(notes))
            if now - m["t0"] > MAX_MEETING_SEC:
                self.stop_by_itself()
        elif self.work_note and self.talk_state in ("idle", "loading") and now > self.hold:
            self.say(self.work_note)

    def close(self):
        if self.closing:                            # 2回目は何もしない
            return
        if self.meeting:
            self.say("会議を録っています。先に「終える」を押してください")
            return
        write_log(self.place, "窓: 閉じる")
        self.closing = True
        self.band.close()
        for p in (self.talk, self.work):
            try:
                if p and p.poll() is None:
                    p.kill()                        # 文字にしている途中でも、次に開いた時に続きから進む
            except OSError:
                pass                                # ちょうど終わった時
        self.desk.awake(False)
        try:
            os.remove(self.place.alive)             # 閉じて終わった印（次に開いた時に「途中で終わった」と出さない）
        except OSError:
            pass
        self.root.destroy()


def short(text, n):
    return text if len(text) <= n else text[: n - 1] + "…"


def meter(level):
    """音の大きさ（0〜1）を、目盛りの長さ（0〜1）にする。-60dB で 0。"""
    import math
    return 0.0 if level <= 0.001 else min(1.0, 1 + 20 * math.log10(level) / 60)


def only_one(place):
    """同じ道具を2つ開かないための印。開けたままのファイルを返す。2つ目なら None。"""
    os.makedirs(os.path.dirname(place.lock), exist_ok=True)
    f = open(place.lock, "a+")
    try:
        if WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def window_main(place):
    lock = None
    try:
        import tkinter as tk
        lock = only_one(place)
        if lock is None:                                # もう開いている。前に出てもらって終わる
            open(place.show, "w").close()
            return 0
        for old in (place.show, place.push):            # 前に閉じる直前の合図が残っていても、使わない
            try:
                os.remove(old)
            except OSError:                             # 無い時と、消せない時。消せなくても窓は開く（古い合図では話し始めない）
                pass
        if WINDOWS:
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        if os.environ.get("VOICEON_NO_WINDOW") == "1":   # テストの時だけ効く。窓を作らない（画面に出さない・前に出ない）
            write_log(place, "VOICEON_NO_WINDOW=1 なので、窓を開かずに終わります")
            return 4
        app = App(place, tk)
        app.root.mainloop()
        if not getattr(app, "closing", True):
            write_log(place, "窓: 閉じるを押さずに、窓の繰り返しが終わった")
        return 0
    except Exception as e:
        write_log(place, traceback.format_exc())
        if lock:                                        # 知らせを出したままでも、印からもう一度開けるように先に放す
            lock.close()
            lock = None
        try:
            if (read_json(place.alive) or {}).get("pid") == os.getpid():
                os.remove(place.alive)                  # 今回置いた印だけ。知らせの窓で伝えるので、次に開いた時には重ねて出さない
        except (OSError, AttributeError):
            pass
        alert("窓を開けませんでした。\n%s\n\n記録: %s" % (error_text(e), place.log))
        return 1
    except BaseException as e:                          # 終わりの合図（SystemExit など）で抜けた。記録に残し、そのまま終わる
        write_log(place, "窓: %s で抜けた\n%s" % (type(e).__name__, traceback.format_exc()))
        raise
    finally:
        if lock:
            lock.close()


def lend_front(place):
    """合図を置く前に、開いている窓の持ち主にだけ前面変更の許可を渡す。"""
    try:
        if not WINDOWS:
            return ""
        d = read_json(place.alive, {})
        pid, h = d["pid"], d["hwnd"]
        if type(pid) is not int or not 0 < pid < 0xffffffff or type(h) is not int or h <= 0:
            return ""
        import ctypes
        from ctypes import wintypes as wt
        if h >= 1 << (8 * ctypes.sizeof(ctypes.c_void_p)):
            return ""
        u = ctypes.WinDLL("user32")
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
        u.AllowSetForegroundWindow.restype = wt.BOOL
        u.AllowSetForegroundWindow.argtypes = [wt.DWORD]
        own = wt.DWORD(0)
        if not u.GetWindowThreadProcessId(h, ctypes.byref(own)) or own.value != pid:
            return ""
        return "1" if u.AllowSetForegroundWindow(pid) else "0"
    except Exception:
        return ""



def push_main(place):
    """F9 の印から動く。開いている窓に「話す」の合図を置いて、すぐ終わる。窓が無ければ開く（その回は話し始めない）。

    合図には、このプロセスが動き始めた時刻を書く（窓が気づくまでの秒を記録に残すため。読めなくても合図としては効く）。
    合図を置くのに要らない仕事（落ちた時の記録の仕込み）は、窓になる時だけ行う。
    """
    lock = only_one(place)
    if lock is None:
        lent = lend_front(place)
        try:
            with open(place.push, "w", encoding="ascii") as f:
                f.write("%.3f" % WOKE + (" " + lent if lent else ""))
        except OSError as e:                            # 窓がちょうど合図を消している最中など。次に押せば届く
            write_log(place, "F9: 合図を置けない " + error_text(e))
            return 1
        return 0
    lock.close()
    watch_crash(place, "窓")                       # 窓が無かった。このプロセスが窓になる
    return window_main(place)


def alert(text):
    """起動の印から開くと黒い窓が無いので、失敗は小さな知らせの窓で出す。"""
    if WINDOWS:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x00040010)     # 前に出す・×の印
    else:
        print(text, file=sys.stderr)


# ---- 最初の1回: 置き場に入れて、起動の印を作る ----

def desktop_folder():
    import ctypes
    import uuid
    shell = ctypes.OleDLL("shell32")
    guid = (ctypes.c_ubyte * 16)(*uuid.UUID("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}").bytes_le)
    out = ctypes.c_wchar_p()
    shell.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    return out.value


def make_shortcut(path, target, args, folder, note, key=0):
    """Windows の標準の仕組み（IShellLink）で起動の印を作る。key は印に付けるショートカットキー（F9 = 0x78）。"""
    import ctypes
    import uuid
    ole = ctypes.OleDLL("ole32")
    vp, ws = ctypes.c_void_p, ctypes.c_wchar_p

    def guid(s):
        return (ctypes.c_ubyte * 16)(*uuid.UUID(s).bytes_le)

    def call(obj, no, types, *values):
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(vp))).contents
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, vp, *types)(table[no])(obj, *values)
    try:
        ole.CoInitializeEx(None, 2)
    except OSError:
        pass
    link, file = vp(), vp()
    ole.CoCreateInstance(ctypes.byref(guid("{00021401-0000-0000-C000-000000000046}")), None, 1,
                         ctypes.byref(guid("{000214F9-0000-0000-C000-000000000046}")), ctypes.byref(link))
    call(link, 20, [ws], target)                                    # SetPath
    call(link, 11, [ws], args)                                      # SetArguments
    call(link, 9, [ws], folder)                                     # SetWorkingDirectory
    call(link, 7, [ws], note)                                       # SetDescription
    if key:
        call(link, 13, [ctypes.c_ushort], key)                      # SetHotkey
        call(link, 15, [ctypes.c_int], 7)                           # SetShowCmd（前に出さない）
    iid = guid("{0000010b-0000-0000-C000-000000000046}")            # IPersistFile
    call(link, 0, [vp, ctypes.POINTER(vp)], ctypes.byref(iid), ctypes.byref(file))
    call(file, 6, [ws, ctypes.c_int], path, 1)                      # Save
    call(file, 2, [])
    call(link, 2, [])
    ctypes.windll.shell32.SHChangeNotify(0x2, 0x5, ws(path), None)  # 新しい印を、Windows にすぐ気づかせる


def put_self(place):
    """自分を tools\\voice に置く。自分の古い版だけ入れ替え、違うファイルなら触らない。"""
    to = os.path.join(place.base, "voice_tool.py")
    with open(THIS, "rb") as f:
        mine = f.read()
    if os.path.exists(to):
        with open(to, "rb") as f:
            old = f.read()
        if old == mine:
            return to
        if b'"""voice_tool.py - ' not in old[:200]:
            raise FileExistsError("同じ名前の、別のファイルがある: " + to)
    with open(to + ".tmp", "wb") as f:
        f.write(mine)
    os.replace(to + ".tmp", to)
    return to


def version():
    """版。末尾の照合の値の、先頭6文字。"""
    with open(THIS, "rb") as f:
        return f.read().rstrip().rpartition(b"# sha256: ")[2][:6].decode()


def open_window(runner, tool, base, wait=3.0):
    """窓を開き、少し待って、生きているかを見てから結果の1行を返す。"""
    p = subprocess.Popen([runner, tool], cwd=base, creationflags=(0x00000008 | 0x00000200) if WINDOWS else 0,   # ターミナルを閉じても残る
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = p.wait(wait)
    except subprocess.TimeoutExpired:
        return "○ 窓を開きました"
    if code == 0:
        return "○ 前から開いている窓を前に出しました。この版に替えるには、その窓を1回閉じて、印から開き直してください"
    return "× 窓が開けませんでした（番号 %d）。この記録の最後を写真で送ってください: %s" % (code, os.path.join(base, "voice_tool.log"))


def setup_main(root):
    print("voice_tool.py 版 " + version())
    place = Place(os.path.join(root, "tools", "voice"))
    s = settings(place)
    missing = [] if os.path.exists(place.python) else ["部品"]
    need = ["reazon" if n == "haas" else n for n in (s["talk"], s["meet"])]        # Haas が欠けていても、前の部品で動く
    missing += ["認識モデル " + n for n in dict.fromkeys(need) if not has_model(place, n)]
    if missing:
        print("まだ使えません。足りない物: " + "・".join(missing))
        print("先に voice_check.py を、この作業フォルダの直下で動かしてください: " + root)
        return 1
    tool = put_self(place)
    print("○ 置いた所: " + tool)
    if not os.path.exists(place.terms):
        with open(place.terms, "w", encoding="utf-8") as f:
            f.write(TERMS_TEMPLATE)
        print("○ 用語メモのひな形を置きました: " + place.terms)
    os.makedirs(place.meetings, exist_ok=True)
    ignore = os.path.join(place.base, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w", encoding="ascii") as f:
            f.write(".gitignore\n.venv/\nmodels/\nwork/\n*.log\ncheck.json\n")
    print("○ 使う認識モデル: 話す=%s 会議=%s（入っている物: %s。替える時は settings.json）" % (
        s["talk"], s["meet"], "・".join(n for n in MODEL_FILES if has_model(place, n))))
    if not WINDOWS:
        print("− 起動の印は Windows だけ。窓を開くには: %s %s" % (place.python, tool))
        return 0
    silent = os.path.join(os.path.dirname(place.python), "pythonw.exe")
    runner = silent if os.path.exists(silent) else place.python
    for name, more, key, note in ((TITLE, "", 0, TITLE), (TALK_LINK, " --push", TALK_KEY, "F9 で話し始め、もう一度 F9 で終わる")):
        try:
            link = os.path.join(desktop_folder(), name + ".lnk")
            if os.path.exists(link):
                print("○ 前からある印を使います: " + link)
            else:
                make_shortcut(link, runner, '"%s"%s' % (tool, more), place.base, note, key)
                print("○ デスクトップに印を作りました: " + link + ("（F9 でも動く）" if key else ""))
        except Exception as e:
            print("× デスクトップの印は作れませんでした（%s）" % error_text(e))
            print('  ターミナルで動かす時は  & "%s" "%s"%s' % (runner, tool, more))
    print(open_window(runner, tool, place.base))
    return 0


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    here = os.path.dirname(THIS)
    os.environ["HF_HUB_OFFLINE"] = "1"
    place = Place(here)
    if sys.argv[1:] == ["--push"]:                  # F9 の印。合図を置くまでに、要らない読み込み（argparse）をしない
        return push_main(place)
    import argparse
    ap = argparse.ArgumentParser(description="声を文字にする小さな窓")
    ap.add_argument("--file", metavar="音.wav", help="音のファイルを1つ文字にして出す")
    ap.add_argument("--talk", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--safe", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--push", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--work", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--record", choices=("me", "them"), help=argparse.SUPPRESS)
    ap.add_argument("--folder", help=argparse.SUPPRESS)
    ap.add_argument("--t0", type=float, help=argparse.SUPPRESS)
    a = ap.parse_args()

    def kid(role, run):
        """子の係: 落ちた時の記録を仕込み、始まりと終わり（番号）を1行ずつ書く。"""
        watch_crash(place, role)
        write_log(place, "%s: 始まり pid %d" % (role, os.getpid()))
        got = run()
        write_log(place, "%s: 終わり 番号 %s" % (role, got))
        return got
    if a.file:
        return file_main(place, os.path.abspath(a.file))
    if a.push:                                      # 「--push」に、ほかの指定が付いた時（ふだんは上で済む）
        return push_main(place)
    if a.talk:
        return kid("話す係", lambda: talk_main(place, a.safe))
    if a.work:
        return kid("文字にする係", lambda: work_main(place))
    if a.record:
        return kid("録る係 " + a.record, lambda: record_main(a.record, a.folder, a.t0))
    if os.path.basename(here).lower() == "voice" and os.path.basename(os.path.dirname(here)).lower() == "tools":
        watch_crash(place, "窓")
        return window_main(place)
    return setup_main(os.path.dirname(here) if os.path.basename(here).lower() == "_inbox" else os.getcwd())


if __name__ == "__main__":
    code = main()
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.flush()
    os._exit(code or 0)         # 音の部品が閉じる所で固まっても、ここで終わる
# sha256: 023fcfc624bbb6f3e1a2a634ce8afdf9482c12b02a812d0e31f3097cfb56a239
