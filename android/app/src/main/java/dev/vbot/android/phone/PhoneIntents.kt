package dev.vbot.android.phone

import android.app.AlertDialog
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.AlarmClock
import android.view.WindowManager
import dev.vbot.android.Alerts
import dev.vbot.android.MainActivity
import dev.vbot.android.VBotApplication
import org.json.JSONObject
import java.time.Duration
import java.time.LocalTime
import java.time.ZonedDateTime
import java.util.UUID
import java.util.concurrent.ExecutionException
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

private const val CHANNEL = "phone_actions"
private const val ALERT_ID = 4
private const val ACTION_PREFIX = "vbot.open."
private const val LIFETIME = 5 * 60_000L

/** Only vBot supplies the action, scheme and extras. The phone supplies its preferred receiver. */
private fun target(capability: String, operation: String, params: JSONObject): Intent {
    fun line(key: String, limit: Int): String {
        val value = params.text(key)
        if (value.isBlank() || value.codePointCount(0, value.length) > limit ||
            value.any { it.isISOControl() || it == '\u2028' || it == '\u2029' } ||
            value.codePoints().anyMatch { it in 0xd800..0xdfff }
        ) refuse("Pass $key as a single line of up to $limit characters.")
        return value
    }

    if (capability == PhoneActions.MAP && operation == "show") {
        val query = Uri.encode(line("query", 300))
        return Intent(Intent.ACTION_VIEW, Uri.parse("geo:0,0?q=$query"))
    }
    if (capability != PhoneActions.CLOCK) refuse("Use show for a map search.")
    val intent = when (operation) {
        "timer" -> {
            val seconds = params.integer("seconds")
            if (seconds !in 1L..86400L) refuse("Pass seconds from 1 to 86400.")
            Intent(AlarmClock.ACTION_SET_TIMER).putExtra(AlarmClock.EXTRA_LENGTH, seconds.toInt())
        }
        "alarm" -> {
            val time = params.text("time")
            if (!Regex("([01][0-9]|2[0-3]):[0-5][0-9]").matches(time)) {
                refuse("Pass time as HH:MM on the phone's 24-hour clock.")
            }
            Intent(AlarmClock.ACTION_SET_ALARM)
                .putExtra(AlarmClock.EXTRA_HOUR, time.take(2).toInt())
                .putExtra(AlarmClock.EXTRA_MINUTES, time.takeLast(2).toInt())
        }
        else -> refuse("Use alarm or timer for the phone clock.")
    }
    if (params.has("label")) intent.putExtra(AlarmClock.EXTRA_MESSAGE, line("label", 100))
    return intent
}

private fun notOpened(reason: String): Nothing = refuse("Nothing was opened. $reason")

/** A background request needs a local decision, even if the Agent already received its result. */
internal class PhoneIntents(private val app: VBotApplication) {
    private val main = Handler(Looper.getMainLooper())
    private val manager = app.getSystemService(NotificationManager::class.java)
    private var review: Pair<String, AlertDialog>? = null
    private val prompts = PhonePrompts(SystemClock::elapsedRealtime, ::visible) { key ->
        review?.takeIf { it.first == key }?.let {
            review = null
            it.second.dismiss()
        }
        manager.cancel(key, ALERT_ID)
    }

    private fun visible(key: String) = manager.activeNotifications.any { it.tag == key && it.id == ALERT_ID }

