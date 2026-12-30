package jp.home.panel

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import org.json.JSONObject
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

@Composable
fun App(vm: MainViewModel, onMic: () -> Unit, onEnableWake: () -> Unit) {
    val screen by vm.screen.collectAsState()
    Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
        when (val s = screen) {
            Screen.Loading -> Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                CircularProgressIndicator()
            }
            Screen.Login -> LoginScreen(vm)
            is Screen.Blocked -> BlockedScreen(s.reason, vm)
            Screen.Home -> HomeScreen(vm, onMic, onEnableWake)
        }
        // スクリーンセーバーとアラームは、設定画面などどの画面の上にも出す
        EntityInfoDialog(vm)
        ThermoDetailDialog(vm)
        CameraViewer(vm)
        ScreensaverOverlay(vm)
        AlarmOverlay(vm)
    }
}

// ================= ログイン =================

@Composable
private fun LoginScreen(vm: MainViewModel) {
    var url by rememberSaveable { mutableStateOf(vm.savedUrl.ifEmpty { "http://192.168.1.10:8123" }) }
    var user by rememberSaveable { mutableStateOf("") }
    var pass by rememberSaveable { mutableStateOf("") }
    var otp by rememberSaveable { mutableStateOf("") }
    val busy by vm.loginBusy.collectAsState()
    val error by vm.loginError.collectAsState()
    val needOtp by vm.needOtp.collectAsState()
    val field = Modifier.widthIn(max = 480.dp).fillMaxWidth()

    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(24.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Spacer(Modifier.heightIn(min = 24.dp))
        Text("ホームパネル", style = MaterialTheme.typography.headlineMedium)
        Text(
            "最初の1回だけ、家の中で Home Assistant にログインします。\n" +
                "パスワードは保存せず、ログイン情報は端末内に暗号化して保存します。",
            style = MaterialTheme.typography.bodyMedium,
            modifier = field,
        )
        OutlinedTextField(
            url, { url = it }, modifier = field, singleLine = true,
            label = { Text("Home Assistant のURL（家の中のアドレス）") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        OutlinedTextField(user, { user = it }, modifier = field, singleLine = true, label = { Text("ユーザー名") })
        OutlinedTextField(
            pass, { pass = it }, modifier = field, singleLine = true, label = { Text("パスワード") },
            visualTransformation = PasswordVisualTransformation(),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
        )
        if (needOtp) {
            OutlinedTextField(
                otp, { otp = it }, modifier = field, singleLine = true, label = { Text("2段階認証コード") },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
            )
        }
        error?.let { Text(it, color = MaterialTheme.colorScheme.error, modifier = field) }
        Button(
            onClick = { vm.login(url, user, pass, otp) },
            enabled = !busy && user.isNotBlank() && pass.isNotBlank(),
            modifier = field.heightIn(min = 52.dp),
        ) {
            if (busy) CircularProgressIndicator(Modifier.size(20.dp), strokeWidth = 2.dp) else Text("ログイン")
        }
    }
}

// ================= 接続できないとき =================

@Composable
private fun BlockedScreen(reason: String, vm: MainViewModel) {
    var remoteInput by rememberSaveable { mutableStateOf(vm.remoteUrl.value) }
    var error by remember { mutableStateOf<String?>(null) }
    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(32.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp, Alignment.CenterVertically),
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Text("🏠", fontSize = 56.sp)
        Text("Home Assistant に接続できません", style = MaterialTheme.typography.titleLarge)
        Text(reason, style = MaterialTheme.typography.bodyLarge)
        Button(onClick = vm::start) { Text("もう一度試す") }
        OutlinedTextField(
            remoteInput, { remoteInput = it; error = null },
            modifier = Modifier.widthIn(max = 480.dp).fillMaxWidth(),
            singleLine = true,
            label = { Text("外出先用URL（https://xxxx.ui.nabu.casa）") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
        TextButton(onClick = { error = vm.saveRemoteUrl(remoteInput) }) { Text("外出先用URLを保存して接続") }
        TextButton(onClick = vm::logout) { Text("ログアウト") }
    }
}

// ================= ホーム =================

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun HomeScreen(vm: MainViewModel, onMic: () -> Unit, onEnableWake: () -> Unit) {
    val entities by vm.entities.collectAsState()
    val conn by vm.conn.collectAsState()
    val route by vm.route.collectAsState()
    val message by vm.message.collectAsState()
    val voice by vm.voice.collectAsState()
    val lastDone by vm.lastDone.collectAsState()
    val micLive by vm.micLive.collectAsState()
    val wake by vm.wakeEnabled.collectAsState()
    val weather by vm.weather.collectAsState()
    val forecast by vm.forecast.collectAsState()
    val rooms by vm.rooms.collectAsState()
    val overrides by vm.roomOverrides.collectAsState()
    val thermos by vm.thermos.collectAsState()
    val areas by vm.entityAreas.collectAsState()
    val groupRooms by vm.groupRooms.collectAsState()
    val roomFilter by vm.roomFilter.collectAsState()

    var showSettings by rememberSaveable { mutableStateOf(false) }
    // 設定を開いたときに、最初に出すページ（はじめての設定の案内から）
    var settingsPage by rememberSaveable { mutableStateOf<String?>(null) }
    val simple by vm.simpleMode.collectAsState()
    var showAuto by rememberSaveable { mutableStateOf(false) }
    var showTimers by rememberSaveable { mutableStateOf(false) }
    var showCalendar by rememberSaveable { mutableStateOf(false) }
    var showEnergy by rememberSaveable { mutableStateOf(false) }
    var showEnergyDetail by rememberSaveable { mutableStateOf(false) }
    // 初めてホーム画面を開いたときは使い方を自動で表示
    var showHelp by rememberSaveable { mutableStateOf(!vm.helpShown) }
    var detailId by rememberSaveable { mutableStateOf<String?>(null) }
    var text by remember { mutableStateOf("") }

    BackHandler(enabled = showSettings || showHelp || showAuto) {
        if (showHelp) vm.helpShown = true
        showSettings = false
        showHelp = false
        showAuto = false
    }
    if (showAuto) {
        AutomationScreen(vm, onClose = { showAuto = false })
        return
    }
    if (showHelp) {
        HelpScreen(vm, onClose = { showHelp = false; vm.helpShown = true })
        return
    }
    if (showSettings) {
        SettingsScreen(vm, onClose = { showSettings = false; settingsPage = null }, onEnableWake = onEnableWake, initialPage = settingsPage)
        return
    }

    // スマートフォンなど幅の狭い画面
    val compact = androidx.compose.ui.platform.LocalConfiguration.current.screenWidthDp < 600
    val profiles by vm.profiles.collectAsState()
    val profile by vm.activeProfile.collectAsState()
    val clockShown = profile.sections.any { it.section == HomeSection.CLOCK && it.visible }
    val mic: @Composable () -> Unit = {
        MicControl(
            voice = voice,
            micLevel = micLive,
            waiting = wake && route?.remote == false,
            enabled = conn == Conn.CONNECTED,
            onMic = onMic,
            compact = compact,
        )
    }

    val full: (androidx.compose.foundation.lazy.grid.LazyGridItemSpanScope) -> GridItemSpan =
        { GridItemSpan(it.maxLineSpan) }

    // 1画面に収める並べ方（横向きのタブレット）：左に時計・電気・温度・予定、右に部屋ごとのカード
    val homeLayout by vm.homeLayout.collectAsState()
    val cfg = androidx.compose.ui.platform.LocalConfiguration.current
    val fit = !simple && when (homeLayout) {
        "fit" -> cfg.screenWidthDp >= 600
        "normal" -> false
        else -> cfg.screenWidthDp >= 840 && cfg.screenWidthDp > cfg.screenHeightDp
    }
    val topBar: @Composable () -> Unit = {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(if (compact) 0.dp else 4.dp)) {
            ConnectionBadge(conn, route, showLabel = !compact)
            if (profiles.size > 1) ProfileSwitcher(profiles, profile) { vm.switchProfile(it) }
            Spacer(Modifier.weight(1f))
            CtlModeButton(vm, compact)
            ClimateQuickButton(vm, compact)
            if (!clockShown) mic()
            TopButton("？", "使い方", compact) { showHelp = true }
            TopButton("⏱️", "タイマー", compact) { showTimers = true }
            TopButton("⏰", "自動化", compact) { showAuto = true }
            TopButton("⚙️", "設定", compact) { showSettings = true }
        }
    }
    val roomClimate: (Room, List<Entity>) -> String = { room, list ->
        val t = thermos.firstOrNull { it.tempEntity != null && roomKeyOf(it.tempEntity, overrides, areas, rooms) == room.key && it.temperature != null }
        val ac = if (t == null) list.firstOrNull { it.domain == "climate" && it.attributes.num("current_temperature") != null } else null
        listOfNotNull(
            (t?.temperature ?: ac?.attributes?.num("current_temperature"))?.let { "🌡️${fmt(Math.round(it * 10) / 10.0)}℃" },
            (t?.humidity ?: ac?.attributes?.num("current_humidity"))?.let { "💧${Math.round(it)}%" },
        ).joinToString(" ")
    }

    // 上の端で下に引っぱると、機器の状態・電気・予定などを読み直す
    val refreshing by vm.refreshing.collectAsState()
    androidx.compose.material3.pulltorefresh.PullToRefreshBox(isRefreshing = refreshing, onRefresh = { vm.refreshAll() }, modifier = Modifier.fillMaxSize()) {
    if (fit) {
        Column(Modifier.fillMaxSize().padding(horizontal = 12.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            topBar()
            UpdateCard(vm, showWhenIdle = false)
            SetupGuideCard(vm) { p -> settingsPage = p; showSettings = true }
            message?.let { m -> Text(m, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
            Row(Modifier.weight(1f).fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                val visible = profile.sections.filter { it.visible }
                // 左：要点だけ（電気は小さい表示）
                Column(
                    Modifier.width(if (cfg.screenWidthDp >= 1100) 340.dp else 300.dp).fillMaxHeight().verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    visible.forEach { sp ->
                        when (sp.section) {
                            HomeSection.CLOCK -> ClockWeather(weather, forecast) { mic() }
                            HomeSection.ENERGY -> EnergySummaryCard(vm, onOpen = { showEnergyDetail = true }, dense = true)
                            HomeSection.THERMO -> ThermoStrip(vm)
                            HomeSection.CALENDAR -> CalendarStrip(vm, onOpen = { showCalendar = true })
                            HomeSection.TIMERS -> TimerStrip(vm, onOpen = { showTimers = true })
                            HomeSection.AUTOMATIONS -> AutomationQuick(vm)
                            HomeSection.DEVICES -> {}
                        }
                    }
                }
                // 右：機器（部屋ごとのカードを横に並べる）
                Column(
                    Modifier.weight(1f).fillMaxHeight().verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    GroupButtons(vm, compact)
                    if (visible.any { it.section == HomeSection.DEVICES }) {
                        if (entities.isEmpty()) {
                            Box(Modifier.fillMaxWidth().padding(32.dp), contentAlignment = Alignment.Center) {
                                if (conn == Conn.CONNECTED) Text("表示する機器がありません（⚙️ 設定 から選べます）") else CircularProgressIndicator()
                            }
                        } else {
                            val keyOf = { e: Entity -> roomKeyOf(e.entityId, overrides, areas, rooms) }
                            val secs = groupByRoom(entities, rooms, keyOf)
                            RoomMasonry(if (secs.size > 1) secs else listOf(null to entities), roomClimate, vm) { detailId = it.entityId }
                        }
                    }
                }
            }
        }
    } else
    LazyVerticalGrid(
        columns = GridCells.Adaptive(if (compact) 150.dp else 140.dp),
        contentPadding = PaddingValues(if (compact) 8.dp else 12.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
        modifier = Modifier.fillMaxSize(),
    ) {
        // ---- 上部：接続状態・表示のユーザー・ボタン（いつも表示） ----
        item(span = { full(this) }) { topBar() }
        item(span = { full(this) }) { UpdateCard(vm, showWhenIdle = false) }
        item(span = { full(this) }) { SetupGuideCard(vm) { p -> settingsPage = p; showSettings = true } }
        item(span = { full(this) }) { GroupButtons(vm, compact) }
        message?.let { m ->
            item(span = { full(this) }) {
                Text(m, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }
        }

        // ---- 選んでいるユーザーの並び順で表示 ----
        // ---- かんたん表示：時計と電気の様子、大きなボタンだけ ----
        if (simple) {
            if (clockShown) item(span = { full(this) }) { ClockWeather(weather, forecast) { mic() } }
            item(span = { full(this) }) { EnergySummaryCard(vm, onOpen = { showEnergyDetail = true }) }
            val big = entities.filter { it.domain in simpleDomains() }
            if (big.isEmpty()) {
                item(span = { full(this) }) { Text("かんたん表示に出せる機器（照明・エアコン・スイッチなど）がありません（⚙️ 設定 → 部屋と機器 で選べます）") }
            }
            items(big, key = { "s_" + it.entityId }) { e -> SimpleTile(e, vm) }
            item(span = { full(this) }) {
                TextButton(onClick = { vm.setSimpleMode(false) }) { Text("くわしい表示に戻す") }
            }
        }
        profile.sections.filter { it.visible && !simple }.forEach { sp ->
            when (sp.section) {
                HomeSection.CLOCK -> item(span = { full(this) }) { ClockWeather(weather, forecast) { mic() } }
                HomeSection.THERMO -> item(span = { full(this) }) { ThermoStrip(vm) }
                HomeSection.CALENDAR -> item(span = { full(this) }) { CalendarStrip(vm, onOpen = { showCalendar = true }) }
                HomeSection.TIMERS -> item(span = { full(this) }) { TimerStrip(vm, onOpen = { showTimers = true }) }
                HomeSection.AUTOMATIONS -> item(span = { full(this) }) { AutomationQuick(vm) }
                HomeSection.ENERGY -> item(span = { full(this) }) {
                    // 要点だけ。くわしい情報（今までの表示すべて）は押すと開く
                    EnergySummaryCard(vm, onOpen = { showEnergyDetail = true })
                }
                HomeSection.DEVICES -> {
                    // UI-009：いちばんよく使う「機器の操作」を見出しで分かるように（並び順・中身は今までどおり）
                    item(span = { full(this) }, key = "dev_head") {
                        Column(Modifier.padding(top = 10.dp)) {
                            androidx.compose.material3.HorizontalDivider()
                            Text("🏠 機器の操作", style = MaterialTheme.typography.titleLarge, modifier = Modifier.padding(top = 8.dp))
                        }
                    }
                    if (entities.isEmpty()) {
                        item(span = { full(this) }) {
                            Box(Modifier.fillMaxWidth().padding(32.dp), contentAlignment = Alignment.Center) {
                                if (conn == Conn.CONNECTED) {
                                    Text("表示する機器がありません（⚙️ 設定 から選べます）")
                                } else {
                                    CircularProgressIndicator()
                                }
                            }
                        }
                    }
                    // 部屋ごとの見出しと絞り込み
                    val keyOf = { e: Entity -> roomKeyOf(e.entityId, overrides, areas, rooms) }
                    val present = groupByRoom(entities, rooms, keyOf).map { it.first }
                    val activeFilter = roomFilter?.takeIf { f -> present.any { it.key == f } }
                    if (present.size > 1) {
                        item(span = { full(this) }) {
                            RoomFilterRow(present, activeFilter) { vm.setRoomFilter(it) }
                        }
                    }
                    val shown = if (activeFilter == null) entities else entities.filter { keyOf(it) == activeFilter }
                    val sections: List<Pair<Room?, List<Entity>>> =
                        if (groupRooms && present.size > 1) groupByRoom(shown, rooms, keyOf) else listOf(null to shown)
                    sections.forEach { (room, list) ->
                        if (room != null) {
                            item(span = { full(this) }, key = "room_" + room.key) {
                                // 部屋の温度・湿度（その部屋の温度計。無ければエアコンの室温）
                                val t = thermos.firstOrNull { it.tempEntity != null && roomKeyOf(it.tempEntity, overrides, areas, rooms) == room.key && it.temperature != null }
                                val ac = if (t == null) list.firstOrNull { it.domain == "climate" && it.attributes.num("current_temperature") != null } else null
                                val climate = listOfNotNull(
                                    (t?.temperature ?: ac?.attributes?.num("current_temperature"))?.let { "🌡️ ${fmt(Math.round(it * 10) / 10.0)}℃" },
                                    (t?.humidity ?: ac?.attributes?.num("current_humidity"))?.let { "💧 ${Math.round(it)}%" },
                                ).joinToString("　")
                                Row(verticalAlignment = Alignment.Bottom, modifier = Modifier.padding(top = 8.dp)) {
                                    Text(room.name, style = MaterialTheme.typography.titleMedium, color = MaterialTheme.colorScheme.primary)
                                    if (climate.isNotEmpty()) {
                                        Text(
                                            "　$climate" + if (ac != null) "（エアコン）" else "",
                                            style = MaterialTheme.typography.titleSmall,
                                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                                        )
                                    }
                                }
                            }
                        }
                        items(
                            list,
                            key = { it.entityId },
                            span = { GridItemSpan(if (isWide(it)) minOf(2, maxLineSpan) else 1) },
                        ) { e ->
                            EntityTile(e, vm, onDetail = { detailId = e.entityId })
                        }
                    }
                }
            }
        }
    }
    }

    RemoteAskDialog(vm)
    if (showTimers) TimerDialog(vm, onDismiss = { showTimers = false })
    if (showCalendar) CalendarDialog(vm, onDismiss = { showCalendar = false })
    if (showEnergyDetail) EnergyDetailDialog(vm, onOpenEnergy = { showEnergy = true }, onDismiss = { showEnergyDetail = false })
    if (showEnergy) EnergyDialog(vm, onDismiss = { showEnergy = false })
    VoicePopup(vm)

    val detail = detailId?.let { id -> entities.firstOrNull { it.entityId == id } }
    if (detail != null) {
        ModalBottomSheet(
            onDismissRequest = { detailId = null },
            sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        ) {
            // UI-020：「閉じる」は上に固定し、内容だけをスクロールする
            Row(Modifier.fillMaxWidth().padding(horizontal = 12.dp), horizontalArrangement = Arrangement.End) {
                TextButton(onClick = { detailId = null }, modifier = Modifier.heightIn(min = 48.dp)) { Text("✕ 閉じる") }
            }
            EntityDetail(detail, vm)
        }
    }
}

@OptIn(ExperimentalLayoutApi::class, ExperimentalMaterial3Api::class)
@Composable
private fun RoomFilterRow(rooms: List<Room>, selected: String?, onSelect: (String?) -> Unit) {
    // UI-012：部屋が多くても何行にも増えないよう、横にスクロールする1行にする。選んでいる部屋は ✓ と色で示す
    Row(
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
    ) {
        FilterChip(selected = selected == null, onClick = { onSelect(null) }, label = { Text(if (selected == null) "✓ すべて" else "すべて") })
        rooms.forEach { r ->
            FilterChip(selected = selected == r.key, onClick = { onSelect(r.key) }, label = { Text(if (selected == r.key) "✓ ${r.name}" else r.name) })
        }
    }
}

@Composable
private fun TopButton(icon: String, label: String, compact: Boolean, onClick: () -> Unit) {
    if (compact) {
        // 狭い画面でも、アイコンだけにせず短い名前を下に出す（UI-001）。押せる大きさは 48dp 以上（UI-002）
        TextButton(
            onClick = onClick,
            contentPadding = PaddingValues(horizontal = 4.dp, vertical = 2.dp),
            modifier = Modifier.heightIn(min = 52.dp).widthIn(min = 52.dp)
                .then(Modifier.semantics { contentDescription = label }),
        ) {
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                Text(icon, fontSize = 20.sp, lineHeight = 22.sp)
                Text(label, fontSize = 12.sp, lineHeight = 14.sp, maxLines = 1)
            }
        }
    } else {
        TextButton(onClick = onClick) { Text("$icon $label") }
    }
}

/** 操作の経路の切り替え（対応付けた機器があるときだけ出す） */
@Composable
private fun ClimateQuickButton(vm: MainViewModel, compact: Boolean) {
    val rules by vm.climateRules.collectAsState()
    val enabled by vm.climateEnabled.collectAsState()
    val all by vm.allEntities.collectAsState()
    val onServer by vm.climateOnServer.collectAsState()
    val server by vm.climateServer.collectAsState()
    val local by vm.climateStatus.collectAsState()
    val active = rules.filter { it.enabled }
    if (active.isEmpty()) return
    var open by remember { mutableStateOf(false) }
    var detail by remember { mutableStateOf<String?>(null) }
    TextButton(onClick = { open = true; if (onServer) vm.loadClimateServer() }, contentPadding = PaddingValues(horizontal = 6.dp)) {
        Text(if (compact) (if (enabled) "❄️" else "❄️✕") else "❄️ 自動調整：" + if (enabled) "オン" else "オフ",
            style = MaterialTheme.typography.labelLarge,
            color = if (enabled) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurfaceVariant)
    }
    if (open) {
        androidx.compose.material3.AlertDialog(
            onDismissRequest = { open = false },
            title = { Text("エアコンの自動温度調整") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("全体", style = MaterialTheme.typography.titleMedium, modifier = Modifier.weight(1f))
                        Text(if (enabled) "オン" else "オフ", modifier = Modifier.padding(end = 8.dp))
                        androidx.compose.material3.Switch(checked = enabled, onCheckedChange = { vm.setClimateEnabled(it) })
                    }
                    active.forEach { r ->
                        val e = all.firstOrNull { it.entityId == r.entityId }
                        val st = if (onServer) server?.optJSONObject("state")?.optJSONObject(r.entityId)?.optString("status") else local[r.entityId]
                        Column(Modifier.fillMaxWidth().clickable { detail = r.entityId }.padding(vertical = 4.dp)) {
                            Text("${e?.name ?: r.entityId}　${fmt(r.min)}〜${fmt(r.max)}℃　›", style = MaterialTheme.typography.bodyLarge)
                            Text(st?.takeIf { it.isNotBlank() } ?: modeName(e?.state), style = MaterialTheme.typography.bodySmall)
                        }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { open = false }) { Text("閉じる") } },
        )
    }
    detail?.let { ClimateDetailDialog(vm, it) { detail = null } }
}

@Composable
private fun CtlModeButton(vm: MainViewModel, compact: Boolean) {
    val links by vm.elLinks.collectAsState()
    val mode by vm.ctlMode.collectAsState()
    val el by vm.elEnabled.collectAsState()
    val route by vm.route.collectAsState()
    val all by vm.allEntities.collectAsState()
    if (!el || links.isEmpty()) return
    var open by remember { mutableStateOf(false) }
    val now = if (all.any { it.attributes.optString("via") == "echonet" }) "🏠 ECHONET" else "☁️ HA"
    TextButton(onClick = { open = true }, contentPadding = PaddingValues(horizontal = 6.dp)) {
        Text(if (compact) now.take(2) else "操作：" + when (mode) { "ha" -> "HA"; "echonet" -> "ECHONET"; else -> "自動" } + "（$now）",
            style = MaterialTheme.typography.labelLarge)
    }
    if (open) {
        androidx.compose.material3.AlertDialog(
            onDismissRequest = { open = false },
            title = { Text("機器の操作のしかた") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text("いまは" + (if (route?.remote == true) "外出先" else "家の中") + "です。対応付けた機器（${links.size}台）の操作のしかたを選びます。", style = MaterialTheme.typography.bodySmall)
                    listOf(
                        Triple("auto", "自動（おすすめ）", "家の中は ECHONET Lite で直接、外出先は Home Assistant 経由"),
                        Triple("echonet", "いつも ECHONET Lite", "家の中で、Home Assistant を通さずに操作（外出先では操作できません）"),
                        Triple("ha", "いつも Home Assistant", "Home Assistant につながらないときだけ ECHONET Lite"),
                    ).forEach { (k, t, sub) ->
                        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth().clickable { vm.setCtlMode(k); open = false }) {
                            androidx.compose.material3.RadioButton(selected = mode == k, onClick = { vm.setCtlMode(k); open = false })
                            Column {
                                Text(t, style = MaterialTheme.typography.bodyLarge)
                                Text(sub, style = MaterialTheme.typography.bodySmall)
                            }
                        }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { open = false }) { Text("閉じる") } },
        )
    }
}

@Composable
private fun ConnectionBadge(conn: Conn, route: Route?, showLabel: Boolean = true) {
    // 家の中（🏠）か外出先（🌏）かを、ひと目で分かるアイコンで出す
    val (icon, color, label) = when (conn) {
        Conn.CONNECTED -> if (route?.remote == true) Triple("🌏", Color(0xFF42A5F5), "外出先から接続") else Triple("🏠", Color(0xFF66BB6A), "家の中から接続")
        Conn.CONNECTING -> Triple("⏳", Color(0xFFFFCA28), "接続しています")
        Conn.RETRYING -> Triple("⚠️", Color(0xFFEF5350), "再接続待ち")
    }
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.background(color.copy(alpha = 0.18f), androidx.compose.foundation.shape.RoundedCornerShape(16.dp))
            .padding(horizontal = 10.dp, vertical = 4.dp),
    ) {
        Text(icon, fontSize = 20.sp)
        if (showLabel) Text(" $label", style = MaterialTheme.typography.labelLarge, color = color)
    }
}

// ================= 時計と天気 =================

@Composable
fun rememberNow(): LocalDateTime {
    val now by produceState(LocalDateTime.now()) {
        while (true) {
            value = LocalDateTime.now()
            delay(1_000 - System.currentTimeMillis() % 1_000)
        }
    }
    return now
}

/** 時計と天気（コンパクト：1行にまとめて、機器を多く表示できるようにする） */
@Composable
private fun ClockWeather(weather: Entity?, forecast: List<JSONObject>, trailing: @Composable () -> Unit) {
    val now = rememberNow()
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        if (maxWidth > 560.dp) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(24.dp)) {
                ClockBlock(now)
                WeatherBlock(weather, forecast, Modifier.weight(1f))
                trailing()
            }
        } else {
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    ClockBlock(now)
                    Spacer(Modifier.weight(1f))
                    trailing()
                }
                WeatherBlock(weather, forecast, Modifier.fillMaxWidth())
            }
        }
    }
}

