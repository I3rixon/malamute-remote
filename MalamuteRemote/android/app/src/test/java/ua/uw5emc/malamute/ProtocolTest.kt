package ua.uw5emc.malamute

import java.nio.ByteBuffer
import java.nio.ByteOrder
import org.junit.Assert.*
import org.junit.Test

class ProtocolTest {
    private val json = """{"t":"state","v":1,"rate":47992,"radio":"ok","cat":"ok","center":14025000,
        "offset":-300,"mode":"USB","bw":2700,"dbm":-73,"s":"S9","tx":false}"""

    private fun le(size: Int) = ByteBuffer.allocate(size).order(ByteOrder.LITTLE_ENDIAN)

    @Test fun state() {
        val s = Protocol.parse(json) as Msg.State
        assertEquals(RadioState(47992, "ok", "ok", 14025000, -300, "USB", 2700, -73, "S9", false), s.state)
        assertEquals(14024700, s.state.hz)
    }

    @Test fun stateWithoutCat() {
        val s = Protocol.parse(json.replace("14025000", "null")) as Msg.State
        assertNull(s.state.center)
        assertNull(s.state.hz)
    }

    @Test fun error() = assertEquals(Msg.Error("нет"), Protocol.parse("""{"t":"error","text":"нет"}"""))

    @Test fun audio() {
        val b = le(9).put(1).putInt(7).putShort(100).putShort(-200).array()
        val a = Protocol.parse(b) as Msg.Audio
        assertEquals(7, a.seq)
        assertArrayEquals(shortArrayOf(100, -200), a.samples)
    }

    @Test fun spectrum() {
        val b = le(13).put(2).putInt(-24000).putInt(24000).putShort(2).put(5).put(-1).array()
        val s = Protocol.parse(b) as Msg.Spectrum
        assertEquals(-24000, s.lo)
        assertEquals(24000, s.hi)
        assertArrayEquals(byteArrayOf(5, -1), s.row)
    }

    @Test fun damagedMessagesAreNull() {
        for (t in listOf("", "x", "[]", "{}", """{"t":"state"}""", """{"t":"new"}""")) assertNull(t, Protocol.parse(t))
        val spectrum = le(13).put(2).putInt(0).putInt(10).putShort(2).put(5).put(6).array()
        for (n in 0..12) assertNull("$n", Protocol.parse(spectrum.copyOf(n)))
        for (n in 0..4) assertNull("$n", Protocol.parse(byteArrayOf(1, 0, 0, 0, 0).copyOf(n)))
        assertNull(Protocol.parse(byteArrayOf(9, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)))
    }

    @Test fun commands() {
        assertEquals("""{"t":"hello","v":1}""", Cmd.Hello.json)
        assertEquals("""{"t":"tune","hz":14025300}""", Cmd.Tune(14025300).json)
        assertEquals("""{"t":"tap","hz":14025300,"snap":200}""", Cmd.Tap(14025300, 200).json)
        assertEquals("""{"t":"offset","hz":-50,"snap":60}""", Cmd.Offset(-50, 60).json)
        assertEquals("""{"t":"mode","mode":"CW"}""", Cmd.Mode("CW").json)
        assertEquals("""{"t":"bw","mode":"CW","hz":500}""", Cmd.Bw("CW", 500).json)
        assertEquals("""{"t":"listen","on":true}""", Cmd.Listen(true).json)
        assertEquals("""{"t":"view","on":true,"lo":-5,"hi":5,"n":100}""", Cmd.View(true, -5, 5, 100).json)
    }

    @Test fun discoveryAnswer() {
        assertEquals(8073, Protocol.discoveredPort("MALAMUTE 1 8073"))
        for (t in listOf("", "MALAMUTE", "MALAMUTE 1 x", "MALAMUTE 1 0", "MALAMUTE 1 70000", "OTHER 1 8073"))
            assertNull(t, Protocol.discoveredPort(t))
    }
}
