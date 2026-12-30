package com.dgf.wren.service

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import kotlin.concurrent.thread

/**
 * Foreground-service audio spike: holds an AudioRecord capture in a microphone
 * foreground service and reopens it after an error. No audio leaves the phone.
 */
class MicService : Service() {

    companion object {
        const val CHANNEL_ID = "wren_audio_channel"
        const val NOTIF_ID = 4401
        const val SAMPLE_RATE = 16000
        const val RECONNECT_DELAY_MS = 1000L

        @Volatile
        var isCapturing: Boolean = false

        @Volatile
        var framesRead: Long = 0L
    }

    @Volatile
    private var running = false
    private var captureThread: Thread? = null

    @Volatile
    private var recorder: AudioRecord? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val notification = createNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIF_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            )
        } else {
            startForeground(NOTIF_ID, notification)
        }
        startCapture()
        return START_STICKY
    }

    private fun startCapture() {
        if (running) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED
        ) {
            isCapturing = false
            return
        }
        running = true
        captureThread = thread(name = "wren-mic-spike", isDaemon = true) {
            val minBuffer = AudioRecord.getMinBufferSize(
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT
            )
            val bufferBytes = maxOf(minBuffer, 2048)
            val buffer = ShortArray(bufferBytes / 2)
            while (running) {
                var record: AudioRecord? = null
                try {
                    record = AudioRecord(
                        MediaRecorder.AudioSource.VOICE_RECOGNITION,
                        SAMPLE_RATE,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                        bufferBytes
                    )
                    if (record.state != AudioRecord.STATE_INITIALIZED) {
                        throw IllegalStateException("AudioRecord not initialized")
                    }
                    record.startRecording()
                    recorder = record
                    isCapturing = true
                    while (running) {
                        val read = record.read(buffer, 0, buffer.size)
                        if (read > 0) {
                            framesRead += read.toLong()
                        } else if (read < 0) {
                            break
                        }
                    }
                } catch (_: Exception) {
                    isCapturing = false
                } finally {
                    try {
                        record?.stop()
                    } catch (_: Exception) {
                    }
                    try {
                        record?.release()
                    } catch (_: Exception) {
                    }
                    if (recorder === record) recorder = null
                }
                if (running) {
                    // Reopen the recorder after an error so the spike proves reconnect.
                    isCapturing = false
                    try {
                        Thread.sleep(RECONNECT_DELAY_MS)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
            isCapturing = false
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Wren Audio Capture",
                NotificationManager.IMPORTANCE_LOW
            )
            val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            manager.createNotificationChannel(channel)
        }
    }

    private fun createNotification(): Notification {
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Wren foreground audio")
            .setContentText("Microphone foreground-service spike is active.")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    override fun onDestroy() {
        running = false
        try {
            recorder?.stop()
        } catch (_: Exception) {
        }
        captureThread?.interrupt()
        captureThread = null
        isCapturing = false
        super.onDestroy()
    }
}
