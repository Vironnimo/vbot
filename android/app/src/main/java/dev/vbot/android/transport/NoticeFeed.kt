package dev.vbot.android.transport

import okhttp3.HttpUrl
import org.json.JSONObject
import java.util.UUID

/** An alert carries just a destination. Run text and approval details stay inside the UI. */
data class Notice(val kind: String, val agent: String, val session: String)

private data class Work(val agent: String, val session: String, val span: String)
private data class Reply(val run: String, val notice: Notice)

private fun JSONObject.text(key: String) = (opt(key) as? String).orEmpty().trim()

private fun JSONObject.span(start: String = "work_started_at") =
    text("work_span_id").ifEmpty { text(start) }

private fun JSONObject.notice(kind: String): Notice? {
    val agent = text("agent_id")
    val project = text("project_id")
    val session = text("session_id")
    if (agent.isBlank() || session.isBlank() || agent.length + session.length + project.length > 512) return null
    return Notice(kind, if (project.isEmpty()) agent else "$agent@$project", session)
}

private fun <K, V> LinkedHashMap<K, V>.remember(key: K, value: V) {
    put(key, value)
    if (size > 256) remove(keys.first())
}

/** Retain one replay cursor across reconnects to this server as this particular phone. */
internal class NoticeFeed {
    private val connectionId = UUID.randomUUID().toString()
    private var epoch = ""
    private var sequence = 0L
    private var approvalRevision = -1L
    private var pending = emptySet<String>()
    private val runs = linkedMapOf<String, Unit>()
    private val finished = linkedMapOf<Work, Unit>()
    private val latest = linkedMapOf<Work, Long>()
    private val waiting = linkedMapOf<Work, Reply>()
    private var reportsActivity = false

    fun url(base: HttpUrl): HttpUrl {
        val url = base.newBuilder().addPathSegment("ws")
            .addQueryParameter("accessor", "android").addQueryParameter("connection_id", connectionId)
        if (epoch.isNotEmpty()) {
            url.addQueryParameter("epoch", epoch).addQueryParameter("after_sequence", sequence.toString())
        }
        return url.build()
    }

    fun receive(frame: JSONObject): List<Notice> {
        val type = frame.text("type")
        if (type == "connection_ready") return connected(frame)
        val next = frame.optLong("sequence", -1)
        if (frame.text("epoch") != epoch || next <= sequence) return emptyList()
        sequence = next
        val row = frame.optJSONObject("payload") ?: return emptyList()
        when (type) {
            "permissions_approvals" -> return approvals(row)
            "resource_changed" -> {
                if (row.opt("kind") == "sessions") {
                    val read = row.optJSONObject("scope")?.text("read_run_id")
                    if (!read.isNullOrEmpty()) {
                        runs.remember(read, Unit)
                        waiting.values.removeAll { it.run == read }
                    }
                }
            }
            "session_activity_changed" -> {
                if (row.opt("state") == "idle") {
                    val route = row.notice("reply") ?: return emptyList()
                    val span = row.optJSONObject("finished_work")?.span("started_at").orEmpty()
                    val work = Work(route.agent, route.session, span)
                    finished.remember(work, Unit)
                    return listOfNotNull(waiting.remove(work)?.notice)
                }
            }
            "run_completed", "run_failed", "run_interrupted", "run_cancelled" ->
                return listOfNotNull(outcome(row, type))
        }
        return emptyList()
    }

    private fun connected(frame: JSONObject): List<Notice> {
        val current = frame.text("epoch")
        val last = frame.optLong("last_sequence", -1)
        if (current.length !in 1..128 || last < 0) throw TransportError("protocol")
        val resumed = current == epoch && frame.opt("replay_status") == "resumed"
        if (epoch != current) {
            runs.clear()
            finished.clear()
            latest.clear()
            waiting.clear()
            pending = emptySet()
        }
        epoch = current
        approvalRevision = -1
        val alerts = mutableListOf<Notice>()
        frame.optJSONObject("permissions_approvals")?.let { alerts.addAll(approvals(it)) }
        // On resume the server sends the missed events after this snapshot.
        if (!resumed) {
            sequence = last
            val rows = frame.optJSONArray("session_activity")
            reportsActivity = rows != null
            val busy = mutableSetOf<Work>()
            if (rows != null) for (i in 0 until rows.length()) {
                val row = rows.optJSONObject(i) ?: continue
                val route = row.notice("reply") ?: continue
                busy.add(Work(route.agent, route.session, row.span()))
            }
            for (work in waiting.keys - busy) waiting.remove(work)?.let { alerts.add(it.notice) }
        }
        return alerts
    }

    private fun approvals(snapshot: JSONObject): List<Notice> {
        val revision = snapshot.optLong("revision", -1)
        val rows = snapshot.optJSONArray("requests") ?: return emptyList()
        if (revision <= approvalRevision) return emptyList()
        approvalRevision = revision
        val visible = mutableSetOf<String>()
        val alerts = linkedSetOf<Notice>()
        for (i in 0 until rows.length()) {
            val request = rows.optJSONObject(i) ?: continue
            val id = request.text("id")
            if (id.isEmpty() || !visible.add(id) || id in pending) continue
            val parents = request.optJSONArray("ancestors")
            val root = parents?.optJSONObject(parents.length() - 1) ?: request
            root.notice("approval")?.let(alerts::add)
        }
        pending = visible
        return alerts.toList()
    }

    private fun outcome(row: JSONObject, type: String): Notice? {
        val id = row.text("run_id")
        if (id.isEmpty() || id in runs) return null
        val cancelled = type == "run_cancelled"
        val suppressed = row.opt("completion_read") == true || row.opt("notification_allowed") == false
        if (suppressed && !cancelled) return null
        val failed = type == "run_failed" || type == "run_interrupted"
        val kind = row.text("run_kind")
        val scheduled = kind == "cron" || row.text("schedule_id").isNotEmpty()
        if (!scheduled && kind != "user" && kind != "system") return null
        if (row.opt("contributes_to_agent_activity") == false && !(scheduled && failed)) return null
        val target = row.notice(when {
            cancelled -> "cancelled"
            failed -> "failure"
            else -> "reply"
        }) ?: return null
        runs.remember(id, Unit)
        val span = row.optJSONObject("timing")?.span().orEmpty()
        if (reportsActivity && span.isNotEmpty()) {
            val work = Work(target.agent, target.session, span)
            // The server bridges Runs independently. A late stop must not erase a newer reply.
            val terminal = row.optLong("terminal_sequence", -1)
            if (terminal >= 0) {
                if (terminal < (latest[work] ?: -1L)) return target.takeIf { failed }
                latest.remember(work, terminal)
            }
            if (failed || cancelled) {
                waiting.remove(work)
            } else if (work !in finished) {
                // A Session can consume several queued Runs before returning to idle.
                waiting.remember(work, Reply(id, target))
                return null
            }
        }
        return target.takeUnless { suppressed }
    }
}
