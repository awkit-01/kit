#!/usr/bin/env python3
"""mouse_tool.py - マウスのボタンにキーを割り当てる小さな窓「Mouse mini」（Windows・Python 3.11 用・標準ライブラリだけ）

最初の1回（作業フォルダの直下で）:  python _inbox\\mouse_tool.py
  → tools\\mouse に自分を置き、デスクトップに起動の印「Mouse mini」を作って、窓を開く。次からは印を押すだけ。

何が届くか見る: 窓のボタンを押してから、マウスのボタンを押す。Windows に何として届いたかが窓に出る（割り当ては止まる）。
割り当て: tools\\mouse\\mouse_map.txt に「戻る = F8」のように書き、窓の「読み直す」を押す。
  「戻る+上 = Ctrl+C」と書くと、戻るを押したままボールを上に動かした時に送る（向きは上・下・左・右）。
  「ホイール右+上 = Ctrl+C」のように、ホイールを左右に倒しながらボールを動かす書き方もできる。
  向きの割り当てがあるボタンを押している間（ホイールは倒している間）は、カーソルを止める（3秒たてば、押したままでも動き出す）。
  止めたくなければ「カーソル = 動かす」と書く。
止める: 窓の「切」を押すか、窓を閉じる。閉じれば全部止まり、マウスは元の動きに戻る。

この道具が見るのは、マウスのボタン（戻る・進む・中ボタン・ホイールの左右）と、それを押している間（倒している間）の動きだけ。
カーソルを動かしたり閉じ込めたりはしない（止めるのは、届いた動きを通さないことだけ）。キー操作は見ない。
押された内容も動いた位置も、どこにも残さない（失敗の言葉だけを tools\\mouse\\mouse_tool.log に書く）。通信しない。
"""
import argparse
import ctypes
import hashlib
import os
import queue
import sys
import threading
import time
import traceback


# ==== 照合 ここから（VoiceOn mini と同じ中身） ====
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
    if os.name == "nt" and sys.stdout is None:                          # 起動の印から開いた時は黒い窓が無いので、知らせの窓で出す
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "動かしません: " + why, os.path.basename(path), 0x00040010)
    sys.exit(2)


verify_self(os.path.abspath(__file__))
# ==== 照合 ここまで ====


WINDOWS = os.name == "nt"
TITLE = "Mouse mini"
THIS = os.path.abspath(__file__)
TILT_GAP_SEC = 0.4              # ホイールを倒したままの間は合図が続けて来る。これより短い間に来た分は、同じ1回とみなす
# ホイールには「戻した」の合図が無いので、合図が途切れた長さで決める。0.5 は、TILT_GAP_SEC（続けて来る合図の間）より少し長くて
# 倒したままを2回に数えにくく、合図が1回しか来ない時もボールをひと転がしでき、戻した後にカーソルを待つ長さとしては短い
TILT_END_SEC = 0.5              # 向きの割り当てがあるホイールは、最後の合図からこの秒数だけ合図が無ければ、戻したとみなす
MARK = 0x4D6F4D69               # この道具が送ったキーと、送り直したボタンに付ける印（dwExtraInfo）
# 40 は、ボタンを押す時の手の揺れ（数ピクセル）より十分大きく、ボールをひと転がしで届く長さ。合わなければ mouse_map.txt で変える
DISTANCE, DISTANCE_MIN, DISTANCE_MAX = 40, 10, 400   # 押してから動いた量が、縦か横にこのピクセル数を超えたら「動かした」とみなす
# 押したままボールを動かして離すのは、ふつう1秒もかからない。3 は、ゆっくり動かしても足りる長さで、
# 離した合図を取りこぼした時にカーソルが止まったままの長さ（最長）としても、待てる長さ
HOLD_SEC = 3.0                  # 押してからこの秒数を過ぎた押しは捨てる（カーソルを止めない・キーも送らない）
CURSOR_WORDS = {"止める": True, "動かす": False}                            # 「カーソル = 止める／動かす」

# ---- Windows の決まりの値（Microsoft の説明のとおり） ----
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_MOUSEMOVE = 0x0200
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_MOUSEHWHEEL = 0x020E
LLMHF_INJECTED, LLMHF_LOWER_IL_INJECTED = 0x01, 0x02
INPUT_MOUSE, INPUT_KEY = 0, 1   # INPUT の type（マウスの入力・キーの入力）
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP = 0x0080, 0x0100

# ---- 型（64bit・32bit のどちらでも Windows の大きさに合う書き方。Mac でも大きさを確かめられる） ----
LONG, DWORD, WORD, UINT = ctypes.c_int32, ctypes.c_uint32, ctypes.c_uint16, ctypes.c_uint32
ULONG_PTR = WPARAM = ctypes.c_size_t
LPARAM = LRESULT = ctypes.c_ssize_t
HANDLE = ctypes.c_void_p


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", POINT), ("mouseData", DWORD), ("flags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD), ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class INPUT_BODY(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", DWORD), ("u", INPUT_BODY)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", HANDLE), ("message", UINT), ("wParam", WPARAM), ("lParam", LPARAM), ("time", DWORD),
                ("pt", POINT), ("lPrivate", DWORD)]


HOOKPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(LRESULT, ctypes.c_int, WPARAM, LPARAM)


# ---- ボタンとキーの名前 ----
BUTTONS = {                     # 中の名前: (窓に出す名前, Windows に届く形)
    "back": ("戻る", "XBUTTON1"), "forward": ("進む", "XBUTTON2"), "middle": ("中ボタン", "中ボタン（MBUTTON）"),
    "tilt_left": ("ホイール左", "ホイールを左に倒す（MOUSEHWHEEL）"), "tilt_right": ("ホイール右", "ホイールを右に倒す（MOUSEHWHEEL）")}
BUTTON_NAMES = {"戻る": "back", "進む": "forward", "中ボタン": "middle", "中": "middle", "ホイール左": "tilt_left", "ホイール右": "tilt_right",
                "back": "back", "forward": "forward", "middle": "middle", "xbutton1": "back", "xbutton2": "forward",
                "wheelleft": "tilt_left", "wheelright": "tilt_right", "tiltleft": "tilt_left", "tiltright": "tilt_right"}
CLICKS = {"back": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, 1), "forward": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, 2),
          "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0)}      # 1回押しの送り直し: (押す, 離す, mouseData)
DIRS = {"up": "上", "down": "下", "left": "左", "right": "右"}
DIR_NAMES = {**{v: k for k, v in DIRS.items()}, **{k: k for k in DIRS}}
MODS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B}
KEYS = {"enter": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
        "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
        "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "printscreen": 0x2C, "prtsc": 0x2C, "pause": 0x13,
        "browserback": 0xA6, "browserforward": 0xA7, "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
        "medianext": 0xB0, "mediaprev": 0xB1, "mediastop": 0xB2, "playpause": 0xB3}
KEYS.update({"f%d" % n: 0x6F + n for n in range(1, 25)})                    # F1 = 0x70 … F24 = 0x87
KEYS.update({chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)})
KEYS.update({chr(c): c for c in range(ord("0"), ord("9") + 1)})
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B,
            0xA6, 0xA7, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3}            # 拡張キーの印を付けて送る物

