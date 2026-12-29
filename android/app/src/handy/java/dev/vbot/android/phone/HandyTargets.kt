package dev.vbot.android.phone

import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.view.inputmethod.InputMethod

/** Most preinstalled apps are ineligible. In particular a vendor settings app
 * or package installer must not become selectable because it has a launcher icon. */
private val systemUtilities = setOf(
    "com.android.deskclock", "com.google.android.deskclock",
    "com.android.calculator2", "com.google.android.calculator",
    "com.android.calendar", "com.google.android.calendar",
    "com.android.contacts", "com.google.android.contacts",
)

internal fun eligibleTarget(pkg: String, flags: Int, excluded: Set<String>): Boolean {
    if (pkg == "dev.vbot.android" || pkg.startsWith("dev.vbot.android.") || pkg in excluded) return false
    val preinstalled = flags and (ApplicationInfo.FLAG_SYSTEM or ApplicationInfo.FLAG_UPDATED_SYSTEM_APP) != 0
    return !preinstalled || pkg in systemUtilities
}

internal class HandyTarget(
    val pkg: String, val label: String, private val uid: Int, private val updated: Long,
) {
    /** Never transfer control to a replacement installed under the same name. */
    fun sameInstall(pm: PackageManager): Boolean = try {
        val info = pm.getPackageInfo(pkg, 0)
        info.applicationInfo?.uid == uid && info.lastUpdateTime == updated
    } catch (_: PackageManager.NameNotFoundException) {
        false
    }
}

internal fun handyTargets(pm: PackageManager): List<HandyTarget> {
    val home = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
    val flags = PackageManager.MATCH_DISABLED_COMPONENTS
    val excluded = pm.queryIntentActivities(home, flags).map { it.activityInfo.packageName }.toMutableSet()
    pm.queryIntentServices(Intent(InputMethod.SERVICE_INTERFACE), flags).mapTo(excluded) { it.serviceInfo.packageName }
    val launcher = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
    return pm.queryIntentActivities(launcher, 0).distinctBy { it.activityInfo.packageName }.mapNotNull {
        val pkg = it.activityInfo.packageName
        val info = try {
            pm.getPackageInfo(pkg, 0)
        } catch (_: PackageManager.NameNotFoundException) {
            return@mapNotNull null
        }
        val app = info.applicationInfo ?: return@mapNotNull null
        if (!it.activityInfo.exported || !eligibleTarget(pkg, app.flags, excluded)) return@mapNotNull null
        val name = app.loadLabel(pm).toString().take(60).filter { ch ->
            !ch.isISOControl() && ch.category != CharCategory.FORMAT &&
                ch.category != CharCategory.LINE_SEPARATOR && ch.category != CharCategory.PARAGRAPH_SEPARATOR
        }.trim()
        HandyTarget(pkg, name.ifBlank { pkg }, app.uid, info.lastUpdateTime)
    }.sortedBy { it.label.lowercase() }
}
