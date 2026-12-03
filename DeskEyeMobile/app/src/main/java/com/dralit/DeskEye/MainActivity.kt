package com.dralit.DeskEye

import android.Manifest
import android.graphics.Bitmap
import android.graphics.Matrix
import android.graphics.Paint
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
import android.util.Size
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.camera.core.CameraSelector
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material.icons.automirrored.filled.RotateLeft
import androidx.compose.material.icons.automirrored.filled.RotateRight
import androidx.compose.material.icons.filled.FlipCameraAndroid
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material.icons.filled.Visibility
import androidx.compose.material.icons.filled.VisibilityOff
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.repeatOnLifecycle
import com.dralit.DeskEye.ui.theme.DeskEyeTheme
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.withContext
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class MainActivity : ComponentActivity() {

    private val viewModel: CameraViewModel by viewModels()
    private val cameraExecutor: ExecutorService = Executors.newSingleThreadExecutor()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            DeskEyeTheme {
                Surface(
                    modifier = Modifier.fillMaxSize(),
                    color = MaterialTheme.colorScheme.background
                ) {
                    DeskEyeApp(viewModel = viewModel)
                }
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        cameraExecutor.shutdown()
    }
}

@Composable
fun DeskEyeApp(viewModel: CameraViewModel) {
    val context = LocalContext.current
    val uiState by viewModel.uiState.collectAsState()

    var hasCameraPermission by remember {
        mutableStateOf(
            ContextCompat.checkSelfPermission(
                context, Manifest.permission.CAMERA
            ) == PackageManager.PERMISSION_GRANTED
        )
    }

    var hasNotificationPermission by remember {
        mutableStateOf(
            if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU) {
                ContextCompat.checkSelfPermission(
                    context, Manifest.permission.POST_NOTIFICATIONS
                ) == PackageManager.PERMISSION_GRANTED
            } else true
        )
    }

    val permissionLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestMultiplePermissions()
    ) { permissions ->
        hasCameraPermission = permissions[Manifest.permission.CAMERA] ?: hasCameraPermission
        hasNotificationPermission = permissions[Manifest.permission.POST_NOTIFICATIONS] ?: hasNotificationPermission
    }

    androidx.compose.runtime.LaunchedEffect(Unit) {
        val permissions = mutableListOf(Manifest.permission.CAMERA)
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU) {
            permissions.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        permissionLauncher.launch(permissions.toTypedArray())
    }

    var portInput by remember { mutableStateOf("4444") }

    // El micrófono se pide al empezar a emitir (en contexto, como pide Google Play) y
    // es opcional: se emita con o sin él. El servicio solo lo enciende cuando un PC
    // lo pide, y lo indica en la notificación y en la tarjeta de estado.
    val startWithMicPermission = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.RequestPermission()
    ) { _ ->
        viewModel.startServer(portInput.toIntOrNull() ?: 4444)
    }
    var showStreamPreview by rememberSaveable { mutableStateOf(true) }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(16.dp),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Text(
            text = "DeskEye",
            style = MaterialTheme.typography.headlineMedium,
            fontWeight = FontWeight.Bold,
            modifier = Modifier.padding(vertical = 12.dp)
        )

        if (hasCameraPermission) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .weight(1f)
                    .clip(MaterialTheme.shapes.large),
                contentAlignment = Alignment.Center
            ) {
                if (!uiState.isServerRunning) {
                    val isBack by CameraService.isBackCamera.collectAsState()
                    CameraPreview(
                        modifier = Modifier.fillMaxSize(),
                        isBackCamera = isBack
                    )
                } else if (showStreamPreview) {
                    StreamPreview(modifier = Modifier.fillMaxSize())
                } else {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Icon(
                            imageVector = Icons.Default.PlayArrow,
                            contentDescription = null,
                            modifier = Modifier.size(64.dp),
                            tint = Color(0xFF3B82F6)
                        )
                        Spacer(Modifier.height(8.dp))
                        Text(
                            "Streaming active",
                            style = MaterialTheme.typography.titleLarge,
                            fontWeight = FontWeight.Bold
                        )
                        Text(
                            "Preview hidden to save battery",
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }

                if (uiState.isServerRunning) {
                    IconButton(
                        onClick = { showStreamPreview = !showStreamPreview },
                        modifier = Modifier
                            .align(Alignment.TopEnd)
                            .padding(8.dp)
                            .background(Color.Black.copy(alpha = 0.45f), CircleShape)
                    ) {
                        Icon(
                            imageVector = if (showStreamPreview) Icons.Default.VisibilityOff else Icons.Default.Visibility,
                            contentDescription = if (showStreamPreview) "Hide preview" else "Show preview",
                            tint = Color.White
                        )
                    }
                }
            }

            Spacer(modifier = Modifier.height(16.dp))
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                OutlinedTextField(
                    value = portInput,
                    onValueChange = { if (it.length <= 5) portInput = it.filter(Char::isDigit) },
                    label = { Text("Port") },
                    singleLine = true,
                    enabled = !uiState.isServerRunning,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    modifier = Modifier.weight(1f)
                )
                Button(
                    onClick = { viewModel.rotateLeft() },
                    shape = MaterialTheme.shapes.medium,
                    modifier = Modifier.height(56.dp)
                ) {
                    Icon(
                        imageVector = Icons.AutoMirrored.Filled.RotateLeft,
                        contentDescription = "Rotar 90° izquierda"
                    )
                }
                Button(
                    onClick = { viewModel.rotateRight() },
                    shape = MaterialTheme.shapes.medium,
                    modifier = Modifier.height(56.dp)
                ) {
                    Icon(
                        imageVector = Icons.AutoMirrored.Filled.RotateRight,
                        contentDescription = "Rotar 90° derecha"
                    )
                }
                Button(
                    onClick = { viewModel.toggleCamera() },
                    shape = MaterialTheme.shapes.medium,
                    modifier = Modifier.height(56.dp)
                ) {
                    Icon(
                        imageVector = Icons.Default.FlipCameraAndroid,
                        contentDescription = "Cambiar cámara"
                    )
                }
            }
            Spacer(modifier = Modifier.height(12.dp))

            ServerStatusCard(uiState = uiState)

            Spacer(modifier = Modifier.height(16.dp))

            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Button(
                    onClick = {
                        val micGranted = ContextCompat.checkSelfPermission(
                            context, Manifest.permission.RECORD_AUDIO
                        ) == PackageManager.PERMISSION_GRANTED
                        if (micGranted) {
                            viewModel.startServer(portInput.toIntOrNull() ?: 4444)
                        } else {
                            // Si el usuario ya lo denegó del todo, el sistema responde al
                            // instante sin diálogo y se emite solo vídeo.
                            startWithMicPermission.launch(Manifest.permission.RECORD_AUDIO)
                        }
                    },
                    enabled = !uiState.isServerRunning,
                    colors = ButtonDefaults.buttonColors(
                        containerColor = Color(0xFF3B82F6),
                        contentColor = Color.White
                    )
                ) {
                    Icon(Icons.Default.PlayArrow, contentDescription = null)
                    Spacer(Modifier.width(6.dp))
                    Text("Start broadcast")
                }
                OutlinedButton(
                    onClick = { viewModel.stopServer() },
                    enabled = uiState.isServerRunning,
                    colors = ButtonDefaults.outlinedButtonColors(
                        contentColor = Color.Red
                    )
                ) {
                    Icon(Icons.Default.Stop, contentDescription = null)
                    Spacer(Modifier.width(6.dp))
                    Text("Stop broadcast")
                }
            }

            Spacer(modifier = Modifier.height(8.dp))
        } else {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .weight(1f),
                contentAlignment = Alignment.Center
            ) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text("Camera permission is required to continue.")
                    Spacer(Modifier.height(12.dp))
                    Button(onClick = { 
                        val permissions = mutableListOf(Manifest.permission.CAMERA)
                        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.TIRAMISU) {
                            permissions.add(Manifest.permission.POST_NOTIFICATIONS)
                        }
                        permissionLauncher.launch(permissions.toTypedArray()) 
                    }) {
                        Text("Grant permission")
                    }
                }
            }
        }
    }
}

