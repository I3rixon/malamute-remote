package ua.uw5emc.malamute

import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString

enum class LinkStatus { OFF, SEARCHING, CONNECTED, REPLACED, WRONG_VERSION }

/** Where the server may be, host:port. */
interface Addresses {
    val manualAddress: String?  // typed by the user; null = find automatically
    var lastAddress: String?
}

/** One WebSocket to the server; finds it and reconnects until [close]. */
class Link(
    private val scope: CoroutineScope,
    private val addresses: Addresses,
    private val greeting: () -> List<Cmd>,
    onStatus: (LinkStatus, String?) -> Unit,
    onMsg: (Msg) -> Unit,
) {
    @Volatile private var closed = false
    private val onStatus = { s: LinkStatus, a: String? -> if (!closed) onStatus(s, a) }
    private val onMsg = { m: Msg -> if (!closed) onMsg(m) }

    private val client = OkHttpClient.Builder()
        .connectTimeout(3, TimeUnit.SECONDS)
        .pingInterval(5, TimeUnit.SECONDS)
        .build()

    @Volatile private var ws: WebSocket? = null

    fun open() {
        scope.launch(Dispatchers.IO) {
            while (isActive) {
                onStatus(LinkStatus.SEARCHING, null)
                val address = addresses.manualAddress ?: Discovery.find() ?: addresses.lastAddress
                val code = if (address == null) null else session(address)
                if (code == 4001) return@launch onStatus(LinkStatus.REPLACED, address)
                if (code == 4002) return@launch onStatus(LinkStatus.WRONG_VERSION, address)
                delay(2000)
            }
        }
    }

    fun send(cmd: Cmd) {
        ws?.send(cmd.json)
    }

    /** Nothing is reported after this. */
    fun close() {
        closed = true
        ws?.close(1000, null)
        client.dispatcher.executorService.shutdown()
    }

    /** Runs one connection to its end; returns the close code or null. */
    private suspend fun session(address: String): Int? {
        val request = try {
            Request.Builder().url("ws://$address/").build()
        } catch (_: IllegalArgumentException) {
            return null
        }
        val done = CompletableDeferred<Int?>()
        val socket = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                ws = webSocket
                greeting().forEach { webSocket.send(it.json) }
                addresses.lastAddress = address
                onStatus(LinkStatus.CONNECTED, address)
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                Protocol.parse(text)?.let(onMsg)
            }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                Protocol.parse(bytes.toByteArray())?.let(onMsg)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
                done.complete(code)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                done.complete(null)
            }
        })
        try {
            return done.await()
        } finally {
            ws = null
            socket.cancel()
        }
    }
}
