package dev.vbot.android.browser

import dev.vbot.android.transport.Endpoint
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.security.cert.X509Certificate

/**
 * One host per paired server. All privileged decisions use a complete HTTPS origin.
 * A WebView accepts several spellings of malformed URLs that disagree with native
 * parsers, so ambiguous authorities are rejected before normalizing the URL.
 */
internal class BrowserOrigin(raw: String, pin: String?) {
    private val endpoint = Endpoint(raw, pin.orEmpty())
    private val address = endpoint.base
    val origin = endpoint.origin
    val pinned = endpoint.certificateSha256.isNotEmpty()

    fun ticket(urlOrPath: String): String {
        val path = urlOrPath.removePrefix(origin)
        require(TICKET.matches(path))
        return origin + path
    }

    fun trusted(url: String?): Boolean = sameServer(url) != null

    fun isWebUi(url: String?): Boolean = sameServer(url)?.encodedPath == "/"

    /** A failed link stays in WebView so Back can return to the Chat. */
    fun connectionFailure(url: String?, mainFrame: Boolean, status: Int): String? {
        val path = sameServer(url)?.encodedPath ?: return null
        return when {
            status < 400 -> null
            mainFrame && path.startsWith("/auth/ticket/") -> "Sign-in link unavailable. Reconnect to vBot."
            status == 401 && (path == "/api/rpc" || path == "/api/auth/status") ->
                "Server sign-in expired. Reconnect to vBot."
            mainFrame && path == "/" -> "The server could not open vBot. Check the connection and try again."
            else -> null
        }
    }

    fun sameServer(url: String?): HttpUrl? = parse(url)?.takeIf {
        it.isHttps && it.host == address.host && it.port == address.port
    }

    /** Only the explicitly paired leaf can substitute for an unknown issuing authority. */
    fun matchesLeaf(url: String?, certificate: X509Certificate): Boolean {
        if (!trusted(url)) return false
        return runCatching {
            // A self-signed identity is always issued for this exact DNS or IP address.
            val host = address.host
            val type = if (':' in host || host.all { it in "0123456789." }) 7 else 2
            endpoint.acceptsPinnedLeaf(certificate) && certificate.subjectAlternativeNames.orEmpty().any { entry ->
                val value = entry.getOrNull(1) as? String
                entry.firstOrNull() == type && value != null && '*' !in value &&
                    HttpUrl.Builder().scheme("https").host(value).build().host == host
            }
        }.getOrDefault(false)
    }

    companion object {
        private val TICKET = Regex("/auth/ticket/[A-Za-z0-9_-]{16,256}")
        private val WEB = Regex("""https?://[^/@?#%\\\s]+(?<!:)(?:[/?#].*)?""", RegexOption.IGNORE_CASE)

        fun parse(url: String?): HttpUrl? {
            if (url == null || !WEB.matches(url) || url.any { it <= '\u001f' || it == '\\' }) {
                return null
            }
            return url.toHttpUrlOrNull()?.takeIf {
                it.encodedUsername.isEmpty() && it.encodedPassword.isEmpty()
            }
        }
    }
}
