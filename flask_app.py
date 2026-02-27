import base64
import os
import time
import requests
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from moviepy import AudioFileClip, VideoClip, ImageClip
from gtts import gTTS
from dotenv import load_dotenv

try:
    import easyocr
except Exception:
    easyocr = None

try:
    import cv2
except Exception:
    cv2 = None

from tts_backend import synthesize
from youtube_uploader import upload_video
from drive_uploader import upload_to_drive
from tiktok_uploader import upload_video_to_tiktok

app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app)
load_dotenv(override=True)

ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
DEFAULT_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "nPczCjzI2devNBz1zQrb")

YOUTUBE_UPLOAD_ENABLED = os.getenv("YOUTUBE_UPLOAD_ENABLED", "false").strip().lower() == "true"
DRIVE_UPLOAD_ENABLED = os.getenv("DRIVE_UPLOAD_ENABLED", "false").strip().lower() == "true"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_ENABLED = os.getenv("TELEGRAM_ENABLED", "true").strip().lower() == "true"

EASYOCR_READER = None


def generate_elevenlabs_audio(text, output_path, voice_id=DEFAULT_VOICE_ID):
    if not ELEVENLABS_API_KEY:
        return False, 'missing_api_key'

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": ELEVENLABS_API_KEY,
    }
    payload = {
        "text": text,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=90)
    except Exception as e:
        return False, f'request_error:{e}'

    if r.status_code == 200:
        with open(output_path, "wb") as f:
            f.write(r.content)
        return True, 'ok'

    detail = (r.text or '').strip().replace('\n', ' ')
    detail = detail[:220]
    return False, f'http_{r.status_code}:{detail}'


def generate_openai_audio(text, output_path):
    if not OPENAI_API_KEY:
        return False, 'missing_api_key'

    url = "https://api.openai.com/v1/audio/speech"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": "tts-1-hd", "input": text, "voice": "onyx"}

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=90)
    except Exception as e:
        return False, f'request_error:{e}'

    if r.status_code == 200:
        with open(output_path, "wb") as f:
            f.write(r.content)
        return True, 'ok'

    detail = (r.text or '').strip().replace('\n', ' ')
    detail = detail[:220]
    return False, f'http_{r.status_code}:{detail}'


def decode_intro_image(intro_image_data: str, timestamp: int):
    if not intro_image_data:
        return None
    try:
        encoded = intro_image_data.split(",", 1)[1] if "," in intro_image_data else intro_image_data
        image_bytes = base64.b64decode(encoded)
        out_path = os.path.join(app.static_folder, f"intro_{timestamp}.png")
        with open(out_path, "wb") as f:
            f.write(image_bytes)
        return out_path
    except Exception:
        return None


def extract_ocr_text_from_image_easyocr(intro_image_data: str) -> str:
    if not intro_image_data or easyocr is None or cv2 is None:
        return ""

    global EASYOCR_READER
    try:
        if EASYOCR_READER is None:
            EASYOCR_READER = easyocr.Reader(['en'], gpu=False)

        encoded = intro_image_data.split(",", 1)[1] if "," in intro_image_data else intro_image_data
        image_bytes = base64.b64decode(encoded)
        np_bytes = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(np_bytes, cv2.IMREAD_COLOR)
        if img is None:
            return ""

        results = EASYOCR_READER.readtext(img, detail=1, paragraph=True)
        text_parts = [r[1].strip() for r in results if len(r) > 1 and str(r[1]).strip()]
        return "\n".join(text_parts).strip()
    except Exception:
        return ""


def choose_font_size_from_word_count(raw_text: str) -> int:
    # Force very small text size regardless of script length.
    return 6


def make_text_frame(t, total_duration, raw_text, size, font):
    img = Image.new("RGB", size, color=(20, 20, 20))
    draw = ImageDraw.Draw(img)
    words = (raw_text or "").split()
    if not words:
        return np.array(img)

    progress = min(1.0, max(0.0, t / total_duration if total_duration else 0))
    word_index = int(progress * len(words))

    margin = max(12, int(size[0] * 0.04))
    max_width = size[0] - (margin * 2)

    # Robust line-height from actual glyph box.
    sample_box = draw.textbbox((0, 0), "Ag", font=font)
    glyph_h = max(1, sample_box[3] - sample_box[1])
    line_height = max(8, int(glyph_h * 1.35))

    lines, line_words = [], []
    current = []
    for w in words:
        test = " ".join(current + [w])
        test_box = draw.textbbox((0, 0), test, font=font)
        test_w = test_box[2] - test_box[0]
        if test_w <= max_width or not current:
            current.append(w)
        else:
            lines.append(" ".join(current))
            line_words.append(len(current))
            current = [w]
    if current:
        lines.append(" ".join(current))
        line_words.append(len(current))

    y = margin
    consumed = 0
    max_lines = max(1, int((size[1] - margin * 2) / line_height))

    for i, line in enumerate(lines[:max_lines]):
        count = line_words[i]
        active = consumed <= word_index < consumed + count
        color = (230, 245, 255) if active else (160, 160, 160)

        line_box = draw.textbbox((0, 0), line, font=font)
        line_w = line_box[2] - line_box[0]
        if active:
            draw.rectangle(
                [margin - 3, y - 1, margin + min(line_w, max_width) + 3, y + line_height - 1],
                fill=(45, 65, 95)
            )

        draw.text((margin, y), line, font=font, fill=color)
        y += line_height
        consumed += count

    return np.array(img)


