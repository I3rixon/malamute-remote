package ua.uw5emc.malamute

import java.util.concurrent.ConcurrentLinkedQueue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test

/**
 * Against the real server: start `malamute_server.py --test --host 127.0.0.1`
 * and set MALAMUTE_SERVER=127.0.0.1:8073. Skipped otherwise.
 */
class LinkTest {
    private val address = System.getenv("MALAMUTE_SERVER")

    private inner class Phone {
        val msgs = ConcurrentLinkedQueue<Msg>()
        @Volatile var status: LinkStatus? = null
        val scope = CoroutineScope(SupervisorJob())
        val link = Link(scope, object : Addresses {
            override val manualAddress = address
            override var lastAddress: String? = null
        }, { listOf(Cmd.Hello, Cmd.Listen(true), Cmd.View(true, -24000, 24000, 300)) },
            { s, _ -> status = s }, { msgs.add(it) }).also { it.open() }

        fun state() = msgs.filterIsInstance<Msg.State>().lastOrNull()?.state
        fun close() { scope.cancel(); link.close() }
    }

    private fun wait(what: String, ok: () -> Boolean) {
        repeat(500) { if (ok()) return; Thread.sleep(10) }
        fail("timeout: $what")
    }

    @Test fun receivesAndTunes() {
        assumeTrue(address != null)
        val p = Phone()
        try {
            wait("state") { p.state()?.cat == "ok" }
            assertEquals(LinkStatus.CONNECTED, p.status)
            wait("sound") { p.msgs.count { it is Msg.Audio } > 40 }
            val seq = p.msgs.filterIsInstance<Msg.Audio>().map { it.seq }
            assertEquals((seq.first()..seq.last()).toList(), seq)
            val row = p.msgs.filterIsInstance<Msg.Spectrum>().last()
            assertEquals(300, row.row.size)
            p.link.send(Cmd.Tune(7012340))
            wait("tune") { p.state()?.hz == 7012340 }
            p.link.send(Cmd.Mode("LSB"))
            wait("mode") { p.state()?.mode == "LSB" }
            p.link.send(Cmd.Mode("CW"))
            wait("mode") { p.state()?.mode == "CW" }
        } finally { p.close() }
    }

    @Test fun closedLinkIsSilentAndStaysOff() {
        assumeTrue(address != null)
        val p = Phone()
        wait("sound") { p.msgs.any { it is Msg.Audio } }
        p.close()
        Thread.sleep(200)
        val n = p.msgs.size
        val s = p.status
        Thread.sleep(2500)
        assertEquals(n, p.msgs.size)
        assertEquals(s, p.status)
    }

    @Test fun replacedPhoneStaysOff() {
        assumeTrue(address != null)
        val a = Phone()
        wait("first") { a.state() != null }
        val b = Phone()
        try {
            wait("replaced") { a.status == LinkStatus.REPLACED }
            Thread.sleep(2500)  // longer than the reconnect pause
            assertEquals(LinkStatus.REPLACED, a.status)
            assertEquals(LinkStatus.CONNECTED, b.status)
        } finally { a.close(); b.close() }
    }
}
