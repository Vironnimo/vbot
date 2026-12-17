package dev.vbot.android

import dev.vbot.android.transport.Notice
import org.junit.Assert.*
import org.junit.Test

class NotificationActionsTest {
    private val origin = "https://home.test"
    private val actions = NotificationActions()
    private val cancelled = mutableListOf<String>()
    private fun post(notice: Notice) = actions.session(origin, notice) { cancelled.add(it) }

    @Test fun replacementKeepsOtherSessionAlertsActionableAndOpensTheLatestNoticeOnce() {
        val quiet = Notice("approval", "amy", "one")
        val busy = Notice("reply", "amy@project", "one")
        val first = post(quiet)
        val second = post(busy)
        repeat(65) { assertEquals(second, post(busy.copy(kind = "failure"))) }
        assertTrue(cancelled.isEmpty())
        assertEquals(quiet, actions.destination(first, origin))
        assertEquals(busy.copy(kind = "failure"), actions.destination(second, origin))
        assertNull(actions.destination(second, origin))
    }

    @Test fun anEvictedDestinationAlsoWithdrawsTheCorrespondingAlert() {
        val keys = (1..65).map { post(Notice("reply", "amy", "session-$it")) }
        assertEquals(listOf(keys.first()), cancelled)
        assertNull(actions.destination(keys.first(), origin))
        assertNotNull(actions.destination(keys.last(), origin))
    }

    @Test fun leavingAServerInvalidatesPendingStopsAndSessionDestinationsEvenOnReturn() {
        val stop = actions.stopAction
        val reply = post(Notice("reply", "amy", "one"))
        actions.clear()
        assertNotEquals(stop, actions.stopAction)
        assertNull(actions.destination(reply, origin))
    }
}
