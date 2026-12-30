package jp.home.panel

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import org.json.JSONArray
import org.json.JSONObject

// ======================= 外出先からの操作（Home Assistant 経由で、家のサーバーに頼む） =======================
// 外出先では ECHONET Lite の機器にも家のサーバーにも直接つながらない。Home Assistant のスクリプト（家のサーバーが用意する）を呼ぶと、
// 家のサーバーが機器を動かし、状態と結果を Home Assistant のセンサーに載せて返す。

const val REMOTE_SENSOR = "sensor.homepanel_remote"
const val REMOTE_SCRIPT_ENTITY = "script.homepanel_remote"

/** 家のサーバーが Home Assistant に載せた、外出先から操作できる機器の状態 */
data class RemoteInfo(
    val at: Long, val devices: List<ElDevice>, val eco: JSONObject?,
    /** 操作の番号 → うまくいかなかった理由（成功なら空） */
    val results: Map<String, String>,
) {
    /** 家のサーバーが止まっているなどで、状態が古い（10分ごとに送られてくるはず） */
    fun stale(now: Long = System.currentTimeMillis()) = now - at > 25 * 60_000

    companion object {
        private val ID = Regex("""^(climate|light|switch|cover)\.el_(\d{1,3})_(\d{1,3})_(\d{1,3})_(\d{1,3})_([0-9a-f]{6})$""")

        private fun bytes(hex: String): ByteArray? =
            if (hex.isEmpty() || hex.length % 2 != 0) null
            else runCatching { ByteArray(hex.length / 2) { hex.substring(it * 2, it * 2 + 2).toInt(16).toByte() } }.getOrNull()

        /** known：この端末が知っている同じ機器（設定できる項目の一覧などを使う） */
        fun parse(attributes: JSONObject, known: List<ElDevice> = emptyList(), now: Long = System.currentTimeMillis()): RemoteInfo {
            val at = attributes.optLong("at") * 1000
            val old = now - at > 25 * 60_000
            val ds = attributes.optJSONObject("devices") ?: JSONObject()
            val list = ds.keys().asSequence().toList().mapNotNull { id ->
                val m = ID.matchEntire(id) ?: return@mapNotNull null
                val o = ds.optJSONObject(id) ?: return@mapNotNull null
                val eoj = Eoj.parse(m.groupValues[6].uppercase()) ?: return@mapNotNull null
                val ip = (2..5).joinToString(".") { m.groupValues[it] }
                val p = o.optJSONObject("p") ?: JSONObject()
                // 古い状態は出さない（「利用不可」になる）
                val online = o.optBoolean("online") && !old
                val props = if (!online) emptyMap() else p.keys().asSequence().toList().mapNotNull { k ->
                    val e = k.toIntOrNull(16); val b = bytes(p.optString(k))
                    if (e == null || b == null) null else e to b
                }.toMap()
                val base = known.firstOrNull { it.ip == ip && it.eoj == eoj }
                ElDevice(ip, eoj, o.optString("name").ifBlank { base?.name ?: id }, props, base?.setMap ?: emptySet(), base?.getMap ?: emptySet(), online, at)
            }
            val rs = attributes.optJSONArray("results") ?: JSONArray()
            val results = (0 until rs.length()).mapNotNull { rs.optJSONObject(it) }
                .associate { it.optString("req") to if (it.optBoolean("ok")) "" else it.optString("msg").ifBlank { "操作できませんでした" } }
            return RemoteInfo(at, list, attributes.optJSONObject("eco"), results)
        }
    }
}

/** 外出先から動かし始める操作（確かめてから送る）か。止める・消す・閉める・動いているものの調整は、そのまま送る */
fun remoteNeedsConfirm(service: String, data: JSONObject, isOn: Boolean): Boolean = when (service) {
    "turn_on" -> !isOn
    "toggle" -> !isOn
    "set_hvac_mode" -> data.optString("hvac_mode") != "off" && !isOn
    "open_cover", "set_cover_position" -> true
    else -> false
}

/** 確かめる画面の内容 */
data class RemoteAsk(val text: String, val run: () -> Unit)

/** 外出先から「つける」「開ける」ときの確認 */
@Composable
fun RemoteAskDialog(vm: MainViewModel) {
    val ask by vm.remoteAsk.collectAsState()
    ask?.let { a ->
        AlertDialog(
            onDismissRequest = { vm.remoteAsk.value = null },
            title = { Text("外出先からの操作") },
            text = { Text(a.text) },
            confirmButton = { TextButton(onClick = { vm.remoteAsk.value = null; a.run() }) { Text("操作する") } },
            dismissButton = { TextButton(onClick = { vm.remoteAsk.value = null }) { Text("やめる") } },
        )
    }
}

