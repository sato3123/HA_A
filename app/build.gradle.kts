plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

android {
    namespace = "jp.home.panel"
    compileSdk = 34

    defaultConfig {
        applicationId = "jp.home.panel"
        // Fire HD 8 第7世代（SX034QT）= Fire OS 5 (Android 5.1 / API 22)、第10世代 = Fire OS 7 (Android 9)、第12世代 = Fire OS 8 (Android 11)
        minSdk = 22
        targetSdk = 34
        // GitHub Actions の実行番号がそのままバージョン番号になる（ローカルビルドは 1）
        val build = System.getenv("GITHUB_RUN_NUMBER")?.toIntOrNull() ?: 1
        versionCode = build
        versionName = "1.0.$build"
        // アプリ内アップデートの確認先（GitHub の owner/repo）
        buildConfigField("String", "UPDATE_REPO", "\"sato3123/HA_A\"")
    }

    signingConfigs {
        // 更新を上書きインストールするには、毎回同じ鍵で署名する必要がある。
        // 鍵は GitHub の Secrets（KEYSTORE_BASE64 / KEYSTORE_PASSWORD）から CI が用意する。
        val ksFile = System.getenv("KEYSTORE_FILE")
        val ksPass = System.getenv("KEYSTORE_PASSWORD")
        if (!ksFile.isNullOrBlank() && !ksPass.isNullOrBlank() && file(ksFile).exists()) {
            create("release") {
                storeFile = file(ksFile)
                storePassword = ksPass
                keyAlias = "homepanel"
                keyPassword = ksPass
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // Fire タブレット・スマートフォン（ARM）の分だけ入れて、更新ファイルを小さくする
            // （開発用のビルドは、パソコン上の仮想端末でも動くようにすべて入れる）
            ndk { abiFilters += listOf("armeabi-v7a", "arm64-v8a") }
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        // java.time など新しい Java の部品を、古い Android（Fire OS 5）でも使えるようにする
        isCoreLibraryDesugaringEnabled = true
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    lint {
        // 古い Android（Fire OS 5 = API 22）に無い部品を使ったら、ビルドを止める
        fatal += "NewApi"
        checkReleaseBuilds = true
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
}

dependencies {
    implementation(platform("androidx.compose:compose-bom:2024.09.00"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.foundation:foundation")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.activity:activity-compose:1.9.2")
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.6")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.6")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("androidx.security:security-crypto:1.1.0-alpha06")
    // カメラの高画質な動画（Home Assistant の HLS 配信）
    implementation("androidx.media3:media3-exoplayer:1.4.1")
    implementation("androidx.media3:media3-exoplayer-hls:1.4.1")
    implementation("androidx.media3:media3-ui:1.4.1")
    implementation("androidx.media3:media3-datasource-okhttp:1.4.1")
    // 直接つなぐネットワークカメラ（RTSP）
    implementation("androidx.media3:media3-exoplayer-rtsp:1.4.1")
    // Home Assistant のカメラをリアルタイム（WebRTC）で見る
    implementation("io.getstream:stream-webrtc-android:1.1.3")
    // スクリーンセーバーの写真表示
    implementation("io.coil-kt:coil-compose:2.7.0")
    // 古い Android（Fire OS 5 など）に無い絵文字（⏱ ⚙ 🌡 など）を、アプリに入れた絵文字のフォントで出す
    implementation("androidx.emoji2:emoji2-bundled:1.4.0")
    // 家族に配る招待の QR コード
    implementation("com.google.zxing:core:3.5.3")
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.2")
    testImplementation("junit:junit:4.13.2")
    // 単体テストで org.json を本物で動かす（Android の org.json は単体テストでは中身が無いため）
    testImplementation("org.json:json:20240303")
}
