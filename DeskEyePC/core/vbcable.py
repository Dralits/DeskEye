"""
core/vbcable.py
---------------
VB-CABLE (VB-Audio, donationware): el cable de audio virtual por el que el
micrófono del móvil llega a Discord, Teams, Zoom...

    DeskEye reproduce en  →  "CABLE Input"  ═══ cable ═══  "CABLE Output"  →  micrófono de las apps

Licencia: VB-CABLE es donationware. Su distribución dentro de otro producto
encaja en ese modelo si el usuario ve e identifica VB-CABLE como software de
VB-Audio (https://vb-audio.com/Services/licensing.htm). Por eso DeskEye NO lo
incluye: lo descarga de la web oficial cuando el usuario lo pide, avisa de que
es de VB-Audio (con enlace para donar) y ejecuta su instalador de forma VISIBLE.
Los dispositivos renombrados conservan "(VB-Audio Virtual Cable)" en el nombre.
"""

import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Optional
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

DOWNLOAD_PAGE = "https://vb-audio.com/Cable/"
# Paquete verificado (firmado por VB-Audio; driver de Win10/11 firmado por Microsoft).
# Se usa si no se puede leer la página para encontrar uno más nuevo.
FALLBACK_URL = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack46.zip"
_PACK_RE = re.compile(r"https://download\.vb-audio\.com/Download_CABLE/VBCABLE_Driver_Pack(\d+)\.zip")
# Titular del certificado de VB-Audio (Vincent Burel)
EXPECTED_SIGNER = "BUREL VINCENT"
CABLE_NAME = "VB-Audio Virtual Cable"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

ProgressCallback = Callable[[str], None]


class VbCableError(Exception):
    """Error con un mensaje apto para la UI."""


# ----------------------------------------------------------------------
# Detección
# ----------------------------------------------------------------------

def refresh_audio_devices():
    """PortAudio cachea la lista de dispositivos: reiniciarlo para ver los nuevos."""
    try:
        import sounddevice as sd
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        log.debug("Could not refresh audio devices: %s", exc)


def find_output_device() -> Optional[int]:
    """
    Índice (sounddevice) de la ENTRADA del cable, donde DeskEye reproduce el
    micrófono del móvil. Prefiere WASAPI (menos latencia que MME/DirectSound).
    """
    try:
        import sounddevice as sd
    except Exception:
        return None
    best = None
    for index, dev in enumerate(sd.query_devices()):
        if dev["max_output_channels"] <= 0 or CABLE_NAME not in dev["name"]:
            continue
        hostapi = sd.query_hostapis(dev["hostapi"])["name"]
        if "WASAPI" in hostapi:
            return index
        if best is None:
            best = index
    return best


def is_installed() -> bool:
    return find_output_device() is not None


# ----------------------------------------------------------------------
# Descarga e instalación
# ----------------------------------------------------------------------

def latest_download_url() -> str:
    """El enlace del paquete lleva el número de versión: se busca el más alto en la web oficial."""
    try:
        req = Request(DOWNLOAD_PAGE, headers={"User-Agent": "Mozilla/5.0 (DeskEye)"})
        with urlopen(req, timeout=15) as resp:
            page = resp.read(2_000_000).decode("utf-8", "replace")
        packs = {int(m.group(1)): m.group(0) for m in _PACK_RE.finditer(page)}
        if packs:
            return packs[max(packs)]
    except Exception as exc:
        log.warning("Could not read %s: %s", DOWNLOAD_PAGE, exc)
    return FALLBACK_URL


def _download(url: str, dest: Path, progress: Optional[ProgressCallback]):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (DeskEye)"})
    with urlopen(req, timeout=30) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            done += len(chunk)
            if done > MAX_DOWNLOAD_BYTES:
                raise VbCableError("The download is unexpectedly large; aborting.")
            out.write(chunk)
            if progress and total:
                progress(f"Downloading VB-CABLE… {done * 100 // total}%")


def _safe_extract(zip_path: Path, dest: Path):
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename
            pp, pw = PurePosixPath(name), PureWindowsPath(name)
            if pp.is_absolute() or pw.is_absolute() or pw.drive or ".." in pp.parts or ".." in pw.parts:
                raise VbCableError(f"Unexpected path in the VB-CABLE package: {name}")
        z.extractall(dest)


def _powershell_exe() -> str:
    # Ruta completa del sistema: no depender del PATH (otro "powershell" podría colarse)
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    path = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(path) if path.is_file() else "powershell"