MAP_TEMPLATE = """# Mouse mini の割り当て（マウスのボタン → 送るキー）
# 書き方:
#   1行に「ボタン = 送るキー」。# から後ろは説明
#   ボタン: 戻る・進む・中ボタン・ホイール左・ホイール右
#   キー:   F1〜F24・A〜Z・0〜9・Enter・Esc・Tab・Space・Backspace・Delete・Insert・Home・End・PageUp・PageDown
#           Left・Right・Up・Down・PrintScreen・VolumeUp・VolumeDown・VolumeMute・PlayPause・MediaNext・MediaPrev
#   一緒に押すキー（Ctrl・Shift・Alt・Win）は + でつなぐ（例: Ctrl+Shift+P）
#   直したら、窓の「読み直す」を押す。書いていないボタンは、ふだんどおり働く
# ボタンを押したままボールを動かす:
#   1行に「ボタン+向き = 送るキー」。ボタンは上の5つのどれでも、向きは 上・下・左・右（up・down・left・right も可）
#   1回押している間に送るのは1回だけ。動かさずに離すと、そのボタンだけの割り当て（無ければ、ふだんの1回押し）になる
#   「動かす距離 = 60」で、どれだけ動かしたら効くかを変えられる（10〜400 の整数・書かなければ 40）
#   向きの行があるボタンを押している間は、カーソルを止める（押してから3秒たつと、押したままでも動き出す）
#   止めたくない時は「カーソル = 動かす」と書く（書かなければ「カーソル = 止める」と同じ）
# ホイールを左右に倒しながらボールを動かす（例: ホイール右+上 = Ctrl+C）:
#   倒してすぐ、または倒したまま、ボールを動かす。1回倒している間に送るのは1回だけ
#   ホイールには「戻した」の合図が無いので、合図が0.5秒途切れたら戻したとみなす。そのため、向きの行があるホイールは、
#   単独の割り当て（ホイール右 = …）が0.5秒ほど遅れて送られ、戻した後もカーソルが動き出すまで0.5秒ほどかかる
#   0.5秒より短い間に続けて倒した分は、まとめて1回とみなす。倒し始めから3秒を過ぎたら、カーソルは動き出し、もう何も送らない
#   向きの行だけがあって単独の行が無いホイールは、動かさずに倒しても何も起きない（ふだんの横スクロールも止まる）
# ボールの例（# を外すと効く）:
#   戻る+上 = Ctrl+C
#   戻る+下 = Ctrl+V
#   動かす距離 = 60
#   カーソル = 動かす
# 例（先頭の # を取ると効く）:
#   戻る = F8
#   進む = Ctrl+Shift+P
#   ホイール左 = Alt+Left
"""


def parse_keys(text):
    """「Ctrl+Shift+P」→ (0x11, 0x10, 0x50)。一緒に押すキーが先、最後が本体のキー。読めなければ ValueError（理由つき）。"""
    parts = [p.strip() for p in text.replace("＋", "+").split("+")]
    if not text.strip() or any(not p for p in parts):
        raise ValueError("キーが空")
    mods, main = [], []
    for p in parts:
        name = p.lower().replace(" ", "")
        if name in MODS:
            if MODS[name] in mods:
                raise ValueError("同じキーが2回ある: " + p)
            mods.append(MODS[name])
        elif name in KEYS:
            main.append(KEYS[name])
        else:
            raise ValueError("知らないキー: " + p)
    if len(main) != 1:
        raise ValueError("本体のキーは1つだけ（Ctrl・Shift・Alt・Win のほかに1つ）" if main else "Ctrl・Shift・Alt・Win のほかのキーが無い")
    return tuple(mods + main)


def parse_left(left):
    """「戻る」→ "back"、「戻る+上」→ ("back", "up")。読めなければ ValueError（理由つき）。"""
    parts = [p.strip() for p in left.replace("＋", "+").split("+")]
    button = BUTTON_NAMES.get(parts[0].lower().replace(" ", "").replace("　", ""))
    if not button:
        raise ValueError("知らないボタン: " + (left or "（空）"))
    if len(parts) == 1:
        return button
    way = DIR_NAMES.get(parts[1].lower()) if len(parts) == 2 else None
    if not way:
        raise ValueError("知らない向き: %s（上・下・左・右のどれか1つ）" % ("+".join(parts[1:]) or "（空）"))
    return button, way


def name_of(key):
    """"back" → 「戻る」、("back", "up") → 「戻る+上」"""
    return BUTTONS[key][0] if isinstance(key, str) else BUTTONS[key[0]][0] + "+" + DIRS[key[1]]


def parse_full(text):
    """割り当ての中身を読む。({ボタン か (ボタン, 向き): (キー, 書いた文字)}, 動かす距離, カーソルを止めるか, [(行番号, 理由)])
    を返す。読めない行はその行だけ使わない。"""
    mapping, distance, freeze, errors = {}, None, None, []
    for no, line in enumerate(text.splitlines(), 1):
        body = line.split("#", 1)[0].strip()
        if not body:
            continue
        if "=" not in body:
            errors.append((no, "「ボタン = キー」の形でない"))
            continue
        left, right = (s.strip() for s in body.split("=", 1))
        if left.replace(" ", "").replace("　", "") == "カーソル":
            word = right.replace(" ", "").replace("　", "")
            if freeze is not None:
                errors.append((no, "カーソル は前の行でも決めている（この行は使わない）"))
            elif word not in CURSOR_WORDS:
                errors.append((no, "カーソル は「止める」か「動かす」で書く（書かなければ 止める）"))
            else:
                freeze = CURSOR_WORDS[word]
            continue
        if left.replace(" ", "").replace("　", "") == "動かす距離":
            if distance is not None:
                errors.append((no, "動かす距離 は前の行でも決めている（この行は使わない）"))
            elif not (right.isdecimal() and len(right) < 5 and DISTANCE_MIN <= int(right) <= DISTANCE_MAX):
                errors.append((no, "動かす距離 は %d〜%d の整数で書く（書かなければ %d）" % (DISTANCE_MIN, DISTANCE_MAX, DISTANCE)))
            else:
                distance = int(right)
            continue
        try:
            key = parse_left(left)
            if key in mapping:
                raise ValueError("%s は前の行でも決めている（この行は使わない）" % name_of(key))
            mapping[key] = (parse_keys(right), right)
        except ValueError as e:
            errors.append((no, str(e)))
    return mapping, distance or DISTANCE, freeze is not False, errors


def parse_all(text):
    """割り当て・動かす距離・読めない行を返す。(割り当て, 動かす距離, [(行番号, 理由)])"""
    mapping, distance, _, errors = parse_full(text)
    return mapping, distance, errors


def parse_map(text):
    """割り当てと、読めない行だけを返す。(割り当て, [(行番号, 理由)])"""
    mapping, _, errors = parse_all(text)
    return mapping, errors


def key_events(keys):
    """送る順: 一緒に押すキーを押す → 本体を押す → 本体を離す → 一緒に押すキーを逆の順に離す。[(仮想キー, 印)]"""
    def flag(vk, up):
        return (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0) | (KEYEVENTF_KEYUP if up else 0)
    down = [(vk, flag(vk, False)) for vk in keys]
    return down + [(vk, flag(vk, True)) for vk in reversed(keys)]


def which(msg, data):
    """届いた合図 → (ボタン, "down"/"up"/"tilt")。ほかの合図（左右のクリック・動き・ふつうのホイール）は (None, None)。"""
    hi = (data >> 16) & 0xFFFF
    if msg in (WM_MBUTTONDOWN, WM_MBUTTONUP):
        return "middle", "down" if msg == WM_MBUTTONDOWN else "up"
    if msg in (WM_XBUTTONDOWN, WM_XBUTTONUP):
        button = {1: "back", 2: "forward"}.get(hi)
        return (button, "down" if msg == WM_XBUTTONDOWN else "up") if button else (None, None)
    if msg == WM_MOUSEHWHEEL:
        delta = hi - 0x10000 if hi & 0x8000 else hi                       # 上の16bit は符号つき。正 = 右
        return ("tilt_right" if delta > 0 else "tilt_left", "tilt") if delta else (None, None)
    return None, None


def way_of(dx, dy, distance):
    """動いた量 → 向き。縦も横も距離を超えていなければ None。大きい方を取り、同じなら縦。画面の縦は下が正。"""
    if max(abs(dx), abs(dy)) <= distance:
        return None
    if abs(dx) > abs(dy):
        return "right" if dx > 0 else "left"
    return "down" if dy > 0 else "up"


class Press:
    """押している途中の1つのボタン（倒している途中のホイールも同じ）。動いた量はここ（メモリの中）だけに置き、離したら消える。"""
    __slots__ = ("dx", "dy", "since", "single", "ways", "done")

    def __init__(self, since, single, ways):
        self.dx = self.dy = 0   # 押してから動いた量の足し合わせ
        self.since = since      # 押した時刻（time.monotonic の秒）
        self.single = single    # 動かさずに離した時に送るキー（None = 元の1回押しを送り直す）
        self.ways = ways        # {向き: キー}。見るモードで押した物は None
        self.done = False       # この1回押しでは、もう何も送らない


