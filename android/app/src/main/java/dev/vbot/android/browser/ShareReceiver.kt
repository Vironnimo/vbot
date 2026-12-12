package dev.vbot.android.browser

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.OpenableColumns
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

private const val PICKED = "/__vbot_android_share/"

/**
 * Incoming shares go only to a draft on the operator-confirmed server. Web content never receives
 * Android URIs or a method for reading native files. Each selected file is streamed once through
 * an unguessable, short-lived URL intercepted inside this WebView (no base64 copies in the app).
 */
internal class ShareReceiver(
    private val activity: Activity,
    private val view: WebView,
    private val server: BrowserOrigin,
    private val active: () -> Boolean,
) {
    private val handler = Handler(Looper.getMainLooper())
    private val offered = ConcurrentHashMap<String, Uri>()
    private var dialog: AlertDialog? = null
    private var waiting = false
    private var closed = false

    fun accept(intent: Intent): Boolean {
        if (intent.action != Intent.ACTION_SEND && intent.action != Intent.ACTION_SEND_MULTIPLE) return false
        if (waiting || dialog != null || offered.isNotEmpty()) {
            message("Please finish the previous share first.")
            return true
        }
        // Android migrates EXTRA_STREAM to ClipData before delivery. Only use URIs
        // covered by system URI grants, never arbitrary URI strings in extras.
        val (text, uris) = runCatching {
            val shared = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString().orEmpty()
            val selected = intent.selectedUris()
            require(shared.isNotEmpty() || selected.isNotEmpty())
            if (selected.isNotEmpty()) {
                require(intent.flags and Intent.FLAG_GRANT_READ_URI_PERMISSION != 0)
                require(selected.all { activity.hasGrant(it, Intent.FLAG_GRANT_READ_URI_PERMISSION) })
            }
            shared to selected
        }.getOrElse {
            message("Cannot read the share. Try attaching it in Chat.")
            return true
        }
        val subject = when {
            uris.isEmpty() -> "Shared text will be added to your Chat draft"
            else -> {
                val count = if (uris.size == 1) "1 file" else "${uris.size} files"
                val content = if (text.isEmpty()) count else "$count and text"
                "$content will be uploaded to your Chat draft"
            }
        }
        dialog = AlertDialog.Builder(activity)
            .setTitle("Share with vBot?")
            .setMessage("$subject on ${server.origin}. Review your message in Chat before sending.")
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton("Add to Chat") { _, _ ->
                waiting = true
                waitForChat(text, uris, SystemClock.uptimeMillis() + 60_000, false)
            }
            .setOnDismissListener { dialog = null }
            .show()
        return true
    }

    private fun waitForChat(text: String, uris: List<Uri>, deadline: Long, opened: Boolean) {
        if (closed) return
        if (SystemClock.uptimeMillis() >= deadline) {
            waiting = false
            message("Open a Chat and share again.")
            return
        }
        fun retry(chatOpened: Boolean) {
            handler.postDelayed({ waitForChat(text, uris, deadline, chatOpened) }, 250)
        }
        if (!active()) return retry(opened)

        val check = """
            (() => {
                if (location.origin !== ${JSONObject.quote(server.origin)} || location.pathname !== '/') return false;
                if (window.vbotAndroidReady === true) return true;
                if (!$opened && typeof window.vbotAndroidOpenChat === 'function') {
                    window.vbotAndroidOpenChat();
                    return 'opening';
                }
                return false;
            })()
        """.trimIndent()
        view.evaluateJavascript(check) { result ->
            if (closed) return@evaluateJavascript
            if (result == "true" && active()) {
                waiting = false
                deliver(text, uris)
            } else {
                retry(opened || result == "\"opening\"")
            }
        }
    }

    private fun deliver(text: String, uris: List<Uri>) {
        val paths = uris.map { uri ->
            val url = server.origin + PICKED + UUID.randomUUID()
            offered[url] = uri
            url
        }
        handler.postDelayed({ paths.forEach { offered.remove(it) } }, 60_000)
        // The script checks the receiving document again at execution time in case of navigation.
        val delivery = """
            (async () => {
                if (location.origin !== ${JSONObject.quote(server.origin)} || location.pathname !== '/') return;
                try {
                    const target = window.vbotAndroidTarget;
                    const files = [];
                    for (const url of ${JSONArray(paths)}) {
                        const reply = await fetch(url, {cache:'no-store', credentials:'omit'});
                        const name = reply.headers.get('X-Vbot-Share-Name');
                        if (!reply.ok || !name) throw Error();
                        const body = await reply.blob();
                        files.push(new File([body], decodeURIComponent(name), {type:body.type}));
                    }
                    if (window.vbotAndroidReady !== true || target !== window.vbotAndroidTarget) throw Error();
                    window.dispatchEvent(new CustomEvent('vbot-android-share', {
                        detail: {text:${JSONObject.quote(text)}, files}
                    }));
                } catch {
                    alert('Could not share with Chat. Open a Chat and try again.');
                }
            })()
        """.trimIndent()
        view.evaluateJavascript(delivery, null)
    }

    /** Called off the main thread. Intercept expired URLs too, so no reference hits the server. */
    fun intercept(request: WebResourceRequest): WebResourceResponse? {
        val url = request.url.toString()
        if (!url.startsWith(server.origin + PICKED)) return null
        val uri = if (!request.isForMainFrame && request.method == "GET") offered.remove(url) else null
        if (uri != null) {
            val result = runCatching {
                val resolver = activity.contentResolver
                val name = resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
                    if (it.moveToFirst()) it.getString(0) else null
                } ?: "attachment"
                val headers = mapOf("Cache-Control" to "no-store", "X-Vbot-Share-Name" to Uri.encode(fileName(name)))
                val type = fileType(resolver.getType(uri))
                val stream = requireNotNull(resolver.openInputStream(uri))
                WebResourceResponse(type, null, 200, "OK", headers, stream)
            }.getOrNull()
            if (result != null) return result
        }
        return WebResourceResponse("text/plain", "utf-8", 404, "Unavailable", emptyMap(), null)
    }

    private fun message(text: String) = Toast.makeText(activity, text, Toast.LENGTH_SHORT).show()

    fun dismiss() {
        dialog?.dismiss()
    }

    fun close() {
        closed = true
        dismiss()
        handler.removeCallbacksAndMessages(null)
        offered.clear()
    }
}
