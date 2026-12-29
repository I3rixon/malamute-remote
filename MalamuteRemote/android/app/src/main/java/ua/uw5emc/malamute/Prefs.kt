package ua.uw5emc.malamute

import android.content.Context
import androidx.core.content.edit

class Prefs(context: Context) : Addresses {
    private val p = context.getSharedPreferences("malamute", Context.MODE_PRIVATE)

    override var manualAddress: String?
        get() = p.getString("manual", null)
        set(v) = p.edit { putString("manual", v) }

    override var lastAddress: String?
        get() = p.getString("last", null)
        set(v) = p.edit { putString("last", v) }

    /** The user pressed "disconnect": stay off until told otherwise. */
    var off: Boolean
        get() = p.getBoolean("off", false)
        set(v) = p.edit { putBoolean("off", v) }

    var volume: Float
        get() = p.getFloat("volume", 1f)
        set(v) = p.edit { putFloat("volume", v) }

    /** Of the waterfall, 0..1. */
    var brightness: Float
        get() = p.getFloat("brightness", 0.5f)
        set(v) = p.edit { putFloat("brightness", v) }

    /** Hz per detent of the knob. */
    var step: Int
        get() = p.getInt("step", 10)
        set(v) = p.edit { putInt("step", v) }

    fun bw(mode: String): Int = p.getInt("bw_$mode", if (mode == "CW") 500 else 2700)
    fun setBw(mode: String, hz: Int) = p.edit { putInt("bw_$mode", hz) }

    /** Last frequency and mode used in a band. */
    fun band(name: String): Pair<Int, String>? {
        val hz = p.getInt("band_hz_$name", 0)
        val mode = p.getString("band_mode_$name", null)
        return if (hz == 0 || mode == null) null else hz to mode
    }

    fun saveBand(name: String, hz: Int, mode: String) = p.edit {
        putInt("band_hz_$name", hz)
        putString("band_mode_$name", mode)
    }
}

/** "192.168.1.5" or "192.168.1.5:8073" -> host:port, null if it can't be an address. */
fun normalizeAddress(text: String): String? {
    val t = text.trim()
    val host = t.substringBefore(':')
    val port = if (':' in t) t.substringAfter(':').toIntOrNull() else Protocol.PORT
    if (host.isEmpty() || !host.all { it.isLetterOrDigit() || it in ".-" }) return null
    return if (port != null && port in 1..65535) "$host:$port" else null
}
