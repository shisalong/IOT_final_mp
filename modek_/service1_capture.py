"""
Service 1 — Guided Capture & Stream (Laptop 1)
Guided calibration flow → live landmark streaming to Service 2.

Usage:
    uv run service1_capture.py --host <Laptop2_IP> --port 8765
"""

import argparse
import asyncio
import json
import logging
import signal
import sys
import threading
import time

import cv2
import mediapipe as mp
import numpy as np
import websockets
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QFont, QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QVBoxLayout,
    QWidget,
)

logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("websockets.client").setLevel(logging.WARNING)
logging.getLogger("websockets.server").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s.%(msecs)03d  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("svc1")

DEFAULT_PORT = 8765

FINGER_TIP_IDS = {"index": 8, "middle": 12, "ring": 16, "pinky": 20}
UNIT_COLORS_BGR = {
    "index": (244, 133, 66),
    "middle": (53, 67, 234),
    "ring_pinky": (0, 167, 255),
}

# ── Capture States ────────────────────────────────────────────────────────────
STATE_READY = "ready"
STATE_CALIB_HOLD = "calib_hold"
STATE_CALIB_FLICK = "calib_flick"
STATE_STREAMING = "streaming"
STATE_CONNECTING = "connecting"
STATE_ERROR = "error"

STATE_LABELS = {
    STATE_READY: ("Waiting for start command from Service 2...", "#f0a500"),
    STATE_CONNECTING: ("Connecting to Laptop 2...", "#aaaaaa"),
    STATE_CALIB_HOLD: ("Hold your hand completely still...", "#66ccff"),
    STATE_CALIB_FLICK: ("Flick your fingers hard & fast!", "#ff6666"),
    STATE_STREAMING: ("Streaming to Laptop 2...", "#66ff99"),
    STATE_ERROR: ("Connection failed. Check IP and retry.", "#ff4444"),
}


