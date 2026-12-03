package com.dralit.DeskEye

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CaptureRequest
import android.net.wifi.WifiManager
import android.os.Build
import android.os.PowerManager
import android.util.Log
import android.util.Range
import android.util.Size
import androidx.camera.camera2.interop.Camera2CameraInfo
import androidx.camera.camera2.interop.Camera2Interop
import androidx.camera.camera2.interop.ExperimentalCamera2Interop
import androidx.camera.core.CameraSelector
import androidx.camera.core.ExtendableBuilder
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.core.resolutionselector.AspectRatioStrategy
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleService
import fi.iki.elonen.NanoHTTPD
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import java.io.IOException
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class CameraService : LifecycleService() {

    companion object {
        private const val TAG = "CameraService"
        private const val CHANNEL_ID = "CameraServiceChannel"
        private const val NOTIFICATION_ID = 1
        
        private val _isRunning = MutableStateFlow(false)
        val isRunning: StateFlow<Boolean> = _isRunning

        private val _framesServed = MutableStateFlow(0L)
        val framesServed: StateFlow<Long> = _framesServed

        private val _port = MutableStateFlow(4444)
        val port: StateFlow<Int> = _port

        private val _isBackCamera = MutableStateFlow(true)
        val isBackCamera: StateFlow<Boolean> = _isBackCamera

        private val _previewFrame = MutableStateFlow<JpegFrame?>(null)
        val previewFrame: StateFlow<JpegFrame?> = _previewFrame

        /** true mientras algún PC está recibiendo el micrófono (se muestra en la app). */
        private val _micActive = MutableStateFlow(false)
        val micActive: StateFlow<Boolean> = _micActive

        const val ACTION_TOGGLE_CAMERA = "com.dralit.DeskEye.TOGGLE_CAMERA"
        const val ACTION_ROTATE_RIGHT  = "com.dralit.DeskEye.ROTATE_RIGHT"
        const val ACTION_ROTATE_LEFT   = "com.dralit.DeskEye.ROTATE_LEFT"

        private const val TARGET_FPS = 30
        private const val JPEG_QUALITY = 70
        /** Flujo YUV para MJPEG y la previsualización: 16:9 como el H.264 (sensor, apaisado). */
        private val MJPEG_TARGET_SIZE = Size(960, 540)

        private const val MIN_SMOOTH_FPS = 24
    }

    private lateinit var cameraExecutor: ExecutorService
    /** Crea los codificadores H.264 fuera del hilo principal (tarda decenas de ms). */
    private lateinit var encoderExecutor: ExecutorService
    private lateinit var h264Streamer: H264Streamer
    private lateinit var audioStreamer: AudioStreamer
    private var mjpegServer: MjpegHttpServer? = null
    private val frameRepository = FrameRepository()
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    @Volatile
    private var manualRotationOffset = 0

    private var lastFrameTimestampNs = 0L
    private val minFrameIntervalNs = 1_000_000_000L / TARGET_FPS * 9 / 10

    override fun onCreate() {
        super.onCreate()
        cameraExecutor = Executors.newSingleThreadExecutor()
        encoderExecutor = Executors.newSingleThreadExecutor()
        h264Streamer = H264Streamer(
            // La liberación del codificador llega cuando CameraX suelta la superficie,
            // a veces después de onDestroy: el hilo principal siempre sigue vivo.
            callbackExecutor = ContextCompat.getMainExecutor(this),
            manualRotation = { manualRotationOffset },
            onFrameSent = { _framesServed.update { it + 1 } }
        )
        audioStreamer = AudioStreamer(this) { active ->
            _micActive.value = active
            // La notificación dice cuándo se está usando el micrófono (además del
            // indicador del sistema): lo exige Google Play para el micrófono.
            if (_isRunning.value) updateNotification()
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        super.onStartCommand(intent, flags, startId)
        
        when (intent?.action) {
            ACTION_TOGGLE_CAMERA -> {
                _isBackCamera.value = !_isBackCamera.value
                if (_isRunning.value) {
                    bindCamera()
                }
            }
            ACTION_ROTATE_RIGHT -> {
                rotateRight()
            }
            ACTION_ROTATE_LEFT -> {
                rotateLeft()
            }
            else -> {
                val port = intent?.getIntExtra("port", 4444) ?: 4444
                _port.value = port
                
                startForegroundService(port)
                startCameraAndServer(port)
            }
        }
        
        return START_STICKY
    }

    fun rotateRight() {
        manualRotationOffset = (manualRotationOffset + 90).mod(360)
        Log.d(TAG, "Rotated right: current offset=$manualRotationOffset°")
    }

    fun rotateLeft() {
        manualRotationOffset = (manualRotationOffset - 90).mod(360)
        Log.d(TAG, "Rotated left: current offset=$manualRotationOffset°")
    }

    private fun buildNotification(): Notification {
        val port = _port.value
        val text = if (_micActive.value) {
            "Camera and microphone in use by your PC · port $port"
        } else {
            "Camera stream active on port $port"
        }
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("DeskEye is broadcasting")
            .setContentText(text)
            .setSmallIcon(R.mipmap.deskeyelogo)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun updateNotification() {
        try {
            getSystemService(NotificationManager::class.java)
                .notify(NOTIFICATION_ID, buildNotification())
        } catch (e: SecurityException) {
            // Sin permiso de notificaciones (Android 13+): el indicador del sistema sigue ahí.
        }
    }

    private fun startForegroundService(port: Int) {
        createNotificationChannel()
        val notification = buildNotification()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            // El tipo "microphone" solo se declara si hay permiso: en Android 14+ pedirlo
            // sin RECORD_AUDIO lanza SecurityException. Sin él, se emite solo vídeo.
            // (Antes de Android 11 no existe ni hace falta: el micrófono no estaba restringido.)
            var types = ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && audioStreamer.hasPermission()) {
                types = types or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            }
            startForeground(NOTIFICATION_ID, notification, types)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }

        acquireLocks()
    }


    private fun acquireLocks() {
        if (wakeLock?.isHeld != true) {
            val powerManager = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = powerManager.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK, "DeskEye::CameraWakeLock"
            ).apply {
                setReferenceCounted(false)
                acquire()
            }
        }

        if (wifiLock?.isHeld != true) {
            val wifiManager = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            // FULL_LOW_LATENCY existe desde API 29; en versiones anteriores se usa FULL_HIGH_PERF
            // (deprecado en API 34, donde ya no se usa).
            @Suppress("DEPRECATION")
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            wifiLock = wifiManager.createWifiLock(mode, "DeskEye::WifiLock").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
    }

    private fun releaseLocks() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
        wifiLock?.let { if (it.isHeld) it.release() }
        wifiLock = null
    }

    private fun startCameraAndServer(port: Int) {
        try {
            if (mjpegServer == null) {
                mjpegServer = MjpegHttpServer(
                    port = port,
                    frameRepository = frameRepository,
                    h264Streamer = h264Streamer,
                    audioStreamer = audioStreamer,
                    onToggle = {
                        _isBackCamera.value = !_isBackCamera.value
                        bindCamera()
                    },
                    onRotateRight = {
                        rotateRight()
                    },
                    onRotateLeft = {
                        rotateLeft()
                    }
                )
                mjpegServer?.start(NanoHTTPD.SOCKET_READ_TIMEOUT, false)
            }
            _isRunning.value = true
            _framesServed.value = 0
            _previewFrame.value = null
            
            bindCamera()

        } catch (e: IOException) {
            Log.e(TAG, "Server failed to start", e)
            stopSelf()
        }
    }

    private fun bindCamera() {
        val cameraProviderFuture = ProcessCameraProvider.getInstance(this)
        cameraProviderFuture.addListener({
            val cameraProvider = cameraProviderFuture.get()

            // Se fija aquí, una vez por configuración: así cada frame sabe de qué cámara
            // viene aunque el usuario cambie de cámara mientras aún llegan frames viejos.
            val isFrontCamera = !_isBackCamera.value
            val cameraSelector = if (isFrontCamera) {
                CameraSelector.DEFAULT_FRONT_CAMERA
            } else {
                CameraSelector.DEFAULT_BACK_CAMERA
            }

            val fpsRange = findSmoothFpsRange(cameraProvider, cameraSelector)

            // MJPEG (/stream) y previsualización en el propio móvil.
            //
            // MISMA proporción (16:9) que el flujo H.264. Con proporciones distintas algunos
            // HAL generan el segundo flujo a partir del encuadre del primero y lo deforman:
            // en un Pixel, el antiguo setTargetResolution(640x480) acababa en un YUV de
            // 1080x1080 sacado del encuadre 16:9 → imagen aplastada en el MJPEG y en la
            // previsualización. ResolutionSelector usa coordenadas del sensor (apaisado),
            // no las de la rotación del servicio, así que pide lo que dice.
            val analysisBuilder = ImageAnalysis.Builder()
                .setResolutionSelector(
                    sixteenByNineSelector(
                        MJPEG_TARGET_SIZE,
                        ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER
                    )
                )
                .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
            applyFpsRange(analysisBuilder, fpsRange)

            val imageAnalysis = analysisBuilder
                .build()
                .also {
                    it.setAnalyzer(cameraExecutor) { imageProxy ->
                        processFrame(imageProxy, isFrontCamera)
                    }
                }

            // H.264 (/h264): la cámara escribe directamente en la superficie del
            // codificador por hardware, sin pasar los píxeles por la CPU.
            val previewBuilder = Preview.Builder()
                .setResolutionSelector(
                    sixteenByNineSelector(
                        H264Streamer.TARGET_SIZE,
                        ResolutionStrategy.FALLBACK_RULE_CLOSEST_LOWER_THEN_HIGHER
                    )
                )
            applyFpsRange(previewBuilder, fpsRange)
            val h264Preview = previewBuilder.build().also {
                it.setSurfaceProvider(encoderExecutor) { request ->
                    h264Streamer.onSurfaceRequested(request, isFrontCamera)
                }
            }

            try {
                cameraProvider.unbindAll()
                cameraProvider.bindToLifecycle(this, cameraSelector, h264Preview, imageAnalysis)
                Log.d(
                    TAG,
                    "Streams: H.264 ${h264Preview.resolutionInfo?.resolution}, " +
                        "MJPEG ${imageAnalysis.resolutionInfo?.resolution}"
                )
            } catch (exc: Exception) {
                // Muy raro (Preview + YUV es una combinación garantizada), pero si el
                // dispositivo no la admite, al menos que siga funcionando el MJPEG.
                Log.e(TAG, "Binding Preview(H.264) + ImageAnalysis failed; MJPEG only", exc)
                try {
                    cameraProvider.unbindAll()
                    cameraProvider.bindToLifecycle(this, cameraSelector, imageAnalysis)
                } catch (exc2: Exception) {
                    Log.e(TAG, "Use case binding failed", exc2)
                }
            }
        }, ContextCompat.getMainExecutor(this))
    }


    /** Selector 16:9 (tamaño en coordenadas del sensor), común a todos los flujos. */
    private fun sixteenByNineSelector(size: Size, fallbackRule: Int): ResolutionSelector =
        ResolutionSelector.Builder()
            .setAspectRatioStrategy(AspectRatioStrategy.RATIO_16_9_FALLBACK_AUTO_STRATEGY)
            .setResolutionStrategy(ResolutionStrategy(size, fallbackRule))
            .build()

    @androidx.annotation.OptIn(markerClass = [ExperimentalCamera2Interop::class])
    private fun findSmoothFpsRange(
        cameraProvider: ProcessCameraProvider,
        cameraSelector: CameraSelector
    ): Range<Int>? {
        return try {
            val cameraInfo = cameraSelector.filter(cameraProvider.availableCameraInfos).firstOrNull()
                ?: return null
            val ranges = Camera2CameraInfo.from(cameraInfo).getCameraCharacteristic(
                CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES
            ) ?: return null

            ranges
                .filter { it.upper == TARGET_FPS && it.lower >= MIN_SMOOTH_FPS }
                .minByOrNull { it.lower }
        } catch (e: Exception) {
            Log.w(TAG, "Could not read AE fps ranges; using camera default", e)
            null
        }
    }

    /** Aplica el mismo rango de FPS a todos los casos de uso (comparten sesión de cámara). */
    @androidx.annotation.OptIn(markerClass = [ExperimentalCamera2Interop::class])
    private fun <T> applyFpsRange(builder: ExtendableBuilder<T>, range: Range<Int>?) {
        if (range == null) return
        Camera2Interop.Extender(builder).setCaptureRequestOption(
            CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, range
        )
        Log.d(TAG, "Requested AE fps range $range")
    }

    private fun processFrame(imageProxy: ImageProxy, isFrontCamera: Boolean) {
        // Comprimir a JPEG solo si alguien lo va a usar: un cliente MJPEG o la
        // previsualización de la app. Con solo clientes H.264 esto es gratis.
        if (!frameRepository.hasSubscribers && _previewFrame.subscriptionCount.value == 0) {
            imageProxy.close()
            return
        }

        val timestampNs = imageProxy.imageInfo.timestamp
        val elapsedNs = timestampNs - lastFrameTimestampNs
        if (lastFrameTimestampNs != 0L && elapsedNs >= 0 && elapsedNs < minFrameIntervalNs) {
            imageProxy.close()
            return
        }
        lastFrameTimestampNs = timestampNs

        try {
            val frame = ImageUtils.imageProxyToJpeg(
                imageProxy,
                quality = JPEG_QUALITY,
                additionalRotation = manualRotationOffset,
                isFrontCamera = isFrontCamera
            )
            frameRepository.updateFrame(frame)
            if (_previewFrame.subscriptionCount.value > 0) {
                _previewFrame.value = frame
            }
            _framesServed.value++
        } catch (e: Exception) {
            Log.e(TAG, "Error processing frame", e)
        } finally {
            imageProxy.close()
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val serviceChannel = NotificationChannel(
                CHANNEL_ID,
                "DeskEye Camera Service Channel",
                NotificationManager.IMPORTANCE_LOW
            )
            val manager = getSystemService(NotificationManager::class.java)
            manager.createNotificationChannel(serviceChannel)
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        mjpegServer?.stop()
        mjpegServer = null
        h264Streamer.release()
        audioStreamer.release()
        _micActive.value = false
        _isRunning.value = false
        _previewFrame.value = null
        cameraExecutor.shutdown()
        encoderExecutor.shutdown()
        releaseLocks()
        Log.d(TAG, "Service destroyed")
    }
}
