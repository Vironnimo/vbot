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

internal data class HandyElement(
    val role: String,
    val label: String,
    val value: String?,
    val checked: Boolean?,
    val tap: Boolean,
    val up: Int?,
    val down: Int?,
    val bounds: String,
    val viewId: String?,
) {
    val shown get() = label.isNotBlank() || checked != null || tap || value != null || up != null || down != null

    fun row(ref: String): JSONObject {
        val clipped = JSONArray()
        fun clip(key: String, value: String, max: Int): String {
            if (value.length <= max) return value
            clipped.put(key)
            return value.take(if (value[max - 1].isHighSurrogate()) max - 1 else max)
        }
        val actions = JSONArray()
        if (tap) actions.put("tap")
        if (value != null) actions.put("input")
        val directions = JSONArray()
        if (up != null) directions.put("up")
        if (down != null) directions.put("down")
        if (directions.length() > 0) actions.put("scroll")
        val text = label.ifBlank { viewId?.substringAfterLast('/').orEmpty() }
        val row = JSONObject().put("ref", ref).put("role", clip("role", role, 80)).put("actions", actions)
        if (directions.length() > 0) row.put("scroll_directions", directions)
        if (text.isNotBlank()) row.put("text", clip("text", text, 512))
        if (value != null) row.put("value", clip("value", value, 512))
        if (checked != null) row.put("checked", checked)
        if (clipped.length() > 0) row.put("truncated_fields", clipped)
        return row
    }
}

@Suppress("DEPRECATION")
private fun AccessibilityNodeInfo.element(pkg: String, window: Int): HandyElement? {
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
    return HandyElement(
        className?.toString()?.substringAfterLast('.')?.takeIf { it.isNotBlank() } ?: "View",
        field.label, field.value, if (isCheckable) isChecked else null,
        AccessibilityNodeInfo.ACTION_CLICK in ids,
        up, down, rect.flattenToString(), viewIdResourceName,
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
    private val rows = mutableListOf<Pair<AccessibilityNodeInfo, HandyElement>>()
    private val digest = MessageDigest.getInstance("SHA-256")
    private var remaining = 400
    private var elementsTruncated = false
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
            .put(element.bounds).put(element.tap).put(element.value)
            .put(element.up).put(element.down)
        digest.update(state.toString().toByteArray())
        if (element.shown) rows.add(node to element)
        for (index in 0 until children) {
            if (remaining-- <= 0 || depth >= 40 || rows.size >= 100) {
                elementsTruncated = true
                return
            }
            checkFrame()
            val child = node.getChild(index)
            checkFrame()
            if (child != null) visit(child, depth + 1)
        }
    }

    fun writeElements(result: JSONObject, refs: HandyRefs, details: Boolean) {
        var truncated = elementsTruncated
        val elements = JSONArray()
        rows.forEachIndexed { index, (_, element) ->
            val row = element.row(refs.ref(index))
            if (row.has("truncated_fields")) truncated = true
            // Servers that did not request details reject unknown fields.
            if (!details) {
                row.remove("scroll_directions")
                row.remove("truncated_fields")
            }
            elements.put(row)
        }
        result.put("elements", elements).put("truncated", truncated)
        if (details) result.put("elements_truncated", elementsTruncated)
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
