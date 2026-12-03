# DeskEye (Android)

This directory contains the source code for the native Android application. It acts as an IP camera server, capturing video frames from the device's camera and streaming them over the local network.

---

## Architecture & Code Structure

The app is built using **Kotlin**, **Jetpack Compose** (for the UI), **CameraX** (for camera capture/analysis), **MediaCodec** (hardware H.264 encoder) and **NanoHTTPD** (HTTP server).

The server exposes two video streams on the same port:

| Endpoint | Format | Used by |
|---|---|---|
| `/h264` | H.264, 1280×720, hardware-encoded (~5 Mbit/s) | DeskEye PC (default) |
| `/stream` | MJPEG, 960×540 (same 16:9 framing as H.264), software-encoded | Browsers, older PC clients, "MJPEG" mode |
| `/audio` | Microphone, PCM 48 kHz mono 16-bit (~0.77 Mbit/s) | DeskEye PC, "Use phone microphone" |

**H.264 (`/h264`).** A CameraX `Preview` use case renders straight into the encoder's input `Surface`, so the pixels never touch the CPU. The encoder is configured for low latency (no B-frames, realtime priority, `KEY_LATENCY = 1` where supported) and is suspended while no client is connected. Since P-frames depend on the previous frame, a client that falls behind has its queue dropped and resumes from a freshly requested keyframe. Stream format, after the HTTP headers: the 4 bytes `DEH1`, then packets of `u32 length | u8 flags | u16 rotation | i64 pts µs | Annex-B payload` (big endian; flags: 1 = SPS/PPS, 2 = keyframe, 4 = heartbeat with empty payload, 8 = front camera).

**MJPEG (`/stream`).** Each HTTP client subscribes independently to the `SharedFlow` of `FrameRepository`, so multiple PCs can view the stream at the same time without interfering with each other (if one is slow, frames are only discarded for *that* client). JPEG compression only runs while an MJPEG client or the in-app preview needs it.

Both streams send frames unrotated; the rotation travels as metadata and the client applies it. Frames are never mirrored (that is what the other side of a call must see), but each one says whether it comes from the front camera (`X-Front-Camera` header in MJPEG, flag 8 in H.264) so that local previews can show it mirrored, like the phone itself, Teams or Zoom do.

**Microphone (`/audio`).** Recorded with `AudioRecord` using the `VOICE_COMMUNICATION` source (the phone's echo cancellation, noise suppression and gain control) and sent uncompressed in 10 ms packets, so there is no codec delay. The microphone is only recording while a PC is connected to `/audio`: it turns on with the first client and off with the last, and the notification and the app say so. `RECORD_AUDIO` is requested when tapping *Start broadcast* and is optional (without it, only video is sent and `/audio` answers 403); the foreground service declares the `camera|microphone` types (for Google Play, both types must be declared in Play Console → App content). Stream format: `DEA1`, then `u32 sample rate | u16 channels | u16 bits` once, then packets of `u32 length | u8 flags | u16 reserved | i64 pts µs | PCM little endian` (flag 4 = heartbeat).

**USB.** Nothing is needed on the phone: the server listens on every interface, so `adb forward` (used by the PC app's "USB cable" link) reaches it through the cable. USB debugging must be enabled.

## Technical Notes

- The server uses plain HTTP (not HTTPS) to optimize performance, which is appropriate for trusted local network usage.
