package dev.vbot.android

import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import dev.vbot.android.transport.Notice
import dev.vbot.android.transport.Pairing
import dev.vbot.android.transport.TransportError
import dev.vbot.android.transport.VBotTransport
import dev.vbot.android.vpn.VpnAttempt
import dev.vbot.android.vpn.VpnController
import java.util.concurrent.Executors

/** Foreground sign-in. Every callback is scoped to the current connection attempt. */
internal class Connection(private val ui: MainActivity, private val app: VBotApplication) {
    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private var epoch = 0L
    private var temporary: VBotTransport? = null
    private var name = "vBot on ${Build.MODEL}".take(80)
    private var pending: (() -> Unit)? = null
    private var action: Notice? = null
    private var allowVpn = true
    private var waiting: Pair<Server, Notice?>? = null

    fun cancel() {
        cancelPending()
        temporary?.close()
        temporary = null
    }

    private fun cancelPending() {
        epoch++
        pending = null
        waiting = null
        main.removeCallbacksAndMessages(null)
    }

    fun close() {
        cancel()
        worker.shutdownNow()
    }

    fun resume() {
        val next = pending
        pending = null
        next?.invoke()
    }

    private fun superseded(stamp: Long) = stamp != epoch || ui.isDestroyed || ui.isFinishing

    private fun current(stamp: Long, task: () -> Unit) {
        if (superseded(stamp)) return
        if (ui.visible) task() else pending = { current(stamp, task) }
    }

    private fun later(millis: Long, task: () -> Unit) {
        val stamp = epoch
        main.postDelayed({ current(stamp, task) }, millis)
    }

    fun afterVpn(retry: () -> Unit) = later(2800, retry)

    private fun storageFailure() {
        ui.problem("Cannot use the saved connection. Check your device storage or remove the server and pair again.")
    }

    private fun <T> async(task: () -> T, done: (T) -> Unit) {
        val stamp = epoch
        worker.execute {
            try {
                val result = task()
                main.post { current(stamp) { done(result) } }
            } catch (error: TransportError) {
                main.post { current(stamp) { failure(error) } }
            } catch (_: Exception) {
                main.post { current(stamp, ::storageFailure) }
            }
        }
    }

    fun restore(origin: String, notice: Notice? = null, automatic: Boolean = true, setupPin: String = "") {
        cancel()
        action = notice
        allowVpn = automatic
        busy("Connecting", origin)
        fun resumeSaved(server: Server) {
            if (!server.api.acceptsSetupPin(setupPin)) {
                ui.showServers()
                ui.feedback("Setup fingerprint differs. Verify it, forget this server and pair again.")
            } else if (server === app.server) {
                open(server)
            } else {
                connect(server)
            }
        }
        val active = app.server
        if (active != null && active.origin == origin) return resumeSaved(active)
        val stamp = epoch
        app.servers.read(origin) { saved ->
            if (superseded(stamp)) {
                saved?.api?.close()
                return@read
            }
            // Hold the transport even while hidden so cancel() closes a deferred restore.
            temporary = saved?.api
            current(stamp) {
                if (saved == null) storageFailure() else resumeSaved(saved)
            }
        }
    }

    fun setup(value: String, displayName: String) {
        cancel()
        val api = try {
            if (value.startsWith("{")) VBotTransport.fromQr(value) else VBotTransport(value)
        } catch (_: IllegalArgumentException) {
            ui.feedback("Enter the HTTPS address or paste the setup code from vBot.")
            return
        }
        val origin = api.origin
        ui.switch(origin)
        if (origin in app.servers.origins) {
            api.close()
            restore(origin, setupPin = api.certificateSha256)
            return
        }
        action = null
        temporary = api
        name = displayName.trim().ifBlank { "vBot on ${Build.MODEL}" }.take(80)
        allowVpn = true
        connect(null)
    }

