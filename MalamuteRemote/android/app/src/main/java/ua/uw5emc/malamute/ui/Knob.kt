package ua.uw5emc.malamute.ui

import android.view.HapticFeedbackConstants
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.input.pointer.positionChanged
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.platform.testTag
import kotlin.math.atan2

private const val DETENTS = 24  // per turn

/** Round tuning knob: drag around it. [onTurn] gets detents, clockwise is up. */
@Composable
fun Knob(enabled: Boolean, modifier: Modifier, onTurn: (Int) -> Unit) {
    val view = LocalView.current
    val report by rememberUpdatedState(onTurn)
    var angle by remember { mutableFloatStateOf(-90f) }
    Canvas(modifier.testTag("knob").pointerInput(enabled) {
        if (!enabled) return@pointerInput
        fun angleOf(p: Offset): Float? {
            val v = p - Offset(size.width / 2f, size.height / 2f)
            if (v.getDistance() < size.width * 0.08f) return null  // no direction near the centre
            return Math.toDegrees(atan2(v.y, v.x).toDouble()).toFloat()
        }
        awaitEachGesture {
            val down = awaitFirstDown()
            down.consume()
            val turn = KnobTurn(DETENTS)
            var last = angleOf(down.position)
            while (true) {
                val p = awaitPointerEvent().changes.firstOrNull { it.id == down.id } ?: break
                if (!p.pressed) break
                if (!p.positionChanged()) continue
                p.consume()
                val now = angleOf(p.position)
                val before = last
                last = now
                if (now == null || before == null) continue
                val n = turn.turn(before, now)
                angle += now - before
                if (n != 0) {
                    view.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    report(n)
                }
            }
        }
    }) {
        val r = size.minDimension / 2
        val ink = if (enabled) Color(0xFFFFD54F) else Color(0xFF555555)
        rotate(angle) {
            for (k in 0 until DETENTS) rotate(k * 360f / DETENTS) {
                drawLine(Color(0xFF7A7586), center + Offset(r * 0.90f, 0f), center + Offset(r * 0.99f, 0f), r * 0.03f)
            }
        }
        drawCircle(Brush.verticalGradient(listOf(Color(0xFF5A5468), Color(0xFF2A2633))), r * 0.86f)
        drawCircle(Color(0xFF8E889C), r * 0.86f, style = Stroke(r * 0.02f))
        rotate(angle) { drawCircle(ink, r * 0.12f, center + Offset(r * 0.6f, 0f)) }
    }
}
