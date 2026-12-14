package dev.vbot.android.browser

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.util.Base64

class BrowserOriginTest {
    private val origin = "https://vbot.home.arpa"
    private val server = BrowserOrigin(origin, null)

    @Test
    fun onlyThePairedWebUiOwnsAndroidActions() {
        assertTrue(server.isWebUi("https://VBOT.home.arpa:443/?accessor=android#chat"))
        assertTrue(server.trusted("$origin/api/rpc"))
        assertFalse(server.isWebUi("$origin/api/file.html"))
        listOf(
            null, "http://vbot.home.arpa/", "$origin:8443/", "$origin.evil.test/",
            "$origin@evil.test/", "https://user@vbot.home.arpa/", "https://@vbot.home.arpa/",
            "https://evil.test\\@vbot.home.arpa/", "https://%76bot.home.arpa/", "$origin:/",
            "file:///data/", "javascript:alert(1)", "vbot://settings",
        ).forEach { assertFalse(it, server.trusted(it)) }
    }

    @Test
    fun onlyWebUiAndSignInErrorsEndTheConnection() {
        assertNull(server.connectionFailure("$origin/api/files/missing", true, 404))
        assertNull(server.connectionFailure("$origin/api/rpc", true, 405))
        assertNull(server.connectionFailure("$origin/", false, 503))
        assertNull(server.connectionFailure("https://elsewhere.test/api/rpc", false, 401))
        assertNotNull(server.connectionFailure("$origin/?accessor=android", true, 503))
        assertNotNull(server.connectionFailure("$origin/auth/ticket/expired", true, 400))
        assertNotNull(server.connectionFailure("$origin/api/rpc", false, 401))
        assertNotNull(server.connectionFailure("$origin/api/auth/status", false, 401))
    }

    @Test
    fun signInLoadsOnlyATicketFromTheConfiguredServer() {
        val path = "/auth/ticket/abcdefghijklmno_-p"
        assertEquals(origin + path, server.ticket(path))
        assertEquals(origin + path, server.ticket(origin + path))
        listOf(
            "/", "https://evil.test$path", "$origin.evil.test$path", "$path#fragment",
            "$path?next=https://evil.test", "/auth/ticket/short", "$path/../index.html",
        ).forEach { assertThrows(IllegalArgumentException::class.java) { server.ticket(it) } }
    }

    @Test
    fun aLocalIssuerExceptionRequiresTheExactQrLeafOriginAndCertificateName() {
        // Public test leaf with a single DNS name, IPv4 and IPv6, valid from 2000 to 9999.
        val der = Base64.getDecoder().decode(
            "MIIBVzCB/qADAgECAgEBMAoGCCqGSM49BAMCMBkxFzAVBgNVBAMMDnZib3QuaG9tZS5hcnBhMCAX" +
                "DTAwMDEwMTAwMDAwMFoYDzk5OTkwMTAxMDAwMDAwWjAZMRcwFQYDVQQDDA52Ym90LmhvbWUu" +
                "YXJwYTBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABFPN2Z62+ovDBgnDoRinDFlCglDINZuou" +
                "5pTrto8g6XJlh274YVJpEBHEuWEVo6OFUDA217GYlDi6oR4TP05C5CjNTAzMDEGA1UdEQQq" +
                "MCiCDnZib3QuaG9tZS5hcnBhhwTAqAoChxD9AAAAAAAAAAAAAAAAAAACMAoGCCqGSM49BAMCA" +
                "0gAMEUCIQCRRY963rYKfziIxSne3orxzfUPcNkSwJlAbyu8B7YnvAIgB2BGS2ynPQ5tDuG0K" +
                "QDI1iiWF2Dl4OrgqQK/v/XKwhE=",
        )
        val leaf = CertificateFactory.getInstance("X.509").generateCertificate(der.inputStream()) as X509Certificate
        val pin = "01e8cce23069ed0bcf331ba84e3264e18be32e2f015071140be160eef2a615db"
        val pinned = BrowserOrigin(origin, pin)
        assertTrue(pinned.matchesLeaf("$origin/api/rpc", leaf))
        listOf("https://192.168.10.2:8443", "https://[fd00::2]").forEach {
            assertTrue(BrowserOrigin(it, pin).matchesLeaf("$it/", leaf))
        }
        assertFalse(server.matchesLeaf(origin, leaf))
        assertFalse(BrowserOrigin(origin, "0".repeat(64)).matchesLeaf(origin, leaf))
        assertFalse(pinned.matchesLeaf("$origin:444/", leaf))
        assertFalse(pinned.matchesLeaf("https://192.168.10.2", leaf))
        val wrongName = "https://other.home.arpa"
        assertFalse(BrowserOrigin(wrongName, pin).matchesLeaf(wrongName, leaf))
    }
}
