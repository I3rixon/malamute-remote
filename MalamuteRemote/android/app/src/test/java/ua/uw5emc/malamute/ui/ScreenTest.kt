package ua.uw5emc.malamute.ui

import android.graphics.Bitmap
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.darkColorScheme
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.v2.createComposeRule
import androidx.test.core.app.ApplicationProvider
import java.io.File
import kotlin.random.Random
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import ua.uw5emc.malamute.*

/** The screen on a Galaxy S8+ (Android 9), drawn on the PC. Pictures go to the build folder. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [28], qualifiers = "w411dp-h846dp-420dpi")
class ScreenTest {
    @get:Rule val rule = createComposeRule()
    private val sent = mutableListOf<String>()
    private val radio = RadioState(47992, "ok", "ok", 14025000, 0, "CW", 500, -79, "S8", false)

    @Before fun start() {
        RxState.sender = { sent += it.json }
        RxState.ui.value = UiState()  // as on the phone: the screen opens before the radio answers
        rule.setContent {
            MaterialTheme(colorScheme = darkColorScheme()) {
                Surface { MainScreen(Prefs(ApplicationProvider.getApplicationContext())) { sent += "service $it" } }
            }
        }
        rule.waitForIdle()
        RxState.ui.value = UiState(LinkStatus.CONNECTED, "192.168.1.109:8073", radio, listening = true)
        rule.waitForIdle()
    }

    @After fun clean() { RxState.sender = null; RxState.ui.value = UiState() }

    private fun rows(n: Int) {
        val rnd = Random(1)
        repeat(n) { k ->
            val row = ByteArray(1024) { (70 + rnd.nextInt(14)).toByte() }
            for ((x, len) in listOf(512 to 3, 700 to 5, 200 to 7)) if (k / len % 3 != 0) row[x] = 150.toByte()
            RxState.spectrum.tryEmit(PanoramaRow(14025000, Msg.Spectrum(-24000, 24000, row)))
            rule.waitForIdle()
        }
        Thread.sleep(300)
        rule.waitForIdle()
    }

    private fun shot(name: String): Bitmap {
        val b = rule.onRoot().captureToImage().asAndroidBitmap()
        val dir = File(System.getenv("LOCALAPPDATA") ?: ".", "MalamuteRemoteBuild/screens").apply { mkdirs() }
        File(dir, "$name.png").outputStream().use { b.compress(Bitmap.CompressFormat.PNG, 100, it) }
        return b
    }

    @Test fun mainScreen() {
        rows(120)
        shot("main")
        for (t in listOf("14 025.00", "S8", "−", "+", "10 Гц", "1 кГц", "Відключити", "160", "10", "LSB", "USB", "500 Гц ▾", "■ Стоп"))
            rule.onNodeWithText(t).assertIsDisplayed()
        rule.onAllNodesWithText("CW").assertCountEquals(2)  // the readout and the button
    }

    @Test fun buttonsSendCommands() {
        rule.onNodeWithText("100 Гц").performClick()
        repeat(2) { rule.onNodeWithText("+").performClick() }
        rule.mainClock.advanceTimeBy(300)
        rule.waitForIdle()
        assertEquals(Cmd.Tune(14025200).json, sent.last { "tune" in it })
        rule.onNodeWithText("14 025.20").assertIsDisplayed()  // shown before the radio answers
        rule.onNodeWithText("40").performClick()
        assertEquals(Cmd.Tune(7030000).json, sent.last())
        rule.onNodeWithText("USB").performClick()
        assertEquals(Cmd.Mode("USB").json, sent.last())
        rule.onNodeWithText("■ Стоп").performClick()
        assertEquals("service stop", sent.last())
    }

    @Test fun knobTunes() {
        rule.onNodeWithText("10 Гц").performClick()
        rule.onNodeWithTag("knob").performTouchInput {
            fun at(deg: Int): androidx.compose.ui.geometry.Offset {
                val a = Math.toRadians(deg.toDouble())
                return center + androidx.compose.ui.geometry.Offset((width * 0.35 * Math.cos(a)).toFloat(), (width * 0.35 * Math.sin(a)).toFloat())
            }
            down(at(0))
            for (d in 5..95 step 5) moveTo(at(d))  // a quarter turn clockwise
            up()
        }
        rule.mainClock.advanceTimeBy(300)
        rule.waitForIdle()
        assertEquals(Cmd.Tune(14025060).json, sent.last { "tune" in it })
        shot("knob")
    }

    @Test fun disconnectAndConnect() {
        rule.onNodeWithText("Відключити").performClick()
        assertEquals("service disconnect", sent.last())
        RxState.ui.value = UiState(LinkStatus.OFF)
        rule.waitForIdle()
        shot("off")
        rule.onNodeWithText("Відключено від сервера").assertIsDisplayed()
        rule.onNodeWithText("Підключити").performClick()
        assertEquals("service reconnect", sent.last())
    }

    @Test fun tapOnTheWaterfallTunes() {
        rule.onNodeWithTag("panorama").performTouchInput { click(androidx.compose.ui.geometry.Offset(width * 0.75f, height * 0.7f)) }
        rule.mainClock.advanceTimeBy(1000)
        rule.waitForIdle()
        val tap = sent.last { "tap" in it }
        assertTrue(tap, Regex(""""hz":(\d+)""").find(tap)!!.groupValues[1].toInt() in 14036900..14037100)
    }

    @Test fun pinchAsksForANarrowerPart() {
        rule.onNodeWithTag("panorama").performTouchInput {
            pinch(center - androidx.compose.ui.geometry.Offset(60f, 0f), center - androidx.compose.ui.geometry.Offset(400f, 0f),
                center + androidx.compose.ui.geometry.Offset(60f, 0f), center + androidx.compose.ui.geometry.Offset(400f, 0f))
        }
        rule.mainClock.advanceTimeBy(300)  // the request follows the fingers with a short delay
        rule.waitForIdle()
        RxState.show(true)
        val v = RxState.currentView().json
        val (lo, hi) = Regex(""""lo":(-?\d+),"hi":(-?\d+)""").find(v)!!.destructured
        assertTrue(v, hi.toInt() - lo.toInt() < 24000)
        rows(40)
        shot("zoomed")
    }

    @Test fun brightnessShowsWeakSignals() {
        fun weakSignal(): Int {
            val rnd = Random(1)
            repeat(40) {
                val row = ByteArray(1024) { (74 + rnd.nextInt(8)).toByte() }
                for (x in 298..302) row[x] = 88  // 5 dB above the noise
                RxState.spectrum.tryEmit(PanoramaRow(14025000, Msg.Spectrum(-24000, 24000, row)))
                rule.waitForIdle()
            }
            Thread.sleep(300)
            rule.waitForIdle()
            val b = rule.onNodeWithTag("panorama").captureToImage().asAndroidBitmap()
            val c = b.getPixel(b.width * 300 / 1024, b.height * 4 / 10)
            return android.graphics.Color.green(c)
        }
        val slider = rule.onNodeWithTag("brightness")
        slider.performSemanticsAction(androidx.compose.ui.semantics.SemanticsActions.SetProgress) { it(0f) }
        val dark = weakSignal()
        slider.performSemanticsAction(androidx.compose.ui.semantics.SemanticsActions.SetProgress) { it(1f) }
        val bright = weakSignal()
        shot("bright")
        assertTrue("$dark -> $bright", bright > dark + 80)
        assertEquals(1f, Prefs(ApplicationProvider.getApplicationContext()).brightness, 0.01f)
    }

    @Test fun spectrumIsFilledWithColoursOfTheMalamute() {
        repeat(20) {
            val row = ByteArray(1024) { 74 }
            for (x in 700..720) row[x] = 150.toByte()  // 38 dB above the noise
            RxState.spectrum.tryEmit(PanoramaRow(14025000, Msg.Spectrum(-24000, 24000, row)))
            rule.waitForIdle()
        }
        Thread.sleep(300)
        rule.waitForIdle()
        val b = rule.onNodeWithTag("panorama").captureToImage().asAndroidBitmap()
        fun at(level: Float): String {  // in the middle of the signal, height as a part of the spectrum
            val c = b.getPixel(b.width * 710 / 1024, (b.height * 0.3f * (1 - level)).toInt())
            return listOf("r" to 16, "g" to 8, "b" to 0).filter { (c shr it.second and 0xFF) > 120 }.joinToString("") { it.first }
        }
        assertEquals(listOf("b", "g", "r", ""), listOf(0.05f, 0.37f, 0.71f, 0.9f).map { at(it) })
    }

    @Test fun troubleIsShown() {
        RxState.ui.value = UiState(LinkStatus.CONNECTED, "x", radio.copy(cat = "busy", center = null, offset = -1500, tx = true))
        rule.waitForIdle()
        shot("busy")
        rule.onNodeWithText("Керування недоступне: COM-порт зайнятий іншою програмою").assertIsDisplayed()
        rule.onNodeWithText("-1500 Гц").assertIsDisplayed()
        rule.onNodeWithText("20").assertIsNotEnabled()
    }
}
