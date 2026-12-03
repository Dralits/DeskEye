package com.dralit.DeskEye

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AudioEffect
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Process
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import fi.iki.elonen.NanoHTTPD
import java.io.IOException
import java.io.OutputStream
import java.nio.ByteBuffer
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Micrófono del móvil servido en `GET /audio` (PCM sin comprimir: sin códec no hay
 * retardo de codificación, y 768 kbit/s es poco al lado del vídeo).
 *
 * El micrófono SOLO graba mientras hay algún cliente conectado (el sistema muestra
 * el indicador de micrófono y la notificación lo dice): se enciende con el primer
 * cliente y se apaga con el último.
 *
 * Se graba con la fuente VOICE_COMMUNICATION, que activa el procesado de voz del
 * teléfono (cancelación de eco, supresión de ruido, control de ganancia).
 *
 * Protocolo (cuerpo binario de la respuesta HTTP, la conexión se cierra al terminar):
 *
 *   "DEA1"                       4 bytes
 *   u32 frecuencia | u16 canales | u16 bits por muestra     (una vez)
 *   repetido por paquete:
 *     u32 longitud | u8 flags (4 = latido, sin datos) | u16 reservado | i64 timestamp µs
 *     PCM entero con signo, little endian
 */
class AudioStreamer(
    private val context: Context,
    /** Se llama al encender/apagar el micrófono (para la notificación y la UI). */
    private val onActiveChanged: (Boolean) -> Unit = {}
) {

    companion object {
        private const val TAG = "AudioStreamer"
        const val CONTENT_TYPE = "application/x-deskeye-pcm"

        const val SAMPLE_RATE = 48_000
        private const val CHANNELS = 1
        private const val BITS = 16
        /** 10 ms por paquete: poca latencia sin disparar el número de paquetes. */
        private const val FRAME_SAMPLES = SAMPLE_RATE / 100
        private const val FRAME_BYTES = FRAME_SAMPLES * CHANNELS * BITS / 8

        /** Paquetes en cola por cliente antes de tirar los más viejos (~200 ms). */
        private const val MAX_QUEUED_PACKETS = 20
        private const val HEARTBEAT_MS = 1000L

        private val MAGIC = byteArrayOf('D'.code.toByte(), 'E'.code.toByte(), 'A'.code.toByte(), '1'.code.toByte())
        private const val HEADER_BYTES = 4 + 1 + 2 + 8
        private const val FLAG_HEARTBEAT = 4

        private val HEARTBEAT = buildWire(ByteArray(0), 0, FLAG_HEARTBEAT, 0)

        private fun buildWire(pcm: ByteArray, length: Int, flags: Int, ptsUs: Long): ByteArray {
            val wire = ByteArray(HEADER_BYTES + length)
            ByteBuffer.wrap(wire)                  // big endian (cabecera); el PCM va tal cual (LE)
                .putInt(length)
                .put(flags.toByte())
                .putShort(0)
                .putLong(ptsUs)
                .put(pcm, 0, length)
            return wire
        }
    }

    private class Client {
        val lock = ReentrantLock()
        val notEmpty = lock.newCondition()
        val queue = ArrayDeque<ByteArray>()
        var closed = false
    }

    private val clientsLock = Any()
    private val clients = mutableListOf<Client>()
    @Volatile private var released = false

    // Captura. Cada sesión de grabación tiene su "generación": el hilo graba mientras
    // activeGeneration sea la suya. Así, si un cliente se va y otro llega enseguida,
    // el hilo viejo no puede confundirse y seguir grabando junto al nuevo.
    // (Se modifican bajo clientsLock.)
    @Volatile private var activeGeneration = 0          // 0 = micrófono apagado
    private var nextGeneration = 0

    fun hasPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED

    // ------------------------------------------------------------------
    // HTTP: GET /audio
    // ------------------------------------------------------------------

    fun newResponse(): NanoHTTPD.Response {
        if (!hasPermission()) {
            return NanoHTTPD.newFixedLengthResponse(
                NanoHTTPD.Response.Status.FORBIDDEN, "text/plain",
                "Microphone permission is not granted on the phone. " +
                    "Allow it in DeskEye (Start broadcast) and try again."
            )
        }
        return StreamResponse()
    }

    private inner class StreamResponse :
        NanoHTTPD.Response(NanoHTTPD.Response.Status.OK, CONTENT_TYPE, null, 0) {
        init {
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
                val format = ByteBuffer.allocate(8)
                    .putInt(SAMPLE_RATE).putShort(CHANNELS.toShort()).putShort(BITS.toShort())
                    .array()
                outputStream.write(head + MAGIC + format)
                outputStream.flush()

                while (true) {
                    val packet = take(client) ?: break
                    outputStream.write(packet)
                    outputStream.flush()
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
        synchronized(clientsLock) {
            if (released) return null
            clients.add(client)
            if (clients.size == 1) startCapture()
        }
        Log.d(TAG, "Audio client connected")
        return client
    }

    private fun unregister(client: Client) {
        synchronized(clientsLock) {
            client.lock.withLock {
                client.closed = true
                client.queue.clear()
            }
            clients.remove(client)
            if (clients.isEmpty()) stopCapture()
        }
        Log.d(TAG, "Audio client disconnected")
    }

    private fun take(client: Client): ByteArray? = client.lock.withLock {
        var remainingNs = TimeUnit.MILLISECONDS.toNanos(HEARTBEAT_MS)
        while (client.queue.isEmpty() && !client.closed) {
            if (remainingNs <= 0L) return@withLock HEARTBEAT
            remainingNs = client.notEmpty.awaitNanos(remainingNs)
        }
        if (client.closed) null else client.queue.removeFirst()
    }

    private fun publish(packet: ByteArray) {
        synchronized(clientsLock) {
            for (c in clients) c.lock.withLock {
                if (c.closed) return@withLock
                // En audio sí se pueden tirar paquetes sueltos: mejor un pequeño salto
                // que acumular retraso si el PC no da abasto.
                while (c.queue.size >= MAX_QUEUED_PACKETS) c.queue.removeFirst()
                c.queue.addLast(packet)
                c.notEmpty.signal()
            }
        }
    }

    /** Cierra todos los clientes (y con ello apaga el micrófono). */
    fun release() {
        synchronized(clientsLock) {
            released = true
            for (c in clients) c.lock.withLock {
                c.closed = true
                c.notEmpty.signalAll()
            }
        }
    }

    // ------------------------------------------------------------------
    // Captura del micrófono
    // ------------------------------------------------------------------

    /** Llamar con clientsLock tomado. */
    private fun startCapture() {
        if (activeGeneration != 0) return
        val generation = ++nextGeneration
        activeGeneration = generation
        Thread({ captureLoop(generation) }, "AudioCapture-$generation").start()
        onActiveChanged(true)
    }

    /** Llamar con clientsLock tomado. */
    private fun stopCapture() {
        if (activeGeneration == 0) return
        // El hilo ve el cambio en ≤10 ms (lo que tarda una lectura) y libera el micrófono.
        activeGeneration = 0
        onActiveChanged(false)
    }

    /** No se pudo grabar: apagar y cerrar los clientes para que el PC reintente más tarde. */
    private fun captureFailed(generation: Int) {
        synchronized(clientsLock) {
            if (activeGeneration != generation) return
            activeGeneration = 0
            onActiveChanged(false)
            for (c in clients) c.lock.withLock {
                c.closed = true
                c.notEmpty.signalAll()
            }
        }
    }

    @SuppressLint("MissingPermission")   // comprobado en newResponse()/hasPermission()
    private fun captureLoop(generation: Int) {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)

        val minBuffer = AudioRecord.getMinBufferSize(
            SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        val record = try {
            if (!hasPermission()) throw SecurityException("RECORD_AUDIO not granted")
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minBuffer, FRAME_BYTES * 4)
            ).also {
                if (it.state != AudioRecord.STATE_INITIALIZED) {
                    it.release()
                    throw IllegalStateException("AudioRecord not initialized")
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Could not open the microphone", e)
            captureFailed(generation)
            return
        }

        val effects = enableVoiceEffects(record.audioSessionId)
        val buffer = ByteArray(FRAME_BYTES)
        try {
            record.startRecording()
            Log.d(TAG, "Microphone on (${SAMPLE_RATE} Hz, effects=${effects.size})")
            while (activeGeneration == generation) {
                val n = record.read(buffer, 0, FRAME_BYTES)   // bloquea ~10 ms
                if (n > 0) {
                    if (activeGeneration != generation) break
                    val ptsUs = SystemClock.elapsedRealtimeNanos() / 1000
                    publish(buildWire(buffer, n, 0, ptsUs))
                } else if (n < 0) {
                    Log.w(TAG, "AudioRecord.read error $n")
                    captureFailed(generation)
                    break
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Microphone capture failed", e)
            captureFailed(generation)
        } finally {
            try { record.stop() } catch (_: Exception) {}
            record.release()
            effects.forEach { try { it.release() } catch (_: Exception) {} }
            Log.d(TAG, "Microphone off")
        }
    }

    /**
     * VOICE_COMMUNICATION ya suele traer estos efectos; se activan explícitamente
     * por si el fabricante no lo hace.
     */
    private fun enableVoiceEffects(sessionId: Int): List<AudioEffect> {
        val effects = mutableListOf<AudioEffect>()
        try {
            if (NoiseSuppressor.isAvailable()) {
                NoiseSuppressor.create(sessionId)?.let { it.enabled = true; effects += it }
            }
            if (AcousticEchoCanceler.isAvailable()) {
                AcousticEchoCanceler.create(sessionId)?.let { it.enabled = true; effects += it }
            }
            if (AutomaticGainControl.isAvailable()) {
                AutomaticGainControl.create(sessionId)?.let { it.enabled = true; effects += it }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Could not enable voice effects", e)
        }
        return effects
    }
}
