package dev.vbot.android.phone

import android.content.ContentResolver
import android.content.ContentUris
import android.provider.CalendarContract.Instances
import android.provider.ContactsContract.CommonDataKinds.Email
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.provider.ContactsContract.Contacts
import android.provider.ContactsContract.Data
import org.json.JSONArray
import org.json.JSONObject
import java.time.DateTimeException
import java.time.Instant
import java.time.ZoneId
import java.time.ZoneOffset

private const val DAY_MS = 86_400_000L
private const val MAX_LOOKUP_CHARS = 256 * 1024

/** Android encodes all-day events as UTC midnights, irrespective of the selected time zone. */
internal class CalendarWindow(params: JSONObject) {
    private val start = params.integer("start")
    private val end = params.integer("end")
    private val zone = try {
        if (params.has("zone")) ZoneId.of(params.text("zone")) else ZoneOffset.UTC
    } catch (_: DateTimeException) {
        refuse("Use an IANA time zone available on the phone.")
    }

    init {
        if (start < 0 || end <= start || end > 253_402_300_799_999L) {
            refuse("Use a positive range within UTC years 1970 through 9999.")
        }
    }

    private fun dateAtUtcMidnight(ms: Long): Long =
        Instant.ofEpochMilli(ms).atZone(zone).toLocalDate().toEpochDay() * DAY_MS

    private val firstDay = dateAtUtcMidnight(start)
    private val afterLastDay = dateAtUtcMidnight(end - 1) + DAY_MS

    init {
        if (afterLastDay - firstDay > 31 * DAY_MS) {
            refuse("Split when into windows of at most 31 days each.")
        }
    }

    val queryStart = minOf(start, firstDay).coerceAtLeast(0)
    val queryEnd = maxOf(end, afterLastDay)

    fun contains(beginning: Long, ending: Long, allDay: Boolean): Boolean {
        val from = if (allDay) firstDay else start
        val until = if (allDay) afterLastDay else end
        return beginning < until && (ending > from || beginning >= from)
    }
}

internal fun calendarEvents(resolver: ContentResolver, params: JSONObject): JSONObject {
    val window = CalendarWindow(params)
    val builder = Instances.CONTENT_URI.buildUpon()
    ContentUris.appendId(builder, window.queryStart)
    ContentUris.appendId(builder, window.queryEnd)
    val cursor = resolver.query(
        builder.build(),
        arrayOf(Instances.BEGIN, Instances.END, Instances.ALL_DAY, Instances.TITLE),
        "${Instances.VISIBLE} = 1 AND (${Instances.STATUS} IS NULL OR ${Instances.STATUS} != ?)",
        arrayOf(Instances.STATUS_CANCELED.toString()),
        "${Instances.BEGIN} ASC, ${Instances.EVENT_ID} ASC",
    ) ?: refuse("Unable to query the phone calendar. Check calendar access.")
    return cursor.use {
        sequence {
            while (cursor.moveToNext()) {
                val start = cursor.getLong(0)
                val end = cursor.getLong(1)
                val allDay = cursor.getInt(2) != 0
                if (window.contains(start, end, allDay)) {
                    yield(
                        JSONObject().put("start", start).put("end", end)
                            .put("all_day", allDay).put("title", cursor.getString(3).orEmpty())
                    )
                }
            }
        }.page("events", params) { page ->
            if (page.sumOf { it.getString("title").length } > MAX_LOOKUP_CHARS) {
                refuse("Too many event details. Use a smaller date range.")
            }
            page
        }
    }
}

private data class Contact(
    val id: Long,
    val name: String,
    val phones: MutableSet<String> = linkedSetOf(),
    val emails: MutableSet<String> = linkedSetOf(),
) {
    fun json(): JSONObject = JSONObject().put("name", name)
        .put("phones", JSONArray(phones)).put("emails", JSONArray(emails))
}

internal fun searchContacts(resolver: ContentResolver, params: JSONObject): JSONObject {
    val query = params.text("query").trim()
    if (query.isEmpty() || query.length > 256) refuse("Provide part of a name, up to 256 characters.")
    // Match literal substrings locally. Android's filter matches tokens and SQLite LIKE treats
    // '%' and '_' as wildcards. Fetch phone numbers and emails only for the matching page.
    val cursor = resolver.query(
        Contacts.CONTENT_URI,
        arrayOf(Contacts._ID, Contacts.DISPLAY_NAME_PRIMARY),
        null, null,
        "${Contacts.DISPLAY_NAME_PRIMARY} ASC, ${Contacts._ID} ASC",
    ) ?: refuse("Unable to query contacts. Check contact access on the phone.")
    return cursor.use {
        sequence {
            while (cursor.moveToNext()) {
                val name = cursor.getString(1).orEmpty()
                if (name.contains(query, ignoreCase = true)) yield(Contact(cursor.getLong(0), name))
            }
        }.page("contacts", params) { page ->
            if (page.isNotEmpty()) addDetails(resolver, page)
            page.map { it.json() }
        }
    }
}

private fun addDetails(resolver: ContentResolver, contacts: List<Contact>) {
    val byId = contacts.associateBy { it.id }
    val marks = contacts.joinToString(",") { "?" }
    val args = contacts.map { it.id.toString() } + listOf(Phone.CONTENT_ITEM_TYPE, Email.CONTENT_ITEM_TYPE)
    val cursor = resolver.query(
        Data.CONTENT_URI,
        arrayOf(Data.CONTACT_ID, Data.MIMETYPE, Data.DATA1),
        "${Data.CONTACT_ID} IN ($marks) AND ${Data.MIMETYPE} IN (?,?)",
        args.toTypedArray(),
        "${Data.IS_SUPER_PRIMARY} DESC, ${Data.IS_PRIMARY} DESC, ${Data._ID} ASC",
    ) ?: refuse("Unable to query contact details. Check contact access on the phone.")
    var chars = contacts.sumOf { it.name.length }
    cursor.use {
        while (it.moveToNext()) {
            val contact = byId[it.getLong(0)] ?: continue
            val value = it.getString(2)?.takeIf(String::isNotBlank) ?: continue
            chars += value.length
            if (chars > MAX_LOOKUP_CHARS) refuse("Too many contact details. Use a more specific name.")
            when (it.getString(1)) {
                Phone.CONTENT_ITEM_TYPE -> contact.phones += value
                Email.CONTENT_ITEM_TYPE -> contact.emails += value
            }
        }
    }
}
