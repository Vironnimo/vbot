package dev.vbot.android.phone

import android.Manifest
import android.content.ContentResolver
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.DocumentsContract
import dev.vbot.android.VBotApplication
import org.json.JSONArray
import org.json.JSONObject

/** Only the authenticated native Computer connection invokes these handlers. */
class PhoneActions(context: Context, private val grants: () -> Map<String, String>) {
    private val app = context.applicationContext

    companion object {
        const val FILES = "extension:android:files"
        const val CONTACTS = "extension:android:contacts"
        const val CALENDAR = "extension:android:calendar"
        const val STATUS = "extension:android:status"
        const val LOCATION = "extension:android:location"
        const val CLOCK = "extension:android:clock"
        const val MAP = "extension:android:map"
        const val USE = "extension:android:use"
        val savedCapabilities = listOf(FILES, CONTACTS, CALENDAR, STATUS, LOCATION, CLOCK, MAP)
    }

    private fun allowed(capability: String, grant: String): Boolean = when (capability) {
        FILES -> {
            val tree = Uri.parse(grant)
            tree.scheme == ContentResolver.SCHEME_CONTENT && DocumentsContract.isTreeUri(tree) &&
                app.contentResolver.persistedUriPermissions.any {
                    it.uri == tree && it.isReadPermission && it.isWritePermission
                }
        }
        CONTACTS -> grant == "enabled" && hasPermission(Manifest.permission.READ_CONTACTS)
        CALENDAR -> grant == "enabled" && hasPermission(Manifest.permission.READ_CALENDAR)
        STATUS, CLOCK, MAP -> grant == "enabled"
        LOCATION -> grant == "enabled" && locationAvailable(app)
        USE -> grant.isNotEmpty() // In-memory grant from HandyAccess, never read from preferences.
        else -> false
    }

    private fun hasPermission(permission: String) =
        app.checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED

    fun available(): Set<String> = grants().filter { (capability, grant) ->
        try {
            allowed(capability, grant)
        } catch (_: SecurityException) {
            false
        }
    }.keys

    /** Run on the native worker. Never expose a provider exception (often contains private data). */
    fun execute(
        capability: String, operation: String, params: JSONObject, stillShared: () -> Boolean,
    ): JSONObject {
        val mutation = capability == FILES && (operation == "create" || operation == "edit")
        var attempted = false
        try {
            val grant = grants()[capability] ?: refuse("This feature is turned off on the phone.")
            fun checkAccess() {
                if (Thread.currentThread().isInterrupted || !stillShared() || grants()[capability] != grant ||
                    !allowed(capability, grant)
                ) {
                    refuse("Phone access is unavailable. Check sharing and Android permissions on the phone.")
                }
            }

            checkAccess()
            val resolver = app.contentResolver
            val result = when {
                capability == FILES -> SharedFiles(AndroidFolder(resolver, Uri.parse(grant))) {
                    checkAccess()
                    attempted = true
                }.execute(operation, params)
                capability == CALENDAR && operation == "list" -> calendarEvents(resolver, params)
                capability == CONTACTS && operation == "search" -> searchContacts(resolver, params)
                capability == STATUS && operation == "get" -> readStatus(app)
                capability == LOCATION && operation == "get" -> readLocation(app, ::checkAccess)
                capability == CLOCK || capability == MAP ->
                    (app as VBotApplication).phoneIntents.execute(capability, operation, params, ::checkAccess)
                capability == USE -> HandyAccess.execute(grant, operation, params, stillShared, ::checkAccess)
                else -> refuse("Unsupported phone operation.")
            }
            // Recheck before releasing any data, including after a long provider query.
            checkAccess()
            return result
        } catch (e: Exception) {
            if (capability == CLOCK || capability == MAP || capability == USE) {
                if (e is PhoneRefusal) throw e
                throw IllegalArgumentException("The phone could not confirm the outcome. Check the app before trying again.")
            }
            val reason = when (e) {
                is PhoneRefusal -> e.message
                is SecurityException -> "Access denied. Check sharing and Android permissions on the phone."
                else -> "The Android data provider is unavailable. Check the phone."
            }
            val status = when {
                attempted -> "The file's state is uncertain. Check it before retrying. "
                mutation -> "Nothing was changed. "
                else -> ""
            }
            throw IllegalArgumentException(status + reason)
        }
    }
}

internal class PhoneRefusal(message: String) : IllegalArgumentException(message)

internal fun refuse(message: String): Nothing = throw PhoneRefusal(message)

internal fun JSONObject.text(key: String) = opt(key) as? String ?: refuse("Provide $key as text.")

internal fun JSONObject.integer(key: String): Long = when (val value = opt(key)) {
    is Long -> value
    is Int -> value.toLong()
    else -> refuse("Provide $key as an integer.")
}

/** Read one extra record to distinguish a final full page from an incomplete result. */
internal fun <T> Sequence<T>.page(
    key: String,
    params: JSONObject,
    render: (List<T>) -> List<JSONObject>,
): JSONObject {
    val offset = if (params.has("offset")) params.integer("offset") else 0L
    if (offset !in 0L..Int.MAX_VALUE.toLong()) refuse("Use a nonnegative offset.")
    val rows = drop(offset.toInt()).take(51).toList()
    val result = JSONObject().put(key, JSONArray(render(rows.take(50))))
    if (rows.size > 50) result.put("next_offset", offset + 50)
    return result
}
