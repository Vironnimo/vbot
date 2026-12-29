package dev.vbot.android.phone

import android.text.InputType
import android.view.accessibility.AccessibilityEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class HandyServiceTest {
    @Test
    fun referencesRequireTheSameInspectionGrantWindowAndScreen() {
        val screen = byteArrayOf(1, 2)
        val refs = HandyRefs("grant", 42, screen)
        val ref = refs.ref(99)
        assertEquals(99, refs.index(ref, "grant", 42, screen.copyOf()))
        assertThrows(PhoneRefusal::class.java) { refs.index(ref, "new", 42, screen) }
        assertThrows(PhoneRefusal::class.java) { refs.index(ref, "grant", 43, screen) }
        assertThrows(PhoneRefusal::class.java) { refs.index(ref, "grant", 42, byteArrayOf(1, 3)) }
        val newer = HandyRefs("grant", 42, screen)
        assertThrows(PhoneRefusal::class.java) { newer.index(ref, "grant", 42, screen) }
    }

    @Test
    fun onlyContentChangesDuringTheSelectedWindowsTraversalInvalidateTheRead() {
        val changes = HandyChanges()
        changes.record(AccessibilityEvent.TYPE_VIEW_SCROLLED, 42)
        changes.watching = 42
        changes.record(AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED, 43)
        assertEquals(0L, changes.revision)
        changes.record(AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED, 42)
        assertEquals(1L, changes.revision)
        changes.watching = null
        changes.record(AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED, 42)
        assertEquals(1L, changes.revision)
        changes.record(AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED, 43)
        assertEquals(2L, changes.revision)
    }

    @Test
    fun fieldValuesRemainDistinctFromTheVisiblePlaceholder() {
        val empty = HandyText(null, "Find", "Find", showingHint = true, input = true)
        assertEquals("Find", empty.label)
        assertEquals("", empty.value)
        val filled = HandyText("Query", " Find ", null, showingHint = false, input = true)
        assertEquals("Query", filled.label)
        assertEquals(" Find ", filled.value)
    }

    @Test
    fun passwordInputsAreExcludedEvenWhenTheAppAllowsShowingTheirContents() {
        val textType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
        for (variation in listOf(
            InputType.TYPE_TEXT_VARIATION_PASSWORD, InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD,
            InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD,
        )) assertTrue(passwordInput(textType or variation))
        assertTrue(passwordInput(InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD))
        assertFalse(passwordInput(textType or InputType.TYPE_TEXT_VARIATION_WEB_EDIT_TEXT))
    }
}