def telegram_ready() -> bool:
    return TELEGRAM_ENABLED and bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


def telegram_send_message(text: str):
    if not telegram_ready():
        return False, 'telegram_not_configured'
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=30)
        return (r.status_code == 200), f"http_{r.status_code}"
    except Exception as e:
        return False, f"request_error:{e}"


def telegram_send_video_file(file_path: str, caption: str = ""):
    if not telegram_ready():
        return False, 'telegram_not_configured'
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    try:
        with open(file_path, 'rb') as f:
            files = {"document": f}
            data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1024]}
            r = requests.post(url, data=data, files=files, timeout=120)
        return (r.status_code == 200), f"http_{r.status_code}"
    except Exception as e:
        return False, f"request_error:{e}"


def auto_title_description_from_ocr(ocr_text: str):
    raw = " ".join((ocr_text or "").split())
    if not raw:
        return "Text to Video", ""

    # Title: first sentence/phrase, cleaned + capped for platform limits.
    first_sentence = raw.split('.', 1)[0].split('!', 1)[0].split('?', 1)[0].strip()
    if not first_sentence:
        first_sentence = raw[:80].strip()
    auto_title = first_sentence[:100].strip() or "Text to Video"

    # Description: short summary-style snippet from OCR text.
    snippet = raw[:900].strip()
    if len(raw) > 900:
        snippet += "..."
    auto_description = f"Auto-generated from OCR scan:\n\n{snippet}"

    return auto_title, auto_description


@app.get('/')
def home():
    return send_from_directory('.', 'index.html')


@app.post('/api/tts')
def api_tts():
    data = request.get_json(silent=True) or {}
    try:
        output_file = synthesize(text=data.get('text', ''), provider=data.get('provider', 'pyttsx3'), voice_id=data.get('voice'))
        return jsonify({'ok': True, 'output_file': output_file, 'url': f"/{output_file}"})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400


