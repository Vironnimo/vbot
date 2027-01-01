package dev.vbot.android.transport

import okhttp3.HttpUrl.Companion.toHttpUrl
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class NoticeFeedTest {
    private val feed = NoticeFeed()
    private val row = JSONObject("""{"agent_id":"amy","project_id":"p","session_id":"s","run_kind":"user"}""")

    private fun hello(last: Int = 0, status: String = "fresh"): JSONObject =
        JSONObject().put("type", "connection_ready").put("epoch", "a").put("last_sequence", last)
            .put("replay_status", status).put("session_activity", JSONArray())

    private fun event(seq: Int, type: String, payload: JSONObject) = feed.receive(
        JSONObject().put("type", type).put("epoch", "a").put("sequence", seq).put("payload", payload)
    )

    @Test fun aReconnectReplaysMissingOutcomesOnceWithoutReplayingStaleApprovalRequests() {
        val approvals = JSONObject().put("revision", 2).put("requests", JSONArray().put(
            JSONObject().put("id", "ok").put("ancestors", JSONArray().put(row))
                .put("agent_id", "child").put("session_id", "other").put("command", "hidden")
        ))
        val pending = hello().put("permissions_approvals", approvals)
        assertEquals(listOf(Notice("approval", "amy@p", "s")), feed.receive(pending))
        val seen = row.put("run_id", "one").put("completion_read", true)
        assertTrue(event(1, "run_completed", seen).isEmpty())
        val url = feed.url("https://home.test".toHttpUrl())
        assertEquals("a", url.queryParameter("epoch"))
        assertEquals("1", url.queryParameter("after_sequence"))
        assertTrue(feed.receive(hello(4, "resumed").put("permissions_approvals", approvals)).isEmpty())
        val failure = row.put("run_id", "two").put("completion_read", false)
        assertEquals(listOf(Notice("failure", "amy@p", "s")), event(2, "run_failed", failure))
        assertTrue(event(2, "run_failed", failure).isEmpty())
        assertTrue(event(3, "run_failed", failure).isEmpty())
        assertTrue(event(4, "permissions_approvals", approvals.put("revision", 1)).isEmpty())
    }

    @Test fun queuedRunsNotifyAtIdleUnlessAlreadyReadOrSuppressed() {
        feed.receive(hello())
        val work = JSONObject().put("work_started_at", "1")
        row.put("timing", work).put("run_id", "one")
        assertTrue(event(1, "run_completed", row).isEmpty())
        assertTrue(event(2, "run_completed", row.put("run_id", "two")).isEmpty())
        val idle = JSONObject(row.toString()).put("state", "idle")
            .put("finished_work", JSONObject().put("started_at", "1"))
        assertEquals(listOf(Notice("reply", "amy@p", "s")), event(3, "session_activity_changed", idle))
        assertTrue(event(4, "run_failed", row.put("run_id", "three").put("notification_allowed", false)).isEmpty())
        // A new span can reuse the exact same wall-clock start after a correction.
        work.put("work_span_id", "span_b")
        assertTrue(event(5, "run_completed", row.put("run_id", "four").put("notification_allowed", true)).isEmpty())
        event(6, "resource_changed", JSONObject("""{"kind":"sessions","scope":{"read_run_id":"four"}}"""))
        idle.getJSONObject("finished_work").put("work_span_id", "span_b")
        assertTrue(event(7, "session_activity_changed", idle).isEmpty())

        work.put("work_span_id", "span_c")
        row.put("terminal_sequence", 10)
        assertTrue(event(8, "run_completed", row.put("run_id", "five")).isEmpty())
        val stop = row.put("run_id", "six").put("terminal_sequence", 20)
            .put("completion_read", true).put("notification_allowed", false)
        assertTrue(event(9, "run_cancelled", stop).isEmpty())
        assertTrue(feed.receive(hello(9)).isEmpty())
        val cancelled = row.put("run_id", "seven").put("terminal_sequence", 30)
            .put("completion_read", false).put("notification_allowed", true)
        assertEquals(listOf(Notice("cancelled", "amy@p", "s")), event(10, "run_cancelled", cancelled))
        assertTrue(event(11, "run_cancelled", cancelled).isEmpty())
        assertTrue(event(12, "run_completed", row.put("run_id", "eight").put("terminal_sequence", 25)).isEmpty())
        assertTrue(feed.receive(hello(12)).isEmpty())
    }
}
