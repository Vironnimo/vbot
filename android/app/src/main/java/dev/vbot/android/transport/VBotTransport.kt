package dev.vbot.android.transport

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.Response
import okio.BufferedSink
import org.json.JSONException
import org.json.JSONObject
import org.json.JSONTokener
import java.io.Closeable
import java.io.IOException
import java.net.ProtocolException
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException

private val deviceToken = Regex("vbt_dev_[a-z0-9]{16}_[A-Za-z0-9_-]{43}")
private val ticketPath = Regex("/auth/ticket/[A-Za-z0-9_-]{16,256}")
private val pairingCode = Regex("[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}")
private const val MAX_REPLY_BYTES = 64L * 1024
private val jsonType = "application/json; charset=utf-8".toMediaType()

// OkHttp may retry an HTTP 503 with Retry-After: 0 even when network retries are off.
// Only the pairing workflow knows when it is safe to repeat a poll.
private class JsonPost(body: JSONObject) : RequestBody() {
    private val bytes = body.toString().toByteArray()
    override fun contentType() = jsonType
    override fun contentLength() = bytes.size.toLong()
    override fun isOneShot() = true
    override fun writeTo(sink: BufferedSink) { sink.write(bytes) }
}

// These errors cross the UI boundary. Never propagate server-supplied text, URLs,
// responses, TLS diagnostics, or libraries' exceptions into notifications or logs.
class TransportError(val code: String, val retryAfter: Int = 0) : IOException(
    when (code) {
        "offline" -> "Cannot reach the server. Check your connection or VPN."
        "tls" -> "Cannot verify the server certificate. Check the address and pairing details."
        "auth_required" -> "Your device is signed out. Pair it again."
        "access_denied" -> "This server does not allow access from this device or address."
        "devices_unavailable" -> "The server cannot check paired devices right now. Try again later."
        "rate_limited" -> "Too many sign-in attempts. Try again later."
        "unsupported" -> "Use a vBot server with HTTPS and device sign-in enabled."
        "expired" -> "The pairing code expired. Request a new one."
        "denied" -> "The pairing request was declined."
        "invalid_request" -> "Check your device name and whether the server supports Android."
        "computer_identity_conflict" -> "This phone registration belongs to another device."
        "computer_limit_reached" -> "Remove an unused computer on the server before connecting."
        "computer_name_taken" -> "Choose a unique name for this phone."
        "computer_registration_failed" -> "The server could not register this phone."
        "protocol" -> "Unexpected server response. Check the address and server version."
        else -> "Could not complete the request. Check the server and try again."
    }
) {
    companion object {
        internal fun network(error: Throwable): TransportError = when (error) {
            is TransportError -> error
            is SSLException -> TransportError("tls")
            is ProtocolException -> TransportError("protocol")
            is IOException -> TransportError("offline")
            else -> TransportError("protocol")
        }

        internal fun status(code: Int, delay: Int = 0): TransportError = when (code) {
            401, 4401 -> TransportError("auth_required")
            403, 4403 -> TransportError("access_denied")
            429 -> TransportError("rate_limited", delay.coerceAtLeast(1))
            503, 4503 -> TransportError("devices_unavailable", delay.coerceAtLeast(30))
            400 -> TransportError("invalid_request")
            409 -> TransportError("unsupported")
            else -> TransportError("protocol")
        }
    }
}

class Pairing internal constructor(
    val code: String,
    val expiresIn: Int,
    val pollInterval: Int,
    internal val endpoint: Endpoint,
    internal val request: JSONObject,
)

