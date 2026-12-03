"""
core/socket_stream.py
---------------------
Base de los lectores que reciben un stream binario por un socket directo
(H.264 y audio). Gestiona la petición HTTP, la respuesta, las lecturas exactas
y el cierre inmediato al parar.

Se usa un socket en vez de `requests`: como cada paquete dice su longitud, se
lee exactamente lo necesario y nada espera a llenar un buffer intermedio (con
iter_content(16 KB) habría que esperar a juntar 16 KB).
"""

import socket
import threading
from typing import Optional

from core.endpoint import Endpoint
from core.stream_reader import StreamReader


class StreamProtocolError(Exception):
    """El móvil respondió algo que no es el stream esperado (mensaje apto para la UI)."""


class SocketStreamReader(StreamReader):
    MAX_HEADER_BYTES = 16 * 1024
    READ_BUFFER = 256 * 1024

    #: Mensaje si el móvil responde 404 (versión de la app sin este endpoint)
    NOT_FOUND_MESSAGE = "This version of the phone app doesn't support this stream."

    def __init__(self, endpoint: Endpoint, timeout: float = 5.0):
        super().__init__(endpoint, timeout)
        self._sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()

    # ------------------------------------------------------------------

    def _abort(self):
        # Cerrar el socket desbloquea al instante la lectura del hilo lector
        # (si no, habría que esperar al timeout).
        with self._sock_lock:
            sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _describe_error(self, exc: Exception):
        if isinstance(exc, StreamProtocolError):
            return f"{exc}", "Error", False
        return super()._describe_error(exc)

    def _open(self):
        """
        Conecta, hace GET PATH y valida la respuesta. Devuelve (sock, stream) o
        None si se pidió parar mientras tanto. Cerrar con _close(sock, stream).
        """
        host, port = self._resolve()
        sock = socket.create_connection((host, port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self._sock_lock:
            self._sock = sock
        if self._stop_event.is_set():
            self._close(sock, None)
            return None

        try:
            sock.sendall(
                f"GET {self.PATH} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Connection: close\r\n\r\n".encode("ascii")
            )
            stream = sock.makefile("rb", buffering=self.READ_BUFFER)
            self._read_http_response(stream)
            return sock, stream
        except BaseException:
            self._close(sock, None)
            raise

    def _close(self, sock: socket.socket, stream):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        with self._sock_lock:
            if self._sock is sock:
                self._sock = None
        try:
            sock.close()
        except OSError:
            pass

    def _read_exact(self, stream, n: int) -> bytes:
        data = stream.read(n)   # BufferedReader: bloquea hasta n bytes o EOF
        if data is None or len(data) < n:
            raise EOFError("Stream closed by the phone")
        return data

    def _read_http_response(self, stream):
        status_line = stream.readline(self.MAX_HEADER_BYTES)
        if not status_line:
            raise EOFError("Stream closed by the phone")
        parts = status_line.split(None, 2)
        try:
            code = int(parts[1])
        except (IndexError, ValueError):
            raise StreamProtocolError("Invalid HTTP response from the phone.")

        total = len(status_line)
        content_length = 0
        while True:
            line = stream.readline(self.MAX_HEADER_BYTES)
            total += len(line)
            if not line:
                raise EOFError("Stream closed by the phone")
            if line in (b"\r\n", b"\n"):
                break
            if total > self.MAX_HEADER_BYTES:
                raise StreamProtocolError("HTTP headers too long.")
            key, _, value = line.partition(b":")
            if key.strip().lower() == b"content-length":
                try:
                    content_length = int(value.strip())
                except ValueError:
                    pass

        if code == 404:
            raise StreamProtocolError(self.NOT_FOUND_MESSAGE)
        if code != 200:
            # p. ej. 503 (codificador) o 403 (permiso de micrófono): mostrar el motivo del móvil
            body = stream.read(min(content_length, 500)) if content_length > 0 else b""
            reason = body.decode("utf-8", "replace").strip()
            raise StreamProtocolError(reason or f"The phone answered HTTP {code}.")
