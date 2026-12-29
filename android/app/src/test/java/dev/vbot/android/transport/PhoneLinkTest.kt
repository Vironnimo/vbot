package dev.vbot.android.transport

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import javax.crypto.spec.SecretKeySpec

class PhoneLinkTest {
    private val base = "https://home.test".toHttpUrl()
    private val files = "extension:android:files"
    private val status = "extension:android:status"
    private fun JSONObject.capabilities(): List<String> {
        val ids = getJSONArray("capabilities")
        return List(ids.length()) { ids.getString(it) }
    }
    private val sockets = mutableMapOf<String, Socket>()
    private val factory = object : WebSocket.Factory {
        override fun newWebSocket(request: Request, listener: WebSocketListener): WebSocket {
            assertEquals("Bearer $testToken", request.header("Authorization"))
            assertNull(request.header("Origin"))
            assertNull(request.url.queryParameter("token"))
            return Socket(request, listener).also { sockets[request.url.encodedPath] = it }
        }
    }

    @Test fun onlyNegotiatedCapabilitiesCanBeAdvertisedAndCalled() {
        val identity = PhoneIdentity("pc_test", "secret")
        val supported = mutableListOf<Set<String>>()
        val calls = mutableListOf<String>()
        PhoneLink(factory, base, testToken, identity, "test", setOf(files, status),
            execute = { capability, _, _, _ -> calls.add(capability); JSONObject() },
            ready = {}, notify = {}, failed = { fail(it.code) }, notices = NoticeFeed(),
            cleanup = { it.run() }, supported = { supported.add(it) }, worker = { it.run() }
        ).use { link ->
            link.start()
            val native = sockets.getValue("/ws/computers")
            native.open()
            val hello = native.next()
            assertEquals(listOf(files), hello.capabilities())
            native.receive(JSONObject().put("type", "welcome").put("protocol", 1)
                .put("computer_id", identity.id).put("instance_id", hello.getString("instance_id"))
                .put("capability_updates", 1).put("phone_capabilities", JSONArray(listOf(status))))
            assertEquals(listOf(setOf(status)), supported)
            assertEquals(listOf(status), native.next().capabilities())
            val call = JSONObject().put("type", "call").put("operation", "get").put("params", JSONObject())
            native.receive(call.put("id", "blocked").put("capability", files))
            assertFalse(native.next().getBoolean("ok"))
            link.update(setOf(files))
            assertEquals(0, native.next().getJSONArray("capabilities").length())
            link.update(setOf(files, status))
            assertEquals(listOf(status), native.next().capabilities())
            native.receive(call.put("id", "allowed").put("capability", status))
            assertTrue(native.next().getBoolean("ok"))
            assertEquals(listOf(status), calls)
        }
    }

