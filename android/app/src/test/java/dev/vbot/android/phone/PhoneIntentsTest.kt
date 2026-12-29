package dev.vbot.android.phone

import org.junit.Assert.*
import org.junit.Test

class PhoneIntentsTest {
    private var now = 12_000L
    private val cancelled = mutableListOf<String>()
    private val visible = mutableSetOf<String>()
    private val prompts = PhonePrompts({ now }, visible::contains) { cancelled.add(it) }
    private val launched = mutableListOf<String>()
    private var allowed = true

    private fun request(operation: String) =
        PhoneRequest(operation, "private details", { if (!allowed) refuse("revoked") }) { launched.add(operation) }

    private fun queue(operation: String) =
        requireNotNull(prompts.dispatch(request(operation), 500, foreground = false)).also { visible.add(it) }

    @Test fun visibleRequestsStayDistinctAndDismissedAlertsCannotLaunchAReplacement() {
        val timer = queue("timer")
        val map = queue("show")
        assertThrows(PhoneRefusal::class.java) { queue("timer") }
        assertThrows(PhoneRefusal::class.java) { prompts.dispatch(request("timer"), 500, foreground = true) }
        visible.remove(timer)
        assertNull(prompts.dispatch(request("timer"), 500, foreground = true))
        assertNull(prompts.review(timer))
        assertFalse(prompts.confirm(map))
        assertEquals("private details", prompts.review(map)?.details)
        assertThrows(PhoneRefusal::class.java) { prompts.dispatch(request("show"), 500, foreground = true) }
        assertTrue(prompts.confirm(map))
        assertFalse(prompts.confirm(map))
        assertEquals(listOf("timer", "show"), launched)
    }

    @Test fun aDroppedNotificationIsNotReportedAsDeliveredAndCannotBeOpened() {
        val key = queue("alarm")
        visible.remove(key)
        assertThrows(PhoneRefusal::class.java) { prompts.verifyDelivery(key) }
        assertNull(prompts.review(key))
        val next = queue("alarm")
        prompts.verifyDelivery(next)
        visible.remove(next)
        assertNotNull(prompts.review(next))
        prompts.verifyDelivery(next)
        assertTrue(launched.isEmpty())
    }

    @Test fun approvalRechecksTimeAccessAndConnectionBeforeLaunching() {
        val expired = queue("alarm")
        assertNotNull(prompts.review(expired))
        now += 500
        assertFalse(prompts.confirm(expired))

        val withdrawn = queue("timer")
        val other = queue("show")
        assertNotNull(prompts.review(withdrawn))
        allowed = false
        assertThrows(PhoneRefusal::class.java) { prompts.confirm(withdrawn) }
        prompts.refresh()
        allowed = true
        assertNull(prompts.review(withdrawn))
        assertNull(prompts.review(other))

        val oldConnection = queue("alarm")
        assertNotNull(prompts.review(oldConnection))
        prompts.clear()
        assertFalse(prompts.confirm(oldConnection))
        assertEquals(listOf(expired, withdrawn, other, oldConnection), cancelled)
        assertTrue(launched.isEmpty())
    }
}
