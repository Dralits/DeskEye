"""
core/audio_sink.py
------------------
Reproduce el audio del móvil en un dispositivo de salida: la entrada del cable
de audio virtual (VB-CABLE), cuya otra punta es el micrófono que eligen Discord,
Teams, Zoom...

Dos problemas que resuelve:

* Tirones de red: un colchón pequeño (TARGET_MS) absorbe las irregularidades.
  Si se vacía, se rellena antes de seguir (silencio breve en vez de chasquidos
  continuos). Si se llena demasiado (tras un atasco), se tira lo viejo.

* Deriva de reloj: el móvil graba a "48 kHz" según SU reloj y la tarjeta de
  sonido reproduce a "48 kHz" según el SUYO; nunca coinciden del todo (cientos de
  ppm). Sin corregirlo, el retraso crecería sin parar o habría cortes cada pocos
  minutos. Se ajusta continuamente la velocidad de reproducción (±MAX_ADJUST como
  mucho, inapreciable en voz) para mantener el colchón en su objetivo,
  remuestreando con interpolación lineal.
"""

import logging
import threading
from typing import Optional

import numpy as np

log = logging.getLogger(__name__)

try:
    import sounddevice as sd
    SD_AVAILABLE = True
except Exception:  # pragma: no cover - sin PortAudio o sin el paquete
    sd = None
    SD_AVAILABLE = False


class AudioSink:
    TARGET_MS = 60          # colchón objetivo inicial (y mínimo)
    TARGET_MAX_MS = 150     # tope del colchón adaptativo
    TARGET_STEP_MS = 20     # cuánto sube tras cada corte
    TARGET_RELAX_S = 10     # cada cuánto baja 1 ms si no hay cortes
    MAX_MS = 300            # por encima, se tira lo viejo hasta volver al objetivo
    MAX_ADJUST = 0.02       # ±2 % de velocidad como mucho
    GAIN = 0.02             # corrección por cada 100 % de desviación del objetivo
    LEVEL_SMOOTHING = 0.05  # media móvil del nivel (evita que el jitter mueva la velocidad)
    BLOCK_MS = 10

    def __init__(self, device, sample_rate: int = 48000, channels: int = 1):
        self.device = device
        self.sample_rate = sample_rate
        self.channels = channels

        self._lock = threading.Lock()
        self._buf = np.zeros((0, channels), dtype=np.float32)
        self._pos = 0.0                 # posición fraccionaria de lectura dentro de _buf
        self._prefilling = True
        self._level_avg: Optional[float] = None

        self.underruns = 0
        self.overruns = 0
        self.ratio = 1.0
        self._stream = None

        # Colchón adaptativo: si la red da un tirón más largo que el colchón (corte),
        # el objetivo sube; con la red estable vuelve a bajar despacio. Así se paga
        # latencia extra solo cuando la red lo necesita.
        self._min_target = int(sample_rate * self.TARGET_MS / 1000)
        self._target = self._min_target
        self._target_cap = int(sample_rate * self.TARGET_MAX_MS / 1000)
        self._target_step = int(sample_rate * self.TARGET_STEP_MS / 1000)
        self._relax_every = int(self.TARGET_RELAX_S * 1000 / self.BLOCK_MS)   # en bloques
        self._relax_amount = int(sample_rate / 1000)                            # 1 ms
        self._blocks_since_underrun = 0
        self._max = int(sample_rate * self.MAX_MS / 1000)

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------

    @staticmethod
    def is_available() -> bool:
        return SD_AVAILABLE

    def start(self):
        if not SD_AVAILABLE:
            raise RuntimeError("sounddevice is not installed (pip install sounddevice)")
        extra = None
        try:
            hostapi = sd.query_hostapis(sd.query_devices(self.device)["hostapi"])["name"]
            if "WASAPI" in hostapi:
                # Modo compartido con conversión automática: no depende de que el
                # dispositivo esté configurado exactamente a 48 kHz.
                extra = sd.WasapiSettings(auto_convert=True)
        except Exception:
            pass
        self._stream = sd.OutputStream(
            device=self.device,
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            blocksize=int(self.sample_rate * self.BLOCK_MS / 1000),
            latency="low",
            callback=self._callback,
            extra_settings=extra,
        )
        self._stream.start()

    def stop(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def push(self, samples: np.ndarray):
        """Añade PCM int16 (n, canales). Llamar desde el hilo lector."""
        data = samples.astype(np.float32) * (1.0 / 32768.0)
        with self._lock:
            self._buf = np.concatenate((self._buf, data))
            if len(self._buf) > self._max:
                # Atasco: tirar lo más viejo y volver al objetivo (mejor un salto que retraso)
                drop = len(self._buf) - self._target
                self._buf = self._buf[drop:]
                self._pos = 0.0
                self._level_avg = None
                self.overruns += 1

    @property
    def buffered_ms(self) -> float:
        with self._lock:
            return 1000.0 * (len(self._buf) - self._pos) / self.sample_rate

    @property
    def target_ms(self) -> float:
        return 1000.0 * self._target / self.sample_rate

    # ------------------------------------------------------------------
    # Hilo de audio
    # ------------------------------------------------------------------

    def render(self, frames: int) -> np.ndarray:
        """Siguientes `frames` muestras (float32, (frames, canales)). Separado para poder probarlo."""
        with self._lock:
            level = len(self._buf) - self._pos

            if self._prefilling:
                if level < self._target:
                    return np.zeros((frames, self.channels), dtype=np.float32)
                self._prefilling = False
                self._level_avg = level

            # Velocidad: >1 consume más deprisa (colchón por encima del objetivo)
            self._level_avg = (
                level if self._level_avg is None
                else self._level_avg + self.LEVEL_SMOOTHING * (level - self._level_avg)
            )
            error = (self._level_avg - self._target) / self._target
            ratio = float(np.clip(1.0 + self.GAIN * error, 1.0 - self.MAX_ADJUST, 1.0 + self.MAX_ADJUST))
            self.ratio = ratio

            needed = self._pos + frames * ratio + 1
            if len(self._buf) < needed:
                # Se vació: silencio, colchón más grande, y rellenar antes de seguir
                self.underruns += 1
                self._prefilling = True
                self._target = min(self._target + self._target_step, self._target_cap)
                self._blocks_since_underrun = 0
                return np.zeros((frames, self.channels), dtype=np.float32)

            self._blocks_since_underrun += 1
            if (self._blocks_since_underrun % self._relax_every == 0
                    and self._target > self._min_target):
                self._target = max(self._target - self._relax_amount, self._min_target)

            positions = self._pos + np.arange(frames, dtype=np.float64) * ratio
            idx = positions.astype(np.int64)
            frac = (positions - idx).astype(np.float32)[:, None]
            out = self._buf[idx] * (1.0 - frac) + self._buf[idx + 1] * frac

            consumed = self._pos + frames * ratio
            whole = int(consumed)
            self._buf = self._buf[whole:]
            self._pos = consumed - whole
            return out

    def _callback(self, outdata, frames, _time, status):
        if status:
            log.debug("Audio output status: %s", status)
        outdata[:] = self.render(frames)
