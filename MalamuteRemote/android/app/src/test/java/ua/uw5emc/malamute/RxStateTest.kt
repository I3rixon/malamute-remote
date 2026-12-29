package ua.uw5emc.malamute

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import ua.uw5emc.malamute.ui.problem

class RxStateTest {
    private val sent = mutableListOf<String>()
    private val radio = RadioState(47992, "ok", "ok", 14025000, 0, "CW", 500, -90, "S6", false)
    private val good = UiState(LinkStatus.CONNECTED, "x", radio)

    @After fun clean() { RxState.sender = null }

    @Test fun spectrumIsAskedOnlyWhileTheAppIsSeen() {
        RxState.sender = { sent += it.json }
        val v = Cmd.View(true, -100, 100, 50)
        RxState.show(false)
        sent.clear()
        RxState.look(v)
        assertEquals(emptyList<String>(), sent)
        assertEquals("""{"t":"view","on":false,"lo":-1,"hi":1,"n":1}""", RxState.currentView().json)
        RxState.show(true)
        assertEquals(listOf(v.json), sent)
        assertEquals(v, RxState.currentView())
        RxState.show(false)
        RxState.show(true)  // back from another app: asked again
        assertEquals(v.json, sent.last())
    }

    @Test fun frequencyText() {
        assertEquals("14 025.30", formatKHz(14025300))
        assertEquals("7 000.01", formatKHz(7000019))
        assertEquals("137.50", formatKHz(137500))
    }

    @Test fun addresses() {
        assertEquals("192.168.1.109:8073", normalizeAddress(" 192.168.1.109 "))
        assertEquals("pc:9000", normalizeAddress("pc:9000"))
        for (t in listOf("", "a b", "x:0", "x:99999", "x:y", "http://x/")) assertNull(t, normalizeAddress(t))
    }

    @Test fun problemsAreExplained() {
        assertNull(problem(good))
        fun p(r: RadioState) = problem(good.copy(radio = r))!!
        assertEquals("Нет трансивера", p(radio.copy(radio = "none", cat = "none")))
        assert("Usb Mode" in p(radio.copy(radio = "mono")))
        assert("COM-порт занят" in p(radio.copy(cat = "busy")))
        assert("Нет связи" in problem(UiState())!!)
        assertEquals("Отключено от сервера", problem(UiState(LinkStatus.OFF)))
        assert("другой телефон" in problem(UiState(LinkStatus.REPLACED))!!)
        assertEquals("ошибка", problem(good.copy(error = "ошибка")))
    }
}
