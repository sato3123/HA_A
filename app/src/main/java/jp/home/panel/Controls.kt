package jp.home.panel

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.roundToInt

// ---------- 属性の読み取り ----------

fun JSONObject.strings(key: String): List<String> {
    val a = optJSONArray(key) ?: return emptyList()
    return (0 until a.length()).map { a.optString(it) }
}

fun JSONObject.num(key: String): Double? =
    if (has(key) && !isNull(key)) optDouble(key).takeUnless { it.isNaN() } else null

private val COLOR_MODES = setOf("hs", "xy", "rgb", "rgbw", "rgbww")

val Entity.unavailable: Boolean get() = state == "unavailable" || state == "unknown"
val Entity.colorModes: List<String> get() = attributes.strings("supported_color_modes")
val Entity.dimmable: Boolean get() = colorModes.any { it != "onoff" }
val Entity.hasPercentage: Boolean get() = domain == "fan" && attributes.has("percentage")
val Entity.hasPosition: Boolean get() = domain == "cover" && attributes.num("current_position") != null
val Entity.canStop: Boolean get() = (attributes.optInt("supported_features") and 8) != 0

/** 2マス分の幅で表示するか（操作部品が多い機器） */
fun isWide(e: Entity): Boolean = when (e.domain) {
    "climate" -> true
    "light" -> e.dimmable
    "fan" -> e.hasPercentage
    "cover" -> e.hasPosition
    "camera" -> true
    "lock", "vacuum", "media_player" -> true
    else -> false
}

fun fmt(d: Double): String = if (d % 1.0 == 0.0) d.toInt().toString() else String.format("%.1f", d)

// ---------- タイル（一覧画面） ----------

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun EntityTile(e: Entity, vm: MainViewModel, onDetail: () -> Unit) {
    if (e.domain == "camera") {
        CameraTile(e, vm)
        return
    }
    val active = e.isOn && e.domain !in setOf("scene", "script", "button")
    // スイッチ類・シーンはタップで実行、それ以外はタップで詳細パネル
    val simple = e.domain in setOf("switch", "input_boolean", "scene", "script", "button")
    Card(
        onClick = { if (simple) vm.primaryAction(e) else onDetail() },
        enabled = !e.unavailable,
        modifier = Modifier.fillMaxWidth().heightIn(min = 92.dp),
        colors = CardDefaults.cardColors(
            containerColor = if (active) MaterialTheme.colorScheme.primaryContainer
            else MaterialTheme.colorScheme.surfaceVariant,
        ),
    ) {
        Column(Modifier.padding(10.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            EntityHeader(e, vm, large = false)
            if (!e.unavailable) {
                when (e.domain) {
                    "light" -> if (e.dimmable && e.state == "on") BrightnessSlider(e, vm)
                    "fan" -> if (e.hasPercentage) FanSpeedSlider(e, vm)
                    "cover" -> {
                        CoverButtons(e, vm)
                        if (e.hasPosition) CoverPositionSlider(e, vm)
                    }
                    "climate" -> ClimateTileControls(e, vm)
                    "lock" -> LockControls(e, vm, compact = true)
                    "media_player" -> if (e.isOn) MediaControls(e, vm, compact = true)
                    "vacuum" -> VacuumControls(e, vm, compact = true)
                }
            }
        }
    }
}

@Composable
fun EntityHeader(e: Entity, vm: MainViewModel, large: Boolean) {
    val toggle = !e.unavailable && e.domain in setOf("light", "fan", "switch", "input_boolean", "humidifier", "media_player")
    val info: @Composable () -> Unit = {
        // 動作の詳細（状態・最後に変わった時刻・履歴）
        androidx.compose.material3.TextButton(
            onClick = { vm.showInfo(e.entityId) },
            contentPadding = androidx.compose.foundation.layout.PaddingValues(0.dp),
            modifier = Modifier.size(48.dp).semantics { contentDescription = "${e.name} の詳細" },
        ) { Text("ⓘ", fontSize = 18.sp) }
    }
    val names: @Composable (Modifier) -> Unit = { m ->
        Column(m) {
            Text(
                domainLabel(e.domain) + when {
                    e.attributes.optString("via") == "echonet" -> "・🏠 直接"
                    e.attributes.optBoolean("echonet") -> "・ECHONET"
                    else -> ""
                },
                style = MaterialTheme.typography.labelSmall, maxLines = 1, overflow = TextOverflow.Ellipsis,
            )
            Text(
                e.name,
                style = if (large) MaterialTheme.typography.headlineSmall else MaterialTheme.typography.titleMedium,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
            )
            Text(stateLabel(e), style = MaterialTheme.typography.bodyMedium, maxLines = 2, overflow = TextOverflow.Ellipsis)
            TimerBadge(e, vm)
        }
    }
    androidx.compose.foundation.layout.BoxWithConstraints(Modifier.fillMaxWidth()) {
        if (maxWidth >= 300.dp) {
            // 広いとき：アイコン・名前・ⓘ・スイッチを1行に
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                DeviceIcon(e, 40.dp)
                names(Modifier.weight(1f))
                info()
                if (toggle) Switch(checked = if (e.domain == "media_player") e.isOn else e.state == "on", onCheckedChange = { vm.call(e, if (it) "turn_on" else "turn_off") })
            }
        } else {
            // 狭いとき（小さいタイル）：上の段にアイコン・ⓘ・スイッチ、下の段に名前
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    DeviceIcon(e, 40.dp)
                    Spacer(Modifier.weight(1f))
                    info()
                    if (toggle) Switch(checked = if (e.domain == "media_player") e.isOn else e.state == "on", onCheckedChange = { vm.call(e, if (it) "turn_on" else "turn_off") })
                }
                names(Modifier.fillMaxWidth())
            }
        }
    }
}

