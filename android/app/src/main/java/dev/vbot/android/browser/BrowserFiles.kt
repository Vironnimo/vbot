package dev.vbot.android.browser

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ClipData
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Process
import android.provider.MediaStore
import android.webkit.CookieManager
import android.webkit.MimeTypeMap
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient.FileChooserParams
import android.widget.Toast
import androidx.core.content.FileProvider
import dev.vbot.android.transport.VBotTransport
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.Executors

private const val OPEN = 8701
private const val SAVE = 8702
private const val REQUEST_CAMERA = 8703
private const val CAPTURE = 8704
private const val GRANT_CAMERA = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION

/** WebUI file inputs are always operator picks. They never inherit Agent file grants. */
internal class BrowserFiles(
    private val activity: Activity,
    private val server: BrowserOrigin,
    certificateSha256: String?,
    private val active: () -> Boolean,
) {
    private val cameraAuthority = activity.packageName + ".camera"
    private val photos = File(activity.cacheDir, "capture")
    private val transfers = Executors.newSingleThreadExecutor()
    private val transport = VBotTransport(server.origin, certificateSha256.orEmpty())
    private var fileInput: ValueCallback<Array<Uri>>? = null
    private var fileDialog: AlertDialog? = null
    private var cameraFile: File? = null
    private val captured = mutableListOf<File>()
    private var pendingDownload: ((Uri) -> Unit)? = null

    init {
        // The camera is external; don't needlessly retain private copies after a crash.
        transfers.execute {
            val cutoff = System.currentTimeMillis() - 24 * 60 * 60 * 1000
            photos.listFiles()?.filter { it.lastModified() < cutoff }?.forEach { it.delete() }
        }
    }

    fun choose(callback: ValueCallback<Array<Uri>>, params: FileChooserParams) {
        if (fileInput != null || params.mode !in listOf(FileChooserParams.MODE_OPEN, FileChooserParams.MODE_OPEN_MULTIPLE)) {
            callback.onReceiveValue(null)
            return
        }
        fileInput = callback
        val accepted = params.acceptTypes.flatMap { it.split(',') }.map { it.trim() }
        val capture = Intent(MediaStore.ACTION_IMAGE_CAPTURE)
        if (accepted.any { it == "image/*" || it == "image/jpeg" } &&
            capture.resolveActivity(activity.packageManager) != null
        ) {
            fileDialog = AlertDialog.Builder(activity)
                .setTitle("Attach to vBot")
                .setItems(arrayOf("Take a photo", "Choose files")) { _, index ->
                    if (index == 0) requestCamera() else openFiles(params, accepted)
                }
                .setOnCancelListener { cancelPicker() }
                .show()
        } else {
            openFiles(params, accepted)
        }
    }

    private fun openFiles(params: FileChooserParams, accepted: List<String>) {
        val types = accepted.filter { it.contains('/') }
        val picker = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = types.singleOrNull() ?: "*/*"
            if (types.size > 1) putExtra(Intent.EXTRA_MIME_TYPES, types.toTypedArray())
            putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
        }
        if (!launch(picker, OPEN)) cancelPicker()
    }

    private fun requestCamera() {
        if (activity.checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            takePhoto()
        } else {
            activity.requestPermissions(arrayOf(Manifest.permission.CAMERA), REQUEST_CAMERA)
        }
    }

    fun onRequestPermissionsResult(code: Int): Boolean {
        if (code != REQUEST_CAMERA) return false
        when {
            fileInput == null || !active() -> cancelPicker()
            activity.checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED -> takePhoto()
            else -> {
                message("To take a photo, allow camera access for vBot in Android settings.")
                cancelPicker()
            }
        }
        return true
    }

    private fun photoUri(file: File) = FileProvider.getUriForFile(activity, cameraAuthority, file)

    private fun takePhoto() {
        val created = runCatching {
            photos.mkdirs()
            File.createTempFile("photo-", ".jpg", photos).also { cameraFile = it }
        }.getOrNull()
        if (created == null) {
            message("Cannot prepare a camera photo.")
            cancelPicker()
            return
        }
        val output = photoUri(created)
        val intent = Intent(MediaStore.ACTION_IMAGE_CAPTURE).apply {
            putExtra(MediaStore.EXTRA_OUTPUT, output)
            clipData = ClipData.newRawUri("Photo", output)
            addFlags(GRANT_CAMERA)
        }
        if (!launch(intent, CAPTURE)) cancelPicker()
    }

    private fun launch(intent: Intent, code: Int): Boolean = runCatching {
        activity.startActivityForResult(intent, code)
        true
    }.getOrElse {
        message("No app could complete this action.")
        false
    }

    fun onActivityResult(code: Int, resultCode: Int, data: Intent?): Boolean {
        val ok = resultCode == Activity.RESULT_OK && active()
        when (code) {
            OPEN -> {
                val picked = if (ok) runCatching {
                    data?.selectedUris()?.takeIf { list ->
                        list.isNotEmpty() && list.all { activity.hasGrant(it, Intent.FLAG_GRANT_READ_URI_PERMISSION) }
                    }?.toTypedArray()
                }.getOrNull() else null
                if (ok && picked == null) message("Cannot read the selected file. Try another location.")
                completePicker(picked)
            }
            CAPTURE -> {
                val result = cameraFile?.takeIf { ok && it.length() > 0 }
                completePicker(result?.let { arrayOf(photoUri(it)) })
            }
            SAVE -> {
                val write = pendingDownload
                pendingDownload = null
                val output = data?.data
                if (ok && write != null && active()) {
                    if (output != null && activity.hasGrant(output, Intent.FLAG_GRANT_WRITE_URI_PERMISSION)) {
                        write(output)
                    } else {
                        message("Cannot write to the selected location.")
                    }
                }
            }
            else -> return false
        }
        return true
    }

    fun dismiss() {
        if (fileDialog?.isShowing == true) cancelPicker()
    }

    fun cancelPicker() = completePicker(null)

    private fun completePicker(picked: Array<Uri>?) {
        fileDialog?.dismiss()
        fileDialog = null
        cameraFile?.let {
            activity.revokeUriPermission(photoUri(it), GRANT_CAMERA)
            if (picked == null) it.delete() else captured.add(it)
        }
        cameraFile = null
        val result = fileInput
        fileInput = null
        result?.onReceiveValue(picked)
    }

    // ACTION_CREATE_DOCUMENT requires the person to choose a destination. No public
    // downloads directory or system DownloadManager with a reusable credential.
    fun save(url: String?, disposition: String?, mime: String?) {
        if (pendingDownload != null) return
        val exact = server.sameServer(url)
        if (exact == null || !exact.encodedPath.startsWith("/api/")) {
            message("This download is not a server file.")
            return
        }
        val type = fileType(mime)
        val ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(type) ?: "bin"
        // A server capability URL contains secrets and must never become the default filename.
        val name = URLUtil.guessFileName("https://localhost/vBot.$ext", disposition, type)
        pickDestination(name, type) { download(exact.toString(), it) }
    }

    // WebView cannot download a blob URL. Save the selected trace through the
    // same Android picker without sending the trace back over the network.
    fun saveTrace(result: String?) {
        if (pendingDownload != null) return
        val trace = runCatching { JSONObject(result ?: "") }.getOrNull()
        val name = trace?.opt("name") as? String
        val text = trace?.opt("text") as? String
        if (text.isNullOrEmpty() || name == null || !name.endsWith(".json")) {
            message("Could not export this trace.")
            return
        }
        pickDestination(name, "application/json") { destination ->
            transfer {
                val sink = activity.contentResolver.openOutputStream(destination, "w") ?: throw IOException()
                sink.bufferedWriter().use { it.write(text) }
            }
        }
    }

    private fun pickDestination(name: String, type: String, save: (Uri) -> Unit) {
        val picker = Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            this.type = type
            putExtra(Intent.EXTRA_TITLE, fileName(name))
        }
        if (launch(picker, SAVE)) pendingDownload = save
    }

    private fun download(url: String, destination: Uri) {
        val cookie = CookieManager.getInstance().getCookie(url)
            ?.split(';')?.map { it.trim() }?.singleOrNull { it.startsWith("__Host-vbot_device=") }
        val request = Request.Builder().url(url).apply {
            if (cookie != null) header("Cookie", cookie)
        }.build()
        transfer {
            transport.client.newCall(request).execute().use { response ->
                val body = response.body
                if (!response.isSuccessful || body == null) throw IOException()
                val sink = activity.contentResolver.openOutputStream(destination, "w") ?: throw IOException()
                sink.use { body.byteStream().copyTo(it) }
            }
        }
    }

    private fun transfer(write: () -> Unit) {
        transfers.execute {
            val success = runCatching(write).isSuccess
            activity.runOnUiThread {
                if (active()) message(if (success) "File saved." else "Could not finish saving the file.")
            }
        }
    }

    private fun message(text: String) = Toast.makeText(activity, text, Toast.LENGTH_SHORT).show()

    fun close() {
        cancelPicker()
        captured.forEach { it.delete() }
        pendingDownload = null
        transfers.shutdownNow()
        transport.close()
    }
}

