package com.dgf.wren

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.dgf.wren.net.WrenApiClient
import com.dgf.wren.net.WrenE2eeCrypto
import com.dgf.wren.service.FloatingOrbService
import com.dgf.wren.service.MicService
import com.dgf.wren.service.WrenAccessibilityService
import kotlinx.coroutines.launch

class MainActivity : AppCompatActivity() {

    private val PERM_REQ_AUDIO = 1001
    private val PERM_REQ_NOTIF = 1002
    private val PREFS_NAME = "wren_prefs"
    private val PREF_HOST = "host_url"
    private val PREF_TOKEN = "auth_token"
    private val PREF_MODE = "active_mode"
    private val PREF_PAIRED = "paired"
    private val PREF_DEVICE_ID = "paired_device_id"
    private val PREF_WS_PUBLIC = "paired_workstation_public_key"
    private val PREF_KEY_GEN = "paired_key_generation"
    private val PREF_COUNTER = "paired_counter"

    private lateinit var apiClient: WrenApiClient
    private lateinit var e2ee: WrenE2eeCrypto

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val savedHost = prefs.getString(PREF_HOST, "") ?: ""
        val savedToken = WrenApiClient.usableToken(prefs.getString(PREF_TOKEN, ""))

        apiClient = WrenApiClient(savedHost, savedToken)

        e2ee = WrenE2eeCrypto(this)
        apiClient.setCrypto(e2ee)
        if (prefs.getBoolean(PREF_PAIRED, false)) {
            apiClient.setPairingState(
                WrenE2eeCrypto.deviceId(this),
                prefs.getString(PREF_WS_PUBLIC, "") ?: "",
                prefs.getInt(PREF_KEY_GEN, 0),
                prefs.getInt(PREF_COUNTER, 0)
            )
        }

        val editHost = findViewById<EditText>(R.id.edit_host)
        val editToken = findViewById<EditText>(R.id.edit_token)
        val editPairCode = findViewById<EditText>(R.id.edit_pair_code)
        val btnPairDevice = findViewById<Button>(R.id.btn_pair_device)
        val btnUnpair = findViewById<Button>(R.id.btn_unpair)
        val pairStatusText = findViewById<TextView>(R.id.pair_status_text)
        editHost.setText(savedHost)
        editToken.setText(savedToken)

        val btnModeElevate = findViewById<Button>(R.id.btn_mode_elevate)
        val btnModeAgent = findViewById<Button>(R.id.btn_mode_agent)
        val btnModeBrainstorm = findViewById<Button>(R.id.btn_mode_brainstorm)

        val btnOverlay = findViewById<Button>(R.id.btn_overlay)
        val btnA11y = findViewById<Button>(R.id.btn_a11y)
        val btnMic = findViewById<Button>(R.id.btn_mic)
        val btnStartOrb = findViewById<Button>(R.id.btn_start_orb)
        val btnShellSpike = findViewById<Button>(R.id.btn_shell_spike)

        fun rememberConnection(): Boolean {
            val host = editHost.text.toString().trim()
            val token = WrenApiClient.usableToken(editToken.text.toString())
            if (host.isEmpty() || token.isEmpty()) {
                Toast.makeText(
                    this,
                    "Enter the workstation address and the pairing token",
                    Toast.LENGTH_LONG
                ).show()
                return false
            }
            prefs.edit().putString(PREF_HOST, host).putString(PREF_TOKEN, token).apply()
            apiClient.updateBaseUrl(host)
            apiClient.setAuthToken(token)
            return true
        }

        fun handleSetMode(mode: String) {
            if (!rememberConnection()) return
            prefs.edit().putString(PREF_MODE, mode).apply()
            lifecycleScope.launch {
                val res = apiClient.setMode(mode)
                if (res.isSuccess) {
                    Toast.makeText(this@MainActivity, "Active Mode: $mode", Toast.LENGTH_SHORT).show()
                } else {
                    Toast.makeText(this@MainActivity, "Failed to reach desktop: ${res.exceptionOrNull()?.message}", Toast.LENGTH_LONG).show()
                }
            }
        }

        btnModeElevate.setOnClickListener { handleSetMode("elevate") }
        btnModeAgent.setOnClickListener { handleSetMode("agent") }
        btnModeBrainstorm.setOnClickListener { handleSetMode("brainstorm") }

