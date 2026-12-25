import asyncio, json, os, random, re, shutil, subprocess, tempfile, textwrap, threading, time, uuid, wave
from concurrent.futures import ThreadPoolExecutor

import edge_tts
import imageio_ffmpeg
import requests
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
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
Sound like an intense, emotional gym coach talking to one person: short punchy
sentences, "you", a bold hook, building energy, a strong call to action at the end.
Every search must describe real people training (e.g. "man lifting barbell").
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


def gemini_voice(text, name, path):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    error = None
    for model in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):
        try:
            r = client.models.generate_content(
                model=model, contents=text,
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=name)))))
            audio = r.candidates[0].content.parts[0].inline_data.data
            if audio[:4] == b"RIFF":
                with open(path, "wb") as f:
                    f.write(audio)
            else:  # raw 24 kHz mono PCM
                with wave.open(path, "wb") as f:
                    f.setnchannels(1)
                    f.setsampwidth(2)
                    f.setframerate(24000)
                    f.writeframes(audio)
            return path
        except Exception as e:
            print("TTS ERROR:", model, repr(e))
            error = e
    raise RuntimeError(f"Gemini voice: {error}")


def speak(text, voice_name, path):
    """edge-tts (3 tries), then gTTS as last backup. Both are free."""
    err = None
    for attempt in range(3):
        try:
            asyncio.run(edge_tts.Communicate(text, voice_name, rate="+5%").save(path))
            return
        except Exception as e:
            err = e
            print("EDGE-TTS ERROR:", repr(e)[:200])
            time.sleep(1.5 * (attempt + 1))
    try:
        from gtts import gTTS
        lang = "mr" if voice_name.startswith("mr-") else "hi" if voice_name.startswith("hi-") else "en"
        gTTS(text, lang=lang).save(path)
    except Exception as e2:
        raise RuntimeError(f"Voice failed. edge-tts: {str(err)[:150]} | gTTS: {str(e2)[:150]}")


def fetch_clip(query, path, used):
    for q in (query, "gym workout"):
        r = requests.get("https://pixabay.com/api/videos/",
                         params={"key": os.environ["PIXABAY_API_KEY"], "q": q[:100],
                                 "per_page": 20, "safesearch": "true", "video_type": "film"}, timeout=20)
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
        (360, 800), textwrap.fill(text.upper(), 17), font=ImageFont.load_default(size=62),
        fill="#FFE600", stroke_width=7, stroke_fill="black", anchor="mm", align="center")
    img.save(path)


def make_video(job_id, req, data, work, own, music):
    job = JOBS[job_id]
    note = ""
    try:
        with LOCK:
            scenes, parts, used = data["scenes"], [], set()
            voice_name = req.voice
            if not own and voice_name.startswith("gemini:"):
                job["status"] = "Creating voice..."
                try:
                    own = gemini_voice("\n".join(x["line"] for x in scenes),
                                       voice_name[7:], os.path.join(work, "ai.wav"))
                except Exception as e:
                    voice_name = "en-US-AndrewNeural"
                    note = f"\n\nNote: Gemini voice failed, used backup voice. {str(e)[:200]}"
            if own:
                clean = os.path.join(work, "own.wav")
                run("-i", own, "-vn", "-af", "highpass=f=80,loudnorm=I=-14:TP=-1.5",
                    "-ar", "44100", clean)
                total, start = duration(clean), 0.0
                letters = sum(len(s["line"]) for s in scenes)

            # Download all scene clips in parallel (faster than one by one)
            job["status"] = "Downloading clips..."
            with ThreadPoolExecutor(max_workers=3) as ex:
                list(ex.map(
                    lambda a: fetch_clip(a[1]["search"], os.path.join(work, f"{a[0]}_in.mp4"), used),
                    enumerate(scenes)))

            for i, s in enumerate(scenes):
                job["status"] = f"Making scene {i + 1}/{len(scenes)}..."
                voice, clip, png, part = (os.path.join(work, f"{i}{x}")
                                          for x in (".mp3", "_in.mp4", ".png", ".mp4"))
                if own:
                    voice = os.path.join(work, f"{i}.wav")
                    length = total * len(s["line"]) / letters
                    run("-ss", str(start), "-t", str(length), "-i", clean, voice)
                    start += length
                else:
                    speak(s["line"], voice_name, voice)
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
            if music:
                run("-i", joined, "-stream_loop", "-1", "-i", music, "-filter_complex",
                    "[1:a]volume=0.18[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", final)
            else:
                shutil.move(joined, final)
            job.update(status="done", url=f"/video/{job_id}",
                       text=f"{data['title']}\n\n{data['caption']}{note}")
    except Exception as e:
        print("ERROR:", repr(e))
        job.update(status="error", text=str(e) + note)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_keys():
    missing = [k for k in ("GEMINI_API_KEY", "PIXABAY_API_KEY") if not os.environ.get(k)]
    if missing:
        raise HTTPException(500, f"Missing in Render Environment: {', '.join(missing)}")


