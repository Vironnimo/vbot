package dev.vbot.android

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import dev.vbot.android.transport.Notice

private val actions = NotificationActions()

/** User-started foreground lifetime. Android must never restart an old profile after stop. */
class LinkService : Service() {
    private val app get() = application as VBotApplication
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == actions.stopAction) {
            app.server?.prefs?.edit()?.putBoolean("background", false)?.apply()
        }
        if (app.server?.inBackground != true) {
            stopSelf()
            return START_NOT_STICKY
        }
        try {
            val notification = status(app.status)
            if (Build.VERSION.SDK_INT >= 34) {
                startForeground(1, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
            } else {
                startForeground(1, notification)
            }
        } catch (_: RuntimeException) {
            app.backgroundFailed()
            stopSelf()
            return START_NOT_STICKY
        }
        app.service = this
        // The Activity may have stopped and released the link before this service started.
        app.refresh()
        return START_NOT_STICKY
    }

    private fun status(text: String): Notification {
        val stop = PendingIntent.getService(this, 1, Intent(this, LinkService::class.java).setAction(actions.stopAction),
            PendingIntent.FLAG_IMMUTABLE)
        return Alerts.builder(this, Alerts.LINK, "vBot background connection", text)
            .setOngoing(true).setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, "Stop", stop).build()).build()
    }

    internal fun update(text: String) {
        getSystemService(NotificationManager::class.java).notify(1, status(text))
    }

    override fun onDestroy() {
        if (app.service === this) app.serviceStopped()
        super.onDestroy()
    }
}

/** No message text, token, host, or personal data in Android notifications or launch intents. */
internal object Alerts {
    const val LINK = "connection"
    private const val EVENTS = "sessions"
    private const val NETWORK = "network"

    fun createChannels(context: Context) {
        context.getSystemService(NotificationManager::class.java).createNotificationChannels(listOf(
            NotificationChannel(LINK, "Background connection", NotificationManager.IMPORTANCE_LOW),
            NotificationChannel(EVENTS, "Session updates", NotificationManager.IMPORTANCE_DEFAULT),
            NotificationChannel(NETWORK, "VPN assistance", NotificationManager.IMPORTANCE_DEFAULT)
        ))
    }

    fun builder(ctx: Context, channel: String, title: String, text: String, destination: String = ""): Notification.Builder {
        val open = Intent(ctx, MainActivity::class.java).setAction(destination)
        val target = PendingIntent.getActivity(ctx, 0, open, PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(ctx, channel)
            .setContentIntent(target).setSmallIcon(R.drawable.ic_status)
            .setContentTitle(title).setContentText(text)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
    }

    fun session(context: Context, server: Server, notice: Notice) {
        val manager = context.getSystemService(NotificationManager::class.java)
        val key = actions.session(server.origin, notice) { manager.cancel(it, 3) }
        val text = when (notice.kind) {
            "approval" -> "An Agent needs your approval."
            "failure" -> "A Run failed."
            "cancelled" -> "A Run was cancelled."
            else -> "A reply is ready."
        }
        manager.notify(key, 3, builder(context, EVENTS, "vBot", text, key).setAutoCancel(true).build())
    }

    fun destination(action: String?, origin: String?): Notice? =
        actions.destination(action, origin)

    fun vpn(context: Context) {
        val notification = builder(context, NETWORK, "VPN connection needed", "Open vBot to reconnect.", "vpn")
            .setOnlyAlertOnce(true).setAutoCancel(true).build()
        context.getSystemService(NotificationManager::class.java).notify(2, notification)
    }

    fun clear(context: Context) {
        actions.clear()
        context.getSystemService(NotificationManager::class.java).cancelAll()
    }

    fun clearVpn(context: Context) = context.getSystemService(NotificationManager::class.java).cancel(2)
}
