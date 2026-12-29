package ua.uw5emc.malamute

import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.NetworkInterface

/** Asks the home network for the server. Blocking, about a second. */
object Discovery {
    fun find(): String? = try {
        DatagramSocket().use { s ->
            s.broadcast = true
            s.soTimeout = 350
            val ask = "MALAMUTE?".toByteArray()
            val targets = NetworkInterface.getNetworkInterfaces().asSequence()
                .filter { it.isUp && !it.isLoopback }
                .flatMap { it.interfaceAddresses }
                .mapNotNull { it.broadcast }.toSet() + InetAddress.getByName("255.255.255.255")
            repeat(3) {
                for (t in targets) try {
                    s.send(DatagramPacket(ask, ask.size, t, Protocol.DISCOVERY_PORT))
                } catch (_: IOException) {
                }
                answer(s)?.let { return it }
            }
            null
        }
    } catch (_: IOException) {
        null
    }

    private fun answer(s: DatagramSocket): String? = try {
        val p = DatagramPacket(ByteArray(64), 64)
        s.receive(p)
        Protocol.discoveredPort(String(p.data, 0, p.length))?.let { "${p.address.hostAddress}:$it" }
    } catch (_: IOException) {
        null
    }
}