// ---------- 詳細パネル（タイルをタップしたとき） ----------

@Composable
fun EntityDetail(e: Entity, vm: MainViewModel) {
    Column(
        Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 24.dp)
            .padding(bottom = 32.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        EntityHeader(e, vm, large = true)
        if (e.unavailable) {
            Text("この機器は現在利用できません")
            return@Column
        }
        when (e.domain) {
            "light" -> {
                if (e.dimmable) BrightnessSlider(e, vm)
                if ("color_temp" in e.colorModes) ColorTempSlider(e, vm)
                if (e.colorModes.any { it in COLOR_MODES }) ColorPresets(e, vm)
            }
            "fan" -> {
                if (e.hasPercentage) FanSpeedSlider(e, vm)
                ChipGroup("モード", e.attributes.strings("preset_modes"), e.attributes.optString("preset_mode"), ::presetLabel) {
                    vm.call(e, "set_preset_mode", JSONObject().put("preset_mode", it))
                }
                if (e.attributes.has("oscillating")) {
                    SwitchRow("首振り", e.attributes.optBoolean("oscillating")) {
                        vm.call(e, "oscillate", JSONObject().put("oscillating", it))
                    }
                }
            }
            "cover" -> {
                CoverButtons(e, vm)
                if (e.hasPosition) CoverPositionSlider(e, vm)
            }
            "lock" -> LockControls(e, vm)
            "media_player" -> MediaControls(e, vm, compact = false)
            "vacuum" -> VacuumControls(e, vm)
            "humidifier" -> HumidifierControls(e, vm)
            "button" -> androidx.compose.material3.Button(onClick = { vm.call(e, "press") }, modifier = Modifier.fillMaxWidth().heightIn(min = 56.dp)) { Text("押す") }
            "climate" -> {
                val info = listOfNotNull(
                    e.attributes.num("current_temperature")?.let { "室温 ${fmt(it)}℃" },
                    e.attributes.num("current_humidity")?.let { "湿度 ${fmt(it)}%" },
                )
                if (info.isNotEmpty()) Text(info.joinToString("　"), style = MaterialTheme.typography.titleMedium)
                TemperatureControls(e, vm)
                ChipGroup("運転モード", e.attributes.strings("hvac_modes"), e.state, ::hvacLabel) {
                    vm.call(e, "set_hvac_mode", JSONObject().put("hvac_mode", it))
                }
                ChipGroup("風量", e.attributes.strings("fan_modes"), e.attributes.optString("fan_mode"), ::fanModeLabel) {
                    vm.call(e, "set_fan_mode", JSONObject().put("fan_mode", it))
                }
                ChipGroup("風向き", e.attributes.strings("swing_modes"), e.attributes.optString("swing_mode"), ::swingLabel) {
                    vm.call(e, "set_swing_mode", JSONObject().put("swing_mode", it))
                }
                ChipGroup("プリセット", e.attributes.strings("preset_modes"), e.attributes.optString("preset_mode"), ::presetLabel) {
                    vm.call(e, "set_preset_mode", JSONObject().put("preset_mode", it))
                }
            }
            else -> FilledTonalButton(onClick = { vm.primaryAction(e) }) {
                Text(if (e.domain in setOf("scene", "script")) "実行する" else "切り替える")
            }
        }
        DeviceTimerSection(e, vm)
    }
}

