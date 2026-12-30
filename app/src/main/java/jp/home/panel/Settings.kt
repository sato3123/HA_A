@file:OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class, androidx.compose.material3.ExperimentalMaterial3Api::class)

package jp.home.panel

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

@Composable
fun SettingsScreen(vm: MainViewModel, onClose: () -> Unit, onEnableWake: () -> Unit, initialPage: String? = null) {
    val all by vm.allEntities.collectAsState()
    val sel by vm.selection.collectAsState()
    val pipelines by vm.pipelines.collectAsState()
    val preferred by vm.preferredPipeline.collectAsState()
    val pipelineId by vm.pipelineId.collectAsState()
    val wake by vm.wakeEnabled.collectAsState()
    val weathers by vm.weatherEntities.collectAsState()
    val weather by vm.weather.collectAsState()
    val remote by vm.remoteUrl.collectAsState()
    val route by vm.route.collectAsState()
    val themeId by vm.themeId.collectAsState()
    val rooms by vm.rooms.collectAsState()
    val overrides by vm.roomOverrides.collectAsState()
    val areas by vm.entityAreas.collectAsState()
    val groupRooms by vm.groupRooms.collectAsState()
    var assignFor by remember { mutableStateOf<Entity?>(null) }
    var renameRoom by remember { mutableStateOf<Room?>(null) }
    var newRoom by rememberSaveable { mutableStateOf("") }

    var query by rememberSaveable { mutableStateOf("") }
    var remoteInput by rememberSaveable(remote) { mutableStateOf(remote) }
    var remoteError by remember { mutableStateOf<String?>(null) }
    var confirmLogout by remember { mutableStateOf(false) }
    // いま開いている設定のページ（null = メニュー）
    var page by rememberSaveable { mutableStateOf(initialPage) }
    // メニューの検索
    var menuQuery by rememberSaveable { mutableStateOf("") }
    val wideMenu = androidx.compose.ui.platform.LocalConfiguration.current.screenWidthDp >= 700
    val simple by vm.simpleMode.collectAsState()
    androidx.activity.compose.BackHandler(enabled = page != null) { page = null }

    val selected = sel ?: all.map { it.entityId }.toSet()
    val effectivePipeline = pipelineId ?: preferred
    val q = query.trim()
    val grouped = all
        .filter { q.isEmpty() || it.name.contains(q, ignoreCase = true) || it.entityId.contains(q, ignoreCase = true) }
        .groupBy { it.domain }

    // ページを開くたびに、保存の表示をはじめに戻す
    LaunchedEffect(page) { vm.resetSaveStatus() }
    Column(Modifier.fillMaxSize()) {
    if (page != null) {
        // 上に固定：戻る・ページの名前・保存の帯（スクロールしても見える）
        Column(Modifier.padding(start = 16.dp, end = 16.dp, top = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = { page = null }) { Text("← 設定") }
                Text(SETTINGS_MENU.firstOrNull { it.key == page }?.title ?: "", style = MaterialTheme.typography.titleLarge)
            }
            SettingsSaveBar(vm)
        }
    }
    LazyColumn(
        Modifier.weight(1f).fillMaxWidth(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        if (page == null) item {
            Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = onClose) { Text("← 戻る") }
                Text("設定", style = MaterialTheme.typography.titleLarge)
            }
        }
        // ---- メニュー（項目ごとに分ける） ----
        if (page == null) {
            item {
                OutlinedTextField(
                    menuQuery, { menuQuery = it }, singleLine = true,
                    placeholder = { Text("🔍 設定をさがす（例：沸き上げ、IP、通知）") },
                    modifier = Modifier.fillMaxWidth(),
                )
            }
            val mq = menuQuery.trim()
            val list = if (mq.isEmpty()) SETTINGS_MENU else SETTINGS_MENU.filter { m ->
                mq.split(' ', '　').filter { it.isNotBlank() }.all { w -> listOf(m.title, m.sub, m.cat, m.words).any { it.contains(w, ignoreCase = true) } }
            }
            if (list.isEmpty()) item { Text("見つかりませんでした", style = MaterialTheme.typography.bodyMedium) }
            // 広い画面は2列に
            val perRow = if (wideMenu) 2 else 1
            list.groupBy { if (mq.isEmpty()) it.cat else "" }.forEach { (cat, ms) ->
                if (cat.isNotEmpty()) item(key = "c_$cat") {
                    Text(cat, style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.primary, modifier = Modifier.padding(top = 8.dp, start = 4.dp))
                }
                items(ms.chunked(perRow), key = { "m_" + it.first().key }) { row ->
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        row.forEach { m -> Box(Modifier.weight(1f)) { MenuRow(m) { page = m.key } } }
                        repeat(perRow - row.size) { Spacer(Modifier.weight(1f)) }
                    }
                }
            }
        }

        if (page == "display") {
            // ---- かんたん表示 ----
            item { SectionTitle("かんたん表示") }
            item {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("大きなボタンだけのホーム画面にする", style = MaterialTheme.typography.bodyLarge)
                        HelpText("照明・エアコン・スイッチなどを大きなボタンで出し、タップで入／切します。家族や初めての人向け。細かい操作は ⚙️ 設定 でオフに戻すとできます。", style = MaterialTheme.typography.bodySmall)
                    }
                    androidx.compose.material3.Switch(checked = simple, onCheckedChange = { vm.setSimpleMode(it) })
                }
            }
            // ---- ホームの並べ方 ----
            item { SectionTitle("ホームの並べ方") }
            item {
                val hl by vm.homeLayout.collectAsState()
                Column {
                    HelpText("「1画面に収める」は、左に時計・電気・温度・予定を小さくまとめ、右に部屋ごとのカードを横に並べて、機器を1行ずつ出します（行の右端でオン・オフ、行を押すとくわしい操作）。タブレット1枚でスクロールせずに見渡せます。", style = MaterialTheme.typography.bodySmall)
                    androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        listOf("auto" to "自動（横向きのタブレットは1画面）", "fit" to "いつも1画面に収める", "normal" to "今までどおり（大きなタイル）").forEach { (k, l) ->
                            androidx.compose.material3.FilterChip(hl == k, { vm.setHomeLayout(k) }, { Text(l) })
                        }
                    }
                }
            }
            // ---- 表示のユーザー ----
            item { SectionTitle("表示のユーザー（家族ごとの表示）") }
            item { ProfileSettings(vm) }

            // ---- 配色 ----
            item { SectionTitle("配色") }
            item { ThemePicker(themeId) { vm.setTheme(it) } }

            // ---- 天気 ----
            if (weathers.size > 1) {
                item { SectionTitle("天気") }
                items(weathers, key = { "w_" + it.entityId }) { w ->
                    RadioRow(w.name, w.entityId, w.entityId == weather?.entityId) { vm.setWeatherEntity(w.entityId) }
                }
            }
        }

        if (page == "rooms") {
            // ---- 部屋 ----
            item { SectionTitle("部屋") }
            item {
                SwitchRow(
                    "部屋ごとに分けて表示する",
                    groupRooms,
                    sub = "Home Assistant のエリアを部屋として使います。アプリで部屋を追加したり、機器の部屋を変えたりもできます（下の「表示する機器」で機器ごとに選べます）。",
                ) { vm.setGroupRooms(it) }
            }
            item {
                Text("▲▼ で、ホーム画面に並べる部屋の順番を変えられます。", style = MaterialTheme.typography.bodySmall)
            }
            itemsIndexed(rooms, key = { _, r -> "r_" + r.key }) { i, r ->
                // UI-014：狭い画面では、名前と操作を2段に折り返す
                androidx.compose.foundation.layout.FlowRow(verticalArrangement = Arrangement.Center, horizontalArrangement = Arrangement.spacedBy(4.dp), modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp)) {
                    TextButton(onClick = { vm.moveRoom(r.key, -1) }, enabled = i > 0,
                        modifier = Modifier.semantics { contentDescription = "${r.name}を上へ" }) { Text("▲") }
                    TextButton(onClick = { vm.moveRoom(r.key, 1) }, enabled = i < rooms.size - 1,
                        modifier = Modifier.semantics { contentDescription = "${r.name}を下へ" }) { Text("▼") }
                    Column(Modifier.widthIn(min = 160.dp).weight(1f).align(Alignment.CenterVertically)) {
                        Text(r.name, style = MaterialTheme.typography.bodyLarge)
                        Text(if (r.fromHa) "Home Assistant のエリア" else "アプリで追加した部屋", style = MaterialTheme.typography.bodySmall)
                    }
                    if (!r.fromHa) {
                        TextButton(onClick = { renameRoom = r }) { Text("名前を変える") }
                        // 削除は危険な操作なので、色を変えて少し離す（UI-008）
                        Spacer(Modifier.width(8.dp))
                        TextButton(onClick = { vm.deleteRoom(r.key) }, colors = androidx.compose.material3.ButtonDefaults.textButtonColors(contentColor = MaterialTheme.colorScheme.error)) { Text("削除") }
                    }
                }
            }
            item {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        newRoom, { newRoom = it },
                        modifier = Modifier.widthIn(max = 360.dp).weight(1f, fill = false),
                        singleLine = true,
                        label = { Text("部屋を追加（例：子ども部屋）") },
                    )
                    TextButton(onClick = { vm.addRoom(newRoom); newRoom = "" }, enabled = newRoom.isNotBlank()) { Text("追加") }
                }
            }

            // ---- 表示する機器 ----
            item { SectionTitle("表示する機器（${all.count { it.entityId in selected }}／${all.size}）") }
            item {
                Column {
                    OutlinedTextField(
                        query, { query = it },
                        modifier = Modifier.widthIn(max = 560.dp).fillMaxWidth(),
                        singleLine = true,
                        label = { Text("名前で絞り込み") },
                    )
                    Row {
                        TextButton(onClick = vm::selectAll) { Text("すべて選択") }
                        TextButton(onClick = vm::selectNone) { Text("すべて解除") }
                    }
                }
            }
            grouped.forEach { (domain, list) ->
                item(key = "h_$domain") {
                    Text(domainLabel(domain), style = MaterialTheme.typography.titleSmall, modifier = Modifier.padding(top = 8.dp))
                }
                items(list, key = { "e_" + it.entityId }) { e ->
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        modifier = Modifier.fillMaxWidth().clickable { vm.toggleSelection(e.entityId) },
                    ) {
                        Checkbox(checked = e.entityId in selected, onCheckedChange = { vm.toggleSelection(e.entityId) })
                        Column(Modifier.weight(1f)) {
                            Text(e.name, style = MaterialTheme.typography.bodyLarge)
                            Text(e.entityId, style = MaterialTheme.typography.bodySmall)
                        }
                        val rk = roomKeyOf(e.entityId, overrides, areas, rooms)
                        OutlinedButton(onClick = { assignFor = e }) {
                            Text("🏠 " + (rooms.firstOrNull { it.key == rk }?.name ?: "その他"))
                        }
                    }
                }
            }
        }

        if (page == "thermo") {
            // ---- 温度計 ----
            item { ThermoSettings(vm) }
        }

        if (page == "voice") {
            // ---- 自宅の位置 ----
            item { SectionTitle("自宅の位置") }
            item { HomeLocationSettings(vm) }

            // ---- 音声 ----
            item { SectionTitle("音声") }
            item {
                SwitchRow(
                    "呼びかけで反応する",
                    wake,
                    sub = "Home Assistant の音声アシスタントに設定したウェイクワードで反応します。" +
                        "家の中にいて、この画面を表示している間だけ待ち受けます。",
                ) { if (it) onEnableWake() else vm.setWakeEnabled(false) }
            }
            if (pipelines.isNotEmpty()) {
                item {
                    Text("使うアシスタント（AIの会話エージェントはここで選んだものが答えます）", style = MaterialTheme.typography.labelLarge)
                }
                items(pipelines, key = { "p_" + it.id }) { p ->
                    val tags = listOfNotNull(
                        if (p.id == preferred) "優先" else null,
                        if (p.hasWakeWord) "呼びかけ対応" else "呼びかけ未設定",
                        p.agent.takeIf { it.isNotBlank() },
                    )
                    RadioRow(p.name, tags.joinToString("・"), p.id == effectivePipeline) { vm.setPipeline(p.id) }
                }
            }

            item { Text("呼びかけに反応しないときは、下のマイクのテストと動作ログで原因を確認できます。", style = MaterialTheme.typography.bodySmall) }
            item { VoiceDiagnostics(vm) }
        }

        if (page == "screensaver") {
            // ---- スクリーンセーバー ----
            item { ScreensaverSettings(vm) }
        }

        if (page == "calendar") {
            // ---- カレンダー（TimeTree） ----
            item { CalendarSettings(vm) }
        }

        if (page == "climate") {
            item { ClimateAutoSettings(vm) }
        }

        if (page == "runalert") {
            item { RunAlertSettings(vm) }
        }

        if (page == "selfsuff") {
            item { SelfSuffSettings(vm) }
        }

        if (page == "solar") {
            item { SolarHeatSettings(vm) }
        }

        if (page == "tariff") {
            item { SectionTitle("電気料金") }
            item { TariffSettings(vm) }
            item { SectionTitle("月ごとの電気代") }
            item { MonthlyCostSection(vm) }
        }

        if (page == "notify") {
            item { NotifySettings(vm) }
        }

        if (page == "precond") {
            item { PrecondSettings(vm) }
        }

        if (page == "cameras") {
            item { SectionTitle("ホーム画面のカメラ") }
            item { CameraTileSettings(vm) }
            item { SectionTitle("カメラ（直接つなぐ）") }
            item { DirectCameraSettings(vm) }
            item { SectionTitle("サーバーで記録・分析（2日分）") }
            item { CameraRecordingSettings(vm) }
        }

        if (page == "echonet") {
            // ---- ECHONET Lite ----
            item { SectionTitle("機器を直接つなぐ（ECHONET Lite）") }
            item { EchonetSettings(vm) }
            item { SectionTitle("Home Assistant につなぎ直す（家のサーバー）") }
            item { ElRescueCard(vm) }
        }

        if (page == "family") {
            item { FamilyInviteSection(vm) }
        }
        if (page == "connection") {
            // ---- ホームパネルのサーバー ----
            item { SectionTitle("ホームパネルのサーバー（Proxmox のコンテナ）") }
            item { ServerAddressCard(vm) }
            // ---- 外出先からの操作 ----
            item { SectionTitle("外出先からの操作（ECHONET Lite・エコキュート）") }
            item { RemoteSettings(vm) }
            // ---- 外出先 ----
            item { SectionTitle("外出先からの接続（Home Assistant Cloud）") }
            item {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    HelpText(
                        "Home Assistant の「設定 → Home Assistant Cloud → リモートコントロール」に表示されるURLを入力します。" +
                            "家の中ではローカル接続、外では自動でこのURLを使います。空にすると家の中専用に戻ります。",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    OutlinedTextField(
                        remoteInput, { remoteInput = it; remoteError = null },
                        modifier = Modifier.widthIn(max = 560.dp).fillMaxWidth(),
                        singleLine = true,
                        label = { Text("リモートURL（例：https://xxxx.ui.nabu.casa）") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
                    )
                    remoteError?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                    androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Button(onClick = { remoteError = vm.saveRemoteUrl(remoteInput) }) { Text("保存") }
                        if (remote.isNotEmpty()) {
                            TextButton(onClick = { remoteInput = ""; vm.saveRemoteUrl("") }, colors = androidx.compose.material3.ButtonDefaults.textButtonColors(contentColor = MaterialTheme.colorScheme.error)) { Text("削除") }
                        }
                    }
                    Text(
                        "現在の接続：" + when (route?.remote) {
                            true -> "外出先（Home Assistant Cloud）"
                            false -> "家の中（ローカル）"
                            null -> "未接続"
                        },
                        style = MaterialTheme.typography.bodyMedium,
                    )
                }
            }
        }

        if (page == "account") {
            // ---- アカウント ----
            item { SectionTitle("アカウント") }
            item { AccountSection(vm, onLogout = { confirmLogout = true }) }
            item { SectionTitle("アカウントの一覧") }
            item { AccountList(vm) }
        }

        if (page == "oplog") {
            item { OperationLogScreen(vm) }
        }

        if (page == "system") {
            // ---- 設定の書き出し ----
            item { SectionTitle("設定の書き出し・読み込み") }
            item { BackupSettings(vm) }

            // ---- 更新 ----
            item { SectionTitle("アプリの更新") }
            item { UpdateCard(vm, showWhenIdle = true) }
        }

        item { Spacer(Modifier.size(32.dp)) }
    }
    }

    assignFor?.let { e ->
        val current = roomKeyOf(e.entityId, overrides, areas, rooms)
        AlertDialog(
            onDismissRequest = { assignFor = null },
            title = { Text("「${e.name}」の部屋") },
            text = {
                LazyColumn {
                    items(rooms + NO_ROOM_ITEM, key = { it.key }) { r ->
                        RadioRow(r.name, null, r.key == current) {
                            vm.assignRoom(e.entityId, r.key)
                            assignFor = null
                        }
                    }
                    if (overrides.containsKey(e.entityId)) {
                        item {
                            TextButton(onClick = { vm.assignRoom(e.entityId, null); assignFor = null }) {
                                Text("Home Assistant のエリアに戻す")
                            }
                        }
                    }
                }
            },
            confirmButton = { TextButton(onClick = { assignFor = null }) { Text("閉じる") } },
        )
    }

    renameRoom?.let { r ->
        var name by remember(r.key) { mutableStateOf(r.name) }
        AlertDialog(
            onDismissRequest = { renameRoom = null },
            title = { Text("部屋の名前") },
            text = { OutlinedTextField(name, { name = it }, singleLine = true) },
            confirmButton = { TextButton(onClick = { vm.renameRoom(r.key, name); renameRoom = null }) { Text("保存") } },
            dismissButton = { TextButton(onClick = { renameRoom = null }) { Text("キャンセル") } },
        )
    }

    if (confirmLogout) {
        AlertDialog(
            onDismissRequest = { confirmLogout = false },
            title = { Text("ログアウトしますか？") },
            text = { Text("もう一度使うには、家の中でユーザー名とパスワードを入力する必要があります。") },
            confirmButton = {
                TextButton(onClick = { confirmLogout = false; vm.logout() }) { Text("ログアウト") }
            },
            dismissButton = { TextButton(onClick = { confirmLogout = false }) { Text("キャンセル") } },
        )
    }
}

