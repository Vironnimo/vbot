package dev.vbot.android.phone

import android.accessibilityservice.AccessibilityService
import android.content.Intent
import android.os.Build
import android.os.SystemClock
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import org.json.JSONArray
import org.json.JSONObject
import java.security.SecureRandom

private val random = SecureRandom()

internal fun changedScreen(): Nothing =
    refuse("Nothing was changed. Inspect the app again and use a current ref.")

/** Retain only the identity of one inspection, never Android nodes or text between calls. */
internal class HandyRefs(
    private val grantId: String,
    private val window: Int,
    private val fingerprint: ByteArray,
) {
    private val prefix = buildString {
        repeat(12) { append("abcdefghijklmnopqrstuvwxyz234567"[random.nextInt(32)]) }
    }

    fun ref(index: Int) = "$prefix-${index + 1}"

    fun index(id: String, grant: String, windowId: Int, current: ByteArray): Int {
        val slot = id.substringAfterLast('-').toIntOrNull() ?: changedScreen()
        if (slot !in 1..100 || ref(slot - 1) != id || grantId != grant || windowId != window ||
            !fingerprint.contentEquals(current)
        ) changedScreen()
        return slot - 1
    }
}

/** The service thread records transitions. Content events matter during a capture because
 * a child label can change after we read it but before we tap its clickable parent.
 * Between calls we compare complete inspections instead, so incidental updates are harmless.
 */
internal class HandyChanges {
    @Volatile var watching: Int? = null
    @Volatile var revision = 0L
        private set

    fun record(type: Int, window: Int) {
        if (type == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED || window == watching) revision++
    }
}

/** Android binds this service only in the private APK. Nothing is read in response to events.
 * PhoneLink serializes all commands on its one native worker, including across reconnects.
 * Binder calls to other apps stay off the UI thread so local Stop is always available.
 */
class HandyService : AccessibilityService() {
    private val changes = HandyChanges()
    private var refs: HandyRefs? = null
    private var inspectedRevision = -1L

    override fun onServiceConnected() {
        super.onServiceConnected()
        if (Build.VERSION.SDK_INT >= 33) setCacheEnabled(false)
        HandyAccess.connected(this)
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event != null) changes.record(event.eventType, event.windowId)
    }

    override fun onInterrupt() {
        HandyAccess.serviceStopped()
    }

    override fun onUnbind(intent: Intent?): Boolean {
        HandyAccess.disconnected(this)
        return super.onUnbind(intent)
    }

    override fun onDestroy() {
        HandyAccess.disconnected(this)
        super.onDestroy()
    }

    private fun activeRoot(pkg: String, checkFrame: () -> Unit): AccessibilityNodeInfo? {
        checkFrame()
        val root = rootInActiveWindow
        checkFrame()
        if (root == null || root.packageName?.toString() != pkg) return null
        if (changes.watching == null) changes.watching = root.windowId
        val window = root.window
        checkFrame()
        if (window == null || window.type != AccessibilityWindowInfo.TYPE_APPLICATION || !window.isActive ||
            !window.isFocused || window.id != root.windowId
        ) return null
        return root
    }

    internal fun execute(
        packageName: String,
        grantId: String,
        operation: String,
        params: JSONObject,
        activeShare: () -> Boolean,
        checkAccess: () -> Unit,
    ): JSONObject {
        checkAccess()
        val previous = refs
        refs = null
        if ((operation == "open" || params.has("package")) && params.opt("package") != packageName) {
            refuse("Nothing was changed. Inspect to see which app the user shared.")
        }
        val result = JSONObject().put("package", packageName)
        if (operation == "open") {
            val launch = packageManager.getLaunchIntentForPackage(packageName)
            if (launch?.component?.packageName != packageName) {
                refuse("Nothing was changed. Ask the user to open the shared app on the phone.")
            }
            checkAccess()
            startActivity(launch)
        } else try {
            val revision = changes.revision
            val deadline = SystemClock.elapsedRealtime() + 6000
            fun checkFrame() {
                if (!activeShare() || revision != changes.revision || SystemClock.elapsedRealtime() > deadline) {
                    changedScreen()
                }
            }
            val root = activeRoot(packageName, ::checkFrame)
            if (root == null) {
                if (operation != "inspect") changedScreen()
                checkAccess()
                return result.put("foreground", false).put("elements", JSONArray()).put("truncated", false)
            }
            fun checkWindow() {
                if (activeRoot(packageName, ::checkFrame)?.windowId != root.windowId) changedScreen()
                checkAccess()
                checkFrame()
            }

            val screen = HandyScreen(packageName, root, ::checkFrame)
            if (operation == "inspect") {
                val latest = HandyRefs(grantId, root.windowId, screen.fingerprint)
                result.put("foreground", true).put("elements", screen.elements(latest))
                    .put("truncated", screen.truncated)
                checkWindow()
                refs = latest
                inspectedRevision = revision
                return result
            }
            if (previous == null || inspectedRevision != revision) changedScreen()
            val index = previous.index(params.text("ref"), grantId, root.windowId, screen.fingerprint)
            screen.perform(index, operation, params, ::checkWindow)
        } finally {
            changes.watching = null
        }
        try {
            checkAccess()
        } catch (_: PhoneRefusal) {
            refuse("Access ended during the action. Check the app before trying again.")
        }
        return result.put("performed", true)
    }
}
