package ua.uw5emc.malamute.ui

import android.os.SystemClock
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.update
import ua.uw5emc.malamute.*

private val Accent = Color(0xFFFFD54F)
private val Good = Color(0xFF66BB6A)
private val Bad = Color(0xFFEF5350)

/** What is wrong right now, most important first; null when all is well. */
fun problem(ui: UiState): String? {
    val r = ui.radio
    return when {
        ui.link == LinkStatus.OFF -> "Відключено від сервера"
        ui.link == LinkStatus.REPLACED -> "Підключився інший телефон. Щоб відновити зв'язок, натисніть «Підключити»"
        ui.link == LinkStatus.WRONG_VERSION -> "Різні версії застосунку й сервера, оновіть застосунок"
        ui.link != LinkStatus.CONNECTED -> "Немає зв'язку, шукаю сервер…"
        r == null -> null
        r.radio == "none" -> "Немає трансивера"
        r.radio == "mono" -> "Увімкніть IQ48/24 у меню 22. SDR → Usb Mode"
        r.cat == "busy" -> "Керування недоступне: COM-порт зайнятий іншою програмою"
        r.cat != "ok" -> "Керування недоступне: трансивер не відповідає по CAT"
        else -> ui.error
    }
}

@Composable
fun MainScreen(prefs: Prefs, service: (String) -> Unit) {
    val ui by RxState.ui.collectAsState()
    val r = ui.radio
    val control = r?.cat == "ok"
    val stepper = remember { Stepper() }
    var typing by remember { mutableStateOf(false) }
    var settings by remember { mutableStateOf(false) }

    // Remember where each band was left.
    LaunchedEffect(r?.hz, r?.mode) {
        val hz = r?.hz ?: return@LaunchedEffect
        delay(1000)
        Bands.of(hz)?.let { prefs.saveBand(it.name, hz, r.mode) }
    }
    LaunchedEffect(ui.error) {
        if (ui.error != null) {
            delay(4000)
            RxState.ui.update { it.copy(error = null) }
        }
    }

    // The knob turns faster than the radio should be retuned: only the newest target is sent.
    val targets = remember { Channel<Cmd>(Channel.CONFLATED) }
    LaunchedEffect(Unit) {
        for (c in targets) {
            RxState.send(c)
            delay(80)
        }
    }
    var step by remember { mutableIntStateOf(prefs.step) }
    var target by remember { mutableStateOf<Int?>(null) }  // shown until the radio has caught up
    LaunchedEffect(target) {
        delay(Stepper.HOLD_MS)
        target = null
    }

    fun turn(count: Int) {
        val r = RxState.ui.value.radio ?: return
        val now = SystemClock.elapsedRealtime()
        val hz = r.hz
        if (hz != null) {
            val to = stepper.step(hz, step, count, now).coerceIn(30_000, 60_000_000)
            target = to
            targets.trySend(Cmd.Tune(to))
        } else targets.trySend(Cmd.Offset(stepper.step(r.offset, step, count, now).coerceIn(-Span.EDGE, Span.EDGE), 0))
    }

    Column(Modifier.fillMaxSize().safeDrawingPadding().padding(horizontal = 8.dp), Arrangement.spacedBy(6.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Lamp("зв'язок", ui.link == LinkStatus.CONNECTED)
            Spacer(Modifier.width(14.dp))
            Lamp("CAT", control)
            Spacer(Modifier.weight(1f))
            val on = ui.link == LinkStatus.CONNECTED || ui.link == LinkStatus.SEARCHING
            TextButton({ service(if (on) RxService.ACTION_DISCONNECT else RxService.ACTION_RECONNECT) }) {
                Text(if (on) "Відключити" else "Підключити")
            }
            if (r?.tx == true) Text("TX", Modifier.background(Bad).padding(horizontal = 10.dp, vertical = 2.dp), fontWeight = FontWeight.Bold)
            TextButton({ settings = true }) { Text("⚙", fontSize = 22.sp) }
        }
        Row(verticalAlignment = Alignment.Bottom) {
            Text(
                r?.hz?.let { formatKHz(target ?: it) } ?: r?.let { "%+d Гц".format(it.offset) } ?: "—",
                Modifier.weight(1f).clickable(enabled = control) { typing = true },
                fontSize = 40.sp, fontWeight = FontWeight.Medium, maxLines = 1,
            )
            Column(horizontalAlignment = Alignment.End) {
                Text(r?.mode ?: "", color = Accent, fontSize = 18.sp)
                Text(r?.s ?: "", fontSize = 18.sp)
            }
        }
        LinearProgressIndicator(
            progress = { (((r?.dbm ?: -127) + 127) / 114f).coerceIn(0f, 1f) },
            modifier = Modifier.fillMaxWidth(), color = Good, drawStopIndicator = {},
        )
        problem(ui)?.let { Text(it, color = Bad, fontSize = 14.sp) }

        var brightness by remember { mutableFloatStateOf(prefs.brightness) }
        Panorama(r, brightness, Modifier.fillMaxWidth().weight(1f)) { offset, snap ->
            val c = r?.center
            when {
                r == null -> Unit
                c != null -> RxState.send(Cmd.Tap(c + offset, snap))
                else -> RxState.send(Cmd.Offset(offset, snap))
            }
        }
        Row(Modifier.height(32.dp), verticalAlignment = Alignment.CenterVertically) {
            Text("Яскравість", fontSize = 13.sp, color = Color.Gray)
            Slider(brightness, { brightness = it }, Modifier.weight(1f).padding(start = 10.dp).testTag("brightness"),
                onValueChangeFinished = { prefs.brightness = brightness })
        }

        Row(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f), Arrangement.spacedBy(6.dp)) {
                for ((hz, name) in listOf(1000 to "1 кГц", 100 to "100 Гц", 10 to "10 Гц"))
                    Row { Key(name, true, step == hz) { step = hz; prefs.step = hz } }
            }
            Knob(r != null, Modifier.size(150.dp)) { turn(it) }  // not ::turn: Compose would keep the first one
            Column(Modifier.weight(1f), Arrangement.spacedBy(6.dp)) {
                Row { Key("+", r != null, height = 63) { turn(1) } }
                Row { Key("−", r != null, height = 63) { turn(-1) } }
            }
        }
        Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            val current = Bands.of(r?.hz)
            for (b in Bands.ALL) Key(b.name, control, b === current) {
                val (hz, mode) = prefs.band(b.name) ?: (b.start to null)
                if (mode != null && mode != r?.mode) RxState.send(Cmd.Mode(mode))
                RxState.send(Cmd.Tune(hz))
            }
        }
        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            for (m in RxService.MODES) Key(m, r != null, m == r?.mode) { RxState.send(Cmd.Mode(m)) }
            Bandwidth(r, prefs, Modifier.weight(1.3f))
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            Button({ service(if (ui.listening) RxService.ACTION_STOP else RxService.ACTION_LISTEN) }, Modifier.width(150.dp)) {
                Text(if (ui.listening) "■ Стоп" else "▶ Слухати", fontSize = 17.sp, maxLines = 1)
            }
            var volume by remember { mutableFloatStateOf(prefs.volume) }
            Slider(volume, { volume = it; RxState.volume = it }, Modifier.weight(1f).padding(start = 14.dp),
                onValueChangeFinished = { prefs.volume = volume })
        }
        if (ui.listening) Counters(ui)
    }

    if (typing) FrequencyDialog({ typing = false }) { RxState.send(Cmd.Tune(it)); typing = false }
    if (settings) SettingsDialog(prefs, ui, { settings = false }) {
        prefs.manualAddress = it
        service(RxService.ACTION_RECONNECT)
        settings = false
    }
}