    fun execute(capability: String, operation: String, params: JSONObject, checkAccess: () -> Unit): JSONObject {
        val intent = try {
            target(capability, operation, params)
        } catch (e: PhoneRefusal) {
            notOpened(e.message.orEmpty())
        }
        // Do not let a delayed notification turn an imminent alarm into tomorrow's alarm.
        val alarm = if (operation == "alarm") {
            val now = ZonedDateTime.now()
            val today = now.with(LocalTime.parse(params.text("time")))
            if (today.isAfter(now)) today else today.plusDays(1)
        } else null
        if (intent.resolveActivity(app.packageManager) == null) {
            val receiver = if (operation == "show") "maps" else "clock"
            notOpened("Install or enable a $receiver app that handles this request.")
        }
        val details = when (operation) {
            "alarm" -> "Alarm for ${alarm?.toLocalDate()} at ${params.text("time")} local time"
            "timer" -> "Timer for ${params.integer("seconds")} seconds"
            else -> "Show this place in your maps app\n\n${params.text("query")}"
        } + (intent.getStringExtra(AlarmClock.EXTRA_MESSAGE)?.let { "\n\nLabel\n$it" } ?: "")
        val request = PhoneRequest(operation, details, {
            checkAccess()
            remainingTime(alarm)
        }) { launch(app.activity, intent) }
        val key = onMain {
            val duration = remainingTime(alarm)
            prompts.dispatch(request, duration, app.activity?.visible == true)?.also { post(it, request, duration) }
        }
        // Android can silently drop alerts at its per-app limit. Allow for asynchronous posting.
        if (key != null && !visible(key)) {
            onMain(300) { prompts.verifyDelivery(key) }
        }
        return JSONObject().put("status", if (key == null) "opened" else "notified")
    }

    private fun <T> onMain(delay: Long = 0L, action: () -> T): T {
        val task = FutureTask<T> { action() }
        if (!main.postDelayed(task, delay)) notOpened("Reopen vBot on the phone.")
        try {
            return task.get(5, TimeUnit.SECONDS)
        } catch (e: ExecutionException) {
            // PhoneActions translates unexpected errors into an uncertain delivery.
            throw (e.cause as? PhoneRefusal ?: e)
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        } catch (_: TimeoutException) {
            // Work already dispatched has an unknown outcome. Cancel any unstarted handoff.
        }
        task.cancel(false)
        refuse("Delivery is uncertain. Check the phone before trying again.")
    }

    private fun remainingTime(alarm: ZonedDateTime?): Long {
        if (alarm == null) return LIFETIME
        val now = ZonedDateTime.now()
        val remaining = Duration.between(now, alarm).toMillis()
        if (now.zone != alarm.zone || remaining <= 0) notOpened("Choose a new local alarm time.")
        return minOf(remaining, LIFETIME)
    }

    private fun launch(owner: MainActivity?, intent: Intent) {
        if (owner == null || !owner.visible || owner.isFinishing || owner.isDestroyed) {
            notOpened("Reopen vBot on the phone.")
        }
        try {
            owner.startActivity(intent)
        } catch (_: ActivityNotFoundException) {
            notOpened("Install or enable an app that handles this request.")
        } catch (_: SecurityException) {
            notOpened("Check the clock or maps app's permissions on the phone.")
        }
    }

    private fun post(key: String, request: PhoneRequest, duration: Long) {
        try {
            notify(key, request, duration)
            main.postDelayed(::refresh, duration)
        } catch (error: RuntimeException) {
            prompts.drop(key)
            throw error
        }
    }

