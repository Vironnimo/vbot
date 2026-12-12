package dev.vbot.android.vpn

import org.junit.Assert.assertEquals
import org.junit.Test

class VpnProfilesTest {
    private val saved = setOf("wireguard:Home", "wireguard:Office", "tailscale")

    @Test
    fun onlyTheExplicitPreferredProfileCanStartAutomatically() {
        val settings = VpnProfiles(saved, "wireguard:Home", null)
        val requested = mutableListOf<VpnProfile>()
        val result = settings.connectPreferred(inBackground = false) {
            requested += it
            VpnAttempt.NEEDS_USER_ACTION
        }
        assertEquals(VpnAttempt.NEEDS_USER_ACTION, result)
        assertEquals(listOf(VpnProfile("Home")), requested)
    }

    @Test
    fun backgroundConsentIsSeparateAndDoesNotTransferToAnotherProfile() {
        for (consent in listOf(null, "wireguard:Office")) {
            val settings = VpnProfiles(saved, "tailscale", consent)
            val result = settings.connectPreferred(inBackground = true) { error("No consent") }
            assertEquals(VpnAttempt.BACKGROUND_DISABLED, result)
        }
        val allowed = VpnProfiles(saved, "tailscale", "tailscale")
        val result = allowed.connectPreferred(inBackground = true) {
            assertEquals("tailscale", it.id)
            VpnAttempt.REQUESTED
        }
        assertEquals(VpnAttempt.REQUESTED, result)
    }

    @Test
    fun noAutomaticChoiceWhenThePreferredProfileIsMissingOrInvalid() {
        for (preference in listOf(null, "wireguard:home", "wireguard:", "other")) {
            val settings = VpnProfiles(saved + "wireguard:" + "other", preference, preference)
            assertEquals(saved, settings.profiles.map { it.id }.toSet())
            val result = settings.connectPreferred(inBackground = false) { error("No preferred VPN") }
            assertEquals(VpnAttempt.NOT_CONFIGURED, result)
        }
    }
}