    private fun connect(saved: Server?) {
        val api = temporary ?: return
        // A manual retry can beat a delayed VPN retry on this same transport.
        cancelPending()
        busy("Connecting", api.origin)
        async({ api.signedIn(saved?.token.orEmpty()) }) { valid ->
            if (valid && saved != null) {
                app.servers.select(saved.origin)
                temporary = null
                app.use(saved)
                open(saved)
            } else if (saved != null) {
                app.servers.forget(saved.origin)
                ui.signedOut()
            } else {
                // Only the status probe is safe to repeat automatically after VPN handoff.
                // The server may have created a pairing even when its reply was lost.
                allowVpn = false
                busy("Requesting approval", api.origin)
                async({ api.startPairing(name) }) { request ->
                    val panel = Panel(ui, centered = true)
                    panel.brand()
                    panel.title("Approve this phone")
                    panel.paragraph(api.origin, color = copper)
                    panel.code(request.code)
                    panel.paragraph("In vBot on a signed-in device, open Settings → System → Access & devices → Add device and approve this code.", 18)
                    panel.paragraph("Check that the server and code match before approving.")
                    panel.button("Cancel", first = true) { ui.showServers() }
                    ui.display(panel)
                    poll(api, request, SystemClock.elapsedRealtime() + request.expiresIn * 1000L)
                }
            }
        }
    }

    private fun poll(api: VBotTransport, request: Pairing, deadline: Long, delay: Int = request.pollInterval) {
        later(minOf(delay * 1000L, deadline - SystemClock.elapsedRealtime())) {
            if (SystemClock.elapsedRealtime() >= deadline) {
                failure(TransportError("expired"))
                return@later
            }
            async({
                // Keep the original poll secret when an approval response is lost.
                val token = try {
                    api.poll(request)
                } catch (e: TransportError) {
                    if (e.code !in setOf("offline", "rate_limited", "devices_unavailable")) throw e
                    return@async null to maxOf(request.pollInterval, e.retryAfter)
                }
                val server = token?.let { Server(api, name, app.servers.identity(api.origin), it, ui.options(api.origin)) }
                server to request.pollInterval
            }) { (approved, interval) ->
                if (approved == null) {
                    poll(api, request, deadline, interval)
                } else {
                    // The Device was approved. The application now owns both the save and the API.
                    temporary = null
                    app.saveSignIn(approved)
                }
            }
        }
    }

    private fun open(server: Server) {
        waiting = null
        val target = action
        async({ server.api.ticket(server.token, target?.agent, target?.session) }) { url ->
            if (app.server === server) ui.enter(server, url.removePrefix(server.origin))
        }
    }

    fun connected() {
        val (server, target) = waiting ?: return
        if (app.server === server && ui.visible) restore(server.origin, target, false)
    }

    private fun failure(error: TransportError) {
        val signed = app.server
        val endpoint = temporary?.origin ?: signed?.origin
        if (error.code == "auth_required" && endpoint != null) {
            app.servers.forget(endpoint)
            if (signed?.origin == endpoint) app.use(null)
            ui.signedOut()
            return
        }
        if (error.code == "offline" && endpoint != null) {
            if (allowVpn && signed == null) {
                allowVpn = false
                val attempt = VpnController(ui, ui.options(endpoint)).connectPreferred(ui)
                if (attempt == VpnAttempt.REQUESTED) {
                    busy("Connecting through VPN", endpoint)
                    later(3200) {
                        if (endpoint in app.servers.origins) restore(endpoint, action, false) else connect(null)
                    }
                    return
                }
            }
            if (signed != null) waiting = signed to action
            val panel = Panel(ui, centered = true)
            panel.brand()
            panel.title("Server unreachable")
            panel.paragraph(endpoint, color = copper)
            panel.paragraph("Check that vBot is running and that your phone can reach this network.")
            fun retry(automatic: Boolean) {
                if (endpoint in app.servers.origins) restore(endpoint, action, automatic) else {
                    allowVpn = automatic
                    connect(null)
                }
            }
            panel.button("Try again", primary = true, first = true) { retry(true) }
            panel.button("VPN connections") {
                VpnController(ui, ui.options(endpoint)).showSettings(ui) { afterVpn { retry(false) } }
            }
            panel.button("Manage servers") { ui.showServers() }
            ui.display(panel)
            return
        }
        ui.problem(error.message ?: "Connection failed.", error.retryAfter)
    }

    private fun busy(label: String, host: String) {
        val panel = Panel(ui, centered = true)
        panel.brand()
        panel.title("$label…")
        panel.paragraph(host)
        panel.button("Cancel", first = true) { ui.showServers() }
        ui.display(panel)
    }
}
