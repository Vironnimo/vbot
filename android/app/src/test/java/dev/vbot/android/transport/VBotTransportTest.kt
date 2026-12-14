package dev.vbot.android.transport

import okhttp3.Dispatcher
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

internal val testToken = "vbt_dev_" + "1".repeat(16) + "_" + "z".repeat(43)

class VBotTransportTest {
    private val address = "https://vbot.test:8443"

    @Test fun closingFromTheUiStopsNewRequestsImmediatelyButLeavesTlsCleanupToTheWorker() {
        val endpoint = Endpoint(address, "")
        val pending = mutableListOf<Runnable>()
        val worker = object : ThreadPoolExecutor(1, 1, 0, TimeUnit.SECONDS, LinkedBlockingQueue()) {
            override fun execute(command: Runnable) { pending.add(command) }
        }
        val client = endpoint.client().newBuilder().dispatcher(Dispatcher(worker)).build()
        val api = VBotTransport(endpoint, client)
        api.close()
        api.close()
        assertThrows(TransportError::class.java) { api.signedIn() }
        assertFalse(worker.isShutdown)
        pending.single().run()
        assertTrue(worker.isShutdown)
    }

    @Test fun onlyAnUnambiguousHttpsOriginCanReceiveCredentials() {
        for (invalid in listOf(
            "http://192.168.1.1", "https://me:password@home", "https://@home",
            "https://home/path/..", "https://home?token=bogus", "https://home#",
            "https://127.1", "https://127.1.", "https://0177.0.0.1", "https://0x7f000001",
            "https://%61.test", "https://server:", "https://server:65536"
        )) {
            assertThrows(IllegalArgumentException::class.java) { VBotTransport(invalid) }
        }
        VBotTransport("HTTPS://[fd00::1]:443/").use { assertEquals("https://[fd00::1]", it.origin) }
        VBotTransport("https://192.168.1.12").use {
            assertEquals("", it.certificateSha256)
            assertFalse(it.client.followRedirects)
            assertFalse(it.client.followSslRedirects)
            assertFalse(it.client.retryOnConnectionFailure)
            val outside = Request.Builder().url(address).build()
            val error = assertThrows(TransportError::class.java) { it.client.newCall(outside).execute() }
            assertEquals("access_denied", error.code)
        }
    }

    @Test fun qrContainsOnlyTheServerAddressAndOptionalLeafFingerprint() {
        val pin = "F0".repeat(32)
        val setup = JSONObject().put("url", "https://VBOT.TEST:8443/")
        VBotTransport.fromQr(setup.toString()).use {
            assertEquals(address, it.origin)
            assertEquals("", it.certificateSha256)
            assertTrue(it.acceptsSetupPin(""))
            assertFalse(it.acceptsSetupPin(pin.lowercase()))
        }
        setup.put("certificate_sha256", pin)
        VBotTransport.fromQr(setup.toString()).use {
            assertEquals(address, it.origin)
            assertEquals(pin.lowercase(), it.certificateSha256)
            assertTrue(it.acceptsSetupPin(""))
            assertTrue(it.acceptsSetupPin(pin.lowercase()))
            assertFalse(it.acceptsSetupPin("1".repeat(64)))
        }
        for (invalid in listOf(
            "{}", "[]", setup.toString() + "{}", setup.put("certificate_sha256", "").toString(),
            setup.put("certificate_sha256", pin.drop(1)).toString(),
            setup.put("certificate_sha256", pin).put("token", "bogus").toString()
        )) assertThrows(IllegalArgumentException::class.java) { VBotTransport.fromQr(invalid) }
    }

    @Test fun pairingSecretsStayOnTheirOriginalTransportAndOnlyNativeRequestsUseTheToken() {
        val endpoint = Endpoint(address, "")
        val ticket = "/auth/ticket/" + "j".repeat(32)
        var calls = 0
        val client = endpoint.client().newBuilder().addInterceptor { chain ->
            val request = chain.request()
            val body = request.body?.let { body ->
                assertTrue(body.isOneShot())
                val buffer = Buffer()
                body.writeTo(buffer)
                JSONObject(buffer.readUtf8())
            }
            val path = request.url.encodedPath
            val signed = calls >= 4
            assertNull(request.header("Cookie"))
            assertEquals(if (signed) "Bearer $testToken" else null, request.header("Authorization"))
            val result = when (calls++) {
                0 -> {
                    assertEquals("/api/auth/status", path)
                    """{"mode":"authenticated","authenticated":false}"""
                }
                1 -> {
                    assertEquals("/api/auth/pair/start", path)
                    assertEquals("android", body?.getString("kind"))
                    assertEquals("Test phone", body?.getString("name"))
                    """{"code":"2345-6789","request_id":"r","poll_secret":"s","poll_interval":2,"expires_in":120}"""
                }
                2 -> {
                    assertEquals("/api/auth/pair/poll", path)
                    assertEquals("r", body?.getString("request_id"))
                    assertEquals("s", body?.getString("poll_secret"))
                    """{"status":"pending"}"""
                }
                3 -> """{"status":"approved","token":"$testToken","device":{"kind":"android"}}"""
                4 -> """{"mode":"authenticated","authenticated":true,"principal":"device","device":{"kind":"android"}}"""
                5 -> {
                    assertEquals("/api/rpc", path)
                    assertEquals("auth.login_ticket", body?.getString("method"))
                    val landing = endpoint.base.resolve(body!!.getJSONObject("params").getString("next"))!!
                    assertEquals("android", landing.queryParameter("accessor"))
                    assertEquals("agent@project", landing.queryParameter("open_agent"))
                    assertEquals("s&x", landing.queryParameter("open_session"))
                    assertEquals(3, landing.querySize)
                    """{"ok":true,"result":{"path":"$ticket"}}"""
                }
                else -> {
                    assertEquals("devices.logout", body?.getString("method"))
                    """{"ok":true,"result":{}}"""
                }
            }
            Response.Builder().request(request).protocol(Protocol.HTTP_1_1).code(200).message("OK")
                .body(result.toResponseBody()).build()
        }.build()
        VBotTransport(endpoint, client).use { api ->
            assertFalse(api.signedIn())
            val request = api.startPairing("Test phone")
            assertEquals("2345-6789", request.code)
            VBotTransport("https://elsewhere.test").use { other ->
                assertThrows(TransportError::class.java) { other.poll(request) }
            }
            assertNull(api.poll(request))
            val token = api.poll(request)!!
            assertTrue(api.signedIn(token))
            assertEquals(address + ticket, api.ticket(token, "agent@project", "s&x"))
            api.logout(token)
            assertEquals(7, calls)
        }
    }

    @Test fun anUnexpectedTicketOrErrorCannotLeakSecretsIntoTheBrowserOrDiagnostics() {
        val endpoint = Endpoint(address, "")
        var count = 0
        val client = endpoint.client().newBuilder().addInterceptor { chain ->
            val result = """{"ok":true,"result":{"path":"https://elsewhere.test/$testToken"}}"""
            Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1)
                .code(listOf(200, 401, 429)[count++]).header("Retry-After", "15")
                .message(testToken).body(result.toResponseBody()).build()
        }.build()
        VBotTransport(endpoint, client).use { api ->
            for (expected in listOf("protocol", "auth_required", "rate_limited")) {
                val error = assertThrows(TransportError::class.java) { api.ticket(testToken) }
                assertEquals(expected, error.code)
                if (expected == "rate_limited") assertEquals(15, error.retryAfter)
                assertFalse(error.toString().contains(testToken))
            }
        }
    }
}
