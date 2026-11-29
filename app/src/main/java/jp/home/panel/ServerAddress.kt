package jp.home.panel

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch

/** ホームパネルのサーバー（Proxmox のコンテナ）のアドレスを手で設定する */
@Composable
fun ServerAddressCard(vm: MainViewModel) {
    val server by vm.shServer.collectAsState()
    var text by remember(server) { mutableStateOf(server.removePrefix("http://")) }
    var msg by remember { mutableStateOf<Pair<Boolean, String>?>(null) }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    val norm = vm.normalizeServerAddr(text)
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        HelpText(
            "おひさま沸き上げ・タイマー・電気の記録・カメラの記録・機器の共有などは、Proxmox の上のコンテナ（ホームパネルのサーバー）が受け持ちます。" +
                "コンテナの IP アドレスを変えたときは、ここに入れて保存してください（例：192.168.1.46、ポートを変えたときは 192.168.1.46:8080）。",
            style = MaterialTheme.typography.bodySmall,
        )
        Text("今のアドレス：$server", style = MaterialTheme.typography.bodyMedium)
        OutlinedTextField(
            text, { text = it.trim(); msg = null }, singleLine = true,
            label = { Text("サーバーの IP アドレス") },
            isError = text.isNotEmpty() && norm == null,
            supportingText = { if (text.isNotEmpty() && norm == null) Text("IP アドレス（または 名前:ポート）の形で入れてください") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
            modifier = Modifier.fillMaxWidth(),
        )
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            OutlinedButton(enabled = norm != null && !busy, onClick = {
                val u = norm ?: return@OutlinedButton
                busy = true; msg = false to "試しています…"
                scope.launch {
                    val err = vm.testServerAddr(u)
                    msg = (err == null) to (err ?: "つながりました（$u）")
                    busy = false
                }
            }) { Text("つながるか試す") }
            Button(enabled = norm != null && norm != server && !busy, onClick = {
                val u = norm ?: return@Button
                busy = true; msg = false to "試しています…"
                scope.launch {
                    val err = vm.testServerAddr(u)
                    vm.setServerAddr(u)
                    msg = (err == null) to (if (err == null) "保存しました（$u）" else "保存しました。ただし、今はつながりません：$err")
                    busy = false
                }
            }) { Text("保存") }
            if (server != "http://192.168.1.46") OutlinedButton(enabled = !busy, onClick = { text = "192.168.1.46"; msg = null }) { Text("はじめの値に") }
        }
        msg?.let { (ok, t) ->
            Text(t, style = MaterialTheme.typography.bodySmall, color = if (ok) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurfaceVariant)
        }
        HelpText("このアドレスは、この端末だけに保存します（端末ごとに設定します）。Proxmox の本体の IP ではなく、コンテナの IP を入れます。", style = MaterialTheme.typography.bodySmall)
    }
}
