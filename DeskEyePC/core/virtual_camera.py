"""
core/virtual_camera.py
----------------------
Abstrae pyvirtualcam para exponer una API sencilla de start/stop/push_frame.

pyvirtualcam soporta distintos backends según el SO y el driver instalado;
este módulo usa el backend correcto para cada SO:

  Windows  →  'unitycapture' (Unity Capture, instalado automáticamente por el
                               wizard de configuración)

  Linux    →  'v4l2'          (v4l2loopback, instalado automáticamente)

  macOS    →  'obs'           (requiere instalación manual, ver wizard)

La resolución y el FPS de la cámara virtual pueden diferir del stream real.
Cada frame se ENCAJA en la resolución de la cámara virtual conservando su
proporción (bandas negras donde sobre), en vez de estirarlo: un 480x640 vertical
metido a la fuerza en 1920x1080 salía deformado 2,4x en horizontal.
"""

import logging
import platform
import threading
from typing import Optional

import cv2
import numpy as np

log = logging.getLogger(__name__)
_SYSTEM = platform.system()

# Importación diferida para dar un mensaje de error útil si no está instalado
try:
    import pyvirtualcam
    PYVIRTUALCAM_AVAILABLE = True
except ImportError:
    PYVIRTUALCAM_AVAILABLE = False


class VirtualCamera:
    """
    Encapsula la cámara virtual.

    Uso:
        cam = VirtualCamera(width=1280, height=720, fps=30)
        if cam.start():
            cam.push_frame(bgr_frame)
            cam.stop()
    """

    # Backend por SO.
    # Windows: unitycapture (Unity Capture, instalado por el wizard).
    # Linux:   v4l2loopback instalado automáticamente.
    # macOS:   obs (requiere instalación manual).
    _BACKENDS_BY_OS: dict = {
        "Windows": ["unitycapture"],
        "Linux":   ["v4l2"],
        "Darwin":  ["obs"],
    }

    @property
    def _backends(self) -> list:
        return self._BACKENDS_BY_OS.get(_SYSTEM, ["obs", "v4l2", "unitycapture"])

    def __init__(self, width: int = 720, height: int = 720, fps: float = 30.0):
        self.width = width
        self.height = height
        self.fps = fps

        self._cam: Optional["pyvirtualcam.Camera"] = None
        self._lock = threading.Lock()  # push_frame puede llamarse desde el hilo lector
        self._backend_used: Optional[str] = None

        # Lienzo reutilizado para el encaje con bandas negras (evita reservar
        # width*height*3 bytes por frame). Se limpia cuando cambia el tamaño de
        # origen (p. ej. al rotar 90°), porque cambian las zonas de las bandas.
        self._canvas: Optional[np.ndarray] = None
        self._canvas_src: Optional[tuple] = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._cam is not None

    @property
    def backend(self) -> Optional[str]:
        return self._backend_used

    def start(self) -> bool:
        """
        Intenta abrir la cámara virtual.
        Devuelve True si tuvo éxito, False en caso contrario.
        """
        if not PYVIRTUALCAM_AVAILABLE:
            log.error(
                "pyvirtualcam no está instalado. "
                "Ejecuta: pip install pyvirtualcam"
            )
            return False

        for backend in self._backends:
            try:
                cam = pyvirtualcam.Camera(
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    backend=backend,
                    fmt=pyvirtualcam.PixelFormat.BGR,
                )
                self._cam = cam
                self._backend_used = backend
                log.info(
                    "Cámara virtual abierta [%s]: %dx%d @ %.0f fps  →  %s",
                    backend, self.width, self.height, self.fps, cam.device
                )
                return True
            except Exception as exc:
                log.debug("Backend '%s' no disponible: %s", backend, exc)

        log.error(
            "No se encontró ningún driver de cámara virtual. "
            "Instala Unity Capture (Windows), v4l2loopback (Linux) o OBS Studio (macOS)."
        )
        return False

    def fit_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        """
        Devuelve el frame encajado en width x height sin deformarlo.

        * Mismo tamaño → se devuelve tal cual (cero trabajo).
        * Misma proporción → un único resize.
        * Proporción distinta → resize al mayor tamaño que cabe + centrado en un
          lienzo negro reutilizado.

        El resultado puede ser el lienzo interno: es válido hasta la siguiente
        llamada (quien lo necesite más tiempo debe copiarlo).
        """
        h, w = frame_bgr.shape[:2]
        W, H = self.width, self.height
        if w == W and h == H:
            return frame_bgr

        scale = min(W / w, H / h)
        tw = min(W, max(1, round(w * scale)))
        th = min(H, max(1, round(h * scale)))
        # INTER_LINEAR es rápido y suficiente salvo al reducir a menos de la
        # mitad, donde produce aliasing; ahí INTER_AREA compensa su coste.
        interp = cv2.INTER_AREA if scale < 0.5 else cv2.INTER_LINEAR

        if tw == W and th == H:
            return cv2.resize(frame_bgr, (W, H), interpolation=interp)

        if self._canvas is None or self._canvas_src != (w, h):
            self._canvas = np.zeros((H, W, 3), dtype=np.uint8)
            self._canvas_src = (w, h)

        x0 = (W - tw) // 2
        y0 = (H - th) // 2
        if tw == w and th == h:
            self._canvas[y0:y0 + th, x0:x0 + tw] = frame_bgr
        else:
            self._canvas[y0:y0 + th, x0:x0 + tw] = cv2.resize(
                frame_bgr, (tw, th), interpolation=interp
            )
        return self._canvas

    def push_frame(self, frame_bgr: np.ndarray) -> Optional[np.ndarray]:
        """
        Envía un frame BGR a la cámara virtual, encajándolo (sin deformar) en su
        resolución. Devuelve el frame tal y como se ha enviado (útil para la
        previsualización), o None si la cámara no está abierta.

        Debe llamarse siempre desde el mismo hilo (reutiliza un lienzo interno).
        """
        if self._cam is None:
            return None

        frame_bgr = self.fit_frame(frame_bgr)

        with self._lock:
            if self._cam is not None:
                try:
                    self._cam.send(frame_bgr)
                    # sleep_until_next_frame() sincroniza con el reloj de la cámara virtual;
                    # lo omitimos aquí porque el reloj real lo marca el stream entrante.
                except Exception as exc:
                    log.warning("Error al enviar frame a la cámara virtual: %s", exc)
        return frame_bgr

    def stop(self):
        """Cierra la cámara virtual."""
        with self._lock:
            if self._cam is not None:
                try:
                    self._cam.close()
                except Exception:
                    pass
                self._cam = None
                self._backend_used = None

    @staticmethod
    def is_available() -> bool:
        return PYVIRTUALCAM_AVAILABLE

    @staticmethod
    def available_resolutions() -> list[tuple[int, int, str]]:
        """
        Resoluciones predefinidas. 720p coincide con lo que envía el móvil en
        H.264 (1280x720), así que en horizontal no hay que reescalar nada; 1080p
        implica ampliar la imagen (más CPU sin ganar detalle).
        """
        return [
            (1280, 720,  "720p — Rectangular"),
            (720,  720,  "720p — Square"),
            (1920, 1080, "1080p — Rectangular"),
            (1080, 1080, "1080p — Square"),
        ]

    @staticmethod
    def default_resolution() -> tuple[int, int]:
        return 1280, 720
