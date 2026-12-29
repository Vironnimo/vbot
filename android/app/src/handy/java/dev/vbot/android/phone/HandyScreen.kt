package dev.vbot.android.phone

import android.graphics.Rect
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityNodeInfo.AccessibilityAction
import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest

internal fun passwordInput(type: Int): Boolean {
    val variation = type and InputType.TYPE_MASK_VARIATION
    return when (type and InputType.TYPE_MASK_CLASS) {
        InputType.TYPE_CLASS_NUMBER -> variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD
        InputType.TYPE_CLASS_TEXT -> variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
            variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
            variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD
        else -> false
    }
}

/** Android can expose a placeholder through both text and hint even for an empty field. */
internal class HandyText(
    description: String?, text: String?, hint: String?, showingHint: Boolean, input: Boolean,
) {
    val value = if (!input) null else if (showingHint) "" else text.orEmpty()
    val label = listOfNotNull(description, text?.takeIf { !input || showingHint }, hint)
        .filter { it.isNotBlank() && it != value }.distinct().joinToString(" · ")
}

private data class Element(
    val role: String,
    val label: String,
    val value: String?,
    val checked: Boolean?,
    val tap: Boolean,
    val up: Int?,
    val down: Int?,
    val bounds: Rect,
    val viewId: String?,
) {
    val shown get() = label.isNotBlank() || checked != null || tap || value != null || up != null || down != null

    fun row(ref: String, clip: (String, Int) -> String): JSONObject {
        val actions = JSONArray()
        if (tap) actions.put("tap")
        if (value != null) actions.put("input")
        if (up != null || down != null) actions.put("scroll")
        val text = label.ifBlank { viewId?.substringAfterLast('/').orEmpty() }
        return JSONObject().put("ref", ref).put("role", clip(role, 80)).put("actions", actions)
            .also {
                if (text.isNotBlank()) it.put("text", clip(text, 512))
                if (value != null) it.put("value", clip(value, 512))
                if (checked != null) it.put("checked", checked)
            }
    }
}

@Suppress("DEPRECATION")
private fun AccessibilityNodeInfo.element(pkg: String, window: Int): Element? {
    if (windowId != window || packageName?.toString() != pkg || !isVisibleToUser ||
        isPassword || passwordInput(inputType) || Build.VERSION.SDK_INT >= 34 && isAccessibilityDataSensitive
    ) return null
    val rect = Rect().also { getBoundsInScreen(it) }
    if (rect.isEmpty) return null
    val ids = if (isEnabled) actionList.map { it.id } else emptyList()
    val field = HandyText(
        contentDescription?.toString(), text?.toString(), hintText?.toString(), isShowingHintText,
        isEditable && AccessibilityNodeInfo.ACTION_SET_TEXT in ids,
    )
    val up = AccessibilityAction.ACTION_SCROLL_UP.id.takeIf { it in ids }
        ?: AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD.takeIf { it in ids }
    val down = AccessibilityAction.ACTION_SCROLL_DOWN.id.takeIf { it in ids }
        ?: AccessibilityNodeInfo.ACTION_SCROLL_FORWARD.takeIf { it in ids }
    return Element(
        className?.toString()?.substringAfterLast('.')?.takeIf { it.isNotBlank() } ?: "View",
        field.label, field.value, if (isCheckable) isChecked else null,
        AccessibilityNodeInfo.ACTION_CLICK in ids,
        up, down, rect, viewIdResourceName,
    )
}

/** One on-demand view of the selected window. The digest includes the original (unclipped)
 * text and geometry so recycled rows are checked against the entire visible context.
 */
internal class HandyScreen(
    private val pkg: String,
    root: AccessibilityNodeInfo,
    private val checkFrame: () -> Unit,
) {
    private val window = root.windowId
    private val rows = mutableListOf<Pair<AccessibilityNodeInfo, Element>>()
    private val digest = MessageDigest.getInstance("SHA-256")
    private var remaining = 400
    var truncated = false
        private set
    val fingerprint: ByteArray

    init {
        visit(root, 0)
        fingerprint = digest.digest()
    }

    private fun visit(node: AccessibilityNodeInfo, depth: Int) {
        checkFrame()
        if (Build.VERSION.SDK_INT < 33) {
            if (!node.refresh()) changedScreen()
            checkFrame()
        }
        val element = node.element(pkg, window) ?: return
        val children = node.childCount
        val state = JSONArray().put(depth).put(node.hashCode()).put(children)
            .put(element.viewId).put(element.role).put(element.label).put(element.checked)
            .put(element.bounds.flattenToString()).put(element.tap).put(element.value)
            .put(element.up).put(element.down)
        digest.update(state.toString().toByteArray())
        if (element.shown) rows.add(node to element)
        for (index in 0 until children) {
            if (remaining-- <= 0 || depth >= 40 || rows.size >= 100) {
                truncated = true
                return
            }
            checkFrame()
            val child = node.getChild(index)
            checkFrame()
            if (child != null) visit(child, depth + 1)
        }
    }

    fun elements(refs: HandyRefs): JSONArray {
        fun clip(value: String, max: Int): String {
            if (value.length <= max) return value
            truncated = true
            return value.take(if (value[max - 1].isHighSurrogate()) max - 1 else max)
        }
        val result = JSONArray()
        rows.forEachIndexed { index, (_, element) -> result.put(element.row(refs.ref(index), ::clip)) }
        return result
    }

    fun perform(index: Int, operation: String, params: JSONObject, checkWindow: () -> Unit) {
        val (node, element) = rows.getOrNull(index) ?: changedScreen()
        var arguments: Bundle? = null
        val action = when (operation) {
            "tap" -> AccessibilityNodeInfo.ACTION_CLICK.takeIf { element.tap }
            "input" -> {
                val text = params.text("text")
                if (text.codePointCount(0, text.length) > 2000) {
                    refuse("Nothing was changed. Use at most 2000 characters for input.")
                }
                arguments = Bundle().apply {
                    putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text)
                }
                AccessibilityNodeInfo.ACTION_SET_TEXT.takeIf { element.value != null }
            }
            "scroll" -> when (params.text("direction")) {
                "up" -> element.up
                "down" -> element.down
                else -> null
            }
            else -> null
        } ?: refuse("Nothing was changed. Inspect for a control that supports the requested action or direction.")
        checkFrame()
        if (!node.refresh() || node.element(pkg, window) != element) changedScreen()
        checkFrame()
        checkWindow()
        if (!node.performAction(action, arguments)) {
            refuse("Android did not confirm the action. Inspect the app before trying again.")
        }
    }
}
