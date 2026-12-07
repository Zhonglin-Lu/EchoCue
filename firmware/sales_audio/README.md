**English** · [简体中文](README.zh_CN.md)

# AI Passport Sales Audio Probe

This standalone ESP-IDF 5.5.3 firmware evaluates microphone capture and Wi-Fi upload on one FoloToy AI Passport. With the participants' consent, use simulated conversations. The receiver can run in the cloud or on a mutually reachable LAN.

## Current cloud test

The 2026-11-25 test badge `F835D4` uses verified firmware archive `23f12c30` and uploads directly to `47.111.230.74:8765`. Its existing Wi-Fi settings and receiver key were retained. The computer and badge do not need to share a Wi-Fi network. This endpoint change did not rebuild or reflash the application.

The independent `ai-passport-audio.service` listens on server loopback port 18766. Nginx forwards only `/v1/audio/`, with request buffering disabled and a 512 KB per-request limit. Audio is stored under `/opt/ai-passport-audio/data/<device>/<session>.wav`, with private access; it is not a public download directory. The shopfloor service and its database are unchanged. Public chunked-upload, WAV finalization and unauthorized-request rejection passed with generated silence. Actual microphone upload and sound quality require device acceptance.

After the badge shows `READY`, hold OK for one second to start a simulated conversation, then hold it again to stop. Wait for `SAVED`, which requires the receiver to confirm the final WAV. Start with 20 seconds before longer tests. Speech recognition is not included. The current cloud test uses HTTP and a separate receiver key; transport encryption is still required before production deployment.

The first actual cloud recording was accepted as `SAVED`: 8.48 seconds, 16 kHz,
16-bit mono WAV, 424 capture frames and one tail slice. The downloaded WAV
matches the server checksum. The device reported zero read errors, I2S overruns
and queue drops. This checks a short recording, not speech intelligibility,
multi-slice continuity, 30-minute stability or battery endurance. The temporary
local receiver was stopped and its explicitly added TCP 8766 firewall rule removed.

The subsequent multi-slice board test also reached `SAVED`: the actual file is
49.72 seconds, with five consecutive PCM slices and 795,520 mono samples. This
verifies full ten-second slices plus the final tail through the public endpoint.
The exported file matches the cloud checksum. Listening quality, longer-session
stability and battery endurance remain separate acceptance items.

The following LAN instructions remain an optional alternative. A badge on one private network cannot necessarily reach a receiver on another network.

## Build and flash

Run from the repository root in ESP-IDF 5.5.3 PowerShell:

    pwsh -File sales_audio/build.ps1
    pwsh -File sales_audio/build.ps1 -FlashPort COM10

The second command builds, verifies the image, reads the connected badge's partition table, then writes only a compatible factory application at 0x10000. Use the badge's actual port. This replaces the previous application and preserves the layout, NVS and device identity partition. To restore the shopfloor application, use the corresponding archived application image. The verified image and debug artifacts are placed under build/sales-audio/.

## Receive and record

Use a trusted LAN that allows the computer and the badge to reach each other. The badge requires 2.4 GHz Wi-Fi. In one terminal:

    python sales_audio/receiver.py serve

In another terminal, enter the receiver computer's LAN IPv4 address and the badge's serial port:

    python sales_audio/receiver.py configure COM10 --ip 192.168.1.23

The setup prompts for Wi-Fi credentials, stores them and a separate receiver key in the badge's audio_probe namespace, then restarts the app. If port 8765 is already in use, pass an available port with --port to both commands. Python serial configuration and monitoring require pyserial, which is part of the ESP-IDF Python environment.

After READY appears, hold OK for about one second to record. Hold it again to stop and submit the tail. SAVED confirms successful WAV creation. The receiver prints the file under build/sales-audio-recordings/<device>/<session>.wav. The session directory retains normally acknowledged slices. A press wakes the screen, which blanks after ten seconds of inactivity.

## Evaluation

    python sales_audio/receiver.py monitor COM10
    python sales_audio/receiver.py monitor COM10 gain 18 1
    python sales_audio/receiver.py monitor COM10 record 1800

Use one serial monitor at a time. Ctrl+C closes the monitor without stopping a recording. The gain command takes an analog PGA setting from 0 to 42 dB in 6 dB steps and 0 or 1 for digital ALC. The settings apply to the next recording. Digital ALC cannot repair clipping upstream of the ADC.

- Wear the badge and use the same script with near- and far-field speech in 60–65 dB background noise. At 1.5 metres, compare 18 dB with ALC on, 18 dB with ALC off, and 12 dB with ALC on. Listen for clipping and check important numbers and objections against a reference transcript. Record a five-minute sample for the diarization check.
- A 30-minute session should produce 90,000 frames, 180 slices and a 30-minute WAV. Check for resets, I2S overruns, read errors, queue drops, and a sustained decline in the largest available heap block. The fixed-size queue holds 24 frames of 20 ms each, or 480 ms.
- For battery measurements, fully charge and unplug USB. Cycle 20 minutes recording/uploading and 40 minutes in standby, using the badge buttons. Record the measured runtime.
- Feed the WAV to the chosen diarizing ASR and compare the far-field speaker's key utterances with the reference. Diarization and the sales analysis agent are outside this firmware and receiver.

The probe sends 16 kHz, 16-bit mono PCM, acknowledges one slice per ten seconds and supports a shorter tail. A queue or transport failure is visible on the badge instead of being silently counted as a complete WAV.
