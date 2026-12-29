package ua.uw5emc.malamute.ui

import org.junit.Assert.*
import org.junit.Test

class TuningTest {
    private val full = Span.FULL

    @Test fun pointToFrequency() {
        assertEquals(-24000, xToHz(0f, 1000f, full))
        assertEquals(0, xToHz(500f, 1000f, full))
        assertEquals(24000, xToHz(1200f, 1000f, full))
        assertEquals(1500, xToHz(500f, 1000f, Span(1000, 2000)))
        assertEquals(250f, hzToX(1250, 1000f, Span(1000, 2000)), 0.01f)
    }

    @Test fun snapZoneIsFiveMillimetresWideButNotBelow60Hz() {
        // 1000 px wide at 10 px/mm: half of 5 mm is 25 px = 1200 Hz of 48 kHz
        assertEquals(1200, snapHz(full, 1000f, 10f))
        assertEquals(60, snapHz(Span(0, 1000), 1000f, 10f))
        assertEquals(3000, snapHz(full, 200f, 10f))  // server limit
    }

    @Test fun zoomKeepsThePointUnderTheFingers() {
        val z = zoom(full, 4f, 10000)
        assertEquals(12000, z.width)
        assertEquals((10000 + 24000) / 48000.0, (10000 - z.lo) / 12000.0, 0.001)
    }

    @Test fun zoomLimits() {
        assertEquals(full, zoom(full, 0.1f, 0))
        assertEquals(1000, zoom(full, 1000f, 23999).width)
        val z = zoom(Span(20000, 24000), 0.5f, 24000)
        assertEquals(8000, z.width)
        assertTrue(z.lo >= -24000 && z.hi <= 24000)
    }

    @Test fun panStaysInside() {
        assertEquals(Span(14000, 24000), pan(Span(10000, 20000), 9000))
        assertEquals(Span(-24000, -14000), pan(Span(-20000, -10000), -9000))
        assertEquals(Span(0, 10000), pan(Span(1000, 11000), -1000))
    }

    @Test fun recenterKeepsWidth() {
        assertEquals(Span(-2000, 2000), recenter(Span(10000, 14000), 0))
        assertEquals(full, recenter(full, 5000))
    }

    @Test fun typedFrequency() {
        assertEquals(14025000, parseFreq("14.025"))
        assertEquals(14025000, parseFreq(" 14,025 "))
        assertEquals(14025500, parseFreq("14025.5"))
        assertEquals(14025500, parseFreq("14025500"))
        assertEquals(1830000, parseFreq("1830"))
        for (t in listOf("", "abc", "0", "-7", "99", "61000000", "NaN", "Infinity", "1e99", "7.0.1"))
            assertNull(t, parseFreq(t))
    }

    @Test fun bands() {
        assertEquals("20", Bands.of(14025000)?.name)
        assertEquals("160", Bands.of(1810000)?.name)
        assertNull(Bands.of(13999999))
        assertNull(Bands.of(null))
        assertEquals(listOf("160", "80", "40", "30", "20", "17", "15", "12", "10"), Bands.ALL.map { it.name })
        assertEquals(10_120_000, Bands.ALL.first { it.name == "30" }.start)
    }

    @Test fun repeatedStepsAddUpBeforeTheServerAnswers() {
        val s = Stepper()
        assertEquals(7000100, s.step(7000000, 100, 1, now = 0))
        assertEquals(7000300, s.step(7000000, 100, 2, now = 100))   // old state still shown
        assertEquals(7000290, s.step(7000200, 10, -1, now = 200))
        assertEquals(7005010, s.step(7005000, 10, 1, now = 2000))   // knob was turned meanwhile
    }

    @Test fun stepsLandOnRoundFrequencies() {
        assertEquals(7000400, Stepper().step(7000370, 100, 1, now = 0))
        assertEquals(7000300, Stepper().step(7000370, 100, -1, now = 0))
        assertEquals(7000200, Stepper().step(7000370, 100, -2, now = 0))
        assertEquals(-200, Stepper().step(-130, 100, -1, now = 0))  // offsets without CAT
    }

    @Test fun knobCountsDetentsClockwise() {
        val k = KnobTurn(24)                       // 15 degrees each
        assertEquals(0, k.turn(0f, 10f))
        assertEquals(1, k.turn(10f, 20f))
        assertEquals(6, k.turn(20f, 105f))
        assertEquals(-2, k.turn(105f, 73f))
        assertEquals(1, KnobTurn(24).turn(170f, -172f))   // across the +-180 seam
        assertEquals(-1, KnobTurn(24).turn(-172f, 170f))
    }

    @Test fun knobIgnoresTremble() {
        val k = KnobTurn(24)
        k.turn(0f, 16f)
        repeat(20) { assertEquals(0, k.turn(16f, 14f)); assertEquals(0, k.turn(14f, 16f)) }
    }

    @Test fun rowIsMappedToTheVisiblePart() {
        val row = byteArrayOf(10, 20, 30, 40)           // 0..4000 Hz, 1000 Hz per point
        val out = IntArray(4)
        mapRow(row, 0, 4000, 1000, 3000, out)
        assertArrayEquals(intArrayOf(20, 20, 30, 30), out)
        mapRow(row, 0, 4000, -4000, 4000, out)
        assertArrayEquals(intArrayOf(-1, -1, 20, 40), out)  // strongest point under each pixel
        mapRow(row, 0, 4000, 5000, 6000, out)
        assertArrayEquals(intArrayOf(-1, -1, -1, -1), out)
    }

    @Test fun brightnessLiftsWeakSignalsAndNotTheNoise() {
        val weak = 80 + 10                              // 5 dB above the noise
        assertTrue(shade(weak, 80f, 0f) < 60)
        assertTrue(shade(weak, 80f, 0.5f) in 65..110)   // the middle is already brighter than it was
        assertTrue(shade(weak, 80f, 1f) > 140)
        for (b in listOf(0f, 0.5f, 1f)) assertTrue(shade(80, 80f, b) in 10..40)
        assertEquals(255, shade(255, 80f, 0f))
        assertEquals(0, shade(0, 80f, 1f))
    }

    /** Which of red, green and blue are lit. */
    private fun lit(c: Int) = listOf("r" to 16, "g" to 8, "b" to 0).filter { (c shr it.second and 0xFF) > 120 }.joinToString("") { it.first }

    @Test fun coloursRunLikeOnTheMalamute() {
        assertEquals(0xFF000000.toInt(), colour(0))
        val seen = (0..255).map { lit(colour(it)) }.fold(listOf<String>()) { all, c -> if (all.lastOrNull() == c) all else all + c }
        assertEquals(listOf("", "b", "gb", "g", "rg", "r"), seen)  // black, blue, cyan, green, yellow, red
    }

    @Test fun noiseFloorIsTheMedian() {
        assertEquals(80, median(ByteArray(101) { if (it % 10 == 0) 200.toByte() else 80 }))
    }
}