/** 設定画面：外出先から操作できる機器を選ぶ */
@Composable
fun RemoteSettings(vm: MainViewModel) {
    val conf by vm.serverConf.collectAsState()
    val route by vm.route.collectAsState()
    val devices by vm.elDevices.collectAsState()
    val st by vm.serverRemote.collectAsState()
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        HelpText(
            "ECHONET Lite の機器とエコキュートを、外出先から操作できるようにします。Home Assistant Cloud（Home Assistant Link）経由で家のサーバーに頼み、家のサーバーが機器を動かします。" +
                "動かせるのは、ここで選んだ機器だけです。つける・開けるときは確認が出ます。お湯はりは、栓を確かめられないため外出先からはできません。",
            style = MaterialTheme.typography.bodySmall,
        )
        if (route?.remote == true) {
            Text("この設定は、家の中でだけ変えられます。", style = MaterialTheme.typography.bodyMedium)
            return@Column
        }
        if (conf.isEmpty()) {
            Text("家のサーバーから、いまの設定を読めていません（「お湯と太陽光」の動かす場所が「サーバー」のときに使えます）。", style = MaterialTheme.typography.bodySmall)
            return@Column
        }
        val on = conf["remote_enabled"] == true
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("外出先からの操作を使う", style = MaterialTheme.typography.bodyLarge, modifier = Modifier.weight(1f))
            Switch(checked = on, onCheckedChange = { vm.setServerConf("remote_enabled", it) }, modifier = Modifier.semantics { contentDescription = "外出先からの操作を使う" })
        }
        if (!on) return@Column
        val err = st?.optString("error")?.takeIf { it.isNotBlank() && it != "null" }
        Text(
            when {
                err != null -> "⚠️ $err"
                st?.optBoolean("ready") == true -> "✓ 準備ができています"
                else -> "準備しています…（1分ほどかかります）"
            },
            style = MaterialTheme.typography.bodySmall, color = if (err != null) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.primary,
        )
        val arr = conf["remote_devices"] as? JSONArray ?: JSONArray()
        val cur = (0 until arr.length()).mapNotNull { arr.optJSONObject(it) }
        val ids = cur.map { it.optString("id") }.toSet()
        fun save(list: List<JSONObject>) = vm.setServerConf("remote_devices", JSONArray(list))
        Text("操作できる機器", style = MaterialTheme.typography.labelLarge)
        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
            Checkbox(checked = conf["remote_eco"] == true, onCheckedChange = { vm.setServerConf("remote_eco", it) })
            Text("♨️ エコキュート（沸き増し・止めて自動に戻す）", style = MaterialTheme.typography.bodyMedium)
        }
        val cands = devices.filter { it.haDomain in setOf("climate", "light", "switch", "cover") }
        cands.forEach { d ->
            Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
                Checkbox(checked = d.entityId in ids, onCheckedChange = { c ->
                    save(if (c) cur + JSONObject().put("id", d.entityId).put("name", d.name) else cur.filter { it.optString("id") != d.entityId })
                })
                Column {
                    Text(d.name, style = MaterialTheme.typography.bodyMedium)
                    Text("${d.cls.name}・${d.ip}", style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
            }
        }
        // この端末の一覧に無い機器（IP アドレスが変わった・ほかの端末で選んだ）
        cur.filter { c -> cands.none { it.entityId == c.optString("id") } }.forEach { c ->
            Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
                Checkbox(checked = true, onCheckedChange = { save(cur.filter { it !== c }) })
                Text(c.optString("name") + "（この端末の一覧に無い機器）", style = MaterialTheme.typography.bodyMedium)
            }
        }
        if (cands.isEmpty()) Text("機器の一覧がありません。「機器を直接つなぐ」で機器を探してください。", style = MaterialTheme.typography.bodySmall)
        HelpText("機器の IP アドレスが変わると選び直しが必要です（ルーターで固定するのがおすすめ）。Home Assistant にできる「ホームパネル：外出先からの操作」のスクリプトは、この機能で使うので消さないでください。", style = MaterialTheme.typography.bodySmall)
        val last = st?.optJSONArray("last")
        if (last != null && last.length() > 0) {
            Text("最近の外出先からの操作", style = MaterialTheme.typography.labelLarge)
            for (i in 0 until last.length()) {
                val x = last.optJSONObject(i) ?: continue
                val t = java.time.Instant.ofEpochSecond(x.optLong("at")).atZone(java.time.ZoneId.of("Asia/Tokyo"))
                Text("${t.monthValue}/${t.dayOfMonth} ${t.hour}:${String.format("%02d", t.minute)}　${x.optString("who")}：${x.optString("name")}・${x.optString("what")}" +
                    if (x.optBoolean("ok")) "" else "（できませんでした：${x.optString("msg")}）", style = MaterialTheme.typography.bodySmall)
            }
        }
    }
}