    @Test fun registrationUsesTheOriginalClaimAndOnlyAdvertisedCallsCanRunOnce() {
        val installation = SecretKeySpec(ByteArray(32) { 1 }, "HmacSHA256")
        val identity = PhoneIdentity.derive(installation, "https://home.test")
        val recovered = PhoneIdentity.derive(installation, "https://home.test")
        assertEquals(identity.id, recovered.id)
        assertEquals(identity.key, recovered.key)
        val other = PhoneIdentity.derive(installation, "https://other.test")
        assertNotEquals(identity.id, other.id)
        assertNotEquals(identity.key, other.key)
        val calls = mutableListOf<String>()
        val failures = mutableListOf<String>()
        val cleanup = mutableListOf<Runnable>()
        val work = ArrayDeque<Runnable>()
        var duringCall: () -> Unit = {}
        lateinit var stillShared: () -> Boolean
        var ready = 0
        PhoneLink(factory, base, testToken, identity, "test", emptySet(),
            execute = { capability, operation, params, check ->
                stillShared = check
                assertTrue(check())
                calls.add("$capability/$operation/" + params.getString("name"))
                duringCall()
                JSONObject().put("created", true)
            },
            ready = { ready++ }, notify = { fail("Unexpected notice") },
            failed = { failures.add(it.code) }, notices = NoticeFeed(), cleanup = { cleanup.add(it) },
            worker = { work.addLast(it) }
        ).use { link ->
            link.start()
            val native = sockets.getValue("/ws/computers")
            val feed = sockets.getValue("/ws")
            native.open()
            feed.open()
            val hello = native.next()
            assertEquals("hello", hello.getString("type"))
            assertEquals("android", hello.getString("platform"))
            assertEquals(identity.id, hello.getString("computer_id"))
            assertEquals(identity.key, hello.getString("key"))
            assertEquals(0, hello.getJSONArray("capabilities").length())
            link.update(setOf(files, status))
            native.receive(JSONObject().put("type", "welcome").put("protocol", 1)
                .put("computer_id", identity.id).put("registered_id", "pc_assigned")
                .put("instance_id", hello.getString("instance_id")).put("capability_updates", 1))
            assertEquals(listOf(files), native.next().capabilities())
            assertEquals(0, ready)
            feed.receive(JSONObject("""{"type":"connection_ready","epoch":"a","last_sequence":0}"""))
            assertEquals(1, ready)

            val call = JSONObject().put("type", "call").put("id", "req_1").put("capability", files)
                .put("operation", "create").put("params", JSONObject().put("name", "test"))
            // A welcome without phone_capabilities must keep working with the original three.
            native.receive(JSONObject(call.toString()).put("id", "declined").put("capability", status))
            assertFalse(native.next().getBoolean("ok"))
            native.receive(call)
            native.receive(call)
            link.update(setOf(files, status, "extension:android:calendar"))
            assertEquals(2, native.next().getJSONArray("capabilities").length())
            work.removeFirst().run()
            assertTrue(work.isEmpty())
            val result = native.next()
            assertEquals("req_1", result.getString("id"))
            assertTrue(result.getBoolean("ok"))
            assertTrue(result.getJSONObject("result").getBoolean("created"))
            // An old call handed to the worker must not run under a new share.
            native.receive(call.put("id", "req_revoked"))
            link.update(emptySet())
            assertEquals(0, native.next().getJSONArray("capabilities").length())
            native.receive(call.put("id", "req_2"))
            assertEquals("computer_capability_unavailable", native.next().getJSONObject("error").getString("code"))
            link.update(setOf(files))
            native.next()
            assertFalse(stillShared())
            work.removeFirst().run()
            assertEquals(1, calls.size)
            assertTrue(native.empty)

            // Withdrawal during execution also suppresses its result after a re-share.
            duringCall = {
                link.update(emptySet())
                link.update(setOf(files))
                assertFalse(stillShared())
            }
            native.receive(call.put("id", "req_inflight"))
            work.removeFirst().run()
            repeat(2) { assertEquals("capabilities", native.next().getString("type")) }
            assertTrue(native.empty)

            native.receive(call.put("id", "req_disconnected"))
            feed.receive(call.put("id", "req_3"))
            feed.lost()
            native.lost()
            link.close()
            work.removeFirst().run()
            assertTrue(native.empty)
            assertFalse(native.cancelled || feed.cancelled)
            cleanup.single().run()
            assertTrue(native.cancelled && feed.cancelled)
            assertEquals(listOf("auth_required"), failures)
            assertEquals(List(2) { "$files/create/test" }, calls)
        }
    }

    private class Socket(private val request: Request, private val listener: WebSocketListener) : WebSocket {
        private val frames = ArrayDeque<JSONObject>()
        val empty get() = frames.isEmpty()
        var cancelled = false
        fun open() = listener.onOpen(this, Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
            .code(101).message("Switching protocols").build())
        fun receive(frame: JSONObject) = listener.onMessage(this, frame.toString())
        fun lost() = listener.onClosing(this, 4401, "Expired")
        fun next(): JSONObject = frames.removeFirst()
        override fun request() = request
        override fun queueSize() = 0L
        override fun send(text: String) = frames.add(JSONObject(text))
        override fun send(bytes: ByteString) = false
        override fun close(code: Int, reason: String?) = true
        override fun cancel() { cancelled = true }
    }
}
