"""
core/adb.py
-----------
Envoltorio mínimo de `adb` (Android platform-tools) para el modo USB.

`adb forward tcp:<local> tcp:<puerto del móvil>` crea un túnel por el cable:
lo que se conecta a 127.0.0.1:<local> en el PC llega al servidor de la app.
No depende del Wi-Fi (sin interferencias ni tirones) y la latencia es mínima.
"""

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

# Sin ventana de consola parpadeando al lanzar adb desde la app con ventana (Windows)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_EXE = "adb.exe" if sys.platform == "win32" else "adb"


class AdbError(Exception):
    """Error de adb con un mensaje apto para la UI."""


def find_adb() -> Optional[str]:
    """Busca adb: PATH, carpeta platform-tools junto a la app, variables del SDK y rutas por defecto."""
    found = shutil.which("adb")
    if found:
        return found

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).parent
    else:
        app_dir = Path(__file__).resolve().parent.parent

    candidates = [app_dir / "platform-tools" / _EXE]
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(var)
        if value:
            candidates.append(Path(value) / "platform-tools" / _EXE)

    home = Path.home()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / _EXE)
    elif sys.platform == "darwin":
        candidates.append(home / "Library" / "Android" / "sdk" / "platform-tools" / _EXE)
    else:
        candidates.append(home / "Android" / "Sdk" / "platform-tools" / _EXE)

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _run(adb: str, *args: str, timeout: float = 15.0) -> str:
    try:
        result = subprocess.run(
            [adb, *args], capture_output=True, text=True,
            timeout=timeout, creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise AdbError("adb did not respond.")
    except OSError as exc:
        raise AdbError(f"Could not run adb: {exc}")
    if result.returncode != 0:
        msg = (result.stderr or result.stdout).strip()
        raise AdbError(msg or f"adb exited with code {result.returncode}.")
    return result.stdout


def start_server(adb: str) -> None:
    """
    Arranca el servidor de adb si no lo está. Se hace sin capturar la salida: el
    servidor se queda en segundo plano y, si heredara las tuberías, subprocess
    se quedaría esperando a que las cerrara.
    """
    try:
        subprocess.run(
            [adb, "start-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=20, creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise AdbError("adb server did not start.")
    except OSError as exc:
        raise AdbError(f"Could not run adb: {exc}")


def devices(adb: str) -> List[Tuple[str, str]]:
    """[(serial, estado)], p. ej. [("R58M12ABC", "device"), ("XYZ", "unauthorized")]."""
    out = _run(adb, "devices")
    result = []
    for line in out.splitlines()[1:]:          # la 1ª línea es "List of devices attached"
        parts = line.split()
        if len(parts) >= 2:
            result.append((parts[0], parts[1]))
    return result


def pick_device(adb: str) -> str:
    """Serial del primer móvil listo, o AdbError con lo que tiene que hacer el usuario."""
    devs = devices(adb)
    ready = [serial for serial, state in devs if state == "device"]
    if ready:
        return ready[0]
    states = {state for _, state in devs}
    if "unauthorized" in states:
        raise AdbError("Accept the 'Allow USB debugging' prompt on the phone.")
    if "offline" in states:
        raise AdbError("The phone is offline for adb. Unplug and reconnect the cable.")
    raise AdbError(
        "No phone found over USB. Connect it with a cable and enable "
        "USB debugging (Settings > Developer options)."
    )


def _free_local_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def forward(adb: str, serial: str, remote_port: int) -> int:
    """Crea el túnel y devuelve el puerto local asignado."""
    out = _run(adb, "-s", serial, "forward", "tcp:0", f"tcp:{remote_port}").strip()
    if out.isdigit():
        return int(out)
    # adb antiguo: no informa del puerto con tcp:0 → elegir uno libre
    local = _free_local_port()
    _run(adb, "-s", serial, "forward", f"tcp:{local}", f"tcp:{remote_port}")
    return local


def forward_exists(adb: str, serial: str, local_port: int, remote_port: int) -> bool:
    """Los túneles desaparecen solos al desenchufar el cable."""
    out = _run(adb, "forward", "--list")
    wanted = [serial, f"tcp:{local_port}", f"tcp:{remote_port}"]
    return any(line.split() == wanted for line in out.splitlines())


def remove_forward(adb: str, serial: str, local_port: int) -> None:
    _run(adb, "-s", serial, "forward", "--remove", f"tcp:{local_port}")
