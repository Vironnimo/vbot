package dev.vbot.android.transport

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import java.net.Proxy
import java.net.URI
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager

// A private QR supplies a trust anchor for this origin only, never for the app as a whole.
// OkHttp still verifies the requested host against the certificate SAN on every connection.
internal class Endpoint(url: String, pin: String) {
    val base: HttpUrl = parseOrigin(url)
    val origin = base.toString().removeSuffix("/")
    val certificateSha256: String = pin.lowercase().also {
        require(it.isEmpty() || it.matches(Regex("[a-f0-9]{64}"))) { "Invalid certificate fingerprint." }
    }
    private val trust = certificateSha256.takeIf { it.isNotEmpty() }?.let(::PairedLeaf)

    // The browser must independently check the origin and hostname before using this.
    fun acceptsPinnedLeaf(leaf: X509Certificate): Boolean {
        if (trust == null) return false
        return try {
            trust.checkServerTrusted(arrayOf(leaf), null)
            true
        } catch (_: CertificateException) {
            false
        }
    }

    fun client(): OkHttpClient {
        val builder = OkHttpClient.Builder()
            .followRedirects(false)
            .followSslRedirects(false)
            .proxy(Proxy.NO_PROXY)
            .retryOnConnectionFailure(false)
            .connectTimeout(5, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .pingInterval(30, TimeUnit.SECONDS)
            .addInterceptor { chain ->
                val url = chain.request().url
                if (!url.isHttps || url.host != base.host || url.port != base.port ||
                    url.username.isNotEmpty() || url.password.isNotEmpty()
                ) {
                    throw TransportError("access_denied")
                }
                chain.proceed(chain.request())
            }
        if (trust != null) {
            val tls = SSLContext.getInstance("TLS")
            tls.init(null, arrayOf(trust), null)
            builder.sslSocketFactory(tls.socketFactory, trust)
        }
        return builder.build()
    }

    private fun parseOrigin(raw: String): HttpUrl {
        val text = raw.trim()
        val message = "Enter an HTTPS server address without a path or credentials."
        require(text.length in 9..2048 && text.startsWith("https://", ignoreCase = true)) { message }
        val uri = runCatching { URI(text) }.getOrNull()
        require(uri != null && !uri.rawAuthority.isNullOrBlank() &&
            uri.rawPath in listOf("", "/") && uri.rawQuery == null && uri.rawFragment == null &&
            uri.rawAuthority.none { it in "%@" } && !uri.rawAuthority.endsWith(':')
        ) { message }
        val base = requireNotNull(text.toHttpUrlOrNull()) { message }
        // Chromium also interprets e.g. 127.1 and 0177.0.0.1 as IPs, unlike OkHttp.
        // Never allow an ambiguous origin to split the native and WebView connections.
        if (base.host.trimEnd('.').substringAfterLast('.').matches(Regex("(?i)[0-9]+|0x[0-9a-f]*"))) {
            val octets = base.host.split('.')
            require(octets.size == 4 && octets.all {
                val n = it.toIntOrNull()
                n != null && n in 0..255 && n.toString() == it
            }) { message }
        }
        return base
    }
}

private class PairedLeaf(sha256: String) : X509TrustManager {
    private val expected = sha256.chunked(2).map { it.toInt(16).toByte() }.toByteArray()

    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        val leaf = chain?.firstOrNull() ?: throw CertificateException("Missing server certificate.")
        leaf.checkValidity()
        val actual = MessageDigest.getInstance("SHA-256").digest(leaf.encoded)
        if (!MessageDigest.isEqual(expected, actual)) {
            throw CertificateException("Server certificate changed.")
        }
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        throw CertificateException("Client certificates are not supported.")
    }

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}
