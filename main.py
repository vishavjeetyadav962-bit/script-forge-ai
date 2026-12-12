import asyncio, json, os, random, re, shutil, subprocess, tempfile, textwrap, threading, uuid

import edge_tts
import imageio_ffmpeg
import requests
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

app = FastAPI()
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
OUT = os.path.join(tempfile.gettempdir(), "videos")
os.makedirs(OUT, exist_ok=True)
MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
JOBS = {}
LOCK = threading.Lock()  # one render at a time, saves memory


class Req(BaseModel):
    niche: str = "Gym Motivation"
    topic: str
    voice: str = "en-US-ChristopherNeural"


def run(*args):
    p = subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError("FFmpeg: " + p.stderr[-400:])


def duration(path):
    err = subprocess.run([FFMPEG, "-i", path], capture_output=True, text=True).stderr
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def write_script(req):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    prompt = f"""Write an original 20-30 second vertical video script.
Channel: {req.niche}. Topic: {req.topic}.
Give one practical, specific insight, not generic quotes. No made-up facts.
Return JSON: {{"title": str, "caption": str (with 5 hashtags),
"scenes": [{{"line": str (max 14 words, spoken, no emojis),
"search": str (2-3 words for stock video search)}}]}}
Use 6 scenes. The first line is a strong hook."""
    error = None
    for model in MODELS:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"))
            return json.loads(r.text)
        except Exception as e:
            error = e
    raise RuntimeError(f"Gemini: {error}")


def fetch_clip(query, path, used):
    for q in (query, "gym workout"):
        r = requests.get("https://pixabay.com/api/videos/",
                         params={"key": os.environ["PIXABAY_API_KEY"], "q": q[:100],
                                 "per_page": 20, "safesearch": "true"}, timeout=20)
        if not r.ok:  # do not put the URL (it holds the key) in the error
            raise RuntimeError(f"Pixabay error {r.status_code}: check PIXABAY_API_KEY")
        videos = [v for v in r.json().get("hits", []) if v["id"] not in used]
        if videos:
            break
    else:
        raise RuntimeError("No Pixabay video found")
    video = random.choice(videos)
    used.add(video["id"])
    sizes = video["videos"]
    best = next(sizes[k] for k in ("medium", "small", "tiny") if sizes.get(k, {}).get("url"))
    with requests.get(best["url"], stream=True, timeout=60) as d:
        if not d.ok:
            raise RuntimeError(f"Video download failed: {d.status_code}")
        with open(path, "wb") as out:
            for chunk in d.iter_content(1 << 20):
                out.write(chunk)


def caption_png(text, path):
    img = Image.new("RGBA", (720, 1280), (0, 0, 0, 0))
    ImageDraw.Draw(img).multiline_text(
        (360, 800), textwrap.fill(text.upper(), 20), font=ImageFont.load_default(size=52),
        fill="white", stroke_width=5, stroke_fill="black", anchor="mm", align="center")
    img.save(path)


