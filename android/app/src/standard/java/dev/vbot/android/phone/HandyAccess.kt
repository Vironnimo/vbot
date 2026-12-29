package dev.vbot.android.phone

import dev.vbot.android.MainActivity
import dev.vbot.android.Panel
import dev.vbot.android.Server
import org.json.JSONObject

/** Standard builds have no accessibility service, no launcher discovery and no grant. */
@Suppress("UNUSED_PARAMETER")
internal object HandyAccess {
    fun render(panel: Panel, owner: MainActivity, server: Server) = Unit
    fun hide(owner: MainActivity) = Unit
    fun grant(server: Server): String? = null
    fun stop() = Unit
    fun refresh() = Unit
    fun serviceStopped() = Unit
    fun execute(
        grant: String, operation: String, params: JSONObject, stillShared: () -> Boolean, checkAccess: () -> Unit,
    ): JSONObject = refuse("Unsupported phone operation.")
}
