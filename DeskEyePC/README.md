# DeskEye (Desktop Client)

This directory contains the source code for the DeskEye desktop client. The application connects to the video stream exposed by the mobile device, decodes it, and feeds it into a virtual webcam driver so it can be selected as a camera input in applications like Discord, Zoom, Teams, Google Meet, OBS, etc.


---

## Architecture & Code Structure

The desktop application is written in **Python**, utilizing **PyQt6** for the graphical user interface, **PyAV** (FFmpeg) to decode the H.264 stream, **OpenCV** to decode the MJPEG stream and fit frames, and **pyvirtualcam** to interface with the virtual webcam driver.

| Module | Role |
|---|---|
| `core/h264_reader.py` | Reads `/h264` over a raw socket and decodes it with PyAV (low-delay, no frame threading). Default. |
| `core/mjpeg_reader.py` | Reads `/stream` (MJPEG). Compatibility mode for older phone app versions. |
| `core/stream_reader.py` | Shared reader base: reconnection with backoff, rotation, FPS. |
| `core/endpoint.py`, `core/adb.py` | Where the phone is: Wi-Fi (IP:port) or USB cable through `adb forward`. |
| `core/virtual_camera.py` | Fits each frame into the virtual camera resolution **without distorting it** (black bars), then sends it. |
| `core/audio_reader.py`, `core/audio_sink.py` | Phone microphone: reads `/audio` and plays it into VB-CABLE with an adaptive jitter buffer (60–150 ms) and clock-drift compensation (playback speed adjusted by up to ±2 %). |
| `core/vbcable.py`, `core/audio_endpoints.py`, `ui/audio_setup.py` | Downloads VB-CABLE from vb-audio.com, checks its signature, runs its installer and renames the microphone to "DeskEye". |

### Video options

* **Video**: *H.264* (default, 1280×720, ~5x less bandwidth than MJPEG and no CPU-heavy JPEG work on the phone) or *MJPEG* (960×540, works with older versions of the phone app).
* **Resolution**: 720p matches the H.264 stream, so landscape frames go to the virtual camera without any rescaling. 1080p upscales (more CPU, no extra detail).
* **Audio → Use phone microphone**: the phone's microphone becomes a microphone on the PC. In Discord, Teams or Zoom choose **"DeskEye (VB-Audio Virtual Cable)"**. It needs [VB-CABLE](https://vb-audio.com/Cable/), a free virtual audio cable by VB-Audio (donationware). The first time, DeskEye offers to download it from vb-audio.com, checks the installer's signature and opens it (one administrator prompt; click *Install Driver*); it then renames its devices to "DeskEye". VB-CABLE is not bundled with DeskEye: it is always downloaded from VB-Audio and identified as theirs, as their [licensing](https://vb-audio.com/Services/licensing.htm) asks for donationware distribution. If VB-CABLE was already installed, its devices keep their names ("CABLE Output").
* **Link**: *Wi-Fi*, or *USB cable (adb)* for the lowest latency and no Wi-Fi hiccups. USB needs USB debugging enabled on the phone and [Android platform-tools](https://developer.android.com/tools/releases/platform-tools) on the PC (`adb` in `PATH`, in the Android SDK, or in a `platform-tools` folder next to the app).

---

## Driver Integration

Depending on your operating system, the application installs and interfaces with different virtual webcam drivers:

| OS | Automatically installed driver | Requires |
|---|---|---|
| **Windows** | Unity Capture (~600 KB, DirectShow DLL) | A single administrator permission (UAC) |
| **Linux** | v4l2loopback (kernel module) | Sudo password |
| **macOS** | Not automatable (Apple signature required) | Manual instructions in the wizard |

Once the driver is successfully installed, the configuration wizard will not appear again.

---

## Troubleshooting

| Symptom | Cause | Solution |
|---|---|---|
| Wizard does not appear but Discord does not see the camera | Driver installed but `pyvirtualcam` fails | Restart the PC |
| "Unity Video Capture" does not appear in Discord | DLL not registered | Run the wizard again from the app menu |
| Linux: `/dev/video10` does not exist | `modprobe` did not persist | Add `v4l2loopback` to `/etc/modules` |
