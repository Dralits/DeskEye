"""
ui/audio_setup.py
-----------------
Diálogo para instalar VB-CABLE cuando el usuario activa el micrófono del móvil
y no hay cable de audio virtual. Deja claro que VB-CABLE es de VB-Audio
(donationware) y ejecuta su instalador de forma visible.
"""

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from core import vbcable


class _InstallWorker(QThread):
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(bool, str)     # (instalado, mensaje)

    def run(self):
        try:
            code = vbcable.download_and_install(progress=self.progress.emit)
        except PermissionError:
            self.finished_ok.emit(False, "Administrator permission was not granted. VB-CABLE was not installed.")
            return
        except vbcable.VbCableError as exc:
            self.finished_ok.emit(False, str(exc))
            return
        except Exception as exc:
            self.finished_ok.emit(False, f"Unexpected error: {exc}")
            return

        if code == vbcable.SETUP_NOT_FOUND or not vbcable.is_installed():
            self.finished_ok.emit(
                False,
                "VB-CABLE does not appear yet. If you clicked \"Install Driver\", restart "
                "the PC (VB-Audio recommends it) and enable the microphone again."
            )
            return
        name = ("DeskEye (VB-Audio Virtual Cable)" if code == vbcable.SETUP_OK
                else "CABLE Output (VB-Audio Virtual Cable)")
        self.finished_ok.emit(True, f"Done. In Discord, Teams or Zoom choose the microphone \"{name}\".")


class AudioSetupDialog(QDialog):
    """exec() devuelve Accepted si VB-CABLE quedó instalado."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Phone microphone")
        self.setMinimumWidth(480)
        self.installed = False
        self._worker = None

        layout = QVBoxLayout(self)
        info = QLabel(
            "<b>To use the phone's microphone on this PC, DeskEye needs VB-CABLE.</b><br><br>"
            "VB-CABLE is a free virtual audio cable made by <b>VB-Audio</b> (donationware). "
            "DeskEye will download it from <a href='https://vb-audio.com/Cable/'>vb-audio.com</a> "
            "and open its installer: click <b>\"Install Driver\"</b>, then close it.<br><br>"
            "The microphone will appear in your apps as "
            "<b>\"DeskEye (VB-Audio Virtual Cable)\"</b>. If you find VB-CABLE useful, "
            "please consider <a href='https://vb-audio.com/Cable/'>supporting VB-Audio</a>."
        )
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        info.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(info)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QHBoxLayout()
        buttons.addStretch()
        self._btn_cancel = QPushButton("Not now")
        self._btn_cancel.clicked.connect(self.reject)
        self._btn_install = QPushButton("Install VB-CABLE")
        self._btn_install.clicked.connect(self._start)
        buttons.addWidget(self._btn_cancel)
        buttons.addWidget(self._btn_install)
        layout.addLayout(buttons)

    def _start(self):
        self._btn_install.setEnabled(False)
        self._btn_cancel.setEnabled(False)
        self._worker = _InstallWorker(self)
        self._worker.progress.connect(self._status.setText)
        self._worker.finished_ok.connect(self._done)
        self._worker.start()

    def _done(self, ok: bool, message: str):
        self.installed = ok
        self._status.setText(("✓  " if ok else "⚠  ") + message)
        self._btn_cancel.setEnabled(True)
        self._btn_cancel.setText("Close")
        if ok:
            self._btn_cancel.clicked.disconnect()
            self._btn_cancel.clicked.connect(self.accept)
        else:
            self._btn_install.setEnabled(True)
            self._btn_install.setText("Try again")

    def reject(self):
        if self._worker and self._worker.isRunning():
            return      # no cerrar a mitad de la instalación
        super().reject()