@Composable
private fun Lamp(name: String, on: Boolean) {
    Box(Modifier.size(10.dp).background(if (on) Good else Bad, CircleShape))
    Text(" $name", fontSize = 14.sp)
}

@Composable
private fun RowScope.Key(text: String, enabled: Boolean, selected: Boolean = false, height: Int = 40, onClick: () -> Unit) {
    FilledTonalButton(
        onClick, Modifier.weight(1f).height(height.dp), enabled,
        contentPadding = PaddingValues(0.dp),
        shape = MaterialTheme.shapes.small,
        colors = if (selected) ButtonDefaults.filledTonalButtonColors(containerColor = Accent, contentColor = Color.Black)
        else ButtonDefaults.filledTonalButtonColors(),
    ) { Text(text, fontSize = if (height > 40) 26.sp else 15.sp, maxLines = 1, softWrap = false) }
}

@Composable
private fun Bandwidth(r: RadioState?, prefs: Prefs, modifier: Modifier) {
    var open by remember { mutableStateOf(false) }
    Box(modifier) {
        OutlinedButton({ open = true }, Modifier.fillMaxWidth().height(40.dp), r != null, contentPadding = PaddingValues(0.dp), shape = MaterialTheme.shapes.small) {
            Text(if (r == null) "смуга" else "${r.bw} Гц ▾", maxLines = 1)
        }
        DropdownMenu(open, { open = false }) {
            val list = if (r?.mode == "CW") listOf(100, 250, 500, 1000) else listOf(1800, 2100, 2400, 2700, 3000)
            for (hz in list) DropdownMenuItem({ Text("$hz Гц") }, {
                open = false
                r?.let {
                    prefs.setBw(it.mode, hz)
                    RxState.send(Cmd.Bw(it.mode, hz))
                }
            })
        }
    }
}

