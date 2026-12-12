package dev.vbot.android.phone

import android.content.ContentResolver
import android.net.Uri
import android.os.Build
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import android.system.Os
import android.system.OsConstants
import android.webkit.MimeTypeMap
import java.io.FileDescriptor
import java.io.IOException

/** Use only tree-scoped URIs made from IDs returned by this provider, never a raw storage path. */
internal class AndroidFolder(private val resolver: ContentResolver, private val tree: Uri) : Folder {
    override val root: String = DocumentsContract.getTreeDocumentId(tree)
    private val rootUri = DocumentsContract.buildDocumentUriUsingTree(tree, root)

    private fun document(id: String): Uri {
        if (id == root) return rootUri
        val uri = DocumentsContract.buildDocumentUriUsingTree(tree, id)
        // The provider enforces tree membership on every URI operation on all supported releases.
        if (Build.VERSION.SDK_INT >= 29 && !DocumentsContract.isChildDocument(resolver, rootUri, uri)) {
            refuse("The document is outside the shared folder or is no longer available.")
        }
        return uri
    }

    override fun children(parent: String): List<Entry> {
        val uri = DocumentsContract.buildChildDocumentsUriUsingTree(tree, parent)
        val columns = arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE)
        val entries = mutableListOf<Entry>()
        val cursor = resolver.query(uri, columns, null, null, null)
            ?: refuse("Unable to list the shared folder. Check access on the phone.")
        cursor.use {
            if (it.extras.getBoolean(DocumentsContract.EXTRA_LOADING) ||
                it.extras.containsKey(DocumentsContract.EXTRA_ERROR)
            ) {
                refuse("The folder listing is incomplete. Wait for the provider to finish loading.")
            }
            while (it.moveToNext()) {
                val id = it.getString(0)
                val name = it.getString(1)
                if (id.isNullOrEmpty() || name == null || id == root || id == parent) {
                    refuse("The provider returned an invalid folder entry.")
                }
                entries.add(Entry(id, name, it.getString(2) == Document.MIME_TYPE_DIR))
            }
        }
        return entries
    }

    override fun create(parent: String, name: String): String {
        val extension = name.substringAfterLast('.', "").lowercase()
        val mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(extension) ?: "application/octet-stream"
        val created = DocumentsContract.createDocument(resolver, document(parent), mime, name)
            ?: refuse("Creation was not confirmed. List the shared folder.")
        val id = DocumentsContract.getDocumentId(created)
        if (id == root || id == parent || document(id) != created) {
            refuse("The provider did not return a document in the shared folder.")
        }
        return id
    }

    override fun read(id: String): ByteArray {
        val input = resolver.openInputStream(document(id)) ?: refuse("The file is unavailable.")
        return input.use {
            val data = ByteArray(MAX_FILE_SIZE + 1)
            var size = 0
            while (size < data.size) {
                val n = it.read(data, size, data.size - size)
                if (n < 0) break
                if (n == 0) throw IOException()
                size += n
            }
            if (size > MAX_FILE_SIZE) refuse("Choose a text file no larger than 128 KiB.")
            data.copyOf(size)
        }
    }

    override fun writeIfUnchanged(
        id: String,
        expected: ByteArray,
        updated: ByteArray,
        beforeWrite: () -> Unit,
    ) {
        // "rw" keeps the existing bytes intact while we validate the exact opened document.
        val opened = resolver.openFileDescriptor(document(id), "rw")
            ?: refuse("The provider could not open this file for editing.")
        opened.use {
            val fd = it.fileDescriptor
            val stat = Os.fstat(fd)
            if (!OsConstants.S_ISREG(stat.st_mode) || stat.st_nlink != 1L) {
                refuse("Use a regular, unlinked text file in the shared folder.")
            }
            if (!matches(fd, expected)) refuse("The file changed. Read it again.")
            beforeWrite()
            try {
                write(fd, updated)
            } catch (failure: Exception) {
                // SAF has no transactional replacement. Restore the original on this same
                // descriptor after a partial write, never by reopening a potentially new file.
                try {
                    write(fd, expected)
                } catch (_: Exception) {
                    refuse("Writing and restoring the original both failed. Inspect the file on the phone.")
                }
                throw failure
            }
        }
    }

    private fun matches(fd: FileDescriptor, expected: ByteArray): Boolean {
        if (Os.fstat(fd).st_size != expected.size.toLong()) return false
        val actual = ByteArray(expected.size)
        var at = 0
        while (at < actual.size) {
            val count = Os.pread(fd, actual, at, actual.size - at, at.toLong())
            if (count < 1) return false
            at += count
        }
        return actual.contentEquals(expected)
    }

    private fun write(fd: FileDescriptor, data: ByteArray) {
        var at = 0
        while (at < data.size) {
            val count = Os.pwrite(fd, data, at, data.size - at, at.toLong())
            if (count < 1) throw IOException()
            at += count
        }
        Os.ftruncate(fd, data.size.toLong())
        Os.fsync(fd)
        if (!matches(fd, data)) throw IOException()
    }
}