@Composable
private fun SectionTitle(text: String) {
    Column(Modifier.padding(top = 16.dp)) {
        Text(text, style = MaterialTheme.typography.titleMedium, color = MaterialTheme.colorScheme.primary)
        HorizontalDivider(Modifier.padding(top = 4.dp))
    }
}

@Composable
private fun RadioRow(title: String, sub: String?, selected: Boolean, onClick: () -> Unit) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().clickable(onClick = onClick),
    ) {
        RadioButton(selected = selected, onClick = onClick)
        Column {
            Text(title, style = MaterialTheme.typography.bodyLarge)
            if (!sub.isNullOrBlank()) Text(sub, style = MaterialTheme.typography.bodySmall)
        }
    }
}

@OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class)
@Composable
private fun ThemePicker(selected: String, onSelect: (String) -> Unit) {
    androidx.compose.foundation.layout.FlowRow(
        horizontalArrangement = Arrangement.spacedBy(10.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        PALETTES.forEach { p ->
            val sel = p.id == selected
            Column(
                horizontalAlignment = Alignment.CenterHorizontally,
                modifier = Modifier
                    .size(width = 104.dp, height = 96.dp)
                    .background(Color(p.background), RoundedCornerShape(14.dp))
                    .border(if (sel) 3.dp else 1.dp, if (sel) Color(p.primary) else Color(0x55888888), RoundedCornerShape(14.dp))
                    .clickable { onSelect(p.id) }
                    .semantics { contentDescription = "配色 " + p.name + if (sel) "（選択中）" else "" }
                    .padding(8.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    Box(Modifier.size(22.dp).background(Color(p.primary), CircleShape))
                    Box(Modifier.size(22.dp).background(Color(p.container), CircleShape))
                    Box(Modifier.size(22.dp).background(Color(p.surfaceVariant), CircleShape))
                }
                Text(
                    (if (sel) "✓ " else "") + p.name,
                    color = Color(p.onSurface),
                    style = MaterialTheme.typography.labelMedium,
                    maxLines = 2,
                )
            }
        }
    }
}

/** 普段使いのログインと、自動化を編集するための管理者ログイン */
@Composable
private fun AccountSection(vm: MainViewModel, onLogout: () -> Unit) {
    val user by vm.userName.collectAsState()
    val admin by vm.isAdmin.collectAsState()
    val adminUser by vm.adminUser.collectAsState()
    val busy by vm.adminBusy.collectAsState()
    val error by vm.adminError.collectAsState()
    var name by rememberSaveable { mutableStateOf("") }
    var pass by rememberSaveable { mutableStateOf("") }
    var otp by rememberSaveable { mutableStateOf("") }
    val field = Modifier.widthIn(max = 420.dp).fillMaxWidth()

    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(
            "普段使いのユーザー：${user ?: "（確認中）"}" + when (admin) {
                true -> "（管理者）"
                false -> "（管理者以外）"
                null -> ""
            },
            style = MaterialTheme.typography.bodyLarge,
        )
        when {
            admin == true -> Text(
                "このユーザーは管理者なので、オートメーション・スケジュールの作成や編集もできます。",
                style = MaterialTheme.typography.bodySmall,
            )
            adminUser != null -> {
                Text("管理者ログイン（自動化の編集用）：$adminUser", style = MaterialTheme.typography.bodyLarge)
                HelpText(
                    "機器の操作は普段使いのユーザーで行い、オートメーション・スケジュールの編集だけ管理者の権限を使います。",
                    style = MaterialTheme.typography.bodySmall,
                )
                OutlinedButton(onClick = vm::adminLogout) { Text("管理者ログインを解除") }
            }
            else -> {
                HelpText(
                    "オートメーション・スケジュールを作成・編集するには、管理者ユーザーでのログインを追加してください。" +
                        "普段の操作はこのまま管理者以外のユーザーで行えます。",
                    style = MaterialTheme.typography.bodySmall,
                )
                OutlinedTextField(name, { name = it }, modifier = field, singleLine = true, label = { Text("管理者のユーザー名") })
                OutlinedTextField(
                    pass, { pass = it }, modifier = field, singleLine = true, label = { Text("パスワード") },
                    visualTransformation = androidx.compose.ui.text.input.PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                )
                OutlinedTextField(otp, { otp = it }, modifier = field, singleLine = true, label = { Text("2段階認証コード（使っている場合）") })
                error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                Button(onClick = { vm.adminLogin(name, pass, otp); pass = "" }, enabled = !busy && name.isNotBlank() && pass.isNotBlank()) {
                    Text(if (busy) "確認しています…" else "管理者ログインを追加")
                }
            }
        }
        Spacer(Modifier.size(8.dp))
        OutlinedButton(onClick = onLogout) { Text("ログアウト（すべて）") }
    }
}