val TIME_FMT: DateTimeFormatter = DateTimeFormatter.ofPattern("H:mm", Locale.JAPAN)
val DATE_FMT: DateTimeFormatter = DateTimeFormatter.ofPattern("M月d日（E）", Locale.JAPAN)
private val DOW_FMT = DateTimeFormatter.ofPattern("E", Locale.JAPAN)

@Composable
private fun ClockBlock(now: LocalDateTime) {
    val compact = androidx.compose.ui.platform.LocalConfiguration.current.screenWidthDp < 600
    Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(if (compact) 6.dp else 10.dp)) {
        Text(now.format(TIME_FMT), fontSize = if (compact) 40.sp else 52.sp, fontWeight = FontWeight.Light, lineHeight = if (compact) 44.sp else 56.sp)
        Text(now.format(DATE_FMT), fontSize = if (compact) 14.sp else 17.sp, modifier = Modifier.padding(bottom = if (compact) 6.dp else 8.dp))
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun WeatherBlock(weather: Entity?, forecast: List<JSONObject>, modifier: Modifier, showDays: Boolean = true) {
    FlowRow(modifier, verticalArrangement = Arrangement.Center, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        if (weather == null || weather.unavailable) {
            Text("天気の情報がありません", style = MaterialTheme.typography.bodySmall)
            return@FlowRow
        }
        val unit = weather.attributes.optString("temperature_unit", "°C")
        val today = LocalDate.now()
        val days = forecast.mapNotNull { f -> forecastDate(f)?.let { it to f } }
        val todayF = days.firstOrNull { it.first == today }?.second ?: days.firstOrNull()?.second

        Text(conditionEmoji(weather.state), fontSize = 36.sp)
        Column {
            Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                weather.attributes.num("temperature")?.let {
                    Text("${fmt(it)}$unit", fontSize = 26.sp, fontWeight = FontWeight.Light)
                }
                Text(conditionLabel(weather.state), fontSize = 15.sp, modifier = Modifier.padding(bottom = 3.dp))
            }
            val sub = listOfNotNull(
                todayF?.num("temperature")?.let { "最高${fmt(it)}°" },
                todayF?.num("templow")?.let { "最低${fmt(it)}°" },
                todayF?.num("precipitation_probability")?.let { "☂️${fmt(it)}%" },
            )
            if (sub.isNotEmpty()) Text(sub.joinToString(" "), style = MaterialTheme.typography.labelMedium)
        }
        if (showDays) {
            val upcoming = days.filter { it.first.isAfter(today) }.take(4)
            Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            upcoming.forEach { (date, f) ->
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(date.format(DOW_FMT), style = MaterialTheme.typography.labelSmall)
                    Text(conditionEmoji(f.optString("condition")), fontSize = 18.sp)
                    Text(
                        listOfNotNull(f.num("temperature")?.let { fmt(it) }, f.num("templow")?.let { fmt(it) })
                            .joinToString("/") + "°",
                        style = MaterialTheme.typography.labelSmall,
                    )
                }
            }
            }
        }
    }
}

