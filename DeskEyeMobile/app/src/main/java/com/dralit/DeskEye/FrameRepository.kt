package com.dralit.DeskEye

import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.asSharedFlow

/**
 * @param isFrontCamera el frame viene de la cámara frontal. Solo lo usa la previsualización
 *   del móvil, que lo muestra en espejo (como PreviewView); el stream NO se invierte.
 */
class JpegFrame(val jpeg: ByteArray, val rotationDegrees: Int, val isFrontCamera: Boolean = false)


class FrameRepository {

    private val _frames = MutableSharedFlow<JpegFrame>(
        replay = 1,
        extraBufferCapacity = 2,
        onBufferOverflow = BufferOverflow.DROP_OLDEST
    )

    /** Flujo de solo lectura de los frames JPEG más recientes. */
    val frames: SharedFlow<JpegFrame> = _frames.asSharedFlow()

    /** true si hay algún cliente MJPEG conectado (si no, no merece la pena comprimir JPEG). */
    val hasSubscribers: Boolean
        get() = _frames.subscriptionCount.value > 0


    fun updateFrame(frame: JpegFrame) {
        _frames.tryEmit(frame)
    }
}
