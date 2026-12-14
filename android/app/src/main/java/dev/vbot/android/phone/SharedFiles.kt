package dev.vbot.android.phone

import org.json.JSONObject
import java.nio.charset.CharacterCodingException

/** Android document IDs are opaque and local. The wire protocol accepts only display names. */
internal data class Entry(val id: String, val name: String, val directory: Boolean)

internal interface Folder {
    val root: String
    fun children(parent: String): List<Entry>
    fun read(id: String): ByteArray
    fun create(parent: String, name: String): String
    fun writeIfUnchanged(id: String, expected: ByteArray, updated: ByteArray, beforeWrite: () -> Unit)
}

internal const val MAX_FILE_SIZE = 128 * 1024

internal class SharedFiles(private val folder: Folder, private val beforeWrite: () -> Unit) {
    fun execute(operation: String, params: JSONObject): JSONObject {
        if (operation !in setOf("list", "read", "create", "edit")) refuse("Use list, read, create or edit.")
        val path = if (operation == "list" && !params.has("path")) "" else params.text("path")
        if (path.length > 4096) refuse("Use a shorter path within the shared folder.")
        val parts = if (operation == "list" && (path.isEmpty() || path == ".")) {
            emptyList()
        } else {
            path.split('/').also {
                if (it.size > 32 || !it.all(::validName)) {
                    refuse("Use a relative path in the shared folder, without . or .. segments.")
                }
            }
        }
        var parent = folder.root
        val directories = if (operation == "list") parts else parts.dropLast(1)
        for (dir in directories) {
            val child = folder.children(parent).named(dir)
            if (!child.directory) refuse("Expected a folder. List the parent folder.")
            parent = child.id
        }

        val siblings = folder.children(parent)
        if (operation == "list") {
            return siblings.asSequence().filter { validName(it.name) }
                .sortedBy { it.name }.page("files", params) { page ->
                    page.map { JSONObject().put("name", it.name).put("directory", it.directory) }
                }
        }
        val name = parts.last()
        if (operation == "create") {
            // The local provider sanitizes invalid FAT names and truncates long names.
            // Avoid leaving an unexpected empty file behind when we can predict this.
            if (name.any { it in "\"*<>?|" } || encode(name).size > 255) {
                refuse("Choose a shorter file name without reserved characters.")
            }
            // Providers can strip trailing spaces or drop an empty extension's separator.
            if (name.endsWith('.') || name.endsWith(' ')) {
                refuse("Choose a file name without a trailing dot or space so the provider keeps the exact name.")
            }
            if (siblings.any { it.name.equals(name, ignoreCase = true) }) {
                refuse("That name is already in use. Choose another name or edit the existing file.")
            }
            val updated = encode(params.text("content"))
            beforeWrite()
            val id = folder.create(parent, name)
            // Providers can rename on collision. Never write to or delete an unexpected
            // document: another app could have written to it since creation.
            if (siblings.any { it.id == id } ||
                folder.children(parent).singleOrNull { it.id == id || it.name == name } != Entry(id, name, false)
            ) {
                refuse("The provider did not confirm the requested file. List the folder and check for an unexpected empty file.")
            }
            folder.writeIfUnchanged(id, ByteArray(0), updated, beforeWrite)
            return JSONObject().put("created", true)
        }

        val file = siblings.named(name)
        if (file.directory) refuse("Expected a file. Use list for folders.")
        val original = folder.read(file.id)
        val content = try {
            original.decodeToString(throwOnInvalidSequence = true)
        } catch (_: CharacterCodingException) {
            refuse("Choose a UTF-8 text file.")
        }
        if ('\u0000' in content) refuse("Choose a UTF-8 text file.")
        if (operation == "read") return JSONObject().put("content", content)

        val old = params.text("old_string")
        val replacement = params.text("new_string")
        if (old.isEmpty()) refuse("Provide nonempty old_string.")
        val start = content.indexOf(old)
        if (start < 0) refuse("No exact match. Read the file and use its current text.")
        if (content.indexOf(old, start + 1) >= 0) {
            refuse("More than one match. Include surrounding text to select one.")
        }
        checkSize(replacement.length)
        val updated = encode(content.replaceRange(start, start + old.length, replacement))
        if (folder.children(parent).named(name) != file) refuse("The file changed. Read it again.")
        folder.writeIfUnchanged(file.id, original, updated, beforeWrite)
        return JSONObject().put("edited", true)
    }

    private fun List<Entry>.named(name: String): Entry {
        val matches = filter { it.name == name }
        if (matches.isEmpty()) refuse("No such entry. List the parent folder for the exact name.")
        if (matches.size != 1) refuse("Several entries have that name. Rename one on the phone first.")
        return matches.single()
    }

    private fun validName(name: String) = name.isNotBlank() && name.length <= 255 &&
        name != "." && name != ".." && name.none { it in "/\\:" || it.isISOControl() }

    private fun checkSize(size: Int) {
        if (size > MAX_FILE_SIZE) refuse("The resulting file exceeds 128 KiB. Use a smaller file.")
    }

    private fun encode(text: String): ByteArray {
        if ('\u0000' in text) refuse("Provide text without NUL characters.")
        checkSize(text.length)
        val bytes = try {
            text.encodeToByteArray(throwOnInvalidSequence = true)
        } catch (_: CharacterCodingException) {
            refuse("Provide valid Unicode text.")
        }
        checkSize(bytes.size)
        return bytes
    }
}
