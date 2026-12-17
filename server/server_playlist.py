"""WAV 轮播 HTTP 服务（ESP32 A2DP 音频源）。

- GET /audio.wav : 按顺序从 music/ 取下一首，转换成 12 kHz/16bit/单声道 WAV 返回。
                   ESP32 播完会重新请求，从而自然切到下一首。
- GET /control?cmd=prev|next|index&idx=N : 上一首/下一首/跳到指定曲目。
                   ESP32 按键切歌时调用，服务端只改索引；当前正在下载的一首
                   由 ESP32 侧主动丢弃并重新拉流。
- GET /health    : 返回当前曲目列表与轮播索引。
- GET /list      : 返回曲目列表 JSON。

转换结果缓存在 music_cache/，避免每次请求重复转码。
只依赖 Python 标准库 + 外部 ffmpeg。
"""

import json
import os
import subprocess
import threading
import time
import socket
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MUSIC_DIR = ROOT / "music"
CACHE_DIR = ROOT / "music_cache"
REC_DIR = ROOT / "rec"
FFMPEG = r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"
TARGET_RATE = 12000
TARGET_CH = 1

# UDP 原始 PCM 流：绕开 WiFi+BT 共存下 TCP 每约 30s 一次的 300~500ms 重传停顿。
# 设备向 UDP_REG_PORT 发 REG，服务端记住来源地址后向其推 12k/16bit/mono 裸 PCM。
UDP_STREAM_PORT = 8124     # 保留：设备也可绑定此端口（当前用临时端口）
UDP_REG_PORT = 8125
UDP_PAYLOAD = 1024         # 每包 512 个采样 ≈ 42.7ms
UDP_PACE = 0.040           # 1024B/40ms = 25.6KB/s > 24KB/s 源速率

_index_lock = threading.Lock()
_play_index = 0


def source_tracks():
    """按文件名排序返回 music/ 下的 WAV 列表。"""
    return sorted(MUSIC_DIR.glob("*.wav"))


def ensure_converted(src: Path) -> Path:
    """把源 WAV 转成 16 kHz/单声道/16bit，返回缓存文件路径。"""
    CACHE_DIR.mkdir(exist_ok=True)
    dst = CACHE_DIR / (src.stem + "_12k.wav")
    if dst.exists() and dst.stat().st_size > 44:
        return dst
    tmp = CACHE_DIR / (src.stem + "_12k.tmp.wav")
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-ar", str(TARGET_RATE), "-ac", str(TARGET_CH), "-c:a", "pcm_s16le",
        "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact",
        str(tmp),
    ]
    subprocess.run(cmd, check=True)
    os.replace(tmp, dst)
    print("[convert] %s -> %s (%d bytes)" % (src.name, dst.name, dst.stat().st_size))
    return dst


def next_track():
    """取当前索引对应的已转换缓存文件，返回 (显示名, 路径)。

    索引不再随请求自增：播放推进/切歌统一由 /control 显式驱动，
    这样上一首/下一首与连续切歌的语义都明确、可累计。 """
    tracks = source_tracks()
    if not tracks:
        return None, None
    global _play_index
    with _index_lock:
        src = tracks[_play_index % len(tracks)]
    cached = ensure_converted(src)
    return src.name, cached


def wav_data_offset(wav: bytes) -> int:
    """跳过 RIFF/WAVE chunk 找到 data 负载起点；异常时退化为 44。"""
    if len(wav) < 12 or wav[:4] != b'RIFF' or wav[8:12] != b'WAVE':
        return 44
    pos = 12
    while pos + 8 <= len(wav):
        cid = wav[pos:pos + 4]
        size = struct.unpack('<I', wav[pos + 4:pos + 8])[0]
        if cid == b'data':
            return pos + 8
        pos += 8 + size + (size & 1)
    return 44


