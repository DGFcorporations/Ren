"""Source contract for the Slice 1 Android shell capability spike."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANDROID_MAIN = ROOT / "android/app/src/main"
JAVA = ANDROID_MAIN / "java/com/dgf/wren"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_manifest_declares_overlay_and_foreground_audio_services():
    manifest = _read(ANDROID_MAIN / "AndroidManifest.xml")
    assert 'android.permission.SYSTEM_ALERT_WINDOW' in manifest
    assert 'android.permission.FOREGROUND_SERVICE' in manifest
    assert 'android.permission.FOREGROUND_SERVICE_MICROPHONE' in manifest
    assert 'android:name=".service.FloatingOrbService"' in manifest
    assert 'android:foregroundServiceType="specialUse"' in manifest
    assert 'android:name=".service.MicService"' in manifest
    assert 'android:foregroundServiceType="microphone"' in manifest


def test_overlay_service_uses_application_overlay_and_reconnects():
    source = _read(JAVA / "service/FloatingOrbService.kt")
    assert "TYPE_APPLICATION_OVERLAY" in source
    assert "FOREGROUND_SERVICE_TYPE_SPECIAL_USE" in source
    assert "updateViewLayout" in source
    assert "postDelayed" in source and "initWebSocket()" in source
    assert "connectWebSocket" in source


def test_mic_service_captures_audio_in_foreground_and_retries():
    source = _read(JAVA / "service/MicService.kt")
    assert "AudioRecord" in source
    assert "MediaRecorder.AudioSource.VOICE_RECOGNITION" in source
    assert "FOREGROUND_SERVICE_TYPE_MICROPHONE" in source
    assert "RECORD_AUDIO" in source
    assert "RECONNECT_DELAY_MS" in source
    assert "Thread.sleep(RECONNECT_DELAY_MS)" in source


def test_main_activity_exposes_spike_button_that_starts_both_services():
    source = _read(JAVA / "MainActivity.kt")
    layout = _read(ANDROID_MAIN / "res/layout/activity_main.xml")
    assert "btn_shell_spike" in layout
    assert "btn_shell_spike" in source
    assert "FloatingOrbService::class.java" in source
    assert "MicService::class.java" in source
    assert "MicService.isCapturing" in source


def test_spike_receipt_is_recorded():
    receipt = ROOT / "docs/architecture/wren-concierge-spike-receipt.md"
    text = _read(receipt)
    assert "Slice 1" in text
    assert "assembleDebug" in text
    assert "DEVICE-PENDING CANDIDATE" in text
    assert "does **not** override the separate minimal Java capability spike" in text
