package dev.vbot.android.vpn

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.SystemClock

/**
 * Local to the selected server. The caller first tries HTTPS directly and invokes
 * connectPreferred only for an unreachable host, never a TLS or login refusal.
 * Only the VPN apps own tunnel settings, keys and disconnect actions.
 */
class VpnController(context: Context, private val prefs: SharedPreferences) {
    private val app = context.applicationContext

    val hasPreferred: Boolean get() = settings().preferred != null
    val automaticInBackground: Boolean get() = settings().allowBackground

    internal fun settings(): VpnProfiles = VpnProfiles(
        prefs.getStringSet(PROFILES, null).orEmpty(),
        prefs.getString(PREFERRED, null),
        prefs.getString(BACKGROUND, null)
    )

    internal fun add(profile: VpnProfile) {
        prefs.edit().putStringSet(PROFILES, prefs.getStringSet(PROFILES, null).orEmpty() + profile.id).apply()
    }

    internal fun forget(profile: VpnProfile) {
        val edit = prefs.edit().putStringSet(PROFILES, prefs.getStringSet(PROFILES, null).orEmpty() - profile.id)
        if (prefs.getString(PREFERRED, null) == profile.id) edit.remove(PREFERRED).remove(BACKGROUND)
        edit.apply()
    }

    internal fun prefer(profile: VpnProfile?) {
        if (profile != settings().preferred) {
            prefs.edit().putString(PREFERRED, profile?.id).remove(BACKGROUND).apply()
        }
    }

    internal fun allowBackground(profile: VpnProfile?) {
        prefs.edit().putString(BACKGROUND, profile?.id).apply()
    }

    /** Pass the visible Activity for foreground starts. Background attempts never open an Activity. */
    fun connectPreferred(activity: Activity? = null): VpnAttempt =
        settings().connectPreferred(inBackground = activity == null) { request(activity, it) }

    fun showSettings(activity: Activity, onConnectRequested: () -> Unit) {
        VpnSettingsDialog(activity, this, onConnectRequested).show()
    }

    internal fun canControlWireGuard(): Boolean =
        app.checkSelfPermission(CONTROL_TUNNELS) == PackageManager.PERMISSION_GRANTED

    internal fun askForControl(activity: Activity) {
        if (!canControlWireGuard()) activity.requestPermissions(arrayOf(CONTROL_TUNNELS), 8601)
    }

    // One point-in-time check before dispatch, including non-default VPN networks.
    // activeNetwork alone misses split tunnels that exclude this app.
    @Suppress("DEPRECATION")
    private fun activeVpn(): Boolean? {
        val connectivity = app.getSystemService(ConnectivityManager::class.java) ?: return null
        val networks = connectivity.allNetworks.toSet() + listOfNotNull(connectivity.activeNetwork)
        if (networks.isEmpty()) return null
        for (network in networks) {
            val caps = connectivity.getNetworkCapabilities(network) ?: return null
            if (caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) return true
        }
        return false
    }

    internal fun request(activity: Activity?, profile: VpnProfile): VpnAttempt = synchronized(startLock) {
        if (activity != null && (activity.isFinishing || activity.isDestroyed)) {
            return VpnAttempt.NEEDS_USER_ACTION
        }
        val intent = if (profile.tunnel == null) {
            Intent("$TAILSCALE.CONNECT_VPN").setPackage(TAILSCALE)
        } else {
            if (!canControlWireGuard()) return VpnAttempt.NEEDS_USER_ACTION
            Intent("$WIREGUARD.action.SET_TUNNEL_UP")
                .setPackage(WIREGUARD)
                .putExtra("tunnel", profile.tunnel)
        }

        try {
            when (activeVpn()) {
                true -> return VpnAttempt.ALREADY_ACTIVE
                null -> return VpnAttempt.NEEDS_USER_ACTION
                false -> Unit
            }
            // A service and the foreground may observe the same failed connection.
            // Avoid racing a second tunnel start while Android is still switching networks.
            if (SystemClock.elapsedRealtime() < pendingUntil) return VpnAttempt.NEEDS_USER_ACTION
            val foreground = if (activity != null && profile.tunnel == null) {
                intent.resolveActivity(app.packageManager)
            } else null
            if (activity != null && foreground != null) {
                activity.startActivity(intent.setComponent(foreground))
            } else {
                val receiver = app.packageManager.queryBroadcastReceivers(intent, 0)
                    .singleOrNull { it.activityInfo.exported && it.activityInfo.packageName == intent.`package` }
                    ?.activityInfo ?: return VpnAttempt.NEEDS_USER_ACTION
                intent.component = ComponentName(receiver.packageName, receiver.name)
                app.sendBroadcast(intent)
            }
            pendingUntil = SystemClock.elapsedRealtime() + 8_000
            VpnAttempt.REQUESTED
        } catch (_: ActivityNotFoundException) {
            VpnAttempt.NEEDS_USER_ACTION
        } catch (_: SecurityException) {
            VpnAttempt.NEEDS_USER_ACTION
        }
    }

    companion object {
        internal const val WIREGUARD = "com.wireguard.android"
        internal const val TAILSCALE = "com.tailscale.ipn"
        private const val CONTROL_TUNNELS = "$WIREGUARD.permission.CONTROL_TUNNELS"
        private const val PROFILES = "vpn.profiles"
        private const val PREFERRED = "vpn.preferred"
        private const val BACKGROUND = "vpn.background"

        private val startLock = Any()
        private var pendingUntil = 0L
    }
}