@Composable
fun ServerStatusCard(uiState: CameraUiState) {
    val clipboardManager = LocalClipboardManager.current

    Card(modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                val indicatorColor = if (uiState.isServerRunning) {
                    MaterialTheme.colorScheme.primary
                } else {
                    MaterialTheme.colorScheme.outline
                }
                Box(
                    modifier = Modifier
                        .size(10.dp)
                        .clip(CircleShape)
                        .background(indicatorColor)
                )
                Spacer(Modifier.width(8.dp))
                Text(
                    text = if (uiState.isServerRunning) "Active broadcast" else "Broadcast stopped",
                    style = MaterialTheme.typography.titleMedium
                )
            }

            Spacer(Modifier.height(8.dp))

            if (uiState.isServerRunning) {
                Text("Device information:", style = MaterialTheme.typography.labelMedium)
                Row(verticalAlignment = Alignment.CenterVertically) {
                    SelectionContainer(modifier = Modifier.weight(1f)) {
                        Text(
                            text = "IP: " + uiState.ipAddress,
                            style = MaterialTheme.typography.bodyLarge,
                            fontWeight = FontWeight.SemiBold
                        )
                    }
                    IconButton(onClick = {
                        clipboardManager.setText(AnnotatedString(uiState.ipAddress))
                    }) {
                        Icon(Icons.Default.ContentCopy, contentDescription = "Copy IP")
                    }
                }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    SelectionContainer(modifier = Modifier.weight(1f)) {
                        Text(
                            text = "Port: " + uiState.port,
                            style = MaterialTheme.typography.bodyLarge,
                            fontWeight = FontWeight.SemiBold
                        )
                    }
                    IconButton(onClick = {
                        clipboardManager.setText(AnnotatedString(uiState.port.toString()))
                    }) {
                        Icon(Icons.Default.ContentCopy, contentDescription = "Copy Port")
                    }
                }
                if (uiState.micActive) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Icon(
                            Icons.Default.Mic,
                            contentDescription = null,
                            tint = MaterialTheme.colorScheme.primary
                        )
                        Spacer(Modifier.width(6.dp))
                        Text(
                            "Microphone in use by your PC",
                            style = MaterialTheme.typography.bodyMedium,
                            fontWeight = FontWeight.SemiBold
                        )
                    }
                }
                Spacer(Modifier.height(4.dp))
                Text(
                    "Use this information in PC app to connect the camera, " +
                            "your PC must be connected to the same WiFi.",
                    style = MaterialTheme.typography.bodySmall,
                    modifier = Modifier.padding(top = 4.dp)
                )
            } else {
                Text(
                    "Press \"Start broadcast\" to start sharing the camera",
                    style = MaterialTheme.typography.bodyMedium
                )
            }

            uiState.errorMessage?.let { message ->
                Spacer(Modifier.height(8.dp))
                Text(
                    message,
                    color = MaterialTheme.colorScheme.error,
                    style = MaterialTheme.typography.bodySmall
                )
            }
        }
    }
}

