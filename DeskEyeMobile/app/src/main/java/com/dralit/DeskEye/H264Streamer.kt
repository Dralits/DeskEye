package com.dralit.DeskEye

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.util.Log
import android.util.Size
import android.view.Surface
import androidx.camera.core.SurfaceRequest
import fi.iki.elonen.NanoHTTPD
import java.io.IOException
import java.io.OutputStream
import java.nio.ByteBuffer
import java.util.concurrent.Executor
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Stream H.264 codificado por HARDWARE (MediaCodec) servido en `GET /h264`.
 *
 * Frente al MJPEG (`/stream`):
 *  - La cámara escribe directamente en la superficie de entrada del codificador
 *    (`Preview` de CameraX → `MediaCodec.createInputSurface()`): los píxeles nunca
 *    pasan por la CPU (sin conversión YUV→NV21 ni JPEG por software).
 *  - ~5-10x menos ancho de banda a igual calidad → menos tiempo de aire en el Wi-Fi.
 *  - Configurado para baja latencia: sin B-frames, prioridad tiempo real y
 *    `KEY_LATENCY = 1` cuando el sistema lo admite.
 *
 * Protocolo (cuerpo binario de la respuesta HTTP, sin chunked; la conexión se
 * cierra al terminar):
 *
 *   "DEH1"                      4 bytes, una sola vez al principio
 *   repetido por paquete:
 *     u32  longitud del payload  (big endian)
 *     u8   flags                 1 = configuración (SPS/PPS), 2 = keyframe, 4 = latido,
 *                                8 = cámara frontal (el cliente puede mostrar su
 *                                previsualización en espejo; la imagen va sin invertir)
 *     u16  rotación en grados    (horaria; el cliente la aplica)
 *     i64  timestamp en µs
 *     payload                    H.264 Annex-B (vacío en los latidos)
 *
 * A diferencia del MJPEG no se pueden descartar frames sueltos (cada P-frame depende
 * del anterior). Si un cliente se retrasa, se vacía SU cola y se le reanuda desde el
 * siguiente keyframe, que se pide al codificador en ese momento.
 *
 * Cuando no hay clientes el codificador se suspende (PARAMETER_KEY_SUSPEND): la
 * cámara sigue funcionando para el MJPEG, pero no se gasta nada en codificar.
 */