// ---------- 部品 ----------

/** ドラッグ中は手元の値を表示し、指を離したときだけ Home Assistant に送る */
@Composable
private fun ValueSlider(
    value: Float,
    range: ClosedFloatingPointRange<Float>,
    steps: Int = 0,
    label: (Float) -> String,
    onCommit: (Float) -> Unit,
) {
    var dragging by remember { mutableStateOf<Float?>(null) }
    LaunchedEffect(value) { dragging = null }
    val shown = (dragging ?: value).coerceIn(range.start, range.endInclusive)
    Column {
        Text(label(shown), style = MaterialTheme.typography.labelLarge)
        Slider(
            value = shown,
            onValueChange = { dragging = it },
            onValueChangeFinished = { dragging?.let(onCommit) },
            valueRange = range,
            steps = steps,
        )
    }
}

@Composable
private fun BrightnessSlider(e: Entity, vm: MainViewModel) {
    val pct = if (e.state == "on") ((e.attributes.num("brightness") ?: 0.0) / 255.0 * 100).toFloat() else 0f
    ValueSlider(pct, 0f..100f, label = { "明るさ ${it.roundToInt()}%" }) { v ->
        if (v < 1f) vm.call(e, "turn_off")
        else vm.call(e, "turn_on", JSONObject().put("brightness_pct", v.roundToInt()))
    }
}

@Composable
private fun ColorTempSlider(e: Entity, vm: MainViewModel) {
    val min = (e.attributes.num("min_color_temp_kelvin") ?: 2000.0).toFloat()
    val max = (e.attributes.num("max_color_temp_kelvin") ?: 6500.0).toFloat()
    if (max <= min) return
    val cur = (e.attributes.num("color_temp_kelvin") ?: ((min + max) / 2.0)).toFloat()
    ValueSlider(cur, min..max, label = { "色温度 ${it.roundToInt()}K（左：電球色 ⇔ 右：昼光色）" }) { v ->
        vm.call(e, "turn_on", JSONObject().put("color_temp_kelvin", v.roundToInt()))
    }
}

private data class ColorPreset(val name: String, val hue: Int, val sat: Int, val color: Color)

private val PRESETS = listOf(
    ColorPreset("赤", 0, 100, Color(0xFFFF3B30)),
    ColorPreset("オレンジ", 30, 100, Color(0xFFFF9500)),
    ColorPreset("黄", 55, 100, Color(0xFFFFE620)),
    ColorPreset("緑", 120, 100, Color(0xFF34C759)),
    ColorPreset("水色", 190, 100, Color(0xFF32D2F5)),
    ColorPreset("青", 230, 100, Color(0xFF2F5BFF)),
    ColorPreset("紫", 280, 100, Color(0xFFAF52DE)),
    ColorPreset("ピンク", 330, 60, Color(0xFFFF7EB6)),
)

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun ColorPresets(e: Entity, vm: MainViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text("色", style = MaterialTheme.typography.labelLarge)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            PRESETS.forEach { p ->
                Box(
                    Modifier
                        .size(44.dp)
                        .background(p.color, CircleShape)
                        .border(1.dp, MaterialTheme.colorScheme.outline, CircleShape)
                        .clickable {
                            vm.call(e, "turn_on", JSONObject().put("hs_color", JSONArray().put(p.hue).put(p.sat)))
                        },
                )
            }
        }
    }
}

