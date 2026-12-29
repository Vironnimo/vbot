package dev.vbot.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.app.NotificationManager
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.view.View
import android.widget.TextView
import dev.vbot.android.Servers.Companion.FILE_FLAGS
import dev.vbot.android.phone.HandyAccess
import dev.vbot.android.phone.PhoneActions
import dev.vbot.android.vpn.VpnController

/** Only native settings can change phone grants. The WebView can ask us to open this page. */
internal class PhoneSettings(private val owner: MainActivity, private val app: VBotApplication) {
    private var status: TextView? = null
    private var pending: Pair<Server, (Boolean) -> Unit>? = null
    private var selectingFolder: Server? = null
    private var scroll = 0
    private var folderDialog: AlertDialog? = null

    fun hide() {
        HandyAccess.hide(owner)
        folderDialog?.dismiss()
        folderDialog = null
    }

    fun refreshStatus() { status?.text = app.status }

    fun render(s: Server): View = Panel(owner).apply {
        val prefs = s.prefs
        title("Android settings", 0)
        paragraph(s.origin)
        status = paragraph(app.status, color = copper)
        if (app.refusal == "computer_name_taken") {
            val phone = input(s.name, "Unique phone name", "Phone name")
            button("Retry with this name", primary = true) {
                val value = phone.text.toString().trim()
                if (value.isBlank() || value.length > 80) {
                    owner.feedback("Choose a phone name between 1 and 80 characters.")
                    return@button
                }
                app.servers.remember(s, value) { ok ->
                    if (app.server !== s) return@remember
                    if (!ok) {
                        app.activity?.feedback("Could not save this name.")
                        return@remember
                    }
                    s.name = value
                    app.retryConnection()
                    app.activity?.updateSettings()
                }
            }
        } else if (app.refusal != null) {
            button("Retry phone connection", first = true) {
                app.retryConnection()
                owner.updateSettings()
            }
        }
        button("Return to vBot", primary = true, first = true) { owner.leaveSettings() }
        val active = PhoneActions(owner, s::grants).available()
        lateinit var access: View
        button("Agent access · ${active.size} enabled") {
            view.smoothScrollTo(0, access.top - dp(10))
        }
        button("VPN connections") {
            VpnController(owner, prefs).showSettings(owner) { owner.retryAfterVpn(s) }
        }
        button("Manage servers") { owner.showServers() }
        section("Connection")
        toggle("Background connection", "Stay available for Agents with a visible, stoppable notification.",
            s.inBackground) { value ->
            withNotifications(s, value) { enabled ->
                prefs.edit().putBoolean("background", enabled).apply()
                app.refresh()
            }
        }
        toggle("Session notifications", "Get alerts for replies, approvals, failures and cancellations while connected in the background.",
            s.alerts) { value ->
            withNotifications(s, value) { enabled ->
                prefs.edit().putBoolean("alerts", enabled).apply()
                if (enabled && !s.inBackground) owner.feedback("Enable Background connection to keep receiving alerts.")
            }
        }
        toggle("Lock vBot", "Unlock the app with your screen lock or biometrics. Background access stays as configured.",
            app.servers.lock) { value ->
            if (!owner.getSystemService(KeyguardManager::class.java)!!.isDeviceSecure) {
                owner.feedback("Set up a device screen lock first.")
                redraw(s)
            } else {
                owner.confirmLock(value) { redraw(s) }
            }
        }
        access = title("Agent access", 28)
        paragraph("Choose Agents in Settings → System → Computers. All allowed Agents can use what you share here. Results go to this server and can reach the Agent’s Model provider.", 8)
        val supported = app.supportedCapabilities
        if (supported == null || PhoneActions.USE in supported) HandyAccess.render(this, owner, s)
        if (supported != null && !supported.containsAll(PhoneActions.savedCapabilities)) {
            paragraph("Update this vBot server to use all phone features. Saved choices apply when supported.", color = copper)
        }
        section("Device")
        toggle("Battery", "Read the battery level, charging state and power source.",
            PhoneActions.STATUS in active) { enable(s, PhoneActions.STATUS, it) }
        toggle("Approximate location", "Share a recent position on request while vBot is open. No background tracking.",
            PhoneActions.LOCATION in active) {
            grant(s, PhoneActions.LOCATION, it, Manifest.permission.ACCESS_COARSE_LOCATION)
        }
        section("Open on this phone")
        paragraph("When vBot is in the background, tap the notification and confirm the request within 5 minutes.", 6)
        toggle("Alarms and timers", "Send requests to your clock app. It can start a timer or set an alarm immediately.",
            PhoneActions.CLOCK in active) { enable(s, PhoneActions.CLOCK, it) }
        toggle("Maps", "Open a place or address in your maps app.",
            PhoneActions.MAP in active) { enable(s, PhoneActions.MAP, it) }
        section("Files and personal data")
        val tree = prefs.getString(PhoneActions.FILES, null)
        toggle("Files", if (tree == null) "Read, create and edit text files in a folder you choose. No deletion."
            else "Shared folder · ${Uri.parse(tree).lastPathSegment}", PhoneActions.FILES in active) { value ->
            if (value) {
                folderDialog = AlertDialog.Builder(owner).setTitle("Share a folder?")
                    .setMessage("Agents with phone access can read and change text files in this folder and its subfolders. Choose an empty folder for testing.")
                    .setPositiveButton("Choose folder") { _, _ ->
                        if (!owner.visible || app.server !== s) return@setPositiveButton
                        selectingFolder = s
                        val picker = Intent(Intent.ACTION_OPEN_DOCUMENT_TREE)
                            .addFlags(FILE_FLAGS or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION or Intent.FLAG_GRANT_PREFIX_URI_PERMISSION)
                        try {
                            owner.startActivityForResult(picker, FOLDER)
                        } catch (_: android.content.ActivityNotFoundException) {
                            selectingFolder = null
                            owner.feedback("No folder picker available.")
                            redraw(s)
                        }
                    }.setNegativeButton("Cancel") { _, _ -> redraw(s) }
                    .setOnCancelListener { redraw(s) }.show()
            } else {
                app.servers.unshareFolder(s)
                redraw(s)
            }
        }
        toggle("Calendar", "Read events on visible calendars. No changes.", PhoneActions.CALENDAR in active) {
            grant(s, PhoneActions.CALENDAR, it, Manifest.permission.READ_CALENDAR)
        }
        toggle("Contacts", "Look up phone numbers and email addresses by name. No changes.", PhoneActions.CONTACTS in active) {
            grant(s, PhoneActions.CONTACTS, it, Manifest.permission.READ_CONTACTS)
        }
        button("Android permissions", first = true) {
            owner.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:${owner.packageName}")))
        }
        button("Forget this server", danger = true) { owner.forget(s) }
        view.post { view.scrollTo(0, scroll) }
        view.setOnScrollChangeListener { _, _, y, _, _ -> scroll = y }
    }.view

