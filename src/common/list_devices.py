"""列出可用麦克风与摄像头：python -m src.common.list_devices
（list_devices.ps1 调用；需要 Phase 1 依赖 sounddevice/OpenCV 才有精确清单）
"""
from __future__ import annotations


def main() -> None:
    print("—— 麦克风（sounddevice）——")
    try:
        import sounddevice as sd

        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0:
                print(f"  [{i}] {d['name']} ({d['max_input_channels']}ch @ {int(d['default_samplerate'])}Hz)")
    except Exception as e:
        print(f"  不可用（装好 Phase 1 依赖后生效）：{type(e).__name__}")

    print("—— 摄像头（OpenCV 逐个探测 0..5）——")
    try:
        import cv2

        found = False
        for i in range(6):
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            if cap.isOpened():
                ok, frame = cap.read()
                if ok:
                    h, w = frame.shape[:2]
                    print(f"  [{i}] 可用 ({w}x{h})")
                    found = True
            cap.release()
        if not found:
            print("  未探测到可用摄像头")
    except Exception as e:
        print(f"  不可用（装好 Phase 1 依赖后生效）：{type(e).__name__}")


if __name__ == "__main__":
    main()