private const val PREVIEW_BUFFERS = 3

private class PreviewFrame(val bitmap: Bitmap, val rotationDegrees: Int, val mirrored: Boolean)

@Composable
fun StreamPreview(modifier: Modifier = Modifier) {
    val lifecycleOwner = LocalLifecycleOwner.current
    val latest = remember { mutableStateOf<PreviewFrame?>(null) }
    val hasFrame by remember { derivedStateOf { latest.value != null } }
    val bufferPool = remember { arrayOfNulls<Bitmap>(PREVIEW_BUFFERS) }
    val paint = remember { Paint(Paint.FILTER_BITMAP_FLAG) }
    val matrix = remember { Matrix() }

    LaunchedEffect(lifecycleOwner) {
        lifecycleOwner.repeatOnLifecycle(Lifecycle.State.STARTED) {
            var slot = 0
            CameraService.previewFrame
                .filterNotNull()
                .collect { frame ->
                    val bitmap = withContext(Dispatchers.Default) {
                        ImageUtils.decodeJpeg(frame, bufferPool[slot])
                    }
                    if (bitmap != null) {
                        bufferPool[slot] = bitmap
                        // La frontal se ve en espejo, igual que en PreviewView antes de
                        // pulsar Start (si no, la imagen "da la vuelta" al empezar a emitir).
                        latest.value = PreviewFrame(bitmap, frame.rotationDegrees, frame.isFrontCamera)
                        slot = (slot + 1) % PREVIEW_BUFFERS
                    }
                }
        }
    }

    Box(
        modifier = modifier.background(Color.Black),
        contentAlignment = Alignment.Center
    ) {
        Canvas(modifier = Modifier.fillMaxSize()) {
            // Leer `latest` AQUÍ (fase de dibujo) hace que cada frame solo redibuje.
            val frame = latest.value ?: return@Canvas
            val bitmap = frame.bitmap
            val sideways = frame.rotationDegrees == 90 || frame.rotationDegrees == 270
            val shownW = (if (sideways) bitmap.height else bitmap.width).toFloat()
            val shownH = (if (sideways) bitmap.width else bitmap.height).toFloat()
            val scale = minOf(size.width / shownW, size.height / shownH)   // "Fit"

            matrix.reset()
            matrix.postTranslate(-bitmap.width / 2f, -bitmap.height / 2f)  // centro del bitmap -> origen
            matrix.postRotate(frame.rotationDegrees.toFloat())             // sentido horario
            if (frame.mirrored) matrix.postScale(-1f, 1f)                  // espejo, ya derecha
            matrix.postScale(scale, scale)
            matrix.postTranslate(size.width / 2f, size.height / 2f)        // centrar en el canvas

            drawIntoCanvas { it.nativeCanvas.drawBitmap(bitmap, matrix, paint) }
        }

        if (!hasFrame) {
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                CircularProgressIndicator(color = Color.White)
                Spacer(Modifier.height(12.dp))
                Text("Starting camera…", color = Color.White)
            }
        }
    }
}


