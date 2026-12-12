package dev.vbot.android.vpn

/** Connection requests are asynchronous. Only a fresh server probe proves reachability. */
enum class VpnAttempt {
    REQUESTED, ALREADY_ACTIVE, NOT_CONFIGURED, BACKGROUND_DISABLED, NEEDS_USER_ACTION
}

/** One Android client account for Tailscale, one entry per exact WireGuard tunnel name. */
internal data class VpnProfile(val tunnel: String?) {
    init {
        require(tunnel == null || validTunnelName(tunnel))
    }

    val id: String get() = if (tunnel == null) "tailscale" else "wireguard:$tunnel"
    val label: String get() = if (tunnel == null) "Tailscale" else "WireGuard · $tunnel"

    companion object {
        // The WireGuard app accepts only these names. An empty name must never imply Tailscale.
        private val namePattern = Regex("[a-zA-Z0-9_=+.-]{1,15}")

        fun validTunnelName(name: String): Boolean = name.matches(namePattern)

        fun parse(id: String): VpnProfile? = when {
            id == "tailscale" -> VpnProfile(null)
            id.startsWith("wireguard:") -> id.substringAfter(':').takeIf(::validTunnelName)?.let(::VpnProfile)
            else -> null
        }
    }
}

/** Background consent applies to one preferred profile only. Alternatives always need a tap. */
internal class VpnProfiles(saved: Set<String>, preference: String?, background: String?) {
    val profiles = saved.mapNotNull(VpnProfile::parse).sortedBy { it.label }
    val preferred = profiles.firstOrNull { it.id == preference }
    val allowBackground = preferred != null && preferred.id == background

    fun connectPreferred(
        inBackground: Boolean,
        request: (VpnProfile) -> VpnAttempt
    ): VpnAttempt {
        val profile = preferred ?: return VpnAttempt.NOT_CONFIGURED
        if (inBackground && !allowBackground) return VpnAttempt.BACKGROUND_DISABLED
        return request(profile)
    }
}
