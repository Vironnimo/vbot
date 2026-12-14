package dev.vbot.android

import android.content.SharedPreferences
import dev.vbot.android.phone.PhoneActions
import dev.vbot.android.transport.PhoneIdentity
import dev.vbot.android.transport.VBotTransport
import org.junit.Assert.*
import org.junit.Test
import java.lang.reflect.Proxy

class ServerTest {
    @Test fun delayedFolderGrantsCannotUndoRevocationOrFollowAServerSwitch() {
        val values = mutableMapOf<String, String?>()
        val prefs = Proxy.newProxyInstance(javaClass.classLoader,
            arrayOf(SharedPreferences::class.java, SharedPreferences.Editor::class.java)
        ) { proxy, method, args ->
            when (method.name) {
                "getString" -> values[args[0] as String]
                "edit" -> proxy
                "putString" -> {
                    values[args[0] as String] = args[1] as String?
                    proxy
                }
                "apply" -> null
                else -> error(method.name)
            }
        } as SharedPreferences
        VBotTransport("https://home.test").use { api ->
            val server = Server(api, "Phone", PhoneIdentity("id", "key"), "token", prefs)
            assertNull(server.changeFolder(server.nextFolderChange(), "first"))
            assertEquals("first", server.grants()[PhoneActions.FILES])
            val inFlight = server.nextFolderChange()
            assertEquals("first", server.changeFolder(server.nextFolderChange(), null))
            assertEquals("late", server.changeFolder(inFlight, "late"))
            assertTrue(server.grants().isEmpty())
            val switching = server.nextFolderChange()
            server.deactivate()
            assertEquals("unused", server.changeFolder(switching, "unused"))
            assertNull(prefs.getString(PhoneActions.FILES, null))
        }
    }
}