@Composable
fun CameraPreview(
    modifier: Modifier = Modifier,
    isBackCamera: Boolean = true
) {
    val lifecycleOwner = LocalLifecycleOwner.current
    val context = LocalContext.current
    val previewUseCase = remember { Preview.Builder().build() }
    val disposed = remember { AtomicBoolean(false) }

    AndroidView(
        modifier = modifier,
        factory = { ctx ->
            PreviewView(ctx)
        },
        update = { previewView ->
            previewUseCase.setSurfaceProvider(previewView.surfaceProvider)

            val cameraProviderFuture = ProcessCameraProvider.getInstance(context)
            cameraProviderFuture.addListener({
                if (disposed.get() || CameraService.isRunning.value) return@addListener

                val cameraProvider = cameraProviderFuture.get()
                val cameraSelector = if (isBackCamera) {
                    CameraSelector.DEFAULT_BACK_CAMERA
                } else {
                    CameraSelector.DEFAULT_FRONT_CAMERA
                }

                try {
                    cameraProvider.unbind(previewUseCase)
                    cameraProvider.bindToLifecycle(
                        lifecycleOwner, cameraSelector, previewUseCase
                    )
                } catch (exc: Exception) {
                    exc.printStackTrace()
                }
            }, ContextCompat.getMainExecutor(context))
        }
    )

    DisposableEffect(Unit) {
        disposed.set(false)
        onDispose {
            disposed.set(true)
            try {
                ProcessCameraProvider.getInstance(context).get().unbind(previewUseCase)
            } catch (exc: Exception) {
                exc.printStackTrace()
            }
        }
    }
}