@Composable
private fun FanSpeedSlider(e: Entity, vm: MainViewModel) {
    val step = (e.attributes.num("percentage_step") ?: 1.0).coerceAtLeast(1.0)
    val steps = if (step > 1.0) (100.0 / step).roundToInt() - 1 else 0
    val pct = if (e.state == "on") (e.attributes.num("percentage") ?: 0.0).toFloat() else 0f
    ValueSlider(pct, 0f..100f, steps.coerceAtLeast(0), label = { "風量 ${it.roundToInt()}%" }) { v ->
        if (v < 1f) vm.call(e, "turn_off")
        else vm.call(e, "set_percentage", JSONObject().put("percentage", v.roundToInt()))
    }
}

@Composable
private fun CoverButtons(e: Entity, vm: MainViewModel) {
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        FilledTonalButton(onClick = { vm.call(e, "open_cover") }) { Text("▲ 開") }
        if (e.canStop) FilledTonalButton(onClick = { vm.call(e, "stop_cover") }) { Text("■") }
        FilledTonalButton(onClick = { vm.call(e, "close_cover") }) { Text("▼ 閉") }
    }
}

@Composable
private fun CoverPositionSlider(e: Entity, vm: MainViewModel) {
    val pos = (e.attributes.num("current_position") ?: 0.0).toFloat()
    ValueSlider(pos, 0f..100f, label = { "開き具合 ${it.roundToInt()}%" }) { v ->
        vm.call(e, "set_cover_position", JSONObject().put("position", v.roundToInt()))
    }
}

/**
 * タイル用のエアコンの操作（小さくまとめる）：設定温度の −／＋ と、運転モード・風量の切り替えボタン。
 * 風向きなどは、名前をタップしたときの詳細パネルで変える。
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun ClimateTileControls(e: Entity, vm: MainViewModel) {
    val single = e.attributes.num("temperature")
    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        if (e.state != "off" && single != null) {
            CompactStepper(single, e.attributes.num("min_temp") ?: 16.0, e.attributes.num("max_temp") ?: 32.0,
                e.attributes.num("target_temp_step") ?: 0.5) {
                vm.call(e, "set_temperature", JSONObject().put("temperature", it))
            }
        }
        MenuButton("運転", e.state, e.attributes.strings("hvac_modes"), ::hvacLabel) {
            vm.call(e, "set_hvac_mode", JSONObject().put("hvac_mode", it))
        }
        if (e.state != "off") {
            MenuButton("風量", e.attributes.optString("fan_mode"), e.attributes.strings("fan_modes"), ::fanModeLabel) {
                vm.call(e, "set_fan_mode", JSONObject().put("fan_mode", it))
            }
        }
    }
    // 冷暖自動（上下限）の機種は、今までどおりの大きな表示
    if (e.state != "off" && single == null) TemperatureControls(e, vm)
}

/** 小さな −／＋（タイル用）。連打しても最後に押してから少し待ってまとめて送る */
@Composable
private fun CompactStepper(value: Double, min: Double, max: Double, step: Double, onSet: (Double) -> Unit) {
    var pending by remember(value) { mutableStateOf<Double?>(null) }
    val shown = pending ?: value
    LaunchedEffect(pending) {
        val p = pending ?: return@LaunchedEffect
        delay(700)
        onSet(p)
    }
    fun snap(v: Double) = (Math.round(v / step) * step).coerceIn(min, max)
    val pad = androidx.compose.foundation.layout.PaddingValues(0.dp)
    Row(verticalAlignment = Alignment.CenterVertically) {
        FilledTonalButton(onClick = { pending = snap(shown - step) }, enabled = shown > min, contentPadding = pad,
            modifier = Modifier.size(48.dp).semantics { contentDescription = "設定温度を下げる" }) {
            Text("−", fontSize = 20.sp)
        }
        // UI-011：数字が何の値かを、数字のすぐ上に書く（下限・上限では「最低」「最高」と出す）
        Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.padding(horizontal = 8.dp)) {
            Text(if (shown <= min) "設定温度（最低）" else if (shown >= max) "設定温度（最高）" else "設定温度", fontSize = 12.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
            Text("${fmt(shown)}℃", fontSize = 22.sp, style = androidx.compose.ui.text.TextStyle(fontFeatureSettings = "tnum"))
        }
        FilledTonalButton(onClick = { pending = snap(shown + step) }, enabled = shown < max, contentPadding = pad,
            modifier = Modifier.size(48.dp).semantics { contentDescription = "設定温度を上げる" }) {
            Text("＋", fontSize = 20.sp)
        }
    }
}