class Tilt(Press):
    """倒している途中のホイール。「離した」の合図が無いので、最後の合図の時刻を持つ。
    単独のキーは、見張りの糸と送る糸のどちらかが先に気づいた方で送る。2回送らないように、送る前に必ず札（ticket）を取る。"""
    __slots__ = ("button", "last", "count", "short", "long", "ticket")

    def __init__(self, button, since, single, ways):
        super().__init__(since, single, ways)
        self.button, self.last = button, since
        self.count, self.short, self.long = 1, None, None               # 届いた合図の数と、間隔の最短・最長（秒）。見るモードで出すだけ
        self.ticket = [1]

    def again(self, now):
        """倒したままの合図がまた届いた。"""
        gap = now - self.last
        self.count += 1
        self.short = gap if self.short is None else min(self.short, gap)
        self.long = gap if self.long is None else max(self.long, gap)
        self.last = now

    def claim(self):
        """札を取る。取れるのは1回だけ（取り出しは、2つの糸が同時に来ても片方だけが成功する）。捨てる時も、これで札を無くす。"""
        try:
            self.ticket.pop()
            return True
        except IndexError:
            return False


class Router:
    """届いた合図ごとに「止めるか・何を送るか・見るモードで何を出すか」を決める。見張りの糸の中だけで使う。"""

    def __init__(self):
        self.mapping = {}       # 窓の側から丸ごと差し替える
        self.distance = DISTANCE
        self.look = False
        self.freeze = True      # 向きの割り当てがあるボタンを押している間、カーソルを止めるか（「カーソル = 動かす」で偽）
        self.active = False     # 偽の間は（離した時の後始末のほかは）全部通す。外す前に偽にする
        self.held = set()       # 押した時に止めたボタン（離した時も止める）
        self.press = {}         # 押している途中のボタン（押した順）。空の間は、動きを見ない
        self.at = (0, 0)        # 今カーソルがある所（押した時の位置から始め、動きを通した時だけ進める）
        self.last_tilt = {}
        self.tilt = None        # 向きの割り当てがあるホイールの、合図が続いている1回（捨てた後・3秒の後も、途切れるまで残す）。見るモードでも使う
        self.emit = lambda job: None                                    # 遅れて決まった単独のキーを送る待ち行列（Control が入れる）
        self.wake = lambda: None                                        # 送る糸を起こして、途切れるまで待たせる（Control が入れる）

    def reset(self):
        self.last_tilt = {}     # held は残す（押している間に入れ直しても、離した時を止められるように）
        self.drop()

    def drop(self):
        """押している途中の状態を捨てる（もうキーを送らない）。窓の糸からも呼ぶので、中身を消さずに丸ごと替える。
        ホイールは札だけ無くす（tilt は残す。続きの合図で、また倒し始めたと間違えないように）。"""
        t = self.tilt
        self.press = {}
        if t:
            t.claim()

    def judge(self, msg, data, flags, extra, now, pt=(0, 0)):
        """(止める, 送る=(ボタン か (ボタン, 向き), キー) か None, 見えた=ボタン か (ボタン, 向き) か None)
        送るキーが None の時は、元のボタンの1回押しを送り直す。"""
        press = self.press
        made = flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED) or extra == MARK   # 作られた合図（この道具やほかのソフトが送った物）
        if self.tilt:
            self.cut(press, now)
        if press:
            self.expire(press, now)
        if msg == WM_MOUSEMOVE:
            return self.moved(press, pt, made) if press else (False, None, None)
        button, phase = which(msg, data)
        if not button:
            return False, None, None
        live = self.active and not self.look
        if phase == "tilt" and not made:
            out = self.tilted(press, button, now, pt, live)
            if out:
                return out
        if phase == "up":
            if made:
                return False, None, None
            p = press.pop(button, None)
            if button in self.held:                                     # 押した時を止めた物は、離した時も止める（見るモード・切の時も）
                self.held.discard(button)
                if p and p.ways is not None and not p.done and live:    # 動かさずに離した
                    return True, (button, p.single), None
                return True, None, None
            return False, None, None
        mapping = self.mapping
        hit = mapping.get(button) if live and not made else None
        if phase == "down" and not made:
            press.pop(button, None)                                     # 離した合図を取りこぼした時の、古い状態を残さない
            if live:
                ways = {w: mapping[button, w][0] for w in DIRS if (button, w) in mapping}
                if ways:                                                # 向きの割り当てがある: 止めて、動くか離すまで待つ
                    self.shift(press, pt)
                    press[button] = Press(now, hit[0] if hit else None, ways)
                    self.held.add(button)
                    return True, None, None
            elif self.active:
                self.shift(press, pt)
                press[button] = Press(now, None, None)                  # 見るモード: 通したまま、動きだけ見る
        if not hit:
            if phase == "down" and not made:
                self.held.discard(button)                               # 押したのを通す時は、離したのも通す（古い印を残さない）
            return False, None, (button if self.look and self.active and not made else None)
        if phase == "down":
            self.held.add(button)
            return True, (button, hit[0]), None
        fire = now - self.last_tilt.get(button, -1e9) > TILT_GAP_SEC
        self.last_tilt[button] = now
        return True, ((button, hit[0]) if fire else None), None

    def expire(self, press, now):
        """押してから HOLD_SEC を過ぎた押しを捨てる（もう止めない・送らない）。時刻がおかしい時も捨てる。
        時刻を引けない（None など）時は例外になり、呼び返しの側で全部を捨てて通す。"""
        old = [b for b, p in press.items() if not 0 <= now - p.since <= HOLD_SEC]
        for b in old:
            p = press.pop(b, None)                                      # 窓の糸が丸ごと替えた後でも、替わった先は触らない
            if isinstance(p, Tilt):
                p.claim()

    def tilted(self, press, button, now, pt, live):
        """手でホイールを倒した合図。向きの割り当てが無く、見るモードでもない時は None（いつもの単独の判定へ）。"""
        t = self.tilt
        if t and t.button != button:                                    # 反対へ倒した。前の分は送らずに捨てる
            t.claim()
            press.pop(t.button, None)
            t = self.tilt = None
        if t:
            t.again(now)
        mapping = self.mapping
        if live:
            ways = {w: mapping[button, w][0] for w in DIRS if (button, w) in mapping}
            if not ways and not (t and t.ways is not None and button in mapping):   # 後ろの条件: 倒している間の読み直しで向きの行が消えた時も、途切れるまで送らない
                return None
            if not t:
                self.begin(press, Tilt(button, now, mapping[button][0] if button in mapping else None, ways), pt)
            return True, None, None
        if not (self.active and self.look):
            return None
        if not t:
            self.begin(press, Tilt(button, now, None, None), pt)        # 見るモード: 通したまま、合図の数と動きだけ見る
        return False, None, button

    def begin(self, press, t, pt):
        self.shift(press, pt)
        press.pop(t.button, None)
        press[t.button] = self.tilt = t
        if t.single:
            self.wake()

    def cut(self, press, now):
        """倒した合図が途切れていたら、終わりにする。動かしていなければ単独のキーを送る（送る糸が先に送っていれば、何もしない）。"""
        t = self.tilt
        if 0 <= now - t.last <= TILT_END_SEC:
            return
        self.tilt = None
        if press.get(t.button) is t:
            press.pop(t.button, None)
        job = self.single(t, now)
        if job:
            self.emit(job)

    def single(self, t, now):
        """終わった1回の、単独のキー。送る物が無い・もう送った・捨てた・3秒を過ぎた・時刻がおかしい時は None。"""
        if not t.claim() or not t.single or not self.active or self.look:
            return None
        if not (now - t.last > TILT_END_SEC and now - t.since <= HOLD_SEC):
            return None
        return t.button, t.single

    def wait(self, clock):
        """送る糸が、次に late を見るまで待つ秒数。待つ物が無ければ None。"""
        t = self.tilt
        if not t or not t.single or not t.ticket:
            return None
        last = t.last                                                   # 時計より先に読む（後から読むと、間に届いた合図で差が負になる）
        return min(TILT_END_SEC, max(0.005, last + TILT_END_SEC + 0.005 - clock()))

    def late(self, clock):
        """送る糸から呼ぶ。マウスの合図が何も来なくても、途切れていれば単独のキーを返す。press と tilt は見張りの糸の物なので触らない。"""
        t = self.tilt
        if not t or not t.ticket:
            return None
        last = t.last
        now = clock()
        return None if 0 <= now - last <= TILT_END_SEC else self.single(t, now)

    def shift(self, press, pt):
        """ボタンを押した時の位置を「今カーソルがある所」にする。先に押しているボタンがあれば、その差も動いた量に足す
        （ボタンの合図の位置はカーソルのある所なので、ふつうは差が無い）。"""
        if press:
            for q in press.values():
                q.dx += pt[0] - self.at[0]
                q.dy += pt[1] - self.at[1]
        self.at = pt

    def moved(self, press, pt, made):
        """押している間に動いた。(止める, 送る, 見えた)。2つ押している時は、後に押したほうだけに効く。
        止めた動きの後は、カーソルは止まった所に居るので、届く位置は「止まった所＋今回の動き」になる見込み。
        通した動きの後は、カーソルはその位置へ進む。どちらでも「今カーソルがある所」からの差を足せば、押してからの動きになる。"""
        if made:                                                        # 作られた動き（ほかのソフトが動かした等）は通す。カーソルはそこへ進むので、
            self.shift(press, pt)                                       # 差は1回だけ足し、ここでは判定もキーもしない（版 29f6bf と同じ数え方）
            return False, None, None
        step = pt[0] - self.at[0], pt[1] - self.at[1]
        hold = (self.freeze and self.active and not self.look
                and any(q.ways is not None for q in press.values()))     # 向きの割り当てがあるボタンを押している間だけ止める
        if not hold:
            self.at = pt                                                # 通すので、カーソルはここへ進む
        for q in press.values():
            q.dx += step[0]
            q.dy += step[1]
        button = next(reversed(press))
        p = press[button]
        if p.done:
            return hold, None, None
        way = way_of(p.dx, p.dy, self.distance)
        if not way:
            return hold, None, None
        won = True
        for q in press.values():
            q.done = True                                               # 1回の動きで送るのは1回だけ。割り当ての無い向きでも使い終わり
            if isinstance(q, Tilt) and not q.claim() and q is p:
                won = False                                             # 送る糸が先に単独のキーを送った・窓の側が捨てた
        if p.ways is None:
            return hold, None, ((button, way) if self.look and self.active else None)
        keys = p.ways.get(way)
        return hold, (((button, way), keys) if keys and won and self.active and not self.look else None), None


