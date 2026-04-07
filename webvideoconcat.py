import os
import uuid
import time
import shutil
import threading
import subprocess
import json
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, request, jsonify, send_file
from werkzeug.utils import secure_filename

app = Flask(__name__)

BASE_DIR = "/tmp/video_jobs"
MAX_WORKERS = 3
CLEANUP_AFTER_SECONDS = 600
MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024  # 2GB

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_SIZE

os.makedirs(BASE_DIR, exist_ok=True)

JOBS = {}

def get_video_duration(path):
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path
        ], stdout=subprocess.PIPE, text=True)

        return float(result.stdout.strip())
    except:
        return None


def get_media_info(path):
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error",
            "-print_format", "json",
            "-show_streams",
            path
        ], stdout=subprocess.PIPE, text=True)

        data = json.loads(result.stdout)

        video = next(s for s in data["streams"] if s["codec_type"] == "video")
        audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)

        return {
            "v_codec": video.get("codec_name"),
            "width": video.get("width"),
            "height": video.get("height"),
            "pix_fmt": video.get("pix_fmt"),
            "fps": video.get("r_frame_rate"),
            "time_base": video.get("time_base"),

            "a_codec": audio.get("codec_name") if audio else None,
            "sample_rate": audio.get("sample_rate") if audio else None,
            "channels": audio.get("channels") if audio else None,
        }

    except Exception as e:
        print(f"Error occurred while fetching media info for {path}: {e}")
        return None


def can_stream_copy(paths):
    infos = [get_media_info(p) for p in paths]
    if any(i is None for i in infos):
        return False
    first = infos[0]
    return all(i == first for i in infos)

def run_ffmpeg_with_progress(cmd, duration, file_state):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1
    )

    for line in proc.stdout:
        line = line.strip()

        if line.startswith("out_time_ms=") and duration:
            val = line.split("=")[1]

            if val == "N/A":
                continue

            try:
                out_time = int(val) / 1_000_000
                progress = int((out_time / duration) * 100)
                file_state["progress"] = max(0, min(progress, 100))
            except:
                pass

    proc.wait()
    file_state["progress"] = 100
    file_state["done"] = True
    file_state["status"] = "done"

def normalize_files(job, file_paths, workdir):
    results = []

    def process(i, input_path):
        file_state = job["files"][i]
        file_state["status"] = "normalizing"

        output_path = os.path.join(workdir, f"{i:04d}.mp4")
        duration = get_video_duration(input_path)

        cmd = [
            "ffmpeg", "-y",
            "-i", input_path,
            "-vf",
            "scale=1920:1080:force_original_aspect_ratio=decrease,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
            "format=yuv420p,fps=30000/1001",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            "-movflags", "+faststart",
            "-progress", "pipe:1",
            "-nostats",
            output_path
        ]

        run_ffmpeg_with_progress(cmd, duration, file_state)

        return output_path

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        results = list(ex.map(lambda x: process(*x), enumerate(file_paths)))

    return results

def run_job(job_id):
    job = JOBS[job_id]
    workdir = job["dir"]
    file_paths = job["file_paths"]

     # Check if we can just stream copy without normalization
    try:
        if can_stream_copy(file_paths):
            for f in job["files"]:
                f["progress"] = 100
                f["done"] = True
                f["status"] = "skipped"

            normalized = file_paths
            job["overall_progress"] = 100

        else:
            normalized = normalize_files(job, file_paths, workdir)

        # concat
        concat_list = os.path.join(workdir, "concat.txt")
        with open(concat_list, "w") as f:
            for p in normalized:
                f.write(f"file '{p}'\n")

        output = os.path.join(workdir, "output.mp4")

        subprocess.run([
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_list,
            "-c", "copy",
            output
        ])

        job["output"] = output
        job["done"] = True
        job["finished_at"] = time.time()

    except Exception as e:
        job["error"] = str(e)
        job["done"] = True


def update_overall(job):
    while not job["done"]:
        total = len(job["files"])
        job["overall_progress"] = sum(f["progress"] for f in job["files"]) // max(total,1)
        time.sleep(0.5)


#def update_overall_progress(job):
#    while not job["done"]:
#        total = len(job["files"])
#        if total == 0:
#            job["overall_progress"] = 0
#        else:
#            job["overall_progress"] = sum(f["progress"] for f in job["files"]) // total
#        time.sleep(0.5)

def cleanup_loop():
    while True:
        now = time.time()
        for jid in list(JOBS.keys()):
            j = JOBS[jid]
            if j.get("done") and now - j.get("finished_at",0) > CLEANUP_AFTER_SECONDS:
                shutil.rmtree(j["dir"], ignore_errors=True)
                del JOBS[jid]
        time.sleep(60)

threading.Thread(target=cleanup_loop, daemon=True).start()

# ---- ROUTES ----