private fun forecastDate(f: JSONObject): LocalDate? = runCatching {
    OffsetDateTime.parse(f.optString("datetime")).atZoneSameInstant(ZoneId.systemDefault()).toLocalDate()
}.getOrNull()

private fun conditionEmoji(c: String) = when (c) {
    "sunny" -> "☀️"
    "clear-night" -> "🌙"
    "partlycloudy" -> "⛅"
    "cloudy" -> "☁️"
    "fog" -> "🌫️"
    "rainy" -> "🌧️"
    "pouring" -> "🌧️"
    "lightning" -> "⚡"
    "lightning-rainy" -> "⛈️"
    "snowy" -> "❄️"
    "snowy-rainy" -> "🌨️"
    "hail" -> "🧊"
    "windy", "windy-variant" -> "💨"
    "exceptional" -> "⚠️"
    else -> "🌡️"
}

private fun conditionLabel(c: String) = when (c) {
    "sunny" -> "晴れ"
    "clear-night" -> "晴れ（夜）"
    "partlycloudy" -> "晴れ時々くもり"
    "cloudy" -> "くもり"
    "fog" -> "霧"
    "rainy" -> "雨"
    "pouring" -> "大雨"
    "lightning" -> "雷"
    "lightning-rainy" -> "雷雨"
    "snowy" -> "雪"
    "snowy-rainy" -> "みぞれ"
    "hail" -> "ひょう"
    "windy", "windy-variant" -> "強風"
    "exceptional" -> "警戒"
    else -> c
}