def make_video(job_id, req):
    work = tempfile.mkdtemp()
    job = JOBS[job_id]
    try:
        with LOCK:
            job["status"] = "Writing script..."
            data = write_script(req)
            scenes, parts, used = data["scenes"], [], set()
            for i, s in enumerate(scenes):
                job["status"] = f"Making scene {i + 1}/{len(scenes)}..."
                voice, clip, png, part = (os.path.join(work, f"{i}{x}")
                                          for x in (".mp3", "_in.mp4", ".png", ".mp4"))
                asyncio.run(edge_tts.Communicate(s["line"], req.voice, rate="+5%").save(voice))
                fetch_clip(s["search"], clip, used)
                caption_png(s["line"], png)
                run("-stream_loop", "-1", "-i", clip, "-i", voice, "-i", png,
                    "-filter_complex",
                    "[0:v]scale=720:1280:force_original_aspect_ratio=increase,"
                    "crop=720:1280,fps=30,setsar=1[bg];[bg][2:v]overlay,format=yuv420p[v]",
                    "-map", "[v]", "-map", "1:a", "-af", "apad", "-t", str(duration(voice)),
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", part)
                os.remove(clip)
                parts.append(part)

            job["status"] = "Joining..."
            listing = os.path.join(work, "list.txt")
            with open(listing, "w") as f:
                f.writelines(f"file '{p}'\n" for p in parts)
            joined = os.path.join(work, "joined.mp4")
            run("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", joined)

            final = os.path.join(OUT, f"{job_id}.mp4")
            if os.path.exists("music.mp3"):  # optional royalty-free music
                run("-i", joined, "-stream_loop", "-1", "-i", "music.mp3", "-filter_complex",
                    "[1:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", final)
            else:
                shutil.move(joined, final)
            job.update(status="done", url=f"/video/{job_id}",
                       text=f"{data['title']}\n\n{data['caption']}")
    except Exception as e:
        print("ERROR:", repr(e))
        job.update(status="error", text=str(e))
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post("/api/generate")
def generate(req: Req, tasks: BackgroundTasks):
    missing = [k for k in ("GEMINI_API_KEY", "PIXABAY_API_KEY") if not os.environ.get(k)]
    if missing:
        raise HTTPException(500, f"Missing in Render Environment: {', '.join(missing)}")
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {"status": "Waiting..."}
    tasks.add_task(make_video, job_id, req)
    return {"id": job_id}


@app.get("/api/status/{job_id}")
def status(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(404, "Job lost (server restarted). Try again.")
    return JOBS[job_id]


@app.get("/video/{job_id}")
def video(job_id: str):
    path = os.path.join(OUT, f"{job_id}.mp4")
    if job_id not in JOBS or not os.path.exists(path):
        raise HTTPException(404, "Video not found")
    return FileResponse(path, media_type="video/mp4", filename=f"{job_id}.mp4")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home():
    return """<!DOCTYPE html><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ScriptForge AI</title>
<style>body{font-family:sans-serif;background:#0d1117;color:#e6edf3;max-width:500px;margin:auto;padding:16px}
input,select,button,video{width:100%;box-sizing:border-box;padding:12px;margin-top:10px;border-radius:8px;font-size:16px}
button{background:#00e676;border:0;font-weight:bold}a{color:#58a6ff}pre{white-space:pre-wrap}</style>
<h2>ScriptForge AI</h2>
<select id="niche"><option>Gym Motivation</option><option>Amazing Facts</option></select>
<input id="topic" placeholder="Topic: why beginners quit the gym">
<select id="voice"><option value="en-US-ChristopherNeural">US Male</option>
<option value="en-US-AvaNeural">US Female</option><option value="en-GB-RyanNeural">UK Male</option></select>
<button id="btn" onclick="go()">Make Video</button><pre id="out"></pre><div id="result"></div>
<script>
const $ = id => document.getElementById(id);
async function go(){
  if(!$('topic').value.trim()) return $('out').textContent='Enter a topic';
  $('btn').disabled=true; $('result').innerHTML='';
  try{
    let r=await fetch('/api/generate',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({niche:$('niche').value,topic:$('topic').value,voice:$('voice').value})});
    let d=await r.json(); if(!r.ok) throw d.detail;
    while(true){
      await new Promise(ok=>setTimeout(ok,4000));
      let s=await fetch('/api/status/'+d.id), j=await s.json();
      if(!s.ok) throw j.detail;
      if(j.status==='error') throw j.text;
      $('out').textContent=j.status;
      if(j.status==='done'){
        $('out').textContent=j.text;
        $('result').innerHTML=`<video controls playsinline src="${j.url}"></video><a href="${j.url}" download>Download video</a>`;
        break;
      }
    }
  }catch(e){ $('out').textContent='Error: '+e; }
  $('btn').disabled=false;
}
</script>"""