package dev.vbot.android

import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.net.Uri
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import dev.vbot.android.phone.PhoneActions
import dev.vbot.android.transport.PhoneIdentity
import dev.vbot.android.transport.VBotTransport
import org.json.JSONObject
import java.security.KeyStore
import java.security.MessageDigest
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

private const val KEY_ALIAS = "vbot.mobile.credentials.v1"

internal fun Context.options(origin: String): SharedPreferences {
    val digest = MessageDigest.getInstance("SHA-256").digest(origin.toByteArray())
    return getSharedPreferences("phone-" + Base64.encodeToString(digest, Base64.NO_WRAP or Base64.URL_SAFE), Context.MODE_PRIVATE)
}

internal class Server(
    val api: VBotTransport,
    var name: String,
    val identity: PhoneIdentity,
    val token: String,
    val prefs: SharedPreferences,
) {
    val origin get() = api.origin
    @Volatile var active = true
    val inBackground get() = prefs.getBoolean("background", false)
    val alerts get() = prefs.getBoolean("alerts", false)
    fun grants(): Map<String, String> {
        if (!active) return emptyMap()
        return buildMap {
            for (cap in listOf(PhoneActions.FILES, PhoneActions.CALENDAR, PhoneActions.CONTACTS)) {
                prefs.getString(cap, null)?.let { put(cap, it) }
            }
        }
    }
}

/** No credential, phone key or private TLS trust decision in plain text or WebView storage. */
internal class Servers(private val context: Context) {
    private val saved = context.getSharedPreferences("connections", Context.MODE_PRIVATE)
    val origins get() = saved.all.keys.filter { it.startsWith("https://") }.sorted()
    val current get() = saved.getString("active", null)
    var lock: Boolean
        get() = saved.getBoolean("lock", false)
        set(value) { check(saved.edit().putBoolean("lock", value).commit()) }

    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(KEY_ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build()
        )
        return generator.generateKey()
    }

    @Synchronized fun identity(origin: String): PhoneIdentity {
        val alias = "vbot.mobile.installation.v1"
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val installation = store.getKey(alias, null) as? SecretKey ?: run {
            val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_HMAC_SHA256, "AndroidKeyStore")
            generator.init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_SIGN).setKeySize(256).build())
            generator.generateKey()
        }
        return PhoneIdentity.derive(installation, origin)
    }

    @Synchronized fun remember(server: Server) {
        val value = JSONObject().put("name", server.name).put("token", server.token)
            .put("pin", server.api.certificateSha256)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        cipher.updateAAD(server.origin.toByteArray())
        val bytes = cipher.iv + cipher.doFinal(value.toString().toByteArray())
        check(saved.edit().putString(server.origin, Base64.encodeToString(bytes, Base64.NO_WRAP))
            .putString("active", server.origin).commit())
    }

    @Synchronized fun read(origin: String): Server {
        val bytes = Base64.decode(requireNotNull(saved.getString(origin, null)), Base64.NO_WRAP)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, bytes, 0, 12))
        cipher.updateAAD(origin.toByteArray())
        val value = JSONObject(String(cipher.doFinal(bytes, 12, bytes.size - 12), Charsets.UTF_8))
        return Server(
            VBotTransport(origin, value.getString("pin")), value.getString("name"),
            identity(origin),
            value.getString("token"), context.options(origin)
        )
    }

    fun select(origin: String?) {
        check(saved.edit().putString("active", origin).commit())
    }

    fun forget(origin: String) {
        val prefs = context.options(origin)
        val folder = prefs.getString(PhoneActions.FILES, null)
        check(prefs.edit().clear().commit())
        val edit = saved.edit().remove(origin)
        if (origin == current) edit.remove("active")
        check(edit.commit())
        releaseIfUnused(folder)
    }

    fun releaseIfUnused(folder: String?) {
        if (folder == null || origins.any { context.options(it).getString(PhoneActions.FILES, null) == folder }) return
        try {
            context.contentResolver.releasePersistableUriPermission(
                Uri.parse(folder), Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
            )
        } catch (_: SecurityException) {
            // The grant may already have been withdrawn from Android settings.
        }
    }
}