/** One instance per trusted origin. No cookie jar or browser-accessible device credential. */
class VBotTransport internal constructor(
    private val endpoint: Endpoint,
    val client: OkHttpClient,
) : Closeable {
    constructor(url: String, certificateSha256: String = "") : this(Endpoint(url, certificateSha256))
    private constructor(endpoint: Endpoint) : this(endpoint, endpoint.client())

    val origin = endpoint.origin
    val certificateSha256 = endpoint.certificateSha256
    private var active: PhoneLink? = null
    private var notices = NoticeFeed()
    private var registeredPhone: String? = null
    @Volatile private var closed = false

    companion object {
        fun fromQr(raw: String): VBotTransport {
            val invalid = "Scan a vBot pairing QR code from Access & devices."
            require(raw.length in 1..4096 && '\u0000' !in raw) { invalid }
            val obj = try {
                val tokener = JSONTokener(raw)
                val result = tokener.nextValue()
                require(result is JSONObject && tokener.nextClean().code == 0) { invalid }
                result
            } catch (_: JSONException) {
                throw IllegalArgumentException(invalid)
            } catch (_: StackOverflowError) {
                throw IllegalArgumentException(invalid)
            }
            val url = obj.opt("url")
            require(url is String) { invalid }
            val pin = obj.opt("certificate_sha256") ?: ""
            require(pin is String && (!obj.has("certificate_sha256") || pin.isNotEmpty()) &&
                obj.length() == if (pin.isEmpty()) 1 else 2
            ) { invalid }
            return VBotTransport(url, pin)
        }
    }

    // A setup code cannot transfer an existing Device token to a new trust anchor.
    internal fun acceptsSetupPin(pin: String): Boolean = pin.isEmpty() || pin == certificateSha256

    fun signedIn(token: String = ""): Boolean {
        val status = request("/api/auth/status", token)
        if (status.opt("mode") != "authenticated") throw TransportError("unsupported")
        return when (status.opt("authenticated")) {
            false -> false
            true -> {
                if (token.isEmpty() || status.opt("principal") != "device" ||
                    status.optJSONObject("device")?.opt("kind") != "android"
                ) throw TransportError("protocol")
                true
            }
            else -> throw TransportError("protocol")
        }
    }

    fun startPairing(name: String): Pairing {
        val response = request("/api/auth/pair/start", body = JSONObject().put("kind", "android").put("name", name))
        val code = response.opt("code") as? String
        val expires = response.optInt("expires_in")
        val interval = response.optInt("poll_interval")
        val id = response.opt("request_id") as? String
        val secret = response.opt("poll_secret") as? String
        if (code == null || !pairingCode.matches(code) || expires !in 1..3600 || interval !in 1..60 ||
            id.isNullOrBlank() || secret.isNullOrBlank()
        ) throw TransportError("protocol")
        return Pairing(code, expires, interval, endpoint, JSONObject().put("request_id", id).put("poll_secret", secret))
    }

    fun poll(pairing: Pairing): String? {
        if (pairing.endpoint !== endpoint) throw TransportError("access_denied")
        val response = request("/api/auth/pair/poll", body = pairing.request)
        return when (response.opt("status")) {
            "pending" -> null
            "expired" -> throw TransportError("expired")
            "denied" -> throw TransportError("denied")
            "approved" -> {
                val token = response.opt("token") as? String
                if (token == null || !deviceToken.matches(token) ||
                    response.optJSONObject("device")?.opt("kind") != "android"
                ) throw TransportError("protocol")
                token
            }
            else -> throw TransportError("protocol")
        }
    }

    /** Use this only for the initial native WebView navigation. Never pass it to page scripts. */
    fun ticket(token: String, agent: String? = null, session: String? = null): String {
        val landing = endpoint.base.newBuilder().addQueryParameter("accessor", "android")
        if (!agent.isNullOrBlank() && !session.isNullOrBlank()) {
            landing.addQueryParameter("open_agent", agent).addQueryParameter("open_session", session)
        }
        val params = JSONObject().put("name", "vBot Android window")
            .put("next", landing.build().toString().removePrefix(origin))
        val path = rpc(token, "auth.login_ticket", params).opt("path") as? String
        if (path == null || !ticketPath.matches(path)) throw TransportError("protocol")
        return origin + path
    }

    fun logout(token: String) {
        rpc(token, "devices.logout", JSONObject())
    }

    private fun rpc(token: String, method: String, params: JSONObject): JSONObject {
        if (token.isBlank()) throw TransportError("auth_required")
        val reply = request("/api/rpc", token, JSONObject().put("method", method).put("params", params))
        if (reply.opt("ok") != true) {
            val error = reply.optJSONObject("error")
            val retry = error?.optJSONObject("data")?.optInt("retry_after") ?: 0
            throw when (error?.opt("code")) {
                "auth_required" -> TransportError.status(401)
                "access_denied" -> TransportError.status(403)
                "rate_limited" -> TransportError.status(429, retry)
                "devices_unavailable" -> TransportError.status(503, retry)
                "auth_disabled" -> TransportError("unsupported")
                else -> TransportError("protocol")
            }
        }
        return reply.optJSONObject("result") ?: throw TransportError("protocol")
    }

    private fun request(path: String, token: String = "", body: JSONObject? = null): JSONObject {
        if (closed) throw TransportError("offline")
        val builder = Request.Builder().url(origin + path)
        if (token.isNotEmpty()) builder.authorize(token)
        if (body != null) builder.post(JsonPost(body))
        try {
            val call = client.newCall(builder.build())
            call.timeout().timeout(14, TimeUnit.SECONDS)
            return call.execute().use { response ->
                if (!response.isSuccessful) throw response.refusal()
                val source = response.body?.source() ?: throw TransportError("protocol")
                if (source.request(MAX_REPLY_BYTES + 1)) throw TransportError("protocol")
                JSONObject(source.readUtf8())
            }
        } catch (e: Exception) {
            throw TransportError.network(e)
        } catch (_: StackOverflowError) {
            throw TransportError("protocol")
        }
    }

    @Synchronized
    fun connect(
        token: String,
        identity: PhoneIdentity,
        name: String,
        capabilities: Set<String>,
        execute: (String, String, JSONObject, () -> Boolean) -> JSONObject,
        ready: () -> Unit,
        notify: (Notice) -> Unit,
        failed: (TransportError) -> Unit,
        supported: (Set<String>) -> Unit = {},
    ): PhoneLink {
        if (closed) throw TransportError("offline")
        active?.close()
        if (registeredPhone != identity.id) {
            registeredPhone = identity.id
            notices = NoticeFeed()
        }
        val link = PhoneLink(client, endpoint.base, token, identity, name, capabilities,
            execute, ready, notify, failed, notices, client.dispatcher.executorService, supported)
        active = link
        link.start()
        return link
    }

    @Synchronized
    override fun close() {
        if (closed) return
        closed = true
        active?.close()
        active = null
        // TLS close_notify and cancellation can touch the network even for idle sockets.
        val workers = client.dispatcher.executorService
        workers.execute {
            client.dispatcher.cancelAll()
            client.connectionPool.evictAll()
            workers.shutdown()
        }
    }
}

internal fun Response.refusal() = TransportError.status(code, header("Retry-After")?.toIntOrNull() ?: 0)

internal fun Request.Builder.authorize(token: String): Request.Builder {
    if (!deviceToken.matches(token)) throw TransportError("auth_required")
    return header("Authorization", "Bearer $token").header("User-Agent", "vBotAndroid/1 (Android)")
}
