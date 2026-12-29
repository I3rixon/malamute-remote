package ua.uw5emc.malamute

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.sin
import org.junit.Assert.*
import org.junit.Test

class JitterBufferTest {
    private val block = 1024
    private val out = ShortArray(480)  // 10 ms

    /** Feeds a 1 kHz tone at [inRate] in 1024-sample blocks while reading 48 kHz. */
    private inner class Sim(val inRate: Double, val buf: JitterBuffer = JitterBuffer(47992, 48000)) {
        var made = 0L
        var t = 0.0
        fun feed(until: Double) {
            while ((made + block) / inRate <= until) {
                buf.write(ShortArray(block) { (10000 * sin(2 * PI * 1000 * (made + it) / inRate)).toInt().toShort() })
                made += block
            }
        }
        fun step(feeding: Boolean = true): ShortArray {
            t += 0.01
            if (feeding) feed(t)
            buf.read(out)
            return out
        }
    }

    private fun runs(inRate: Double, minutes: Int) {
        val s = Sim(inRate)
        repeat(300) { s.step() }
        val under = s.buf.underruns
        var prev = s.step().last().toInt()
        val maxStep = 10000 * 2 * PI * 1000 / 48000 * 1.05 + 2
        repeat(minutes * 6000) {
            for (v in s.step()) {
                if (abs(v - prev) > maxStep) fail("jump $prev -> $v at ${s.t} s")
                prev = v.toInt()
            }
            assertTrue("fill ${s.buf.fillMs} ms at ${s.t}", s.buf.fillMs in 250..350)
        }
        assertEquals(under, s.buf.underruns)
    }

    @Test fun nominalRateForTenMinutes() = runs(47992.0, 10)

    @Test fun fastPcClock() = runs(47992 * 1.0003, 10)

    @Test fun slowPcClock() = runs(47992 * 0.9997, 10)

    @Test fun burstAfterStallDoesNotAddDelay() {
        val s = Sim(47992.0)
        repeat(300) { s.step() }
        repeat(200) { s.step(feeding = false) }  // 2 s without data
        assertTrue(out.all { it.toInt() == 0 })
        repeat(100) { s.step() }                 // everything arrives at once
        assertTrue("${s.buf.fillMs} ms", s.buf.fillMs < s.buf.targetMs + 60)
        assertTrue(s.step().any { abs(it.toInt()) > 5000 })
    }

    /** Plays [seconds]; every 10 s the network holds everything back for [stallMs], then delivers it at once. */
    private fun withStalls(s: Sim, stallMs: Int, seconds: Int) {
        repeat(seconds * 100) { k -> s.step(feeding = k % 1000 >= stallMs / 10) }
    }

    @Test fun usualWifiStallsAreNotHeard() {
        val s = Sim(47992.0)
        repeat(300) { s.step() }
        withStalls(s, 230, 120)
        assertEquals(0, s.buf.underruns)
    }

    @Test fun bufferGrowsUntilLongStallsAreNotHeard() {
        val s = Sim(47992.0)
        repeat(300) { s.step() }
        withStalls(s, 500, 60)
        val learned = s.buf.underruns
        assertTrue("$learned", learned in 1..4)
        withStalls(s, 500, 60)
        assertEquals(learned, s.buf.underruns)
    }

    @Test fun delayReturnsWhenTheNetworkIsGoodAgain() {
        val s = Sim(47992.0)
        repeat(300) { s.step() }
        withStalls(s, 500, 60)
        assertTrue(s.buf.targetMs > 400)
        repeat(20 * 6000) { s.step() }
        assertEquals(300, s.buf.targetMs)
        assertTrue("${s.buf.fillMs}", s.buf.fillMs in 250..350)
    }

    @Test fun delayNeverExceedsALimit() {
        val s = Sim(47992.0)
        withStalls(s, 3000, 120)
        repeat(500) { s.step() }
        assertTrue("${s.buf.targetMs}", s.buf.targetMs <= 800)
        assertTrue("${s.buf.fillMs}", s.buf.fillMs <= 860)
    }

    @Test fun silentUntilFilled() {
        val b = JitterBuffer(48000, 48000)
        b.write(ShortArray(block) { 1000 })
        b.read(out)
        assertTrue(out.all { it.toInt() == 0 })
    }

    @Test fun clearDropsOldSound() {
        val b = JitterBuffer(48000, 48000)
        repeat(20) { _ -> b.write(ShortArray(block) { 1000 }) }
        b.clear()
        b.read(out)
        assertTrue(out.all { it.toInt() == 0 })
    }
}
