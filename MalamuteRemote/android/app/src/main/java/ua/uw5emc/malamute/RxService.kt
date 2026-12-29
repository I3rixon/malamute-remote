package ua.uw5emc.malamute

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.net.wifi.WifiManager
import android.os.Binder
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.Process
import android.os.SystemClock
import kotlin.concurrent.thread
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.update

/**
 * Holds the connection while the screen is open (bound) and plays sound as a
 * foreground service while listening (started), also with the screen off.
 */
class RxService : Service() {
    private lateinit var prefs: Prefs
    private var link: Link? = null
    private var scope = CoroutineScope(SupervisorJob())
    private val jitter = JitterBuffer(IN_RATE, OUT_RATE)
    private var player: Thread? = null
    private var shown = ""

    private lateinit var audio: AudioManager
    private lateinit var focusRequest: AudioFocusRequest
    @Volatile private var focus = false
    @Volatile private var playing = false

    private lateinit var wake: PowerManager.WakeLock
    private lateinit var wifi: WifiManager.WifiLock

    private val unplugged = object : BroadcastReceiver() {
        override fun onReceive(c: Context, i: Intent) = stopListening()
    }

    override fun onBind(intent: Intent): IBinder = Binder()

    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        RxState.volume = prefs.volume
        audio = getSystemService(AudioManager::class.java)
        focusRequest = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
            .setAudioAttributes(ATTRIBUTES)
            .setAcceptsDelayedFocusGain(true)
            .setWillPauseWhenDucked(true)
            .setOnAudioFocusChangeListener {
                focus = it == AudioManager.AUDIOFOCUS_GAIN
                if (it == AudioManager.AUDIOFOCUS_LOSS) stopListening()  // another player took over
            }.build()
        wake = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "malamute:rx")
        @Suppress("DEPRECATION")
        wifi = applicationContext.getSystemService(WifiManager::class.java)
            .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "malamute:rx")
        getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "Приймання", NotificationManager.IMPORTANCE_LOW)
        )
        connect()
    }

    private fun connect() {
        if (prefs.off) return onStatus(LinkStatus.OFF, null)
        val l = Link(scope, prefs, ::greeting, ::onStatus, ::onMsg)
        link = l
        RxState.sender = l::send
        l.open()
    }

    private fun disconnect() {
        RxState.sender = null
        link?.close()
        link = null
        scope.cancel()
        scope = CoroutineScope(SupervisorJob())
    }

    private fun reconnect() {
        prefs.off = false
        disconnect()
        connect()
    }

    private fun greeting(): List<Cmd> =
        listOf(Cmd.Hello) + MODES.map { Cmd.Bw(it, prefs.bw(it)) } +
            Cmd.Listen(playing) + RxState.currentView()

    private fun onStatus(status: LinkStatus, address: String?) {
        RxState.ui.update {
            val lost = it.link == LinkStatus.CONNECTED && status != LinkStatus.CONNECTED
            it.copy(
                link = status, address = address,
                radio = if (status == LinkStatus.CONNECTED) it.radio else null,
                linkLosses = it.linkLosses + if (lost && it.listening) 1 else 0,
            )
        }
        updateNotification()
    }

    private fun onMsg(m: Msg) {
        when (m) {
            is Msg.Audio -> if (playing) jitter.write(m.samples)
            is Msg.Spectrum -> RxState.spectrum.tryEmit(PanoramaRow(RxState.ui.value.radio?.center ?: 0, m))
            is Msg.Error -> RxState.ui.update { it.copy(error = m.text) }
            is Msg.State -> {
                RxState.ui.update { it.copy(radio = m.state) }
                updateNotification()
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_LISTEN -> {
                if (link == null) reconnect()
                startListening()
            }
            ACTION_DISCONNECT -> {
                stopListening()
                prefs.off = true
                disconnect()
                onStatus(LinkStatus.OFF, null)
            }
            ACTION_STOP -> stopListening()
            ACTION_RECONNECT -> {
                reconnect()
                if (!playing) stopSelf()
            }
        }
        return START_NOT_STICKY
    }

    @SuppressLint("WakelockTimeout")
    private fun startListening() {
        shown = title()
        if (Build.VERSION.SDK_INT >= 29)
            startForeground(1, notification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        else
            startForeground(1, notification())
        if (playing) return
        focus = audio.requestAudioFocus(focusRequest) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
        playing = true
        wake.acquire()
        wifi.acquire()
        registerReceiver(unplugged, IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY))
        jitter.clear()
        val base = jitter.underruns
        RxState.ui.update {
            it.copy(listening = true, startedAt = SystemClock.elapsedRealtime(), drops = 0, linkLosses = 0)
        }
        link?.send(Cmd.Listen(true))
        player = thread(name = "player") { play(base) }
    }

    private fun play(base: Int) {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
        val format = AudioFormat.Builder().setSampleRate(OUT_RATE)
            .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).setEncoding(AudioFormat.ENCODING_PCM_16BIT).build()
        val size = AudioTrack.getMinBufferSize(OUT_RATE, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val track = AudioTrack.Builder().setAudioAttributes(ATTRIBUTES).setAudioFormat(format)
            .setBufferSizeInBytes(size * 2).build()
        val chunk = ShortArray(OUT_RATE / 100)
        try {
            track.play()
            while (playing) {
                jitter.read(chunk)
                val tx = RxState.ui.value.radio?.tx == true
                track.setVolume(gainFor(focus, tx, RxState.volume))
                if (track.write(chunk, 0, chunk.size) < 0) break
                val drops = jitter.underruns - base
                val delay = jitter.targetMs
                val u = RxState.ui.value
                if (drops != u.drops || delay != u.delayMs) RxState.ui.update { it.copy(drops = drops, delayMs = delay) }
            }
        } finally {
            track.release()
        }
    }

    private fun stopListening() {
        if (playing) {
            playing = false
            link?.send(Cmd.Listen(false))
            player?.join(500)
            audio.abandonAudioFocusRequest(focusRequest)
            unregisterReceiver(unplugged)
            wake.release()
            wifi.release()
            RxState.ui.update { it.copy(listening = false) }
        }
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        stopListening()
        disconnect()
        scope.cancel()
        RxState.ui.value = UiState()
        super.onDestroy()
    }

    // ---------- notification ----------

    private fun title(): String {
        val u = RxState.ui.value
        val r = u.radio
        return when {
            u.link != LinkStatus.CONNECTED -> "Немає зв'язку"
            r == null || r.radio == "none" -> "Немає трансивера"
            r.hz != null -> "${formatKHz(r.hz!!)} ${r.mode}"
            else -> r.mode
        }
    }

    private fun updateNotification() {
        val t = title()
        if (playing && t != shown) {
            shown = t
            getSystemService(NotificationManager::class.java).notify(1, notification())
        }
    }

    private fun notification(): Notification {
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val stop = PendingIntent.getService(
            this, 1, Intent(this, RxService::class.java).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE
        )
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_wave)
            .setContentTitle(shown)
            .setContentText("Malamute")
            .setContentIntent(open)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setVisibility(Notification.VISIBILITY_PUBLIC)
            .addAction(Notification.Action.Builder(null, "Стоп", stop).build())
            .setStyle(Notification.MediaStyle().setShowActionsInCompactView(0))
            .build()
    }

    companion object {
        const val ACTION_LISTEN = "listen"
        const val ACTION_STOP = "stop"
        const val ACTION_DISCONNECT = "disconnect"
        const val ACTION_RECONNECT = "reconnect"
        val MODES = listOf("CW", "LSB", "USB")
        private const val CHANNEL = "rx"
        private const val IN_RATE = 47992
        private const val OUT_RATE = 48000
        private val ATTRIBUTES = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build()
    }
}
