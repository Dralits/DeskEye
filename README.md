# DeskEye

DeskEye is an open-source system that allows you to reuse your Android smartphone's camera as a high-quality virtual webcam on your computer.

The project is split into two independent components that communicate over the local network:

1. **[DeskEyeMobile](./DeskEyeMobile)**: A native Android app acting as a server, broadcasting a real-time video stream.
2. **[DeskEyePC](./DeskEyePC)**: A cross-platform desktop application that receives the stream and injects it as a virtual system camera.

---

## Installation & Usage

To install and use the applications, you do not need to compile the code. Please go to the **[Releases](../../releases)** page of this repository and download the corresponding pre-compiled files:

* **DeskEyeMobile**: Download and install the `.apk` file on your Android device.
* **DeskEyePC**: Download and run the `.exe` file on your computer.

1. **On your phone**: Install `DeskEye.apk`, open it, grant camera permissions, and click **Start server**.
2. **On your PC**: Run `DeskEye.exe`. On the first run, if you don't have the virtual webcam driver installed, it will automatically install it, so grant administrator permissions.
3. **Connect**: Enter the IP and port from the mobile app, and click **Connect** in the PC app. To connect through a USB cable instead of Wi-Fi (lower latency), enable USB debugging on the phone, choose **Link → USB cable (adb)** and enter only the port (requires [Android platform-tools](https://developer.android.com/tools/releases/platform-tools)).
4. **Use**: Open The app which you want to use the webcam and select **"DeskEye"** or **"Unity Video Capture"** as your webcam
5. **Microphone (optional)**: Tick **Audio → Use phone microphone** in the PC app and, in your app, select **"DeskEye (VB-Audio Virtual Cable)"** as the microphone. The first time, DeskEye offers to install [VB-CABLE](https://vb-audio.com/Cable/) (free, by VB-Audio).

---

## Architecture and Operation

* **Mobile**: Kotlin, Jetpack Compose, CameraX, MediaCodec (hardware H.264), NanoHTTPD.
* **PC**: Python 3, PyQt6, PyAV (H.264 decoding), OpenCV, PyVirtualCam.


For technical details about the architecture of each component, you can refer to their respective directories.
* **[DeskEyeMobile Architecture](./DeskEyeMobile/README.md)**
* **[DeskEyePC Architecture](./DeskEyePC/README.md)**




