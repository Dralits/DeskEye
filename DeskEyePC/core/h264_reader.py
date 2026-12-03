"""
core/h264_reader.py
-------------------
Lector del stream H.264 del móvil (`GET /h264`), decodificado con PyAV (FFmpeg).

Protocolo (ver H264Streamer.kt en la app): tras la respuesta HTTP llega "DEH1"
y después paquetes con una cabecera fija de 15 bytes:

    u32 longitud | u8 flags | u16 rotación | i64 timestamp µs | payload H.264 Annex-B

flags: 1 = configuración (SPS/PPS), 2 = keyframe, 4 = latido (sin payload),
       8 = cámara frontal (solo para mostrar la previsualización en espejo).

Se usa un socket directo en vez de `requests`: como cada paquete dice su
longitud, se lee exactamente lo necesario y cada frame se decodifica en cuanto
llega (con iter_content(16 KB) habría que esperar a juntar 16 KB).
"""

import logging
import socket
import struct
import threading
from typing import Optional

from core.endpoint import Endpoint
from core.stream_reader import StreamReader

log = logging.getLogger(__name__)

try:
    import av
    import av.codec.context
    AV_AVAILABLE = True
    _AV_ERROR = getattr(av, "FFmpegError", None) or getattr(av, "AVError", Exception)
except ImportError:  # pragma: no cover - depende del entorno
    av = None
    AV_AVAILABLE = False
    _AV_ERROR = Exception


class StreamProtocolError(Exception):
    """El móvil respondió algo que no es el stream esperado."""


class H264Reader(StreamReader):
    PATH = "/h264"
    MAGIC = b"DEH1"
    _HEADER = struct.Struct(">IBHq")     # 4 + 1 + 2 + 8 = 15 bytes

    FLAG_CONFIG = 1
    FLAG_KEYFRAME = 2
    FLAG_HEARTBEAT = 4
    FLAG_FRONT_CAMERA = 8

    MAX_PACKET_BYTES = 8 * 1024 * 1024   # tope de cordura
    MAX_HEADER_BYTES = 16 * 1024
    READ_BUFFER = 256 * 1024

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        super().__init__(endpoint, timeout)
        self._sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()

    @staticmethod
    def is_available() -> bool:
        return AV_AVAILABLE

    # ------------------------------------------------------------------

    def _abort(self):
        # Cerrar el socket desbloquea al instante la lectura del hilo lector
        # (si no, habría que esperar al timeout).
        with self._sock_lock:
            sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _describe_error(self, exc: Exception):
        if isinstance(exc, StreamProtocolError):
            return f"{exc}", "Error", False
        return super()._describe_error(exc)

    def _stream_loop(self):
        if not AV_AVAILABLE:
            raise StreamProtocolError("PyAV is not installed (pip install av). Choose MJPEG.")

        host, port = self._resolve()
        sock = socket.create_connection((host, port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self._sock_lock:
            self._sock = sock
        if self._stop_event.is_set():
            self._close_socket(sock)
            return

        stream = None
        try:
            sock.sendall(
                f"GET {self.PATH} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Connection: close\r\n\r\n".encode("ascii")
            )
            stream = sock.makefile("rb", buffering=self.READ_BUFFER)
            self._read_http_response(stream)
            if self._read_exact(stream, len(self.MAGIC)) != self.MAGIC:
                raise StreamProtocolError("Unexpected data from the phone (not a DeskEye H.264 stream).")

            self._on_connected()
            decoder = self._new_decoder()
            header = self._HEADER

            while not self._stop_event.is_set():
                length, flags, rotation, _pts = header.unpack(
                    self._read_exact(stream, header.size)
                )
                if length > self.MAX_PACKET_BYTES:
                    raise StreamProtocolError(f"Corrupt stream (packet of {length} bytes).")
                if length == 0 or flags & self.FLAG_HEARTBEAT:
                    continue
                payload = self._read_exact(stream, length)
                self._decode(decoder, payload, rotation, bool(flags & self.FLAG_FRONT_CAMERA))
        finally:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            self._close_socket(sock)

    # ------------------------------------------------------------------

    def _close_socket(self, sock: socket.socket):
        with self._sock_lock:
            if self._sock is sock:
                self._sock = None
        try:
            sock.close()
        except OSError:
            pass

    def _read_exact(self, stream, n: int) -> bytes:
        data = stream.read(n)   # BufferedReader: bloquea hasta n bytes o EOF
        if data is None or len(data) < n:
            raise EOFError("Stream closed by the phone")
        return data

    def _read_http_response(self, stream):
        status_line = stream.readline(self.MAX_HEADER_BYTES)
        if not status_line:
            raise EOFError("Stream closed by the phone")
        parts = status_line.split(None, 2)
        try:
            code = int(parts[1])
        except (IndexError, ValueError):
            raise StreamProtocolError("Invalid HTTP response from the phone.")

        total = len(status_line)
        content_length = 0
        while True:
            line = stream.readline(self.MAX_HEADER_BYTES)
            total += len(line)
            if not line:
                raise EOFError("Stream closed by the phone")
            if line in (b"\r\n", b"\n"):
                break
            if total > self.MAX_HEADER_BYTES:
                raise StreamProtocolError("HTTP headers too long.")
            key, _, value = line.partition(b":")
            if key.strip().lower() == b"content-length":
                try:
                    content_length = int(value.strip())
                except ValueError:
                    pass

        if code == 404:
            raise StreamProtocolError(
                "This version of the phone app doesn't support H.264. "
                "Update the app or choose MJPEG."
            )
        if code != 200:
            # p. ej. 503 si el móvil no pudo arrancar su codificador: mostrar su motivo
            body = stream.read(min(content_length, 500)) if content_length > 0 else b""
            reason = body.decode("utf-8", "replace").strip()
            raise StreamProtocolError(reason or f"The phone answered HTTP {code}.")

    @staticmethod
    def _new_decoder():
        ctx = av.CodecContext.create("h264", "r")
        # Sin cola de reordenación: cada frame sale en cuanto se decodifica
        # (el móvil no usa B-frames).
        try:
            ctx.flags |= av.codec.context.Flags.low_delay
        except Exception:
            pass
        # El multihilo por FRAMES añade (hilos - 1) frames de retardo; por slices no.
        try:
            ctx.thread_type = "SLICE"
        except Exception:
            pass
        return ctx

    def _decode(self, decoder, payload: bytes, rotation: int, front: bool = False):
        try:
            frames = decoder.decode(av.Packet(payload))
        except _AV_ERROR as exc:
            # Por TCP no hay pérdidas; si algo llega mal, el siguiente keyframe lo arregla.
            log.debug("H.264 decode error: %s", exc)
            return
        for frame in frames:
            self._emit(frame.to_ndarray(format="bgr24"), rotation, front)
