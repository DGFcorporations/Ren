# Wren Concierge — Slice 1: Android Capability Spike (GO/NO-GO gate)

## What this proves on device
1. Overlay orb: SYSTEM_ALERT_WINDOW — orb persists over other apps after leaving the spike app.
2. Foreground-service audio lifecycle: persistent notification + wake lock hold while orb lives.
3. Foundation for reconnect logic (voice transport hooks in later slices — this spike is capability-only, no audio streaming yet).

## How to test (5 minutes)
1. Install wren-spike.apk on the phone (adb install, or copy and open on device; allow install from unknown source).
2. Open "Wren Spike" → tap "grant overlay permission" → enable for this app → back.
3. Tap "start orb service" → leave the app (home button).
4. PASS criteria: circular W orb floats over home screen/other apps; persistent notification present; tapping orb shows alive toast; survives screen off/on.
5. FAIL criteria: orb dies when app leaves foreground, or overlay permission unavailable.
6. Report GO or NO-GO with device model + Android version — decides shell technology for slice 6.

## Build reproduction
`cd shell/android/spike && ./build.sh` — hermetic, SDK-only, zero network, zero gradle.

## VERDICT: GO — owner device acceptance 2026-12-30
Device: Samsung Galaxy Z Fold 6. Overlay orb persistence, foreground-service
lifecycle, and wake-lock behavior PROVEN on owner hardware. Shell technology
gate PASSED — full shell build authorized on this foundation per contract slice 6.
