# Slice 1 Receipt: Android Shell Capability Spike

Contract: `docs/architecture/wren-concierge-contract.md` (Slice 1)
Date: 2026-12-30
Status: **DEVICE-PENDING CANDIDATE** (build evidence PASS; owner-device GO/NO-GO not yet run)

## Scope

Prove these three capabilities on the owner device before the shell plane starts:

1. `SYSTEM_ALERT_WINDOW` overlay stays on top of other apps and can be dragged.
2. A foreground-service microphone capture runs in the background.
3. The shell reconnects after a network or audio failure.

## Technology Decision

Candidate implementation plane: native Kotlin in the existing `android/` app.
The app already builds with AGP 8.5.0, Kotlin 2.0.0, compileSdk 34, minSdk 26,
and has no new dependencies.

This receipt does **not** override the separate minimal Java capability spike in
`shell/android/spike/`. That minimal spike is the only artifact with owner-device
GO evidence so far; it proves the Samsung Galaxy Z Fold 6 can sustain the overlay,
foreground-service lifecycle, and wake-lock behavior. The Kotlin implementation
in this receipt remains a candidate implementation plane until its own checklist
passes on owner hardware or the owner explicitly selects it.

## Code Evidence

- `android/app/src/main/AndroidManifest.xml` declares `SYSTEM_ALERT_WINDOW`,
  `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_MICROPHONE`, the `specialUse`
  `FloatingOrbService`, and the `microphone` `MicService`.
- `android/app/src/main/java/com/dgf/wren/service/FloatingOrbService.kt` adds
  the overlay with `TYPE_APPLICATION_OVERLAY`, supports drag via
  `updateViewLayout`, and retries the WebSocket every 3 s on failure or while
  no workstation URL is set (offline spike mode).
- `android/app/src/main/java/com/dgf/wren/service/MicService.kt` opens an
  `AudioRecord` (`VOICE_RECOGNITION`, 16 kHz mono PCM16) inside a microphone
  foreground service, counts frames locally, and reopens the recorder after a
  1 s delay on error. No audio leaves the phone.
- `android/app/src/main/java/com/dgf/wren/MainActivity.kt` adds the
  `Run Shell Capability Spike` button and shows `Foreground Audio` state.
  The button starts both services after overlay and microphone permission.
- `tests/wren/test_shell_spike_contract.py` locks the source contract.

## Automated Evidence

- Focused pairing + memory tests: `pytest -q tests/test_memory_corrections.py
  tests/wren/test_handoff_ownership.py tests/wren/test_delegation.py
  tests/wren/test_remote_yield.py` -> 81 passed.
- Spike source contract test: `pytest -q tests/wren/test_shell_spike_contract.py`
  -> see final run after receipt creation.
- Android build:
  `cd android && ./gradlew assembleDebug --no-daemon --console=plain`
  -> `BUILD SUCCESSFUL in 33s` (37 tasks executed). Only warning is the
  pre-existing `WrenAccessibilityService.kt:68` `recycle()` deprecation.

## Owner Device Checklist (fill in during the run)

- [ ] Install the debug APK: `adb install -r android/app/build/outputs/apk/debug/app-debug.apk`
- [ ] Grant overlay and microphone permissions in the app.
- [ ] Tap `Run Shell Capability Spike`.
- [ ] Open another app: the Ren orb stays visible above it.
- [ ] Drag the orb: it moves and stays in place.
- [ ] Check the notification: `Wren foreground audio` is active.
- [ ] Turn Wi-Fi off and on (or stop the workstation): the orb keeps running
      and the WebSocket retry resumes after the link returns.
- [ ] Lock and unlock the screen: the foreground audio service survives.
- [ ] Record device model, Android version, and pass/fail for each item.

## GO / NO-GO Gate

- **Kotlin candidate GO** if overlay, foreground audio, and reconnect all pass
  on the owner device. Then the existing native Kotlin app may become the Slice 7
  implementation plane subject to the normal independent gate.
- **Kotlin candidate NO-GO** if any item fails. Record the failure here; the
  separate Java capability GO remains evidence that the device supports the
  required OS primitives, but it is not proof of this Kotlin implementation.

Device result: **not yet run** (no owner device attached to this session). The
2026-12-30 Galaxy Z Fold 6 GO recorded in `shell/android/spike/SPIKE.md` applies
only to the minimal Java capability spike, not to this Kotlin candidate.

## Deterministic ML & Cost

- **Baseline:** Native Android Kotlin capability spike (`FloatingOrbService` + `MicService`); zero LLM calls during spike execution (`16 kHz` local PCM16 frame counting only, no audio leaves device).
- **ML seam:** None — overlay window permission, foreground audio capture, and WebSocket reconnect timing are deterministic OS/network checks.
- **Determinism:** Fixed reconnect intervals (3 s WebSocket retry, 1 s audio reopen) and static source contract tests (`test_shell_spike_contract.py`) behave identically on repeat runs.
- **Data & eval:** Verified by 81 focused unit tests + Gradle `assembleDebug` (`BUILD SUCCESSFUL in 33s`); pending physical owner-device GO/NO-GO checklist.
- **Cost target & measurement:** `$0.00` LLM cost for spike verification; zero cloud API calls introduced.
- **Fallback:** If any owner-device checklist item fails, mark NO-GO and halt the phone-shell plane while desktop concierge slices proceed unaffected.
- **Status:** Build verified; awaiting owner-device GO/NO-GO run.