def check_signature(path: Path) -> tuple:
    """(estado, titular del certificado) de la firma Authenticode de `path`."""
    # La ruta viaja en una variable de entorno: con -Command, PowerShell NO recibe
    # argumentos sueltos (los pega al final del comando), y así no hay que escapar nada.
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:DESKEYE_SIGNED_FILE; "
        "Write-Output ([string]$s.Status); "
        "Write-Output ([string]$s.SignerCertificate.Subject)"
    )
    env = dict(os.environ, DESKEYE_SIGNED_FILE=str(path))
    result = subprocess.run(
        [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=60, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = result.stdout.splitlines()
    status = lines[0].strip() if lines else ""
    subject = lines[1].strip() if len(lines) > 1 else ""
    return status, subject


def _verify_signature(path: Path):
    """Firma Authenticode válida y de VB-Audio; si no, no se ejecuta nada."""
    try:
        status, subject = check_signature(path)
    except Exception as exc:
        raise VbCableError(f"Could not verify the installer signature: {exc}")
    if status != "Valid":
        raise VbCableError(
            f"The VB-CABLE installer signature is not valid (status: {status or 'unknown'}); "
            "it was not run."
        )
    if EXPECTED_SIGNER not in subject.upper():
        raise VbCableError(
            f"The VB-CABLE installer is not signed by VB-Audio ({subject or 'unknown signer'}); "
            "it was not run."
        )


def _setup_exe_name() -> str:
    # El instalador x64 también instala el driver ARM64 (va en el mismo paquete)
    machine = platform.machine().upper()
    return "VBCABLE_Setup_x64.exe" if machine in ("AMD64", "X86_64", "ARM64") else "VBCABLE_Setup.exe"


#: Códigos de salida del modo auxiliar --setup-vbcable
SETUP_OK = 0             # instalado y renombrado a "DeskEye"
SETUP_ERROR = 1
SETUP_NOT_FOUND = 2      # el instalador terminó pero el cable no aparece (cancelado o falta reiniciar)
SETUP_NOT_RENAMED = 3    # instalado, pero no se pudo renombrar (se usa con su nombre original)


def _helper_command(*args: str):
    """DeskEye relanzado a sí mismo (empaquetado o desde main.py)."""
    if getattr(sys, "frozen", False):
        return sys.executable, list(args)
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    return sys.executable, [str(main_py), *args]


def run_setup_elevated(setup_exe: str) -> int:
    """
    Modo auxiliar, YA como administrador: abre el instalador de VB-Audio
    (visible; el usuario pulsa "Install Driver"), espera a que se cierre, espera a
    que aparezcan los dispositivos y los renombra a "DeskEye". Todo con un único
    permiso de administrador.
    """
    import time
    from core import audio_endpoints

    subprocess.run([setup_exe], cwd=str(Path(setup_exe).parent))

    deadline = time.monotonic() + 15
    while not audio_endpoints.list_cable_endpoints():
        if time.monotonic() > deadline:
            return SETUP_NOT_FOUND
        time.sleep(1)
    try:
        audio_endpoints.rename_cable_endpoints()
        return SETUP_OK
    except Exception:
        log.exception("Could not rename the VB-CABLE devices")
        return SETUP_NOT_RENAMED


def download_and_install(progress: Optional[ProgressCallback] = None) -> int:
    """
    Descarga VB-CABLE de la web oficial, comprueba la firma y lo instala con un
    único permiso de administrador (ver run_setup_elevated). Devuelve un SETUP_*.
    Lanza VbCableError / PermissionError.
    """
    from core.elevate import run_elevated

    def report(msg):
        log.info(msg)
        if progress:
            progress(msg)

    work = Path(tempfile.mkdtemp(prefix="deskeye_vbcable_"))
    try:
        zip_path = work / "vbcable.zip"
        url = latest_download_url()
        report("Downloading VB-CABLE from vb-audio.com…")
        try:
            _download(url, zip_path, progress)
        except VbCableError:
            raise
        except Exception as exc:
            raise VbCableError(f"Could not download VB-CABLE ({exc}). You can install it from {DOWNLOAD_PAGE}")

        report("Checking the installer…")
        _safe_extract(zip_path, work / "pkg")
        setup = work / "pkg" / _setup_exe_name()
        if not setup.is_file():
            raise VbCableError("The VB-CABLE package does not contain the expected installer.")
        _verify_signature(setup)

        report("VB-CABLE installer open: click \"Install Driver\" and then close it.")
        exe, args = _helper_command("--setup-vbcable", str(setup))
        try:
            code = run_elevated(exe, args, show=False)
        except OSError as exc:
            raise VbCableError(f"Could not start the installer: {exc}")
        refresh_audio_devices()
        return code
    finally:
        # El instalador ya terminó (run_elevated espera): no dejar nada en %TEMP%
        shutil.rmtree(work, ignore_errors=True)
