"""
core/endpoint.py
----------------
Dónde está el servidor del móvil.

Los lectores llaman a `resolve()` antes de CADA intento de conexión, así un
endpoint puede preparar lo que necesite (p. ej. el túnel USB de adb) y
rehacerlo si se pierde (cable desenchufado y vuelto a enchufar).
"""

import logging
import threading
from typing import Optional, Tuple

from core import adb

log = logging.getLogger(__name__)


class EndpointError(Exception):
    """No se puede llegar al móvil por este endpoint (mensaje apto para la UI)."""


class Endpoint:
    def resolve(self) -> Tuple[str, int]:
        """Devuelve (host, puerto) al que conectar. Puede lanzar EndpointError."""
        raise NotImplementedError

    def release(self) -> None:
        """Libera lo que se haya preparado en resolve()."""

    def describe(self) -> str:
        raise NotImplementedError


class WifiEndpoint(Endpoint):
    """Conexión directa por la red local a la IP del móvil."""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = int(port)

    def resolve(self) -> Tuple[str, int]:
        return self.host, self.port

    def describe(self) -> str:
        return f"{self.host}:{self.port}"


class UsbEndpoint(Endpoint):
    """
    Conexión por cable USB mediante `adb forward` (requiere la depuración USB
    activada en el móvil). El túnel se crea en el primer resolve() y se rehace si
    desaparece (p. ej. al desenchufar y volver a enchufar el cable).
    """

    HOST = "127.0.0.1"

    def __init__(self, remote_port: int):
        self.remote_port = int(remote_port)
        self._lock = threading.Lock()
        self._adb: Optional[str] = None
        self._serial: Optional[str] = None
        self._local_port: Optional[int] = None
        self._closed = False

    def resolve(self) -> Tuple[str, int]:
        with self._lock:
            if self._closed:
                raise EndpointError("USB connection closed.")
            if self._adb is None:
                self._adb = adb.find_adb()
                if self._adb is None:
                    raise EndpointError(
                        "adb not found. Install Android platform-tools "
                        "(or add adb to PATH) to connect over USB."
                    )
            try:
                if self._local_port is not None and adb.forward_exists(
                    self._adb, self._serial, self._local_port, self.remote_port
                ):
                    return self.HOST, self._local_port

                adb.start_server(self._adb)
                serial = adb.pick_device(self._adb)
                self._local_port = adb.forward(self._adb, serial, self.remote_port)
                self._serial = serial
                log.info("USB tunnel: 127.0.0.1:%d -> %s:%d",
                         self._local_port, serial, self.remote_port)
                return self.HOST, self._local_port
            except adb.AdbError as exc:
                raise EndpointError(str(exc)) from exc

    def release(self) -> None:
        with self._lock:
            self._closed = True
            if self._adb and self._serial and self._local_port is not None:
                try:
                    adb.remove_forward(self._adb, self._serial, self._local_port)
                except adb.AdbError as exc:
                    log.debug("Could not remove adb forward: %s", exc)
            self._local_port = None

    def describe(self) -> str:
        return f"usb:{self.remote_port}"
