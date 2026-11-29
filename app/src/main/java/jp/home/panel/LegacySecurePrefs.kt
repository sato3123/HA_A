package jp.home.panel

import android.content.Context
import android.content.SharedPreferences
import android.security.KeyPairGeneratorSpec
import android.util.Base64
import java.math.BigInteger
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.PrivateKey
import java.security.SecureRandom
import java.util.Calendar
import javax.crypto.Cipher
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec
import javax.security.auth.x500.X500Principal

/**
 * Android 5.1（Fire OS 5）用の、暗号化して保存する設定。
 * Android 5 の端末の鍵の仕組み（AndroidKeyStore）は RSA の鍵しか作れないので、
 * 端末の中から取り出せない RSA の鍵で AES-256 の鍵を包んで保存し、値はその AES の鍵（GCM）で暗号化する。
 * 値の名前は暗号化しない（中身は暗号化する）。使うのは TokenStore が使うものだけ（文字・数）。
 */
@Suppress("DEPRECATION")
class LegacySecurePrefs(private val context: Context, name: String) : SharedPreferences {
    private val raw = context.getSharedPreferences(name, Context.MODE_PRIVATE)
    private val alias = "homepanel_legacy_rsa"
    private val aes: SecretKey by lazy { loadOrCreateKey() }

    private fun rsaPrivate(): Pair<PrivateKey, java.security.PublicKey> {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        if (!ks.containsAlias(alias)) {
            val start = Calendar.getInstance()
            val end = Calendar.getInstance().apply { add(Calendar.YEAR, 30) }
            val spec = KeyPairGeneratorSpec.Builder(context)
                .setAlias(alias)
                .setSubject(X500Principal("CN=$alias"))
                .setSerialNumber(BigInteger.ONE)
                .setStartDate(start.time).setEndDate(end.time)
                .setKeySize(2048)
                .build()
            KeyPairGenerator.getInstance("RSA", "AndroidKeyStore").apply { initialize(spec) }.generateKeyPair()
        }
        val e = ks.getEntry(alias, null) as KeyStore.PrivateKeyEntry
        return e.privateKey to e.certificate.publicKey
    }

    private fun loadOrCreateKey(): SecretKey {
        val (priv, pub) = rsaPrivate()
        raw.getString("__wrapped_key", null)?.let { w ->
            runCatching {
                val c = Cipher.getInstance("RSA/ECB/PKCS1Padding")
                c.init(Cipher.DECRYPT_MODE, priv)
                return SecretKeySpec(c.doFinal(Base64.decode(w, Base64.NO_WRAP)), "AES")
            }
            // 鍵が使えなくなった（端末の初期化の途中など）：保存した値は読めないので消して作り直す（ログインし直し）
            raw.edit().clear().commit()
        }
        val key = ByteArray(32).also { SecureRandom().nextBytes(it) }
        val c = Cipher.getInstance("RSA/ECB/PKCS1Padding")
        c.init(Cipher.ENCRYPT_MODE, pub)
        raw.edit().putString("__wrapped_key", Base64.encodeToString(c.doFinal(key), Base64.NO_WRAP)).commit()
        return SecretKeySpec(key, "AES")
    }

    private fun enc(v: String): String {
        val iv = ByteArray(12).also { SecureRandom().nextBytes(it) }
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.ENCRYPT_MODE, aes, GCMParameterSpec(128, iv))
        return Base64.encodeToString(iv + c.doFinal(v.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
    }

    private fun dec(s: String): String? = runCatching {
        val b = Base64.decode(s, Base64.NO_WRAP)
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.DECRYPT_MODE, aes, GCMParameterSpec(128, b, 0, 12))
        String(c.doFinal(b, 12, b.size - 12), Charsets.UTF_8)
    }.getOrNull()

    private fun k(key: String?) = "v_" + (key ?: "")

    override fun getString(key: String?, defValue: String?): String? = raw.getString(k(key), null)?.let { dec(it) } ?: defValue
    override fun getLong(key: String?, defValue: Long): Long = getString(key, null)?.toLongOrNull() ?: defValue
    override fun getInt(key: String?, defValue: Int): Int = getString(key, null)?.toIntOrNull() ?: defValue
    override fun getFloat(key: String?, defValue: Float): Float = getString(key, null)?.toFloatOrNull() ?: defValue
    override fun getBoolean(key: String?, defValue: Boolean): Boolean = getString(key, null)?.toBooleanStrictOrNull() ?: defValue
    override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? =
        getString(key, null)?.let { s -> s.split('\u0000').filter { it.isNotEmpty() }.toMutableSet() } ?: defValues
    override fun contains(key: String?): Boolean = raw.contains(k(key))
    override fun getAll(): MutableMap<String, *> =
        raw.all.keys.filter { it.startsWith("v_") }.associate { it.removePrefix("v_") to getString(it.removePrefix("v_"), null) }.toMutableMap()

    override fun registerOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}
    override fun unregisterOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}

    override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
        private val e = raw.edit()
        private fun put(key: String?, v: String?): SharedPreferences.Editor {
            if (v == null) e.remove(k(key)) else e.putString(k(key), enc(v))
            return this
        }
        override fun putString(key: String?, value: String?) = put(key, value)
        override fun putStringSet(key: String?, values: MutableSet<String>?) = put(key, values?.joinToString("\u0000"))
        override fun putInt(key: String?, value: Int) = put(key, value.toString())
        override fun putLong(key: String?, value: Long) = put(key, value.toString())
        override fun putFloat(key: String?, value: Float) = put(key, value.toString())
        override fun putBoolean(key: String?, value: Boolean) = put(key, value.toString())
        override fun remove(key: String?): SharedPreferences.Editor { e.remove(k(key)); return this }
        override fun clear(): SharedPreferences.Editor {
            raw.all.keys.filter { it.startsWith("v_") }.forEach { e.remove(it) }
            return this
        }
        override fun commit(): Boolean = e.commit()
        override fun apply() = e.apply()
    }
}
