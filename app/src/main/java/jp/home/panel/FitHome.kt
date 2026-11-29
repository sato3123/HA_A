package jp.home.panel

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.scale
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp

// ======================= 1画面に収めるホーム（横向きのタブレット） =======================
// 部屋ごとのカードを横に並べ（高さがそろうように振り分ける）、カードの中は機器を1行ずつ小さく並べる。
// 行を押すと、今までと同じ詳細の画面。よく使う操作（オン・オフ、開け閉め、実行）は行の右端で、その場でできる。

/** 部屋ごとのカードを、列の高さがそろうように振り分けて並べる */
@Composable
fun RoomMasonry(
    sections: List<Pair<Room?, List<Entity>>>,
    roomClimate: (Room, List<Entity>) -> String,
    vm: MainViewModel,
    onDetail: (Entity) -> Unit,
) {
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val cols = maxOf(1, (maxWidth / 230.dp).toInt())
        val buckets = List(cols) { mutableListOf<Pair<Room?, List<Entity>>>() }
        val heights = IntArray(cols)
        sections.forEach { sec ->
            val i = heights.indices.minByOrNull { heights[it] } ?: 0
            buckets[i].add(sec)
            // カメラは映像を出すので、行4つ分ほどの高さ
            heights[i] += 2 + sec.second.size + 3 * sec.second.count { it.domain == "camera" }
        }
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.Top) {
            buckets.forEach { b ->
                Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    b.forEach { (room, list) -> RoomCard(room, list, room?.let { roomClimate(it, list) } ?: "", vm, onDetail) }
                }
            }
        }
    }
}

@Composable
private fun RoomCard(room: Room?, list: List<Entity>, climate: String, vm: MainViewModel, onDetail: (Entity) -> Unit) {
    Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant), modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(vertical = 4.dp)) {
            Row(verticalAlignment = Alignment.Bottom, modifier = Modifier.padding(start = 12.dp, end = 12.dp, top = 6.dp, bottom = 2.dp)) {
                Text(room?.name ?: "機器", style = MaterialTheme.typography.titleSmall, color = MaterialTheme.colorScheme.primary, modifier = Modifier.weight(1f))
                if (climate.isNotEmpty()) Text(climate, style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            list.forEachIndexed { i, e ->
                if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 10.dp), color = MaterialTheme.colorScheme.outline.copy(alpha = 0.25f))
                if (e.domain == "camera") {
                    // 一覧でも映像を見られるように（押すと全画面）
                    androidx.compose.foundation.layout.Box(Modifier.padding(horizontal = 6.dp, vertical = 4.dp)) { CameraTile(e, vm) }
                } else {
                    CompactEntityRow(e, vm, room?.name) { onDetail(e) }
                }
            }
        }
    }
}

/** 機器を1行で：アイコン・名前・状態・右端にその場の操作。行を押すと詳細 */
@Composable
fun CompactEntityRow(e: Entity, vm: MainViewModel, roomName: String?, onDetail: () -> Unit) {
    val d = e.domain
    // 部屋のカードの中なので、名前の頭の部屋の名前は省く（「寝室 エアコン」→「エアコン」）
    val name = roomName?.takeIf { it.isNotBlank() && e.name.startsWith(it) && e.name.length > it.length }
        ?.let { e.name.removePrefix(it).trimStart(' ', '　', '・', '_', '-').removePrefix("の").trimStart().ifBlank { e.name } } ?: e.name
    Row(
        Modifier.fillMaxWidth().heightIn(min = 48.dp).clickable(onClick = onDetail).padding(start = 10.dp, end = 4.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        DeviceIcon(e, 26.dp)
        Column(Modifier.weight(1f).padding(start = 8.dp, end = 4.dp)) {
            Text(name, style = MaterialTheme.typography.bodyMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
            Text(stateLabel(e), style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        if (e.unavailable) return@Row
        when (d) {
            "light", "fan", "switch", "input_boolean", "humidifier", "media_player" ->
                Switch(checked = e.isOn, onCheckedChange = { vm.call(e, if (it) "turn_on" else "turn_off") },
                    modifier = Modifier.scale(0.85f).semantics { contentDescription = "${e.name} の電源" })
            "climate" ->
                Switch(checked = e.state != "off", onCheckedChange = { vm.primaryAction(e) },
                    modifier = Modifier.scale(0.85f).semantics { contentDescription = "${e.name} の電源" })
            "cover" -> Row {
                TextButton(onClick = { vm.call(e, "open_cover") }, modifier = Modifier.size(44.dp), contentPadding = androidx.compose.foundation.layout.PaddingValues(0.dp)) { Text("▲") }
                TextButton(onClick = { vm.call(e, "close_cover") }, modifier = Modifier.size(44.dp), contentPadding = androidx.compose.foundation.layout.PaddingValues(0.dp)) { Text("▼") }
            }
            "scene", "script" -> TextButton(onClick = { vm.primaryAction(e) }) { Text("実行") }
            "button" -> TextButton(onClick = { vm.primaryAction(e) }) { Text("押す") }
            else -> Text("›", style = MaterialTheme.typography.titleMedium, color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.padding(horizontal = 10.dp))
        }
    }
}