    private fun notify(key: String, request: PhoneRequest, duration: Long) {
        if (app.server?.inBackground != true || app.service == null) notOpened("Open vBot on the phone.")
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL, "Phone requests", NotificationManager.IMPORTANCE_DEFAULT)
        )
        val channel = manager.getNotificationChannel(CHANNEL)
        if (!manager.areNotificationsEnabled() || channel == null || channel.importance == NotificationManager.IMPORTANCE_NONE) {
            notOpened("Open vBot or allow Phone requests notifications on the phone.")
        }
        // Keep delivery verifiable while App Lock delays the review after a tap.
        val alert = Alerts.builder(app, CHANNEL, request.title, "Available for up to 5 minutes.", key)
            .setTimeoutAfter(duration).setAutoCancel(false).build()
        request.checkAccess()
        manager.notify(key, ALERT_ID, alert)
    }

    /** MainActivity only delivers actions here after App Lock. No intent extras are trusted. */
    fun open(owner: MainActivity, action: String?) {
        if (action == null || !action.startsWith(ACTION_PREFIX)) return
        val request = prompts.review(action) ?: return owner.feedback("This phone request is no longer available.")
        manager.cancel(action, ALERT_ID)
        val label = if (request.operation == "show") "Open map" else "Send to Clock"
        val dialog = AlertDialog.Builder(owner)
            .setTitle(request.title)
            .setMessage(request.details)
            .setPositiveButton(label) { _, _ -> confirm(owner, action) }
            .setNegativeButton("Cancel", null)
            .setOnDismissListener { prompts.drop(action) }
            .create()
        dialog.setOwnerActivity(owner)
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        review = action to dialog
        dialog.show()
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).filterTouchesWhenObscured = true
    }

    private fun confirm(owner: MainActivity, action: String) {
        if (!owner.visible || owner !== app.activity) return
        try {
            if (!prompts.confirm(action)) owner.feedback("This phone request is no longer available.")
        } catch (error: PhoneRefusal) {
            owner.feedback(error.message.orEmpty())
        } catch (_: RuntimeException) {
            owner.feedback("Delivery is uncertain. Check the target app before trying again.")
        }
    }

    fun hide(owner: MainActivity) {
        review?.takeIf { it.second.ownerActivity === owner }?.let { prompts.drop(it.first) }
    }

    fun clear() = prompts.clear()

    fun refresh() {
        if (app.server?.inBackground != true) clear() else prompts.refresh()
    }
}

internal class PhoneRequest(
    val operation: String, val details: String, val checkAccess: () -> Unit, val launch: () -> Unit
) {
    val title = when (operation) {
        "alarm" -> "Review an alarm"
        "timer" -> "Review a timer"
        else -> "Review a map search"
    }
}

/** Main thread only. The notification carries an opaque one-use key, never the place or label. */
internal class PhonePrompts(
    private val now: () -> Long, private val visible: (String) -> Boolean, private val cancel: (String) -> Unit
) {
    private class Prompt(val request: PhoneRequest, val expires: Long)
    private val entries = mutableMapOf<String, Prompt>()
    private var reviewing: String? = null

    fun dispatch(request: PhoneRequest, duration: Long, foreground: Boolean): String? {
        refresh()
        if (reviewing != null) notOpened("Finish reviewing the previous phone request first.")
        entries.entries.firstOrNull { it.value.request.operation == request.operation }?.key?.let {
            if (visible(it)) notOpened("Review or dismiss the previous phone request first.")
            drop(it)
        }
        request.checkAccess()
        if (foreground) {
            request.launch()
            return null
        }
        val key = ACTION_PREFIX + UUID.randomUUID()
        entries[key] = Prompt(request, now() + duration)
        return key
    }

    fun verifyDelivery(key: String) {
        if (key !in entries) refuse("Delivery is uncertain. Check the phone before trying again.")
        if (reviewing != key && !visible(key)) {
            drop(key)
            notOpened("No notification was available. Open vBot on the phone.")
        }
    }

    fun review(key: String): PhoneRequest? {
        refresh()
        val prompt = entries[key] ?: return null
        if (reviewing == key) return null
        reviewing?.let(::drop)
        reviewing = key
        return prompt.request
    }

    fun confirm(key: String): Boolean {
        if (key != reviewing) return false
        val prompt = entries[key] ?: return false
        drop(key)
        if (prompt.expires <= now()) return false
        prompt.request.checkAccess()
        prompt.request.launch()
        return true
    }

    fun drop(key: String) {
        if (entries.remove(key) == null) return
        if (reviewing == key) reviewing = null
        cancel(key)
    }

    fun clear() = entries.keys.toList().forEach(::drop)

    fun refresh() {
        entries.filterValues { prompt ->
            prompt.expires <= now() || try {
                prompt.request.checkAccess()
                false
            } catch (_: PhoneRefusal) {
                true
            }
        }.keys.forEach(::drop)
    }
}
