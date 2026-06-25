# Video Action Viewer & Telemetry Pipeline

An open-source toolkit and workflow for recording, verifying, and correcting synchronized UI interactions (mouse/keyboard events) alongside video recordings.

This project is built specifically to solve the data collection challenge for **Computer-Use AI** and **Vision-Language Models (VLMs)**. By pairing screen recordings with millimeter-perfect JSONL logs of user actions, researchers can train agentic AI models on how to accurately navigate and operate software.

---

## 🚀 The AI Training Pipeline

To train an AI model to operate a computer, it needs paired datasets: **Vision (What's on the screen)** and **Action (Where to click, what to type)**. This toolkit provides the end-to-end pipeline to capture and verify this data.

### 1. Data Capture (OBS Studio + Python Scripts)
Included in the `obs_scripts/` directory are Python scripts designed to hook into [OBS Studio](https://obsproject.com/).
* **How it works:** When you start recording a video in OBS, the `keylogging_trigger.py` script automatically launches the background `keylogging.py` listener.
* **The Output:** It generates a high-quality `.mp4` (or `.mkv`) video file and a perfectly matched `.jsonl` (JSON Lines) file containing every mouse move, scroll, click, and keystroke with monotonic timestamps.

### 2. Verification & Correction (Video Action Viewer)
Because different monitors use different display scaling (like 125% or 150% in Windows) or capture coordinates differently, the raw JSONL coordinates sometimes drift from the actual video pixels.

* **How it works:** Open the **Video Action Viewer** (`index.html`) in any modern web browser.
* **Drop Files:** Drag and drop your `.mp4` video and `.jsonl` file directly into the browser.
* **Diagnose:** Play the video. You will see a live crosshair and click-visualizations drawn over the video.
* **Fix & Sync:** Use the "Scale Factor" and "Sync offset" inputs to perfectly align the crosshair with the real mouse cursor in the video. The viewer bounds the points into the correct coordinate space automatically.
* **Export:** Click `Download Fixed JSONL` to export a clean, perfectly aligned action log ready for machine learning.

### 3. Model Training
The resulting paired data (`.mp4` + `_fixed.jsonl`) provides ground-truth telemetry. You can extract video frames and match them to the next action taken by the user. This data format is ideal for fine-tuning models to predict `(X, Y)` coordinates and keypresses based on screen states.

---

## 🛠️ Usage Instructions

### Using the Viewer (No Installation Required)
The viewer is a standalone, zero-dependency HTML file. 
👉 **[Open Video Action Viewer Online](https://vkrmbundela.github.io/video-action-viewer)**

Alternatively, clone this repository and open `index.html` in your browser.

### Setting up the OBS Scripts
1. Ensure Python 3 is installed and accessible in your system path.
2. Install the required pynput library: `pip install pynput`
3. In OBS Studio, go to **Tools -> Scripts**.
4. Add the `keylogging_trigger.py` script.
5. *(Optional)* If you experience path issues, run `patch_trigger.py` to hardcode your local python executable paths.

---

## 📜 License
This project is open-source and free to use for both personal and commercial AI research.
