package ua.uw5emc.malamute

import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow

data class UiState(
    val link: LinkStatus = LinkStatus.SEARCHING,
    val address: String? = null,
    val radio: RadioState? = null,
    val listening: Boolean = false,
    val startedAt: Long = 0,     // elapsedRealtime when listening began
    val drops: Int = 0,          // sound interruptions since then
    val linkLosses: Int = 0,
    val delayMs: Int = 0,        // sound kept ready against Wi-Fi delays
    val error: String? = null,
)

/** A spectrum row with the centre frequency it was received on (0 without CAT). */
class PanoramaRow(val center: Int, val data: Msg.Spectrum)

/** Shared between the service (writes) and the screen (reads, sends commands). */
object RxState {
    val ui = MutableStateFlow(UiState())
    val spectrum = MutableSharedFlow<PanoramaRow>(extraBufferCapacity = 8, onBufferOverflow = BufferOverflow.DROP_OLDEST)

    private var view: Cmd.View? = null
    private var visible = false
    @Volatile var volume = 1f
    @Volatile var sender: ((Cmd) -> Unit)? = null

    fun send(cmd: Cmd) {
        sender?.invoke(cmd)
    }

    /** The part of the panorama on the screen. The server sends it only while the app is seen. */
    @Synchronized fun look(v: Cmd.View) {
        view = v
        if (visible) send(v)
    }

    @Synchronized fun show(on: Boolean) {
        visible = on
        if (on) view?.let(::send) else send(NO_VIEW)
    }

    /** What to ask for after a reconnect. */
    @Synchronized fun currentView(): Cmd.View = view?.takeIf { visible } ?: NO_VIEW

    private val NO_VIEW = Cmd.View(false, -1, 1, 1)
}

/** 14025300 -> "14 025.30" (kHz). */
fun formatKHz(hz: Int): String {
    val khz = hz / 1000
    val head = if (khz >= 1000) "${khz / 1000} ${(khz % 1000).toString().padStart(3, '0')}" else "$khz"
    return head + "." + (hz % 1000 / 10).toString().padStart(2, '0')
}
