import asyncio, base64, json, os, random, re, shutil, subprocess, tempfile, textwrap, threading, time, uuid, wave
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
    gym = any(w in req.niche.lower() for w in ("gym", "fitness", "workout"))
    tone = ("an intense, emotional gym coach talking to one person" if gym
            else "a friendly, curious storyteller talking to one person")
    look = ('real people training indoors in a gym; every search must include the word "gym" or "workout" '
            '(e.g. "man lifting barbell gym"); never surfing or outdoor sports' if gym
            else "footage that visibly matches the topic: real places, people, nature or objects "
                 "(e.g. \"sunrise over mountains\"); never abstract words")
    prompt = f"""Write an original 20-30 second vertical video script.
Channel: {req.niche}. Topic: {req.topic}.
Give one practical, specific insight, not generic quotes. No made-up facts.
Sound like {tone}: short punchy sentences, "you", a bold hook, building energy,
a strong call to action at the end.
For the stock video search use {look}.
Return JSON: {{"title": str, "caption": str (with 5 hashtags),
"scenes": [{{"line": str (max 10 words, spoken, no emojis),
"search": str (2-3 words for stock video search)}}]}}
Use 7 scenes. The first line is a shocking or curious hook that makes people stop scrolling.
Keep every scene punchy so the viewer never gets bored."""
    error = None
    for model in MODELS:
        try:
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"))
            result = json.loads(r.text)
            result["niche"] = req.niche
            result["fallback"] = "gym workout" if gym else req.topic
            return result
        except Exception as e:
            error = e
    raise RuntimeError(f"Gemini: {error}")


def gemini_voice(text, name, path, style="natural, warm and engaging"):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    error = None
    for model in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):
        try:
            r = client.interactions.create(
                model=model,
                input=[{"type": "user_input", "content": [{
                    "type": "text", "text": text,
                    "annotations": [{"type": "speech_metadata",
                                     "style": style}]}]}],
                response_format={"type": "audio"},
                generation_config={"speech_config": [{"voice": name}]})
            audio = base64.b64decode(r.output_audio.data)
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


def download(url, path):
    with requests.get(url, stream=True, timeout=60) as d:
        if not d.ok:
            raise RuntimeError(f"Video download failed: {d.status_code}")
        with open(path, "wb") as out:
            for chunk in d.iter_content(1 << 20):
                out.write(chunk)


def pexels_clip(q, path, used):
    key = os.environ.get("PEXELS_API_KEY")
    if not key:
        return False
    r = requests.get("https://api.pexels.com/videos/search", headers={"Authorization": key},
                     params={"query": q[:100], "orientation": "portrait", "size": "medium",
                             "per_page": 15}, timeout=20)
    if not r.ok:
        return False
    videos = [v for v in r.json().get("videos", []) if f"px{v['id']}" not in used]
    random.shuffle(videos)
    for v in videos:
        files = [f for f in v.get("video_files", [])
                 if f.get("file_type") == "video/mp4" and f.get("width") and f.get("height")
                 and f["height"] > f["width"]]
        if files:
            best = min(files, key=lambda f: abs(f["width"] - 720))
            used.add(f"px{v['id']}")
            download(best["link"], path)
            return True
    return False


def pixabay_clip(q, path, used):
    key = os.environ.get("PIXABAY_API_KEY")
    if not key:
        return False
    r = requests.get("https://pixabay.com/api/videos/",
                     params={"key": key, "q": q[:100], "per_page": 20,
                             "safesearch": "true", "video_type": "film"}, timeout=20)
    if not r.ok:  # do not put the URL (it holds the key) in the error
        return False
    videos = [v for v in r.json().get("hits", []) if f"pb{v['id']}" not in used]
    words = [w for w in q.lower().split() if len(w) > 2]
    good = [v for v in videos if any(w in v.get("tags", "").lower() for w in words)]
    videos = good or videos
    if not videos:
        return False
    video = random.choice(videos)
    used.add(f"pb{video['id']}")
    sizes = video["videos"]
    best = next(sizes[k] for k in ("small", "medium", "tiny") if sizes.get(k, {}).get("url"))
    download(best["url"], path)
    return True


def fetch_clip(query, path, used, fallback="nature"):
    """Pexels first (vertical HD), then Pixabay. Tries the search, then the fallback."""
    for q in (query, fallback):
        if pexels_clip(q, path, used) or pixabay_clip(q, path, used):
            return
    raise RuntimeError(f"No stock video found for: {query}")


def caption_png(text, path):
    img = Image.new("RGBA", (720, 1280), (0, 0, 0, 0))
    ImageDraw.Draw(img).multiline_text(
        (360, 800), textwrap.fill(text.upper(), 17), font=ImageFont.load_default(size=62),
        fill="#FFE600", stroke_width=7, stroke_fill="black", anchor="mm", align="center")
    img.save(path)


