package com.dgf.wren.net

import android.content.Context
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONObject
import java.security.KeyFactory
import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.SecureRandom
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import java.security.spec.PKCS8EncodedKeySpec
import java.security.spec.X509EncodedKeySpec
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * Native P-256 ECDH/ECDSA + HKDF-SHA256 + AES-256-GCM device crypto for Ren.
 *
 * Uses an AndroidKeyStore P-256 keypair on API 31+ (sign + key agreement), and
 * falls back to a software P-256 keypair stored in app-private preferences on
 * API 26-30 where AndroidKeyStore does not expose key agreement. Zero new
 * Gradle dependencies; all primitives come from the platform JCA provider.
 */
class WrenE2eeCrypto(private val context: Context) {

    companion object {
        private const val KEYSTORE = "AndroidKeyStore"
        private const val ALIAS = "ren_device_identity_v1"
        private const val PREFS = "wren_pairing_keys"
        private const val PREF_SOFTWARE_PRIVATE = "software_ec_private"
        private const val PREF_SOFTWARE_PUBLIC = "software_ec_public"
        private const val PREF_DEVICE_ID = "device_id"
        private const val ENVELOPE_VERSION = 1
        private const val HKDF_SALT = "wren-pair-v1"

        fun deviceId(context: Context): String {
            val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val existing = prefs.getString(PREF_DEVICE_ID, null)
            if (!existing.isNullOrBlank()) return existing
            val bytes = ByteArray(8)
            SecureRandom().nextBytes(bytes)
            val id = bytes.joinToString("") { "%02x".format(it.toInt() and 0xff) }
            prefs.edit().putString(PREF_DEVICE_ID, id).apply()
            return id
        }

        fun deleteDeviceKeys(context: Context) {
            try {
                val ks = KeyStore.getInstance(KEYSTORE).apply { load(null) }
                if (ks.containsAlias(ALIAS)) ks.deleteEntry(ALIAS)
            } catch (_: Exception) {
                // Keystore unavailable or alias absent: local prefs still clear below.
            }
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().clear().apply()
        }
    }

    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** Remove the stored device id so the next pairing attempt gets a new one. */
    fun resetDeviceId() {
        prefs.edit().remove(PREF_DEVICE_ID).commit()
    }

