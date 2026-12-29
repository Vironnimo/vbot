package dev.vbot.android.phone

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class DeviceInfoTest {
    @Test
    fun locationIncludesAccuracyAndRejectsStaleOrInvalidFixesBeforeRounding() {
        val now = 123_000_000_000L
        val oldest = now - 60_000_000_000L
        val result = locationResult(0.0, -180.0, 2000f, oldest, now)
        assertEquals(60, result.getInt("age_seconds"))
        assertEquals(2000, result.getInt("accuracy_m"))
        for (stamp in listOf(oldest - 1, now + 1)) {
            assertThrows(PhoneRefusal::class.java) { locationResult(0.0, 0.0, 10f, stamp, now) }
        }
        assertThrows(PhoneRefusal::class.java) { locationResult(0.0, 0.0, 0f, now, now) }
        assertThrows(PhoneRefusal::class.java) { locationResult(Double.NaN, 0.0, 10f, now, now) }
    }
}