class Watch:
    """マウスの見張り。別の糸で入れて、その糸でメッセージを回し、止める時に必ず外す。
    呼び返しの中では判定と合図（待ち行列に置く）だけ。キーを送るのは別の糸。失敗したら通す。"""

    def __init__(self, api, router, fire, seen):
        self.api, self.router, self.fire, self.seen = api, router, fire, seen
        self.thread, self.tid, self.handle, self.error = None, None, None, None
        self.failures = 0
        self.cancel = False     # 止める合図が、見張りを入れ終わる前に来た時の印
        self.stuck = False      # 外すのに失敗した印
        self.ready = threading.Event()
        self.clock = time.monotonic                                     # 時計（試しでは差し替える）。引けない時は例外になり、通す
        self.c_proc = api.make_proc(self.proc)                          # 呼び返しの入れ物。消えないように持っておく

    def proc(self, code, wparam, lparam):
        fire = None
        try:
            if code >= 0 and (wparam != WM_MOUSEMOVE or self.router.press):   # 押している途中でなければ、動きは何も見ずに通す
                data, flags, extra = self.api.read(lparam)
                pt = self.api.point(lparam) if wparam in (WM_MOUSEMOVE, WM_XBUTTONDOWN, WM_MBUTTONDOWN, WM_MOUSEHWHEEL) else (0, 0)
                block, fire, seen = self.router.judge(wparam, data, flags, extra, self.clock(), pt)
                if fire:
                    self.fire(fire)
                if seen and wparam == WM_MOUSEHWHEEL:
                    t = self.router.tilt
                    self.seen((seen, wparam, t.count, t.short, t.long))
                elif seen:
                    self.seen((seen, wparam))
                if block:
                    return 1
        except Exception:
            self.failures += 1                                          # 数えるだけ。合図はそのまま通す
            self.router.drop()                                          # 途中の状態は当てにできないので捨てる
            if fire:
                self.router.held.discard(fire[0])                       # 押したのを通したので、離したのも通す
        try:
            return self.api.next(code, wparam, lparam)
        except Exception:
            return 0

    def _run(self):
        try:
            self.tid = self.api.thread_id()
            self.api.prepare()
            self.handle = self.api.hook(self.c_proc)
            if self.handle and self.cancel:                             # 入れ終わる前に止められていた
                self.api.unhook(self.handle)
                self.handle = None
                return
            if not self.handle:
                self.error = "マウスの見張りを入れられませんでした（番号 %s）" % self.api.last_error()
        except Exception as e:
            self.error = "マウスの見張りを入れられませんでした（%s）" % e
            self.handle = None
        finally:
            self.ready.set()
        if not self.handle:
            return
        try:
            self.api.loop()
        except Exception as e:
            self.error = "マウスの見張りが止まりました（%s）" % e
        finally:
            if not self.api.unhook(self.handle):
                self.stuck = True                                       # 外せなかった。この窓では入れ直さない（2つ付くと2回送る）
            self.handle = None

    def start(self):
        """入れる。入らなければ理由を返す（入れば None）。"""
        if self.stuck:
            return "前のマウスの見張りを外せませんでした。窓を閉じて、開き直してください"
        if self.thread and self.thread.is_alive():                      # 前の見張りが止まりきっていない。2つ入れない
            return "前のマウスの見張りがまだ止まっていません。窓を閉じて、開き直してください"
        self.router.reset()
        self.ready.clear()
        self.error, self.cancel, self.tid = None, False, None
        self.thread = threading.Thread(target=self._run, name="mouse-watch", daemon=True)
        self.thread.start()
        if not self.ready.wait(3):
            self.stop()
            return "マウスの見張りが3秒で始まりませんでした"
        if self.error:
            self.thread.join(1)
        return self.error

    def stop(self):
        """外す。外れたら True。"""
        t = self.thread
        if not t:
            return True
        self.cancel = True
        end = time.monotonic() + 3                                      # 窓を待たせるのは3秒まで
        while t.is_alive() and time.monotonic() < end:
            if self.tid is not None and self.api.quit(self.tid):
                t.join(max(0.0, min(1.0, end - time.monotonic())))
            else:
                time.sleep(0.05)
        self.thread = None if not t.is_alive() else t
        return not t.is_alive()

    def running(self):
        return bool(self.thread and self.thread.is_alive() and self.handle)


WAKE = ("wake", None)           # 送る糸を起こすだけの合図（送る物は無い）


