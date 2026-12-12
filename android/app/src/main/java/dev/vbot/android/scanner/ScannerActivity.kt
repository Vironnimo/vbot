package dev.vbot.android.scanner

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Canvas
import android.graphics.Paint
import android.hardware.camera2.CameraAccessException
import android.hardware.camera2.CameraManager
import android.os.Bundle
import android.view.Gravity
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.math.min

/** Only decodes a QR. The connection screen validates its contents and owns pairing. */
class ScannerActivity : Activity(), SurfaceHolder.Callback {
    private lateinit var preview: SurfaceView
    private lateinit var guide: Guide
    private var lens: ScanLens? = null
    private var scan: QrCapture? = null
    private var resumed = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE or WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        val padding = (20 * resources.displayMetrics.density).toInt()
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            fitsSystemWindows = true
            setBackgroundColor(0xff15130f.toInt())
        }
        content.addView(TextView(this).apply {
            text = "Scan vBot QR code"
            textSize = 23f
            gravity = Gravity.CENTER
            setTextColor(0xfff3eee6.toInt())
            setPadding(padding, padding, padding, padding / 2)
        }, MATCH_PARENT, WRAP_CONTENT)
        content.addView(TextView(this).apply {
            text = "On a trusted device, open vBot Settings → System → Access & devices → Add device. " +
                "Show the Android setup QR code and center it here."
            gravity = Gravity.CENTER
            textSize = 15f
            setTextColor(0xffd0c8b9.toInt())
            setPadding(padding, 0, padding, padding)
        }, MATCH_PARENT, WRAP_CONTENT)
        preview = SurfaceView(this).apply {
            contentDescription = "Camera preview"
            holder.addCallback(this@ScannerActivity)
            addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> fitPreview() }
        }
        guide = Guide()
        content.addView(FrameLayout(this).apply {
            addView(preview, MATCH_PARENT, MATCH_PARENT)
            addView(guide, MATCH_PARENT, MATCH_PARENT)
        }, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))
        content.addView(Button(this, null, android.R.attr.borderlessButtonStyle).apply {
            text = "Close scanner"
            isAllCaps = false
            setTextColor(ACCENT)
            setPadding(padding, padding, padding, padding)
            setOnClickListener { finish() }
        }, MATCH_PARENT, WRAP_CONTENT)
        setContentView(content)
        if (!hasCameraPermission() && savedInstanceState == null) {
            requestPermissions(arrayOf(Manifest.permission.CAMERA), PERMISSION)
        }
    }

    private fun hasCameraPermission() =
        checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, permissions, results)
        if (code != PERMISSION) return
        if (hasCameraPermission()) startIfReady()
        else fail("Camera permission is needed to scan. You can enter the server address manually.")
    }

    override fun onResume() {
        super.onResume()
        resumed = true
        startIfReady()
    }

    override fun onPause() {
        resumed = false
        stop()
        super.onPause()
    }

    override fun surfaceCreated(holder: SurfaceHolder) = Unit
    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) = startIfReady()
    override fun surfaceDestroyed(holder: SurfaceHolder) = stop()

    private fun stop() {
        scan?.close()
        scan = null
    }

    private fun startIfReady() {
        if (!resumed || isFinishing || scan != null || !hasCameraPermission()) return
        val holder = preview.holder
        if (!holder.surface.isValid) return
        try {
            val manager = getSystemService(CameraManager::class.java) ?: return fail()
            val active = lens ?: ScanLens.select(manager)?.also {
                lens = it
                holder.setFixedSize(it.size.width, it.size.height)
                fitPreview()
            } ?: return fail()
            val frame = holder.surfaceFrame
            if (frame.width() != active.size.width || frame.height() != active.size.height) return
            val capture = QrCapture { code ->
                if (code == null) {
                    fail()
                } else {
                    setResult(RESULT_OK, Intent().putExtra("qr", code))
                    stop()
                    finish()
                }
            }
            scan = capture
            capture.start(manager, active, holder.surface)
        } catch (_: CameraAccessException) {
            fail()
        } catch (_: RuntimeException) {
            // A camera or its permission can disappear between enumeration and open.
            fail()
        }
    }

    // SurfaceView handles rotation. Undo non-uniform scaling while keeping the camera image centered.
    private fun fitPreview() {
        val active = lens ?: return
        val rotation = preview.display?.rotation ?: return
        if (preview.width == 0 || preview.height == 0) return
        val sideways = (active.sensorDegrees / 90 + rotation) % 2 != 0
        val width = if (sideways) active.size.height else active.size.width
        val height = if (sideways) active.size.width else active.size.height
        val scale = min(preview.width.toFloat() / width, preview.height.toFloat() / height)
        preview.scaleX = width * scale / preview.width
        preview.scaleY = height * scale / preview.height
        guide.invalidate()
    }

    private fun fail(message: String = "Camera unavailable. You can enter the server address manually.") {
        stop()
        setResult(RESULT_CANCELED, Intent().putExtra("error", message))
        finish()
    }

    private inner class Guide : View(this@ScannerActivity) {
        private val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = ACCENT
            strokeWidth = 3f * resources.displayMetrics.density
            strokeCap = Paint.Cap.ROUND
        }

        override fun onDraw(canvas: Canvas) {
            val side = min(preview.width * preview.scaleX, preview.height * preview.scaleY) * 0.8f
            val inset = side * 0.5f
            canvas.translate(width / 2f, height / 2f)
            repeat(4) {
                canvas.drawLine(-inset, -inset, -inset * 0.74f, -inset, paint)
                canvas.drawLine(-inset, -inset, -inset, -inset * 0.74f, paint)
                canvas.rotate(90f)
            }
        }
    }

    private companion object {
        const val PERMISSION = 100
        val ACCENT = 0xfff3bb68.toInt()
    }
}