# ── Capture + Stream Thread ───────────────────────────────────────────────────
class CaptureThread(QThread):
    """Runs the asyncio event loop in a QThread.

    Manages the full capture lifecycle:
    READY → CONNECTING → CALIB_HOLD → CALIB_FLICK → STREAMING

    Waits for a WebSocket control command "start_capture" from Service 2
    before starting the pipeline. Each phase transition sends a control
    message to Service 2 so it can auto-drive its own calibration without
    manual intervention.
    """

    frame_ready = pyqtSignal(np.ndarray)
    state_changed = pyqtSignal(str)
    countdown_tick = pyqtSignal(int)  # remaining seconds
    error_occurred = pyqtSignal(str)

    def __init__(self, host: str, port: int):
        super().__init__()
        self.host = host
        self.port = port
        self.running = True
        self._state = STATE_READY
        self._start_capture_event = asyncio.Event()
        self._ws = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._mp_hands = mp.solutions.hands
        self.hands = self._mp_hands.Hands(
            static_image_mode=False,
            max_num_hands=1,
            model_complexity=1,
            min_detection_confidence=0.8,
            min_tracking_confidence=0.5,
        )
        self.cap = cv2.VideoCapture(0)

    # ── Public control ────────────────────────────────────────────────────────
    def stop(self):
        self.running = False
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._start_capture_event.set)
        self.wait()

    # ── Main loop ─────────────────────────────────────────────────────────────
    def run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        # The asyncio.Event must be created inside the loop thread.
        self._start_capture_event = asyncio.Event()
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self.cap.release()
            self._loop.close()
            log.info("[SVC1] Event loop closed")

    async def _send_control(self, cmd: str):
        if self._ws:
            try:
                await self._ws.send(json.dumps({"type": "control", "cmd": cmd}))
                log.info("[CTRL] sent: %s", cmd)
            except Exception as e:
                log.warning("[CTRL] failed to send %s: %s", cmd, e)

    async def _handle_control(self, cmd: str):
        """Handle incoming control commands from Service 2."""
        if cmd == "start_capture":
            log.info("[CTRL] Received start_capture — triggering pipeline")
            self._start_capture_event.set()

    async def _main(self):
        """Orchestrate the full capture flow: preview → wait for start → connect → calib → stream.

        Shows the camera preview immediately. Waits for a 'start_capture' control
        command from Service 2 (sent when the Calibrate button is clicked) before
        connecting and running the full calibration pipeline.

        Control messages are sent at each phase boundary so Service 2
        automatically starts/advances its calibration in sync.
        """
        await self._preview_phase()
        if not self.running:
            return
        self._set_state(STATE_CONNECTING)
        try:
            uri = f"ws://{self.host}:{self.port}"
            log.info("Connecting to %s", uri)
            async with websockets.connect(uri, open_timeout=10) as ws:
                self._ws = ws
                log.info("Connected to Service 2")

                # Start receiver task to listen for control messages from Service 2.
                receiver_task = asyncio.create_task(self._receive_loop(ws))

                log.info("[PHASE] calib_hold start")
                await self._send_control("calib_hold")
                await self._countdown_phase(STATE_CALIB_HOLD, 3)
                if not self.running:
                    receiver_task.cancel()
                    return

                log.info("[PHASE] calib_flick start")
                await self._send_control("calib_flick")
                await self._countdown_phase(STATE_CALIB_FLICK, 3)
                if not self.running:
                    receiver_task.cancel()
                    return

                log.info("[PHASE] streaming start")
                await self._send_control("calib_done")
                self._set_state(STATE_STREAMING)
                await self._stream_phase()

                receiver_task.cancel()
                try:
                    await receiver_task
                except asyncio.CancelledError:
                    pass

        except Exception as e:
            log.error("Connection error: %s", e)
            self._set_state(STATE_ERROR)
            self.error_occurred.emit(str(e))

    async def _receive_loop(self, ws):
        """Continuously receive messages from Service 2 and dispatch control commands."""
        try:
            async for message in ws:
                if not self.running:
                    break
                try:
                    data = json.loads(message)
                    if data.get("type") == "control":
                        await self._handle_control(data["cmd"])
                except Exception as e:
                    log.warning("[CTRL] Failed to parse incoming message: %s", e)
        except websockets.ConnectionClosed:
            log.info("[SVC1] Receive loop: connection closed")
        except Exception as e:
            log.warning("[SVC1] Receive loop error: %s", e)

    async def _preview_phase(self):
        """Show live camera feed and wait for 'start_capture' control command from Service 2."""
        self._set_state(STATE_READY)
        # Connect to Service 2 first so we can receive the start_capture command,
        # then proceed. The initial connection happens here so the receiver can
        # listen for the start command before the pipeline begins.
        uri = f"ws://{self.host}:{self.port}"
        log.info("[PREVIEW] Connecting to %s to await start_capture", uri)
        try:
            async with websockets.connect(uri, open_timeout=10) as ws:
                self._ws = ws
                log.info("[PREVIEW] Pre-connected to Service 2 — showing preview")

                receiver_task = asyncio.create_task(self._receive_loop(ws))

                # Show camera preview and wait for start_capture event.
                while self.running and not self._start_capture_event.is_set():
                    frame, _ = self._grab_frame()
                    if frame is not None:
                        self.frame_ready.emit(frame)
                    await asyncio.sleep(1 / 30)

                receiver_task.cancel()
                try:
                    await receiver_task
                except asyncio.CancelledError:
                    pass

                # Keep ws open through _main by NOT exiting the context yet.
                # We return here; _main will open a fresh connection for the pipeline.
                self._ws = None
        except Exception as e:
            log.warning("[PREVIEW] Could not pre-connect (%s) — will retry in pipeline", e)
            # Fallback: still show preview frames without a pre-connection.
            # The pipeline will connect normally and start_capture won't be needed
            # in this fallback (we set the event so the pipeline starts immediately
            # only if we failed to connect — but we wait here for the event anyway
            # via the frame loop so this branch keeps showing frames until stopped).
            while self.running and not self._start_capture_event.is_set():
                frame, _ = self._grab_frame()
                if frame is not None:
                    self.frame_ready.emit(frame)
                await asyncio.sleep(1 / 30)

    async def _countdown_phase(self, state: str, duration: int):
        """Stream landmarks for `duration` seconds while showing a countdown.

        Landmarks are streamed during calibration phases so Service 2 can
        record resting/flick samples in real time as the user performs them.
        """
        self._set_state(state)
        end_t = time.perf_counter() + duration
        while self.running:
            remaining = int(end_t - time.perf_counter())
            if remaining < 0:
                break
            self.countdown_tick.emit(remaining)
            frame, payload = self._grab_frame()
            if frame is not None:
                self.frame_ready.emit(frame)
            if payload and self._ws:
                try:
                    await self._ws.send(json.dumps(payload))
                except (websockets.ConnectionClosed, OSError) as e:
                    log.warning("[CTRL] send failed during %s: %s", state, e)
            await asyncio.sleep(1 / 30)

    async def _stream_phase(self):
        """Continuously stream landmark frames to Service 2 until stopped."""
        log.debug("Streaming landmarks...")
        while self.running:
            frame, payload = self._grab_frame()
            if frame is not None:
                self.frame_ready.emit(frame)
            if payload and self._ws:
                try:
                    await self._ws.send(json.dumps(payload))
                except Exception as e:
                    log.error("Stream send failed: %s", e)
                    self._set_state(STATE_ERROR)
                    break
            await asyncio.sleep(1 / 30)

    # ── Frame grab + landmark extraction ─────────────────────────────────────
    def _grab_frame(self) -> tuple[np.ndarray | None, dict | None]:
        """Capture one frame, extract landmarks, draw overlay.

        Returns (overlay_frame, payload) where payload is None if no hand
        is detected — callers must check before sending over WebSocket.
        """
        ret, frame = self.cap.read()
        if not ret:
            return None, None

        h, w, _ = frame.shape
        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        results = self.hands.process(frame_rgb)
        overlay = frame_rgb.copy()

        landmarks = []
        if results.multi_hand_landmarks:
            ldmk = results.multi_hand_landmarks[0]
            wrist = ldmk.landmark[0]
            wx, wy = wrist.x * w, wrist.y * h

            # Draw wrist
            cv2.circle(overlay, (int(wx), int(wy)), 9, (20, 215, 0), 2)

            for name, tip_id in FINGER_TIP_IDS.items():
                tip = ldmk.landmark[tip_id]
                tx, ty = tip.x * w, tip.y * h
                color = UNIT_COLORS_BGR.get(name, UNIT_COLORS_BGR["ring_pinky"])
                cv2.circle(overlay, (int(tx), int(ty)), 8, color, 2)
                cv2.line(overlay, (int(wx), int(wy)), (int(tx), int(ty)), color, 1)

            # Thumb
            thumb = ldmk.landmark[4]
            cv2.circle(overlay, (int(thumb.x * w), int(thumb.y * h)), 6, (255, 255, 255), -1)

            landmarks = [{"x": lm.x, "y": lm.y, "z": lm.z} for lm in ldmk.landmark]

        # State label overlay
        label, _ = STATE_LABELS.get(self._state, ("", "#ffffff"))
        cv2.putText(
            overlay, label, (10, h - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1
        )

        # Only send a payload when a hand is detected.
        # Service 2 handles empty landmark arrays gracefully but
        # skipping the send reduces unnecessary network traffic.
        payload = (
            {
                "timestamp": time.time(),
                "frame_size": {"w": w, "h": h},
                "landmarks": landmarks,
            }
            if landmarks
            else None
        )

        return overlay, payload

    def _set_state(self, state: str):
        self._state = state
        self.state_changed.emit(state)


# ── Countdown Widget ──────────────────────────────────────────────────────────
class CountdownWidget(QLabel):
    def __init__(self):
        super().__init__("")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(60)
        self.setStyleSheet(
            "font-size: 36px; font-weight: bold; color: #ffffff; background: transparent;"
        )

    def set_count(self, n: int):
        self.setText(str(n) if n > 0 else "")


# ── Main Window ───────────────────────────────────────────────────────────────
class MainWindow(QMainWindow):
    def __init__(self, host: str, port: int):
        super().__init__()
        self.setWindowTitle("Finger Flick — Service 1 (Capture)")
        self.setFixedSize(680, 580)
        self.setStyleSheet("background-color: #1a1a2e;")

        # Video
        self.video_label = QLabel()
        self.video_label.setFixedSize(640, 480)
        self.video_label.setStyleSheet("background-color: #222;")

        # Status
        self.status_label = QLabel("Waiting for start command from Service 2...")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            "color: #f0a500; font-size: 13px; font-weight: bold; padding: 4px;"
        )

        # Countdown
        self.countdown = CountdownWidget()

        left_col = QVBoxLayout()
        left_col.addWidget(self.video_label)
        left_col.addWidget(self.status_label)
        left_col.addWidget(self.countdown)

        root = QHBoxLayout()
        root.addLayout(left_col)

        holder = QWidget()
        holder.setLayout(root)
        self.setCentralWidget(holder)

        self.thread = CaptureThread(host, port)
        self.thread.frame_ready.connect(self._update_frame)
        self.thread.state_changed.connect(self._on_state_change)
        self.thread.countdown_tick.connect(self.countdown.set_count)
        self.thread.error_occurred.connect(self._on_error)
        self.thread.start()

    @pyqtSlot(np.ndarray)
    def _update_frame(self, frame: np.ndarray):
        h, w, ch = frame.shape
        qt_img = QImage(frame.data, w, h, ch * w, QImage.Format.Format_RGB888)
        self.video_label.setPixmap(QPixmap.fromImage(qt_img))

    @pyqtSlot(str)
    def _on_state_change(self, state: str):
        label, color = STATE_LABELS.get(state, ("", "#ffffff"))
        self.status_label.setText(label)
        self.status_label.setStyleSheet(
            f"color: {color}; font-size: 13px; font-weight: bold; padding: 4px;"
        )
        if state != STATE_CALIB_HOLD and state != STATE_CALIB_FLICK:
            self.countdown.set_count(0)

    @pyqtSlot(str)
    def _on_error(self, msg: str):
        self.status_label.setText(f"Error: {msg}")

    def closeEvent(self, event):
        self.thread.stop()
        event.accept()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True, help="IP address of Laptop 2")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    w = MainWindow(args.host, args.port)
    w.show()

    signal.signal(signal.SIGINT, lambda *_: w.close())
    # QTimer forces the Qt event loop to yield to Python every 200ms
    # so SIGINT can be processed. Without this, Qt blocks signal handling.
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(200)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