@OptIn(androidx.compose.foundation.layout.ExperimentalLayoutApi::class, androidx.compose.material3.ExperimentalMaterial3Api::class)
@Composable
private fun ScreensaverSettings(vm: MainViewModel) {
    val enabled by vm.ssEnabled.collectAsState()
    val minutes by vm.ssMinutes.collectAsState()
    val interval by vm.ssInterval.collectAsState()
    val album by vm.ssAlbum.collectAsState()
    val status by vm.photoStatus.collectAsState()
    var input by rememberSaveable(album) { mutableStateOf(album) }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        SwitchRow(
            "操作していないときに写真を表示する",
            enabled,
            sub = "時計・天気・タイマーも一緒に表示します。画面に触れると元に戻ります。写真を設定しない場合は時計だけを表示します。",
        ) { vm.setScreensaver(enabled = it) }
        Text("表示するまでの時間", style = MaterialTheme.typography.labelLarge)
        androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            listOf(1, 3, 5, 10, 15, 30).forEach { m ->
                androidx.compose.material3.FilterChip(minutes == m, { vm.setScreensaver(minutes = m) }, { Text("${m}分") })
            }
        }
        Text("写真を切り替える間隔", style = MaterialTheme.typography.labelLarge)
        androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            listOf(10, 20, 30, 60, 300).forEach { sec ->
                androidx.compose.material3.FilterChip(interval == sec, { vm.setScreensaver(interval = sec) }, { Text(if (sec >= 60) "${sec / 60}分" else "${sec}秒") })
            }
        }
        HelpText(
            "Google フォトのアルバムを「共有」して「リンクを作成」し、そのリンク（https://photos.app.goo.gl/…）を貼り付けてください。" +
                "Google の仕様変更で、共有リンクにしたアルバムだけ表示できます（非公式の方法のため、Google 側の変更で使えなくなることがあります）。",
            style = MaterialTheme.typography.bodySmall,
        )
        OutlinedTextField(
            input, { input = it },
            modifier = Modifier.widthIn(max = 560.dp).fillMaxWidth(),
            singleLine = true,
            label = { Text("Google フォトの共有アルバムのリンク") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Button(onClick = { vm.setAlbum(input) }) { Text("保存して読み込む") }
            OutlinedButton(onClick = vm::showScreensaverNow) { Text("今すぐ表示して試す") }
        }
        status?.let { Text(it, style = MaterialTheme.typography.bodyMedium) }
    }
}

