package dev.vbot.android.browser

import org.junit.Assert.assertEquals
import org.junit.Test

class BrowserFilesTest {
    @Test
    fun aShareOrDownloadOffersOnlyAPlainFilenameAndMediaType() {
        assertEquals("report.pdf", fileName("../path\\report\u202E.pdf\r\n"))
        assertEquals("attachment", fileName("../../.."))
        assertEquals("text/plain", fileType("text/plain; charset=UTF-8"))
        assertEquals("application/vnd.api+json", fileType("application/vnd.api+json"))
        listOf(null, "image/*", "text/plain\r\nOther: value", "text").forEach {
            assertEquals("application/octet-stream", fileType(it))
        }
    }
}
