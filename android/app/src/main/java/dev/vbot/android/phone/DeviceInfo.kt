package dev.vbot.android.phone

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationManager
import android.os.BatteryManager
import android.os.Build
import android.os.CancellationSignal
import android.os.SystemClock
import androidx.core.location.LocationManagerCompat
import dev.vbot.android.VBotApplication
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.roundToInt

private const val NO_BATTERY = "Android could not report battery status. Check the phone’s battery settings."
private const val NO_ACCESS = "Allow approximate location and keep vBot open on the phone."
private const val NO_PROVIDER = "Turn on Location on the phone and keep vBot open."
private const val NO_FIX = "Android could not get a recent location. Keep vBot open with Location on and try again."

internal fun readStatus(context: Context): JSONObject {
    // One sticky broadcast keeps the level, power source and charging state consistent.
    val battery = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        ?: refuse(NO_BATTERY)
    val level = battery.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
    val scale = battery.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
    val status = battery.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
    val plugged = battery.getIntExtra(BatteryManager.EXTRA_PLUGGED, -1)
    if (scale <= 0 || level !in 0..scale || plugged < 0 ||
        !battery.getBooleanExtra(BatteryManager.EXTRA_PRESENT, true)
    ) {
        refuse(NO_BATTERY)
    }
    val charging = when (status) {
        BatteryManager.BATTERY_STATUS_CHARGING -> true
        BatteryManager.BATTERY_STATUS_DISCHARGING, BatteryManager.BATTERY_STATUS_NOT_CHARGING,
        BatteryManager.BATTERY_STATUS_FULL -> false
        else -> refuse(NO_BATTERY)
    }
    val source = when (plugged) {
        0 -> "unplugged"
        BatteryManager.BATTERY_PLUGGED_AC -> "ac"
        BatteryManager.BATTERY_PLUGGED_USB -> "usb"
        BatteryManager.BATTERY_PLUGGED_WIRELESS -> "wireless"
        BatteryManager.BATTERY_PLUGGED_DOCK -> "dock"
        else -> "other"
    }
    return JSONObject().put("battery_percent", (100.0 * level / scale).roundToInt())
        .put("charging", charging).put("power_source", source)
}

internal fun locationAvailable(context: Context): Boolean =
    (context.applicationContext as VBotApplication).activity != null &&
        context.checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED

/** Only called by the phone action worker. Keep Android's one-shot request tied to the live grant. */
internal fun readLocation(context: Context, checkAccess: () -> Unit): JSONObject {
    if (!locationAvailable(context)) refuse(NO_ACCESS)
    val manager = context.getSystemService(LocationManager::class.java) ?: refuse(NO_PROVIDER)
    val cancel = CancellationSignal()
    val done = CountDownLatch(1)
    var fix: Location? = null
    try {
        val enabled = manager.getProviders(true)
        val provider = when {
            Build.VERSION.SDK_INT >= 31 && LocationManager.FUSED_PROVIDER in enabled -> LocationManager.FUSED_PROVIDER
            LocationManager.NETWORK_PROVIDER in enabled -> LocationManager.NETWORK_PROVIDER
            Build.VERSION.SDK_INT >= 31 && LocationManager.GPS_PROVIDER in enabled -> LocationManager.GPS_PROVIDER
            else -> refuse(NO_PROVIDER)
        }
        checkAccess()
        val deadline = SystemClock.elapsedRealtime() + 10_000
        LocationManagerCompat.getCurrentLocation(manager, provider, cancel, { it.run() }) {
            fix = it
            done.countDown()
        }
        while (!done.await(250, TimeUnit.MILLISECONDS)) {
            checkAccess()
            if (SystemClock.elapsedRealtime() >= deadline) refuse(NO_FIX)
        }
    } catch (_: SecurityException) {
        refuse(NO_ACCESS)
    } finally {
        cancel.cancel()
    }
    checkAccess()
    val location = fix ?: refuse(NO_FIX)
    return locationResult(
        location.latitude, location.longitude, location.accuracy,
        location.elapsedRealtimeNanos, SystemClock.elapsedRealtimeNanos(),
    )
}

/** Freshness uses Android's monotonic clock, even if the user has changed the wall clock. */
internal fun locationResult(
    latitude: Double, longitude: Double, accuracy: Float, fixNanos: Long, nowNanos: Long,
): JSONObject {
    if (latitude !in -90.0..90.0 || longitude !in -180.0..180.0 || !accuracy.isFinite() || accuracy <= 0 ||
        fixNanos <= 0 || fixNanos > nowNanos || nowNanos - fixNanos > TimeUnit.SECONDS.toNanos(60)
    ) refuse(NO_FIX)
    return JSONObject().put("latitude", latitude).put("longitude", longitude)
        .put("accuracy_m", accuracy).put("age_seconds", TimeUnit.NANOSECONDS.toSeconds(nowNanos - fixNanos))
}
