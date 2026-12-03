"""
core/h264_reader.py
-------------------
Lector del stream H.264 del móvil (`GET /h264`), decodificado con PyAV (FFmpeg).

Protocolo (ver H264Streamer.kt en la app): tras la respuesta HTTP llega "DEH1"
y después paquetes con una cabecera fija de 15 bytes:

    u32 longitud | u8 flags | u16 rotación | i64 timestamp µs | payload H.264 Annex-B

flags: 1 = configuración (SPS/PPS), 2 = keyframe, 4 = latido (sin payload),
       8 = cámara frontal (solo para mostrar la previsualización en espejo).
"""

import logging
import struct

from core.endpoint import Endpoint
from core.socket_stream import SocketStreamReader, StreamProtocolError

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

__all__ = ["H264Reader", "StreamProtocolError", "AV_AVAILABLE"]


class H264Reader(SocketStreamReader):
    PATH = "/h264"
    MAGIC = b"DEH1"
    _HEADER = struct.Struct(">IBHq")     # 4 + 1 + 2 + 8 = 15 bytes

    FLAG_CONFIG = 1
    FLAG_KEYFRAME = 2
    FLAG_HEARTBEAT = 4
    FLAG_FRONT_CAMERA = 8

    MAX_PACKET_BYTES = 8 * 1024 * 1024   # tope de cordura

    NOT_FOUND_MESSAGE = (
        "This version of the phone app doesn't support H.264. "
        "Update the app or choose MJPEG."
    )

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        super().__init__(endpoint, timeout)

    @staticmethod
    def is_available() -> bool:
        return AV_AVAILABLE

    # ------------------------------------------------------------------

    def _stream_loop(self):
        if not AV_AVAILABLE:
            raise StreamProtocolError("PyAV is not installed (pip install av). Choose MJPEG.")

        opened = self._open()
        if opened is None:
            return
        sock, stream = opened
        try:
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
            self._close(sock, stream)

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
