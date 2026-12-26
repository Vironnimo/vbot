package dev.vbot.android.phone

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class PhoneActionsTest {
    @Test
    fun filesUseOnlyChildrenOfTheSharedFolderAndExactEdits() {
        val folder = MemoryFolder()
        val files = SharedFiles(folder) {}
        val path = "Notes/Liste.txt"
        val args = JSONObject().put("path", path)
        val original = "Äpfel\r\nBrot\r\nBrot\r\n"
        files.execute("create", args.put("content", original))
        assertEquals(original, files.execute("read", args).getString("content"))
        assertThrows(PhoneRefusal::class.java) {
            files.execute("create", args.put("content", "overwritten"))
        }
        args.put("new_string", "Milch")
        for (old in listOf("", "Banane", "Brot")) {
            assertThrows(PhoneRefusal::class.java) { files.execute("edit", args.put("old_string", old)) }
        }
        assertEquals(original, files.execute("read", args).getString("content"))
        files.execute("edit", args.put("old_string", "Äpfel"))
        assertEquals("Milch\r\nBrot\r\nBrot\r\n", files.execute("read", args).getString("content"))
        files.execute("edit", args.put("old_string", "Milch").put("new_string", ""))
        assertEquals("\r\nBrot\r\nBrot\r\n", files.execute("read", args).getString("content"))
        assertThrows(PhoneRefusal::class.java) { files.execute("delete", args) }
        val listing = files.execute("list", JSONObject().put("path", "Notes")).getJSONArray("files")
        assertEquals("Liste.txt", listing.getJSONObject(0).getString("name"))
        assertFalse(listing.getJSONObject(0).has("id"))
    }

    @Test
    fun invalidWritesCannotChangeStorageAndRevocationStopsAnEdit() {
        val folder = MemoryFolder()
        val files = SharedFiles(folder) {}
        val args = JSONObject().put("content", "ok")
        val invalid = listOf(
            "", ".", "../x", "Notes/..", "Notes/./x", "/x", "x\\y", "file:x", "a\u0000b",
            "x?", "Notes/note.", "note.txt ", "é".repeat(128),
        )
        for (path in invalid) {
            assertThrows(PhoneRefusal::class.java) { files.execute("create", args.put("path", path)) }
        }
        args.put("path", "a.txt")
        for (content in listOf("\u0000", "é".repeat(MAX_FILE_SIZE / 2 + 1))) {
            assertThrows(PhoneRefusal::class.java) { files.execute("create", args.put("content", content)) }
        }
        assertTrue(folder.contents.isEmpty())
        files.execute("create", args.put("content", "ok"))
        val revoked = SharedFiles(folder) { refuse("revoked") }
        assertThrows(PhoneRefusal::class.java) {
            revoked.execute("edit", args.put("old_string", "ok").put("new_string", "changed"))
        }
        assertEquals("ok", files.execute("read", args).getString("content"))
    }

    @Test
    fun anUnexpectedProviderRenameNeverReceivesTheRequestedContents() {
        val folder = MemoryFolder { "note (1).txt" }
        val files = SharedFiles(folder) {}
        val args = JSONObject().put("path", "note.txt").put("content", "private")
        assertThrows(PhoneRefusal::class.java) { files.execute("create", args) }
        assertTrue(folder.contents.values.single().isEmpty())
    }

    @Test
    fun listingsHaveStableOffsetsAndNoCursorAtAnExactPageBoundary() {
        val files = SharedFiles(MemoryFolder()) {}
        repeat(99) {
            files.execute("create", JSONObject().put("path", "file-$it").put("content", ""))
        }
        val first = files.execute("list", JSONObject())
        assertEquals(50, first.getJSONArray("files").length())
        val next = files.execute("list", JSONObject().put("offset", first.getInt("next_offset")))
        assertEquals(50, next.getJSONArray("files").length())
        assertFalse(next.has("next_offset"))
    }

    @Test
    fun dayWithClockChangeIncludesTimedAndAllDayEventsWithoutAdjacentDays() {
        fun ms(iso: String) = Instant.parse(iso).toEpochMilli()
        val from = ms("2026-10-24T22:00:00Z")
        val until = ms("2026-10-25T23:00:00Z")
        val args = JSONObject().put("start", from).put("end", until).put("zone", "Europe/Berlin")
        val window = CalendarWindow(args)
        assertTrue(window.contains(from - 1, from + 1, false))
        assertTrue(window.contains(from, from, false))
        assertFalse(window.contains(from - 1, from, false))
        assertFalse(window.contains(until, until + 1, false))
        val day = ms("2026-10-25T00:00:00Z")
        val tomorrow = ms("2026-10-26T00:00:00Z")
        assertTrue(window.contains(day, tomorrow, true))
        assertFalse(window.contains(ms("2026-10-24T00:00:00Z"), day, true))
        assertFalse(window.contains(tomorrow, ms("2026-10-27T00:00:00Z"), true))
        assertThrows(PhoneRefusal::class.java) { CalendarWindow(args.put("end", Long.MAX_VALUE)) }
    }

    @Test
    fun calendarWindowCountsLocalDatesAcrossTwoHourClockChanges() {
        for ((zone, start, end) in listOf(
            Triple("Antarctica/Troll", "2026-09-30T22:00:00Z", "2026-11-01T00:00:00Z"),
            Triple("America/St_Johns", "1988-10-01T01:30:00Z", "1988-11-01T03:30:00Z"),
        )) {
            val from = Instant.parse(start).toEpochMilli()
            val until = Instant.parse(end).toEpochMilli()
            val args = JSONObject().put("start", from).put("end", until).put("zone", zone)
            assertTrue(CalendarWindow(args).contains(until - 1, until, false))
            assertThrows(PhoneRefusal::class.java) { CalendarWindow(args.put("end", until + 1)) }
        }
    }

    private class MemoryFolder(private val storedName: (String) -> String = { it }) : Folder {
        override val root = "root"
        val contents = mutableMapOf<String, ByteArray>()
        private val entries = mutableListOf(root to Entry("notes", "Notes", true))

        override fun children(parent: String) = entries.filter { it.first == parent }.map { it.second }

        override fun create(parent: String, name: String): String {
            val id = "opaque-" + entries.size
            entries += parent to Entry(id, storedName(name), false)
            contents[id] = ByteArray(0)
            return id
        }

        override fun read(id: String) = contents.getValue(id)
        override fun writeIfUnchanged(
            id: String,
            expected: ByteArray,
            updated: ByteArray,
            beforeWrite: () -> Unit,
        ) {
            check(read(id).contentEquals(expected))
            beforeWrite()
            contents[id] = updated
        }
    }
}
