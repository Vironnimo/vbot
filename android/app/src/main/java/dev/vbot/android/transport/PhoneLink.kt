package dev.vbot.android.transport

import dev.vbot.android.phone.PhoneActions
import okhttp3.HttpUrl
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import java.io.Closeable
import java.security.MessageDigest
import java.security.SecureRandom
import javax.crypto.Mac
import javax.crypto.SecretKey
import java.util.Base64
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

private val random = SecureRandom()
private fun randomId(prefix: String) = buildString {
    append(prefix)
    repeat(16) { append("0123456789abcdefghjkmnpqrstvwxyz"[random.nextInt(32)]) }
}

class PhoneIdentity(val id: String, val key: String) {
    companion object {
        // Keep the registration across sign-outs without retaining a token or a grant.
        // Each origin sees independent material. The server assigns the routing id.
        fun derive(installation: SecretKey, origin: String): PhoneIdentity {
            val mac = Mac.getInstance("HmacSHA256").apply { init(installation) }
            val key = mac.doFinal(origin.toByteArray(Charsets.UTF_8))
            val digest = MessageDigest.getInstance("SHA-256").digest(key)
            val id = buildString {
                append("pc_")
                repeat(16) { append("0123456789abcdefghjkmnpqrstvwxyz"[digest[it].toInt() and 31]) }
            }
            return PhoneIdentity(id, Base64.getUrlEncoder().withoutPadding().encodeToString(key))
        }
    }
}

private val instanceId = randomId("app_")
private val timer = ScheduledThreadPoolExecutor(1) { task ->
    Thread(task, "Phone handshake").apply { isDaemon = true }
}.apply { removeOnCancelPolicy = true }

// One operation at a time, even across disconnects. Never queue a write for later.
private val actions = ThreadPoolExecutor(0, 1, 15, TimeUnit.SECONDS, SynchronousQueue()) { task ->
    Thread(task, "Phone action").apply { isDaemon = true }
}

private const val MAX_FRAME_BYTES = 16 * 1024 * 1024
private val legacyCapabilities = setOf(PhoneActions.FILES, PhoneActions.CALENDAR, PhoneActions.CONTACTS)
private val phoneId = Regex("extension:android:[a-z][a-z0-9_]{0,63}")

private fun supportedCapabilities(welcome: JSONObject): Set<String> {
    if (!welcome.has("phone_capabilities")) return legacyCapabilities
    val ids = welcome.optJSONArray("phone_capabilities") ?: throw TransportError("protocol")
    return buildSet {
        var bytes = 0
        for (i in 0 until ids.length()) {
            val id = ids.opt(i) as? String ?: throw TransportError("protocol")
            bytes += id.length + 4 // ASCII id, quotes and separator in the server's JSON catalog.
            if (bytes > 256 * 1024 || !phoneId.matches(id) || !add(id)) throw TransportError("protocol")
        }
    }
}