def make_video(job_id, req, data, work, own, music, mode="captions"):
    job = JOBS[job_id]
    note = ""
    try:
        with LOCK:
            scenes, parts, used = data["scenes"], [], set()
            voice_name = req.voice
            fallback = data.get("fallback") or "nature"
            niche = (data.get("niche") or "").lower()
            style = ("intense, motivating coach" if any(w in niche for w in ("gym", "fitness", "workout"))
                     else "natural, warm and engaging, like a real person talking")
            if mode == "music" and not music:
                raise RuntimeError("Music only mode needs a music file. Choose a music file first.")
            if mode != "music" and not own and voice_name.startswith("gemini:"):
                job["status"] = "Creating voice..."
                try:
                    own = gemini_voice("\n".join(x["line"] for x in scenes),
                                       voice_name[7:], os.path.join(work, "ai.wav"), style)
                except Exception as e:
                    voice_name = "en-US-AndrewNeural"
                    note = f"\n\nNote: Gemini voice failed, used backup voice. {str(e)[:200]}"
            if own and mode != "music":
                clean = os.path.join(work, "own.wav")
                run("-i", own, "-vn", "-af", "highpass=f=80,loudnorm=I=-14:TP=-1.5",
                    "-ar", "44100", clean)
                total, start = duration(clean), 0.0
                letters = sum(len(s["line"]) for s in scenes)

            # Download all scene clips in parallel (faster than one by one)
            job["status"] = "Downloading clips..."
            with ThreadPoolExecutor(max_workers=3) as ex:
                list(ex.map(
                    lambda a: fetch_clip(a[1]["search"], os.path.join(work, f"{a[0]}_in.mp4"),
                                         used, fallback),
                    enumerate(scenes)))

            for i, s in enumerate(scenes):
                job["status"] = f"Making scene {i + 1}/{len(scenes)}..."
                voice, clip, png, part = (os.path.join(work, f"{i}{x}")
                                          for x in (".mp3", "_in.mp4", ".png", ".mp4"))
                if mode == "music":  # no voice: silent track, music is added at the end
                    voice = os.path.join(work, f"{i}.wav")
                    run("-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "3.5", voice)
                elif own:
                    voice = os.path.join(work, f"{i}.wav")
                    length = total * len(s["line"]) / letters
                    run("-ss", str(start), "-t", str(length), "-i", clean, voice)
                    start += length
                else:
                    speak(s["line"], voice_name, voice)
                inputs = ["-stream_loop", "-1", "-i", clip, "-i", voice]
                fit = ("scale=720:1280:force_original_aspect_ratio=increase,"
                       "crop=720:1280,fps=30,setsar=1")
                if mode == "captions":
                    caption_png(s["line"], png)
                    inputs += ["-i", png]
                    fc = f"[0:v]{fit}[bg];[bg][2:v]overlay,format=yuv420p[v]"
                else:  # no text on the video
                    fc = f"[0:v]{fit},format=yuv420p[v]"
                run(*inputs, "-filter_complex", fc,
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
            run("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy",
                "-movflags", "+faststart", joined)

            final = os.path.join(OUT, f"{job_id}.mp4")
            if music:
                vol = "1.0" if mode == "music" else "0.18"
                run("-i", joined, "-stream_loop", "-1", "-i", music, "-filter_complex",
                    f"[1:a]volume={vol}[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
                    "-movflags", "+faststart", final)
            else:
                shutil.move(joined, final)
            job.update(status="done", url=f"/video/{job_id}",
                       text=f"{data['title']}\n\n{data['caption']}{note}")
    except Exception as e:
        print("ERROR:", repr(e))
        job.update(status="error", text=str(e) + note)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def speech_segments(src, total, gap):
    """Parts of the video that are NOT silence (pauses longer than `gap` seconds are removed)."""
    err = subprocess.run([FFMPEG, "-i", src, "-af", f"silencedetect=noise=-32dB:d={gap}",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", err)]
    segs, pos = [], 0.0
    for i, st in enumerate(starts):
        if st - pos > 0.5:
            segs.append((pos, st))
        pos = ends[i] if i < len(ends) else total
    if total - pos > 0.5:
        segs.append((pos, total))
    pad = 0.08
    return [(max(0.0, a - pad), min(total, b + pad)) for a, b in segs]


def make_edit(job_id, work, src, music, cut, zoom):
    """Auto-edit an uploaded video: cut pauses, vertical 9:16, zoom on every cut, music, loudness."""
    job = JOBS[job_id]
    try:
        with LOCK:
            total = duration(src)
            if total > 180:
                raise RuntimeError("Video is too long. Use a clip up to 3 minutes.")
            probe = subprocess.run([FFMPEG, "-i", src], capture_output=True, text=True).stderr
            has_audio = "Audio:" in probe
            job["status"] = "Finding cuts..."
            gap = 0.3 if cut == "fast" else 0.5
            if has_audio:
                segs = speech_segments(src, total, gap)
                if not segs:
                    segs = [(0.0, total)]
            else:  # no sound: cut every 3 seconds
                segs = [(t, min(total, t + 3.0)) for t in
                        (i * 3.0 for i in range(int(total // 3) + 1)) if total - t > 0.5]
            fit = "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"
            zoomed = "scale=864:1536:force_original_aspect_ratio=increase,crop=720:1280"
            parts = []
            for i, (a, b) in enumerate(segs):
                job["status"] = f"Editing cut {i + 1}/{len(segs)}..."
                part = os.path.join(work, f"e{i}.mp4")
                vf = (zoomed if zoom and i % 2 and len(segs) > 1 else fit) + ",fps=30,setsar=1,format=yuv420p"
                audio = (["-af", "aresample=44100", "-c:a", "aac", "-ar", "44100", "-ac", "2"]
                         if has_audio else ["-an"])
                run("-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", src, "-vf", vf, *audio,
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", part)
                parts.append(part)

            job["status"] = "Joining..."
            listing = os.path.join(work, "elist.txt")
            with open(listing, "w") as f:
                f.writelines(f"file '{p}'\n" for p in parts)
            joined = os.path.join(work, "ejoined.mp4")
            run("-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", joined)

            final = os.path.join(OUT, f"{job_id}.mp4")
            norm = "loudnorm=I=-14:TP=-1.5"
            if has_audio and music:
                run("-i", joined, "-stream_loop", "-1", "-i", music, "-filter_complex",
                    f"[1:a]volume=0.15[m];[0:a][m]amix=inputs=2:duration=first:normalize=0,{norm}[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
                    "-movflags", "+faststart", final)
            elif has_audio:
                run("-i", joined, "-af", norm, "-c:v", "copy", "-c:a", "aac",
                    "-movflags", "+faststart", final)
            elif music:
                run("-i", joined, "-stream_loop", "-1", "-i", music, "-map", "0:v", "-map", "1:a",
                    "-shortest", "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", final)
            else:
                run("-i", joined, "-c", "copy", "-movflags", "+faststart", final)
            job.update(status="done", url=f"/video/{job_id}",
                       text=f"Done: {len(segs)} cuts, {total:.0f}s to {duration(final):.0f}s")
    except Exception as e:
        print("EDIT ERROR:", repr(e))
        job.update(status="error", text=str(e))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_keys():
    missing = [k for k in ("GEMINI_API_KEY",) if not os.environ.get(k)]
    if not (os.environ.get("PEXELS_API_KEY") or os.environ.get("PIXABAY_API_KEY")):
        missing.append("PEXELS_API_KEY or PIXABAY_API_KEY")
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
           own: UploadFile = File(None), music: UploadFile = File(None),
           mode: str = Form("captions")):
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
                   work, save(own, "own_in"), save(music, "music_in"), mode)
    return {"id": job_id}


@app.post("/api/edit")
def edit(tasks: BackgroundTasks, clip: UploadFile = File(...), music: UploadFile = File(None),
         cut: str = Form("normal"), zoom: str = Form("yes")):
    if not clip or not clip.filename:
        raise HTTPException(400, "Choose a video file")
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
    tasks.add_task(make_edit, job_id, work, save(clip, "src_in"), save(music, "music_in"),
                   cut, zoom == "yes")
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
<select id="niche"><option>Gym Motivation</option><option>Amazing Facts</option><option>General (any topic)</option></select>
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
<select id="mode"><option value="captions">Voice + captions</option><option value="voice">Voice only (no text on screen)</option><option value="music">Music only (no voice, no text)</option></select>
<p>My own voice (optional): record the lines, then choose the file</p>
<input type="file" id="own" accept="audio/*">
<p>Music (needed for Music only mode, use royalty-free)</p><input type="file" id="music" accept="audio/*">
<button id="btn" onclick="go()">2. Make Video</button><pre id="out"></pre><div id="result"></div>
<hr>
<h3>Edit my own video</h3>
<p>Pauses are cut, video becomes vertical, zoom changes on every cut. Music above is optional.</p>
<input type="file" id="src" accept="video/*">
<select id="cut"><option value="normal">Cut pauses (normal)</option><option value="fast">Cut pauses (fast, tighter)</option></select>
<select id="zoom"><option value="yes">Zoom on every cut</option><option value="no">No zoom</option></select>
<button id="eb" onclick="edit()">3. Auto-edit my video</button>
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
    f.append('voice',$('voice').value); f.append('mode',$('mode').value);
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
async function edit(){
  if(!$('src').files[0]) return $('out').textContent='Choose a video first';
  $('eb').disabled=true; $('result').innerHTML=''; $('out').textContent='Uploading...';
  try{
    let f=new FormData();
    f.append('clip',$('src').files[0]); f.append('cut',$('cut').value); f.append('zoom',$('zoom').value);
    if($('music').files[0]) f.append('music',$('music').files[0]);
    let r=await fetch('/api/edit',{method:'POST',body:f});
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
        $('out').scrollIntoView();
        break;
      }
    }
  }catch(e){ $('out').textContent='Error: '+e; }
  $('eb').disabled=false;
}
</script>"""