def udp_stream_worker():
    """UDP 原始 PCM 推流线程。收到设备 REG 后开始发送；/control 改索引后自动切曲。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(('0.0.0.0', UDP_REG_PORT))
    sock.setblocking(False)   # 不能阻塞等 REG，否则每包都要等 0.5s，速率掉到 2 包/秒
    peer = None
    cur_index = None
    pcm = b''
    pos = 0
    seq = 0
    next_t = time.perf_counter()
    # 绝对时间调度：每包严格对齐 next_t，落后就立即补发（可连续多发追赶），
    # 绝不因 sleep 精度或偶发卡顿而永久降速。实测旧逻辑会随运行时间从 26KB/s
    # 衰减到 10KB/s，导致设备 ring 周期性抽空、播放越来越卡。
    stat_t = time.perf_counter()
    stat_n = 0
    idx = None

    while True:
        # 1) 尽量清空 REG（可能有多个）；非阻塞无数据是正常的，不能跳过发包。
        while True:
            try:
                data, addr = sock.recvfrom(64)
                if data.startswith(b'REG') and addr != peer:
                    print('[udp] register from %s:%d' % (addr[0], addr[1]), flush=True)
                    peer = addr
                    cur_index = None   # 重新注册后从当前曲目开头开始
            except (BlockingIOError, socket.timeout):
                break
            except OSError:
                break

        if peer is None:
            time.sleep(0.02)
            continue

        # 2) 曲目切换/播完：只在切曲时读一次文件，不在每包循环里扫描目录。
        if idx != cur_index or pos >= len(pcm):
            tracks = source_tracks()
            if not tracks:
                time.sleep(0.2)
                continue
            with _index_lock:
                idx = _play_index % len(tracks)
            name, cached = next_track()
            if cached is None:
                time.sleep(0.2)
                continue
            wav = cached.read_bytes()
            pcm = wav[wav_data_offset(wav):]
            pos = 0
            cur_index = idx
            seq = 0
            print('[udp] stream %s (%d bytes)' % (name, len(pcm)), flush=True)

        # 3) 发一包。
        chunk = pcm[pos:pos + UDP_PAYLOAD]
        sock.sendto(struct.pack('>I', seq) + chunk, peer)
        seq = (seq + 1) & 0xFFFFFFFF
        pos += len(chunk)
        stat_n += 1

        # 4) 每秒打印实际发包速率，便于核对恒定 25 包/秒。
        now = time.perf_counter()
        if now - stat_t >= 1.0:
            print('[udp] rate %d pkt/s (%d B/s)' % (stat_n, stat_n * UDP_PAYLOAD), flush=True)
            stat_t = now
            stat_n = 0

        # 5) 绝对节拍：对齐到下一个 40ms 网格。落后超过 5 个包则重新对齐，
        #    避免长时间落后时疯狂补发；正常情况下保证恒定 25 包/秒。
        next_t += UDP_PACE
        now = time.perf_counter()
        if next_t < now - UDP_PACE * 5:
            next_t = now + UDP_PACE
        delay = next_t - now
        if delay > 0:
            time.sleep(delay)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[http] " + fmt % args)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, length):
        """按 Content-Length 读取请求体，返回 bytes。"""
        buf = bytearray()
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(8192, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            remaining -= len(chunk)
        return bytes(buf)

    def do_POST(self):
        """接收 ESP32 上传的录音。

        - /upload        : 单段完整 WAV（旧接口，兼容保留）
        - /upload_stream : 分段流式上传，边录边发，支持任意时长
            头: X-Rec-Id(一次录音唯一), X-Rec-Seq(段序号), X-Rec-Final(1=最后一段),
                X-Sample-Rate(采样率, 仅 final 段需要), X-Name(文件名前缀)
            body: 纯 PCM data（无 WAV 头）。服务端第一段建临时文件写 PCM，
                  后续追加；收到 final 段后加 44 字节 WAV 头并改名落盘。
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "bad Content-Length"})
            return
        if length < 0 or length > 64 * 1024 * 1024:
            self._send_json(400, {"error": "bad length"})
            return

        if self.path == "/upload":
            if length <= 0:
                self._send_json(400, {"error": "bad length"})
                return
            REC_DIR.mkdir(exist_ok=True)
            ts = __import__("time").strftime("%Y%m%d_%H%M%S")
            name = self.headers.get("X-Name", "rec").replace("/", "_").replace("\\", "_")
            out = REC_DIR / ("%s_%s.wav" % (ts, name))
            data = self._read_body(length)
            out.write_bytes(data)
            print("[upload] %s (%d bytes)" % (out.name, out.stat().st_size))
            self._send_json(200, {"status": "ok", "file": out.name, "bytes": length})
            return

        if self.path == "/upload_stream":
            rec_id = "".join(c for c in self.headers.get("X-Rec-Id", "x")
                             if c.isalnum() or c in "-_")[:40]
            final = self.headers.get("X-Rec-Final", "0") == "1"
            try:
                rate = int(self.headers.get("X-Sample-Rate", "8000"))
            except ValueError:
                rate = 8000
            REC_DIR.mkdir(exist_ok=True)
            tmp = REC_DIR / (".%s.pcm" % rec_id)
            # 第一段用 ab（不存在则建），后续追加；空 body 的 final 段也OK
            with tmp.open("ab") as f:
                if length > 0:
                    f.write(self._read_body(length))
            if not final:
                self._send_json(200, {"status": "ok", "seg": "append", "bytes": length})
                return
            # 最后一段：加 WAV 头 -> 正式文件
            pcm = tmp.read_bytes()
            pcm_bytes = len(pcm)
            hdr = bytearray(44)
            hdr[0:4] = b"RIFF"
            riff = 36 + pcm_bytes
            hdr[4:8] = riff.to_bytes(4, "little")
            hdr[8:12] = b"WAVE"
            hdr[12:16] = b"fmt "
            hdr[16:20] = (16).to_bytes(4, "little")
            hdr[20:22] = (1).to_bytes(2, "little")      # PCM
            hdr[22:24] = (1).to_bytes(2, "little")      # mono
            hdr[24:28] = rate.to_bytes(4, "little")
            br = rate * 1 * 16 // 8
            hdr[28:32] = br.to_bytes(4, "little")
            hdr[32:34] = (2).to_bytes(2, "little")      # block align
            hdr[34:36] = (16).to_bytes(2, "little")
            hdr[36:40] = b"data"
            hdr[40:44] = pcm_bytes.to_bytes(4, "little")
            name = self.headers.get("X-Name", "headset_mic").replace("/", "_").replace("\\", "_")
            ts = __import__("time").strftime("%Y%m%d_%H%M%S")
            out = REC_DIR / ("%s_%s.wav" % (ts, name))
            out.write_bytes(bytes(hdr) + pcm)
            tmp.unlink(missing_ok=True)
            print("[upload_stream] %s (%d bytes pcm, rate=%d, %.2fs)" %
                  (out.name, pcm_bytes, rate, pcm_bytes / 2 / rate))
            self._send_json(200, {"status": "ok", "file": out.name,
                                  "bytes": pcm_bytes, "rate": rate})
            return

        self._send_json(404, {"error": "not found"})

    def do_GET(self):
        global _play_index
        if self.path == "/health":
            tracks = source_tracks()
            self._send_json(200, {
                "status": "ok",
                "tracks": [p.name for p in tracks],
                "index": _play_index % max(1, len(tracks)),
                "next_index": _play_index % max(1, len(tracks)),
                "target_rate": TARGET_RATE,
            })
            return
        if self.path.startswith("/control"):
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            cmd = qs.get("cmd", ["next"])[0]
            tracks = source_tracks()
            n = len(tracks)
            with _index_lock:
                if cmd == "prev":
                    _play_index -= 1
                elif cmd == "index":
                    try:
                        _play_index = int(qs.get("idx", ["0"])[0])
                    except ValueError:
                        pass
                else:  # next（默认）
                    _play_index += 1
                if n:
                    _play_index %= n
                cur = _play_index
            name = tracks[cur].name if n else None
            print("[control] cmd=%s -> index=%d (%s)" % (cmd, cur, name))
            self._send_json(200, {"status": "ok", "index": cur, "name": name})
            return
        if self.path == "/list":
            self._send_json(200, {"tracks": [p.name for p in source_tracks()]})
            return
        if not (self.path == "/audio.wav" or self.path.startswith("/audio.wav?")):
            self._send_json(404, {"error": "not found"})
            return

        # ?cmd=next: 在同一条 GET 里先推进索引再返回音频，省掉设备端
        # 另发一次 /control POST 的往返（切曲时空档会直接听成停顿）。
        if self.path.startswith("/audio.wav?"):
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            if qs.get("cmd", [""])[0] == "next":
                tracks = source_tracks()
                with _index_lock:
                    if tracks:
                        _play_index = (_play_index + 1) % len(tracks)
                print("[play] auto-advance -> index=%d" % _play_index)

        name, cached = next_track()
        if cached is None:
            self._send_json(404, {"error": "music dir empty"})
            return

        data = cached.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Track", name.encode("utf-8").decode("latin-1", "replace"))
        self.end_headers()
        # 一次性发送整首 WAV（V2.0 黄金版行为）。之前加的 pacing sleep 让
        # 一首歌要 19 秒才发完，设备分步 read 超时 abort 后反复重连，
        # 最终连接耗尽（Failed to open a new connection: 32774）。去掉。
        self.wfile.write(data)
        print("[play] %s" % name)


def main():
    CACHE_DIR.mkdir(exist_ok=True)
    if not source_tracks():
        print("WARNING: music/ 下没有 WAV 文件")
    # TCP 版（V2.0）：不启动 UDP 推流线程，纯 HTTP 拉流。
    server = ThreadingHTTPServer(("192.168.31.77", 8123), Handler)
    print("playlist server on http://192.168.31.77:8123/audio.wav")
    print("music dir:", MUSIC_DIR)
    print("cache dir:", CACHE_DIR)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
