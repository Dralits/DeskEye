"""
core/mjpeg_reader.py
--------------------
Lector del stream MJPEG (multipart/x-mixed-replace) del móvil.
"""

import logging
from typing import Optional, Tuple

import cv2
import numpy as np
import requests

from core.endpoint import Endpoint
from core.stream_reader import StreamReader

log = logging.getLogger(__name__)


class MjpegReader(StreamReader):
    """
    Conecta al endpoint MJPEG del móvil (/stream) y entrega frames en tiempo real.
    Modo de compatibilidad: H264Reader gasta mucho menos ancho de banda y CPU.

    Uso:
        def on_frame(frame: np.ndarray, fps: float):
            ...

        reader = MjpegReader(WifiEndpoint("192.168.1.42", 4444))
        reader.on_frame = on_frame
        reader.start()
        ...
        reader.stop()
    """

    PATH = "/stream"

    BOUNDARY_MARKER = b"--"
    CONTENT_TYPE_JPEG = b"image/jpeg"

    CHUNK_SIZE = 16 * 1024
    MAX_HEADER_BYTES = 8 * 1024
    MAX_FRAME_BYTES = 16 * 1024 * 1024   # tope de cordura para Content-Length

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        super().__init__(endpoint, timeout)

    def _describe_error(self, exc: Exception) -> Tuple[str, str, bool]:
        retry = f"Retrying in {self._retry_delay:.0f}s…"
        if isinstance(exc, requests.exceptions.ConnectionError):
            return f"It's not reachable {self.url}. {retry}", "Without connection", False
        if isinstance(exc, requests.exceptions.Timeout):
            return f"Timeout. {retry}", "Timeout", False
        return super()._describe_error(exc)

    def _stream_loop(self):
        """Mantiene la conexión abierta y parsea el stream multipart."""
        host, port = self._resolve()
        url = f"http://{host}:{port}{self.PATH}"
        with requests.get(url, stream=True, timeout=self.timeout) as resp:
            resp.raise_for_status()
            self._on_connected()

            # Detectar el boundary del Content-Type
            # Ejemplo: multipart/x-mixed-replace; boundary=frameboundary
            content_type = resp.headers.get("Content-Type", "")
            boundary = self._parse_boundary(content_type)
            boundary_bytes = f"--{boundary}".encode() if boundary else b"--frameboundary"

            # bytearray: añadir y recortar no copia todo el buffer en cada chunk
            buf = bytearray()

            for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                if self._stop_event.is_set():
                    return
                if not chunk:
                    continue

                buf += chunk
                self._drain(buf, boundary_bytes)

    def _drain(self, buf: bytearray, boundary: bytes):
        """
        Extrae de `buf` todas las partes completas (cabeceras + JPEG) y emite
        cada frame. Deja en `buf` solo la parte que aún está incompleta.
        """
        while True:
            b = buf.find(boundary)
            if b == -1:
                # Sin boundary: conservar solo el final, por si llega partido.
                keep = len(boundary) - 1
                if len(buf) > keep:
                    del buf[:-keep]
                return

            hdr_start = b + len(boundary)
            hdr_end = buf.find(b"\r\n\r\n", hdr_start)
            if hdr_end == -1:
                if len(buf) - hdr_start > self.MAX_HEADER_BYTES:
                    del buf[:hdr_start]      # cabeceras absurdas: resincronizar
                elif b > 0:
                    del buf[:b]              # descartar basura anterior al boundary
                return

            length, rotation, front = self._parse_part_headers(bytes(buf[hdr_start:hdr_end]))
            body_start = hdr_end + 4

            if length is not None:
                if length <= 0 or length > self.MAX_FRAME_BYTES:
                    del buf[:hdr_start]      # cabecera corrupta: resincronizar
                    continue
                body_end = body_start + length
                if len(buf) < body_end:
                    if b > 0:
                        del buf[:b]
                    return                   # el JPEG aún no ha llegado entero
            else:
                # Servidor sin Content-Length: buscar el fin de JPEG (EOI: FF D9)
                eoi = buf.find(b"\xff\xd9", body_start)
                if eoi == -1:
                    if b > 0:
                        del buf[:b]
                    return
                body_end = eoi + 2

            jpeg_bytes = bytes(buf[body_start:body_end])
            del buf[:body_end]
            self._decode_and_emit(jpeg_bytes, rotation, front)

    @staticmethod
    def _parse_part_headers(raw: bytes):
        """
        Devuelve (content_length | None, rotation_degrees, front_camera) de las
        cabeceras de una parte. Un móvil antiguo no manda X-Front-Camera → False.
        """
        length: Optional[int] = None
        rotation = 0
        front = False
        for line in raw.split(b"\r\n"):
            key, sep, value = line.partition(b":")
            if not sep:
                continue
            key = key.strip().lower()
            value = value.strip()
            try:
                if key == b"content-length":
                    length = int(value)
                elif key == b"x-rotation":
                    rotation = int(value) % 360
                elif key == b"x-front-camera":
                    front = value == b"1"
            except ValueError:
                pass
        return length, rotation, front

    @staticmethod
    def _parse_boundary(content_type: str) -> Optional[str]:
        for part in content_type.split(";"):
            part = part.strip()
            if part.startswith("boundary="):
                return part[len("boundary="):]
        return None

    def _decode_and_emit(self, jpeg_bytes: bytes, rotation: int = 0, front: bool = False):
        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return
        self._emit(frame, rotation, front)
