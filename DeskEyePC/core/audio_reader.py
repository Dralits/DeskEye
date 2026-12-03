"""
core/audio_reader.py
--------------------
Lector del micrófono del móvil (`GET /audio`). Ver AudioStreamer.kt en la app:

    "DEA1"
    u32 frecuencia | u16 canales | u16 bits por muestra        (una vez)
    paquetes: u32 longitud | u8 flags (4 = latido) | u16 reservado | i64 µs | PCM LE

Entrega los bloques PCM (int16) a `on_audio` y el formato a `on_format`.
Comparte con el vídeo la reconexión, el endpoint (Wi-Fi o USB) y los estados.
"""

import struct
from typing import Callable, Optional

import numpy as np

from core.endpoint import Endpoint
from core.socket_stream import SocketStreamReader, StreamProtocolError


class AudioReader(SocketStreamReader):
    PATH = "/audio"
    MAGIC = b"DEA1"
    _FORMAT = struct.Struct(">IHH")      # frecuencia, canales, bits
    _HEADER = struct.Struct(">IBHq")     # longitud, flags, reservado, µs
    FLAG_HEARTBEAT = 4
    MAX_PACKET_BYTES = 1024 * 1024

    NOT_FOUND_MESSAGE = (
        "This version of the phone app doesn't support the microphone. Update the app."
    )

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        super().__init__(endpoint, timeout)
        #: (samples int16 de forma (n, canales))
        self.on_audio: Optional[Callable[[np.ndarray], None]] = None
        #: (frecuencia, canales), al conectar
        self.on_format: Optional[Callable[[int, int], None]] = None

    def _stream_loop(self):
        opened = self._open()
        if opened is None:
            return
        sock, stream = opened
        try:
            if self._read_exact(stream, len(self.MAGIC)) != self.MAGIC:
                raise StreamProtocolError("Unexpected data from the phone (not a DeskEye audio stream).")
            rate, channels, bits = self._FORMAT.unpack(self._read_exact(stream, self._FORMAT.size))
            if bits != 16 or channels not in (1, 2) or not 8000 <= rate <= 192000:
                raise StreamProtocolError(f"Unsupported audio format ({rate} Hz, {channels} ch, {bits} bit).")

            self._on_connected()
            if self.on_format:
                self.on_format(rate, channels)

            header = self._HEADER
            while not self._stop_event.is_set():
                length, flags, _reserved, _pts = header.unpack(self._read_exact(stream, header.size))
                if length > self.MAX_PACKET_BYTES:
                    raise StreamProtocolError(f"Corrupt audio stream (packet of {length} bytes).")
                if length == 0 or flags & self.FLAG_HEARTBEAT:
                    continue
                pcm = self._read_exact(stream, length)
                samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels)
                if self.on_audio:
                    self.on_audio(samples)
        finally:
            self._close(sock, stream)
