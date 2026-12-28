"""Live in-memory audio level and packet-loss monitor for XVF3800 Wi-Fi stream."""

from __future__ import annotations

import argparse
import sys
import time

import numpy as np

from .udp_audio import UdpAudioReceiver


def _meter(db: float, width: int = 24) -> str:
    clamped = max(-60.0, min(0.0, db))
    filled = int(round((clamped + 60.0) / 60.0 * width))
    return "#" * filled + "-" * (width - filled)


def main() -> None:
    parser = argparse.ArgumentParser(description="Monitor ReSpeaker XVF3800 ESP32-S3 Wi-Fi audio stream.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=12345, help="UDP port (default: 12345)")
    parser.add_argument("--interval", type=float, default=0.5, help="Display update interval seconds")
    parser.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = run forever)")
    args = parser.parse_args()

    print(f"Listening for ESP32-S3 HAAU audio on udp://{args.host}:{args.port} (Ctrl+C to stop)...")
    print("Audio stays in RAM only; nothing is recorded to disk.\n")

    start_ts = time.monotonic()
    window_chunks: list[np.ndarray] = []
    window_start = start_ts
    last_info: str = ""
    announced = False
    offline_printed = False

    try:
        with UdpAudioReceiver(host=args.host, port=args.port, timeout_s=1.0) as rx:
            for frame in rx.frames():
                now = time.monotonic()
                if args.duration > 0 and (now - start_ts) >= args.duration:
                    break

                if frame is None:
                    if not offline_printed:
                        print("[WAIT] No UDP audio packets received in last 1s (device offline or muted/disconnected)")
                        offline_printed = True
                    continue

                offline_printed = False
                if not announced:
                    mode = "XVF3800=I2S-Master / ESP32=Slave" if frame.xvf_is_master else "ESP32=I2S-Master / XVF3800=Slave"
                    i2c = "XVF3800@0x2C OK" if frame.i2c_xvf_found else "XVF3800 I2C not seen"
                    last_info = f"src={frame.source_ip} rate={frame.sample_rate}Hz ch={frame.channels} ({mode}, {i2c})"
                    print(f"[CONNECTED] {last_info}")
                    announced = True

                window_chunks.append(frame.samples)
                if (now - window_start) >= args.interval:
                    buf = np.concatenate(window_chunks, axis=0)
                    window_chunks.clear()
                    window_start = now

                    rms = np.sqrt(np.mean(buf * buf, axis=0))
                    db = 20.0 * np.log10(np.maximum(rms, 1e-6))
                    peak = np.max(np.abs(buf), axis=0)
                    loss_pct = rx.stats.loss_rate * 100.0

                    if buf.shape[1] >= 2:
                        print(
                            f"Ch0 {db[0]:5.1f}dB [{_meter(float(db[0]))}] pk={peak[0]:.3f} | "
                            f"Ch1 {db[1]:5.1f}dB [{_meter(float(db[1]))}] pk={peak[1]:.3f} | "
                            f"pkt={rx.stats.packets_received} lost={rx.stats.packets_lost} ({loss_pct:.2f}%)",
                            flush=True,
                        )
                    else:
                        print(
                            f"Ch0 {db[0]:5.1f}dB [{_meter(float(db[0]))}] pk={peak[0]:.3f} | "
                            f"pkt={rx.stats.packets_received} lost={rx.stats.packets_lost} ({loss_pct:.2f}%)",
                            flush=True,
                        )
    except KeyboardInterrupt:
        print("\nStopped.")
    except OSError as exc:
        print(f"Socket error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