@Composable
private fun Counters(ui: UiState) {
    var now by remember { mutableLongStateOf(SystemClock.elapsedRealtime()) }
    LaunchedEffect(Unit) { while (true) { now = SystemClock.elapsedRealtime(); delay(1000) } }
    val s = (now - ui.startedAt).coerceAtLeast(0) / 1000
    Text(
        "%d:%02d   провали: %d   обриви: %d   запас: %d мс".format(s / 60, s % 60, ui.drops, ui.linkLosses, ui.delayMs),
        Modifier.fillMaxWidth(), fontSize = 12.sp, color = Color.Gray, textAlign = TextAlign.Center,
    )
}

@Composable
private fun FrequencyDialog(onClose: () -> Unit, onSet: (Int) -> Unit) {
    var text by remember { mutableStateOf("") }
    val hz = parseFreq(text)
    AlertDialog(
        onDismissRequest = onClose,
        title = { Text("Частота") },
        text = {
            Column {
                OutlinedTextField(text, { text = it }, singleLine = true,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal))
                Text(hz?.let { "${formatKHz(it)} кГц" } ?: "14.025 = МГц, 14025.5 = кГц", Modifier.padding(top = 8.dp))
            }
        },
        confirmButton = { TextButton({ hz?.let(onSet) }, enabled = hz != null) { Text("Налаштувати") } },
        dismissButton = { TextButton(onClose) { Text("Скасувати") } },
    )
}

@Composable
private fun SettingsDialog(prefs: Prefs, ui: UiState, onClose: () -> Unit, onConnect: (String?) -> Unit) {
    var text by remember { mutableStateOf(prefs.manualAddress ?: "") }
    val address = normalizeAddress(text)
    val ok = text.isBlank() || address != null
    AlertDialog(
        onDismissRequest = onClose,
        title = { Text("Сервер") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(if (ui.link == LinkStatus.CONNECTED) "Підключено: ${ui.address}" else "Немає зв'язку")
                OutlinedTextField(text, { text = it }, singleLine = true, isError = !ok,
                    label = { Text("Адреса (порожньо = знайти)") })
            }
        },
        confirmButton = { TextButton({ onConnect(address) }, enabled = ok) { Text("Підключитися") } },
        dismissButton = { TextButton(onClose) { Text("Закрити") } },
    )
}
