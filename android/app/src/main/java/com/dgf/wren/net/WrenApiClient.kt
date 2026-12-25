package com.dgf.wren.net

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

class WrenApiClient(
    private var baseUrl: String = DEFAULT_HOST,
    private var authToken: String = DEFAULT_TOKEN
) {

    companion object {
        const val DEFAULT_HOST = ""
        const val DEFAULT_TOKEN = ""
        private const val RETIRED_TOKEN_SHA256 =
            "1843dd013bce8d1d9f0c9810a03895f67f0e718e016d2cfc81a2d28f8fbe1437"

        fun usableToken(saved: String?): String {
            val value = saved?.trim().orEmpty()
            if (value.isEmpty() || isRetiredToken(value)) return ""
            return value
        }

        fun isRetiredToken(token: String): Boolean {
            val digest = MessageDigest.getInstance("SHA-256")
                .digest(token.toByteArray(Charsets.UTF_8))
            val hex = buildString(digest.size * 2) {
                for (byte in digest) append("%02x".format(byte.toInt() and 0xff))
            }
            return hex == RETIRED_TOKEN_SHA256
        }
    }

    private var pairedDeviceId: String = ""
    private var pairedWorkstationPublicKey: String = ""
    private var pairedKeyGeneration: Int = 0
    private var pairedCounter: Int = 0
    private var e2eeCrypto: WrenE2eeCrypto? = null

    private val client = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .addInterceptor { chain ->
            val original = chain.request()
            val reqBuilder = original.newBuilder()
            if (authToken.isNotBlank()) {
                reqBuilder.header("Authorization", "Bearer $authToken")
            }
            chain.proceed(reqBuilder.build())
        }
        .build()

    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    fun updateBaseUrl(newUrl: String) {
        baseUrl = newUrl.trimEnd('/')
    }

    fun getBaseUrl(): String = baseUrl

    fun setAuthToken(token: String) {
        authToken = token.trim()
    }

    fun getAuthToken(): String = authToken

    fun setCrypto(crypto: WrenE2eeCrypto?) {
        e2eeCrypto = crypto
    }

    fun setPairingState(deviceId: String, workstationPublicKey: String, keyGeneration: Int, counter: Int) {
        pairedDeviceId = deviceId.trim()
        pairedWorkstationPublicKey = workstationPublicKey.trim()
        pairedKeyGeneration = keyGeneration
        pairedCounter = counter
    }

    fun clearPairingState() {
        pairedDeviceId = ""
        pairedWorkstationPublicKey = ""
        pairedKeyGeneration = 0
        pairedCounter = 0
    }

    fun isPaired(): Boolean =
        pairedDeviceId.isNotBlank() && pairedWorkstationPublicKey.isNotBlank() && pairedKeyGeneration > 0

    fun getPairedDeviceId(): String = pairedDeviceId

    fun getPairedWorkstationPublicKey(): String = pairedWorkstationPublicKey

    fun getPairedKeyGeneration(): Int = pairedKeyGeneration

    fun getPairedCounter(): Int = pairedCounter

    private fun execute(req: Request): String {
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string() ?: ""
            if (!resp.isSuccessful) {
                throw IllegalStateException("HTTP ${resp.code}: ${body.take(180)}")
            }
            return body.ifBlank { "{}" }
        }
    }

    suspend fun getConnectInfo(): Result<JSONObject> = withContext(Dispatchers.IO) {
        try {
            val req = Request.Builder().url("$baseUrl/api/connect").get().build()
            Result.success(JSONObject(execute(req)))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun getStatus(): Result<JSONObject> = withContext(Dispatchers.IO) {
        val crypto = e2eeCrypto
        if (isPaired() && crypto != null) {
            return@withContext sendEncryptedOp("status", JSONObject(), crypto)
        }
        try {
            val req = Request.Builder().url("$baseUrl/api/status").get().build()
            Result.success(JSONObject(execute(req)))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun completePairing(
        code: String,
        deviceId: String,
        devicePublicKey: String,
        deviceName: String,
        signatureB64: String,
        crypto: WrenE2eeCrypto
    ): Result<JSONObject> = withContext(Dispatchers.IO) {
        try {
            val normalizedCode = code.trim().uppercase()
            val nonceBytes = ByteArray(16)
            java.security.SecureRandom().nextBytes(nonceBytes)
            val clientNonce = java.util.Base64.getUrlEncoder()
                .withoutPadding()
                .encodeToString(nonceBytes)
            val proof = crypto.codeProof(normalizedCode, deviceId, devicePublicKey, clientNonce)
            val payload = JSONObject()
                .put("code_proof", proof)
                .put("client_nonce", clientNonce)
                .put("device_id", deviceId)
                .put("device_public_key", devicePublicKey)
                .put("signature", signatureB64)
                .put("device_name", deviceName)
                .put("client_time", System.currentTimeMillis() / 1000.0)
                .toString()
            val req = Request.Builder()
                .url("$baseUrl/api/pair/complete")
                .post(payload.toRequestBody(jsonMedia))
                .build()
            val obj = JSONObject(execute(req))
            val realDeviceId = obj.optString("device_id", deviceId)
            val wsPublic = obj.optString("workstation_public_key")
            val generation = obj.optInt("key_generation", 0)
            try {
                if (wsPublic.isBlank() || generation <= 0) {
                    throw SecurityException("Workstation pairing response is incomplete")
                }
                if (realDeviceId != deviceId) {
                    throw SecurityException("Workstation pairing response changed the device id")
                }
                if (obj.optString("client_nonce") != clientNonce) {
                    throw SecurityException("Workstation pairing response nonce mismatch")
                }
                crypto.verifyWorkstationConfirmation(
                    normalizedCode,
                    realDeviceId,
                    devicePublicKey,
                    wsPublic,
                    generation,
                    clientNonce,
                    obj.optString("workstation_signature"),
                    obj.optString("key_confirmation")
                )
            } catch (e: Exception) {
                // The workstation may already have stored this device id. Reset
                // the local id so a fresh pairing code can be retried.
                if (!isPaired()) crypto.resetDeviceId()
                throw e
            }
            Result.success(obj)
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    /** Send one E2EE-sealed operation and return the decrypted response result. */
    suspend fun sendEncryptedOp(
        op: String,
        args: JSONObject,
        crypto: WrenE2eeCrypto
    ): Result<JSONObject> = withContext(Dispatchers.IO) {
        try {
            if (!isPaired()) throw IllegalStateException("Device is not paired")
            pairedCounter += 1
            val counter = pairedCounter
            val envelope = crypto.sealEnvelope(
                pairedWorkstationPublicKey,
                pairedDeviceId,
                pairedKeyGeneration,
                counter,
                JSONObject().put("op", op).put("args", args)
            )
            val req = Request.Builder()
                .url("$baseUrl/api/pair/envelope")
                .post(envelope.toString().toRequestBody(jsonMedia))
                .build()
            val responseEnvelope = JSONObject(execute(req))
            val opened = crypto.openEnvelope(
                pairedWorkstationPublicKey,
                pairedDeviceId,
                pairedKeyGeneration,
                counter,
                responseEnvelope
            )
            Result.success(opened.optJSONObject("result") ?: opened)
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun setMode(mode: String): Result<String> = withContext(Dispatchers.IO) {
        try {
            val payload = JSONObject().put("mode", mode).toString()
            val req = Request.Builder()
                .url("$baseUrl/api/mode")
                .post(payload.toRequestBody(jsonMedia))
                .build()
            Result.success(execute(req))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun searchFiles(query: String): Result<String> = withContext(Dispatchers.IO) {
        try {
            val req = Request.Builder().url("$baseUrl/api/files/search?q=$query").get().build()
            Result.success(execute(req))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun readFile(path: String): Result<String> = withContext(Dispatchers.IO) {
        try {
            val payload = JSONObject().put("file_path", path).toString()
            val req = Request.Builder()
                .url("$baseUrl/api/files/read")
                .post(payload.toRequestBody(jsonMedia))
                .build()
            Result.success(execute(req))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    suspend fun attachFile(path: String): Result<Boolean> = withContext(Dispatchers.IO) {
        try {
            val payload = JSONObject().put("file_path", path).toString()
            val req = Request.Builder()
                .url("$baseUrl/api/files/attach")
                .post(payload.toRequestBody(jsonMedia))
                .build()
            execute(req)
            Result.success(true)
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    /**
     * Connect to the workstation WebSocket endpoint (/ws/connect)
     * for dictation, conversation, and paste previews.
     */
    fun connectWebSocket(listener: WebSocketListener): WebSocket {
        val tokenParam = if (authToken.isNotBlank()) "?token=$authToken" else ""
        val wsUrl = baseUrl.replace("http://", "ws://").replace("https://", "wss://") + "/ws/connect" + tokenParam
        val request = Request.Builder().url(wsUrl).build()
        return client.newWebSocket(request, listener)
    }
}
