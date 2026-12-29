package dev.vbot.android

import android.app.Activity
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import kotlin.math.roundToInt

internal val paper = Color.rgb(21, 19, 15)
internal val ink = Color.rgb(247, 241, 232)
internal val copper = Color.rgb(243, 187, 104)
internal val muted = Color.rgb(192, 183, 169)
internal val surface = Color.rgb(40, 36, 31)
internal val warning = Color.rgb(255, 158, 136)
private val hairline = Color.rgb(72, 65, 56)
private const val FILL = ViewGroup.LayoutParams.MATCH_PARENT
private const val WRAP = ViewGroup.LayoutParams.WRAP_CONTENT

/** Native pages use the same warm surfaces as the WebUI. No app chrome over a Session. */
internal class Panel(private val owner: Activity, centered: Boolean = false) {
    private val context get() = owner
    fun dp(value: Int) = (value * owner.resources.displayMetrics.density).roundToInt()
    private val column = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(24), dp(28), dp(24), dp(32))
    }
    val view = ScrollView(context).apply {
        isFillViewport = true
        setBackgroundColor(paper)
        isClickable = true
        val container = FrameLayout(context)
        val gravity = Gravity.CENTER_HORIZONTAL or if (centered) Gravity.CENTER_VERTICAL else Gravity.TOP
        container.addView(column, FrameLayout.LayoutParams(FILL, WRAP, gravity))
        addView(container, FrameLayout.LayoutParams(FILL, WRAP))
        addOnLayoutChangeListener { _, l, _, r, _, _, _, _, _ ->
            val w = minOf(r - l, dp(510))
            if (column.layoutParams.width != w && w > 0) column.layoutParams = column.layoutParams.apply { width = w }
        }
    }

    private fun shape(color: Int, line: Boolean = false) = GradientDrawable().apply {
        setColor(color)
        cornerRadius = dp(14).toFloat()
        if (line) setStroke(dp(1), hairline)
    }

    fun add(item: View, top: Int = 0, height: Int = WRAP, width: Int = FILL) {
        column.addView(item, LinearLayout.LayoutParams(width, height).apply { topMargin = dp(top) })
    }

    fun brand() {
        val row = LinearLayout(context).apply { gravity = Gravity.CENTER_VERTICAL }
        row.addView(ImageView(context).apply { setImageResource(R.drawable.vbot_mark) }, dp(39), dp(39))
        row.addView(label("vBot", 26, ink, true).apply { setPadding(dp(9), 0, 0, 0) })
        add(row, 2)
    }

    private fun label(value: String, size: Int, color: Int, bold: Boolean = false) =
        TextView(context).apply {
            text = value
            textSize = size.toFloat()
            setTextColor(color)
            if (bold) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            includeFontPadding = false
            setLineSpacing(dp(3).toFloat(), 1f)
        }

    fun title(value: String, top: Int = 18) = label(value, 28, ink, true).also { add(it, top) }
    fun paragraph(value: String, top: Int = 8, color: Int = muted): TextView =
        label(value, 15, color).also { add(it, top) }
    fun section(value: String) = add(label(value, 17, ink, true), 26)
    fun code(value: String) = add(label(value, 29, copper, true).apply {
        background = shape(surface, true)
        typeface = Typeface.MONOSPACE
        letterSpacing = 0.07f
        gravity = Gravity.CENTER
    }, 22, dp(88))

    fun input(value: String, placeholder: String, description: String, address: Boolean = false): EditText =
        EditText(context).apply {
            contentDescription = description
            setSingleLine()
            inputType = InputType.TYPE_CLASS_TEXT or if (address) InputType.TYPE_TEXT_VARIATION_URI
                else InputType.TYPE_TEXT_FLAG_CAP_WORDS
            importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
            setText(value)
            setSelection(value.length)
            textSize = 16f
            hint = placeholder
            setHintTextColor(muted)
            setTextColor(ink)
            background = shape(surface, true)
            setPadding(dp(15), dp(13), dp(15), dp(13))
            add(this, 10)
        }

    fun button(value: String, primary: Boolean = false, first: Boolean = false,
               danger: Boolean = false, action: () -> Unit): Button =
        Button(context).apply {
            text = value
            isAllCaps = false
            textSize = 16f
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            letterSpacing = 0f
            minHeight = dp(52)
            setPadding(dp(14), dp(12), dp(14), dp(12))
            stateListAnimator = null
            setTextColor(if (danger) warning else if (primary) paper else ink)
            background = RippleDrawable(
                android.content.res.ColorStateList.valueOf(0x33FFFFFF),
                shape(if (primary) copper else surface), null
            )
            setOnClickListener { action() }
            add(this, if (first) 22 else 9)
        }

    fun toggle(value: String, detail: String, checked: Boolean, change: (Boolean) -> Unit) {
        val row = LinearLayout(context).apply {
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(15), dp(15), dp(14), dp(15))
            background = shape(surface)
        }
        val copy = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            addView(label(value, 16, ink, true))
            addView(label(detail, 14, muted).apply { setPadding(0, dp(4), dp(10), 0) })
        }
        row.addView(copy, LinearLayout.LayoutParams(0, WRAP, 1f))
        val control = Switch(context).apply {
            isChecked = checked
            contentDescription = value
            setOnClickListener { change(isChecked) }
        }
        row.addView(control)
        row.setOnClickListener { control.performClick() }
        add(row, 8)
    }
}
