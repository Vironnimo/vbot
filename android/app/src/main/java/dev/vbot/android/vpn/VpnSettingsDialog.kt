package dev.vbot.android.vpn

import android.app.Activity
import android.app.AlertDialog
import android.app.Application
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast

/** Only the operator can choose a local VPN. A QR code or a WebView can never supply a tunnel. */
internal class VpnSettingsDialog(
    private val activity: Activity,
    private val controller: VpnController,
    private val onConnectRequested: () -> Unit
) {
    private val content = column()
    private val dialog = AlertDialog.Builder(activity)
        .setTitle("VPN connections")
        .setView(ScrollView(activity).apply { addView(content, MATCH_PARENT, WRAP_CONTENT) })
        .setPositiveButton("Done", null)
        .create()

    fun show() {
        render()
        dialog.showPrivate()
    }

    private fun render() {
        val settings = controller.settings()
        content.removeAllViews()
        content.addView(note(
            "vBot tries the server directly first. Choose one VPN to start if the server is unreachable. " +
                "You can connect the others manually."
        ))
        if (settings.profiles.isNotEmpty()) {
            content.addView(option("Manual only", settings.preferred == null) { choose(null) })
        }
        for (profile in settings.profiles) {
            val card = column().apply {
                setPadding(dp(6), 0, dp(6), 0)
                background = surface(0xff25231f.toInt(), 12)
            }
            card.addView(option(profile.label, profile == settings.preferred) { choose(profile) })
            val row = LinearLayout(activity).apply { gravity = Gravity.END }
            row.addView(button("Forget") {
                controller.forget(profile)
                render()
            }.apply {
                contentDescription = "Forget ${profile.label} in vBot"
                setTextColor(MUTED)
            })
            row.addView(button("Connect") { connect(profile) }.apply {
                contentDescription = "Connect ${profile.label}"
            })
            card.addView(row)
            content.addView(card, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply {
                bottomMargin = dp(8)
            })
        }
        if (settings.preferred != null) {
            content.addView(Switch(activity).apply {
                text = "Connect in background"
                textSize = 16f
                setTextColor(TEXT)
                isChecked = settings.allowBackground
                switchPadding = dp(10)
                minHeight = dp(48)
                setOnCheckedChangeListener { _, checked ->
                    controller.allowBackground(if (checked) settings.preferred else null)
                }
            })
            content.addView(note("Requires vBot background mode. Android may ask you to finish connecting."))
        }
        if (settings.profiles.any { it.tunnel != null }) {
            content.addView(note(
                "In WireGuard, connect the tunnel once and enable “Allow remote control apps” in Settings. " +
                    "Include vBot if you use per-app routing."
            ))
            content.addView(button("Open WireGuard") { openClient(VpnController.WIREGUARD) })
        }
        content.addView(button("Add WireGuard tunnel") {
            if (installed(VpnController.WIREGUARD)) addTunnel()
        })
        if (settings.profiles.none { it.tunnel == null }) {
            content.addView(button("Add Tailscale") {
                if (installed(VpnController.TAILSCALE)) {
                    controller.add(VpnProfile(null))
                    render()
                }
            })
        } else {
            content.addView(button("Open Tailscale") { openClient(VpnController.TAILSCALE) })
        }
        content.addView(note(
            "Any VPN can be used manually. vBot leaves active VPNs connected. " +
                "Forgetting a connection removes it only from vBot."
        ))
        content.addView(button("Android VPN settings") { open(Intent(Settings.ACTION_VPN_SETTINGS)) })
    }

    private fun choose(profile: VpnProfile?) {
        controller.prefer(profile)
        render()
    }

    private fun connect(profile: VpnProfile) {
        if (profile.tunnel != null && !controller.canControlWireGuard()) {
            toast("Allow WireGuard control, then tap Connect again.")
            controller.askForControl(activity)
            return
        }
        when (controller.request(activity, profile)) {
            VpnAttempt.REQUESTED -> {
                dialog.dismiss()
                onConnectRequested()
            }
            VpnAttempt.ALREADY_ACTIVE -> toast("A VPN is already active. Check Android VPN settings.")
            else -> toast("Check the network and your VPN app, then try again.")
        }
    }

    private fun addTunnel() {
        val editor = EditText(activity).apply {
            hint = "Tunnel name"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            setSingleLine()
            setTextColor(TEXT)
            setHintTextColor(MUTED)
        }
        val panel = column().apply {
            addView(note(
                "Enter the exact name from WireGuard. Enable “Allow remote control apps” there. " +
                    "Android grants control over all tunnels. vBot only requests starts for tunnels you choose."
            ))
            addView(editor)
        }
        val input = AlertDialog.Builder(activity)
            .setTitle("Add WireGuard tunnel")
            .setView(panel)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Add", null)
            .create()
        input.showPrivate()
        input.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
            val name = editor.text.toString().trim()
            if (!VpnProfile.validTunnelName(name)) {
                editor.error = "Use 1–15 letters (A–Z, a–z), digits or _ = + . -"
                return@setOnClickListener
            }
            val profile = VpnProfile(name)
            if (profile in controller.settings().profiles) {
                editor.error = "Tunnel already added"
                return@setOnClickListener
            }
            controller.add(profile)
            input.dismiss()
            render()
            controller.askForControl(activity)
        }
    }

    private fun installed(packageName: String): Boolean {
        if (activity.packageManager.getLaunchIntentForPackage(packageName) != null) return true
        val name = if (packageName == VpnController.WIREGUARD) "WireGuard" else "Tailscale"
        AlertDialog.Builder(activity)
            .setTitle("Set up $name")
            .setMessage("Install and configure $name on this phone first.")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Google Play") { _, _ ->
                open(Intent(Intent.ACTION_VIEW, Uri.parse("https://play.google.com/store/apps/details?id=$packageName")))
            }
            .create().showPrivate()
        return false
    }

    private fun openClient(packageName: String) {
        if (installed(packageName)) activity.packageManager.getLaunchIntentForPackage(packageName)?.let(::open)
    }

    private fun open(intent: Intent) {
        try {
            activity.startActivity(intent)
        } catch (_: ActivityNotFoundException) {
            toast("This screen is unavailable on this device.")
        } catch (_: SecurityException) {
            toast("Android blocked access to this screen.")
        }
    }

    private fun toast(text: String) = Toast.makeText(activity, text, Toast.LENGTH_LONG).show()

    private fun dp(value: Int) = (value * activity.resources.displayMetrics.density).toInt()

    private fun surface(color: Int, radius: Int) = GradientDrawable().apply {
        setColor(color)
        cornerRadius = dp(radius).toFloat()
    }

    private fun AlertDialog.showPrivate() {
        // A stopped Activity may return behind the app lock. Close nested dialogs too.
        val app = activity.application
        val listener = object : Application.ActivityLifecycleCallbacks {
            override fun onActivityStopped(owner: Activity) {
                if (owner === activity) dismiss()
            }

            override fun onActivityCreated(owner: Activity, state: Bundle?) = Unit
            override fun onActivityStarted(owner: Activity) = Unit
            override fun onActivityResumed(owner: Activity) = Unit
            override fun onActivityPaused(owner: Activity) = Unit
            override fun onActivitySaveInstanceState(owner: Activity, state: Bundle) = Unit
            override fun onActivityDestroyed(owner: Activity) = Unit
        }
        setOnDismissListener { app.unregisterActivityLifecycleCallbacks(listener) }
        window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        show()
        app.registerActivityLifecycleCallbacks(listener)
        window?.setBackgroundDrawable(surface(0xff15130f.toInt(), 20))
        getButton(AlertDialog.BUTTON_POSITIVE)?.setTextColor(ACCENT)
        getButton(AlertDialog.BUTTON_NEGATIVE)?.setTextColor(MUTED)
    }

    private fun column() = LinearLayout(activity).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(22), dp(6), dp(22), 0)
    }

    private fun note(label: String) = TextView(activity).apply {
        text = label
        textSize = 14f
        setTextColor(MUTED)
        setPadding(0, dp(6), 0, dp(6))
    }

    private fun option(label: String, selected: Boolean, click: () -> Unit) = RadioButton(activity).apply {
        text = label
        textSize = 16f
        minHeight = dp(48)
        isChecked = selected
        setTextColor(TEXT)
        buttonTintList = ColorStateList.valueOf(if (selected) ACCENT else MUTED)
        setOnClickListener { click() }
    }

    private fun button(label: String, click: () -> Unit) =
        Button(activity, null, android.R.attr.borderlessButtonStyle).apply {
            text = label
            isAllCaps = false
            gravity = Gravity.START or Gravity.CENTER_VERTICAL
            minHeight = dp(48)
            setTextColor(ACCENT)
            setOnClickListener { click() }
        }

    private companion object {
        val TEXT = 0xfff3eee6.toInt()
        val MUTED = 0xffd0c8b9.toInt()
        val ACCENT = 0xfff3bb68.toInt()
    }
}