@Composable
private fun HomeLocationSettings(vm: MainViewModel) {
    val loc by vm.homeLocation.collectAsState()
    var input by rememberSaveable(loc) { mutableStateOf(loc) }
    var note by remember { mutableStateOf<String?>(null) }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        HelpText(
            "「近くのスーパーの営業時間は？」のような場所に関わる質問のとき、ここに登録した場所を基準に AI が答えます。" +
                "機器の操作などには使いません。住所は番地まで入れなくても、町名や最寄り駅までで十分です。",
            style = MaterialTheme.typography.bodySmall,
        )
        OutlinedTextField(
            input, { input = it; note = null },
            modifier = Modifier.widthIn(max = 560.dp).fillMaxWidth(),
            singleLine = true,
            label = { Text("自宅の場所（例：滋賀県大津市○○町、JR○○駅の近く）") },
        )
        androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Button(onClick = { vm.setHomeLocation(input); note = if (input.isBlank()) "自宅の位置を削除しました" else "保存しました" }) { Text("保存") }
            OutlinedButton(onClick = { vm.useHaLocation { err -> note = err ?: "Home Assistant に登録されている位置を入れました" } }) {
                Text("Home Assistant の位置を使う")
            }
        }
        note?.let { Text(it, style = MaterialTheme.typography.bodyMedium) }
        HelpText(
            "※ OpenAI 連携の「Include home location」をオンにしている場合は、Home Assistant の「設定 → システム → 一般」の位置も使われます。",
            style = MaterialTheme.typography.bodySmall,
        )
    }
}