@app.post("/api/script")
def script(req: Req):
    check_keys()
    try:
        return write_script(req)
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/render")
def render(tasks: BackgroundTasks, data: str = Form(...), voice: str = Form(...),
           own: UploadFile = File(None), music: UploadFile = File(None)):
    check_keys()
    job_id = uuid.uuid4().hex[:10]
    work = tempfile.mkdtemp()

    def save(upload, name):
        if not upload or not upload.filename:
            return None
        path = os.path.join(work, name)
        with open(path, "wb") as f:
            shutil.copyfileobj(upload.file, f)
        return path

    JOBS[job_id] = {"status": "Waiting..."}
    tasks.add_task(make_video, job_id, Req(topic="-", voice=voice), json.loads(data),
                   work, save(own, "own_in"), save(music, "music_in"))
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
input,select,button,video,textarea{width:100%;box-sizing:border-box;padding:12px;margin-top:10px;border-radius:8px;font-size:16px}
button{background:#00e676;border:0;font-weight:bold}a{color:#58a6ff}pre{white-space:pre-wrap}</style>
<h2>ScriptForge AI</h2>
<select id="niche"><option>Gym Motivation</option><option>Amazing Facts</option></select>
<input id="topic" placeholder="Topic: why beginners quit the gym">
<button id="b1" onclick="draft()">1. Write Script</button>
<p>Edit lines (one line = one scene):</p>
<textarea id="lines" rows="10"></textarea>
<select id="voice"><option value="gemini:Charon">Natural Coach (Gemini)</option>
<option value="gemini:Fenrir">Energetic (Gemini)</option>
<option value="gemini:Orus">Strong (Gemini)</option><option value="en-US-AndrewNeural">US Male (natural)</option>
<option value="en-US-BrianNeural">US Male (casual)</option>
<option value="en-US-ChristopherNeural">US Male (deep)</option>
<option value="en-US-AvaNeural">US Female</option><option value="en-GB-RyanNeural">UK Male</option></select>
<p>My own voice (optional): record the lines, then choose the file</p>
<input type="file" id="own" accept="audio/*">
<p>Music (optional, royalty-free)</p><input type="file" id="music" accept="audio/*">
<button id="btn" onclick="go()">2. Make Video</button><pre id="out"></pre><div id="result"></div>
<script>
const $ = id => document.getElementById(id);
let data;
async function draft(){
  if(!$('topic').value.trim()) return $('out').textContent='Enter a topic';
  $('b1').disabled=true; $('out').textContent='Writing script...';
  try{
    let r=await fetch('/api/script',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({niche:$('niche').value,topic:$('topic').value})});
    let d=await r.json(); if(!r.ok) throw d.detail;
    data=d; $('lines').value=d.scenes.map(s=>s.line).join('\\n'); $('out').textContent='Script ready';
  }catch(e){ $('out').textContent='Error: '+e; }
  $('b1').disabled=false;
}
async function go(){
  let lines=$('lines').value.split('\\n').map(x=>x.trim()).filter(x=>x);
  if(!data||!lines.length) return $('out').textContent='First press Write Script';
  $('btn').disabled=true; $('result').innerHTML='';
  try{
    let f=new FormData();
    f.append('data',JSON.stringify({...data,scenes:lines.map((line,i)=>
      ({line,search:(data.scenes[i]||data.scenes[0]).search}))}));
    f.append('voice',$('voice').value);
    for(const k of ['own','music']) if($(k).files[0]) f.append(k,$(k).files[0]);
    let r=await fetch('/api/render',{method:'POST',body:f});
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