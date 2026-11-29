@file:OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class)

package jp.home.panel

import android.graphics.Bitmap
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.qrcode.QRCodeWriter
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject

/** 文字列から QR コードの画像を作る（白地に黒） */
fun qrBitmap(text: String, size: Int = 512): Bitmap {
    val m = QRCodeWriter().encode(text, BarcodeFormat.QR_CODE, size, size, mapOf(EncodeHintType.MARGIN to 2))
    val px = IntArray(size * size) { i -> if (m.get(i % size, i / size)) 0xFF000000.toInt() else 0xFFFFFFFF.toInt() }
    return Bitmap.createBitmap(px, size, size, Bitmap.Config.ARGB_8888)
}

/** 家族にアプリを配る：招待コードを作り、QR コードを見せる。家族は家の Wi-Fi で読み取ってアプリを入れる */
@Composable
fun FamilyInviteSection(vm: MainViewModel) {
    val server by vm.shServer.collectAsState()
    var hours by remember { mutableStateOf(24) }
    var uses by remember { mutableStateOf(3) }
    var label by remember { mutableStateOf("") }
    var created by remember { mutableStateOf<JSONObject?>(null) }
    var list by remember { mutableStateOf<JSONArray?>(null) }
    var err by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    LaunchedEffect(Unit) {
        try { list = vm.inviteList().optJSONArray("list") } catch (e: kotlinx.coroutines.CancellationException) { throw e } catch (e: Exception) { err = e.message }
    }
    Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
        HelpText("家族のタブレット・スマートフォンにこのアプリを入れるときに使います。招待コードを作ると QR コードが出ます。" +
            "家族は家の Wi-Fi につないだ端末のカメラで読み取り、出てきたページからアプリを入れます（iPad・iPhone の入れ方も出ます）。" +
            "ログインには、Home Assistant でその人のために作ったユーザーを使います（管理者ではないユーザーがおすすめ）。", style = MaterialTheme.typography.bodySmall)
        if (server.isBlank()) {
            Text("ホームパネルのサーバーのアドレスを、⚙️ 設定 →「接続」で入れてください", color = MaterialTheme.colorScheme.error)
            return@Column
        }
        Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant), modifier = Modifier.fillMaxWidth()) {
            Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("招待コードを作る", style = MaterialTheme.typography.titleSmall)
                OutlinedTextField(label, { label = it.take(30) }, singleLine = true, label = { Text("だれの端末か（例：母のタブレット・任意）") }, modifier = Modifier.fillMaxWidth())
                Text("使える時間", style = MaterialTheme.typography.labelMedium)
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    listOf(1 to "1時間", 24 to "1日", 72 to "3日", 168 to "7日").forEach { (h, l) -> FilterChip(hours == h, { hours = h }, { Text(l) }) }
                }
                Text("ダウンロードできる回数", style = MaterialTheme.typography.labelMedium)
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    listOf(1, 3, 5).forEach { n -> FilterChip(uses == n, { uses = n }, { Text("${n}回") }) }
                }
                Button(enabled = !busy, onClick = {
                    busy = true; err = null
                    scope.launch {
                        try {
                            val r = vm.inviteCreate(hours, uses, label.trim())
                            created = r; list = r.optJSONArray("list"); label = ""
                        } catch (e: kotlinx.coroutines.CancellationException) { throw e } catch (e: Exception) { err = e.message }
                        busy = false
                    }
                }) { Text(if (busy) "作っています…" else "招待コードを作る") }
                Text("管理者の操作です（⚙️ 設定 →「アカウント」の管理者ログイン、または管理者のユーザーでログインしているとき）。", style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
        err?.let { Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
        created?.let { c ->
            val code = c.optString("code")
            // /solar-api/install はセットアップの版に関係なく届く（/install はセットアップ 7 から）
            val url = "$server/solar-api/install?c=$code"
            val bmp = remember(url) { runCatching { qrBitmap(url).asImageBitmap() }.getOrNull() }
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                    Text("家族の端末のカメラで読み取ってください", style = MaterialTheme.typography.titleSmall)
                    bmp?.let { Image(it, contentDescription = "招待の QR コード", modifier = Modifier.size(240.dp).background(Color.White).semantics { contentDescription = "招待の QR コード" }) }
                    Text("読み取れないときは、ブラウザで ${server.removePrefix("http://")}/install を開き、このコードを入れます", style = MaterialTheme.typography.bodySmall)
                    Text(code.chunked(4).joinToString("-"), fontSize = 30.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, letterSpacing = 3.sp)
                    Text("このコードは、いまだけ表示します（あとからは見られません）。${fmtTime(c.optLong("expires"))} まで・${c.optInt("uses")}回", style = MaterialTheme.typography.labelMedium)
                    TextButton(onClick = { created = null }) { Text("閉じる") }
                }
            }
        }
        val arr = list
        if (arr != null && arr.length() > 0) {
            Text("作った招待コード", style = MaterialTheme.typography.titleSmall)
            for (i in 0 until arr.length()) {
                val x = arr.optJSONObject(i) ?: continue
                val st = x.optString("status")
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text((x.optString("label").ifBlank { "（名前なし）" }) + "　" + when (st) {
                            "active" -> "使える・あと${x.optInt("uses_left")}回"
                            "used_up" -> "使い切り"
                            "expired" -> "期限切れ"
                            "revoked" -> "取り消し"
                            else -> st
                        }, style = MaterialTheme.typography.bodyMedium)
                        val used = x.optJSONArray("used")
                        Text("${fmtTime(x.optLong("created"))} に作成・${fmtTime(x.optLong("expires"))} まで" +
                            (if (used != null && used.length() > 0) "・ダウンロード：" + (0 until used.length()).joinToString("、") { k -> used.optJSONObject(k)?.let { u -> fmtTime(u.optLong("at")) + "（" + u.optString("ip") + "）" } ?: "" } else ""),
                            style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                    if (st == "active") TextButton(onClick = {
                        scope.launch {
                            try { list = vm.inviteRevoke(x.optString("id")).optJSONArray("list") } catch (e: kotlinx.coroutines.CancellationException) { throw e } catch (e: Exception) { err = e.message }
                        }
                    }) { Text("取り消す", color = MaterialTheme.colorScheme.error) }
                }
            }
        }
        HelpText("家の外（インターネット）からは開けません。Home Assistant のユーザーは、Home Assistant の「設定 → ユーザー」で家族ごとに作ってください。アプリには個人の情報やパスワードは入りません。", style = MaterialTheme.typography.bodySmall)
    }
}

private fun fmtTime(sec: Long): String {
    if (sec <= 0) return "－"
    val t = java.time.Instant.ofEpochSecond(sec).atZone(java.time.ZoneId.of("Asia/Tokyo"))
    return "${t.monthValue}/${t.dayOfMonth} ${t.hour}:${String.format("%02d", t.minute)}"
}
