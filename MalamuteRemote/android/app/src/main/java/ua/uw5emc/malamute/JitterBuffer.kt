package ua.uw5emc.malamute

import kotlin.math.floor

/**
 * Sound between Wi-Fi and the audio track.
 *
 * Wi-Fi delivers everything, but now and then a few hundred ms late, so this much sound is kept
 * ready. The reserve grows after every gap and slowly shrinks back while the network is good.
 * Reading runs up to 0.5 % faster or slower to follow the PC clock without gaps or clicks.
 */
class JitterBuffer(private val inRate: Int, private val outRate: Int, private val startMs: Int = 300) {
    private val buf = ShortArray(inRate * 2)

    /** Reserve aimed for now. */
    @Volatile var targetMs = startMs
        private set
    private val target get() = samples(targetMs)
    private var r = 0
    private var count = 0
    private var frac = 0.0
    private var avg = target.toDouble()
    private var primed = false
    private var calm = 0.0  // seconds since the last gap or shrink

    /** Times the sound ran out after it had started. */
    var underruns = 0
        private set

    val fillMs: Int @Synchronized get() = (count * 1000L / inRate).toInt()

    private fun samples(ms: Int) = (inRate.toLong() * ms / 1000).toInt()

    @Synchronized fun write(x: ShortArray) {
        for (v in x) {
            if (count == buf.size) drop(1)
            buf[(r + count) % buf.size] = v
            count++
        }
        if (count > target + samples(SLACK_MS)) skipToTarget()  // never lag far behind the radio
    }

    @Synchronized fun read(out: ShortArray) {
        if (!primed && count >= target) {
            primed = true
            skipToTarget()  // there is a gap anyway: drop what arrived too late
        }
        val seconds = out.size.toDouble() / outRate
        avg += (count - avg) * minOf(1.0, seconds / 2)
        val pull = ((avg - target) / target * 0.01).coerceIn(-0.005, 0.005)
        val step = inRate.toDouble() / outRate * (1 + pull)
        if (primed && count < step * out.size + 2) {
            primed = false
            underruns++
            calm = 0.0
            targetMs = minOf(targetMs + GROW_MS, MAX_MS)
        }
        if (!primed) {
            out.fill(0)
            return
        }
        calm += seconds
        if (calm > CALM_S && targetMs > startMs) {
            calm = 0.0
            targetMs = maxOf(targetMs - SHRINK_MS, startMs)
        }
        var pos = frac
        for (k in out.indices) {
            val i = floor(pos).toInt()
            val a = buf[(r + i) % buf.size]
            val b = buf[(r + i + 1) % buf.size]
            out[k] = (a + (b - a) * (pos - i)).toInt().toShort()
            pos += step
        }
        val used = floor(pos).toInt()
        frac = pos - used
        drop(used)
    }

    @Synchronized fun clear() {
        drop(count)
        frac = 0.0
        primed = false
    }

    private fun skipToTarget() {
        drop(count - target)
        avg = target.toDouble()
    }

    private fun drop(n: Int) {
        r = (r + n) % buf.size
        count -= n
    }

    private companion object {
        const val GROW_MS = 100
        const val SHRINK_MS = 50
        const val MAX_MS = 800
        const val SLACK_MS = 400
        const val CALM_S = 120
    }
}

/** Track volume: silent without audio focus (a call) and while the radio transmits. */
fun gainFor(focus: Boolean, tx: Boolean, volume: Float): Float =
    if (focus && !tx) volume.coerceIn(0f, 1f) else 0f