class Control:
    """入／切・見るモード・割り当ての読み直し・キーを送る糸。窓（tkinter）からも試しからも同じ物を使う。"""

    def __init__(self, api, map_path, notes=None):
        self.api, self.map_path = api, map_path
        self.notes = notes if notes is not None else queue.Queue()      # 窓に出す知らせ（窓の糸が読む）
        self.router = Router()
        self.on, self.look = True, False
        self.mapping, self.distance, self.freeze, self.errors = {}, DISTANCE, True, []
        self.jobs = queue.Queue()
        self.watch = Watch(api, self.router, self.jobs.put_nowait, lambda s: self.notes.put_nowait(("seen", s)))
        self.router.emit, self.router.wake = self.jobs.put_nowait, lambda: self.jobs.put_nowait(WAKE)
        self.sender = threading.Thread(target=self._send_loop, name="mouse-send", daemon=True)
        self.sender.start()
        self.closed = False

    def _next_job(self):
        """次に送る物。ホイールを倒している間だけ、途切れるのを待ちながら見る（待つのはこの糸だけ。見張りの糸は待たせない）。"""
        try:
            wait = self.router.wait(self.watch.clock)
        except Exception:                                               # 時計が使えない。遅れて送る物は捨てる
            self.router.drop()
            wait = None
        try:
            return self.jobs.get(timeout=wait)
        except queue.Empty:
            pass
        try:
            return self.router.late(self.watch.clock) or WAKE
        except Exception:
            self.router.drop()
            return WAKE

    def _send_loop(self):
        while True:
            job = self._next_job()
            if job is None:
                return
            if job is WAKE:
                continue
            button, keys = job
            try:
                ok = self.api.send(keys) if keys else self.api.click(button)   # キーが無いのは、1回押しの送り直し
            except Exception as e:
                ok = False
                self.notes.put_nowait(("error", "キーを送れませんでした（%s）" % e))
            self.notes.put_nowait(("sent", (button, keys, ok)))

    def load(self):
        """割り当てを読み直す。ファイルが無ければひな形を置く。見張りは入れ直す（Windows が黙って外していても戻る）。"""
        try:
            if not os.path.exists(self.map_path):
                os.makedirs(os.path.dirname(self.map_path), exist_ok=True)
                with open(self.map_path, "w", encoding="utf-8") as f:
                    f.write(MAP_TEMPLATE)
            with open(self.map_path, encoding="utf-8-sig") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            self.mapping, self.distance, self.freeze, self.errors = {}, DISTANCE, True, [(0, "割り当てのファイルを読めない（%s）" % e)]
        else:
            self.mapping, self.distance, self.freeze, self.errors = parse_full(text)
        self.router.mapping, self.router.distance, self.router.freeze = dict(self.mapping), self.distance, self.freeze
        return self.apply(restart=True)

    def set_on(self, on):
        self.on = bool(on)
        return self.apply(restart=self.on)

    def set_look(self, look):
        self.look = bool(look)
        return self.apply()

    def wanted(self):
        return not self.closed and (self.look or (self.on and bool(self.mapping)))

    def apply(self, restart=False):
        """見張りが要る時だけ入れ、要らなければ外す。restart なら外してから入れ直す。失敗の理由を返す（無ければ None）。"""
        want = self.wanted()
        self.router.look = self.look
        self.router.active = want                                       # 外すより先に、判定を止める（外せなくても効かない）
        self.router.drop()                                              # 押している途中だった物は、もう送らない
        if want:
            if restart and self.watch.thread and not self.watch.stop():
                self.router.active = False
                return "マウスの見張りを入れ直せませんでした。窓を閉じて、開き直してください"
            if not self.watch.running():
                why = self.watch.start()
                if why:
                    self.on, self.look = False, False
                    self.router.active, self.router.look = False, False
                    self.watch.stop()
                    return why
        elif self.watch.thread:
            if not self.watch.stop():
                return "マウスの見張りを外せませんでした（割り当ては止めました）。窓を閉じれば必ず外れます"
        return None

    def close(self):
        self.closed = True
        self.router.active = False
        self.router.drop()
        self.watch.stop()
        self.jobs.put(None)
        self.sender.join(2)


class WinApi:
    """Windows の部品（user32・kernel32）への入り口。型は Microsoft の説明に合わせてある。"""

    def __init__(self):
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u, self.k = u, k
        BOOL = ctypes.c_int
        for f, res, args in ((u.SetWindowsHookExW, HANDLE, [ctypes.c_int, HOOKPROC, HANDLE, DWORD]),
                             (u.CallNextHookEx, LRESULT, [HANDLE, ctypes.c_int, WPARAM, LPARAM]),
                             (u.UnhookWindowsHookEx, BOOL, [HANDLE]),
                             (u.GetMessageW, BOOL, [ctypes.POINTER(MSG), HANDLE, UINT, UINT]),
                             (u.PeekMessageW, BOOL, [ctypes.POINTER(MSG), HANDLE, UINT, UINT, UINT]),
                             (u.PostThreadMessageW, BOOL, [DWORD, UINT, WPARAM, LPARAM]),
                             (u.SendInput, UINT, [UINT, ctypes.POINTER(INPUT), ctypes.c_int]),
                             (u.MapVirtualKeyW, UINT, [UINT, UINT]),
                             (k.GetModuleHandleW, HANDLE, [ctypes.c_wchar_p]),
                             (k.GetCurrentThreadId, DWORD, [])):
            f.restype, f.argtypes = res, args

    def make_proc(self, fn):
        return HOOKPROC(fn)

    def thread_id(self):
        return self.k.GetCurrentThreadId()

    def prepare(self):
        """この糸のメッセージの受け口を先に作る（止める合図を必ず受け取れるように）。"""
        self.u.PeekMessageW(ctypes.byref(MSG()), None, 0, 0, 0)

    def hook(self, c_proc):
        return self.u.SetWindowsHookExW(WH_MOUSE_LL, c_proc, self.k.GetModuleHandleW(None), 0)

    def last_error(self):
        return ctypes.get_last_error()

    def unhook(self, handle):
        return bool(self.u.UnhookWindowsHookEx(handle))

    def loop(self):
        msg = MSG()
        while self.u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:      # 0 = 止める合図・-1 = 失敗。どちらも抜ける
            pass

    def quit(self, tid):
        return bool(self.u.PostThreadMessageW(tid, WM_QUIT, 0, 0))

    def read(self, lparam):
        s = MSLLHOOKSTRUCT.from_address(lparam)
        return s.mouseData, s.flags, s.dwExtraInfo

    def point(self, lparam):
        s = MSLLHOOKSTRUCT.from_address(lparam)
        return s.pt.x, s.pt.y

    def next(self, code, wparam, lparam):
        return self.u.CallNextHookEx(None, code, wparam, lparam)

    def send(self, keys):
        events = key_events(keys)
        box = (INPUT * len(events))()
        for i, (vk, flags) in enumerate(events):
            box[i].type = INPUT_KEY
            box[i].u.ki = KEYBDINPUT(vk, self.u.MapVirtualKeyW(vk, 0) & 0xFFFF, flags, 0, MARK)
        sent = self.u.SendInput(len(events), box, ctypes.sizeof(INPUT))
        if sent < len(events):                                          # 途中までしか入らなかった。押したままのキーを残さない
            ups = [(vk, f) for vk, f in events if f & KEYEVENTF_KEYUP]
            back = (INPUT * len(ups))()
            for i, (vk, flags) in enumerate(ups):
                back[i].type = INPUT_KEY
                back[i].u.ki = KEYBDINPUT(vk, self.u.MapVirtualKeyW(vk, 0) & 0xFFFF, flags, 0, MARK)
            self.u.SendInput(len(ups), back, ctypes.sizeof(INPUT))
        return sent == len(events)

    def click(self, button):
        """元のボタンの1回押しを送り直す（押す・離す）。印を付けるので、この道具の見張りは拾わない。"""
        down, up, data = CLICKS[button]
        box = (INPUT * 2)()
        for i, flags in enumerate((down, up)):
            box[i].type = INPUT_MOUSE
            box[i].u.mi = MOUSEINPUT(0, 0, data, flags, 0, MARK)
        sent = self.u.SendInput(2, box, ctypes.sizeof(INPUT))
        if sent == 1:                                                   # 押すだけ入った。押したままにしない
            self.u.SendInput(1, ctypes.byref(box[1]), ctypes.sizeof(INPUT))
        return sent == 2


