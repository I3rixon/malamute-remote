package ua.uw5emc.malamute.ui

import android.graphics.Bitmap
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.FilterQuality
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import ua.uw5emc.malamute.Cmd
import ua.uw5emc.malamute.RadioState
import ua.uw5emc.malamute.RxState

private const val ROWS = 300          // 30 s at 10 rows per second
private const val SPECTRUM_PART = 0.3f

/** Rows keep their absolute frequency, so old traces stay in place after retuning. */
private class Row(val lo: Int, val hi: Int, val data: ByteArray)

private class History {
    private val rows = ArrayDeque<Row>()
    private var floor = 60f

    fun add(row: Row) {
        floor += (median(row.data) - floor) * if (rows.isEmpty()) 1f else 0.05f
        rows.addFirst(row)
        if (rows.size > ROWS) rows.removeLast()
    }

    fun picture(lo: Int, hi: Int, columns: Int, brightness: Float): Picture {
        val pixels = IntArray(columns * ROWS) { PALETTE[0] }
        val line = IntArray(columns)
        val colours = IntArray(256) { PALETTE[shade(it, floor, brightness)] }
        var top = IntArray(0)
        rows.forEachIndexed { y, r ->
            mapRow(r.data, r.lo, r.hi, lo, hi, line)
            if (y == 0) top = line.copyOf()
            for (x in 0 until columns) {
                if (line[x] >= 0) pixels[y * columns + x] = colours[line[x]]
            }
        }
        return Picture(Bitmap.createBitmap(pixels, columns, ROWS, Bitmap.Config.ARGB_8888), top, floor.toInt() - 6)
    }
}

private class Picture(val image: Bitmap, val spectrum: IntArray, val base: Int)

private val PALETTE = IntArray(256) { colour(it) }

/** The spectrum is filled by height: blue noise at the bottom, red tips of strong signals. */
private val FILL = arrayOf(0f to 43, 0.12f to 85, 0.25f to 128, 0.37f to 170, 0.55f to 213, 0.72f to 255)
    .map { (level, v) -> level to Color(colour(v)) }.toTypedArray()

private fun passband(mode: String, bw: Int): IntRange = when (mode) {
    "USB" -> 300..300 + bw
    "LSB" -> -300 - bw..-300
    else -> -bw / 2..bw / 2
}

/** Spectrum over waterfall. Tap tunes, pinch zooms, drag moves the view. [onTap]: Hz from the centre, snap zone. */
@Composable
fun Panorama(radio: RadioState?, brightness: Float, modifier: Modifier, onTap: (Int, Int) -> Unit) {
    var span by remember { mutableStateOf(Span.FULL) }
    var size by remember { mutableStateOf(IntSize.Zero) }
    var picture by remember { mutableStateOf<Picture?>(null) }
    val history = remember { History() }
    val center by rememberUpdatedState(radio?.center ?: 0)
    val tap by rememberUpdatedState(onTap)
    val light by rememberUpdatedState(brightness)
    val metrics = LocalContext.current.resources.displayMetrics
    val columns = size.width.coerceAtMost(1024)

    LaunchedEffect(radio?.center) { span = recenter(span, radio?.offset ?: 0) }

    // Ask the server for the visible part only.
    LaunchedEffect(span, columns) {
        if (columns == 0) return@LaunchedEffect
        delay(80)
        RxState.look(Cmd.View(true, span.lo, span.hi, columns))
    }

    LaunchedEffect(columns) {
        if (columns == 0) return@LaunchedEffect
        RxState.spectrum.collect { m ->
            val c = center
            val s = span
            val l = light
            picture = withContext(Dispatchers.Default) {
                history.add(Row(m.center + m.data.lo, m.center + m.data.hi, m.data.row))
                history.picture(c + s.lo, c + s.hi, columns, l)
            }
        }
    }

    val measurer = rememberTextMeasurer()
    val label = TextStyle(color = Color(0xFFB0BEC5), fontSize = 11.sp)
    Canvas(
        modifier
            .testTag("panorama")
            .onSizeChanged { size = it }
            .pointerInput(Unit) {
                detectTransformGestures { centroid, drag, factor, _ ->
                    val w = this.size.width.toFloat()
                    val zoomed = if (factor == 1f) span else zoom(span, factor, xToHz(centroid.x, w, span))
                    span = pan(zoomed, (-drag.x / w * zoomed.width).toInt())
                }
            }
            .pointerInput(Unit) {
                detectTapGestures { p ->
                    val w = this.size.width.toFloat()
                    tap(xToHz(p.x, w, span), snapHz(span, w, metrics.xdpi / 25.4f))
                }
            }
    ) {
        val w = this.size.width
        val split = this.size.height * SPECTRUM_PART
        val scale = 18.sp.toPx()
        drawRect(Color.Black)

        if (radio != null) {  // passband and listening point
            val band = passband(radio.mode, radio.bw)
            val a = hzToX(radio.offset + band.first, w, span)
            val b = hzToX(radio.offset + band.last, w, span)
            drawRect(Color(0x33FFFFFF), Offset(a, 0f), Size((b - a).coerceAtLeast(2f), split))
        }

        picture?.let { pic ->
            val n = pic.spectrum.size
            if (n > 1) {
                val path = Path()
                for (x in 0 until n) {
                    val level = ((pic.spectrum[x] - pic.base) / 110f).coerceIn(0f, 1f)
                    val y = split - 2 - level * (split - 4)
                    if (x == 0) path.moveTo(0f, y) else path.lineTo(x * w / (n - 1), y)
                }
                val area = Path().apply {
                    addPath(path)
                    lineTo(w, split)
                    lineTo(0f, split)
                    close()
                }
                drawPath(area, Brush.verticalGradient(*FILL, startY = split, endY = 0f))
                drawPath(path, Color(0x80FFFFFF), style = Stroke(0.5f * density))
            }
            drawImage(
                pic.image.asImageBitmap(),
                dstOffset = IntOffset(0, (split + scale).toInt()),
                dstSize = IntSize(w.toInt(), (this.size.height - split - scale).toInt()),
                filterQuality = FilterQuality.Low,
            )
        }

        // frequency scale
        val step = listOf(200, 500, 1000, 2000, 5000, 10000).first { span.width / it <= 6 }
        var f = Math.floorDiv(center + span.lo, step) * step + step
        while (f < center + span.hi) {
            val x = hzToX(f - center, w, span)
            drawLine(Color(0x33FFFFFF), Offset(x, 0f), Offset(x, split))
            val khz = f / 1000.0
            val text = measurer.measure(if (step < 1000) "%.1f".format(khz) else "%.0f".format(khz), label)
            val left = x - text.size.width / 2
            if (left >= 0 && left + text.size.width <= w) drawText(text, topLeft = Offset(left, split + 1))
            f += step
        }

        if (radio != null) {
            val x = hzToX(radio.offset, w, span)
            drawLine(Color.White, Offset(x, 0f), Offset(x, this.size.height), 1.2f * density)
        }
    }
}