/** These sockets have one lifetime. Only the native socket can run a phone action. */
class PhoneLink internal constructor(
    private val sockets: WebSocket.Factory,
    private val base: HttpUrl,
    private val token: String,
    private val identity: PhoneIdentity,
    private val name: String,
    capabilities: Set<String>,
    private val execute: (String, String, JSONObject, () -> Boolean) -> JSONObject,
    private val ready: () -> Unit,
    private val notify: (Notice) -> Unit,
    private val failed: (TransportError) -> Unit,
    private val notices: NoticeFeed,
    private val cleanup: Executor,
    private val supported: (Set<String>) -> Unit = {},
    private val worker: Executor = actions,
) : Closeable {
    private var machine: WebSocket? = null
    private var events: WebSocket? = null
    // Re-sharing the same capability cannot revive a call admitted before withdrawal.
    // Publish a fresh map so the worker and delayed Android actions can check without locking.
    @Volatile private var offers = capabilities.associateWith { Any() }
    private var advertised = emptySet<String>()
    private var serverCapabilities: Set<String>? = null
    private val registered get() = serverCapabilities != null
    private var listening = false
    private var closed = false
    private var timeout: java.util.concurrent.ScheduledFuture<*>? = null
    private val seen = linkedSetOf<String>()

    @Synchronized
    internal fun start() {
        val native = Request.Builder().url(base.newBuilder().addPathSegments("ws/computers").build())
            .authorize(token).build()
        val feed = Request.Builder().url(notices.url(base)).authorize(token).build()
        timeout = timer.schedule({ stop(TransportError("offline"), handshakeOnly = true) }, 20, TimeUnit.SECONDS)
        machine = sockets.newWebSocket(native, Channel(true))
        events = sockets.newWebSocket(feed, Channel(false))
    }

    private inner class Channel(private val native: Boolean) : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            if (!native) return
            val sent = synchronized(this@PhoneLink) {
                if (closed) return
                // Older servers reject the entire connection for a single unknown phone capability.
                advertised = offers.keys.intersect(legacyCapabilities)
                val hello = JSONObject().put("type", "hello").put("protocol", 1)
                    .put("computer_id", identity.id).put("key", identity.key).put("name", name)
                    .put("instance_id", instanceId).put("platform", "android")
                    .put("capabilities", JSONArray(advertised.sorted()))
                webSocket.send(hello.toString())
            }
            if (!sent) stop(TransportError("offline"))
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            try {
                if (text.length > MAX_FRAME_BYTES ||
                    text.length > MAX_FRAME_BYTES / 4 && text.toByteArray().size > MAX_FRAME_BYTES
                ) throw TransportError("protocol")
                val frame = JSONObject(text)
                var connected = false
                var negotiated: Set<String>? = null
                val messages = synchronized(this@PhoneLink) {
                    if (closed) return
                    val wasReady = registered && listening
                    val result = if (native) {
                        val welcome = !registered
                        machineMessage(frame)
                        if (welcome) negotiated = serverCapabilities
                        emptyList()
                    } else {
                        if (listening == (frame.opt("type") == "connection_ready")) throw TransportError("protocol")
                        listening = true
                        notices.receive(frame)
                    }
                    if (!wasReady && registered && listening) {
                        timeout?.cancel(false)
                        connected = true
                    }
                    result
                }
                negotiated?.let(supported)
                if (connected) ready()
                messages.forEach(notify)
            } catch (e: Exception) {
                stop(TransportError.network(e))
            } catch (_: StackOverflowError) {
                stop(TransportError("protocol"))
            }
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) = stop(TransportError("protocol"))

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            stop(response?.refusal() ?: TransportError.network(t))
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            stop(when (code) {
                4401, 4403, 4503 -> TransportError.status(code)
                1008 -> TransportError("protocol")
                else -> TransportError("offline")
            })
        }
    }

    fun update(capabilities: Set<String>) {
        try {
            synchronized(this) {
                if (closed) return
                offers = capabilities.associateWith { offers[it] ?: Any() }
                advertise()
            }
        } catch (error: TransportError) {
            stop(error)
        }
    }

    private fun advertise() {
        val accepted = offers.keys.intersect(serverCapabilities ?: return)
        if (accepted != advertised) {
            advertised = accepted
            send(JSONObject().put("type", "capabilities").put("capabilities", JSONArray(advertised.sorted())))
        }
    }

    private fun machineMessage(frame: JSONObject) {
        if (frame.opt("type") == "error") {
            val code = frame.optJSONObject("error")?.opt("code")
            throw when (code) {
                "computer_name_taken", "computer_limit_reached", "computer_identity_conflict" ->
                    TransportError(code as String)
                "computer_name_reserved" -> TransportError("computer_name_taken")
                "computer_sign_in_required" -> TransportError("access_denied")
                "computers_closed" -> TransportError("offline")
                else -> TransportError("computer_registration_failed")
            }
        }
        if (!registered) {
            if (frame.opt("type") != "welcome" || frame.opt("protocol") != 1 ||
                frame.opt("computer_id") != identity.id || frame.opt("instance_id") != instanceId ||
                frame.opt("capability_updates") != 1
            ) throw TransportError("protocol")
            serverCapabilities = supportedCapabilities(frame)
            advertise()
            return
        }
        if (frame.opt("type") != "call") throw TransportError("protocol")
        val id = frame.opt("id") as? String ?: throw TransportError("protocol")
        val capability = frame.opt("capability") as? String ?: throw TransportError("protocol")
        val operation = frame.opt("operation") as? String ?: throw TransportError("protocol")
        val params = frame.getJSONObject("params")
        if (id.length !in 1..128) throw TransportError("protocol")
        if (!seen.add(id)) return
        if (seen.size > 512) seen.remove(seen.first())
        val offer = offers[capability]
        if (offer == null || capability !in advertised) {
            send(unavailable(id))
            return
        }
        try {
            worker.execute { perform(id, capability, operation, params) { offers[capability] === offer } }
        } catch (_: RejectedExecutionException) {
            send(error(id, "computer_busy", "Nothing was changed. The phone is busy. Retry when the current operation finishes."))
        }
    }

    private fun perform(
        id: String, capability: String, operation: String, params: JSONObject, stillShared: () -> Boolean
    ) {
        try {
            if (!stillShared()) return
            val result = try {
                val value = execute(capability, operation, params, stillShared)
                JSONObject().put("type", "result").put("id", id).put("ok", true).put("result", value)
            } catch (e: IllegalArgumentException) {
                // PhoneActions alone supplies user-facing failures, never raw provider diagnostics.
                error(id, "phone_operation_failed", e.message ?: "Check phone access.")
            } catch (_: Exception) {
                error(id, "computer_execution_error", "The phone could not report the result.")
            }
            synchronized(this) {
                if (stillShared()) send(result)
            }
        } catch (e: Exception) {
            stop(TransportError.network(e))
        }
    }

    private fun unavailable(id: String) = error(id, "computer_capability_unavailable",
        "Nothing was changed. Check sharing and Android permissions on the phone.")

    private fun error(id: String, code: String, message: String): JSONObject =
        JSONObject().put("type", "result").put("id", id).put("ok", false)
            .put("error", JSONObject().put("code", code).put("message", message))

    private fun send(frame: JSONObject) {
        if (machine?.send(frame.toString()) != true) throw TransportError("offline")
    }

    override fun close() = stop(null)

    private fun stop(error: TransportError?, handshakeOnly: Boolean = false) {
        synchronized(this) {
            if (closed || handshakeOnly && registered && listening) return
            closed = true
            offers = emptyMap()
            timeout?.cancel(false)
            // Socket cancellation can write TLS records. Never do this on the UI thread.
            cleanup.execute {
                machine?.cancel()
                events?.cancel()
            }
        }
        if (error != null) failed(error)
    }
}
