package ua.uw5emc.malamute

import java.nio.ByteBuffer
import java.nio.ByteOrder
import org.json.JSONException
import org.json.JSONObject

/** What the server says about the radio. Frequencies in Hz. */
data class RadioState(
    val rate: Int,
    val radio: String,   // ok, none, mono (radio in AF mode)
    val cat: String,     // ok, busy, none
    val center: Int?,    // IQ centre; null without CAT
    val offset: Int,     // listening point relative to the centre
    val mode: String,
    val bw: Int,
    val dbm: Int,
    val s: String,
    val tx: Boolean,
) {
    val hz: Int? get() = center?.plus(offset)
}

sealed interface Msg {
    data class State(val state: RadioState) : Msg
    data class Error(val text: String) : Msg
    class Audio(val seq: Int, val samples: ShortArray) : Msg
    /** One waterfall row over lo..hi Hz from the centre; dBFS = byte / 2 - 140. */
    class Spectrum(val lo: Int, val hi: Int, val row: ByteArray) : Msg
}

sealed class Cmd(val json: String) {
    data object Hello : Cmd("""{"t":"hello","v":${Protocol.VERSION}}""")
    class Tune(hz: Int) : Cmd("""{"t":"tune","hz":$hz}""")
    class Tap(hz: Int, snap: Int) : Cmd("""{"t":"tap","hz":$hz,"snap":$snap}""")
    class Offset(hz: Int, snap: Int) : Cmd("""{"t":"offset","hz":$hz,"snap":$snap}""")
    class Mode(mode: String) : Cmd("""{"t":"mode","mode":"$mode"}""")
    class Bw(mode: String, hz: Int) : Cmd("""{"t":"bw","mode":"$mode","hz":$hz}""")
    class Listen(on: Boolean) : Cmd("""{"t":"listen","on":$on}""")
    class View(on: Boolean, lo: Int, hi: Int, n: Int) :
        Cmd("""{"t":"view","on":$on,"lo":$lo,"hi":$hi,"n":$n}""")
}

/** Wire format, version 1 (server/protocol.py). Damaged or unknown messages are null. */
object Protocol {
    const val VERSION = 1
    const val PORT = 8073
    const val DISCOVERY_PORT = 8074

    fun parse(text: String): Msg? = try {
        val o = JSONObject(text)
        when (o.getString("t")) {
            "state" -> Msg.State(
                RadioState(
                    o.getInt("rate"), o.getString("radio"), o.getString("cat"),
                    if (o.isNull("center")) null else o.getInt("center"),
                    o.getInt("offset"), o.getString("mode"), o.getInt("bw"),
                    o.getInt("dbm"), o.getString("s"), o.getBoolean("tx"),
                )
            )
            "error" -> Msg.Error(o.getString("text"))
            else -> null
        }
    } catch (_: JSONException) {
        null
    }

    fun parse(data: ByteArray): Msg? {
        if (data.size < 5) return null
        val b = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
        return when (b.get().toInt()) {
            1 -> {
                val seq = b.getInt()
                Msg.Audio(seq, ShortArray(b.remaining() / 2) { b.getShort() })
            }
            2 -> {
                if (data.size < 11) return null
                val lo = b.getInt()
                val hi = b.getInt()
                val n = b.getShort().toInt() and 0xFFFF
                if (n == 0 || b.remaining() != n) null else Msg.Spectrum(lo, hi, data.copyOfRange(11, 11 + n))
            }
            else -> null
        }
    }

    fun discoveredPort(answer: String): Int? {
        val p = answer.trim().split(" ")
        if (p.size != 3 || p[0] != "MALAMUTE") return null
        return p[2].toIntOrNull()?.takeIf { it in 1..65535 }
    }
}
