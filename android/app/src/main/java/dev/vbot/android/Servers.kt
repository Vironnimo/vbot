package dev.vbot.android

import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import dev.vbot.android.phone.HandyAccess
import dev.vbot.android.phone.PhoneActions
import dev.vbot.android.transport.PhoneIdentity
import dev.vbot.android.transport.VBotTransport
import org.json.JSONObject
import java.security.KeyStore
import java.security.MessageDigest
import java.util.concurrent.Executors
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
        private set
    private var folderRevision = 0L

    @Synchronized fun deactivate() {
        active = false
    }

    @Synchronized fun nextFolderChange() = ++folderRevision

    /** Return the folder that no longer needs a grant, including a superseded pick. */
    @Synchronized fun changeFolder(revision: Long, folder: String?): String? {
        if (!active || revision != folderRevision) return folder
        val old = prefs.getString(PhoneActions.FILES, null)
        prefs.edit().putString(PhoneActions.FILES, folder).apply()
        return old
    }

    val inBackground get() = prefs.getBoolean("background", false)
    val alerts get() = prefs.getBoolean("alerts", false)
    fun grants(): Map<String, String> {
        if (!active) return emptyMap()
        return buildMap {
            for (cap in PhoneActions.savedCapabilities) {
                prefs.getString(cap, null)?.let { put(cap, it) }
            }
            HandyAccess.grant(this@Server)?.let { put(PhoneActions.USE, it) }
        }
    }
}

/** No credential, phone key or private TLS trust decision in plain text or WebView storage. */
internal class Servers(private val context: VBotApplication) {
    private val saved = context.getSharedPreferences("connections", Context.MODE_PRIVATE)
    // The application outlives Activities. In particular, a forget must settle after any
    // already submitted name write, even if the operator immediately switches servers.
    private val storage = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val forgetting = mutableSetOf<String>()
    val origins get() = saved.all.keys.filter { it.startsWith("https://") && it !in forgetting }.sorted()
    val current get() = saved.getString("active", null)
    var lock = saved.getBoolean("lock", false)
        private set
    var savingLock = false
        private set

    fun changeLock(value: Boolean, done: (Boolean) -> Unit) {
        if (savingLock) return
        savingLock = true
        lock = true
        storage.execute {
            val ok = saved.edit().putBoolean("lock", value).commit()
            main.post {
                savingLock = false
                lock = value || !ok
                if (!ok) {
                    saved.edit().putBoolean("lock", true).apply()
                    context.activity?.feedback("Could not save App Lock. Check your device storage before leaving vBot.")
                }
                done(ok)
            }
        }
    }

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

    fun remember(server: Server, name: String = server.name, done: (Boolean) -> Unit) {
        storage.execute {
            val ok = try {
                store(server, name)
            } catch (_: Exception) {
                false
            }
            main.post { done(ok) }
        }
    }

    private fun store(server: Server, name: String): Boolean {
        val value = JSONObject().put("name", name).put("token", server.token)
            .put("pin", server.api.certificateSha256)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        cipher.updateAAD(server.origin.toByteArray())
        val bytes = cipher.iv + cipher.doFinal(value.toString().toByteArray())
        return saved.edit().putString(server.origin, Base64.encodeToString(bytes, Base64.NO_WRAP)).commit()
    }

    fun read(origin: String, done: (Server?) -> Unit) {
        // A quick switch away and back must observe any name change already submitted.
        storage.execute {
            val server = try {
                load(origin)
            } catch (_: Exception) {
                null
            }
            main.post { done(server) }
        }
    }

    private fun load(origin: String): Server {
        val bytes = Base64.decode(requireNotNull(saved.getString(origin, null)), Base64.NO_WRAP)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, bytes, 0, 12))
        cipher.updateAAD(origin.toByteArray())
        val value = JSONObject(String(cipher.doFinal(bytes, 12, bytes.size - 12), Charsets.UTF_8))
        val name = value.getString("name")
        val token = value.getString("token")
        val identity = identity(origin)
        val prefs = context.options(origin)
        return Server(VBotTransport(origin, value.getString("pin")), name, identity, token, prefs)
    }

    fun select(origin: String?) {
        // Selection changes in UI order. No background credential write can select a server.
        saved.edit().putString("active", origin).apply()
    }

    fun forget(origin: String) {
        if (!forgetting.add(origin)) return
        if (origin == current) select(null)
        storage.execute {
            val prefs = context.options(origin)
            val folder = prefs.getString(PhoneActions.FILES, null)
            val cleared = prefs.edit().clear().commit()
            val removed = saved.edit().remove(origin).commit()
            releaseIfUnused(folder)
            main.post {
                forgetting.remove(origin)
                if (!cleared || !removed) {
                    context.activity?.feedback("Could not confirm removal. Check your device storage and revoke the Device in vBot.")
                }
            }
        }
    }

    fun unshareFolder(server: Server) {
        val old = server.changeFolder(server.nextFolderChange(), null)
        storage.execute { releaseIfUnused(old) }
    }

    fun shareFolder(server: Server, folder: Uri, done: (Boolean) -> Unit) {
        val revision = server.nextFolderChange()
        storage.execute {
            val ok = try {
                context.contentResolver.takePersistableUriPermission(folder, FILE_FLAGS)
                releaseIfUnused(server.changeFolder(revision, folder.toString()))
                true
            } catch (_: SecurityException) {
                false
            }
            main.post { if (server.active) done(ok) }
        }
    }

    private fun releaseIfUnused(folder: String?) {
        if (folder == null || saved.all.keys.any {
            it.startsWith("https://") && context.options(it).getString(PhoneActions.FILES, null) == folder
        }) return
        try {
            context.contentResolver.releasePersistableUriPermission(Uri.parse(folder), FILE_FLAGS)
        } catch (_: SecurityException) {
            // The grant may already have been withdrawn from Android settings.
        }
    }

    companion object {
        const val FILE_FLAGS = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
    }
}
