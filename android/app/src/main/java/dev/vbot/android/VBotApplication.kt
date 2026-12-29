package dev.vbot.android

import android.app.Application
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import dev.vbot.android.phone.HandyAccess
import dev.vbot.android.phone.PhoneActions
import dev.vbot.android.phone.PhoneIntents
import dev.vbot.android.transport.PhoneLink
import dev.vbot.android.transport.TransportError
import dev.vbot.android.vpn.VpnAttempt
import dev.vbot.android.vpn.VpnController

/** Native phone access belongs to the active server, independently of WebView navigation. */
class VBotApplication : Application() {
    internal val servers by lazy { Servers(this) }
    internal val phoneIntents by lazy { PhoneIntents(this) }
    internal var server: Server? = null
        private set
    internal var savingSignIn: String? = null
        private set
    internal var saveFailed = false
    @Volatile internal var activity: MainActivity? = null
        private set
    internal var service: LinkService? = null
    internal var supportedCapabilities: Set<String>? = null
        private set
    internal var status = "Disconnected"
        private set
    @Volatile private var epoch = 0L
    private var link: PhoneLink? = null
    private var retry = 0
    private var attemptedVpn = false
    private var holdUntil = 0L
    private var blocked = false
    internal var refusal: String? = null
        private set
    private val main = Handler(Looper.getMainLooper())
    private val reconnect = Runnable { connect() }
    private val pauseLink = Runnable {
        // A failed link is already detached. Keep its retry timer so reopening
        // during Retry-After cannot strand the app. connect() rechecks visibility.
        if (activity == null && service == null && link != null) detach()
    }
    private val changes = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            main.post {
                if (!blocked && link == null && SystemClock.elapsedRealtime() >= holdUntil) connect()
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        Alerts.createChannels(this)
        getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(changes)
    }

    internal fun show(owner: MainActivity) {
        activity = owner
        main.removeCallbacks(pauseLink)
        refresh()
    }

    internal fun hide(owner: MainActivity) {
        if (activity !== owner) return
        activity = null
        // A background link must withdraw foreground-only capabilities immediately.
        updateSharing()
        if (service == null) main.postDelayed(pauseLink, 1000)
    }

    internal fun saveSignIn(approved: Server) {
        savingSignIn = approved.origin
        activity?.showSaving(approved.origin)
        servers.remember(approved) { saved ->
            savingSignIn = null
            if (saved) {
                servers.select(approved.origin)
                use(approved)
            } else {
                approved.api.close()
                saveFailed = true
            }
            activity?.resumeApp()
        }
    }

    internal fun use(next: Server?) {
        if (next === server) return
        server?.deactivate()
        detach()
        server?.api?.close()
        Alerts.clear(this)
        server = next
        blocked = false
        refusal = null
        attemptedVpn = false
        retry = 0
        holdUntil = 0
        refresh()
    }

    internal fun refresh() {
        HandyAccess.refresh()
        phoneIntents.refresh()
        val s = server
        if (s?.inBackground == true) {
            if (activity != null && service == null) {
                try {
                    startForegroundService(Intent(this, LinkService::class.java))
                } catch (_: RuntimeException) {
                    backgroundFailed()
                }
            }
        } else {
            stopService(Intent(this, LinkService::class.java))
        }
        if (s == null) return
        val current = link
        if (current != null) {
            updateSharing()
        } else if (!blocked && SystemClock.elapsedRealtime() >= holdUntil) {
            connect()
        }
    }

    private fun updateSharing() {
        val s = server ?: return
        link?.update(PhoneActions(this, s::grants).available())
    }

    internal fun backgroundFailed() {
        server?.prefs?.edit()?.putBoolean("background", false)?.apply()
        phoneIntents.clear()
        HandyAccess.serviceStopped()
        activity?.feedback("Android could not start background access. Open connection settings to retry.")
    }

    internal fun serviceStopped() {
        service = null
        phoneIntents.clear()
        HandyAccess.serviceStopped()
        pauseLink.run()
        activity?.statusChanged()
    }

    internal fun retryConnection() {
        if (holdUntil > SystemClock.elapsedRealtime()) {
            activity?.feedback("The server asked us to wait before reconnecting.")
            return
        }
        detach()
        blocked = false
        refusal = null
        retry = 0
        attemptedVpn = false
        connect()
    }

    private fun detach() {
        epoch++
        supportedCapabilities = null
        HandyAccess.stop()
        phoneIntents.clear()
        main.removeCallbacks(reconnect)
        link?.close()
        link = null
        status = "Disconnected"
    }

    private fun update(text: String) {
        status = text
        service?.update(text)
        activity?.statusChanged()
    }

    private fun canConnect(s: Server) = activity != null || service != null && s.inBackground

    private fun connect() {
        val s = server ?: return
        if (link != null || blocked || !canConnect(s)) return
        main.removeCallbacks(reconnect)
        val current = ++epoch
        val phone = PhoneActions(this) { if (epoch == current) s.grants() else emptyMap() }
        update("Connecting…")
        try {
            link = s.api.connect(s.token, s.identity, s.name, phone.available(), phone::execute,
                ready = {
                    main.post {
                        if (current != epoch) return@post
                        retry = 0
                        attemptedVpn = false
                        holdUntil = 0
                        Alerts.clearVpn(this)
                        update("Connected")
                    }
                },
                notify = { notice ->
                    main.post {
                        if (current == epoch && s.alerts && activity == null) Alerts.session(this, s, notice)
                    }
                },
                failed = { error -> main.post { if (current == epoch) failed(s, error) } },
                supported = { capabilities ->
                    main.post {
                        if (current != epoch) return@post
                        supportedCapabilities = capabilities
                        activity?.updateSettings()
                    }
                }
            )
        } catch (error: TransportError) {
            failed(s, error)
        }
    }

    private fun failed(s: Server, error: TransportError) {
        detach()
        if (error.code == "auth_required") {
            val ui = activity
            servers.forget(s.origin)
            use(null)
            ui?.signedOut()
            return
        }
        blocked = error.code !in setOf("offline", "rate_limited", "devices_unavailable")
        refusal = error.code.takeIf { blocked }
        update(error.message ?: "Connection failed")
        if (blocked) return
        val canTryVpn = error.code == "offline" && canConnect(s)
        if (canTryVpn && !attemptedVpn) {
            val vpn = VpnController(this, s.prefs)
            val result = vpn.connectPreferred(activity)
            attemptedVpn = result != VpnAttempt.NOT_CONFIGURED && result != VpnAttempt.BACKGROUND_DISABLED
            if (activity == null && vpn.automaticInBackground && result == VpnAttempt.NEEDS_USER_ACTION) {
                Alerts.vpn(this)
            }
        }
        if (canTryVpn && retry == 2 && activity == null && attemptedVpn &&
            VpnController(this, s.prefs).automaticInBackground) Alerts.vpn(this)
        val seconds = maxOf(2 shl retry.coerceAtMost(5), error.retryAfter)
        retry++
        holdUntil = SystemClock.elapsedRealtime() + error.retryAfter * 1000L
        main.postDelayed(reconnect, seconds * 1000L)
    }
}