@app.post('/api/generate-video')
def api_generate_video():
    data = request.json or {}
    raw_text = (data.get('text') or '')
    ocr_text = (data.get('ocrText') or data.get('ocr_text') or '')
    title_hint = (data.get('youtubeTitle') or data.get('title') or '')
    desc_hint = (data.get('youtubeDescription') or data.get('description') or '')
    intro_image_data = data.get('introImageData')

    extracted_ocr = ''
    ocr_engine = None
    if not raw_text.strip() and not ocr_text.strip() and intro_image_data:
        extracted_ocr = extract_ocr_text_from_image_easyocr(intro_image_data)
        if extracted_ocr.strip():
            ocr_engine = 'easyocr'

    text_source = raw_text.strip() or ocr_text.strip() or extracted_ocr.strip() or title_hint.strip() or desc_hint.strip()
    if not text_source:
        if easyocr is None:
            extra = 'easyocr_not_installed'
        elif cv2 is None:
            extra = 'opencv_not_installed'
        else:
            extra = 'easyocr_returned_empty'
        return jsonify({'error': 'No text or OCR content provided', 'ocrDetail': extra}), 400
    text = text_source[:72000]

    voice_id = data.get('voiceId', DEFAULT_VOICE_ID)

    format_map = {
        'portrait_tiktok': (1080, 1920),
        'landscape_720p': (1920, 1080),
        'square_instagram': (1080, 1080),
    }
    requested = data.get('formats', ['portrait_tiktok'])
    selected = [(f, *format_map[f]) for f in requested if f in format_map] or [('portrait_tiktok', 720, 1280)]

    ts = int(time.time())
    audio_path = f"audio_{ts}.mp3"

    clean = text.replace('\n', ' ')
    provider_used = 'ElevenLabs'
    debug = {'elevenlabs': None, 'openai': None}

    ok, eleven_detail = generate_elevenlabs_audio(clean, audio_path, voice_id)
    debug['elevenlabs'] = eleven_detail

    if not ok:
        provider_used = 'OpenAI'
        ok, openai_detail = generate_openai_audio(clean, audio_path)
        debug['openai'] = openai_detail

    if not ok:
        provider_used = 'gTTS'
        gTTS(text=clean, lang='en').save(audio_path)

    intro_path = decode_intro_image(intro_image_data, ts)

    audio = AudioFileClip(audio_path)
    duration = audio.duration
    font_size = choose_font_size_from_word_count(text)
    try:
        font = ImageFont.truetype('C:/Windows/Fonts/arial.ttf', font_size)
    except Exception:
        try:
            font = ImageFont.truetype('arial.ttf', font_size)
        except Exception:
            font = ImageFont.load_default()

    outputs = []
    for name, w, h in selected:
        filename = f"{name}_{ts}.mp4"
        out = os.path.join(app.static_folder, filename)

        if intro_path:
            src = Image.open(intro_path).convert('RGB')
            src_w, src_h = src.size

            # Scale image to match output width, then pan vertically top->bottom when tall enough.
            scale = w / src_w
            scaled_h = int(src_h * scale)

            if scaled_h > h:
                scaled = src.resize((w, scaled_h), Image.Resampling.LANCZOS)
                full_arr = np.array(scaled)
                max_offset = scaled_h - h

                def make_scroll_frame(t):
                    # Deterministic bottom reach: reserve a short tail and finish early.
                    if duration <= 0:
                        progress = 1.0
                    else:
                        tail_sec = min(0.35, duration * 0.10)
                        effective_duration = max(0.01, duration - tail_sec)
                        progress = t / effective_duration
                        progress = max(0.0, min(1.0, progress))

                    y_off = int(round(progress * max_offset))
                    return full_arr[y_off:y_off + h, 0:w]

                clip = VideoClip(make_scroll_frame, duration=duration).with_audio(audio)
            else:
                fitted = ImageOps.fit(src, (w, h), method=Image.Resampling.LANCZOS)
                intro_fit = os.path.join(app.static_folder, f"intro_{name}_{ts}.png")
                fitted.save(intro_fit)
                clip = ImageClip(intro_fit, duration=duration).with_audio(audio)
        else:
            clip = VideoClip(lambda t: make_text_frame(t, duration, text, (w, h), font), duration=duration).with_audio(audio)

        clip.write_videofile(out, fps=8, codec='libx264', audio_codec='aac', preset='ultrafast', logger=None)
        outputs.append({'type': name, 'url': f'/{filename}', 'filename': filename})

    audio.close()
    if os.path.exists(audio_path):
        os.remove(audio_path)

    telegram_result = {'enabled': telegram_ready(), 'message': None, 'files': []}
    if telegram_ready() and outputs:
        msg_ok, msg_info = telegram_send_message(
            f"✅ Video ready\nProvider: {provider_used}\nFormats: {', '.join([o['type'] for o in outputs])}"
        )
        telegram_result['message'] = {'ok': msg_ok, 'info': msg_info}

        for o in outputs:
            abs_path = os.path.join(app.static_folder, o['filename'])
            ok_file, info_file = telegram_send_video_file(abs_path, caption=f"{o['type']} - {o['filename']}")
            telegram_result['files'].append({'filename': o['filename'], 'ok': ok_file, 'info': info_file})

    return jsonify({'videos': outputs, 'providerUsed': provider_used, 'providerDebug': debug, 'fontSizeUsed': font_size, 'ocrUsed': bool(extracted_ocr.strip()), 'ocrEngine': ocr_engine, 'telegram': telegram_result})


@app.post('/api/upload-video')
def api_upload_video():
    data = request.json or {}
    filename = data.get('filename', '')
    targets = data.get('targets', [])
    ocr_text = (data.get('ocrText') or data.get('ocr_text') or data.get('text') or '').strip()

    provided_title = (data.get('title') or '').strip()
    provided_description = (data.get('description') or '').strip()
    generated_title, generated_description = auto_title_description_from_ocr(ocr_text)

    title = (provided_title or generated_title)[:100].strip() or "Text to Video"
    description = provided_description or generated_description

    if not filename:
        return jsonify({'error': 'No filename provided'}), 400

    file_path = os.path.join(app.static_folder, filename)
    if not os.path.exists(file_path):
        return jsonify({'error': 'Video file not found'}), 404

    results = {}
    if 'drive' in targets and DRIVE_UPLOAD_ENABLED:
        try:
            url, _ = upload_to_drive(file_path=file_path, title=filename, description=description)
            results['driveUrl'] = url
        except Exception as e:
            results['driveError'] = str(e)

    if 'youtube' in targets and YOUTUBE_UPLOAD_ENABLED:
        try:
            url, _ = upload_video(file_path=file_path, title=title, description=description)
            results['youtubeUrl'] = url
        except Exception as e:
            results['youtubeError'] = str(e)

    if 'tiktok' in targets:
        try:
            results['tiktokStatus'] = upload_video_to_tiktok(file_path, title=title, description=description).get('status', 'unknown')
        except Exception as e:
            results['tiktokError'] = str(e)

    return jsonify(results)


@app.get('/outputs/<path:filename>')
def outputs(filename):
    return send_from_directory('outputs', filename)


@app.get('/api/version')
def api_version():
    return jsonify({'version': 'v4-style upgrade', 'name': 'pythonspeechtotextfeb25'})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
