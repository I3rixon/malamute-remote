package ua.uw5emc.malamute.ui

import kotlin.math.pow
import kotlin.math.roundToInt

/** Visible part of the panorama, Hz from the IQ centre. */
data class Span(val lo: Int, val hi: Int) {
    val width get() = hi - lo

    companion object {
        const val EDGE = 24000
        const val MIN_WIDTH = 1000
        val FULL = Span(-EDGE, EDGE)
    }
}

private fun inside(lo: Int, width: Int): Span {
    val a = lo.coerceIn(-Span.EDGE, Span.EDGE - width)
    return Span(a, a + width)
}

fun xToHz(x: Float, width: Float, span: Span): Int =
    (span.lo + (x / width).coerceIn(0f, 1f).toDouble() * span.width).roundToInt()

fun hzToX(hz: Int, width: Float, span: Span): Float = (hz - span.lo).toFloat() / span.width * width

/** Half of a 5 mm wide zone around the finger; 60 Hz at least, 3000 (server limit) at most. */
fun snapHz(span: Span, width: Float, pxPerMm: Float): Int =
    (span.width / width * 2.5f * pxPerMm).roundToInt().coerceIn(60, 3000)

fun zoom(span: Span, factor: Float, focus: Int): Span {
    val w = (span.width / factor.toDouble()).coerceIn(Span.MIN_WIDTH.toDouble(), Span.FULL.width.toDouble()).roundToInt()
    val left = (focus - span.lo).toDouble() / span.width
    return inside((focus - left * w).roundToInt(), w)
}

fun pan(span: Span, hz: Int): Span = inside(span.lo + hz, span.width)

fun recenter(span: Span, on: Int): Span = inside(on - span.width / 2, span.width)

/** "14.025" MHz, "14025.5" kHz or "14025500" Hz; null when out of 30 kHz - 60 MHz. */
fun parseFreq(text: String): Int? {
    val v = text.trim().replace(',', '.').toDoubleOrNull() ?: return null
    val hz = if (v < 100) v * 1e6 else if (v < 100_000) v * 1e3 else v
    return if (hz in 30e3..60e6) hz.roundToInt() else null
}

class Band(val name: String, val lo: Int, val hi: Int, val start: Int)

/** HF bands of IARU Region 1, as in IQViz. */
object Bands {
    val ALL = listOf(
        Band("160", 1_810_000, 2_000_000, 1_830_000),
        Band("80", 3_500_000, 3_800_000, 3_530_000),
        Band("40", 7_000_000, 7_200_000, 7_030_000),
        Band("30", 10_100_000, 10_150_000, 10_120_000),
        Band("20", 14_000_000, 14_350_000, 14_030_000),
        Band("17", 18_068_000, 18_168_000, 18_080_000),
        Band("15", 21_000_000, 21_450_000, 21_030_000),
        Band("12", 24_890_000, 24_990_000, 24_900_000),
        Band("10", 28_000_000, 29_700_000, 28_030_000),
    )

    fun of(hz: Int?): Band? = ALL.firstOrNull { hz != null && hz in it.lo..it.hi }
}

/**
 * Moves by whole steps to round frequencies. Quick turns count from the last command,
 * not from the state still on its way.
 */
class Stepper {
    private var target = 0
    private var at = -HOLD_MS

    fun step(shown: Int, step: Int, count: Int, now: Long): Int {
        val base = if (now - at < HOLD_MS) target else shown
        val grid = if (count > 0) Math.floorDiv(base, step) else -Math.floorDiv(-base, step)
        target = (grid + count) * step
        at = now
        return target
    }

    companion object { const val HOLD_MS = 700L }
}

/** Finger angles (degrees, clockwise) -> detents of the tuning knob. */
class KnobTurn(detents: Int) {
    private val size = 360f / detents
    private var rest = 0f

    fun turn(from: Float, to: Float): Int {
        var d = (to - from) % 360
        if (d > 180) d -= 360
        if (d < -180) d += 360
        rest += d
        val n = (rest / size).toInt()
        rest -= n * size
        return n
    }
}

/** Stretches a row covering rowLo..rowHi over the pixels of lo..hi; -1 where there is no data. */
fun mapRow(row: ByteArray, rowLo: Int, rowHi: Int, lo: Int, hi: Int, out: IntArray) {
    val perPoint = (rowHi - rowLo).toDouble() / row.size
    val perPixel = (hi - lo).toDouble() / out.size
    for (x in out.indices) {
        val a = (lo + x * perPixel - rowLo) / perPoint
        val b = (lo + (x + 1) * perPixel - rowLo) / perPoint
        val from = maxOf(0, kotlin.math.floor(a + 1e-6).toInt())
        val to = minOf(row.size, kotlin.math.ceil(b - 1e-6).toInt())
        var best = -1
        for (k in from until to) best = maxOf(best, row[k].toInt() and 0xFF)
        out[x] = best
    }
}

/**
 * Colour 0..255 of a waterfall point; [v] and the noise [floor] in half-decibels.
 * [brightness] 0..1 narrows the range of colours from 60 to 10 dB; the noise itself stays at a tenth of it.
 */
fun shade(v: Int, floor: Float, brightness: Float): Int {
    val range = 120f * (20f / 120f).pow(brightness)
    return ((v - floor + range / 10) * 255 / range).toInt().coerceIn(0, 255)
}

/** As on the Malamute display: black, dark blue, blue, cyan, green, yellow, red. */
private val STOPS = intArrayOf(0x000000, 0x0000AA, 0x005AFF, 0x00DCDC, 0x00D200, 0xFFF000, 0xFF0000)

/** Colour (ARGB) for strength 0..255. */
fun colour(v: Int): Int {
    val p = v / 255f * (STOPS.size - 1)
    val i = p.toInt().coerceAtMost(STOPS.size - 2)
    return listOf(16, 8, 0).fold(0xFF) { all, shift ->
        val a = STOPS[i] shr shift and 0xFF
        val b = STOPS[i + 1] shr shift and 0xFF
        (all shl 8) or (a + (b - a) * (p - i)).roundToInt()
    }
}

fun median(row: ByteArray): Int {
    val seen = IntArray(256)
    for (b in row) seen[b.toInt() and 0xFF]++
    var left = row.size / 2
    for (v in seen.indices) {
        left -= seen[v]
        if (left < 0) return v
    }
    return 0
}