    private fun ensureKeyPair(): KeyPair {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val ks = KeyStore.getInstance(KEYSTORE).apply { load(null) }
            val existing = ks.getEntry(ALIAS, null) as? KeyStore.PrivateKeyEntry
            if (existing != null) {
                return KeyPair(existing.certificate.publicKey, existing.privateKey)
            }
            val generator = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, KEYSTORE)
            val spec = KeyGenParameterSpec.Builder(
                ALIAS,
                KeyProperties.PURPOSE_SIGN or
                    KeyProperties.PURPOSE_VERIFY or
                    KeyProperties.PURPOSE_AGREE_KEY
            )
                .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
                .setDigests(KeyProperties.DIGEST_SHA256)
                .setUserAuthenticationRequired(false)
                .build()
            generator.initialize(spec)
            return generator.generateKeyPair()
        }

        val privateB64 = prefs.getString(PREF_SOFTWARE_PRIVATE, null)
        val publicB64 = prefs.getString(PREF_SOFTWARE_PUBLIC, null)
        if (!privateB64.isNullOrBlank() && !publicB64.isNullOrBlank()) {
            val factory = KeyFactory.getInstance("EC")
            val priv = factory.generatePrivate(
                PKCS8EncodedKeySpec(Base64.decode(privateB64, Base64.NO_WRAP))
            )
            val pub = factory.generatePublic(
                X509EncodedKeySpec(Base64.decode(publicB64, Base64.NO_WRAP))
            )
            return KeyPair(pub, priv)
        }
        val generator = KeyPairGenerator.getInstance("EC")
        generator.initialize(ECGenParameterSpec("secp256r1"))
        val pair = generator.generateKeyPair()
        prefs.edit()
            .putString(PREF_SOFTWARE_PRIVATE, Base64.encodeToString(pair.private.encoded, Base64.NO_WRAP))
            .putString(PREF_SOFTWARE_PUBLIC, Base64.encodeToString(pair.public.encoded, Base64.NO_WRAP))
            .apply()
        return pair
    }

    fun devicePublicKeySpkiB64(): String =
        Base64.encodeToString(ensureKeyPair().public.encoded, Base64.NO_WRAP)

    fun pairingSignature(code: String, deviceId: String, devicePublicKeyB64: String): String {
        val transcript = "wren-pair-v1|$code|$deviceId|$devicePublicKeyB64"
        val signer = Signature.getInstance("SHA256withECDSA")
        signer.initSign(ensureKeyPair().private)
        signer.update(transcript.toByteArray(Charsets.UTF_8))
        return Base64.encodeToString(signer.sign(), Base64.NO_WRAP)
    }

    private fun hmacHex(key: ByteArray, data: ByteArray): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key, "HmacSHA256"))
        return mac.doFinal(data).joinToString("") { "%02x".format(it.toInt() and 0xff) }
    }

    private fun confirmationKey(code: String): ByteArray =
        hkdfSha256(
            code.trim().uppercase().toByteArray(Charsets.UTF_8),
            HKDF_SALT.toByteArray(Charsets.UTF_8),
            "wren-pair-code-confirm-v1".toByteArray(Charsets.UTF_8),
            32
        )

    /** Code-derived proof sent to the workstation instead of the raw pairing code. */
    fun codeProof(
        code: String,
        deviceId: String,
        devicePublicKeyB64: String,
        clientNonce: String
    ): String {
        val transcript = "wren-pair-request-v1|$deviceId|$devicePublicKeyB64|$clientNonce"
        return hmacHex(confirmationKey(code), transcript.toByteArray(Charsets.UTF_8))
    }

    /**
     * Verify the workstation before trusting its public key. Both the P-256
     * signature and the pairing-code-bound confirmation must match.
     */
    fun verifyWorkstationConfirmation(
        code: String,
        deviceId: String,
        devicePublicKeyB64: String,
        workstationPublicKeyB64: String,
        keyGeneration: Int,
        clientNonce: String,
        workstationSignatureB64: String,
        keyConfirmationHex: String
    ) {
        val normalized = code.trim().uppercase()
        val transcript =
            "wren-pair-confirm-v1|$normalized|$deviceId|$devicePublicKeyB64|" +
                "$workstationPublicKeyB64|$keyGeneration|$clientNonce"
        val verifier = Signature.getInstance("SHA256withECDSA")
        verifier.initVerify(peerPublicKey(workstationPublicKeyB64))
        verifier.update(transcript.toByteArray(Charsets.UTF_8))
        val signature = Base64.decode(workstationSignatureB64, Base64.NO_WRAP)
        if (!verifier.verify(signature)) {
            throw SecurityException("Workstation signature does not match its public key")
        }
        val expected = hmacHex(confirmationKey(normalized), transcript.toByteArray(Charsets.UTF_8))
        val expectedBytes = expected.toByteArray(Charsets.UTF_8)
        val actualBytes = keyConfirmationHex.trim().lowercase().toByteArray(Charsets.UTF_8)
        if (!java.security.MessageDigest.isEqual(expectedBytes, actualBytes)) {
            throw SecurityException("Workstation key confirmation failed")
        }
    }

    private fun peerPublicKey(peerSpkiB64: String): java.security.PublicKey {
        val factory = KeyFactory.getInstance("EC")
        return factory.generatePublic(
            X509EncodedKeySpec(Base64.decode(peerSpkiB64, Base64.NO_WRAP))
        )
    }

    private fun deriveEnvelopeKey(
        peerSpkiB64: String,
        deviceId: String,
        keyGeneration: Int
    ): ByteArray {
        val agreement = KeyAgreement.getInstance("ECDH")
        agreement.init(ensureKeyPair().private)
        agreement.doPhase(peerPublicKey(peerSpkiB64), true)
        val shared = agreement.generateSecret()
        return hkdfSha256(
            shared,
            HKDF_SALT.toByteArray(Charsets.UTF_8),
            "wren-envelope-v1|$deviceId|$keyGeneration".toByteArray(Charsets.UTF_8),
            32
        )
    }

    private fun hkdfSha256(
        ikm: ByteArray,
        salt: ByteArray,
        info: ByteArray,
        length: Int
    ): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(salt, "HmacSHA256"))
        val prk = mac.doFinal(ikm)
        mac.init(SecretKeySpec(prk, "HmacSHA256"))
        val output = ByteArray(length)
        var previous = ByteArray(0)
        var offset = 0
        var counter = 1
        while (offset < length) {
            mac.reset()
            mac.update(previous)
            mac.update(info)
            mac.update(counter.toByte())
            previous = mac.doFinal()
            val take = minOf(previous.size, length - offset)
            System.arraycopy(previous, 0, output, offset, take)
            offset += take
            counter += 1
        }
        return output
    }

    fun sealEnvelope(
        peerSpkiB64: String,
        deviceId: String,
        keyGeneration: Int,
        counter: Int,
        payload: JSONObject
    ): JSONObject {
        val key = deriveEnvelopeKey(peerSpkiB64, deviceId, keyGeneration)
        val nonce = ByteArray(12).also { SecureRandom().nextBytes(it) }
        val aad = "wren-pair-v1|$deviceId|$keyGeneration|$counter|request".toByteArray(Charsets.UTF_8)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, SecretKeySpec(key, "AES"), GCMParameterSpec(128, nonce))
        cipher.updateAAD(aad)
        val ciphertext = cipher.doFinal(payload.toString().toByteArray(Charsets.UTF_8))
        return JSONObject()
            .put("v", ENVELOPE_VERSION)
            .put("device_id", deviceId)
            .put("key_generation", keyGeneration)
            .put("counter", counter)
            .put("nonce", Base64.encodeToString(nonce, Base64.NO_WRAP))
            .put("ciphertext", Base64.encodeToString(ciphertext, Base64.NO_WRAP))
    }

    fun openEnvelope(
        peerSpkiB64: String,
        deviceId: String,
        keyGeneration: Int,
        counter: Int,
        envelope: JSONObject
    ): JSONObject {
        val key = deriveEnvelopeKey(peerSpkiB64, deviceId, keyGeneration)
        val nonce = Base64.decode(envelope.getString("nonce"), Base64.NO_WRAP)
        val ciphertext = Base64.decode(envelope.getString("ciphertext"), Base64.NO_WRAP)
        val aad = "wren-pair-v1|$deviceId|$keyGeneration|$counter|response".toByteArray(Charsets.UTF_8)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, SecretKeySpec(key, "AES"), GCMParameterSpec(128, nonce))
        cipher.updateAAD(aad)
        val plaintext = cipher.doFinal(ciphertext)
        return JSONObject(String(plaintext, Charsets.UTF_8))
    }
}
