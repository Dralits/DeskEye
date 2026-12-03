"""
core/stream_reader.py
---------------------
Base común de los lectores de vídeo (MJPEG y H.264): hilo propio, reconexión
con backoff exponencial, rotación de los frames, métricas de FPS y callbacks.

Las subclases solo implementan `_stream_loop()` (conectar y leer hasta que se
corte) y, si pueden, `_abort()` (desbloquear la lectura al parar).
"""

import collections
import logging
import socket
import threading
import time
from typing import Callable, Optional, Tuple

import cv2
import numpy as np

from core.endpoint import Endpoint, EndpointError

log = logging.getLogger(__name__)


class StreamReader:
    MAX_RETRY_DELAY = 8.0

    # Grados horarios (los que manda Android) -> código de cv2.rotate
    _ROTATIONS = {
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }

    #: Ruta HTTP del stream en el móvil (la define cada subclase)
    PATH = "/"

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        self.endpoint = endpoint
        self.timeout = timeout

        # Callback invocado con (frame_bgr: np.ndarray, fps: float, front_camera: bool).
        # front_camera: el frame viene de la cámara frontal del móvil. La imagen va SIN
        # espejo (es lo que debe recibir la cámara virtual); sirve para mostrar la
        # previsualización en espejo, como hacen el móvil, Teams o Zoom.
        self.on_frame: Optional[Callable[[np.ndarray, float, bool], None]] = None
        # Callback invocado cuando cambia el estado de conexión
        self.on_status: Optional[Callable[[str], None]] = None
        # Callback invocado cuando ocurre un error
        self.on_error: Optional[Callable[[str], None]] = None

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._retry_delay = 1.0

        # Métricas internas de FPS
        self._fps_buffer: collections.deque = collections.deque(maxlen=30)
        self._last_frame_time: float = 0.0

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    @property
    def url(self) -> str:
        """Descripción legible del origen (para la UI)."""
        return f"{self.endpoint.describe()}{self.PATH}"

    def start(self):
        """Arranca el hilo lector. Idempotente si ya está en marcha."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=type(self).__name__
        )
        self._thread.start()

    def stop(self, wait: bool = True):
        """
        Señaliza el hilo para que pare. Con wait=True (por defecto) espera a que
        termine (máx. 3 s); con wait=False solo lo señaliza y vuelve al instante
        (una llamada posterior a stop() hace el join).
        """
        self._stop_event.set()
        self._abort()
        if wait and self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    # ------------------------------------------------------------------
    # Para las subclases
    # ------------------------------------------------------------------

    def _stream_loop(self):
        """Conecta y lee hasta que se corte o se pida parar."""
        raise NotImplementedError

    def _abort(self):
        """Desbloquea una lectura en curso (opcional)."""

    def _resolve(self) -> Tuple[str, int]:
        return self.endpoint.resolve()

    def _on_connected(self):
        self._retry_delay = 1.0   # conexión establecida: reiniciar backoff
        self._notify_status("Connected")

    def _describe_error(self, exc: Exception) -> Tuple[str, str, bool]:
        """(mensaje, estado, ¿es inesperado?) para una excepción de _stream_loop."""
        retry = f"Retrying in {self._retry_delay:.0f}s…"
        if isinstance(exc, EndpointError):
            return f"{exc} {retry}", "Without connection", False
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return f"Timeout. {retry}", "Timeout", False
        if isinstance(exc, EOFError):
            return f"Stream closed by the phone. {retry}", "Reconnecting", False
        if isinstance(exc, OSError):
            return f"It's not reachable {self.url}. {retry}", "Without connection", False
        return f"Unexpected error: {exc}", "Error", True

    def _emit(self, frame: np.ndarray, rotation: int = 0, front_camera: bool = False):
        """Orienta el frame y lo entrega al callback."""
        # El móvil manda la imagen sin rotar; se orienta aquí (devuelve un array
        # nuevo). Cada frame es un array recién creado, así que el receptor
        # puede guardarlo sin hacer .copy().
        rot_code = self._ROTATIONS.get(rotation % 360)
        if rot_code is not None:
            frame = cv2.rotate(frame, rot_code)

        now = time.monotonic()
        fps = self._compute_fps(now)
        self._last_frame_time = now

        if self.on_frame:
            try:
                self.on_frame(frame, fps, front_camera)
            except Exception:
                log.exception("Excepción en callback on_frame")

    # ------------------------------------------------------------------
    # Hilo principal
    # ------------------------------------------------------------------

    def _run(self):
        self._retry_delay = 1.0

        while not self._stop_event.is_set():
            try:
                self._notify_status("Connecting…")
                self._stream_loop()
                if self._stop_event.is_set():
                    break
                # El servidor cerró el stream limpiamente (sin excepción): reconectar.
                msg = f"Stream closed by the phone. Reconnecting in {self._retry_delay:.0f}s…"
                log.warning(msg)
                self._notify_error(msg)
                self._notify_status("Reconnecting")
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                msg, status, unexpected = self._describe_error(exc)
                if unexpected:
                    log.exception(msg)
                else:
                    log.warning(msg)
                self._notify_error(msg)
                self._notify_status(status)

            # Backoff exponencial (se reinicia a 1 s cada vez que se conecta)
            self._stop_event.wait(timeout=self._retry_delay)
            self._retry_delay = min(self._retry_delay * 2, self.MAX_RETRY_DELAY)

        self._notify_status("Disconnected")

    def _compute_fps(self, now: float) -> float:
        if self._last_frame_time > 0:
            self._fps_buffer.append(now - self._last_frame_time)
        if not self._fps_buffer:
            return 0.0
        avg_interval = sum(self._fps_buffer) / len(self._fps_buffer)
        return 1.0 / avg_interval if avg_interval > 0 else 0.0

    def _notify_status(self, msg: str):
        if self.on_status:
            try:
                self.on_status(msg)
            except Exception:
                pass

    def _notify_error(self, msg: str):
        if self.on_error:
            try:
                self.on_error(msg)
            except Exception:
                pass
