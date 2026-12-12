package dev.vbot.android.browser

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.net.http.SslCertificate
import android.net.http.SslError
import android.os.Build
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate

private const val MEDIA_REQUEST = 8700
private const val TICKET_PREFIX = "/auth/ticket/"

/** The native owner has the credential. Only the single-use browser navigation enters WebView. */
class BrowserHost(
    private val activity: Activity,
    origin: String,
    certificateSha256: String?,
    private val onSettings: () -> Unit,
    private val onFailure: (String) -> Unit,
    private val onExit: () -> Unit = { activity.moveTaskToBack(true) },
) {
    private val server = BrowserOrigin(origin, certificateSha256)
    val view = WebView(activity)
    private var closed = false
    private var failed = false
    private var committed = false
    private var paused = false
    private var media: PermissionRequest? = null
    private var mediaDialog: AlertDialog? = null
    private var awaitingPermission = false
    private val consent = mutableSetOf<String>()
    private val files = BrowserFiles(activity, server, certificateSha256, ::active)
    private val shares = ShareReceiver(activity, view, server, ::interactive)

    @SuppressLint("SetJavaScriptEnabled")
    fun open(ticketPath: String) {
        check(!closed)
        view.apply {
            setBackgroundColor(Color.rgb(21, 19, 15))
            clearSslPreferences()
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                userAgentString += " vBotAndroid/1"
                mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
                allowFileAccess = false
                allowContentAccess = false
                setGeolocationEnabled(false)
            }
            CookieManager.getInstance().setAcceptThirdPartyCookies(this, false)
            webViewClient = ServerClient()
            webChromeClient = BrowserChrome()
            setDownloadListener { url, _, disposition, mime, _ ->
                if (interactive()) files.save(url, disposition, mime)
            }
            loadUrl(server.ticket(ticketPath))
        }
    }

    private fun active(): Boolean = !closed && !failed && committed && server.isWebUi(view.url)

    private fun interactive(): Boolean = active() && !paused && view.isShown

    private fun fail(message: String) {
        if (closed || failed) return
        failed = true
        // Never tear down the WebView inside one of its own error callbacks.
        activity.window.decorView.post { if (!closed) onFailure(message) }
    }

    private inner class ServerClient : WebViewClient() {
        override fun shouldOverrideUrlLoading(web: WebView, request: WebResourceRequest): Boolean {
            if (!request.isForMainFrame) return false
            val url = request.url.toString()
            if (server.trusted(url)) return false
            if (interactive() && request.hasGesture() && !request.isRedirect) {
                if (url == "vbot://settings") {
                    onSettings()
                } else if (url == "vbot://save-trace") {
                    web.evaluateJavascript("window.vbotAndroidTakeTrace?.()") { trace ->
                        if (interactive()) files.saveTrace(trace)
                    }
                } else {
                    val link = BrowserOrigin.parse(url) ?: return true
                    val intent = Intent(Intent.ACTION_VIEW, Uri.parse(link.toString()))
                        .addCategory(Intent.CATEGORY_BROWSABLE)
                    if (runCatching { activity.startActivity(intent) }.isFailure) {
                        Toast.makeText(activity, "Cannot open this link.", Toast.LENGTH_SHORT).show()
                    }
                }
            }
            return true
        }

        override fun shouldInterceptRequest(web: WebView, request: WebResourceRequest): WebResourceResponse? {
            // This callback runs off the main thread. POST navigations can skip shouldOverrideUrlLoading.
            if (request.isForMainFrame && !server.trusted(request.url.toString())) {
                return WebResourceResponse("text/plain", "utf-8", null)
            }
            return shares.intercept(request)
        }

        override fun onPageStarted(web: WebView, url: String, favicon: Bitmap?) {
            committed = false
            cancelMedia()
            files.cancelPicker()
            if (!server.trusted(url)) {
                web.stopLoading()
                fail("The server opened an unexpected address.")
            }
        }

        override fun onPageCommitVisible(web: WebView, url: String) {
            if (closed || failed) return
            if (server.isWebUi(url)) {
                // A publicly trusted replacement leaf need not trigger onReceivedSslError.
                // Do not hand the page native actions or shares unless its paired leaf is current.
                if (server.pinned && web.certificate?.asX509()?.let { server.matchesLeaf(url, it) } != true) {
                    web.stopLoading()
                    fail("Cannot verify the paired server certificate. Check the server and reconnect.")
                    return
                }
                committed = true
                CookieManager.getInstance().flush()
            }
        }

        override fun onReceivedSslError(web: WebView, handler: SslErrorHandler, error: SslError) {
            // The QR binds one exact DER leaf to one HTTPS origin. A previously unseen
            // key, a mismatched hostname or any error besides the local issuer fails.
            val leaf = error.certificate?.asX509()
            if (!closed && !failed && leaf != null &&
                error.primaryError == SslError.SSL_UNTRUSTED &&
                !error.hasError(SslError.SSL_NOTYETVALID) && !error.hasError(SslError.SSL_EXPIRED) &&
                !error.hasError(SslError.SSL_IDMISMATCH) && server.matchesLeaf(error.url, leaf)
            ) {
                handler.proceed()
            } else {
                handler.cancel()
                if (server.trusted(error.url)) fail("Cannot verify the server certificate. Check the server and reconnect.")
            }
        }

        override fun onReceivedHttpError(web: WebView, request: WebResourceRequest, response: WebResourceResponse) {
            val path = server.sameServer(request.url.toString())?.encodedPath ?: return
            when {
                request.isForMainFrame && path.startsWith(TICKET_PREFIX) ->
                    fail("Sign-in link unavailable. Reconnect to vBot.")
                response.statusCode == 401 && (path == "/api/rpc" || path == "/api/auth/status") ->
                    fail("Server sign-in expired. Reconnect to vBot.")
                request.isForMainFrame && response.statusCode >= 400 ->
                    fail("The server could not open vBot. Check the connection and try again.")
            }
        }

        override fun onReceivedError(web: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (request.isForMainFrame) fail("Cannot open vBot. Check your connection and try again.")
        }

        override fun onRenderProcessGone(web: WebView, detail: RenderProcessGoneDetail): Boolean {
            fail("The web page closed unexpectedly. Reconnect to vBot.")
            return true
        }
    }

    private inner class BrowserChrome : WebChromeClient() {
        override fun onShowFileChooser(
            web: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams,
        ): Boolean {
            if (!interactive()) callback.onReceiveValue(null) else files.choose(callback, params)
            return true
        }

        override fun onPermissionRequest(request: PermissionRequest) {
            val required = request.resources.mapNotNull { permissionFor(it) }.distinct()
            if (!interactive() || media != null || !server.trusted(request.origin.toString()) ||
                required.isEmpty() || required.size != request.resources.size
            ) {
                request.deny()
                return
            }
            media = request
            if (consent.containsAll(required)) {
                requestMedia(required)
            } else {
                // In particular, permission to scan a pairing QR is not camera consent for this site.
                val resources = required.joinToString(" and ") {
                    if (it == Manifest.permission.CAMERA) "camera" else "microphone"
                }
                mediaDialog = AlertDialog.Builder(activity)
                    .setTitle("Allow access?")
                    .setMessage("Allow ${server.origin} to use your $resources for this connection?")
                    .setPositiveButton("Allow") { _, _ -> requestMedia(required) }
                    .setNegativeButton(android.R.string.cancel) { _, _ -> cancelMedia() }
                    .setOnCancelListener { cancelMedia() }
                    .show()
            }
        }

        override fun onPermissionRequestCanceled(request: PermissionRequest) {
            if (media === request) {
                media = null
                cancelMedia()
            }
        }
    }

    private fun requestMedia(required: List<String>) {
        val request = media ?: return
        if (!interactive()) return cancelMedia()
        val missing = required.filter { activity.checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isEmpty()) {
            consent.addAll(required)
            media = null
            request.grant(request.resources)
        } else {
            awaitingPermission = true
            activity.requestPermissions(missing.toTypedArray(), MEDIA_REQUEST)
        }
    }

    private fun cancelMedia() {
        awaitingPermission = false
        mediaDialog?.dismiss()
        mediaDialog = null
        media?.deny()
        media = null
    }

    private fun permissionFor(resource: String): String? = when (resource) {
        PermissionRequest.RESOURCE_AUDIO_CAPTURE -> Manifest.permission.RECORD_AUDIO
        PermissionRequest.RESOURCE_VIDEO_CAPTURE -> Manifest.permission.CAMERA
        else -> null
    }

    fun receiveShare(intent: Intent): Boolean = !closed && !failed && shares.accept(intent)

    fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?): Boolean =
        !closed && files.onActivityResult(requestCode, resultCode, data)

    fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        results: IntArray,
    ): Boolean {
        if (closed) return false
        if (requestCode != MEDIA_REQUEST) return files.onRequestPermissionsResult(requestCode)
        if (!awaitingPermission) return true
        awaitingPermission = false
        val pending = media ?: return true
        media = null
        if (active() && results.isNotEmpty() && results.size == permissions.size &&
            results.all { it == PackageManager.PERMISSION_GRANTED } &&
            pending.resources.all { resource ->
                permissionFor(resource)?.let(activity::checkSelfPermission) == PackageManager.PERMISSION_GRANTED
            }
        ) {
            consent.addAll(pending.resources.mapNotNull(::permissionFor))
            pending.grant(pending.resources)
        } else {
            pending.deny()
        }
        return true
    }

    fun back(): Boolean {
        if (!active()) {
            if (closed || failed || !view.canGoBack()) return false
            view.goBack()
            return true
        }
        view.evaluateJavascript("window.vbotAndroidCloseLayer?.() === true") { consumed ->
            if (!active() || consumed == "true") return@evaluateJavascript
            if (view.canGoBack()) view.goBack() else onExit()
        }
        return true
    }

    fun onResume() {
        paused = false
        if (!closed) view.onResume()
    }

    fun onPause() {
        if (closed) return
        paused = true
        if (!awaitingPermission) cancelMedia()
        shares.dismiss()
        files.dismiss()
        view.onPause()
    }

    fun destroy() {
        if (closed) return
        closed = true
        cancelMedia()
        shares.close()
        files.close()
        (view.parent as? ViewGroup)?.removeView(view)
        view.stopLoading()
        view.clearSslPreferences()
        view.destroy()
    }
}

private fun SslCertificate.asX509(): X509Certificate? {
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) return x509Certificate
    // API 26-28 have no public X.509 getter. Fail closed if the old serialized form is absent.
    val der = SslCertificate.saveState(this)?.getByteArray("x509-certificate") ?: return null
    return runCatching {
        CertificateFactory.getInstance("X.509").generateCertificate(der.inputStream()) as X509Certificate
    }.getOrNull()
}
