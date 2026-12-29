package dev.vbot.android.phone

import android.app.AlertDialog
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ActivityNotFoundException
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import androidx.core.content.ContextCompat
import dev.vbot.android.Alerts
import dev.vbot.android.MainActivity
import dev.vbot.android.Panel
import dev.vbot.android.Server
import dev.vbot.android.VBotApplication
import dev.vbot.android.copper
import org.json.JSONObject
import java.lang.ref.WeakReference
import java.util.UUID

/** Android's accessibility permission alone never shares an app. Only a local
 * confirmation while connected can create this in-memory grant. All transitions
 * are on the main thread. The phone worker rechecks the exact grant on each use. */
internal object HandyAccess {
    private const val DURATION = 10 * 60_000L
    private const val CHANNEL = "handy"
    private const val NOTIFICATION = 10
    private val main by lazy { Handler(Looper.getMainLooper()) }
    private var dialog = WeakReference<AlertDialog>(null)
    private var service: HandyService? = null
    private var pending: Access? = null
    @Volatile private var active: Access? = null
    // Main thread only. A pending notification is stoppable, but grants no access.
    private val current get() = active ?: pending

    private class Access(
        val app: VBotApplication,
        val server: Server,
        val driver: HandyService,
        val target: HandyTarget,
    ) {
        val id = UUID.randomUUID().toString()
        val stopAction = UUID.randomUUID().toString()
        private val started = SystemClock.elapsedRealtime()
        val deadline = started + DURATION
        val notifyBy = started + 2000
        fun hasStop(): Boolean = try {
            app.getSystemService(NotificationManager::class.java).activeNotifications.any {
                it.id == NOTIFICATION && it.tag == stopAction
            }
        } catch (_: RuntimeException) {
            false
        }
        fun valid() = server.active && server.inBackground && SystemClock.elapsedRealtime() < deadline &&
            unlocked(app) && notificationsAllowed(app)
    }

    private fun unlocked(app: VBotApplication) =
        app.getSystemService(PowerManager::class.java).isInteractive &&
            !app.getSystemService(KeyguardManager::class.java).isKeyguardLocked

    private fun notificationsAllowed(app: VBotApplication): Boolean {
        val manager = app.getSystemService(NotificationManager::class.java)
        return manager.areNotificationsEnabled() &&
            (manager.getNotificationChannel(CHANNEL)?.importance ?: 0) > NotificationManager.IMPORTANCE_NONE
    }

    fun connected(driver: HandyService) {
        if (service !== driver) serviceStopped()
        service = driver
        (driver.application as VBotApplication).activity?.updateSettings()
    }

    fun disconnected(driver: HandyService) {
        if (service !== driver) return
        service = null
        serviceStopped()
        (driver.application as VBotApplication).activity?.updateSettings()
    }

    fun grant(server: Server): String? {
        val access = active ?: return null
        if (server !== access.server) return null
        if (access.valid() && active === access) return access.id
        main.post { if (active === access) serviceStopped() }
        return null
    }

    fun execute(
        grant: String, operation: String, params: JSONObject, stillShared: () -> Boolean, checkAccess: () -> Unit,
    ): JSONObject {
        val access = active?.takeIf { it.id == grant } ?: refuse("This feature is turned off on the phone.")
        fun activeShare() = active === access && access.server.active &&
            SystemClock.elapsedRealtime() < access.deadline && stillShared()
        fun verify() {
            // Android can remove a notification without delivering its delete intent.
            if (!access.hasStop()) {
                main.post { if (active === access) serviceStopped() }
                refuse("The Stop notification is missing. Ask the user to restart Handy-Use.")
            }
            if (!access.target.sameInstall(access.app.packageManager)) {
                main.post { if (active === access) serviceStopped() }
                refuse("The shared app changed. Ask the user to choose it again in Handy-Use.")
            }
            checkAccess()
        }
        return access.driver.execute(access.target.pkg, grant, operation, params, ::activeShare, ::verify)
    }

    private val expire = Runnable { serviceStopped() }
    private val screenOff by lazy {
        object : BroadcastReceiver() {
            override fun onReceive(context: Context, intent: Intent) = serviceStopped()
        }
    }

    /** Called within disconnect and refresh. Neither path may reconnect. */
    fun stop() {
        val access = current ?: return
        active = null
        pending = null
        main.removeCallbacks(expire)
        main.removeCallbacks(confirmStop)
        access.app.unregisterReceiver(screenOff)
        access.app.getSystemService(NotificationManager::class.java).cancel(access.stopAction, NOTIFICATION)
        main.post { access.app.activity?.updateSettings() }
    }

    fun refresh() {
        if (current?.valid() == false) stop()
    }

    fun serviceStopped() {
        val published = active
        stop()
        published?.app?.refresh()
    }

    fun stopFromNotification(action: String?) {
        if (action != null && current?.stopAction == action) serviceStopped()
    }

    // notify() can return before delivery or silently drop an alert at the system
    // limit. Advertise only after Android reports this grant's own Stop action.
    private val confirmStop = object : Runnable {
        override fun run() {
            val access = pending ?: return
            val app = access.app
            if (app.server !== access.server || app.service == null || service !== access.driver ||
                app.status != "Connected" || !access.valid() || !access.target.sameInstall(app.packageManager)
            ) return stop()
            if (!access.hasStop()) {
                if (SystemClock.elapsedRealtime() < access.notifyBy) main.postDelayed(this, 200)
                else {
                    stop()
                    app.activity?.feedback("No Stop notification. Dismiss other notifications and try again.")
                }
                return
            }
            pending = null
            active = access
            main.postDelayed(expire, access.deadline - SystemClock.elapsedRealtime())
            app.refresh()
            app.activity?.updateSettings()
        }
    }

