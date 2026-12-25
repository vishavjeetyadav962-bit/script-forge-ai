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
            for chunk in d.iter_content(1 <