/** 押すと選択肢が出るボタン（運転モード・風量など）。選択肢が無ければ出さない */
@Composable
private fun MenuButton(title: String, selected: String, options: List<String>, label: (String) -> String, onSelect: (String) -> Unit) {
    if (options.isEmpty()) return
    var open by remember { mutableStateOf(false) }
    Box {
        androidx.compose.material3.OutlinedButton(
            onClick = { open = true },
            contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 10.dp, vertical = 0.dp),
            modifier = Modifier.heightIn(min = 48.dp),
        ) {
            Text("$title：" + (selected.takeIf { it.isNotBlank() && it != "null" }?.let(label) ?: "－") + " ▾", maxLines = 1)
        }
        androidx.compose.material3.DropdownMenu(expanded = open, onDismissRequest = { open = false }) {
            options.forEach { o ->
                androidx.compose.material3.DropdownMenuItem(
                    text = { Text((if (o == selected) "✓ " else "　") + label(o)) },
                    onClick = { open = false; if (o != selected) onSelect(o) },
                )
            }
        }
    }
}

/** エアコンの設定温度。冷暖自動（上下限）にも対応 */
@Composable
private fun TemperatureControls(e: Entity, vm: MainViewModel) {
    if (e.state == "off") return
    val step = e.attributes.num("target_temp_step") ?: 0.5
    val min = e.attributes.num("min_temp") ?: 16.0
    val max = e.attributes.num("max_temp") ?: 32.0
    val single = e.attributes.num("temperature")
    val low = e.attributes.num("target_temp_low")
    val high = e.attributes.num("target_temp_high")
    when {
        single != null -> TempStepper("設定温度", single, min, max, step) {
            vm.call(e, "set_temperature", JSONObject().put("temperature", it))
        }
        low != null && high != null -> {
            TempStepper("下限", low, min, high, step) {
                vm.call(e, "set_temperature", JSONObject().put("target_temp_low", it).put("target_temp_high", high))
            }
            TempStepper("上限", high, low, max, step) {
                vm.call(e, "set_temperature", JSONObject().put("target_temp_low", low).put("target_temp_high", it))
            }
        }
    }
}

/** −／＋を連打しても、最後に押してから少し待ってまとめて送る */
@Composable
private fun TempStepper(label: String, value: Double, min: Double, max: Double, step: Double, onSet: (Double) -> Unit) {
    var pending by remember(value) { mutableStateOf<Double?>(null) }
    val shown = pending ?: value
    LaunchedEffect(pending) {
        val p = pending ?: return@LaunchedEffect
        delay(700)
        onSet(p)
    }
    fun snap(v: Double) = (Math.round(v / step) * step).coerceIn(min, max)
    Text(label, style = MaterialTheme.typography.labelLarge)
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.Center, modifier = Modifier.fillMaxWidth()) {
        // −／＋ でも、数字の入力でも変えられる
        NumField(shown, { pending = snap(it) }, step = step, min = min, max = max, big = true)
    }
}

