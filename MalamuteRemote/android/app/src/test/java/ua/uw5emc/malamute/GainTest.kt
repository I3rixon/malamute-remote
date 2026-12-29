package ua.uw5emc.malamute

import org.junit.Assert.assertEquals
import org.junit.Test

class GainTest {
    @Test fun volumeOnlyWithFocusAndWithoutTx() {
        assertEquals(0.7f, gainFor(focus = true, tx = false, volume = 0.7f), 0f)
        assertEquals(0f, gainFor(focus = false, tx = false, volume = 0.7f), 0f)
        assertEquals(0f, gainFor(focus = true, tx = true, volume = 0.7f), 0f)
        assertEquals(0f, gainFor(focus = false, tx = true, volume = 0.7f), 0f)
        assertEquals(1f, gainFor(focus = true, tx = false, volume = 3f), 0f)
        assertEquals(0f, gainFor(focus = true, tx = false, volume = -1f), 0f)
    }
}
