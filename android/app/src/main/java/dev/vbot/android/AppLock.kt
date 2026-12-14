package dev.vbot.android

import android.app.Activity
import android.app.KeyguardManager
import android.hardware.biometrics.BiometricManager.Authenticators
import android.hardware.biometrics.BiometricPrompt
import android.os.Build
import android.os.CancellationSignal
import android.view.View
import android.view.WindowManager
import android.widget.FrameLayout

/** Locks the operator surface only. Enabling sharing while locked remains impossible. */
internal class AppLock(
    private val owner: MainActivity,
    private val frame: FrameLayout,
    private val servers: Servers,
    private val resume: () -> Unit
) {
    var locked = servers.lock
        private set
    private var cover: View? = null
    private var finish: ((Boolean) -> Unit)? = null
    private var signal: CancellationSignal? = null

    init {
        if (locked) cover()
    }

    private fun cover() {
        owner.window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        if (cover != null) return
        val panel = Panel(owner, centered = true)
        panel.brand()
        panel.title("vBot is locked")
        panel.button("Unlock", primary = true, first = true) { unlock() }
        cover = panel.view
        frame.addView(panel.view)
        frame.getChildAt(0).apply {
            visibility = View.INVISIBLE
            clearFocus()
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        }
    }

    fun hide() {
        if (!servers.lock) return
        locked = true
        cover()
    }

    private fun uncover() {
        locked = false
        cover?.let(frame::removeView)
        cover = null
        frame.getChildAt(0).apply {
            visibility = View.VISIBLE
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_AUTO
        }
        resume()
    }

    fun unlock() {
        if (!locked || servers.savingLock) return
        // A previous Activity may have finished disabling the lock after this cover appeared.
        if (!servers.lock) {
            owner.window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
            uncover()
            return
        }
        authenticate { ok -> if (ok) uncover() }
    }

    fun change(value: Boolean, done: () -> Unit) {
        if (locked || servers.savingLock) return
        authenticate { ok ->
            if (!ok) {
                done()
                return@authenticate
            }
            owner.window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
            servers.changeLock(value) { saved ->
                if (owner.isDestroyed || owner.isFinishing) return@changeLock
                if (saved && !value) {
                    owner.window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
                    // Confirming the device credential can itself stop this Activity.
                    if (locked) uncover()
                }
                done()
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun authenticate(done: (Boolean) -> Unit) {
        if (finish != null) return
        finish = done
        if (Build.VERSION.SDK_INT >= 30) {
            val prompt = BiometricPrompt.Builder(owner)
                .setTitle("Unlock vBot")
                .setAllowedAuthenticators(Authenticators.BIOMETRIC_STRONG or Authenticators.DEVICE_CREDENTIAL)
                .build()
            val cancel = CancellationSignal()
            signal = cancel
            prompt.authenticate(cancel, owner.mainExecutor, object : BiometricPrompt.AuthenticationCallback() {
                override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) = complete(true)
                override fun onAuthenticationError(errorCode: Int, errString: CharSequence) = complete(false)
            })
        } else {
            val intent = owner.getSystemService(KeyguardManager::class.java)!!
                .createConfirmDeviceCredentialIntent("Unlock vBot", null)
            if (intent == null) complete(false) else owner.startActivityForResult(intent, REQUEST)
        }
    }

    fun result(code: Int, result: Int): Boolean {
        if (code != REQUEST) return false
        complete(result == Activity.RESULT_OK)
        return true
    }

    private fun complete(success: Boolean) {
        val action = finish ?: return
        finish = null
        signal = null
        action(success)
    }

    fun destroy() {
        finish = null
        signal?.cancel()
    }

    companion object { private const val REQUEST = 8520 }
}