class ShamApi:
    """ふりをする部品（Mac の試し用）。見張りの出し入れと、送ったキー・送り直したボタンを覚えるだけ。
    合図は (mouseData, flags, dwExtraInfo) か、後ろに位置を足した (mouseData, flags, dwExtraInfo, x, y) で渡す。"""

    def __init__(self):
        self.hooked, self.unhooked, self.sent, self.clicked = 0, 0, [], []
        self.stop = threading.Event()

    def make_proc(self, fn):
        return fn

    def thread_id(self):
        return threading.get_ident()

    def prepare(self):
        self.stop.clear()

    def hook(self, c_proc):
        self.hooked += 1
        return 1

    def last_error(self):
        return 0

    def unhook(self, handle):
        self.unhooked += 1
        return True

    def loop(self):
        self.stop.wait()

    def quit(self, tid):
        self.stop.set()
        return True

    def read(self, lparam):
        return lparam[:3]

    def point(self, lparam):
        return tuple(lparam[3:5]) or (0, 0)

    def next(self, code, wparam, lparam):
        return 0

    def send(self, keys):
        self.sent.append(keys)
        return True

    def click(self, button):
        self.clicked.append(button)
        return True


# ---- 名前を窓に出す形へ ----
VK_NAMES = {v: k.capitalize() if len(k) > 1 else k.upper() for k, v in reversed(list(KEYS.items()))}
VK_NAMES.update({0x11: "Ctrl", 0x10: "Shift", 0x12: "Alt", 0x5B: "Win"})


def keys_text(keys):
    return "+".join(VK_NAMES.get(vk, hex(vk)) for vk in keys) if keys else "ふだんの1回押し"


def map_lines(mapping, distance):
    """窓の割り当ての一覧。ボタンごとに、単独・上・下・左・右の順。"""
    lines = []
    for b in BUTTONS:
        for key in (b, *((b, w) for w in DIRS)):
            if key in mapping:
                lines.append("%s → %s" % (name_of(key), keys_text(mapping[key][0])))
    if any(not isinstance(key, str) for key in mapping):
        lines.append("（動かす距離: %d）" % distance)
    return lines


# ---- 置き場・記録 ----
class Place:
    """道具の置き場。base = <作業フォルダ>\\tools\\mouse"""

    def __init__(self, base):
        self.base = base
        self.map = os.path.join(base, "mouse_map.txt")
        self.log = os.path.join(base, "mouse_tool.log")
        self.lock = os.path.join(base, "work", "window.lock")
        self.show = os.path.join(base, "work", "window.show")


def write_log(place, text):
    """失敗の言葉だけを残す（押されたボタンは書かない）。"""
    try:
        if os.path.exists(place.log) and os.path.getsize(place.log) > 200000:
            os.replace(place.log, place.log + ".old")
        with open(place.log, "a", encoding="utf-8", errors="replace") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def only_one(place):
    """同じ道具を2つ開かないための印（2つ開くと、1回押しただけでキーが2回送られる）。2つ目なら None。"""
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


def alert(text):
    """起動の印から開くと黒い窓が無いので、失敗は小さな知らせの窓で出す。"""
    if WINDOWS:
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x00040010)
    else:
        print(text, file=sys.stderr)


def never_active(widget_id):
    """窓を押しても、前のアプリからカーソルを奪わないようにする（VoiceOn mini と同じ）。"""
    if not WINDOWS:
        return
    u = ctypes.windll.user32
    u.GetAncestor.restype, u.GetAncestor.argtypes = HANDLE, [HANDLE, UINT]
    u.GetWindowLongPtrW.restype, u.GetWindowLongPtrW.argtypes = ctypes.c_ssize_t, [HANDLE, ctypes.c_int]
    u.SetWindowLongPtrW.restype, u.SetWindowLongPtrW.argtypes = ctypes.c_ssize_t, [HANDLE, ctypes.c_int, ctypes.c_ssize_t]
    h = u.GetAncestor(widget_id, 2)
    style = u.GetWindowLongPtrW(h, -20)
    want = 0x08000000 | 0x00040000                                      # 奪わない（NOACTIVATE）・下の並びに出す（APPWINDOW）
    if style & want != want:
        u.SetWindowLongPtrW(h, -20, style | want)


LOOK_HELP = ("マウスのボタンを1つずつ押してください。届いた物がここに出ます。\n"
             "押しても何も出ないボタンは、Windows まで届いていません（マウスの本体の中だけで働くボタン）。"
             "そのボタンには割り当てられません。\n押したまま（ホイールは倒したまま）ボールを動かすと、「戻る+上」「ホイール右+上」のように向きも出ます。\n"
             "ホイールを左右に倒すと、倒している間に合図が何回来たかと、合図の間隔も出ます。\n見ている間は割り当てを止めています。ボタンはふだんどおり働きます。")


class App:
    def __init__(self, place, tk, control):
        self.place, self.tk, self.c = place, tk, control
        self.seen, self.notice, self.tilt_line = [], "", None
        r = self.root = tk.Tk()
        r.title(TITLE)
        r.report_callback_exception = self.oops
        r.resizable(False, False)
        r.protocol("WM_DELETE_WINDOW", self.close)
        pad = {"padx": 8, "pady": 3}
        self.state = tk.Label(r, anchor="w", font=("", 11, "bold"))
        self.state.pack(fill="x", **pad)
        row = tk.Frame(r)
        row.pack(fill="x", **pad)
        self.b_on = tk.Button(row, width=8, command=self.toggle)
        self.b_on.pack(side="left")
        self.b_look = tk.Button(row, width=14, command=self.toggle_look)
        self.b_look.pack(side="left", padx=4)
        tk.Button(row, text="読み直す", width=8, command=self.reload).pack(side="left")
        self.map_label = tk.Label(r, anchor="w", justify="left")
        self.map_label.pack(fill="x", **pad)
        self.err_label = tk.Label(r, anchor="w", justify="left", fg="#b00020", wraplength=420)
        self.err_label.pack(fill="x", **pad)
        self.last = tk.Label(r, anchor="w", text="最後に効いた割り当て: まだ無し")
        self.last.pack(fill="x", **pad)
        self.look_label = tk.Label(r, anchor="w", justify="left", wraplength=420)
        self.look_label.pack(fill="x", **pad)
        r.update_idletasks()
        never_active(r.winfo_id())
        self.say(self.c.load())
        self.draw()
        r.after(50, self.poll)

    def oops(self, kind, value, tb):
        """窓のボタンの中で失敗した時。黒い窓が無くても、記録と窓に出す。"""
        write_log(self.place, "".join(traceback.format_exception(kind, value, tb)))
        self.notice = "失敗しました（%s）。記録: %s" % (value, self.place.log)

    def say(self, why):
        """失敗の理由を、次にうまくいくまで窓に出し続ける。"""
        self.notice = why or ""
        if why:
            write_log(self.place, why)

    def add_seen(self, stamp, button, *tilt):
        """見るモードの1行。tilt = (合図の種類, 回数, 最短, 最長)。ホイールを倒したままの続きの合図は、行を増やさず数を書き直す。"""
        line = "%s  %s が届きました%s" % (stamp, name_of(button), "（%s）" % BUTTONS[button][1] if button in BUTTONS else "")
        if len(tilt) == 4:
            _, count, short, long = tilt
            line += " 合図 %d 回" % count
            if count > 1:
                line += "・間隔 %d〜%d ミリ秒" % (round(short * 1000), round(long * 1000))
                if self.tilt_line in self.seen:
                    at = len(self.seen) - 1 - self.seen[::-1].index(self.tilt_line)
                    self.seen[at] = self.tilt_line = line
                    return
            self.tilt_line = line
        self.seen = (self.seen + [line])[-6:]

    def draw(self):
        c = self.c
        if c.look:
            self.state.config(text="いま: 何が届くか見ています（割り当ては止めています）", fg="#0050b0")
        elif c.on and c.mapping:
            self.state.config(text="いま: 入（%d件が効いています）" % len(c.mapping), fg="#006400")
        elif c.on:
            self.state.config(text="いま: 入（割り当てが0件。mouse_map.txt に書いて「読み直す」）", fg="#806000")
        else:
            self.state.config(text="いま: 切（マウスはふだんどおり）", fg="#555555")
        self.b_on.config(text="切にする" if c.on else "入にする")
        self.b_look.config(text="見るのをやめる" if c.look else "何が届くか見る")
        lines = map_lines(c.mapping, c.distance)
        self.map_label.config(text="割り当て:\n  " + ("\n  ".join(lines) if lines else "（無し）"))
        errs = ["%d行目: %s（この行は使っていません）" % e if e[0] else e[1] for e in c.errors]
        self.err_label.config(text="\n".join(([self.notice] if self.notice else []) + errs + ([] if not c.watch.failures else
                              ["見張りの中で失敗 %d 回（その時のボタンは、ふだんどおり通しました）" % c.watch.failures])))
        if c.look:
            self.look_label.config(text=LOOK_HELP + "\n\n" + ("\n".join(self.seen[-6:]) or "（まだ何も届いていません）"))
        else:
            self.look_label.config(text="")

    def toggle(self):
        self.say(self.c.set_on(not self.c.on))
        self.draw()

    def toggle_look(self):
        self.seen = []
        self.say(self.c.set_look(not self.c.look))
        self.draw()

    def reload(self):
        self.say(self.c.load())
        self.draw()

    def poll(self):
        try:
            while True:
                kind, value = self.c.notes.get_nowait()
                stamp = time.strftime("%H:%M:%S")
                if kind == "seen":
                    self.add_seen(stamp, *value)
                elif kind == "sent":
                    button, keys, ok = value
                    self.last.config(text="最後に効いた割り当て: %s → %s（%s）%s" % (
                        name_of(button), keys_text(keys), stamp, "" if ok else " × 送れませんでした"))
                elif kind == "error":
                    self.say(value)
        except queue.Empty:
            pass
        if os.path.exists(self.place.show):                             # 印をもう一度押された。窓を前に出す
            try:
                os.remove(self.place.show)
            except OSError:
                pass
            self.root.deiconify()
            self.root.lift()
        self.draw()
        self.root.after(100, self.poll)

    def close(self):
        try:
            self.c.close()                                              # 見張りを外してから窓を消す
        finally:
            self.root.destroy()


