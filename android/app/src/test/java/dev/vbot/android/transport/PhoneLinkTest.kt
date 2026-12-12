package dev.vbot.android.transport

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import javax.crypto.spec.SecretKeySpec

class PhoneLinkTest {
    private val base = "https://home.test".toHttpUrl()
    private val files = "extension:android:files"

    @Test fun registrationUsesTheOriginalClaimAndOnlyAdvertisedCallsCanRunOnce() {
        val sockets = mutableMapOf<String, Socket>()
        val factory = object : WebSocket.Factory {
            override fun newWebSocket(request: Request, listener: WebSocketListener): WebSocket {
                assertEquals("Bearer $testToken", request.header("Authorization"))
                assertNull(request.header("Origin"))
                assertNull(request.url.queryParameter("token"))
                return Socket(request, listener).also { sockets[request.url.encodedPath] = it }
            }
        }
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
        var ready = 0
        PhoneLink(factory, base, testToken, identity, "test", emptySet(),
            execute = { capability, operation, params ->
                calls.add("$capability/$operation/" + params.getString("name"))
                JSONObject().put("created", true)
            },
            ready = { ready++ }, notify = { fail("Unexpected notice") },
            failed = { failures.add(it.code) }, notices = NoticeFeed(), cleanup = { cleanup.add(it) }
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
            link.update(setOf(files))
            native.receive(JSONObject().put("type", "welcome").put("protocol", 1)
                .put("computer_id", identity.id).put("registered_id", "pc_assigned")
                .put("instance_id", hello.getString("instance_id")).put("capability_updates", 1))
            assertEquals(files, native.next().getJSONArray("capabilities").getString(0))
            assertEquals(0, ready)
            feed.receive(JSONObject("""{"type":"connection_ready","epoch":"a","last_sequence":0}"""))
            assertEquals(1, ready)

            val call = JSONObject().put("type", "call").put("id", "req_1").put("capability", files)
                .put("operation", "create").put("params", JSONObject().put("name", "test"))
            native.receive(call)
            native.receive(call)
            val result = native.next()
            assertEquals("req_1", result.getString("id"))
            assertTrue(result.getBoolean("ok"))
            assertTrue(result.getJSONObject("result").getBoolean("created"))
            link.update(emptySet())
            assertEquals(0, native.next().getJSONArray("capabilities").length())
            native.receive(call.put("id", "req_2"))
            assertEquals("computer_capability_unavailable", native.next().getJSONObject("error").getString("code"))

            feed.receive(call.put("id", "req_3"))
            feed.lost()
            native.lost()
            link.close()
            assertFalse(native.cancelled || feed.cancelled)
            cleanup.single().run()
            assertTrue(native.cancelled && feed.cancelled)
            assertEquals(listOf("auth_required"), failures)
            assertEquals(listOf("$files/create/test"), calls)
        }
    }

    private class Socket(private val request: Request, private val listener: WebSocketListener) : WebSocket {
        private val frames = LinkedBlockingQueue<JSONObject>()
        var cancelled = false
        fun open() = listener.onOpen(this, Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
            .code(101).message("Switching protocols").build())
        fun receive(frame: JSONObject) = listener.onMessage(this, frame.toString())
        fun lost() = listener.onClosing(this, 4401, "Expired")
        fun next(): JSONObject = checkNotNull(frames.poll(2, TimeUnit.SECONDS))
        override fun request() = request
        override fun queueSize() = 0L
        override fun send(text: String) = frames.offer(JSONObject(text))
        override fun send(bytes: ByteString) = false
        override fun close(code: Int, reason: String?) = true
        override fun cancel() { cancelled = true }
    }
}