class H264Streamer(
    /** Ejecutor para los callbacks de CameraX sobre la superficie (debe vivir siempre). */
    private val callbackExecutor: Executor,
    /** Giro manual pedido por el usuario, en grados horarios. */
    private val manualRotation: () -> Int,
    private val onFrameSent: () -> Unit = {}
) {

    companion object {
        private const val TAG = "H264Streamer"
        private const val MIME = MediaFormat.MIMETYPE_VIDEO_AVC
        const val CONTENT_TYPE = "application/x-deskeye-h264"

        /** Resolución pedida a la cámara para el stream H.264 (orientación del sensor). */
        val TARGET_SIZE = Size(1280, 720)
        private const val FRAME_RATE = 30
        // ~0.18 bits por píxel: ~5 Mbit/s a 720p30. El H.264 de un móvil necesita
        // algo más que x264 para la misma calidad; aun así es ~2x menos que el MJPEG
        // a 640x480 y 5x menos que un MJPEG a 720p.
        private const val BITS_PER_PIXEL = 0.18
        private const val MIN_BITRATE = 1_000_000
        private const val MAX_BITRATE = 12_000_000
        // Los keyframes se piden a demanda (cliente nuevo / cliente atrasado), así que
        // los periódicos solo son una red de seguridad: espaciados para no meter un
        // pico de bitrate (y de latencia) cada pocos segundos.
        private const val I_FRAME_INTERVAL_S = 3

        private val MAGIC = byteArrayOf('D'.code.toByte(), 'E'.code.toByte(), 'H'.code.toByte(), '1'.code.toByte())
        private const val HEADER_BYTES = 4 + 1 + 2 + 8
        private const val FLAG_CONFIG = 1
        private const val FLAG_KEYFRAME = 2
        private const val FLAG_HEARTBEAT = 4
        private const val FLAG_FRONT_CAMERA = 8

        /** Frames en cola por cliente antes de considerarlo atrasado (~200 ms a 30 fps). */
        private const val MAX_QUEUED_FRAMES = 6
        /** Sin frames durante este tiempo se manda un latido para detectar clientes muertos. */
        private const val HEARTBEAT_MS = 1000L
        private const val MIN_KEYFRAME_REQUEST_INTERVAL_MS = 300L

        private val HEARTBEAT = H264Packet(buildWire(ByteArray(0), FLAG_HEARTBEAT, 0, 0), false, false)

        private fun buildWire(payload: ByteArray, flags: Int, rotation: Int, ptsUs: Long): ByteArray {
            val wire = ByteArray(HEADER_BYTES + payload.size)
            ByteBuffer.wrap(wire)              // big endian por defecto
                .putInt(payload.size)
                .put(flags.toByte())
                .putShort(rotation.toShort())
                .putLong(ptsUs)
                .put(payload)
            return wire
        }
    }

    /** Paquete ya serializado (cabecera + payload): se escribe igual para todos los clientes. */
    private class H264Packet(val wire: ByteArray, val isConfig: Boolean, val isKeyframe: Boolean)

    private class Client {
        val lock = ReentrantLock()
        val notEmpty = lock.newCondition()
        val queue = ArrayDeque<H264Packet>()
        var waitingKeyframe = true
        var closed = false
    }

    private val clientsLock = Any()
    private val clients = mutableListOf<Client>()
    private var lastConfig: H264Packet? = null
    private var lastKeyframeRequestMs = 0L

    @Volatile private var current: EncoderSession? = null
    @Volatile private var released = false
    /** Motivo por el que no se pudo crear el codificador (se informa a los clientes con 503). */
    @Volatile private var encoderError: String? = null
    private var nextSessionId = 0

    // ------------------------------------------------------------------
    // CameraX: superficie del Preview → codificador
    // ------------------------------------------------------------------

    /**
     * Llamar desde el `Preview.SurfaceProvider`. Crea un codificador del tamaño pedido.
     * [isFrontCamera] se marca en cada paquete (ver FLAG_FRONT_CAMERA).
     */
    fun onSurfaceRequested(request: SurfaceRequest, isFrontCamera: Boolean = false) {
        if (released) {
            request.willNotProvideSurface()
            return
        }
        val session = try {
            EncoderSession(nextSessionId++, request.resolution, isFrontCamera)
        } catch (e: Exception) {
            Log.e(TAG, "Could not create H.264 encoder for ${request.resolution}", e)
            encoderError = "This phone could not start its H.264 encoder " +
                "(${request.resolution}). Use MJPEG."
            request.willNotProvideSurface()
            return
        }
        encoderError = null

        request.setTransformationInfoListener(callbackExecutor) { info ->
            session.baseRotation = info.rotationDegrees
        }

        synchronized(clientsLock) {
            current = session
            // Frames y configuración del codificador anterior ya no sirven.
            lastConfig = null
            for (c in clients) c.lock.withLock { c.waitingKeyframe = true }
            session.setSuspended(clients.isEmpty())
        }
        session.start()

        request.provideSurface(session.surface, callbackExecutor) {
            // CameraX ya no escribe en la superficie: ahora sí se puede liberar.
            session.release()
            synchronized(clientsLock) { if (current === session) current = null }
        }
        Log.d(TAG, "H.264 encoder ready: ${request.resolution} @ ${session.bitrate / 1000} kbit/s")
    }

    /** Cierra todos los clientes. El codificador se libera cuando CameraX suelta su superficie. */
    fun release() {
        released = true
        synchronized(clientsLock) {
            for (c in clients) c.lock.withLock {
                c.closed = true
                c.notEmpty.signalAll()
            }
            clients.clear()
        }
    }

    // ------------------------------------------------------------------
    // HTTP: GET /h264
    // ------------------------------------------------------------------

    fun newResponse(): NanoHTTPD.Response {
        val error = encoderError
        if (error != null) {
            return NanoHTTPD.newFixedLengthResponse(
                NanoHTTPD.Response.Status.SERVICE_UNAVAILABLE, "text/plain", error
            )
        }
        return StreamResponse()
    }

    /**
     * Respuesta que escribe el stream ella misma: cada paquete sale en UN solo write()
     * (cabecera + datos juntos) seguido de flush. Con el chunked de NanoHTTPD cada
     * bloque de 16 KB se convertía en 3 writes, dos de ellos de 2-6 bytes que, con
     * TCP_NODELAY, podían viajar como paquetes sueltos.
     */
    private inner class StreamResponse :
        NanoHTTPD.Response(NanoHTTPD.Response.Status.OK, CONTENT_TYPE, null, 0) {
        init {
            // NanoHTTPD cierra el socket al volver de send() si ve esta cabecera.
            addHeader("Connection", "close")
        }

        override fun send(outputStream: OutputStream) {
            val client = register() ?: return
            try {
                val head = (
                    "HTTP/1.1 200 OK\r\n" +
                    "Content-Type: $CONTENT_TYPE\r\n" +
                    "Cache-Control: no-cache, no-store\r\n" +
                    "Connection: close\r\n\r\n"
                ).toByteArray(Charsets.US_ASCII)
                outputStream.write(head + MAGIC)
                outputStream.flush()

                while (true) {
                    val packet = take(client) ?: break
                    outputStream.write(packet.wire)
                    outputStream.flush()
                    if (packet !== HEARTBEAT && !packet.isConfig) onFrameSent()
                }
            } catch (_: IOException) {
                // El cliente se ha ido.
            } finally {
                unregister(client)
            }
        }
    }

    // ------------------------------------------------------------------
    // Clientes
    // ------------------------------------------------------------------

    private fun register(): Client? {
        val client = Client()
        val first: Boolean
        synchronized(clientsLock) {
            if (released) return null
            clients.add(client)
            lastConfig?.let { client.queue.addLast(it) }
            first = clients.size == 1
            if (first) current?.setSuspended(false)
        }
        requestKeyframe(force = true)
        Log.d(TAG, "H.264 client connected (first=$first)")
        return client
    }

    private fun unregister(client: Client) {
        synchronized(clientsLock) {
            client.lock.withLock {
                client.closed = true
                client.queue.clear()
            }
            clients.remove(client)
            if (clients.isEmpty()) current?.setSuspended(true)
        }
        Log.d(TAG, "H.264 client disconnected")
    }

    /** Siguiente paquete para el cliente, un latido si no hay nada en un rato, o null si se cerró. */
    private fun take(client: Client): H264Packet? = client.lock.withLock {
        var remainingNs = TimeUnit.MILLISECONDS.toNanos(HEARTBEAT_MS)
        while (client.queue.isEmpty() && !client.closed) {
            if (remainingNs <= 0L) return@withLock HEARTBEAT
            remainingNs = client.notEmpty.awaitNanos(remainingNs)
        }
        if (client.closed) null else client.queue.removeFirst()
    }

    private fun publish(session: EncoderSession, packet: H264Packet) {
        var needKeyframe = false
        synchronized(clientsLock) {
            if (session !== current) return       // restos de un codificador ya sustituido
            if (packet.isConfig) lastConfig = packet

            for (c in clients) c.lock.withLock {
                if (c.closed) return@withLock
                if (packet.isConfig) {
                    c.queue.addLast(packet)
                    c.waitingKeyframe = true
                    c.notEmpty.signal()
                    return@withLock
                }
                if (c.waitingKeyframe) {
                    if (!packet.isKeyframe) {
                        needKeyframe = true
                        return@withLock
                    }
                    c.waitingKeyframe = false
                } else if (c.queue.size >= MAX_QUEUED_FRAMES) {
                    // Cliente atrasado: tirar su cola y reanudar desde un keyframe.
                    c.queue.clear()
                    lastConfig?.let { c.queue.addLast(it) }
                    if (!packet.isKeyframe) {
                        c.waitingKeyframe = true
                        needKeyframe = true
                        c.notEmpty.signal()
                        return@withLock
                    }
                }
                c.queue.addLast(packet)
                c.notEmpty.signal()
            }
        }
        if (needKeyframe) requestKeyframe(force = false)
    }

    private fun requestKeyframe(force: Boolean) {
        val now = SystemClock.elapsedRealtime()
        synchronized(clientsLock) {
            if (!force && now - lastKeyframeRequestMs < MIN_KEYFRAME_REQUEST_INTERVAL_MS) return
            lastKeyframeRequestMs = now
        }
        current?.requestKeyframe()
    }

    // ------------------------------------------------------------------
    // Codificador
    // ------------------------------------------------------------------

    private inner class EncoderSession(val id: Int, val size: Size, val isFrontCamera: Boolean) {
        val bitrate = (size.width * size.height * FRAME_RATE * BITS_PER_PIXEL).toInt()
            .coerceIn(MIN_BITRATE, MAX_BITRATE)
        val codec: MediaCodec
        val surface: Surface

        @Volatile var baseRotation = 0
        @Volatile private var running = true
        private var drainThread: Thread? = null
        private val releaseLock = Any()
        private var isReleased = false

        init {
            // Primero con las claves de baja latencia; si el codificador las rechaza,
            // se reintenta con una configuración básica.
            var created: Pair<MediaCodec, Surface>? = null
            var lastError: Exception? = null
            for (lowLatency in listOf(true, false)) {
                try {
                    created = createCodec(lowLatency)
                    break
                } catch (e: Exception) {
                    lastError = e
                    Log.w(TAG, "Encoder configure failed (lowLatency=$lowLatency)", e)
                }
            }
            val (c, s) = created ?: throw lastError ?: IllegalStateException("No H.264 encoder")
            codec = c
            surface = s
        }

        private fun createCodec(lowLatency: Boolean): Pair<MediaCodec, Surface> {
            val format = MediaFormat.createVideoFormat(MIME, size.width, size.height).apply {
                setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
                setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
                setInteger(MediaFormat.KEY_FRAME_RATE, FRAME_RATE)
                setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, I_FRAME_INTERVAL_S)
                if (lowLatency) {
                    setInteger(MediaFormat.KEY_PRIORITY, 0)              // tiempo real
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0)
                    }
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        setInteger(MediaFormat.KEY_LATENCY, 1)
                    }
                }
            }
            val codec = MediaCodec.createEncoderByType(MIME)
            var surface: Surface? = null
            try {
                codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
                surface = codec.createInputSurface()
                codec.start()
                return codec to surface
            } catch (e: Exception) {
                surface?.release()
                codec.release()
                throw e
            }
        }

        fun start() {
            drainThread = Thread({ drainLoop() }, "H264Drain-$id").also { it.start() }
        }

        fun setSuspended(suspended: Boolean) {
            try {
                codec.setParameters(Bundle().apply {
                    putInt(MediaCodec.PARAMETER_KEY_SUSPEND, if (suspended) 1 else 0)
                })
            } catch (e: IllegalStateException) {
                // Codificador ya liberado
            }
        }

        fun requestKeyframe() {
            try {
                codec.setParameters(Bundle().apply {
                    putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
                })
            } catch (e: IllegalStateException) {
                // Codificador ya liberado
            }
        }

        private fun totalRotation(): Int = (baseRotation + manualRotation()).mod(360)

        private fun drainLoop() {
            val info = MediaCodec.BufferInfo()
            while (running) {
                val index = try {
                    codec.dequeueOutputBuffer(info, 20_000)
                } catch (e: IllegalStateException) {
                    if (running) Log.e(TAG, "Encoder failed", e)
                    break
                }
                when {
                    index >= 0 -> {
                        val buffer = codec.getOutputBuffer(index)
                        if (buffer != null && info.size > 0) {
                            val payload = ByteArray(info.size)
                            buffer.position(info.offset)
                            buffer.limit(info.offset + info.size)
                            buffer.get(payload)
                            val isConfig = info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0
                            val isKey = info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME != 0
                            emit(payload, isConfig, isKey, info.presentationTimeUs)
                        }
                        codec.releaseOutputBuffer(index, false)
                        if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) break
                    }
                    index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                        // Algunos codificadores solo dan SPS/PPS aquí (csd-0/csd-1) y no
                        // como buffer CODEC_CONFIG. Si llegan por ambas vías, se repiten: inocuo.
                        val format = codec.outputFormat
                        val csd0 = format.getByteBuffer("csd-0")
                        val csd1 = format.getByteBuffer("csd-1")
                        if (csd0 != null) {
                            val config = ByteArray(csd0.remaining() + (csd1?.remaining() ?: 0))
                            csd0.get(config, 0, csd0.remaining())
                            csd1?.get(config, config.size - csd1.remaining(), csd1.remaining())
                            emit(config, isConfig = true, isKey = false, ptsUs = 0)
                        }
                    }
                }
            }
        }

        private fun emit(payload: ByteArray, isConfig: Boolean, isKey: Boolean, ptsUs: Long) {
            val flags = (if (isConfig) FLAG_CONFIG else 0) or
                (if (isKey) FLAG_KEYFRAME else 0) or
                (if (isFrontCamera) FLAG_FRONT_CAMERA else 0)
            val wire = buildWire(payload, flags, totalRotation(), ptsUs)
            publish(this, H264Packet(wire, isConfig, isKey))
        }

        fun release() {
            synchronized(releaseLock) {
                if (isReleased) return
                isReleased = true
            }
            running = false
            drainThread?.join(500)
            try { codec.stop() } catch (_: Exception) {}
            try { codec.release() } catch (_: Exception) {}
            surface.release()
            Log.d(TAG, "H.264 encoder $id released")
        }
    }
}