@app.route("/")
def index():
    return """
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {
  font-family: system-ui, Arial;
  background: #0f172a;
  color: #e2e8f0;
  padding: 20px;
}

h2, h3 {
  margin-bottom: 10px;
}

#drop {
  border: 2px dashed #334155;
  border-radius: 12px;
  padding: 30px;
  text-align: center;
  margin-bottom: 20px;
  background: #020617;
  transition: 0.2s;
}

#drop.dragover {
  border-color: #38bdf8;
  background: #020617;
}

button {
  background: #38bdf8;
  border: none;
  padding: 10px 16px;
  border-radius: 8px;
  cursor: pointer;
  color: black;
  font-weight: bold;
}

button:hover {
  background: #0ea5e9;
}

.file-item {
  background: #020617;
  padding: 10px;
  border-radius: 8px;
  margin-bottom: 8px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  cursor: grab;
}

.file-name {
  flex: 1;
}

.meta {
  color: #94a3b8;
  font-size: 12px;
}

.progress-bar {
  width: 100%;
  background: #1e293b;
  border-radius: 8px;
  overflow: hidden;
  margin-top: 5px;
}

.progress-inner {
  background: #22c55e;
  height: 20px;
  text-align: center;
  font-size: 12px;
}

.remove-btn {
  margin-left: 10px;
  background: #ef4444;
  color: white;
  border-radius: 6px;
  padding: 4px 8px;
  cursor: pointer;
}

.remove-btn:hover {
  background: #dc2626;
}

.summary {
  margin-bottom: 10px;
  color: #94a3b8;
}
</style>
</head>
<body>

<h2>Video Joiner</h2>

<div id="drop">Drop videos here (you can drop multiple times)</div>

<h3>Files to Join (drag to reorder):</h3>
<div class="summary" id="summary"></div>
<div id="selected">(none)<br /><br /></div>

<button id="btn" onclick="upload()">Upload & Process</button>
<span id="status"></span>

<h3 id="overall"></h3>
<div id="files"></div>

<script>
let files = [];
let dragIndex = null;

const drop = document.getElementById("drop");

drop.ondragover = e => {
  e.preventDefault();
  drop.classList.add("dragover");
};

drop.ondragleave = () => {
  drop.classList.remove("dragover");
};

drop.ondrop = e => {
  e.preventDefault();
  drop.classList.remove("dragover");
  files = files.concat([...e.dataTransfer.files]);
  renderSelected();
};

// ---- FORMAT SIZE ----
function formatSize(bytes) {
  const sizes = ["B","KB","MB","GB"];
  let i = 0;
  while (bytes >= 1024 && i < sizes.length-1) {
    bytes /= 1024;
    i++;
  }
  return bytes.toFixed(1) + " " + sizes[i];
}

// ---- RENDER SELECTED ----
function renderSelected() {
  const container = document.getElementById("selected");
  const summary = document.getElementById("summary");

  container.innerHTML = "";

  let totalSize = files.reduce((a,f) => a + f.size, 0);
  summary.innerText = files.length + " files • " + formatSize(totalSize);

  files.forEach((f, i) => {
    const div = document.createElement("div");
    div.className = "file-item";
    div.draggable = true;

    div.ondragstart = () => dragIndex = i;
    div.ondragover = e => e.preventDefault();
    div.ondrop = () => {
      const temp = files[dragIndex];
      files[dragIndex] = files[i];
      files[i] = temp;
      renderSelected();
    };

    div.innerHTML = `
      <div class="file-name">
        ${f.name}
        <div class="meta">${formatSize(f.size)}</div>
      </div>
      <button class="remove-btn" onclick="removeFile(${i})">✕</button>
    `;

    container.appendChild(div);
  });
}

function removeFile(i) {
  files.splice(i, 1);
  renderSelected();
}

function upload(){
  if(files.length===0){alert("No files");return;}

  const btn = document.getElementById("btn");
  const status = document.getElementById("status");

  btn.disabled = true;
  btn.innerText = " Uploading...";

  const form = new FormData();
  files.forEach(f=>form.append("videos",f));

  fetch("/upload",{method:"POST",body:form})
    .then(r=>r.json())
    .then(d=>{
      btn.innerText = " Normalizing...";
      track(d.job_id);
    });
}

function track(id){
  const int = setInterval(()=>{
    fetch("/progress/"+id)
      .then(r=>r.json())
      .then(d=>{

        document.getElementById("overall").innerText =
          "Overall: "+d.overall_progress+"%";

        const container = document.getElementById("files");
        container.innerHTML = "";

        let html="";
        d.files.forEach(f=>{
          const div = document.createElement("div");
          let label = f.status==="skipped"
            ? " (Normalization skipped)"
            : "";

          div.innerHTML = `
            <div>${f.name}</div>
            <div class="progress-bar">
              <div class="progress-inner" style="width:${f.progress}%">
                ${f.progress}%
              </div>
            </div>
          `;

          container.appendChild(div);
        });

        if(d.done){
          clearInterval(int);
          btn.innerText = " Joining...";

          if(d.error){
            alert("Error: "+d.error);
          } else {
            window.location="/download/"+id;
            btn.innerText = " Done!";
            btn.disabled = false;
          }
        }
      });
  },500);
}
</script>

</body>
</html>
"""


@app.route("/upload", methods=["POST"])
def upload():
    uploaded = request.files.getlist("videos")

    job_id = str(uuid.uuid4())
    workdir = os.path.join(BASE_DIR, job_id)
    os.makedirs(workdir)

    paths = []
    files_meta = []

    for f in uploaded:
        name = secure_filename(f.filename)
        path = os.path.join(workdir, name)
        f.save(path)

        paths.append(path)
        files_meta.append({"name": name, "progress": 0, "done": False, "status": "queued"})

    JOBS[job_id] = {
        "files": files_meta,
        "file_paths": paths,
        "overall_progress": 0,
        "done": False,
        "dir": workdir
    }

    job = JOBS[job_id]

    threading.Thread(target=update_overall, args=(job,), daemon=True).start()
    threading.Thread(target=run_job, args=(job_id,), daemon=True).start()

    return jsonify({"job_id": job_id})


@app.route("/progress/<job_id>")
def progress(job_id):
    return jsonify(JOBS.get(job_id, {}))


@app.route("/download/<job_id>")
def download(job_id):
    job = JOBS.get(job_id)
    if not job or not job.get("done"):
        return "Not ready", 404
    return send_file(job["output"], as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)