data class MenuItem(val key: String, val icon: String, val title: String, val sub: String, val cat: String, val words: String = "")

/** 設定のメニュー。分類ごとにまとめ、説明は短く（くわしい言葉は検索用の words に） */
val SETTINGS_MENU = listOf(
    MenuItem("display", "🎨", "ホーム画面", "並べ方・かんたん表示・配色", "表示", "家族 ユーザー 天気 1画面 タブレット"),
    MenuItem("rooms", "🚪", "部屋と機器", "部屋の順番・表示する機器", "表示", "エリア 追加"),
    MenuItem("thermo", "🌡️", "温度計", "表示する温度計", "表示", "SwitchBot 湿度"),
    MenuItem("screensaver", "🖼️", "スクリーンセーバー", "写真・表示までの時間", "表示", "Google フォト アルバム"),
    MenuItem("solar", "☀️", "お湯と太陽光", "エコキュートの沸き上げ", "電気・お湯", "おひさま 夜 夕方 余剰 サーバー 沸き上げ温度"),
    MenuItem("tariff", "💴", "電気料金", "プラン・月ごとの電気代", "電気・お湯", "単価 売電 燃料費調整"),
    MenuItem("selfsuff", "🌱", "自給率を上げる", "余った電気を使う", "電気・お湯", "充電 お得 蓄電池"),
    MenuItem("climate", "❄️", "自動温度調整", "温度の範囲で冷房・暖房", "エアコン", "自動"),
    MenuItem("precond", "🎯", "目標の時刻に快適に", "安くつける時刻と温度", "エアコン", "予約 最安"),
    MenuItem("runalert", "⏰", "つけっぱなし", "長く動いていたら知らせる", "エアコン", "お知らせ 通知"),
    MenuItem("notify", "🔔", "スマートフォンへのお知らせ", "知らせる先・30分の電気の上限", "お知らせ・声", "通知 デマンド"),
    MenuItem("voice", "🎤", "音声と自宅の位置", "呼びかけ・アシスタント", "お知らせ・声", "マイク ウェイクワード AI"),
    MenuItem("calendar", "📅", "カレンダー", "TimeTree の予定", "お知らせ・声", "TimeTree"),
    MenuItem("connection", "🌐", "接続", "サーバーの IP・外出先からの操作", "つなぐ", "宅外 リモート操作 エコキュート ECHONET Proxmox コンテナ アドレス Home Assistant Cloud リモート"),
    MenuItem("echonet", "📡", "機器を直接つなぐ", "ECHONET Lite", "つなぐ", "エアコン エコキュート IP 共有"),
    MenuItem("cameras", "📷", "カメラ", "登録・記録と分析", "つなぐ", "録画 動き"),
    MenuItem("family", "👪", "家族に配る", "招待コード・QR でアプリを入れる", "その他", "インストール 配布 共有 端末 追加 iPad"),
    MenuItem("account", "👤", "アカウント", "管理者ログイン・ログアウト", "その他", "トークン ユーザー"),
    MenuItem("oplog", "📜", "操作の記録", "だれが・いつ・何を", "その他", "ログ 履歴"),
    MenuItem("system", "⚙️", "アプリの更新・設定の保存", "更新・書き出し・読み込み", "その他", "バージョン バックアップ"),
)

@Composable
private fun MenuRow(m: MenuItem, onClick: () -> Unit) {
    androidx.compose.material3.Card(
        onClick = onClick,
        colors = androidx.compose.material3.CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surfaceVariant),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Row(Modifier.heightIn(min = 56.dp).padding(horizontal = 14.dp, vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(m.icon, fontSize = 22.sp, modifier = Modifier.padding(end = 12.dp))
            Column(Modifier.weight(1f)) {
                Text(m.title, style = MaterialTheme.typography.titleSmall, maxLines = 1, overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
                Text(m.sub, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant, maxLines = 1, overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
            }
            Text("›", fontSize = 22.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}