    private fun withNotifications(server: Server, value: Boolean, done: (Boolean) -> Unit) {
        fun finish(allowed: Boolean) {
            val enabled = value && allowed && owner.getSystemService(NotificationManager::class.java)!!.areNotificationsEnabled()
            if (value && !enabled) owner.feedback("Allow notifications in Android settings first.")
            done(enabled)
            redraw(server)
        }
        if (value && Build.VERSION.SDK_INT >= 33) request(server, Manifest.permission.POST_NOTIFICATIONS, ::finish)
        else finish(true)
    }

    private fun grant(server: Server, capability: String, enable: Boolean, permission: String) {
        fun update(granted: Boolean) {
            if (enable && !granted) owner.feedback("Permission denied. Check Android permissions to allow access.")
            this@PhoneSettings.enable(server, capability, enable && granted)
        }
        if (!enable) update(false) else request(server, permission, ::update)
    }

    private fun enable(server: Server, capability: String, value: Boolean) {
        if (server !== app.server) return
        server.prefs.edit().putString(capability, if (value) "enabled" else null).apply()
        redraw(server)
    }

    private fun request(s: Server, permission: String, done: (Boolean) -> Unit) {
        if (owner.checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED) return done(true)
        pending = s to done
        owner.requestPermissions(arrayOf(permission), ASK)
    }

    fun permissionResult(code: Int, result: IntArray): Boolean {
        if (code != ASK) return false
        val operation = pending
        pending = null
        if (operation != null && operation.first === app.server) {
            operation.second(result.singleOrNull() == PackageManager.PERMISSION_GRANTED)
        }
        return true
    }

    fun folderResult(code: Int, result: Int, intent: Intent?): Boolean {
        if (code != FOLDER) return false
        val s = selectingFolder
        selectingFolder = null
        if (s == null || app.server !== s) return true
        val folder = intent?.data
        if (result == Activity.RESULT_OK && folder != null && folder.scheme == "content") {
            app.servers.shareFolder(s, folder) { ok ->
                if (!ok) app.activity?.feedback("Choose a folder with read and write access.")
                redraw(s)
            }
        } else redraw(s)
        return true
    }

    private fun redraw(server: Server) {
        if (server !== app.server) return
        app.refresh()
        app.activity?.updateSettings()
    }

    companion object {
        private const val FOLDER = 8510
        private const val ASK = 8511
    }
}
