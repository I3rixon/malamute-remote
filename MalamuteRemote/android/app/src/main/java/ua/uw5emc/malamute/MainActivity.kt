package ua.uw5emc.malamute

import android.Manifest
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.darkColorScheme
import androidx.compose.ui.Modifier
import ua.uw5emc.malamute.ui.MainScreen

class MainActivity : ComponentActivity() {
    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) = Unit
        override fun onServiceDisconnected(name: ComponentName) = Unit
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= 33) requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 0)
        val prefs = Prefs(this)
        setContent {
            MaterialTheme(colorScheme = darkColorScheme()) {
                Surface(Modifier.fillMaxSize()) { MainScreen(prefs, ::service) }
            }
        }
    }

    override fun onStart() {
        super.onStart()
        RxState.show(true)
        bindService(Intent(this, RxService::class.java), connection, Context.BIND_AUTO_CREATE)
    }

    override fun onStop() {
        RxState.show(false)
        unbindService(connection)
        super.onStop()
    }

    private fun service(action: String) {
        val i = Intent(this, RxService::class.java).setAction(action)
        if (action == RxService.ACTION_LISTEN) startForegroundService(i) else startService(i)
    }
}