@OptIn(ExperimentalLayoutApi::class, ExperimentalMaterial3Api::class)
@Composable
private fun ChipGroup(
    title: String?,
    options: List<String>,
    selected: String?,
    label: (String) -> String,
    onSelect: (String) -> Unit,
) {
    if (options.isEmpty()) return
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        title?.let { Text(it, style = MaterialTheme.typography.labelLarge) }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            options.forEach { o ->
                FilterChip(
                    selected = o == selected,
                    onClick = { onSelect(o) },
                    label = { Text(label(o)) },
                    colors = androidx.compose.material3.FilterChipDefaults.filterChipColors(
                        selectedContainerColor = MaterialTheme.colorScheme.primary,
                        selectedLabelColor = MaterialTheme.colorScheme.onPrimary,
                    ),
                )
            }
        }
    }
}

@Composable
fun SwitchRow(label: String, checked: Boolean, sub: String? = null, onChange: (Boolean) -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.weight(1f)) {
            Text(label, style = MaterialTheme.typography.bodyLarge)
            sub?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
        }
        Switch(checked = checked, onCheckedChange = onChange)
    }
}

// ---------- 表示名 ----------

fun domainLabel(domain: String) = when (domain) {
    "light" -> "照明"
    "switch" -> "スイッチ"
    "fan" -> "ファン"
    "cover" -> "カーテン・シャッター"
    "climate" -> "エアコン"
    "input_boolean" -> "切り替え"
    "scene" -> "シーン"
    "script" -> "スクリプト"
    "binary_sensor" -> "センサー"
    "person" -> "人"
    "device_tracker" -> "位置"
    "lock" -> "鍵"
    "humidifier" -> "加湿器"
    "media_player" -> "テレビ・音響"
    "vacuum" -> "ロボット掃除機"
    "button" -> "ボタン"
    "camera" -> "カメラ"
    "automation" -> "自動化"
    else -> domain
}

fun hvacLabel(m: String) = when (m) {
    "off" -> "停止"
    "heat" -> "暖房"
    "cool" -> "冷房"
    "auto" -> "自動"
    "heat_cool" -> "冷暖自動"
    "dry" -> "除湿"
    "fan_only" -> "送風"
    else -> m
}

fun fanModeLabel(m: String) = when (m.lowercase()) {
    "auto" -> "自動"
    "low" -> "弱"
    "medium", "middle", "mid" -> "中"
    "high" -> "強"
    "quiet", "silent" -> "静音"
    "turbo", "strong", "powerful" -> "パワフル"
    "on" -> "オン"
    "off" -> "オフ"
    else -> m
}

fun swingLabel(m: String) = when (m.lowercase()) {
    "off" -> "固定"
    "on" -> "スイング"
    "vertical" -> "上下"
    "horizontal" -> "左右"
    "both" -> "上下左右"
    else -> m
}

fun presetLabel(m: String) = when (m.lowercase()) {
    "none" -> "なし"
    "eco" -> "エコ"
    "away" -> "外出"
    "home" -> "在宅"
    "boost" -> "ブースト"
    "comfort" -> "快適"
    "sleep" -> "おやすみ"
    "activity" -> "活動"
    "auto" -> "自動"
    "natural", "nature" -> "自然風"
    else -> m
}

fun stateLabel(e: Entity): String {
    if (e.state == "unavailable") return "利用できません"
    if (e.state == "unknown") return "不明"
    return when (e.domain) {
        "scene", "script" -> "タップで実行"
        "button" -> "タップで押す"
        "media_player" -> mediaStateText(e)
        "lock" -> when (e.state) {
            "locked" -> "施錠"
            "unlocked" -> "解錠"
            "locking" -> "施錠しています…"
            "unlocking" -> "解錠しています…"
            "jammed" -> "引っかかっています"
            "open" -> "開いています"
            else -> e.state
        }
        "vacuum" -> when (e.state) {
            "cleaning" -> "掃除中"
            "docked" -> "充電台"
            "returning" -> "充電台へ戻っています"
            "idle" -> "待機中"
            "paused" -> "一時停止"
            "error" -> "エラー"
            else -> e.state
        } + (e.attributes.num("battery_level")?.let { "・電池 ${it.roundToInt()}%" } ?: "")
        "humidifier" -> (if (e.state == "on") "オン" else "オフ") +
            (e.attributes.num("current_humidity")?.let { "・湿度 ${it.roundToInt()}%" } ?: "") +
            (if (e.state == "on") e.attributes.num("humidity")?.let { "（設定 ${it.roundToInt()}%）" } ?: "" else "")
        "cover" -> when (e.state) {
            "open" -> "開"
            "closed" -> "閉"
            "opening" -> "開いています…"
            "closing" -> "閉じています…"
            else -> e.state
        }
        "climate" -> {
            val cur = e.attributes.num("current_temperature")
            if (cur == null) hvacLabel(e.state) else "${hvacLabel(e.state)}・室温 ${fmt(cur)}℃"
        }
        "light" -> if (e.state == "on") {
            e.attributes.num("brightness")?.let { "オン ${(it / 255 * 100).roundToInt()}%" } ?: "オン"
        } else "オフ"
        else -> when (e.state) {
            "on" -> "オン"
            "off" -> "オフ"
            // 時刻のセンサー（次の日の出・最後に動いた時刻など）は日本時間で出す
            else -> localTimeText(e.state) ?: e.state
        }
    }
}

