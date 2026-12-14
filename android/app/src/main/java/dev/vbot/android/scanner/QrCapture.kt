package dev.vbot.android.scanner

import android.annotation.SuppressLint
import android.graphics.ImageFormat
import android.hardware.camera2.CameraAccessException
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.ImageReader
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.SystemClock
import android.util.Size
import android.view.Surface
import android.view.SurfaceHolder
import com.google.zxing.BinaryBitmap
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.ReaderException
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
import java.io.Closeable
import java.nio.ByteBuffer
import kotlin.math.min

internal class ScanLens(val id: String, val size: Size, val sensorDegrees: Int, val autofocus: Boolean) {
    companion object {
        fun select(manager: CameraManager): ScanLens? {
            var fallback: ScanLens? = null
            for (id in manager.cameraIdList) {
                val info = manager.getCameraCharacteristics(id)
                val formats = info[CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP] ?: continue
                val preview = formats.getOutputSizes(SurfaceHolder::class.java)?.toSet() ?: continue
                val size = formats.getOutputSizes(ImageFormat.YUV_420_888)
                    ?.filter { it in preview && it.width <= 1280 && it.height <= 960 }
                    ?.maxByOrNull { it.width * it.height } ?: continue
                val modes = info[CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES]
                val lens = ScanLens(
                    id,
                    size,
                    info[CameraCharacteristics.SENSOR_ORIENTATION] ?: 0,
                    modes?.contains(CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE) == true,
                )
                if (info[CameraCharacteristics.LENS_FACING] == CameraCharacteristics.LENS_FACING_BACK) {
                    return lens
                }
                if (fallback == null) fallback = lens
            }
            return fallback
        }
    }
}

/** One camera lifetime, bound to one resumed activity and one live preview surface. */
internal class QrCapture(private val complete: (String?) -> Unit) : Closeable {
    private val main = Handler(Looper.getMainLooper())
    private var camera: CameraDevice? = null
    private var images: ImageReader? = null
    private val worker = Handler(HandlerThread("QR decoder").apply { start() }.looper)
    private var closed = false

    @SuppressLint("MissingPermission") // ScannerActivity checks the user grant immediately before start.
    fun start(manager: CameraManager, lens: ScanLens, surface: Surface) {
        manager.openCamera(lens.id, object : CameraDevice.StateCallback() {
            override fun onOpened(device: CameraDevice) {
                if (closed) return device.close()
                camera = device
                withCamera { configure(device, lens, surface) }
            }

            override fun onDisconnected(device: CameraDevice) = unavailable(device)
            override fun onError(device: CameraDevice, error: Int) = unavailable(device)

            private fun unavailable(device: CameraDevice) {
                device.close()
                if (!closed) complete(null)
            }
        }, main)
    }

    // The list overload is also supported on Android 8.
    @Suppress("DEPRECATION")
    private fun configure(device: CameraDevice, lens: ScanLens, preview: Surface) {
        val reader = ImageReader.newInstance(lens.size.width, lens.size.height, ImageFormat.YUV_420_888, 2)
        images = reader
        val decoder = FrameDecoder()
        var lastScan = -100L
        reader.setOnImageAvailableListener({ source ->
            try {
                val result = source.acquireLatestImage()?.use { image ->
                    val now = SystemClock.elapsedRealtime()
                    if (now - lastScan < 100) return@use null
                    lastScan = now
                    val plane = image.planes[0] // YUV_420_888 has one byte per luminance sample.
                    decoder.read(plane.buffer, image.width, image.height, plane.rowStride)
                }
                if (result != null) main.post { if (!closed) complete(result) }
            } catch (_: RuntimeException) {
                main.post { if (!closed) complete(null) }
            }
        }, worker)
        val outputs = listOf(preview, reader.surface)
        val request = device.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW).apply {
            outputs.forEach(::addTarget)
            if (lens.autofocus) set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE)
        }.build()
        device.createCaptureSession(outputs, object : CameraCaptureSession.StateCallback() {
            override fun onConfigured(session: CameraCaptureSession) {
                if (closed) return session.close()
                withCamera { session.setRepeatingRequest(request, null, main) }
            }

            override fun onConfigureFailed(session: CameraCaptureSession) {
                if (!closed) complete(null)
            }
        }, main)
    }

    private inline fun withCamera(block: () -> Unit) {
        try {
            block()
        } catch (_: CameraAccessException) {
            complete(null)
        } catch (_: RuntimeException) {
            complete(null)
        }
    }

    override fun close() {
        if (closed) return
        closed = true
        camera?.close()
        // The image buffer must remain valid until any in-flight read has completed.
        images?.let { reader ->
            reader.setOnImageAvailableListener(null, null)
            worker.post { reader.close() }
        }
        worker.looper.quitSafely()
    }
}

/** ZXing detects QR orientation directly. Only the centered, square luminance plane is needed. */
internal class FrameDecoder {
    private val qr = QRCodeReader()
    private var pixels = ByteArray(0)
    private var invalidFrames = 0

    fun read(source: ByteBuffer, width: Int, height: Int, rowStride: Int): String? {
        val result = try {
            decode(source, width, height, rowStride)
        } catch (_: ReaderException) {
            null // A readable frame without a QR code also ends a streak of bad buffers.
        } catch (error: RuntimeException) {
            // Drop isolated malformed frames. A consistently unusable stream needs manual setup.
            if (++invalidFrames >= 3) throw error
            return null
        }
        invalidFrames = 0
        return result
    }

    private fun decode(source: ByteBuffer, width: Int, height: Int, rowStride: Int): String {
        val side = min(width, height)
        if (pixels.size != side * side) pixels = ByteArray(side * side)
        val offset = source.position() + (height - side) / 2 * rowStride + (width - side) / 2
        for (row in 0 until side) {
            source.position(offset + row * rowStride)
            source.get(pixels, row * side, side)
        }
        val luma = PlanarYUVLuminanceSource(pixels, side, side, 0, 0, side, side, false)
        return qr.decode(BinaryBitmap(HybridBinarizer(luma))).text
    }
}