def window_main(place):
    lock, control = None, None
    try:
        import tkinter as tk
        lock = only_one(place)
        if lock is None:
            open(place.show, "w").close()
            return 0
        if WINDOWS:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        control = Control(WinApi() if WINDOWS else ShamApi(), place.map)
        App(place, tk, control).root.mainloop()
        return 0
    except Exception as e:
        write_log(place, traceback.format_exc())
        alert("窓を開けませんでした。\n%s\n\n記録: %s" % (e, place.log))
        return 1
    finally:
        if control:
            control.close()                                             # どんな終わり方でも見張りを外す
        if lock:
            lock.close()


# ---- 最初の1回: 置き場に入れて、起動の印を作る（VoiceOn mini と同じ書き方） ----

def desktop_folder():
    import uuid
    shell = ctypes.OleDLL("shell32")
    guid = (ctypes.c_ubyte * 16)(*uuid.UUID("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}").bytes_le)
    out = ctypes.c_wchar_p()
    shell.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    return out.value


def make_shortcut(path, target, args, folder, note):
    """Windows の標準の仕組み（IShellLink）で起動の印を作る。"""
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
    iid = guid("{0000010b-0000-0000-C000-000000000046}")            # IPersistFile
    call(link, 0, [vp, ctypes.POINTER(vp)], ctypes.byref(iid), ctypes.byref(file))
    call(file, 6, [ws, ctypes.c_int], path, 1)                      # Save
    call(file, 2, [])
    call(link, 2, [])
    ctypes.windll.shell32.SHChangeNotify(0x2, 0x5, ws(path), None)  # 新しい印を、Windows にすぐ気づかせる


def put_self(place, src=THIS):
    """自分を tools\\mouse に置く。自分の古い版だけ入れ替え、違うファイルなら触らない。"""
    os.makedirs(place.base, exist_ok=True)
    to = os.path.join(place.base, "mouse_tool.py")
    with open(src, "rb") as f:
        mine = f.read()
    if os.path.exists(to):
        with open(to, "rb") as f:
            old = f.read()
        if old == mine:
            return to
        if b'"""mouse_tool.py - ' not in old[:200]:
            raise FileExistsError("同じ名前の、別のファイルがある: " + to)
    with open(to + ".tmp", "wb") as f:
        f.write(mine)
    os.replace(to + ".tmp", to)
    return to


def put_template(place):
    """割り当てのひな形を置く。既にあれば触らない。置いたら True。"""
    if os.path.exists(place.map):
        return False
    with open(place.map, "w", encoding="utf-8") as f:
        f.write(MAP_TEMPLATE)
    return True


def version():
    """版。末尾の照合の値の、先頭6文字。"""
    with open(THIS, "rb") as f:
        return f.read().rstrip().rpartition(b"# sha256: ")[2][:6].decode()