        btnPairDevice.setOnClickListener {
            val host = editHost.text.toString().trim()
            val code = editPairCode.text.toString().trim().uppercase()
            if (host.isEmpty()) {
                Toast.makeText(this, "Enter the workstation address first", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (code.length != 12) {
                Toast.makeText(this, "Enter the 12-character pairing code from the workstation Orb", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            apiClient.updateBaseUrl(host)
            lifecycleScope.launch {
                val deviceId = WrenE2eeCrypto.deviceId(this@MainActivity)
                val devicePublic = e2ee.devicePublicKeySpkiB64()
                val signature = e2ee.pairingSignature(code, deviceId, devicePublic)
                val result = apiClient.completePairing(
                    code, deviceId, devicePublic, Build.MODEL ?: "Android", signature, e2ee
                )
                result.fold(
                    onSuccess = { obj ->
                        // completePairing already verified the workstation signature
                        // and the code-bound confirmation before reaching here.
                        val realDeviceId = obj.optString("device_id", deviceId)
                        val wsPublic = obj.optString("workstation_public_key")
                        val generation = obj.optInt("key_generation", 1)
                        prefs.edit()
                            .putString(PREF_HOST, host)
                            .putBoolean(PREF_PAIRED, true)
                            .putString(PREF_DEVICE_ID, realDeviceId)
                            .putString(PREF_WS_PUBLIC, wsPublic)
                            .putInt(PREF_KEY_GEN, generation)
                            .putInt(PREF_COUNTER, 0)
                            .apply()
                        apiClient.setPairingState(realDeviceId, wsPublic, generation, 0)
                        editPairCode.setText("")
                        updateStatus()
                        Toast.makeText(
                            this@MainActivity,
                            "Paired with workstation (generation $generation)",
                            Toast.LENGTH_LONG
                        ).show()
                    },
                    onFailure = { err ->
                        Toast.makeText(
                            this@MainActivity,
                            "Pairing failed: ${err.message}",
                            Toast.LENGTH_LONG
                        ).show()
                    }
                )
            }
        }

        btnUnpair.setOnClickListener {
            prefs.edit()
                .putBoolean(PREF_PAIRED, false)
                .remove(PREF_DEVICE_ID)
                .remove(PREF_WS_PUBLIC)
                .remove(PREF_KEY_GEN)
                .remove(PREF_COUNTER)
                .apply()
            apiClient.clearPairingState()
            WrenE2eeCrypto.deleteDeviceKeys(this)
            updateStatus()
            Toast.makeText(
                this,
                "Unpaired on this phone. Revoke it on the workstation Orb too.",
                Toast.LENGTH_LONG
            ).show()
        }

        pairStatusText.text = if (prefs.getBoolean(PREF_PAIRED, false)) {
            "Paired (generation ${prefs.getInt(PREF_KEY_GEN, 0)}). Status calls use end-to-end encryption."
        } else {
            "Not paired. Enter the workstation URL and a code from the Orb's PAIR button."
        }

        btnOverlay.setOnClickListener {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(this)) {
                val intent = Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:$packageName")
                )
                startActivity(intent)
            } else {
                Toast.makeText(this, "Overlay permission already granted!", Toast.LENGTH_SHORT).show()
            }
        }

        btnA11y.setOnClickListener {
            val intent = Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
            startActivity(intent)
            Toast.makeText(this, "Enable Ren in Accessibility settings", Toast.LENGTH_LONG).show()
        }

        btnMic.setOnClickListener {
            val needs = mutableListOf(Manifest.permission.RECORD_AUDIO)
            if (Build.VERSION.SDK_INT >= 33) {
                needs.add(Manifest.permission.POST_NOTIFICATIONS)
            }
            val missing = needs.filter {
                ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
            }
            if (missing.isNotEmpty()) {
                ActivityCompat.requestPermissions(this, missing.toTypedArray(), PERM_REQ_AUDIO)
            } else {
                Toast.makeText(this, "Microphone permission already granted!", Toast.LENGTH_SHORT).show()
            }
        }

        btnShellSpike.setOnClickListener {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(this)) {
                startActivity(
                    Intent(
                        Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:$packageName")
                    )
                )
                Toast.makeText(this, "Grant overlay permission, then run the spike again.", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), PERM_REQ_AUDIO)
                Toast.makeText(this, "Grant microphone permission, then run the spike again.", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            val orbIntent = Intent(this, FloatingOrbService::class.java)
            val micIntent = Intent(this, MicService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(orbIntent)
                startForegroundService(micIntent)
            } else {
                startService(orbIntent)
                startService(micIntent)
            }
            Toast.makeText(
                this,
                "Spike running: draggable overlay, foreground audio, reconnect retry.",
                Toast.LENGTH_LONG
            ).show()
        }

        btnStartOrb.setOnClickListener {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(this)) {
                Toast.makeText(this, "Please grant Overlay permission first!", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (Build.VERSION.SDK_INT >= 33 &&
                ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), PERM_REQ_NOTIF)
            }
            rememberConnection()
            val host = editHost.text.toString().trim()
            val token = WrenApiClient.usableToken(editToken.text.toString())
            if (host.isEmpty() || token.isEmpty()) return@setOnClickListener

            val intent = Intent(this, FloatingOrbService::class.java).apply {
                putExtra("host_url", host)
                putExtra("auth_token", token)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(intent)
            } else {
                startService(intent)
            }
            Toast.makeText(this, "Ren orb is on. Tap it to dictate.", Toast.LENGTH_SHORT).show()
        }
    }

    override fun onResume() {
        super.onResume()
        updateStatus()
    }

    private fun updateStatus() {
        val statusText = findViewById<TextView>(R.id.status_text)
        val hasOverlay = Build.VERSION.SDK_INT < Build.VERSION_CODES.M || Settings.canDrawOverlays(this)
        val hasA11y = WrenAccessibilityService.instance != null
        val hasMic = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val paired = prefs.getBoolean(PREF_PAIRED, false)

        val sb = StringBuilder("=== Service Status ===\n")
        sb.append("• Overlay Permission: ").append(if (hasOverlay) "READY" else "NEEDED").append("\n")
        sb.append("• Accessibility Service: ").append(if (hasA11y) "ACTIVE" else "DISABLED").append("\n")
        sb.append("• Microphone Access: ").append(if (hasMic) "GRANTED" else "NEEDED").append("\n")
        sb.append("• E2EE Device Pairing: ")
            .append(if (paired) "ACTIVE (generation ${prefs.getInt(PREF_KEY_GEN, 0)})" else "NOT PAIRED")
            .append("\n")
        sb.append("• Foreground Audio: ")
            .append(if (MicService.isCapturing) "CAPTURING" else "IDLE")
            .append("\n")

        statusText.text = sb.toString()
    }
}