    private fun begin(owner: MainActivity, server: Server, driver: HandyService, target: HandyTarget) {
        val app = owner.application as VBotApplication
        if (current != null || !owner.visible || app.server !== server || !server.active || service !== driver ||
            !server.inBackground || app.service == null || app.status != "Connected" || !unlocked(app) ||
            !target.sameInstall(app.packageManager)
        ) {
            owner.feedback("Access is unavailable. Reconnect and choose the app again.")
            return
        }
        val manager = app.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel(CHANNEL, "Handy-Use", NotificationManager.IMPORTANCE_DEFAULT))
        if (!notificationsAllowed(app)) {
            owner.feedback("Allow Handy-Use notifications so you can stop access at any time.")
            return
        }
        val access = Access(app, server, driver, target)
        val cancel = PendingIntent.getBroadcast(
            app, 0, Intent(app, HandyStopReceiver::class.java).setAction(access.stopAction),
            PendingIntent.FLAG_IMMUTABLE,
        )
        val notice = Alerts.builder(app, CHANNEL, "Handy-Use is active", "Agents can read and control one app.")
            .addAction(Notification.Action.Builder(null, "Stop Handy-Use", cancel).build())
            .setOngoing(true).setDeleteIntent(cancel).setTimeoutAfter(DURATION)
            .setShowWhen(true).setUsesChronometer(true).setChronometerCountDown(true)
            .setWhen(System.currentTimeMillis() + DURATION)
            .build()
        try {
            ContextCompat.registerReceiver(
                app, screenOff, IntentFilter(Intent.ACTION_SCREEN_OFF), ContextCompat.RECEIVER_NOT_EXPORTED,
            )
            pending = access
            manager.notify(access.stopAction, NOTIFICATION, notice)
        } catch (_: RuntimeException) {
            stop()
            owner.feedback("Could not enable the Stop notification. Access is off.")
            return
        }
        main.postDelayed(confirmStop, 100)
        owner.updateSettings()
    }

    fun hide(owner: MainActivity) {
        dialog.get()?.takeIf { it.ownerActivity === owner }?.dismiss()
    }

    fun render(panel: Panel, owner: MainActivity, server: Server) = with(panel) {
        section("Handy-Use")
        val access = current
        val driver = service
        if (access != null && server === access.server) {
            val sharing = if (access === active) "Sharing" else "Preparing"
            paragraph("$sharing ${access.target.label} · ${access.target.pkg}", color = copper)
            paragraph("The notification shows the time left. Locking the phone also stops access.")
            button("Stop Handy-Use", danger = true) { if (current === access) serviceStopped() }
        } else if (driver == null) {
            paragraph("To let Agents read and control one app, enable vBot Handy-Use in Android Accessibility. Then return here to choose an app and allow access for 10 minutes.")
            button("Open accessibility settings") {
                try {
                    owner.startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
                } catch (_: ActivityNotFoundException) {
                    owner.feedback("Open Android settings and choose Accessibility.")
                }
            }
        } else if (!server.inBackground) {
            paragraph("Turn on Background connection above to keep vBot connected while another app is open.")
        } else {
            paragraph("Share one app for 10 minutes. Choose from apps you installed and a few built-in utilities. Keyboards and launchers are excluded.")
            var loading = false
            button("Choose app") {
                if (loading) return@button
                loading = true
                val app = owner.application as VBotApplication
                Thread {
                    val targets = try {
                        handyTargets(app.packageManager)
                    } catch (_: RuntimeException) {
                        null
                    }
                    main.post {
                        loading = false
                        if (!view.isAttachedToWindow || !owner.visible || app.server !== server || service !== driver) return@post
                        if (targets == null) owner.feedback("Could not load apps. Try again.")
                        else if (targets.isEmpty()) owner.feedback("No supported apps found.")
                        else chooseTarget(owner, server, driver, targets)
                    }
                }.start()
            }
        }
        Unit
    }

    private fun chooseTarget(owner: MainActivity, server: Server, driver: HandyService, targets: List<HandyTarget>) {
        val items = targets.map { "${it.label}   ·   ${it.pkg}" }.toTypedArray()
        val picker = AlertDialog.Builder(owner).setTitle("Choose one app").setItems(items) { _, which ->
            val target = targets[which]
            val confirm = AlertDialog.Builder(owner).setTitle("Allow 10 minutes of control?")
                .setMessage(
                    "${target.label}\n${target.pkg}\n\n" +
                        "Agents you allow on ${server.origin} can read and control this app in any visible account or work profile. " +
                        "They can send messages and change data. Screen text can reach the server and Model provider.\n\n" +
                        "Stop from the notification or lock the phone."
                )
                .setPositiveButton("Allow for 10 minutes") { _, _ -> begin(owner, server, driver, target) }
                .setNegativeButton("Cancel", null).show()
            confirm.setOwnerActivity(owner)
            confirm.getButton(AlertDialog.BUTTON_POSITIVE).filterTouchesWhenObscured = true
            dialog = WeakReference(confirm)
        }.setNegativeButton("Cancel", null).show()
        picker.setOwnerActivity(owner)
        dialog = WeakReference(picker)
    }
}

/** Explicit, unexported receiver allows stopping without opening or unlocking vBot. */
class HandyStopReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = HandyAccess.stopFromNotification(intent.action)
}