// ================= 音声 =================

@Composable
private fun VoicePanel(
    voice: VoiceState,
    lastDone: VoiceState.Done?,
    micLevel: Int?,
    wakeOn: Boolean,
    wakePausedRemote: Boolean,
    enabled: Boolean,
    onMic: () -> Unit,
    text: String,
    onTextChange: (String) -> Unit,
    onSend: () -> Unit,
) {
    val listening = voice == VoiceState.Listening
    Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant)) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Button(
                    onClick = onMic,
                    enabled = enabled,
                    shape = CircleShape,
                    modifier = Modifier.size(56.dp),
                    contentPadding = PaddingValues(0.dp),
                    colors = if (listening) ButtonDefaults.buttonColors(containerColor = Color(0xFFEF5350))
                    else ButtonDefaults.buttonColors(),
                ) { Text(if (listening) "■" else if (voice is VoiceState.Speaking) "🔇" else "🎤", fontSize = 22.sp) }
                Spacer(Modifier.size(12.dp))
                Column(Modifier.weight(1f)) {
                    Text(
                        when (voice) {
                            VoiceState.Idle -> if (wakeOn) "呼びかけの準備をしています…"
                            else "マイクを押して話しかけてください\n例：「リビングの電気をつけて」「近くのスーパーの営業時間は？」"
                            VoiceState.WaitingWake -> "呼びかけを待っています（マイクボタンでもすぐに話せます）"
                            VoiceState.Listening -> "聞いています…（話し終わったら■で終了）"
                            is VoiceState.Processing -> "「${voice.heard}」を処理しています…"
                            is VoiceState.Speaking -> "「${voice.heard}」🔊（マイクを押すと止めて次を聞けます）"
                            is VoiceState.Done -> "「${voice.heard}」"
                            is VoiceState.Failed -> voice.message
                        },
                        style = MaterialTheme.typography.bodyLarge,
                    )
                    val reply = (voice as? VoiceState.Done)?.reply ?: (voice as? VoiceState.Speaking)?.reply
                        ?: lastDone?.takeIf { voice == VoiceState.WaitingWake || voice == VoiceState.Idle }?.let {
                            "前回：「${it.heard}」→ ${it.reply}"
                        }
                    reply?.takeIf { it.isNotBlank() }?.let {
                        Text(
                            it,
                            style = MaterialTheme.typography.bodyMedium,
                            maxLines = 6,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                    if (micLevel != null) {
                        // マイクの音量メーター（音が入っているかを確認できる）
                        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            Text("マイク", style = MaterialTheme.typography.labelSmall)
                            Box(
                                Modifier.widthIn(max = 220.dp).fillMaxWidth().size(height = 6.dp, width = 220.dp)
                                    .background(MaterialTheme.colorScheme.surface, CircleShape),
                            ) {
                                Box(
                                    Modifier.fillMaxWidth(((micLevel.coerceIn(0, 100)) / 100f).coerceAtLeast(0.02f)).size(height = 6.dp, width = 220.dp)
                                        .background(if (micLevel == 0) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.primary, CircleShape),
                                )
                            }
                            if (micLevel == 0) Text("音が入っていません", style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.error)
                        }
                    }
                    if (wakePausedRemote) {
                        Text(
                            "外出先では通信量を抑えるため呼びかけ待ち受けを止めています",
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                }
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(
                    value = text,
                    onValueChange = onTextChange,
                    modifier = Modifier.weight(1f),
                    singleLine = true,
                    placeholder = { Text("文字で命令・質問する") },
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
                    keyboardActions = KeyboardActions(onSend = { onSend() }),
                )
                TextButton(onClick = onSend, enabled = enabled && text.isNotBlank()) { Text("送信") }
            }
        }
    }
}
