package dev.vbot.android

import dev.vbot.android.transport.Notice
import java.util.UUID

/** Opaque Android notification actions for the current server selection. Main thread only. */
internal class NotificationActions {
    private val targets = linkedMapOf<String, Pair<String, Notice>>()
    var stopAction = UUID.randomUUID().toString()
        private set

    fun clear() {
        targets.clear()
        // A Stop intent can already be in flight when Android removes the old notification.
        stopAction = UUID.randomUUID().toString()
    }

    fun session(origin: String, notice: Notice, cancel: (String) -> Unit): String {
        // Android replaces the visible alert. Reuse its tag and action so a busy
        // Session cannot displace the destinations of unrelated visible alerts.
        val key = targets.entries.firstOrNull { (_, entry) ->
            val (server, previous) = entry
            server == origin && previous.agent == notice.agent && previous.session == notice.session
        }?.key ?: UUID.randomUUID().toString()
        targets.remove(key)
        targets[key] = origin to notice
        if (targets.size > 64) {
            val oldest = targets.keys.first()
            targets.remove(oldest)
            cancel(oldest)
        }
        return key
    }

    fun destination(action: String?, origin: String?): Notice? =
        targets.remove(action)?.takeIf { it.first == origin }?.second
}
