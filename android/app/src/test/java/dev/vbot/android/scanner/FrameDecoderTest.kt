package dev.vbot.android.scanner

import com.google.zxing.BarcodeFormat
import com.google.zxing.qrcode.QRCodeWriter
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test
import java.nio.BufferUnderflowException
import java.nio.ByteBuffer

class FrameDecoderTest {
    @Test
    fun aTruncatedFrameDoesNotEndScanningUnlessTheStreamStaysBroken() {
        val decoder = FrameDecoder()
        val side = 128
        fun read(buffer: ByteBuffer) = decoder.read(buffer, side, side, side)
        fun truncated() = read(ByteBuffer.allocate(side * side - 1))

        assertNull(truncated())
        val text = "https://vbot.test"
        val qr = QRCodeWriter().encode(text, BarcodeFormat.QR_CODE, side, side)
        val pixels = ByteArray(side * side) { if (qr[it % side, it / side]) 0 else -1 }
        assertEquals(text, read(ByteBuffer.wrap(pixels)))

        repeat(2) { assertNull(truncated()) }
        assertNull(read(ByteBuffer.allocate(side * side)))
        repeat(2) { assertNull(truncated()) }
        assertThrows(BufferUnderflowException::class.java) { truncated() }
    }
}