// ---------- SwitchBot など（Home Assistant 経由）：鍵・ロボット掃除機・加湿器 ----------

/** 鍵：施錠はすぐ。解錠は確かめてから */
@Composable
fun LockControls(e: Entity, vm: MainViewModel, compact: Boolean = false) {
    var confirm by remember { mutableStateOf(false) }
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
        androidx.compose.material3.OutlinedButton(
            onClick = { vm.call(e, "lock") }, enabled = e.state != "locked",
            modifier = Modifier.weight(1f).heightIn(min = 48.dp),
        ) { Text("🔒 施錠") }
        androidx.compose.material3.OutlinedButton(
            onClick = { confirm = true }, enabled = e.state != "unlocked",
            modifier = Modifier.weight(1f).heightIn(min = 48.dp),
        ) { Text("🔓 解錠") }
    }
    if (confirm) {
        androidx.compose.material3.AlertDialog(
            onDismissRequest = { confirm = false },
            title = { Text("「${e.name}」を解錠しますか？") },
            text = { Text("鍵が開きます。") },
            confirmButton = { androidx.compose.material3.TextButton(onClick = { confirm = false; vm.call(e, "unlock") }) { Text("解錠する") } },
            dismissButton = { androidx.compose.material3.TextButton(onClick = { confirm = false }) { Text("やめる") } },
        )
    }
    if (!compact && e.state == "jammed") Text("鍵が引っかかっています。扉の様子を確かめてください。", color = MaterialTheme.colorScheme.error)
}

/** ロボット掃除機：始める・止める・戻す */
@Composable
fun VacuumControls(e: Entity, vm: MainViewModel, compact: Boolean = false) {
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
        if (e.state == "cleaning") {
            androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "pause") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text("⏸️ 止める") }
        } else {
            androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "start") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text("▶️ 掃除") }
        }
        androidx.compose.material3.OutlinedButton(
            onClick = { vm.call(e, "return_to_base") }, enabled = e.state != "docked",
            modifier = Modifier.weight(1f).heightIn(min = 48.dp),
        ) { Text("⌂ 戻す") }
    }
    if (!compact) {
        androidx.compose.material3.TextButton(onClick = { vm.call(e, "locate") }) { Text("🔔 場所を知らせる（音を鳴らす）") }
    }
}

/** 加湿器：湿度とモード */
@Composable
fun HumidifierControls(e: Entity, vm: MainViewModel) {
    val lo = e.attributes.num("min_humidity") ?: 30.0
    val hi = e.attributes.num("max_humidity") ?: 80.0
    e.attributes.num("humidity")?.let { cur ->
        var v by remember(cur) { mutableStateOf(cur.toFloat()) }
        Text("湿度の設定：${v.roundToInt()}%", style = MaterialTheme.typography.titleMedium)
        androidx.compose.material3.Slider(
            value = v, onValueChange = { v = it }, valueRange = lo.toFloat()..hi.toFloat(),
            onValueChangeFinished = { vm.call(e, "set_humidity", JSONObject().put("humidity", v.roundToInt())) },
            modifier = Modifier.semantics { contentDescription = "湿度の設定" },
        )
    }
    ChipGroup("モード", e.attributes.strings("available_modes"), e.attributes.optString("mode"), ::presetLabel) {
        vm.call(e, "set_mode", JSONObject().put("mode", it))
    }
}