internal fun Intent.selectedUris(): List<Uri> = buildList {
    data?.let { add(it) }
    clipData?.let { clips ->
        repeat(clips.itemCount) { index -> clips.getItemAt(index).uri?.let { add(it) } }
    }
}.distinct()

internal fun Activity.hasGrant(uri: Uri, mode: Int): Boolean = runCatching {
    uri.scheme == "content" && !uri.authority.isNullOrBlank() &&
        uri.authority?.substringAfterLast('@') != "$packageName.camera" &&
        checkUriPermission(uri, Process.myPid(), Process.myUid(), mode) == PackageManager.PERMISSION_GRANTED
}.getOrDefault(false)

internal fun fileName(name: String): String = name.substringAfterLast('/').substringAfterLast('\\')
    .filterNot { it.isISOControl() || it in '\u202A'..'\u202E' || it in '\u2066'..'\u2069' }
    .trim().trim('.').take(240).ifBlank { "attachment" }

// Both remote response headers and Android content providers supply untrusted metadata.
private val mediaType = Regex("[a-zA-Z0-9!#$&^_.+-]{1,127}/[a-zA-Z0-9!#$&^_.+-]{1,127}")

internal fun fileType(raw: String?): String =
    raw?.substringBefore(';')?.trim()?.takeIf(mediaType::matches) ?: "application/octet-stream"
