package dev.vbot.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.webkit.CookieManager
import android.webkit.WebStorage
import android.widget.FrameLayout
import android.widget.Toast
import android.window.OnBackInvokedDispatcher
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import dev.vbot.android.browser.BrowserHost
import dev.vbot.android.scanner.ScannerActivity
import dev.vbot.android.transport.Notice
import dev.vbot.android.vpn.VpnController

class MainActivity : Activity() {
    private val app get() = application as VBotApplication
    private val connection by lazy { Connection(this, app) }
    private val settings by lazy { PhoneSettings(this, app) }
    private lateinit var screen: FrameLayout
    private lateinit var lock: AppLock
    private var browser: BrowserHost? = null
    private var panel: View? = null
    private var saving = false
    private var showingSettings = false
    private var choosing = false
    private var permissionAction: (() -> Unit)? = null
    private var incoming: Intent? = null
    private var share: Intent? = null
    private var started = false
    internal val visible get() = started && !lock.locked

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        val frame = FrameLayout(this)
        frame.setBackgroundColor(paper)
        screen = FrameLayout(this)
        frame.addView(screen)
        ViewCompat.setOnApplyWindowInsetsListener(frame) { view, insets ->
            val area = insets.getInsets(WindowInsetsCompat.Type.systemBars() or
                WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime())
            view.setPadding(area.left, area.top, area.right, area.bottom)
            WindowInsetsCompat.CONSUMED
        }
        setContentView(frame)
        lock = AppLock(this, frame, app.servers, ::resumeApp)
        if (Build.VERSION.SDK_INT >= 33) {
            onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT, ::back)
        }
        if (state == null) incoming = intent
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        incoming = intent
        if (visible) resumeApp()
    }

    override fun onResume() {
        super.onResume()
        started = true
        if (lock.locked) lock.unlock() else resumeApp()
    }

    internal fun showSaving(origin: String) {
        val page = Panel(this, centered = true)
        page.brand()
        page.title("Saving sign-in…")
        page.paragraph(origin)
        display(page)
        saving = true
    }

    internal fun resumeApp() {
        if (!visible) return
        app.show(this)
        app.savingSignIn?.let { return showSaving(it) }
        if (saving) reveal()
        if (app.saveFailed) {
            app.saveFailed = false
            problem("The phone could not save the sign-in securely. Remove this Device in vBot and try again.")
            return
        }
        if (app.server == null && (browser != null || showingSettings)) {
            signedOut()
        }
        browser?.onResume()
        connection.resume()
        if (app.status == "Connected") connection.connected()
        if (showingSettings) updateSettings()
        val message = incoming
        incoming = null
        if (message?.action == Intent.ACTION_SEND || message?.action == Intent.ACTION_SEND_MULTIPLE) {
            share = message
            if (browser != null) {
                reveal()
                presentShare()
                return
            }
        }
        val origin = app.servers.current
        app.phoneIntents.open(this, message?.action)
        val target = Alerts.destination(message?.action, origin)
        if (message?.action == "vpn" && origin != null) {
            // A cold start needs a page behind the dialog, even if the operator dismisses it.
            if (browser == null && panel == null) showServers()
            VpnController(this, options(origin)).showSettings(this) {
                connection.afterVpn { if (app.servers.current == origin) openSaved(origin, automatic = false) }
            }
            return
        }
        if (target != null && origin != null) openSaved(origin, target)
        else if (browser == null && panel == null) {
            if (origin != null) openSaved(origin) else showServers()
        }
    }

    override fun onPause() {
        browser?.onPause()
        started = false
        super.onPause()
    }

    override fun onStop() {
        app.hide(this)
        app.phoneIntents.hide(this)
        settings.hide()
        if (app.servers.lock) {
            prompt?.dismiss()
            lock.hide()
        }
        super.onStop()
    }

    override fun onDestroy() {
        app.hide(this)
        lock.destroy()
        connection.close()
        destroyBrowser()
        super.onDestroy()
    }

    internal fun feedback(text: String) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()

    internal fun display(content: Panel) {
        replacePanel(content.view)
    }

    private fun replacePanel(view: View?) {
        currentFocus?.windowToken?.let {
            getSystemService(InputMethodManager::class.java)?.hideSoftInputFromWindow(it, 0)
        }
        showingSettings = false
        choosing = false
        saving = false
        panel?.let(screen::removeView)
        panel = view
        browser?.view?.visibility = if (view == null) View.VISIBLE else View.INVISIBLE
        if (view != null) screen.addView(view)
    }

    private fun reveal() = replacePanel(null)

    internal fun showServers() {
        connection.cancel()
        val page = Panel(this, centered = true)
        val origins = app.servers.origins
        page.brand()
        if (origins.isNotEmpty()) {
            page.title("Your servers")
            origins.forEach { origin ->
                page.button(origin, primary = origin == app.servers.current) {
                    if (app.server?.origin == origin && browser != null) reveal() else openSaved(origin)
                }
            }
            page.button("Add a server", first = true) { addServer() }
            page.button("Remove a server") {
                val list = origins.toTypedArray()
                prompt = AlertDialog.Builder(this).setTitle("Remove a server").setItems(list) { _, i ->
                    val origin = list[i]
                    val server = app.server?.takeIf { it.origin == origin }
                    if (server != null) forget(server)
                    else confirm("Forget server?", "Remove the saved sign-in and permissions for $origin. Revoke this Device on the server if it is still paired.", "Forget") {
                        app.servers.forget(origin)
                        showServers()
                    }
                }.setNegativeButton("Cancel", null).show()
            }
            display(page)
            choosing = true
        } else addServer()
    }

    private fun addServer(address: String = "") {
        val page = Panel(this, centered = true)
        page.brand()
        page.title("Connect to your server", 30)
        page.paragraph("In vBot, open Settings → System → Access & devices → Add device to show the Android QR code.", 12)
        page.button("Scan QR code", primary = true, first = true) {
            startActivityForResult(Intent(this, ScannerActivity::class.java), SCAN)
        }
        page.section("Or enter your server")
        val url = page.input(address, "https:// or setup code", "Server address or setup code", address = true)
        val name = page.input("vBot on ${Build.MODEL}", "Phone name", "Phone name")
        page.button("Connect") { setup(url.text.toString().trim(), name.text.toString()) }
        if (app.servers.origins.isNotEmpty()) page.button("Cancel") { showServers() }
        display(page)
        choosing = app.servers.origins.isEmpty()
    }

    private fun setup(value: String, name: String) {
        if (value.isBlank()) return feedback("Enter your server address or scan a QR code.")
        network {
            connection.setup(value, name)
        }
    }

    private fun openSaved(origin: String, target: Notice? = null, automatic: Boolean = true) {
        network {
            switch(origin)
            connection.restore(origin, target, automatic)
        }
    }

    internal fun switch(next: String?) {
        if (app.server?.origin == next && next != null) return
        if (app.server != null || app.servers.current != next) {
            destroyBrowser()
            app.use(null)
            app.servers.select(null)
            clearBrowserData()
        }
    }

    private fun network(action: () -> Unit) {
        if (Build.VERSION.SDK_INT < 37 ||
            checkSelfPermission(Manifest.permission.ACCESS_LOCAL_NETWORK) == PackageManager.PERMISSION_GRANTED
        ) return action()
        permissionAction = action
        requestPermissions(arrayOf(Manifest.permission.ACCESS_LOCAL_NETWORK), LAN)
    }

    internal fun enter(s: Server, ticket: String) {
        destroyBrowser()
        reveal()
        val host = BrowserHost(this, s.origin, s.api.certificateSha256,
            onSettings = ::showSettings,
            onFailure = { message ->
                destroyBrowser()
                problem(message)
            }
        )
        browser = host
        screen.addView(host.view)
        host.open(ticket)
        presentShare()
    }

    private fun presentShare() {
        val pending = share ?: return
        share = null
        if (browser?.receiveShare(pending) != true) feedback("Could not open this shared item.")
    }

    internal fun signedOut() {
        share = null
        settings.hide()
        destroyBrowser()
        clearBrowserData()
        problem("This Device is signed out. Pair your phone again to reconnect.")
    }

    private fun destroyBrowser() {
        val host = browser ?: return
        browser = null
        screen.removeView(host.view)
        host.destroy()
    }

    private fun clearBrowserData() {
        CookieManager.getInstance().removeAllCookies(null)
        WebStorage.getInstance().deleteAllData()
    }

    internal fun problem(message: String, retryAfter: Int = 0) {
        connection.cancel()
        val page = Panel(this, centered = true)
        page.brand()
        page.title("Connection unavailable")
        page.paragraph(message)
        app.servers.current?.let { origin ->
            val retry = page.button("Reconnect", primary = true, first = true) { openSaved(origin) }
            if (retryAfter > 0) {
                retry.isEnabled = false
                retry.alpha = 0.6f
                retry.postDelayed({ retry.isEnabled = true; retry.alpha = 1f }, retryAfter * 1000L)
            }
        }
        if (app.server != null) page.button("Android settings", action = ::showSettings)
        page.button("Manage servers", first = app.servers.current == null) { showServers() }
        display(page)
    }

    private fun showSettings() {
        val s = app.server ?: return
        replacePanel(settings.render(s))
        showingSettings = true
    }

    internal fun leaveSettings() {
        if (browser != null) reveal()
        else app.server?.let { openSaved(it.origin) } ?: showServers()
    }

    internal fun updateSettings() {
        if (showingSettings) showSettings()
    }

    internal fun statusChanged() {
        settings.refreshStatus()
        if (app.refusal != null) updateSettings()
        if (app.status == "Connected") connection.connected()
    }

    internal fun retryAfterVpn(s: Server) {
        screen.postDelayed({ if (s === app.server && visible) app.retryConnection() }, 3000)
    }

    private var prompt: AlertDialog? = null
    private fun confirm(title: String, text: String, action: String, done: () -> Unit) {
        prompt = AlertDialog.Builder(this).setTitle(title).setMessage(text)
            .setNegativeButton("Cancel", null)
            .setPositiveButton(action) { _, _ -> if (visible) done() }.show()
    }

    internal fun forget(s: Server) {
        confirm("Forget this server?", "Remove the sign-in and phone permissions for ${s.origin}. If the server is offline, revoke this Device in vBot too.", "Forget") {
            if (app.server !== s) return@confirm
            val token = s.token
            val pin = s.api.certificateSha256
            connection.cancel()
            app.servers.forget(s.origin)
            switch(null)
            Thread {
                try {
                    dev.vbot.android.transport.VBotTransport(s.origin, pin).use { it.logout(token) }
                } catch (_: Exception) {
                    runOnUiThread { feedback("Server sign-out unconfirmed. Revoke the Device in vBot.") }
                }
            }.start()
            showServers()
        }
    }

    internal fun confirmLock(enabled: Boolean, done: () -> Unit) = lock.change(enabled, done)

    // API 33+ uses OnBackInvokedDispatcher registered in onCreate.
    @android.annotation.SuppressLint("GestureBackNavigation")
    @Deprecated("Compatibility with Android 8–12")
    override fun onBackPressed() = back()

    private fun back() {
        if (!visible) return
        when {
            saving -> moveTaskToBack(true)
            showingSettings -> leaveSettings()
            panel != null && browser != null -> {
                connection.cancel()
                reveal()
            }
            panel != null && !choosing -> showServers()
            browser?.back() == true -> Unit
            else -> moveTaskToBack(true)
        }
    }

    @Deprecated("The native WebView and scanner share the Activity result API")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (lock.result(requestCode, resultCode) ||
            settings.folderResult(requestCode, resultCode, data) ||
            browser?.onActivityResult(requestCode, resultCode, data) == true
        ) return
        if (requestCode == SCAN) {
            val qr = data?.getStringExtra("qr")
            if (resultCode == RESULT_OK && qr != null) {
                val confirm = Panel(this, centered = true)
                val api = try {
                    dev.vbot.android.transport.VBotTransport.fromQr(qr)
                } catch (_: IllegalArgumentException) {
                    feedback("Scan a vBot setup code from Access & devices.")
                    return
                }
                api.use {
                    confirm.brand()
                    confirm.title("Pair this phone")
                    confirm.paragraph(it.origin, color = copper)
                    confirm.paragraph("Continue only if this is the server on which you opened Add device.")
                }
                val name = confirm.input("vBot on ${Build.MODEL}", "Phone name", "Phone name")
                confirm.button("Continue", primary = true, first = true) { setup(qr, name.text.toString()) }
                confirm.button("Cancel") { showServers() }
                display(confirm)
            } else data?.getStringExtra("error")?.let(::feedback)
            return
        }
        @Suppress("DEPRECATION")
        super.onActivityResult(requestCode, resultCode, data)
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        if (code == LAN) {
            val action = permissionAction
            permissionAction = null
            // Internet-routed private VPN addresses may work without a LAN permission.
            action?.invoke()
            return
        }
        if (settings.permissionResult(code, results)) return
        if (browser?.onRequestPermissionsResult(code, permissions, results) == true) return
        super.onRequestPermissionsResult(code, permissions, results)
    }

    companion object {
        private const val SCAN = 8500
        private const val LAN = 8501
    }
}