def open_window(runner, tool, base, wait=3.0):
    import subprocess
    p = subprocess.Popen([runner, tool], cwd=base, creationflags=(0x00000008 | 0x00000200) if WINDOWS else 0,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = p.wait(wait)
    except subprocess.TimeoutExpired:
        return "○ 窓を開きました"
    if code == 0:
        return "○ 前から開いている窓を前に出しました。この版に替えるには、その窓を1回閉じて、印から開き直してください"
    return "× 窓が開けませんでした（番号 %d）。この記録の最後を写真で送ってください: %s" % (code, os.path.join(base, "mouse_tool.log"))


def setup_main(root):
    print("mouse_tool.py 版 " + version())
    place = Place(os.path.join(root, "tools", "mouse"))
    tool = put_self(place)
    print("○ 置いた所: " + tool)
    if put_template(place):
        print("○ 割り当てのひな形を置きました: " + place.map)
    else:
        print("○ 前からある割り当てを使います: " + place.map)
    ignore = os.path.join(place.base, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w", encoding="ascii") as f:
            f.write(".gitignore\nwork/\n*.log\n*.log.old\n")
    if not WINDOWS:
        print("− 起動の印は Windows だけ。窓を開くには: %s %s" % (sys.executable, tool))
        return 0
    here = os.path.dirname(sys.executable)
    silent = os.path.join(here, "pythonw.exe")
    runner = silent if os.path.exists(silent) else sys.executable
    try:
        link = os.path.join(desktop_folder(), TITLE + ".lnk")
        if os.path.exists(link):
            print("○ 前からある印を使います: " + link)
        else:
            make_shortcut(link, runner, '"%s"' % tool, place.base, TITLE)
            print("○ デスクトップに印を作りました: " + link)
    except Exception as e:
        print("× デスクトップの印は作れませんでした（%s）" % e)
        print('  ターミナルで動かす時は  & "%s" "%s"' % (runner, tool))
    print(open_window(runner, tool, place.base))
    return 0


# ---- Mac の試し ----

def dry_run():
    print("mouse_tool.py 版 %s（Mac の試し。Windows だけの所は飛ばします）" % version())
    results = []

    def check(name, fn):
        try:
            note = fn()
            results.append(True)
            print("○ %s%s" % (name, ("（%s）" % note) if note else ""))
        except Exception as e:
            results.append(False)
            print("× %s（%s）" % (name, e))

    check("照合（末尾の行）", lambda: verify_self(THIS))

    def reading():
        m, e = parse_map(MAP_TEMPLATE)
        assert not m and not e, "ひな形に効く行がある"
        sample = "戻る = F8\n進む = Ctrl+Shift+P  # 説明\nホイール左 = Alt+Left\n中ボタン F2\nホイール右 = Ctrl+Nope\n"
        m, e = parse_map(sample)
        assert set(m) == {"back", "forward", "tilt_left"}, m
        assert [n for n, _ in e] == [4, 5], e
        return "ひな形は0件・例は3件読めて、書き間違い2行（4・5行目）を見分けた"
    check("割り当ての読み取り", reading)

    def judging():
        r = Router()
        r.active = True
        r.mapping = parse_map("戻る = F8\n")[0]
        assert r.judge(WM_XBUTTONDOWN, 1 << 16, 0, 0, 0) == (True, ("back", (0x77,)), None)
        assert r.judge(WM_XBUTTONUP, 1 << 16, 0, 0, 0) == (True, None, None)
        assert r.judge(WM_XBUTTONDOWN, 2 << 16, 0, 0, 0) == (False, None, None)
        assert r.judge(WM_XBUTTONDOWN, 1 << 16, LLMHF_INJECTED, 0, 0) == (False, None, None)
        assert r.judge(WM_XBUTTONDOWN, 1 << 16, 0, MARK, 0) == (False, None, None)
        return "戻る=止めてF8を送る・割り当てなし=通す・作られた合図=通す"
    check("届いた合図の判定", judging)

    def ball():
        r = Router()
        r.active = True
        r.mapping, r.distance, e = parse_all("戻る = F8\n戻る+上 = Ctrl+C\n進む＋右 = F9\n動かす距離 = 60\n戻る+斜め = F7\n")
        assert r.distance == 60 and [n for n, _ in e] == [5], (r.distance, e)
        assert r.judge(WM_XBUTTONDOWN, 1 << 16, 0, 0, 0, (500, 500)) == (True, None, None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 0, (500, 470)) == (True, None, None)      # 止める。届く位置は止まった所＋今回の動き
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 0, (505, 469)) == (True, (("back", "up"), (0x11, 0x43)), None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 0, (500, 300)) == (True, None, None)      # 送った後も離すまで止める
        assert r.judge(WM_XBUTTONUP, 1 << 16, 0, 0, 0) == (True, None, None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 0, (500, 300)) == (False, None, None)     # 離したら通す
        r.judge(WM_XBUTTONDOWN, 1 << 16, 0, 0, 0, (0, 0))
        assert r.judge(WM_XBUTTONUP, 1 << 16, 0, 0, 0) == (True, ("back", (0x77,)), None)
        r.judge(WM_XBUTTONDOWN, 2 << 16, 0, 0, 0, (0, 0))
        assert r.judge(WM_XBUTTONUP, 2 << 16, 0, 0, 0) == (True, ("forward", None), None)
        return "戻る+上=1回だけCtrl+C・動かさず離す=F8・単独の割り当てなし=1回押しを送り直す・押している間はカーソルを止める"
    check("押しながらボールを動かす判定", ball)

    def hold_limit():
        r = Router()
        r.active = True
        r.mapping = parse_map("戻る+上 = Ctrl+C\n中ボタン = F8\n")[0]
        assert r.judge(WM_XBUTTONDOWN, 1 << 16, 0, 0, 10.0, (500, 500)) == (True, None, None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 10.0 + HOLD_SEC, (500, 499)) == (True, None, None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 10.01 + HOLD_SEC, (500, 300)) == (False, None, None)   # 離した合図が来なくても
        assert r.press == {}
        assert r.judge(WM_MBUTTONDOWN, 0, 0, 0, 20.0, (0, 0)) == (True, ("middle", (0x77,)), None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 20.0, (0, 300)) == (False, None, None)    # 向きの無いボタンでは止めない
        r.mapping, _, r.freeze, e = parse_full("戻る+上 = Ctrl+C\nカーソル = 動かす\n")
        assert r.freeze is False and not e, e
        r.judge(WM_XBUTTONDOWN, 1 << 16, 0, 0, 30.0, (500, 500))
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 30.0, (500, 400)) == (False, (("back", "up"), (0x11, 0x43)), None)
        return "止めるのは押してから%g秒まで・その後は通してキーも送らない・中ボタン=F8では止めない・「カーソル = 動かす」で止めない" % HOLD_SEC
    check("カーソルを止める長さ", hold_limit)

    def tilting():
        right, up = 120 << 16, (("tilt_right", "up"), (0x11, 0x43))
        r, late = Router(), []
        r.active, r.emit = True, late.append
        r.mapping, _, _, e = parse_full("ホイール右 = Ctrl+Tab\nホイール右+上 = Ctrl+C\nホイール左 = F9\n")
        assert not e, e
        assert r.judge(WM_MOUSEHWHEEL, right, 0, 0, 10.0, (500, 500)) == (True, None, None)     # 合図は1回だけ
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 10.3, (500, 459)) == (True, up, None)
        assert r.judge(WM_MOUSEMOVE, 0, 0, 0, 10.6, (500, 459)) == (False, None, None) and not late
        r.judge(WM_MOUSEHWHEEL, right, 0, 0, 20.0, (500, 500))
        assert r.late(lambda: 20.4) is None and r.late(lambda: 20.6) == ("tilt_right", (0x11, 0x09))
        assert r.late(lambda: 20.7) is None
        now = 30.0
        while now < 36:                                                 # 倒しっぱなし。止まるのは3秒まで
            assert r.judge(WM_MOUSEHWHEEL, right, 0, 0, now, (500, 500)) == (True, None, None)
            assert r.judge(WM_MOUSEMOVE, 0, 0, 0, now, (500, 500)) == (now <= 30.0 + HOLD_SEC, None, None)
            now += 0.125
        assert r.judge(WM_MOUSEHWHEEL, -120 << 16 & 0xFFFFFFFF, 0, 0, now, (0, 0)) == (True, ("tilt_left", (0x78,)), None)
        assert not late, late
        return "ホイール右+上=合図が1回でもCtrl+C・動かさず戻す=%g秒後に1回だけCtrl+Tab・倒しっぱなしでも止めるのは%g秒まで・向きの無いホイール左=すぐ送る" % (
            TILT_END_SEC, HOLD_SEC)
    check("ホイールを倒しながらボールを動かす判定", tilting)

    def watching():
        api = ShamApi()
        import tempfile
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "mouse_map.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("戻る = F8\n")
        c = Control(api, path)
        try:
            assert c.load() is None and c.watch.running(), "入れられない"
            assert c.watch.proc(0, WM_XBUTTONDOWN, (1 << 16, 0, 0)) == 1
            assert c.watch.proc(0, WM_XBUTTONDOWN, None) == 0, "例外の時に通さない"
            for _ in range(50):
                if api.sent:
                    break
                time.sleep(0.02)
            assert api.sent == [(0x77,)], api.sent
            c.set_on(False)
            assert api.unhooked == 1 and not c.watch.running(), "切で外れない"
        finally:
            c.close()
            os.remove(path)
            os.rmdir(folder)
        return "入で入れ・戻るでF8を送り・例外は通し・切で外した"
    check("見張りの出し入れ（ふりの部品）", watching)

    def sizes():
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return "64bit でないので大きさは見ない"
        got = (ctypes.sizeof(MSLLHOOKSTRUCT), ctypes.sizeof(INPUT), ctypes.sizeof(KEYBDINPUT), ctypes.sizeof(MOUSEINPUT))
        assert got == (32, 40, 24, 32), got
        return "MSLLHOOKSTRUCT 32・INPUT 40・KEYBDINPUT 24・MOUSEINPUT 32 バイト（64bit の Windows と同じ）"
    check("構造体の大きさ", sizes)

    def window_parts():
        import tkinter  # noqa: F401
        return "tkinter を読み込めた"
    check("窓の部品", window_parts)
    for skip in ("マウスの見張り（WH_MOUSE_LL）", "キーを送る（SendInput）", "窓が前のアプリからカーソルを奪わない作り",
                 "起動の印（デスクトップ）"):
        print("− 飛ばした: %s — Windows だけ" % skip)
    print("結果: %s" % ("全部○" if all(results) else "× があります"))
    return 0 if all(results) else 1


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="マウスのボタンにキーを割り当てる小さな窓")
    ap.add_argument("--mac-dry-run", action="store_true", help="Windows だけの所を飛ばして、読み取りと判定を試す")
    a = ap.parse_args()
    if a.mac_dry_run:
        return dry_run()
    here = os.path.dirname(THIS)
    if os.path.basename(here).lower() == "mouse" and os.path.basename(os.path.dirname(here)).lower() == "tools":
        return window_main(Place(here))
    return setup_main(os.path.dirname(here) if os.path.basename(here).lower() == "_inbox" else os.getcwd())


if __name__ == "__main__":
    code = main()
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.flush()
    os._exit(code or 0)
# sha256: 173caa804e385b6d4349548c9272608fd7ac3512c21035f2fac7f07a5964c799