// ---------- テレビ・音響（Home Assistant の media_player：テレビの連携・SwitchBot の赤外線のテレビなど） ----------

private fun mediaHas(e: Entity, bit: Int): Boolean {
    val f = e.attributes.num("supported_features")?.toInt() ?: return true // わからないときは出す
    return f and bit != 0
}

fun mediaStateText(e: Entity): String {
    val a = e.attributes
    val st = when (e.state) {
        "off" -> "電源オフ"
        "standby" -> "待機中"
        "on", "idle" -> "電源オン"
        "playing" -> "再生中"
        "paused" -> "一時停止"
        "buffering" -> "読み込み中"
        else -> e.state
    }
    if (!e.isOn) return st
    val src = a.optString("source").takeIf { it.isNotBlank() && it != "null" }
    val vol = a.num("volume_level")?.let { "音量 ${(it * 100).roundToInt()}" }
    val muted = if (a.optBoolean("is_volume_muted")) "消音" else null
    val title = a.optString("media_title").takeIf { it.isNotBlank() && it != "null" }
    return listOfNotNull(st, src, title, muted ?: vol).joinToString("・")
}

/** テレビ：音量・消音・入力・再生。compact はタイルの中（音量と消音だけ） */
@Composable
fun MediaControls(e: Entity, vm: MainViewModel, compact: Boolean) {
    val a = e.attributes
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        if (mediaHas(e, 1024) || mediaHas(e, 4)) {
            androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "volume_down") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp).semantics { contentDescription = "音量を下げる" }) { Text("🔉 −") }
            androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "volume_up") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp).semantics { contentDescription = "音量を上げる" }) { Text("🔊 ＋") }
        }
        if (mediaHas(e, 8)) {
            val muted = a.optBoolean("is_volume_muted")
            androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "volume_mute", JSONObject().put("is_volume_muted", !muted)) },
                modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text(if (muted) "🔈 消音を解除" else "🔇 消音") }
        }
    }
    if (compact) return
    if (mediaHas(e, 4)) a.num("volume_level")?.let { lv ->
        var v by remember(lv) { mutableStateOf((lv * 100).toFloat()) }
        Text("音量：${v.roundToInt()}", style = MaterialTheme.typography.titleMedium)
        androidx.compose.material3.Slider(
            value = v, onValueChange = { v = it }, valueRange = 0f..100f,
            onValueChangeFinished = { vm.call(e, "volume_set", JSONObject().put("volume_level", (v / 100f).toDouble())) },
            modifier = Modifier.semantics { contentDescription = "音量" },
        )
    }
    // 再生・チャンネル（前・次）
    val prev = mediaHas(e, 16); val next = mediaHas(e, 32); val play = mediaHas(e, 1) || mediaHas(e, 16384)
    if (prev || next || play) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
            if (prev) androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "media_previous_track") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text("⏮️ 前") }
            if (play) androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "media_play_pause") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text(if (e.state == "playing") "⏸️ 一時停止" else "▶️ 再生") }
            if (next) androidx.compose.material3.OutlinedButton(onClick = { vm.call(e, "media_next_track") }, modifier = Modifier.weight(1f).heightIn(min = 48.dp)) { Text("次 ⏭️") }
        }
    }
    // 入力の切り替え（HDMI・地デジ・アプリなど）
    if (mediaHas(e, 2048)) {
        ChipGroup("入力", a.strings("source_list"), a.optString("source"), { it }) {
            vm.call(e, "select_source", JSONObject().put("source", it))
        }
    }
    // 音の出し方（サウンドモード）
    ChipGroup("音の出し方", a.strings("sound_mode_list"), a.optString("sound_mode"), { it }) {
        vm.call(e, "select_sound_mode", JSONObject().put("sound_mode", it))
    }
}
