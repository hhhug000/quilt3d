"""Printer camera relay.

Bambu printers expose their camera two ways in LAN mode:

* A1, A1 mini, P1P, P1S: a JPEG stream over TLS on port 6000 (simple binary protocol).
* X1, X1E, H2D, H2S, P2S: RTSPS on port 322. Needs "LAN Mode Liveview" switched on
  in the printer's settings, and ffmpeg installed here to turn it into JPEGs.

Each printer gets one upstream connection, started when the first viewer arrives
and stopped shortly after the last one leaves. Frames are fanned out to every viewer.
"""

import logging
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time

log = logging.getLogger(__name__)

JPEG_STREAM_MODELS = {"C11", "C12", "N1", "N2S"}   # P1P, P1S, A1 mini, A1
IDLE_STOP_SECONDS = 15


def _insecure_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def kind_for(model: str) -> str | None:
    """'jpeg', 'rtsp', or None if we don't know the model."""
    if model in JPEG_STREAM_MODELS:
        return "jpeg"
    if model:
        return "rtsp"
    return None


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


class Camera:
    def __init__(self, ip: str, access_code: str, kind: str):
        self.ip, self.access_code, self.kind = ip, access_code, kind
        self.frame: bytes | None = None
        self.frame_time = 0.0
        self.error = ""
        self._last_wanted = 0.0
        self._running = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._cond = threading.Condition()

    # ---- viewer side ------------------------------------------------------

    def want(self):
        """Called while someone is watching. Starts the upstream if needed."""
        self._last_wanted = time.time()
        with self._lock:
            if not self._running:
                self._running = True
                self._stop.clear()
                target = self._run_jpeg if self.kind == "jpeg" else self._run_rtsp
                threading.Thread(target=self._supervise, args=(target,), daemon=True,
                                 name=f"camera-{self.ip}").start()

    def wait_frame(self, after: float, timeout: float = 5.0) -> tuple[bytes | None, float]:
        with self._cond:
            self._cond.wait_for(lambda: self.frame_time > after, timeout)
            return self.frame, self.frame_time

    def live(self) -> bool:
        return self.frame is not None and time.time() - self.frame_time < 10

    def close(self):
        self._stop.set()

    # ---- upstream ---------------------------------------------------------

    def _idle(self) -> bool:
        return self._stop.is_set() or time.time() - self._last_wanted > IDLE_STOP_SECONDS

    def _publish(self, jpeg: bytes):
        with self._cond:
            self.frame = jpeg
            self.frame_time = time.time()
            self.error = ""
            self._cond.notify_all()

    def _supervise(self, target):
        try:
            while not self._idle():
                try:
                    target()
                except Exception as e:  # network errors, bad auth, printer asleep...
                    self.error = str(e) or e.__class__.__name__
                    log.info("camera %s: %s", self.ip, self.error)
                if not self._idle():
                    self._stop.wait(5)  # back off before reconnecting
        finally:
            with self._lock:
                self._running = False

    def _run_jpeg(self):
        """A1/P1 protocol: 80-byte auth packet, then [16-byte header][JPEG] frames."""
        auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0)
        auth += b"bblp".ljust(32, b"\0") + self.access_code.encode().ljust(32, b"\0")
        try:
            raw = socket.create_connection((self.ip, 6000), timeout=10)
        except OSError as e:
            raise ConnectionError(f"Can't reach the camera on port 6000 ({e.__class__.__name__})") from e
        with _insecure_ctx().wrap_socket(raw, server_hostname=self.ip) as s:
            s.sendall(auth)
            while not self._idle():
                header = _recv_exact(s, 16)
                size = struct.unpack_from("<I", header)[0]
                if not 0 < size < 10_000_000:
                    raise ConnectionError(f"bad frame size {size}")
                data = _recv_exact(s, size)
                if data[:2] == b"\xff\xd8":
                    self._publish(data)

    def _run_rtsp(self):
        if not ffmpeg_available():
            raise RuntimeError("ffmpeg isn't installed, so this printer's camera can't be shown")
        relay = _TLSRelay(self.ip, 322)
        url = f"rtsp://bblp:{self.access_code}@127.0.0.1:{relay.port}/streaming/live/1"
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", url,
               "-an", "-vf", "fps=5,scale=960:-2", "-q:v", "7", "-f", "mjpeg", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            buf = b""
            while not self._idle():
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    start = buf.find(b"\xff\xd8")
                    end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                    if end < 0:
                        break
                    self._publish(buf[start:end + 2])
                    buf = buf[end + 2:]
                if len(buf) > 4_000_000:
                    buf = b""
        finally:
            proc.terminate()
            relay.close()
            try:
                err = proc.communicate(timeout=3)[1].decode(errors="replace").strip()
            except subprocess.TimeoutExpired:
                proc.kill()
                err = ""
        if self._idle():
            return
        if relay.error:
            raise ConnectionError(relay.error + ". Is LAN Mode Liveview on?")
        if "401" in err or "Unauthorized" in err:
            raise ConnectionError("The printer refused the access code. It changes when LAN mode is toggled, so re-enter it in admin")
        if err:
            raise ConnectionError(err.splitlines()[-1][:200] + ". Is LAN Mode Liveview on?")
        raise ConnectionError("The camera stream ended")


def _recv_exact(s, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("camera connection closed")
        buf += chunk
    return bytes(buf)


class _TLSRelay:
    """Local plain-TCP port forwarding to the printer over TLS without checking its
    self-signed certificate, which many ffmpeg builds refuse for rtsps://."""

    def __init__(self, host: str, port: int):
        self.host, self.remote_port = host, port
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(2)
        self.port = self.sock.getsockname()[1]
        self._closed = False
        self.error = ""
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._closed = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept(self):
        while not self._closed:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client):
        try:
            raw = socket.create_connection((self.host, self.remote_port), timeout=10)
            remote = _insecure_ctx().wrap_socket(raw, server_hostname=self.host)
            remote.settimeout(None)
        except OSError as e:
            log.info("camera relay can't reach %s: %s", self.host, e)
            self.error = f"Can't reach the camera on port {self.remote_port} ({e.__class__.__name__})"
            client.close()
            return
        threading.Thread(target=_pipe, args=(remote, client), daemon=True).start()
        _pipe(client, remote)


def _pipe(src, dst):
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass
