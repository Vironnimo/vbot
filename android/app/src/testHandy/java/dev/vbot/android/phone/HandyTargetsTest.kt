package dev.vbot.android.phone

import android.content.pm.ApplicationInfo
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HandyTargetsTest {
    @Test fun onlyUserAppsAndKnownUtilitiesCanBeSelected() {
        val excluded = setOf("third.party.keyboard", "third.party.home")
        assertTrue(eligibleTarget("example.chat", 0, excluded))
        assertTrue(eligibleTarget("com.android.deskclock", ApplicationInfo.FLAG_SYSTEM, excluded))
        assertFalse(eligibleTarget("vendor.setup", ApplicationInfo.FLAG_SYSTEM, excluded))
        assertFalse(eligibleTarget("vendor.installer", ApplicationInfo.FLAG_UPDATED_SYSTEM_APP, excluded))
        for (pkg in excluded + setOf("dev.vbot.android", "dev.vbot.android.debug", "dev.vbot.android.handy")) {
            assertFalse(eligibleTarget(pkg, 0, excluded))
        }
    }
}
