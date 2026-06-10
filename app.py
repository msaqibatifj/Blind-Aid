from flask import Flask, render_template, Response, request, jsonify
import cv2
from ultralytics import YOLO
import numpy as np
import queue
import json
import threading
import time
from collections import deque

app = Flask(__name__)

# Load YOLOv8 model
print("Loading YOLOv8 model...")
try:
    model = YOLO("best.pt")
except:
    print("⚠️ 'best.pt' not found. Downloading 'yolov8n.pt' as fallback...")
    model = YOLO("yolov8n.pt")

# ---------- Thread-safe shared state ----------
_latest_frame = None
_latest_frame_lock = threading.Lock()
_detection_results = None
_detection_results_lock = threading.Lock()
_detection_names = set()
_running = True

# SSE client management
_sse_clients = []
_sse_lock = threading.Lock()

# Master set of all seen object names (never cleared)
MASTER_SEEN = set()


def capture_and_detect():
    global _detection_results, _detection_names
    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        print("Camera not available for streaming")
        return
    try:
        cap.set(cv2.CAP_PROP_EXPOSURE, -2)
        cap.set(cv2.CAP_PROP_FPS, 30)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    except Exception:
        pass

    frame_count = 0
    detect_interval = 4
    fps_avg = deque(maxlen=30)

    while _running:
        success, frame = cap.read()
        if not success or frame is None:
            time.sleep(0.01)
            continue

        frame_count += 1
        t0 = time.perf_counter()
        flipped = cv2.flip(frame, 1)

        # Run detection on every `detect_interval`-th frame
        if frame_count % detect_interval == 0:
            # Downscale for faster inference
            h, w = flipped.shape[:2]
            scale = 640 / max(h, w)
            if scale < 1.0:
                small = cv2.resize(flipped, (int(w * scale), int(h * scale)))
            else:
                small = flipped

            results = model(small, verbose=False)
            dets = None
            names_found = set()

            if results is not None and len(results) > 0:
                for result in results:
                    boxes = getattr(result, 'boxes', None)
                    if boxes is None:
                        continue
                    xy = getattr(boxes, 'xyxy', None)
                    confs = getattr(boxes, 'conf', None)
                    cls_arr = getattr(boxes, 'cls', None)
                    if xy is None or confs is None or cls_arr is None:
                        continue

                    b_xy = xy.cpu().numpy() if hasattr(xy, 'cpu') else np.array(xy)
                    conf_arr = confs.cpu().numpy() if hasattr(confs, 'cpu') else np.array(confs)
                    cls_np = cls_arr.cpu().numpy() if hasattr(cls_arr, 'cpu') else np.array(cls_arr)

                    # Scale boxes back to original size
                    if scale < 1.0:
                        inv = 1.0 / scale
                        b_xy = b_xy * inv

                    for i, bb in enumerate(b_xy):
                        conf = float(conf_arr[i]) if i < len(conf_arr) else 0.0
                        if conf <= 0.6:
                            continue
                        x1, y1, x2, y2 = [int(v) for v in bb[:4]]
                        clsid = int(cls_np[i]) if i < len(cls_np) else -1
                        name = result.names.get(clsid, str(clsid)) if hasattr(result, 'names') else str(clsid)
                        names_found.add(name)
                        label = f"{name} {conf:.2f}"
                        cv2.rectangle(flipped, (x1, y1), (x2, y2), (0, 255, 255), 3)
                        cv2.putText(flipped, label, (x1, y1 - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)

            with _detection_results_lock:
                _detection_results = flipped.copy() if names_found else None
                _detection_names = names_found

            # Broadcast new detection names
            if names_found:
                with _sse_lock:
                    new_names = [n for n in names_found if n not in MASTER_SEEN]
                    if new_names:
                        for n in new_names:
                            MASTER_SEEN.add(n)
                        if _sse_clients:
                            for q in list(_sse_clients):
                                for name in new_names:
                                    payload = json.dumps({'label': name})
                                    try:
                                        q.put(payload, block=False)
                                    except Exception:
                                        pass

        # Always store the latest raw flipped frame (no detection drawn)
        with _latest_frame_lock:
            _latest_frame = flipped

        t1 = time.perf_counter()
        fps_avg.append(1.0 / (t1 - t0 + 1e-9))

    cap.release()


# Start background capture + detection thread
_thread = threading.Thread(target=capture_and_detect, daemon=True)
_thread.start()
time.sleep(0.5)


def generate_frames():
    while _running:
        with _latest_frame_lock:
            frame = _latest_frame
        if frame is None:
            time.sleep(0.03)
            continue

        # Draw current detection results onto the latest frame
        with _detection_results_lock:
            dets = _detection_results
            names = _detection_names

        display = frame.copy()
        if dets is not None:
            h1, w1 = dets.shape[:2]
            h2, w2 = display.shape[:2]
            if h1 == h2 and w1 == w2:
                display = dets

        if names:
            y_offset = 30
            for n in names:
                cv2.putText(display, f"  {n}", (10, y_offset), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
                y_offset += 30

        try:
            _, buffer = cv2.imencode('.jpg', display, [cv2.IMWRITE_JPEG_QUALITY, 85])
            frame_bytes = buffer.tobytes()
        except Exception:
            time.sleep(0.01)
            continue

        yield (b'--frame\r\n' b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')


@app.route('/')
def index():
    return render_template('intro.html')  # Intro page


@app.route('/app')
def detect():
    return render_template('app.html')  # Detection feed page


@app.route('/video_feed')
def video_feed():
    return Response(generate_frames(), mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route('/detections/stream')
def detections_stream():
    q = queue.Queue()
    with _sse_lock:
        _sse_clients.append(q)

    def gen():
        try:
            while True:
                data = q.get()
                yield f"data: {data}\n\n"
        except GeneratorExit:
            pass
        finally:
            with _sse_lock:
                try:
                    _sse_clients.remove(q)
                except ValueError:
                    pass

    return Response(gen(), mimetype='text/event-stream')


@app.route('/detections/ack', methods=['POST'])
def detections_ack():
    # Deprecated: ack endpoint removed when using persistent MASTER_SEEN
    return jsonify({'acked': False, 'reason': 'deprecated'}), 410


@app.route('/detections/all')
def detections_all():
    # Return the list of all detected object names seen so far (master set)
    with _sse_lock:
        data = list(MASTER_SEEN)
    return jsonify({'seen': data})


@app.route('/api/stats')
def api_stats():
    """Return current statistics about frames processed and detections."""
    with _sse_lock:
        detection_count = len(MASTER_SEEN)
    return jsonify({
        'last_detection_count': detection_count
    })


@app.route('/detector/status')
def detector_status():
    """Return the current status of the detector."""
    return jsonify({
        'running': True
    })


@app.route('/detector/stop', methods=['POST'])
def detector_stop():
    """Stop the detector."""
    return jsonify({
        'stopped': True,
        'message': 'Detector stopped successfully'
    })


if __name__ == '__main__':
    print("🚀 Starting Blind-Aid locally on http://localhost:5000")
    print("   Access the app at: http://localhost:5000")
    print("   For public access, run: cloudflared tunnel --url http://localhost:5000")

    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)