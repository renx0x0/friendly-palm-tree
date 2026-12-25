"""Пайплайн: mp3 -> транскрипция -> сцены и промпты (LLM) -> картинки (-> оживление в видео) -> ролик 1920x1080.

Всё промежуточное складывается в jobs/<имя_mp3>/ и при перезапуске переиспользуется,
так что упавшую на середине работу можно просто запустить снова.

Запуск из консоли:  python pipeline.py файл.mp3 [--provider fastgen|nonstop|both] [--mode images|video] [--style cinematic] [--refs]
"""
import concurrent.futures as cf
import functools
import collections
import hashlib
import json
import random
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time

import requests
import endpoints
import netutil

from fastgen_api import BASE_URL, FastGen, app_dir, data_dir, file_to_data_uri
from nonstop_api import NonStop, NonStopError, MODELS as NONSTOP_MODELS
from yougen_api import YouGen, YouGenError, IMAGE_MODELS as YOUGEN_MODELS
from openai_api import OpenAIClient, DEFAULT_CHAT_MODEL as OPENAI_DEFAULT_MODEL
import subtitles as subs
import subs_style
from google_api import GoogleAI, GoogleError
from royaltechno_api import RoyalTechno, RoyalError, IMAGE_MODELS as ROYAL_MODELS
from secretslider_api import SecretSlider, SliderError
from llm_api import AnthropicClient, GeminiClient, AssemblyAI, LLM_SERVICES
from tts_api import make_tts, TTSError
import hashlib
import profiles
import stock
import sfx

# ---------- настройки ----------
# fast-gen: режим "скорость" (Flower) и "качество" (Nano Banana Pro)
IMAGE_CHAINS = {
    "speed": [("flower_image_generate", 3)],
    "quality": [("gemini_nano_banana_2_image_generate", 2), ("nano_banana_2_image_generate", 1), ("nano_banana_pro_image_generate", 1), ("openai_image_generate", 1)],
}
# «качество» = те же модели с портретами героев (Flower референсы не принимает, в «скорости» их нет)
IMAGE_CHAINS_REFS = {
    "speed": [("gemini_nano_banana_2_image_generate", 2), ("nano_banana_2_image_generate", 1)],
    "quality": [("gemini_nano_banana_2_image_generate", 2), ("nano_banana_2_image_generate", 1), ("nano_banana_pro_image_generate", 1), ("openai_image_generate", 1)],
}
FASTGEN_QUALITY = "speed"  # переключается из настроек (общее для всех сервисов)
NONSTOP_CHAINS = {"speed": [("NARWHAL", 2), ("HARBOR_SEAL", 1), ("GEM_PIX_2", 1)], "quality": [("GEM_PIX_2", 2), ("NARWHAL", 1), ("HARBOR_SEAL", 1)]}
YOUGEN_CHAINS = {"speed": [("nano-banana-2", 2), ("nano-banana-2-lite", 1), ("nano-banana-pro", 1)], "quality": [("nano-banana-pro", 2), ("nano-banana-2", 1), ("nano-banana-2-lite", 1)]}
ROYAL_CHAINS = {"speed": [("nano-banana-2", 2), ("nano-banana-pro", 1)], "quality": [("nano-banana-pro", 2), ("nano-banana-2", 1)]}
IMAGE_CREDITS = {"coral_image_generate": 2, "flower_image_generate": 1, "gemini_nano_banana_2_image_generate": 1, "nano_banana_2_image_generate": 4, "nano_banana_pro_image_generate": 4, "openai_image_generate": 4}
HD_IMAGES = False  # «HD-картинки»: Nano Banana через fast-gen с upscale 2x — вдвое крупнее исходник, 8 кредитов вместо 4
HD_OPS = ("nano_banana_2_image_generate", "nano_banana_pro_image_generate", "nano_banana_2_lite_image_generate")


def image_credits(op):
    base = IMAGE_CREDITS.get(op, 4)
    return base * 2 if HD_IMAGES and op in HD_OPS else base
NONSTOP_CHAIN = [("GEM_PIX_2", 2), ("NARWHAL", 1), ("HARBOR_SEAL", 1)]
# оживление картинки в видео
VIDEO_CHAIN_FASTGEN = [("flower_video_from_image", 2), ("flow_video_from_keyframes", 1)]
VIDEO_CREDITS = {"coral_video_generate": 2, "flower_video_from_image": 1, "flow_video_from_keyframes": 1}
OMNI_SECONDS = (4, 6, 8, 10)  # Omni Flash делает клип ровно 4/6/8/10 с за 1 кредит — для длинных сцен не нужен «замороженный хвост»


FG_IMAGE_MODEL = ""  # модель картинок fast-gen, выбранная для ролика ("" — автоматически, цепочкой)
FG_VIDEO_MODEL = ""  # модель оживления fast-gen
OMNI_OP = "flow_video_omni_flash_from_keyframes"
DEFAULT_FG_MODELS = {
    "image": [
        {
            "op": "flower_image_generate",
            "name": "Flower Nano Banana 2",
            "credits": 1
        },
        {
            "op": "gemini_nano_banana_2_image_generate",
            "name": "Gemini Nano Banana 2",
            "credits": 1
        },
        {
            "op": "nano_banana_2_image_generate",
            "name": "Nano Banana 2.1 (Flow)",
            "credits": 4
        },
        {
            "op": "nano_banana_pro_image_generate",
            "name": "Nano Banana Pro (Flow)",
            "credits": 4
        },
        {
            "op": "nano_banana_2_lite_image_generate",
            "name": "Nano Banana 2 Lite (Flow)",
            "credits": 4
        },
        {
            "op": "openai_image_generate",
            "name": "ChatGPT Image (OpenAI)",
            "credits": 4
        },
        {
            "op": "coral_image_generate",
            "name": "Coral",
            "credits": 2
        }
    ],
    "video": [
        {
            "op": "flow_video_from_keyframes",
            "name": "Veo 3.1 Fast (Flow)",
            "credits": 1
        },
        {
            "op": "flow_video_lite_from_keyframes",
            "name": "Veo 3.1 Lite (Flow)",
            "credits": 1
        },
        {
            "op": "flow_video_quality_from_keyframes",
            "name": "Veo 3.1 Quality (Flow)",
            "credits": 10
        },
        {
            "op": OMNI_OP,
            "name": "Omni Flash 1.1 (Flow), клип 6/8/10 с",
            "credits": 1,
            "by_duration": True
        },
        {
            "op": "flower_video_from_image",
            "name": "Flower Omni",
            "credits": 1
        },
        {
            "op": "coral_video_generate",
            "name": "Coral (по референсу)",
            "credits": 2
        }
    ]
}


def fastgen_models():
    """Модели fast-gen для выбора в окне: fastgen_models.json рядом с программой (его можно дописывать), иначе встроенный список."""
    for d in (data_dir(), app_dir()):
        p = os.path.join(d, "fastgen_models.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8-sig") as f:
                    data = json.load(f)
                out = {k: [m for m in data.get(k) or [] if isinstance(m, dict) and m.get("op")] for k in ("image", "video")}
                if out["image"] or out["video"]:
                    return out
            except (OSError, ValueError) as e:
                log(f"fastgen_models.json не прочитан: {e}")
    return DEFAULT_FG_MODELS


def apply_fg_models(cfg):
    """Выбор моделей fast-gen для этого ролика + их цены в кредитах (для лимита в час)."""
    global FG_IMAGE_MODEL, FG_VIDEO_MODEL
    models = fastgen_models()
    for m in models.get("image", []):
        if m.get("credits"):
            IMAGE_CREDITS[m["op"]] = int(m["credits"])
    for m in models.get("video", []):
        if m.get("credits"):
            VIDEO_CREDITS[m["op"]] = int(m["credits"])
    FG_IMAGE_MODEL = str(cfg.get("fg_image_model") or "").strip()
    FG_VIDEO_MODEL = str(cfg.get("fg_video_model") or "").strip()
    return FG_IMAGE_MODEL, FG_VIDEO_MODEL


def video_chain_for(scene):
    dur = float(scene.get("duration") or 0)
    n = next((s for s in OMNI_SECONDS if s >= dur), OMNI_SECONDS[-1])
    if dur <= 5.0:
        chain = list(VIDEO_CHAIN_FASTGEN)
    else:
        chain = [(f"{OMNI_OP}_{n}s", 1)] + list(VIDEO_CHAIN_FASTGEN)
    if FG_VIDEO_MODEL:  # выбранная модель — первой; если не отдаст клип, дальше обычная цепочка
        op = f"{OMNI_OP}_{n}s" if FG_VIDEO_MODEL == OMNI_OP else FG_VIDEO_MODEL
        VIDEO_CREDITS.setdefault(op, VIDEO_CREDITS.get(FG_VIDEO_MODEL, 1))
        chain = [(op, 2)] + [x for x in chain if x[0] != op]
    return chain
YOUGEN_CHAIN = [("nano-banana-2", 2), ("nano-banana-pro", 1), ("nano-banana-2-lite", 1)]
ROYAL_CHAIN = [("nano-banana-2", 2), ("nano-banana-pro", 1)]
PROVIDERS = ("fastgen", "nonstop", "yougen", "royal", "slider", "google")
PROVIDER_NAMES = {"fastgen": "fast-gen", "nonstop": "veononstop", "yougen": "yougen", "royal": "royaltechno", "slider": "secretslider", "google": "Google"}
SINGLE_KEY = {"fastgen": "fastgen_api_key", "nonstop": "veononstop_api_key", "yougen": "yougen_api_key", "royal": "royaltechno_api_key",
              "slider": "secretslider_api_key", "google": "google_api_key"}
# Google напрямую: скорость — Imagen 4 Fast (референсы не принимает), качество — Nano Banana 2 → Pro с портретами героев
GOOGLE_CHAINS = {"speed": [("imagen-fast", 3)], "quality": [("nb2", 1), ("nbpro", 1), ("imagen", 1)]}
GOOGLE_CHAINS_REFS = {"speed": [("nb2", 2)], "quality": [("nb2", 1), ("nbpro", 1)]}


def provider_keys(cfg, p):
    """Все ключи сервиса: список config.image_keys[p], либо одиночное старое поле."""
    keys = [k.strip() for k in ((cfg.get("image_keys") or {}).get(p) or []) if isinstance(k, str) and k.strip()]
    if not keys and cfg.get(SINGLE_KEY[p]):
        keys = [cfg[SINGLE_KEY[p]].strip()]
    return keys


def base_of(unit):
    """'fastgen#2' -> 'fastgen' (один сервис может работать несколькими ключами)."""
    return unit.split("#")[0]


def unit_name(unit):
    b, _, n = unit.partition("#")
    return PROVIDER_NAMES[b] + (f" (ключ {n})" if n else "")
TEXT_ENGINES = ("fastgen", "openai")  # кто распознаёт речь и пишет промпты
MODES = ("images", "video", "mixed")  # mixed — через одну: видео, картинка, видео...
TRANSITION = 0.5  # секунд на переход в моушн-режиме
SCENE_MIN, SCENE_MAX, SCENE_TARGET = 3.0, 7.0, 5.0
FPS = 25
W, H = 1920, 1080
INLINE_AUDIO_LIMIT = 15 * 1024 * 1024
FG_CHUNK_SECONDS = 1200  # fast-gen: до 25 МБ на файл, режем по 20 минут
DEFAULT_LLM_MODEL = "openai/gpt-5-2"  # сильнее держит конкретику фразы и реже тащит героя в кадр
DEFAULT_LLM_FALLBACK = "openai/gpt-4.1-mini"  # если основная модель недоступна
MAX_LIMIT_WAIT = 3 * 3600  # сколько одна сцена может ждать часовой лимит fast-gen

STYLES = {
    # ключ: (название по-русски, подсказка для модели на английском, название по-английски)
    "ultrareal": ("Ультрареализм", "ultra-realistic 16K photograph indistinguishable from reality, physically accurate natural lighting, "
                  "true-to-life skin, fabric and material textures, professional cinema camera, subtle depth of field, "
                  "no CGI or illustration look, no stylization", "Ultra-realism"),
    "cinematic": ("Кинокадр", "cinematic film still from a feature movie, anamorphic widescreen framing, subtle 35mm film grain, "
                  "dramatic motivated lighting with soft shadows, rich graded color palette, shallow depth of field, "
                  "photoreal people and places", "Cinematic"),
    "noir": ("Нуар", "classic film noir, high-contrast black and white photograph, deep shadows and hard key light, "
             "venetian blind light patterns, rain-slick streets, cigarette smoke haze, 1940s atmosphere, photoreal", "Noir"),
    "retro": ("Ретро 80–90-х", "late 1980s to 1990s snapshot on a cheap point-and-shoot film camera, warm faded colors, light leaks "
              "and soft focus, mild flash glare, home archive photo look, authentic period clothing and interiors", "Retro 80s–90s"),
    "oil": ("Масляная живопись", "classical oil painting on canvas, visible expressive brushstrokes and impasto texture, "
            "old-master chiaroscuro lighting, warm earthy palette, museum-quality fine art, no photographic look", "Oil painting"),
    "watercolor": ("Акварель", "soft watercolor painting on textured paper, translucent washes with gentle color bleeding, "
                   "loose expressive brushwork, paper grain showing through, airy and emotional illustration", "Watercolor"),
    "sketch": ("Карандашный скетч", "hand-drawn pencil sketch on paper, graphite hatching and cross-hatching, loose confident linework, "
               "subtle smudged shading, monochrome with paper texture, artist's sketchbook look", "Pencil sketch"),
    "comic": ("Комикс", "bold comic book illustration, thick black ink outlines, flat vivid colors with halftone dot shading, "
              "dynamic composition, clean cel shading, printed comic page look, no speech bubbles", "Comic book"),
    "graphic": ("Графический роман", "dark graphic novel illustration, heavy ink shadows and stark high-contrast lighting, "
                "gritty textured brushwork, muted desaturated palette with a single accent color, mature cinematic mood", "Graphic novel"),
    "manga": ("Манга", "black and white manga illustration, clean precise ink lines, screentone shading, expressive large eyes, "
              "dynamic composition, high detail, Japanese comic look, no panels or text", "Manga"),
    "anime": ("Аниме", "anime illustration in the style of a theatrical animated feature, clean linework, soft cel shading, "
              "painterly detailed backgrounds, luminous lighting, expressive characters with large eyes", "Anime"),
    "cartoon2d": ("2D-мультфильм", "2D animated cartoon frame, clean bold outlines, flat bright colors, simplified expressive characters, "
                  "stylized backgrounds with soft gradients, modern TV animation look", "2D cartoon"),
    "cartoon3d": ("3D-мультфильм", "3D animated feature film still, rounded appealing stylized characters, soft subsurface skin shading, "
                  "soft global illumination, rich detailed sets, polished CGI render, big-studio animation look", "3D cartoon"),
    "clay": ("Пластилин", "stop-motion claymation scene, handmade plasticine characters with visible fingerprints and tool marks, "
             "miniature set with real fabric and wood props, soft studio lighting, slight tilt-shift look", "Claymation"),
    "stickman": ("Стикмен", "minimalist stick figure illustration, simple round heads and thin black line bodies, flat white or light "
                 "background, a few flat accent colors, clean vector look, friendly explainer style", "Stick figures"),
}
CUSTOM_STYLE = "custom"  # «Свой стиль»: описание пользователь пишет сам (config custom_style)
DEFAULT_STYLE = "ultrareal"


def resolve_style(style_key, cfg):
    """→ (ключ для кэша библии, название, подсказка для модели). «Свой стиль» берёт текст из настроек;
    в ключ кэша входит хэш текста, чтобы правка описания перерисовала ролик."""
    if style_key == CUSTOM_STYLE:
        text = " ".join(str((cfg or {}).get("custom_style") or "").split())
        if text:
            return f"custom-{hashlib.md5(text.encode('utf-8')).hexdigest()[:8]}", "Свой стиль", text
        style_key = DEFAULT_STYLE
    if style_key not in STYLES:
        style_key = DEFAULT_STYLE
    return style_key, STYLES[style_key][0], STYLES[style_key][1]


def normalize_providers(value):
    """Принимает строку ('fastgen', 'both', 'fastgen,yougen') или список; возвращает список в порядке PROVIDERS."""
    if not value:
        return ["fastgen"]
    if isinstance(value, str):
        value = ["fastgen", "nonstop"] if value == "both" else re.split(r"[,\s]+", value.strip())
    chosen = [p for p in PROVIDERS if p in value]
    return chosen or ["fastgen"]

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOG_PATH = os.path.join(data_dir(), "videogen.log")

# флаг отмены: ставится из окна, проверяется во всех длинных циклах
CANCEL = threading.Event()

# что программа ждёт прямо сейчас (лимит сервиса) — окно показывает это с таймером, чтобы не казалось, что всё зависло
WAIT = {}


def set_wait(kind, until=None):
    WAIT.update({"kind": kind, "until": until, "since": WAIT.get("since") or time.time()})


def clear_wait(kind=None):
    if not kind or WAIT.get("kind") == kind:
        WAIT.clear()


class Retryable(SystemExit):
    """Остановка, которую стоит повторить позже: сервис не отдаёт картинки, модель не написала часть.
    Окно показывает её как обычную ошибку, а автоповтор запускает ролик снова через паузу."""


LAST_FAILURES = {"images": 0, "videos": 0}  # что не получилось в последнем собранном ролике — для доводки


class Cancelled(Exception):
    pass


def check_cancel():
    if CANCEL.is_set():
        raise Cancelled("Остановлено пользователем")


netutil.CANCEL_CHECK = check_cancel  # циклы ожидания в клиентах сервисов теперь тоже слышат «Стоп»


def font_dirs():
    """Папки со шрифтами для субтитров: внутри программы (_internal/fonts) и рядом с ней (fonts) — туда можно класть свои."""
    out = []
    for d in (os.path.join(getattr(sys, "_MEIPASS", app_dir()), "fonts"), os.path.join(app_dir(), "fonts")):
        if d not in out:
            out.append(d)
    return out


def sub_style_of(cfg):
    """Свой вид субтитров из настроек или None — тогда старый вид («Как было»)."""
    st = cfg.get("sub_style")
    return st if isinstance(st, dict) and st and not st.get("classic") else None


def subtitle_words(cfg, job_dir, tr, had_script):
    """Слова для субтитров: текст из сценария со временем из распознавания (если сценарий был и похож на озвучку),
    иначе распознанные слова. cfg["sub_source"] == "asr" — всегда по распознаванию."""
    if not had_script or cfg.get("sub_source") == "asr":
        return tr["words"]
    try:
        with open(os.path.join(job_dir, "script.txt"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return tr["words"]
    words = subs_style.align_script(text, tr["words"])
    if not words:
        log("субтитры: сценарий не похож на озвучку — беру распознанный текст")
        return tr["words"]
    log(f"субтитры: текст из сценария ({len(words)} слов), время — по озвучке")
    return words


def ffmpeg_bin(name="ffmpeg"):
    p = os.path.join(app_dir(), "ffmpeg", name + ".exe")
    return p if os.path.exists(p) else name


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


class Progress:
    def __init__(self, cb=None):
        self.cb = cb

    def __call__(self, stage, done=0, total=0, message=""):
        log(f"[{stage}] {message} {f'{done}/{total}' if total else ''}")
        if self.cb:
            self.cb(stage, done, total, message)


# ============ утилиты ============

def read_json(path, default=None):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    for attempt in range(10):  # файл может держать антивирус или параллельное чтение — ждём и пробуем снова
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.15 * (attempt + 1))


_TLS = threading.local()   # у потока, который делает клип: где нужны ключевые кадры (см. venc)
FAST_TRANS = True    # переходы считаются только на стыках сцен, остальное копируется без перекодирования (False — xfade всего ролика, как раньше)
HW_ON = False        # «Кодирование на видеокарте» из настроек
HW_BAD = False       # видеокарта подвела — до конца работы кодируем процессором
_HW_CACHE = {}


def hw_encoder():
    """Видеокодек видеокарты, который ffmpeg реально умеет и который проходит пробное кодирование: (имя, подпись) или None."""
    if "v" in _HW_CACHE:
        return _HW_CACHE["v"]
    found = None
    try:
        have = subprocess.run([ffmpeg_bin(), "-hide_banner", "-encoders"], capture_output=True, creationflags=NO_WINDOW, timeout=30).stdout.decode(errors="replace")
        for name, label in (("h264_nvenc", "NVIDIA (NVENC)"), ("h264_qsv", "Intel (Quick Sync)"), ("h264_amf", "AMD (AMF)")):
            if name not in have:
                continue
            r = subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:d=0.5:r=25", "-frames:v", "8",
                                "-c:v", name, "-pix_fmt", "yuv420p", "-f", "null", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=60)
            if r.returncode == 0:
                found = (name, label)
                break
    except Exception:
        found = None
    _HW_CACHE["v"] = found
    return found


def venc(crf, hw=None):
    """Аргументы видеокодека. Видеокарта — если включена в настройках и проверена; иначе x264. crf — как у x264, для карты пересчитывается."""
    use = HW_ON and not HW_BAD if hw is None else hw
    e = hw_encoder() if use else None
    if e:
        q = int(crf) + 3  # у аппаратных кодеров шкала качества жёстче: те же глаза при чуть большем числе
        if e[0] == "h264_nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(q), "-b:v", "0"]
        if e[0] == "h264_qsv":
            return ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", str(q)]
        return ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q + 2)]
    args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(int(crf))]
    kf = getattr(_TLS, "kf", None)
    if kf:  # клип будет разрезан по стыкам переходов: на этих кадрах нужны ключевые (IDR)
        args += ["-force_key_frames", ",".join(f"{max(0.0, t - 0.004):.4f}" for t in kf), "-forced-idr", "1"]
    return args


def run_ffmpeg(args, check=True):
    r = subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", *args], capture_output=True, creationflags=NO_WINDOW)
    if check and r.returncode != 0:
        global HW_BAD
        if HW_ON and not HW_BAD and any(str(a).startswith("h264_") for a in args):
            HW_BAD = True
            log("видеокарта не справилась с кодированием — дальше кодирую процессором (работа продолжится)")
        raise RuntimeError("ffmpeg: " + r.stderr.decode(errors="replace")[:400])
    return r


def run_ffmpeg_progress(args, total_sec, on_pct):
    """ffmpeg с отчётом о ходе: on_pct(0..100) по мере кодирования (out_time из -progress)."""
    cmd = [ffmpeg_bin(), "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1", *args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    err = []
    t = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    t.start()
    last = -1
    try:
        for line in proc.stdout:
            line = line.decode(errors="replace").strip()
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    sec = int(line.split("=", 1)[1]) / 1e6
                except ValueError:
                    continue
                pct = int(max(0, min(99, 100 * sec / max(1.0, total_sec))))
                if pct != last:
                    last = pct
                    on_pct(pct)
            if CANCEL.is_set():
                proc.kill()
                break
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
    t.join(5)
    check_cancel()
    if rc != 0:
        raise RuntimeError("ffmpeg: " + (err[0] if err else b"").decode(errors="replace")[:400])


_LOSSY_AUDIO = (".mp3", ".mpga", ".aac", ".ogg", ".opus", ".wma", ".amr")
_DUR_CACHE = {}


def _decoded_duration(path):
    """Реальная длина озвучки — по полному декодированию. ffprobe у mp3 без служебного заголовка (VBR из ботов и т.п.)
    оценивает длину по размеру файла и ошибается на несколько секунд, а у часового файла — на минуты:
    ролик, собранный по такой оценке, обрывается на полуслове."""
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    except OSError:
        return 0.0
    if key in _DUR_CACHE:
        return _DUR_CACHE[key]
    cache_file = os.path.join(data_dir(), "audio_dur.json")
    disk = read_json(cache_file, {}) or {}
    ck = f"{key[0]}|{key[1]}|{key[2]}"
    if ck in disk:
        _DUR_CACHE[key] = float(disk[ck])
        return _DUR_CACHE[key]
    try:
        r = subprocess.run([ffmpeg_bin(), "-nostats", "-i", path, "-vn", "-f", "null", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=1800)
        times = re.findall(rb"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
        dur = 0.0
        if times:
            h, m, sec = times[-1]
            dur = int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        dur = 0.0
    if dur > 0:
        _DUR_CACHE[key] = dur
        if len(disk) > 300:
            disk = {}
        disk[ck] = round(dur, 3)
        try:
            write_json(cache_file, disk)
        except OSError:
            pass
    return dur


def audio_duration(path):
    out = subprocess.run(
        [ffmpeg_bin("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True, creationflags=NO_WINDOW,
    ).stdout.strip()
    est = float(out)
    if str(path).lower().endswith(_LOSSY_AUDIO):  # озвучка в сжатом формате: проверяем реальной длиной
        real = _decoded_duration(path)
        if real > 0:
            if abs(real - est) > 0.5:
                log(f"длина озвучки: ffprobe показал {est:.1f} с, по факту {real:.1f} с — беру фактическую")
            return real
    return est


def load_config():
    path = os.path.join(data_dir(), "config.json")
    if not os.path.exists(path):
        raise SystemExit("Не найден config.json — введите ключи в окне программы.")
    for attempt in range(5):  # окно в этот момент может переписывать файл — подождём
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            endpoints.configure(cfg)  # свои адреса API, если заданы
            return cfg
        except (PermissionError, json.JSONDecodeError):
            if attempt == 4:
                raise
            time.sleep(0.15 * (attempt + 1))


def make_text_engine(cfg):
    """Возвращает (stt_name, stt_api, llm_name, llm_api).
    С ключом fast-gen всё идёт через него; без него — распознавание Whisper/AssemblyAI, тексты OpenAI/Claude/Gemini."""
    has_fg = bool(cfg.get("fastgen_api_key"))
    stt = (cfg.get("stt_engine") or ("fastgen" if has_fg else "whisper")).lower()
    llm = (cfg.get("llm_engine") or ("fastgen" if has_fg else "openai")).lower()
    if stt == "fastgen" and not has_fg:
        stt = "whisper"
    if llm == "fastgen" and not has_fg:
        llm = "openai"
    fg = FastGen(cfg["fastgen_api_key"]) if has_fg else None
    if stt == "fastgen":
        stt_api = fg
    elif stt == "assemblyai":
        if not cfg.get("assemblyai_api_key"):
            raise SystemExit("Для распознавания речи выбран AssemblyAI, но ключ не введён.")
        stt_api = AssemblyAI(cfg["assemblyai_api_key"])
    else:
        if not cfg.get("openai_api_key"):
            raise SystemExit("Для распознавания речи нужен ключ OpenAI (Whisper).")
        stt_api = OpenAIClient(cfg["openai_api_key"])
    if llm == "fastgen":
        llm_api = fg
    elif llm == "anthropic":
        if not cfg.get("anthropic_api_key"):
            raise SystemExit("Для текстов выбран Claude, но ключ Anthropic не введён.")
        llm_api = AnthropicClient(cfg["anthropic_api_key"], cfg.get("anthropic_model"))
    elif llm == "gemini":
        if not cfg.get("gemini_api_key"):
            raise SystemExit("Для текстов выбран Gemini, но ключ Google не введён.")
        llm_api = GeminiClient(cfg["gemini_api_key"], cfg.get("gemini_model"))
    else:
        if not cfg.get("openai_api_key"):
            raise SystemExit("Для текстов выбран OpenAI, но ключ не введён.")
        llm_api = OpenAIClient(cfg["openai_api_key"])
    return stt, stt_api, llm, llm_api


def make_llm(cfg):
    """Языковая модель для разовых запросов из окон программы (подбор моментов, звуков, атмосферы): та же обёртка LLM, что и при сборке ролика."""
    _s, _sa, name, api = make_text_engine(cfg)
    return LLM(name, api, cfg.get("openai_model") if name == "openai" else cfg.get("llm_model"))


def short_base(name, keep=32):
    """Короткое безопасное имя для папки задания и выходного файла.
    Озвучка из Telegram-ботов приходит с именем в целое предложение; вместе с jobs/<имя>/clips_m/0123.mp4
    путь упирался в лимит Windows (260 символов) — WinError 206 «имя файла слишком длинное»."""
    base = re.sub(r"[^\w\-]+", "_", name).strip("_") or "audio"
    if len(base) <= 40:
        return base
    return base[:keep].rstrip("_") + "_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]


def audio_fingerprint(path):
    """Отпечаток файла озвучки: размер + начало и конец. Разные озвучки с одним именем («2.mp3», «основа.mp3») различаются."""
    try:
        size = os.path.getsize(path)
        h = hashlib.sha1(str(size).encode())
        with open(path, "rb") as f:
            h.update(f.read(262144))
            if size > 524288:
                f.seek(-262144, 2)
                h.update(f.read(262144))
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _legacy_same_audio(d, audio_path):
    """Папка из версии без отпечатка: та же ли это озвучка? Нет распознавания — считаем той же (ничего не потеряем).
    Файл новее распознавания или длиннее/короче его — другая озвучка с тем же именем."""
    tr = os.path.join(d, "transcript.json")
    if not os.path.exists(tr):
        return True
    try:
        if os.path.getmtime(audio_path) > os.path.getmtime(tr) + 120:
            return False
        words = (read_json(tr) or {}).get("words") or []
        if words:
            dur = audio_duration(audio_path)
            last = float(words[-1].get("end") or 0)
            if last > dur + 1.5 or last < dur * 0.5:
                return False
    except Exception:
        pass
    return True


def job_dir_for(audio_path):
    """Папка проекта по имени озвучки. Другая озвучка с тем же именем получает свою папку «имя~2» — иначе новый
    ролик подхватил бы распознавание, сцены и картинки старого."""
    name = os.path.splitext(os.path.basename(audio_path))[0]
    base0 = short_base(name)
    root = os.path.join(data_dir(), "jobs")
    d = os.path.join(root, base0)
    old = os.path.join(root, re.sub(r"[^\w\-]+", "_", name))
    if old != d and not os.path.exists(d) and os.path.isdir(old):
        try:
            os.rename(old, d)  # задание из старой версии с длинным именем — переносим, чтобы не делать заново
        except OSError:
            pass
    fp = audio_fingerprint(audio_path) if os.path.isfile(audio_path) else ""
    for k in range(1, 200):
        base = base0 if k == 1 else f"{base0}~{k}"
        d = os.path.join(root, base)
        if not fp:
            break
        mark = os.path.join(d, "source.json")
        if not os.path.isdir(d):
            break
        rec = read_json(mark)
        if isinstance(rec, dict) and rec.get("fp"):
            if rec["fp"] == fp:
                break
            continue
        if _legacy_same_audio(d, audio_path):
            break
        log(f"озвучка «{os.path.basename(audio_path)}» — другой файл с тем же именем, завожу для неё новую папку")
    os.makedirs(d, exist_ok=True)
    if fp and not os.path.exists(os.path.join(d, "source.json")):
        write_json(os.path.join(d, "source.json"), {"fp": fp, "file": os.path.basename(audio_path)})
    return d, base


def plain_base(base):
    """Имя папки без «~2» — для имени готового файла."""
    return str(base or "").split("~")[0]


# ============ шаг 1: транскрипция ============

def clean_words(words):
    """Распознаватель иногда отдаёт слова с обратным скачком времени (в середине часового ролика вдруг 12 с).
    Такие слова выбрасываем, остальные делаем монотонными — иначе сцена получает отрицательную длительность."""
    out, last_end = [], 0.0
    for w in words or []:
        try:
            s, e = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if e < s or s < last_end - 1.5 or e - s > 30:
            continue
        s = max(s, last_end)
        e = max(e, s + 0.05)
        out.append({**w, "start": s, "end": e})
        last_end = e
    return out


def stt_fallbacks(engine):
    """Запасные распознаватели по ключам из настроек (кроме того, что уже выбран)."""
    cfg = load_config()
    out = []
    if engine != "fastgen" and cfg.get("fastgen_api_key"):
        out.append(("fastgen", FastGen(cfg["fastgen_api_key"])))
    if engine != "assemblyai" and cfg.get("assemblyai_api_key"):
        out.append(("assemblyai", AssemblyAI(cfg["assemblyai_api_key"])))
    if engine not in ("openai", "whisper") and cfg.get("openai_api_key"):
        out.append(("whisper", OpenAIClient(cfg["openai_api_key"])))
    return out


def transcribe(engine, api, audio_path, job_dir, progress, duration=None):
    try:
        data = _transcribe_raw(engine, api, audio_path, job_dir, progress, duration)
    except Cancelled:
        raise
    except Exception as e:
        first = e
        fb = stt_fallbacks(engine)
        if not fb:
            raise
        log(f"распознавание ({engine}) не удалось: {str(e)[:200]} — пробую запасной сервис")
        data = None
        for eng2, api2 in fb:
            try:
                progress("transcribe", 0, 1, f"{engine} не ответил, распознаю через {eng2}")
                data = _transcribe_raw(eng2, api2, audio_path, job_dir, progress, duration)
                break
            except Cancelled:
                raise
            except Exception as e2:
                log(f"запасное распознавание ({eng2}) тоже не удалось: {str(e2)[:200]}")
        if data is None:
            raise first
    n = len(data.get("words") or [])
    data["words"] = clean_words(data.get("words"))
    if len(data["words"]) < n:
        log(f"транскрипция: выброшено {n - len(data['words'])} слов с битыми таймкодами")
    return data


def _transcribe_raw(engine, api, audio_path, job_dir, progress, duration=None):
    """engine: 'fastgen' (Gemini через fast-gen) или 'openai' (Whisper)."""
    out = os.path.join(job_dir, "transcript.json")
    cached = read_json(out)
    if cached:
        progress("transcribe", 1, 1, "транскрипция уже есть, пропускаю")
        return cached
    if engine == "assemblyai":
        progress("transcribe", 0, 1, "распознаю речь (AssemblyAI)")
        data = api.transcribe(audio_path, progress=lambda m: progress("transcribe", 0, 1, m))
        if not data["words"]:
            raise RuntimeError("Распознавание вернулось без таймкодов слов")
        write_json(out, data)
        progress("transcribe", 1, 1, f"распознано слов: {len(data['words'])}")
        return data
    if engine in ("openai", "whisper"):
        progress("transcribe", 0, 1, "распознаю речь (OpenAI Whisper)")
        data = api.transcribe(audio_path, ffmpeg_bin(), ffmpeg_bin("ffprobe"), duration or audio_duration(audio_path), progress=progress)
        if not data["words"]:
            raise RuntimeError("Распознавание вернулось без таймкодов слов")
        write_json(out, data)
        progress("transcribe", 1, 1, f"распознано слов: {len(data['words'])}")
        return data
    # fast-gen принимает аудио до 25 МБ. Исходный mp3 не отправляем никогда (бывает 320 кбит/с стерео):
    # всегда пережимаем в моно 48 кбит/с (20 минут ≈ 7 МБ) и длинную озвучку режем по FG_CHUNK_SECONDS.
    duration = duration or audio_duration(audio_path)
    n_chunks = 1 if duration <= FG_CHUNK_SECONDS + 60 else int(math.ceil(duration / FG_CHUNK_SECONDS))
    words, texts = [], []
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        def do_chunk(k):
            texts, words = [], []
            check_cancel()
            start = k * FG_CHUNK_SECONDS
            part = os.path.join(tmp, f"part{k:03d}.mp3")
            cut = [] if n_chunks == 1 else ["-ss", str(start), "-t", str(FG_CHUNK_SECONDS)]
            run_ffmpeg([*cut, "-i", audio_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", part])
            if os.path.getsize(part) > 20 * 1024 * 1024:
                raise RuntimeError("Кусок аудио получился больше 20 МБ — проверьте файл озвучки")
            label = "" if n_chunks == 1 else f", часть {k + 1} из {n_chunks}"
            progress("transcribe", k, max(1, n_chunks), "загружаю аудио" + label)
            # загрузка нескольких мегабайт на слабом интернете может оборваться («write operation timed out») —
            # это не повод ронять весь ролик, повторяем
            inp = netutil.patient(lambda: api.upload_file(part) if os.path.getsize(part) > INLINE_AUDIO_LIMIT else file_to_data_uri(part),
                                  tries=6)
            progress("transcribe", k, max(1, n_chunks), "распознаю речь (Gemini)" + label)
            t_start, attempt = time.time(), 0
            while True:  # service.overloaded / generation.failed у fast-gen — временно: как с картинками, стучимся часто (раз в ~5 с), пока не примут
                st = netutil.patient(lambda: api.run({"operation": "aistudio_gemini_3.5_transcribe", "inputs": [inp],
                                                      "word_timestamps": True, "diarization": False}, poll=3, max_wait=1800), tries=6)
                if st.get("status") == "succeeded":
                    break
                err = f"{st.get('error_code')} {st.get('error')}"
                if not any(x in err for x in ("overloaded", "generation.failed", "try again", "accounts_exhausted")) or time.time() - t_start > 5400:
                    raise RuntimeError(f"Транскрипция не удалась: {err}")
                attempt += 1
                wait = 5 if attempt < 60 else 15  # первые ~5 минут каждые 5 с, дальше реже
                if attempt == 1 or attempt % 12 == 0:
                    log(f"транскрипция: {err[:80]} — повторяю каждые {wait} с (попытка {attempt}, ждём уже {int(time.time() - t_start) // 60} мин)")
                progress("transcribe", k, max(1, n_chunks), f"сервис распознавания перегружен, пробую снова (попытка {attempt}, {int(time.time() - t_start) // 60} мин)")
                for _ in range(wait):
                    check_cancel()
                    time.sleep(1)
            r = st["results"][0]
            texts.append((r.get("text") or "").strip())
            for seg in (r.get("transcription") or {}).get("segments") or []:
                for w in seg.get("words") or []:
                    if w.get("start_seconds") is None:
                        continue
                    words.append({"text": w["text"], "start": float(w["start_seconds"]) + start,
                                  "end": float(w.get("end_seconds") or w["start_seconds"]) + start})
            return texts, words

        # куски длинной озвучки распознаём параллельно (по три), порядок слов восстанавливаем по номеру куска
        with cf.ThreadPoolExecutor(max_workers=max(1, min(3, n_chunks))) as ex:
            parts_out = list(ex.map(do_chunk, range(n_chunks)))
    texts = [x for ts, _ in parts_out for x in ts]
    words = [w for _, ws in parts_out for w in ws]
    if not words:
        raise RuntimeError("Транскрипция вернулась без таймкодов слов")
    data = {"text": " ".join(texts), "words": words}
    write_json(out, data)
    progress("transcribe", 1, 1, f"распознано слов: {len(words)}")
    return data


# ============ шаг 2: разбиение на сцены ============

def fit_scenes_to_audio(scenes, duration, job_dir):
    """Последняя сцена кончается раньше озвучки — ролик обрезало бы. Тянем её до конца озвучки, её клип пересоберётся."""
    if not scenes or not duration:
        return scenes
    last = scenes[-1]
    if duration - float(last.get("end") or 0) <= 0.15:
        return scenes
    old_end = float(last.get("end") or 0)
    last["end"] = round(float(duration), 3)
    last["duration"] = round(last["end"] - float(last.get("start") or 0), 3)
    remove_scene_clips(job_dir, last["index"])
    try:
        write_json(os.path.join(job_dir, "scenes.json"), scenes)
    except OSError:
        pass
    log(f"последняя сцена кончалась на {old_end:.1f} с, озвучка идёт до {duration:.1f} с — сцена продлена до конца озвучки")
    return scenes


def split_scenes(words, total_duration):
    phrases, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        strong = re.search(r"[.!?…;]$", w["text"]) is not None
        weak = re.search(r"[,:—-]$", w["text"]) is not None
        pause = nxt is not None and (nxt["start"] - w["end"]) > 0.6
        if strong or weak or pause or nxt is None:
            phrases.append({"start": cur[0]["start"], "end": cur[-1]["end"],
                            "text": " ".join(x["text"] for x in cur), "strong": strong or pause or nxt is None})
            cur = []
    scenes, buf = [], []

    def flush():
        if buf:
            scenes.append({"start": buf[0]["start"], "end": buf[-1]["end"], "text": " ".join(p["text"] for p in buf)})
            buf.clear()

    for p in phrases:
        if not buf:
            buf.append(p)
            continue
        cand_len = p["end"] - buf[0]["start"]
        cur_len = buf[-1]["end"] - buf[0]["start"]
        if cand_len <= SCENE_MAX and (cur_len < SCENE_MIN or (cand_len <= SCENE_TARGET + 1.0 and not buf[-1]["strong"])):
            buf.append(p)
        elif cand_len <= SCENE_MAX and cur_len < SCENE_TARGET:
            buf.append(p)
        else:
            flush()
            buf.append(p)
    flush()
    fixed = []
    for s in scenes:
        length = s["end"] - s["start"]
        if length > SCENE_MAX + 1.0:
            n = int(length // SCENE_TARGET) + 1
            ws = [w for w in words if w["start"] >= s["start"] - 1e-6 and w["end"] <= s["end"] + 1e-6]
            per = max(1, len(ws) // n)
            for k in range(0, len(ws), per):
                chunk = ws[k:k + per]
                fixed.append({"start": chunk[0]["start"], "end": chunk[-1]["end"], "text": " ".join(x["text"] for x in chunk)})
        else:
            fixed.append(s)
    if len(fixed) > 1 and (fixed[-1]["end"] - fixed[-1]["start"]) < SCENE_MIN * 0.6:
        last = fixed.pop()
        fixed[-1]["end"] = last["end"]
        fixed[-1]["text"] += " " + last["text"]
    for i, s in enumerate(fixed):
        s["index"] = i
        s["start"] = 0.0 if i == 0 else fixed[i - 1]["end_cut"]
        s["end_cut"] = fixed[i + 1]["start"] if i + 1 < len(fixed) else max(total_duration, s["end"])
    for s in fixed:
        s["end"] = s.pop("end_cut")
        if s["end"] < s["start"] + 0.3:
            s["end"] = s["start"] + 0.3
        s["duration"] = round(s["end"] - s["start"], 3)
    return fixed


def scenes_ok(scenes):
    """Кэш сцен пригоден: длительности положительные и сцены идут по порядку (старые версии до 0.29 писали отрицательные)."""
    try:
        prev = 0.0
        for s in scenes:
            if float(s["duration"]) <= 0 or float(s["end"]) < float(s["start"]) or float(s["start"]) < prev - 0.01:
                return False
            prev = float(s["start"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


# ============ шаг 3: LLM (чат-модели через fast-gen) ============

def extract_json(text):
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < 0:
        raise json.JSONDecodeError("нет JSON в ответе", t, 0)
    return json.loads(t[i:j + 1])


class LLM:
    """Языковая модель: чат-эндпоинт fast-gen (формат OpenAI) или сам OpenAI."""

    def __init__(self, engine, api, model=None):
        self.engine, self.api = engine, api
        self.model = model or (OPENAI_DEFAULT_MODEL if engine == "openai" else DEFAULT_LLM_MODEL)
        if engine in ("anthropic", "gemini"):
            self.model = getattr(api, "model", engine)

    progress = None  # ставится из make_video: сообщения об ожидании лимита видны на экране

    def _wait_minute(self, why):
        if self.progress:
            self.progress("prompts", 0, 0, why)
        log(why)
        set_wait("llm", time.time() + 60)
        for _ in range(60):
            check_cancel()
            time.sleep(1)

    fallback = None  # запасная модель (Claude/OpenAI по своему ключу), если у fast-gen кончился часовой лимит токенов

    def chat_json(self, system, user, max_tokens=4000):
        check_cancel()
        if self.fallback is not None and getattr(self, "_switched", False):
            return self.fallback.chat_json(system, user, max_tokens=max_tokens)
        if self.engine in ("anthropic", "gemini"):
            return self.api.chat_json(system, user, max_tokens=max_tokens)
        if self.engine == "openai":
            return self.api.chat_json(system + "\nОтвечай только JSON, без пояснений.", user, model=self.model, max_tokens=max_tokens)
        last = None
        attempt, limit_waits, limit = 0, 0, max_tokens
        while attempt < 4:
            check_cancel()
            try:
                r = self.api.s.post(BASE_URL + "/v1/chat/completions", json={
                    "model": self.model, "temperature": 0.7, "max_tokens": limit,
                    "messages": [{"role": "system", "content": system + "\nОтвечай только JSON, без пояснений."},
                                 {"role": "user", "content": user}],
                }, timeout=300)
                if r.status_code == 429 and self.fallback is not None:
                    # лимит токенов fast-gen кончился, а у пользователя есть свой ключ Claude/OpenAI — не ждём час, переходим
                    self._switched = True
                    msg = f"fast-gen: часовой лимит токенов исчерпан — тексты дальше через {self.fallback.engine} ({self.fallback.model})"
                    log(msg)
                    if self.progress:
                        self.progress("prompts", 0, 0, msg)
                    clear_wait("llm")
                    return self.fallback.chat_json(system, user, max_tokens=max_tokens)
                if r.status_code == 429 and limit_waits < 70:
                    # fast-gen: 200k токенов текста в час. На длинном ролике лимит кончается на середине —
                    # ждём по минуте, пока окно не освободится; попытка не сгорает.
                    limit_waits += 1
                    last = f"HTTP 429: {r.text[:200]}"
                    self._wait_minute("fast-gen: часовой лимит токенов для текстов исчерпан, жду минуту (продолжу автоматически)")
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"HTTP {r.status_code}: {r.text[:200]}"
                    attempt += 1
                    if attempt >= 2 and self.model != DEFAULT_LLM_FALLBACK and DEFAULT_LLM_FALLBACK:
                        log(f"модель {self.model} не отвечает ({last[:80]}), перехожу на {DEFAULT_LLM_FALLBACK}")
                        self.model = DEFAULT_LLM_FALLBACK
                    time.sleep(10 * attempt)
                    continue
                if r.status_code >= 400:
                    if self.model != DEFAULT_LLM_FALLBACK and DEFAULT_LLM_FALLBACK:
                        log(f"модель {self.model} недоступна ({r.status_code}), перехожу на {DEFAULT_LLM_FALLBACK}")
                        self.model = DEFAULT_LLM_FALLBACK
                        continue
                    raise RuntimeError(f"fast-gen chat {r.status_code}: {r.text[:300]}")
                choice = r.json()["choices"][0]
                if choice.get("finish_reason") == "length" and limit < 32000:
                    limit = min(32000, limit * 2)
                    log(f"ответ модели не влез в лимит, повторяю с {limit} токенами")
                    continue
                out = extract_json(choice["message"]["content"])
                clear_wait("llm")
                return out
            except (requests.RequestException, json.JSONDecodeError, KeyError) as e:
                last = str(e)
                attempt += 1
                if attempt >= 2 and self.model != DEFAULT_LLM_FALLBACK and DEFAULT_LLM_FALLBACK:
                    log(f"модель {self.model} отвечает некорректно ({last[:80]}), перехожу на {DEFAULT_LLM_FALLBACK}")
                    self.model = DEFAULT_LLM_FALLBACK
                time.sleep(5 * attempt)
        raise RuntimeError(f"Языковая модель не ответила корректно: {last}")


STYLE_SYSTEM = """Ты арт-директор видеоролика. По тексту озвучки напиши "библию" ролика — единый визуальный стиль,
персонажей, места и важные предметы, чтобы картинки от разных генераций выглядели как один фильм.
Заданный пользователем стиль (обязательно положи его в основу): {style_hint}
Ответ строго JSON:
{{
 "summary": "о чём ролик, 1-2 предложения (по-русски)",
 "style": "единый стиль на английском, 40-70 слов, начинающийся с заданного стиля: свет, объектив, палитра, время суток, настроение, текстуры. Без текста и надписей в кадре.",
 "characters": [
   {{"name": "имя или роль по-русски, как в тексте",
    "latin": "короткое имя латиницей без пробелов, например Barsik или Owner",
    "description": "ПОДРОБНОЕ описание на английском, 30-50 слов, которое будет вставляться в каждый промпт без изменений. ОБЯЗАТЕЛЬНО конкретные цвета: цвет шерсти/волос, цвет глаз, для людей — пол, возраст, причёска, борода/усы, и КОНКРЕТНАЯ одежда с цветами (например: dark green wool sweater, brown corduroy trousers, black rubber boots). Отметины, шрамы, возраст, телосложение. Никаких слов 'simple', 'casual', 'some' — только конкретика.",
    "anchors": "5-8 коротких визуальных якорей лица/морды через запятую, на английском, по которым героя узнают в любом кадре: форма лица, брови, нос, глаза, родинка/шрам, причёска, усы. Например: round face, thick grey eyebrows, hooked nose, pale blue eyes, white moustache, short silver hair"}}
 ],
 "locations": [
   {{"name": "место по-русски", "description": "постоянные детали места на английском, 15-30 слов, с цветами материалов"}}
 ],
 "props": [
   {{"name": "предмет по-русски, как в тексте", "latin": "короткое имя латиницей, например Watch",
    "description": "описание на английском, 10-25 слов, с цветами и материалами, чтобы предмет был одинаковым во всех кадрах",
    "owners": ["имя персонажа из characters, кто им пользуется"]}}
 ],
 "avoid": "чего избегать, на английском, коротко"
}}
В characters включи ВСЕХ повторяющихся персонажей (людей и животных), которые упомянуты в тексте. Не придумывай персонажей, которых в тексте нет.
Если в тексте один хозяин — это один конкретный человек, укажи его пол и внешность один раз и навсегда.
В props — только предметы, которые важны для истории и появляются больше одного раза (часы, письмо, скворечник, нож, машина). Не больше 6."""

MOTION_RULES = """КАК ПИСАТЬ ДВИЖЕНИЕ ДЛЯ ОЖИВЛЕНИЯ КАДРА (видео 4-10 секунд из готовой картинки):
- По-английски, 20-40 слов, три части по порядку: (1) ОДНО движение камеры, (2) ОДНО главное движение того, что в кадре,
  (3) лёгкая «жизнь» фона — то, что естественно шевелится в этой сцене.
- Всё медленное и плавное: slow, gentle, subtle. Никаких рывков, быстрых облётов, смены плана, склеек, зума через весь кадр.
- Только то, что уже есть на картинке: не добавлять людей, животных, предметы, текст, не менять лица, одежду, цвета, свет.
- Движение должно подходить содержанию:
  растения, сад, огород — slow push-in, leaves and petals sway softly in a light breeze;
  руки за работой — hands continue the action naturally (pressing soil, pouring, cutting), steady close camera;
  люди говорят или думают — static or very slow push-in, subtle breathing, small natural gestures, blinking;
  пейзаж, улица, природа — slow pan or slow aerial drift, clouds drift, water ripples, grass moves;
  интерьер, предметы, еда — slow dolly or parallax, steam rises, light flickers softly, dust in the light;
  животные — small natural movements (ears twitch, tail sways, head turns slightly);
  рисунок, схема, иллюстрация, мел на доске — camera only (slow push-in or gentle pan), the drawing itself stays still;
  драматичный или грустный момент — slow push-in toward the main subject, almost static otherwise.
- Не двигай камеру резко в спокойных сценах; если в кадре много деталей — камера почти неподвижна, двигается сцена.
Пример: "Slow push-in toward the clay pot. The gardener's fingers press the soil gently around the seedling.
Small leaves tremble in a soft breeze, warm morning light shifts slightly." """

MOTION_SYSTEM = MOTION_RULES + """
Тебе дают промпты картинок кадров видеоролика. К каждому напиши движение для оживления по этим правилам.
{guidance}Ответ строго JSON: {{"motions": [{{"n": <номер кадра>, "motion": "<движение>"}}, ...]}} — ровно по одному на каждый кадр из списка."""


def write_motions(llm, scenes, job_dir, progress, guidance="", batch=40):
    """Своё движение для каждого оживляемого кадра (профили и готовые промпты): модель читает промпт кадра
    и пишет движение камеры и сцены по MOTION_RULES. Кэш — motions.json (по тексту промпта и правилам)."""
    path = os.path.join(job_dir, "motions.json")
    cache = read_json(path, {}) or {}
    g = " ".join(str(guidance or "").split())
    key = lambda sc: hashlib.sha1(((sc.get("raw_prompt") or sc.get("prompt") or "") + "|" + g).encode("utf-8")).hexdigest()[:16]
    todo = [sc for sc in scenes if key(sc) not in cache]
    if todo:
        progress("prompts", 0, len(todo), f"пишу движение для оживления: {len(todo)} кадров")
        system = MOTION_SYSTEM.format(guidance=(f"Правила этого канала от пользователя (важнее общих): {g}\n" if g else ""))
        done = 0
        for i in range(0, len(todo), batch):
            chunk = todo[i:i + batch]
            listing = "\n".join(f"{sc['index'] + 1}. {(sc.get('raw_prompt') or sc.get('prompt') or '')[:900]}" for sc in chunk)
            try:
                resp = llm.chat_json(system, "Кадры:\n" + listing, max_tokens=90 * len(chunk) + 400)
            except Cancelled:
                raise
            except Exception as e:  # не вышло — у этих кадров останется движение по умолчанию
                log(f"движение для оживления: не написалось ({str(e)[:150]}) — оставляю общее")
                continue
            got = {}
            for m in (resp or {}).get("motions") or []:
                try:
                    got[int(m.get("n"))] = " ".join(str(m.get("motion") or "").split())[:400]
                except (TypeError, ValueError, AttributeError):
                    pass
            for sc in chunk:
                mo = got.get(sc["index"] + 1)
                if mo and len(mo.split()) >= 5:
                    cache[key(sc)] = mo
            done += len(chunk)
            write_json(path, cache)
            progress("prompts", done, len(todo), f"движение для оживления: {done} из {len(todo)}")
    n = 0
    for sc in scenes:
        mo = cache.get(key(sc))
        if mo:
            sc["motion"] = mo
            n += 1
    if n:
        log(f"движение для оживления: своё у {n} из {len(scenes)} кадров")
    return n


SCENES_SYSTEM = """Ты режиссёр и оператор: пишешь раскадровку для генерации кадров видеоролика.
Тебе дана библия (стиль, персонажи, места, предметы) и список сцен (номер, длительность, текст озвучки).
Для КАЖДОЙ сцены опиши кадр. Главные правила:
1. КОНКРЕТИКА ФРАЗЫ ВАЖНЕЕ ВСЕГО. Найди в тексте сцены самую конкретную деталь — число, размер, сравнение, предмет,
   место, действие, явление — и сделай её центром кадра. «Рыба длиной 11 метров» — это не просто рыба, а рыба рядом
   с водолазом или лодкой, чтобы размер был виден. «Давление 1000 атмосфер» — смятый металлический предмет,
   «температура 2 градуса» — ледяная вода и иней. Цифры, названия, сравнения из текста не терять: показывай их наглядно.
2. ГЕРОЙ НЕ В КАЖДОМ КАДРЕ. Персонаж из библии попадает в кадр, только если сцена говорит именно о нём или он действует.
   Если сцена про место, явление, факт, историю, механизм, других людей — показывай их, без героя.
   Не ставь героя подряд больше двух сцен: чередуй кадры с ним и кадры без него (среда, детали, предметы, карты,
   приборы, руки, следы, результат действия).
3. ГРАММАТИКА КАМЕРЫ. У каждой сцены свой план (shot), угол (angle) и объектив (lens): 24 — общий/установочный,
   35 — общий повествовательный, 50 — средний, 85 — крупный, интимный. Два соседних кадра не могут иметь одинаковую
   пару план+объектив. Движение камеры (camera): static для диалогов и покоя, push-in для эмоционального открытия,
   pan для действия, track для движения героя; не двигай камеру в каждом кадре.
4. ПРАВИЛО 180 ГРАДУСОВ. Если в кадре два персонажа, задай им стороны (positions: кто слева, кто справа) и держи
   эти стороны во всех соседних сценах с той же парой, пока история не поменяла расстановку.
5. РЕКВИЗИТ. Если персонаж пользуется предметом из библии, перечисли предмет в props. Предмет, который герой держал
   в прошлой сцене, остаётся у него и в следующей, пока текст не сказал обратное.
6. Взгляд (gaze): куда смотрит главный персонаж кадра — на другого персонажа, на предмет или off-screen-left/right/up/down.
7. Если текст абстрактный — придумай уместную наглядную визуальную метафору, а не пустой пейзаж.
8. БУМАГИ И ЭКРАНЫ БЕЗ ТЕКСТА. Письма, записки, документы, книги, газеты, экраны, вывески, таблички показывай так,
   чтобы на них нельзя было прочитать ни слова: пустыми, размытыми, издалека, под углом, закрытыми рукой или в тени.
   Никогда не делай текст на бумаге или экране центром крупного плана — покажи лицо читающего, руки, конверт, печать.
Поле "prompt" (50-90 слов, английский) описывает СОДЕРЖАНИЕ кадра: действие, объекты, среда, детали. Тип плана, объектив
и угол в него НЕ писать — они в отдельных полях и будут добавлены автоматически. Называй персонажей их латинскими
именами из библии (поле latin), например "LighthouseKeeper walks along the shore". В кадре только те персонажи,
которые есть в тексте этой сцены: НИКАКИХ дополнительных людей, животных, прохожих, семей, спутников. Место из библии —
его description. Стиль из библии кратко, своими словами.
Ответ строго JSON: {"scenes": [
 {"index": <номер>, "characters": ["имя из библии", ...], "location": "название места из библии или пусто",
  "props": ["название предмета из библии", ...], "shot": "wide|medium|close|detail|top|pov", "angle": "eye|low|high",
  "lens": 24|35|50|85, "camera": "static|push-in|pull-out|pan-left|pan-right|track", "light": "2-5 слов на английском",
  "time": "dawn|morning|day|sunset|night|indoor", "mood": "одно слово на английском",
  "gaze": "цель взгляда на английском", "positions": {"LatinName": "left|right"},
  "prompt": "<содержание кадра>", "motion": "<движение для оживления на английском, 20-40 слов, по правилам ниже>"}
]} — ровно по одному элементу на каждую сцену.

""" + MOTION_RULES

NO_TEXT = ("Absolutely no text, letters, words, numbers, signs, logos, captions, subtitles or watermarks anywhere in the image. "
           "Any paper, letter, document, book, screen or sign in the frame is blank, blurred, turned away or out of focus, "
           "with no readable writing on it.")


def build_style(llm: LLM, text, job_dir, progress, style_key, hint=None):
    out = os.path.join(job_dir, "style.json")
    cached = read_json(out)
    if cached and cached.get("style_key") == style_key:
        progress("style", 1, 1, "библия стиля уже есть")
        return cached
    progress("style", 0, 1, "LLM пишет библию стиля")
    hint = hint or STYLES.get(style_key, STYLES[DEFAULT_STYLE])[1]
    style = llm.chat_json(STYLE_SYSTEM.format(style_hint=hint), "Текст озвучки:\n\n" + text[:12000], max_tokens=6000)
    style["style_key"] = style_key
    style["style_hint"] = hint
    for i, c in enumerate(style.get("characters") or []):
        c.setdefault("latin", f"Char{i + 1}")
        c["latin"] = re.sub(r"[^A-Za-z]", "", c["latin"]) or f"Char{i + 1}"
    write_json(out, style)
    progress("style", 1, 1, "готово")
    return style


SHOT_WORDS = {"wide": "Wide shot", "medium": "Medium shot", "close": "Close-up", "detail": "Extreme close-up on a detail",
              "top": "Top-down view", "pov": "First-person point of view"}
ANGLE_WORDS = {"eye": "eye level", "low": "low angle", "high": "high angle"}
LENSES = (24, 35, 50, 85)
CAMERA_WORDS = {"static": "static camera", "push-in": "slow push-in", "pull-out": "slow pull-out", "pan-left": "slow pan left",
                "pan-right": "slow pan right", "track": "slow tracking shot"}
PROMPT_SCHEMA = 2  # менять при изменении полей раскадровки: старые scenes.json перепишутся


def _one(v):
    """Поле раскадровки к строке: список → первый элемент, словарь/None → пусто. Модель не всегда держит формат."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if isinstance(v, dict) or v is None:
        return ""
    return str(v).strip()


def style_line_of(style):
    """Строка стиля для каждого промпта: подсказка выбранного стиля + «библия» (если библия уже начинается с подсказки — только она).
    Языковая модель стиль в промпты сцен почти не пишет, а без него модели картинок рисуют фото — стили работали через раз."""
    hint = (style.get("style_hint") or STYLES.get(style.get("style_key"), ("", "", ""))[1] or "").strip().rstrip(".")
    bible = (style.get("style") or "").strip().rstrip(".")
    if hint and bible and bible.lower().startswith(hint[:25].lower()):
        return bible
    return ". ".join(x for x in (hint, bible) if x)


UPLOAD_LIMIT = 4_800_000  # сервисы (fast-gen и др.) не принимают картинки больше 5 МБ; с запасом


def upload_copy(path, limit=UPLOAD_LIMIT):
    """Картинка для отправки в сервис. Не больше лимита — как есть; больше (HD-картинки бывают 5,2–5,7 МБ) —
    рядом сохраняется JPEG того же кадра, который влезает в лимит. Оригинал PNG не трогается."""
    try:
        if os.path.getsize(path) <= limit:
            return path
    except OSError:
        return path
    out = os.path.splitext(path)[0] + ".upload.jpg"
    try:
        if os.path.getsize(out) <= limit and os.path.getmtime(out) >= os.path.getmtime(path):
            return out
    except OSError:
        pass
    from PIL import Image
    with Image.open(path) as src:
        im = src.convert("RGB")
    for scale in (1.0, 0.85, 0.7, 0.5):
        img = im if scale == 1.0 else im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
        for q in (93, 87, 80):
            img.save(out + ".tmp", "JPEG", quality=q, optimize=True)
            if os.path.getsize(out + ".tmp") <= limit:
                os.replace(out + ".tmp", out)
                log(f"{os.path.basename(path)}: {os.path.getsize(path) / 1e6:.2f} МБ больше лимита — отправляю JPEG "
                    f"{os.path.getsize(out) / 1e6:.2f} МБ ({img.width}×{img.height}, качество {q})")
                return out
    os.replace(out + ".tmp", out)
    return out


VIDEO_PROMPT = ""  # свой промпт оживления из окна (для всех кадров ролика); пусто — собирается автоматически


def _motion_of(scene):
    return (scene.get("motion") or "slow gentle camera movement").strip().rstrip(".") + "."


def video_prompt(scene):
    """Промпт оживления: движение + содержание + стиль + запрет текста.
    Кадр профиля (exact): движение + промпт как есть + свой хвост из профиля, без стиля и запрета текста.
    Свой промпт из окна заменяет всё это; {кадр} (или {frame}) в нём — описание кадра."""
    if VIDEO_PROMPT:
        frame = scene.get("raw_prompt") or scene.get("prompt") or ""
        return VIDEO_PROMPT.replace("{кадр}", frame).replace("{frame}", frame).strip()
    if scene.get("exact"):
        return " ".join(x for x in (_motion_of(scene), scene.get("prompt") or scene.get("raw_prompt", ""),
                                    scene.get("video_suffix", "")) if x)
    return f"{_motion_of(scene)} {scene.get('raw_prompt', '')} {scene.get('style_line', '')} {NO_TEXT}"


def compose_prompt(prompt, names, chars, use_refs, scene=None, props=None, locs=None, anchors=None, style_line=""):
    """Финальный промпт кадра: стиль → план/угол/объектив → содержание → расстановка героев → предметы → место → свет/время/настроение
    → описания героев (и подсказка про референсы) → запрет текста."""
    scene, props, locs, anchors = scene or {}, props or {}, locs or {}, anchors or {}
    head = []
    if style_line:
        head.append(f"Style: {style_line}")
    if scene.get("shot") in SHOT_WORDS:
        head.append(SHOT_WORDS[scene["shot"]])
        if scene.get("angle") in ANGLE_WORDS and scene["shot"] not in ("top", "pov"):
            head.append(ANGLE_WORDS[scene["angle"]])
        if scene.get("lens") in LENSES:
            head.append(f"{scene['lens']}mm lens")
    p = (", ".join(head) + ". " if head else "") + prompt.rstrip()
    pos = scene.get("positions") or {}
    if len(pos) >= 2:
        p += " " + ", ".join(f"{n} on the {side}" for n, side in pos.items() if side in ("left", "right")) + " of the frame."
    gaze = _one(scene.get("gaze"))
    if gaze:
        gaze = (anchors.get("__latin__") or {}).get(gaze, gaze)
        if not re.search(r"[А-Яа-яЁё]", gaze):
            p += f" Gaze: {gaze}."
    pdesc = [props[n] for n in (scene.get("props") or []) if n in props]
    if pdesc:
        p += " Props (must look exactly like this): " + " ".join(pdesc)
    loc = _one(scene.get("location"))
    if loc in locs:
        p += " Setting: " + locs[loc]
    light, tod, mood = _one(scene.get("light")), _one(scene.get("time")), _one(scene.get("mood"))
    tail = [x for x in (light, None if tod in ("", "indoor") else tod, mood) if x]
    if tail:
        p += " Lighting and mood: " + ", ".join(str(x) for x in tail) + "."
    descs = [chars[n] + (f" Key features: {anchors[n]}." if anchors.get(n) else "") for n in names if n in chars]
    if descs:
        p += " Character reference (must match exactly): " + " ".join(descs)
        if use_refs:
            p += (" The attached reference image(s) show exactly how the character(s) look — keep the same face, colors, markings "
                  "and clothing. Use the reference ONLY for the character's appearance: the composition, pose, camera angle, "
                  "framing, background and lighting must follow this prompt, never copy the reference picture itself.")
        p += (" Everyone and everything named in this prompt is in the frame; do not add any extra people or animals "
              "that are not named here.")
    return p + " " + NO_TEXT


def direct_scenes(scenes, latin, owners=None):
    """Правки раскадровки кодом, потому что модель их соблюдает не всегда:
    - два соседних кадра не могут иметь одинаковые план+объектив;
    - ось 180°: та же пара героев в соседних сценах стоит по тем же сторонам;
    - предмет, который был у героя в прошлой сцене, переносится в следующую с тем же героем, если модель список не заполнила."""
    prev = None
    for s in scenes:
        for k in ("location", "shot", "angle", "camera", "light", "time", "mood", "gaze"):
            s[k] = _one(s.get(k))  # в кэше или ответе модели поле могло прийти списком
        chars_raw = s.get("characters")
        s["characters"] = [c for c in chars_raw if isinstance(c, str)] if isinstance(chars_raw, list) else []
        s["shot"] = s.get("shot") if s.get("shot") in SHOT_WORDS else "medium"
        s["angle"] = s.get("angle") if s.get("angle") in ANGLE_WORDS else "eye"
        try:
            s["lens"] = int(s.get("lens")) if int(s.get("lens")) in LENSES else 50
        except (TypeError, ValueError):
            s["lens"] = 50
        s["camera"] = s.get("camera") if s.get("camera") in CAMERA_WORDS else "static"
        pos = s.get("positions") if isinstance(s.get("positions"), dict) else {}
        s["positions"] = {k: v for k, v in pos.items() if v in ("left", "right")}
        s["props"] = [x for x in (s.get("props") if isinstance(s.get("props"), list) else []) if isinstance(x, str)]
        if prev is not None:
            if (s["shot"], s["lens"]) == (prev["shot"], prev["lens"]):
                order = ["wide", "medium", "close", "detail"]
                s["shot"] = order[(order.index(s["shot"]) + 1) % len(order)] if s["shot"] in order else "medium"
                s["lens"] = LENSES[(LENSES.index(s["lens"]) + 1) % len(LENSES)]
            same_pair = set(s.get("characters") or []) == set(prev.get("characters") or []) and len(s.get("characters") or []) >= 2
            if same_pair and prev["positions"]:
                s["positions"] = dict(prev["positions"])
            if not s["props"] and prev["props"]:
                carried = set(prev.get("characters") or []) & set(s.get("characters") or [])
                if carried:
                    s["props"] = [p for p in prev["props"] if not owners or not owners.get(p) or set(owners[p]) & carried]
        prev = s
    return scenes


def build_prompts(llm: LLM, style, scenes, job_dir, progress, use_refs, batch=25):
    """Промпты пишутся пачками и сохраняются после каждой: при сбое на середине готовое не пропадает,
    а при повторном запуске дописываются только недостающие. Переключение «скорость/качество» промпты не сбрасывает —
    описания героев и подсказка про референсы добавляются в compose_prompt без обращения к модели."""
    out = os.path.join(job_dir, "scenes.json")
    style_text = json.dumps({k: style.get(k, "") for k in ("summary", "style", "characters", "locations", "avoid")}, ensure_ascii=False)
    chars = {c["name"]: c["description"] for c in (style.get("characters") or []) if c.get("name") and c.get("description")}
    latin = {c["name"]: c.get("latin", "") for c in (style.get("characters") or []) if c.get("name")}
    anchors = {c["name"]: c["anchors"] for c in (style.get("characters") or []) if c.get("name") and c.get("anchors")}
    props = {p["name"]: p["description"] for p in (style.get("props") or []) if p.get("name") and p.get("description")}
    locs = {l["name"]: l["description"] for l in (style.get("locations") or []) if l.get("name") and l.get("description")}
    owners = {p["name"]: p.get("owners") or [] for p in (style.get("props") or []) if p.get("name")}
    # русские названия героев и предметов → латинские имена (для поля gaze)
    anchors["__latin__"] = {**{c["name"]: c.get("latin", "") for c in (style.get("characters") or []) if c.get("name") and c.get("latin")},
                            **{p["name"]: p.get("latin", "") for p in (style.get("props") or []) if p.get("name") and p.get("latin")}}
    sk = style.get("style_key")
    style_line = style_line_of(style)

    def detect(names, raw):
        """LLM мог забыть заполнить characters — добираем по латинским именам в промпте."""
        found = [n for n in (names if isinstance(names, list) else []) if isinstance(n, str) and n in chars]
        low = raw.lower()
        for n, l in latin.items():
            if l and len(l) >= 3 and l.lower() in low and n not in found:
                found.append(n)
        return found

    def finish(s):
        s["characters"] = detect(s.get("characters") or [], s.get("raw_prompt", ""))
        s["style_line"] = style_line
        s["prompt"] = compose_prompt(s["raw_prompt"], s["characters"], chars, use_refs, scene=s, props=props, locs=locs, anchors=anchors, style_line=style_line)
        s["style_key"] = sk
        s["use_refs"] = use_refs
        s["schema"] = PROMPT_SCHEMA

    todo = [s for s in scenes if s.get("placeholder") or not (s.get("raw_prompt") and s.get("style_key") == sk and s.get("schema") == PROMPT_SCHEMA)]
    if not todo:
        direct_scenes(scenes, latin, owners)
        for s in scenes:
            finish(s)
        write_json(out, scenes)
        progress("prompts", len(scenes), len(scenes), "промпты сцен уже есть")
        return scenes

    chunks = [todo[b:b + batch] for b in range(0, len(todo), batch)]
    done_lock, done_n, ok_chunks = threading.Lock(), [len(scenes) - len(todo)], [0]
    progress("prompts", done_n[0], len(scenes), "LLM пишет промпты сцен" + (" (дописываю недостающие)" if done_n[0] else ""))

    def do_chunk(chunk):
        check_cancel()
        listing = "\n".join(f"{s['index']}. [{s['duration']:.1f} c] {s['text']}" for s in chunk)
        for s in chunk:
            s.pop("prompt", None)
            s.pop("raw_prompt", None)
        for attempt in range(3):
            try:
                resp = llm.chat_json(SCENES_SYSTEM, f"Библия стиля:\n{style_text}\n\nСцены:\n{listing}", max_tokens=520 * len(chunk) + 500)
            except Cancelled:
                raise
            except Exception as e:  # пачка не удалась — не роняем весь ролик, ниже подставим простые промпты
                log(f"промпты сцен {chunk[0]['index'] + 1}-{chunk[-1]['index'] + 1}: попытка {attempt + 1}/3 не удалась: {str(e)[:150]}")
                continue
            got = {int(x["index"]): x for x in resp.get("scenes", []) if x.get("prompt")}
            for s in chunk:
                if s["index"] in got:
                    g = got[s["index"]]
                    s["raw_prompt"] = g["prompt"].strip()
                    s.pop("placeholder", None)
                    s["characters"] = g.get("characters") or []
                    for k in ("location", "props", "shot", "angle", "lens", "camera", "light", "time", "mood", "gaze", "positions"):
                        s[k] = g.get(k)
                    for k in ("location", "shot", "angle", "camera", "light", "time", "mood", "gaze"):
                        s[k] = _one(s.get(k))  # модель иногда отдаёт список вместо строки: «unhashable type: 'list'» ронял весь ролик
                    s["motion"] = (_one(g.get("motion")) or CAMERA_WORDS.get(s.get("camera"), "slow gentle camera movement")).strip()
                    finish(s)
            if all(s.get("prompt") for s in chunk):
                ok_chunks[0] += 1
                break
        for s in chunk:
            if not s.get("prompt"):
                s["characters"] = []
                s["raw_prompt"] = f"{style.get('style', '')}. Wide shot illustrating: {s['text']}."
                s["motion"] = "slow gentle camera movement"
                s["placeholder"] = True  # модель не ответила: при следующем запуске эта сцена переспрашивается, а не остаётся навсегда
                finish(s)
        with done_lock:
            done_n[0] += len(chunk)
            write_json(out, scenes)  # сохраняем после каждой пачки
            progress("prompts", done_n[0], len(scenes), "LLM пишет промпты сцен")

    with cf.ThreadPoolExecutor(max_workers=3) as ex:  # три батча одновременно — в 3 раза быстрее на длинных роликах
        list(ex.map(do_chunk, chunks))
    direct_scenes(scenes, latin, owners)  # разнообразие планов, ось 180°, перенос реквизита — после всех пачек, по соседям
    for s in scenes:
        if s.get("raw_prompt"):
            finish(s)
    if chunks and not ok_chunks[0]:
        for s in todo:  # ни одна пачка не получилась — это не «плохие промпты», а неработающая модель: не сохраняем заглушки
            for k in ("prompt", "raw_prompt", "style_key"):
                s.pop(k, None)
        write_json(out, scenes)
        raise RuntimeError("Языковая модель не ответила ни на одну пачку сцен — проверьте ключ и лимит текстов fast-gen")
    write_json(out, scenes)
    progress("prompts", len(scenes), len(scenes), "готово")
    return scenes


# ============ шаг 4: лимиты и генераторы ============

class RateGate:
    """fast-gen: не больше N одновременных и не больше лимита кредитов в час.
    Сервер считает лимит скользящим окном, а в /usage часто отдаёт null — нашему счётчику верить нельзя.
    Поэтому после ответа «лимит исчерпан» все потоки останавливаются, через PROBE_WAIT секунд идёт ОДИН пробный запрос,
    и только когда он прошёл, остальные продолжают. Раньше десять потоков долбили сервер каждую минуту,
    сжигали попытки и сцены помечались «НЕ УДАЛОСЬ» (потом копировались из соседних — одинаковые кадры)."""
    PROBE_WAIT = 90

    def __init__(self, api: FastGen, kind="image"):
        self.api, self.kind = api, kind
        self.lock = threading.Lock()
        self.blocked_until = 0.0
        self.probe = None          # поток, которому разрешён пробный запрос
        self.after_block = False   # блокировка кончилась, пробы ещё не было
        self.said_at = 0.0         # чтобы десять потоков не писали одно и то же в журнал каждые 10 секунд
        # свой подсчёт кредитов — скользящее окно в час, как у сервера. Раньше счётчик копился с начала задания
        # и на длинном ролике «упирался в лимит» после 2000 кредитов, хотя часы давно сменились
        self.spent = collections.deque()
        self.window_end = 0.0      # когда у сервера начнётся новый час (window_start + 3600), если сервер это сообщает
        self.busy = False          # последний отказ — «сервис занят», а не «кредиты кончились»
        self.refresh()
        self.sem = threading.Semaphore(self.threads)

    def refresh(self):
        u = self.api.usage()
        lim = u.get("account_limits", {})
        hourly = u.get("current_usage", {}).get("hourly_usage") or {}
        self.capabilities = u.get("capabilities") or {}
        if self.kind == "image":
            self.threads = max(1, min(10, int(lim.get("img_generation_threads_allowed") or 1)))
            self.hour_limit = int(lim.get("img_gen_per_hour_limit") or 0)
            used = hourly.get("image_generation")
        else:
            self.threads = max(1, min(10, int(lim.get("video_generation_threads_allowed") or 1)))
            self.hour_limit = int(lim.get("video_gen_per_hour_limit") or 0)
            used = hourly.get("video_generation")
        start = None
        if isinstance(used, dict):  # fast-gen отдаёт {"current_usage": N, "window_start": …} — час у сервера фиксированный
            start = used.get("window_start")
            used = used.get("current_usage") or 0
        used = used or 0
        now = time.time()
        try:
            start = float(start) if start else None
        except (TypeError, ValueError):
            start = None
        if start and start > now - 3600:
            self.window_end = start + 3600
        else:
            if start:  # час сервера уже кончился — это расход прошлого часа, в новом ещё ничего не потрачено
                used = 0
            start, self.window_end = None, 0.0
        if isinstance(used, (int, float)):
            # сервер сказал точно — верим ему; запись «стареет» тогда же, когда у сервера кончается час
            self.spent = collections.deque([(start or now, int(used))]) if used > 0 else collections.deque()
        self.server_used = int(used) if isinstance(used, (int, float)) else None
        self.checked_at = now

    @property
    def used(self):
        now = time.time()
        while self.spent and now - self.spent[0][0] > 3600:
            self.spent.popleft()
        return max(0, sum(c for _, c in self.spent))

    def _say(self, progress, msg):
        now = time.time()
        if now - self.said_at > 45:
            self.said_at = now
            log(msg)
            progress("images" if self.kind == "image" else "videos", 0, 0, msg)

    def acquire(self, credits, progress):
        me = threading.current_thread()
        while True:
            check_cancel()
            with self.lock:
                now = time.time()
                if now >= self.blocked_until and self.probe in (None, me):
                    if self.after_block:
                        self.after_block = False
                        self.probe = me  # первый после паузы идёт один, остальные ждут его результата
                        return
                    if self.hour_limit == 0 or self.used + credits <= self.hour_limit:
                        self.spent.append((now, credits))
                        return
                waiting_server = now < self.blocked_until or self.probe is not None
            if waiting_server:
                if self.busy:
                    self._say(progress, "fast-gen занят: сейчас не принимает новые генерации, кредиты есть — жду и продолжу автоматически")
                    set_wait("fastgen_busy", self.blocked_until if now < self.blocked_until else None)
                else:
                    left = int((self.blocked_until - now) // 60) if now < self.blocked_until else 0
                    self._say(progress, "fast-gen: часовой лимит кредитов исчерпан — жду новый час у сервера"
                                        + (f" (~{left} мин)" if left else "") + ", продолжу автоматически")
                    set_wait("fastgen", self.blocked_until if now < self.blocked_until else None)
                check_cancel()
                time.sleep(1)  # раз в секунду: на смене часа проба уходит вовремя, а не с опозданием до 10 с
            else:
                self._wait_minute(progress, credits)

    def request_done(self, ok, credits):
        """Запрос завершился не ответом «лимит». Проба прошла — окно открыто, пускаем остальных."""
        with self.lock:
            if ok:
                clear_wait("fastgen")
            if self.probe is threading.current_thread():
                self.probe = None
                if ok:
                    self.busy = False
                    self.spent = collections.deque([(time.time(), credits)])  # сервер снова принимает; точного остатка не знаем — следующий 429 поправит
            if not ok:
                self.spent.append((time.time(), -credits))  # кредиты не списались

    def release(self, credits):
        """Генерация не удалась — кредиты не списаны, возвращаем в счётчик."""
        self.request_done(False, credits)

    def _wait_minute(self, progress, credits=0):
        self._say(progress, f"fast-gen: по моему подсчёту лимит {self.hour_limit} кредитов/час почти выбран, жду минуту и сверяюсь с сервером (продолжу автоматически)")
        set_wait("fastgen", time.time() + 60)
        for _ in range(60):
            check_cancel()
            time.sleep(1)
        with self.lock:
            if time.time() - self.checked_at > 55:
                try:
                    self.refresh()  # сервер сам скажет, сколько осталось в текущем часе
                except Exception:
                    pass
            now = time.time()
            full = self.hour_limit and self.server_used is not None and self.server_used + credits > self.hour_limit
            in_grace = 0 <= now - getattr(self, "reset_at", 0.0) < self.RESET_GRACE
            if full and in_grace:  # новый час уже наступил, сервер ещё не обновил — короткая пауза и проба
                self.blocked_until = now + self.RESET_RETRY
                self.after_block = True
            elif full and self.hour_end(now) > now + 60:
                # сервер подтвердил: кредиты часа выбраны, и сказал, когда начнётся новый час — ждём ровно до него
                # (окно показывает настоящий обратный отсчёт, а не «минуту» по кругу); потом один пробный запрос
                self.blocked_until = self.hour_end(now) + 2
                self.reset_at = self.blocked_until
                self.after_block = True
                self.busy = False
                log(f"fast-gen: лимит {self.hour_limit} кредитов/час выбран ({self.server_used}), новый час у сервера через "
                    f"{int((self.blocked_until - now) // 60)} мин — жду до него")

    BUSY_WAIT = 5  # «занят» (кредиты есть, слотов нет) — стучимся часто
    RESET_RETRY = 5        # после смены часа сервер может обновить кредиты не сразу — пробуем каждые 5 секунд
    RESET_GRACE = 15 * 60  # столько после ожидаемой смены часа повторяем часто, а не ждём следующий час

    def hour_end(self, now):
        """Когда у fast-gen начнутся новые кредиты. Час у них по часам (11:00–12:00, 12:00–13:00): берём начало часа
        от сервера, а если он его не прислал — ближайший ровный час."""
        if self.window_end > now:
            return self.window_end
        return (math.floor(now / 3600) + 1) * 3600

    def server_limit_hit(self, progress):
        """Сервер отказал («лимит», «slots full», «too many»…). Сначала спрашиваем у него, сколько потрачено на самом деле:
        кредиты есть — это «занят», короткая пауза; кредитов нет — ждём ровно до нового часа у сервера.
        Потом идёт ОДИН пробный запрос, остальные ждут его результата."""
        with self.lock:
            now = time.time()
            if now - self.checked_at > 15:
                try:
                    self.refresh()
                except Exception:
                    pass
            room = self.hour_limit == 0 or (self.server_used is not None and self.server_used < self.hour_limit)
            reset_at = getattr(self, "reset_at", 0.0)
            if room:
                self.busy = True
                until = now + self.BUSY_WAIT
            elif reset_at and 0 <= now - reset_at < self.RESET_GRACE:
                self.busy = False  # новый час уже должен был начаться, а сервер ещё не обновил кредиты — стучимся часто
                until = now + self.RESET_RETRY
            else:
                self.busy = False
                until = self.hour_end(now) + 2
                until = min(max(until, now + 5), now + 3600)
                self.reset_at = until
                if self.hour_limit and self.used < self.hour_limit:
                    self.spent.append((now, self.hour_limit - self.used))
            quiet_busy = room and now - getattr(self, "busy_logged", 0.0) < 60  # «занят» каждые 5 с — в журнал раз в минуту
            if room and not quiet_busy:
                self.busy_logged = now
            if (room and not quiet_busy) or (not room and until - now > self.RESET_RETRY):  # частые повторы в журнал не пишем
                log(("fast-gen занят (кредиты есть: " + f"{self.server_used}/{self.hour_limit}" + f"), пауза {self.BUSY_WAIT} с") if room
                    else f"fast-gen: лимит {self.hour_limit} кредитов/час выбран, жду новый час у сервера ({int(until - now)} с)")
            self.blocked_until = max(self.blocked_until, until) if not room else until
            self.probe = None
            self.after_block = True


class NonStopGate:
    def __init__(self, api: NonStop):
        self.api = api
        self.lock = threading.Lock()
        info = api.account_info()
        self.threads = max(1, min(24, int(info.get("concurrent_tasks") or 4)))
        self.plan = info.get("plan")
        self.sem = threading.Semaphore(self.threads)
        self.exhausted = False
        self.refresh()

    def refresh(self):
        try:
            u = self.api.usage()
            rem = u.get("image_remaining")
            self.exhausted = rem is not None and int(rem) <= 0
        except Exception:
            pass

    def available(self):
        with self.lock:
            return not self.exhausted


def is_rate_limited(err_text):
    t = (err_text or "").lower()
    return ("429" in t or ("rate" in t and "limit" in t) or "quota" in t or "too many" in t or "slots full" in t
            or "limit_exceeded" in t or "hour_limit" in t or "per_hour" in t or "лимит" in t or "credits" in t and "exceed" in t)


LAST_RESORT_CHAIN = [("gemini_nano_banana_2_image_generate", 1), ("nano_banana_2_image_generate", 1), ("openai_image_generate", 1)]


LAST_PORTRAIT_MODEL = ""  # чем нарисован последний портрет героя
LAST_IMG_ERR = {}  # последняя причина отказа сервиса картинок: сообщение при неудаче портрета


def gen_fastgen_image(api, gate, scene, out_path, progress, refs, chain=None):
    """refs: список путей к референсам героев (может быть пустым). chain — принудительная цепочка моделей."""
    prompt = scene["prompt"]
    chain = chain or (IMAGE_CHAINS_REFS if refs else IMAGE_CHAINS)[FASTGEN_QUALITY]
    if HD_IMAGES:  # увеличение 2x умеет только Nano Banana через Flow — дешёвый канал Gemini пропускаем
        chain = [(o, n) for o, n in chain if o != "gemini_nano_banana_2_image_generate"] or chain
    if FG_IMAGE_MODEL:  # выбранная модель — первой; если не отдаст картинку, дальше обычная цепочка
        chain = [(FG_IMAGE_MODEL, 3)] + [(o, n) for o, n in chain if o != FG_IMAGE_MODEL]
    inputs = [{"name": os.path.basename(p), "filename": os.path.basename(p), "input": file_to_data_uri(upload_copy(p))} for p in refs]
    started = time.time()
    for op, tries in chain:
        t = 0
        while t < tries:
            check_cancel()
            credits = image_credits(op)
            gate.acquire(credits, progress)
            err, st = None, None
            with gate.sem:
                payload = {"operation": op, "prompt": prompt, "aspect_ratio": "16:9"}
                if HD_IMAGES and op in HD_OPS:
                    payload["generation_config"] = {"upscale": {"type": "2x"}}
                if inputs:
                    payload["inputs"] = inputs
                try:
                    st = api.run(payload, poll=2, max_wait=600)
                except Exception as e:
                    err = str(e)
                if st is not None:
                    if st.get("status") == "succeeded" and st.get("results"):
                        try:
                            api.download_result(st["results"][0], out_path + ".part")
                            os.replace(out_path + ".part", out_path)
                            gate.request_done(True, credits)
                            return "fastgen:" + op
                        except Exception as e:
                            err = f"не скачалась картинка: {e}"
                    else:
                        err = f"{st.get('error_code')} {str(st.get('error'))}"
            log(f"сцена {scene['index']}: fast-gen {op} попытка {t + 1}/{tries} не удалась: {err[:200]}")
            LAST_IMG_ERR["fastgen"] = f"{op}: {' '.join(str(err).split())[:200]}"
            if is_rate_limited(err):
                gate.server_limit_hit(progress)
                if time.time() - started < MAX_LIMIT_WAIT:
                    continue  # ждём окно лимита, попытка не сгорает
            else:
                gate.request_done(False, credits)
            low = err.lower()
            if inputs and ("reference" in low or "invalid_argument" in low or "invalid_request" in low):
                inputs = []  # сервер не принял портреты героев — та же модель, но без них
                log(f"сцена {scene['index']}: повторяю без референсов")
                continue
            t += 1
            time.sleep(5)
    return None


def gen_nonstop_image(api, gate, scene, out_path, progress, refs):
    if not gate.available():
        log(f"сцена {scene['index']}: veononstop — суточный лимит картинок исчерпан, пропускаю")
        return None
    prompt = scene["prompt"]
    ref_objs = [{"name": os.path.splitext(os.path.basename(p))[0], "image_base64": file_to_data_uri(upload_copy(p)).split(",", 1)[1],
                 "mime_type": "image/png"} for p in refs]
    for model_key, tries in NONSTOP_CHAINS[FASTGEN_QUALITY]:
        for t in range(tries):
            check_cancel()
            with gate.sem:
                try:
                    api.generate_image(prompt, out_path + ".part", model_key=model_key, aspect_ratio="16:9", max_wait=1500,
                                       reference_images=ref_objs or None, use_all_ref_images=bool(ref_objs))
                    os.replace(out_path + ".part", out_path)
                    return "nonstop:" + NONSTOP_MODELS.get(model_key, model_key)
                except Exception as e:
                    msg = str(e)
                    log(f"сцена {scene['index']}: veononstop {NONSTOP_MODELS.get(model_key, model_key)} попытка {t + 1}/{tries} не удалась: {msg[:200]}")
                    if "401" in msg:
                        return None
                    if is_rate_limited(msg):
                        time.sleep(30)
                    if "limit" in msg.lower() and "daily" in msg.lower():
                        gate.refresh()
                        return None
    return None


class YouGenGate:
    """yougen: N одновременных задач и дневная квота картинок/видео."""

    def __init__(self, api: YouGen):
        self.api = api
        self.lock = threading.Lock()
        self.threads = 4
        self.exhausted = False
        self.usage = {}
        self.refresh()
        self.sem = threading.Semaphore(self.threads)

    def refresh(self):
        try:
            u = self.api.usage()
            self.usage = u
            for k in ("concurrency", "max_concurrent", "concurrent", "image_concurrent", "threads"):
                v = u.get(k)
                if isinstance(v, dict):
                    v = v.get("image") or v.get("max")
                if isinstance(v, (int, float)) and v > 0:
                    self.threads = max(1, min(16, int(v)))
                    break
            img = u.get("image") if isinstance(u.get("image"), dict) else None
            rem = (img or {}).get("remaining", u.get("image_remaining"))
            self.exhausted = rem is not None and int(rem) <= 0
        except Exception as e:
            log(f"yougen: не удалось прочитать лимиты: {e}")

    def available(self):
        with self.lock:
            return not self.exhausted


def gen_yougen_image(api, gate, scene, out_path, progress, refs):
    if not gate.available():
        log(f"сцена {scene['index']}: yougen — дневная квота картинок исчерпана, пропускаю")
        return None
    prompt = scene["prompt"]
    inputs = [file_to_data_uri(upload_copy(p)) for p in refs] or None
    for model, tries in YOUGEN_CHAINS[FASTGEN_QUALITY]:
        for t in range(tries):
            check_cancel()
            with gate.sem:
                try:
                    api.generate_image(prompt, out_path + ".part", model=model, aspect_ratio="16:9", inputs=inputs, max_wait=900)
                    os.replace(out_path + ".part", out_path)
                    return "yougen:" + YOUGEN_MODELS.get(model, model)
                except Exception as e:
                    msg = str(e)
                    log(f"сцена {scene['index']}: yougen {YOUGEN_MODELS.get(model, model)} попытка {t + 1}/{tries} не удалась: {msg[:200]}")
                    if msg.startswith("401") or msg.startswith("403"):
                        return None
                    if msg.startswith("429"):
                        gate.refresh()
                        with gate.lock:
                            gate.exhausted = True
                        return None
                    time.sleep(5)
    return None


def gen_yougen_video(api, gate, scene, img_path, out_path, progress):
    prompt = video_prompt(scene)
    for t in range(2):
        check_cancel()
        with gate.sem:
            try:
                api.generate_video_from_image(prompt, img_path, out_path + ".part.mp4", model="veo-3.1-fast", aspect_ratio="16:9", max_wait=1800)
                os.replace(out_path + ".part.mp4", out_path)
                return "yougen:veo-3.1-fast"
            except Exception as e:
                msg = str(e)
                log(f"сцена {scene['index']}: yougen видео попытка {t + 1}/2: {msg[:200]}")
                if msg[:3] in ("401", "403", "429"):
                    return None
                time.sleep(5)
    return None


class RoyalGate:
    """RoyalTechno: не больше recommended_max_in_flight задач одновременно."""

    def __init__(self, api: RoyalTechno):
        self.api = api
        self.lock = threading.Lock()
        a = api.account()
        lim = a.get("limits") or {}
        self.threads = max(1, min(20, int(lim.get("recommended_max_in_flight") or 4)))
        self.balance = a.get("balance_usd", "")
        self.sem = threading.Semaphore(self.threads)
        self.exhausted = False

    def available(self):
        with self.lock:
            return not self.exhausted


def gen_royal_image(api, gate, scene, out_path, progress, refs):
    if not gate.available():
        log(f"сцена {scene['index']}: royaltechno — баланс или квота исчерпаны, пропускаю")
        return None
    prompt = scene["prompt"]
    for model, tries in ROYAL_CHAINS[FASTGEN_QUALITY]:
        for t in range(tries):
            check_cancel()
            with gate.sem:
                try:
                    api.generate_image(prompt, out_path + ".part", model=model, reference_paths=refs or None, max_wait=900,
                                       resolution="2k" if HD_IMAGES and "nano-banana" in model else None)
                    os.replace(out_path + ".part", out_path)
                    return "royal:" + ROYAL_MODELS.get(model, model)
                except RoyalError as e:
                    log(f"сцена {scene['index']}: royaltechno {ROYAL_MODELS.get(model, model)} попытка {t + 1}/{tries}: {e}")
                    if e.status in (401, 403):
                        return None
                    if e.status == 402 or e.code in ("insufficient_credits", "daily_limit_reached"):
                        with gate.lock:
                            gate.exhausted = True
                        return None
                    if e.status == 400:
                        break  # с этой моделью запрос не проходит — пробуем следующую
                    time.sleep(5)
                except Exception as e:
                    log(f"сцена {scene['index']}: royaltechno ошибка: {str(e)[:200]}")
                    time.sleep(5)
    return None


def gen_royal_video(api, gate, scene, img_path, out_path, progress):
    prompt = video_prompt(scene)
    for t in range(2):
        check_cancel()
        with gate.sem:
            try:
                api.generate_video_from_image(prompt, img_path, out_path + ".part.mp4", max_wait=2400)
                os.replace(out_path + ".part.mp4", out_path)
                return "royal:veo-3.1"
            except RoyalError as e:
                log(f"сцена {scene['index']}: royaltechno видео попытка {t + 1}/2: {e}")
                if e.status in (400, 401, 402, 403):
                    return None
                time.sleep(10)
            except Exception as e:
                log(f"сцена {scene['index']}: royaltechno видео ошибка: {str(e)[:200]}")
                time.sleep(10)
    return None


class GoogleGate:
    """Google Gemini API: лимиты зависят от тарифа; держим 4 картинки и 2 видео одновременно, на 429 ждём."""

    def __init__(self, api):
        self.api = api
        self.lock = threading.Lock()
        self.threads = 4
        self.sem = threading.Semaphore(self.threads)
        self.vsem = threading.Semaphore(2)
        self.exhausted = False
        api.models()  # проверка ключа

    def available(self):
        with self.lock:
            return not self.exhausted


def gen_google_image(api, gate, scene, out_path, progress, refs):
    if not gate.available():
        log(f"сцена {scene['index']}: Google — ключ отклонён или квота исчерпана, пропускаю")
        return None
    chain = (GOOGLE_CHAINS_REFS if refs else GOOGLE_CHAINS)[FASTGEN_QUALITY]
    for kind, tries in chain:
        for t in range(tries):
            check_cancel()
            with gate.sem:
                try:
                    model = api.generate_image(scene["prompt"], out_path + ".part", kind=kind, reference_paths=refs or None)
                    os.replace(out_path + ".part", out_path)
                    return "google:" + model
                except GoogleError as e:
                    log(f"сцена {scene['index']}: Google {kind} попытка {t + 1}/{tries}: {e}")
                    if e.status in (401, 403):
                        with gate.lock:
                            gate.exhausted = True
                        return None
                    if e.status in (400, 404, 422):
                        break  # эта модель не подходит — следующая
                    time.sleep(5)
                except Exception as e:
                    log(f"сцена {scene['index']}: Google ошибка: {str(e)[:200]}")
                    time.sleep(5)
    return None


def gen_google_video(api, gate, scene, img_path, out_path, progress):
    prompt = video_prompt(scene)
    for t in range(2):
        check_cancel()
        with gate.vsem:
            try:
                model = api.generate_video_from_image(prompt, img_path, out_path + ".part.mp4", max_wait=1800)
                os.replace(out_path + ".part.mp4", out_path)
                return "google:" + model
            except GoogleError as e:
                log(f"сцена {scene['index']}: Google видео попытка {t + 1}/2: {e}")
                if e.status in (400, 401, 403, 404, 422):
                    return None
                time.sleep(15)
            except Exception as e:
                log(f"сцена {scene['index']}: Google видео ошибка: {str(e)[:200]}")
                time.sleep(15)
    return None


class SliderGate:
    def __init__(self, api: SecretSlider):
        self.api = api
        self.lock = threading.Lock()
        self.exhausted = False
        self.threads = 4
        self.credits = None
        try:
            b = api.balance()
            self.credits = b.get("api_credits")
            self.exhausted = self.credits is not None and int(self.credits) <= 0
            self.threads = max(1, min(8, int(b.get("rate_limit_per_minute") or 8) // 2))
        except Exception as e:
            log(f"secretslider: не удалось прочитать баланс: {e}")
        self.sem = threading.Semaphore(self.threads)

    def available(self):
        with self.lock:
            return not self.exhausted


def gen_slider_image(api, gate, scene, out_path, progress, refs):
    """Поштучно слайдер не используем (одна активная задача на ключ) — только пакетом, см. slider_batch."""
    return None


def slider_batch(ctx, scenes, img_dir, progress):
    """Сцены слайдера уходят пакетами (до 100 промптов); если ключей несколько — по пакету на каждый ключ параллельно.
    Возвращает множество индексов сцен, которые удались."""
    units = [(a, g) for a, g in ctx.get("sliders", []) if g.available()]
    if not units or not scenes:
        return set()
    done, lock = set(), threading.Lock()

    def run(api, gate, part):
        for k in range(0, len(part), 100):
            chunk = part[k:k + 100]
            check_cancel()
            paths = [os.path.join(img_dir, f"{s['index']:04d}.png") for s in chunk]
            progress("images", 0, 0, f"secretslider: отправляю пакет из {len(chunk)} сцен")
            try:
                got = api.generate_batch([s["prompt"] for s in chunk], [p + ".part" for p in paths],
                                         progress=lambda m: progress("images", 0, 0, m), log=log)
            except SliderError as e:
                log(f"secretslider пакет: {e}")
                if e.status == 402:
                    with gate.lock:
                        gate.exhausted = True
                return
            except Exception as e:
                log(f"secretslider пакет: {str(e)[:200]}")
                return
            for s, p, g in zip(chunk, paths, got):
                if g:
                    os.replace(g, p)
                    with lock:
                        done.add(s["index"])

    parts = [scenes[n::len(units)] for n in range(len(units))]
    with cf.ThreadPoolExecutor(max_workers=len(units)) as ex:
        list(ex.map(lambda a: run(a[0][0], a[0][1], a[1]), zip(units, parts)))
    return done

# ---- герои из карточек чата: портрет → референс в каждом кадре, где в промпте есть имя ----

HERO_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
HERO_REF_TEXT = (" The attached reference image(s) show exactly how the character(s) {names} look — keep the same face, colors, markings "
                 "and clothing. Use the reference ONLY for the character's appearance: the composition, pose, camera angle, "
                 "framing, background and lighting must follow this prompt, never copy the reference picture itself.")
HERO_MAX_REFS = 3


def hero_dir():
    d = os.path.join(data_dir(), "heroes")
    os.makedirs(d, exist_ok=True)
    return d


def hero_file(h):
    """Файл портрета героя: путь из настроек, а если запись пропала (две параллельные записи настроек), — готовый heroes/ИМЯ.png."""
    f = (h or {}).get("file") or ""
    if f and os.path.isfile(f):
        return f
    c = os.path.join(hero_dir(), str((h or {}).get("name") or "") + ".png")
    return c if (h or {}).get("name") and os.path.isfile(c) else ""


def hero_cards(text):
    """Карточки из чата → [{"name", "desc", "portrait"}]. Формат: HERO: NAME / DESCRIPTION: … / PORTRAIT: … (или none)."""
    out, cur, key = [], None, None
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        m = re.match(r"^\s*(HERO|DESCRIPTION|PORTRAIT)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            key = m.group(1).upper()
            val = m.group(2).strip()
            if key == "HERO":
                cur = {"name": val.strip(" *`\"'«»").replace(" ", "_"), "desc": "", "portrait": ""}
                out.append(cur)
            elif cur is not None:
                cur["desc" if key == "DESCRIPTION" else "portrait"] = val
            continue
        if cur is not None and key in ("DESCRIPTION", "PORTRAIT") and line.strip() and not line.strip().startswith("```"):
            k = "desc" if key == "DESCRIPTION" else "portrait"
            cur[k] = (cur[k] + " " + line.strip()).strip()
    res = []
    for c in out:
        if c["portrait"].lower().strip(" .") in ("none", "нет", "-", ""):
            c["portrait"] = ""
        if HERO_NAME_OK.match(c["name"]):
            res.append(c)
    return res


HERO_FIND_SYSTEM = """Ты художник по персонажам. Дан список слов-имён из промптов для картинок и примеры промптов с каждым. Выбери тех, кто является ПЕРСОНАЖЕМ (человек или животное-герой) и появляется в кадрах. Места, предметы, марки, технические слова и надписи пропусти.
Для каждого персонажа составь карточку на английском по тому, что сказано в промптах; чего не хватает (возраст, рост, лицо, волосы, одежда) — придумай один раз правдоподобно для эпохи и места. У разных персонажей лица, волосы и одежда должны заметно отличаться.
name — слово из списка точно так, как дано. desc — «NAME: 45-year-old …»: возраст, лицо, кожа, телосложение, волосы, глаза, постоянная одежда и приметы, одним предложением. portrait — запрос на портрет: «Waist-up portrait of NAME, …», спокойное лицо, ровный свет, светлый фон, та же одежда; стиль картинки такой же, как в промптах.
Верни только JSON: {"heroes":[{"name":"","desc":"","portrait":""}]}."""


def hero_candidates(prompts, min_frames=3, limit=24):
    """Слова, похожие на имена героев: заглавными (ROSARIO, DON_EVARISTO); нет таких — имена с большой буквы не в начале фразы. → [(имя, [номера кадров])]."""
    up = "A-ZÁÉÍÓÚÑÜÄÖŁŚŻŹĆŃĘĄ"
    def scan(rx, group=0):
        got = {}
        for i, t in enumerate(prompts):
            for m in {m.group(group) for m in re.finditer(rx, t or "")}:
                got.setdefault(m, []).append(i)
        return sorted(((n, ix) for n, ix in got.items() if len(ix) >= min_frames), key=lambda x: -len(x[1]))
    res = scan(rf"(?<![A-Za-z0-9_])[{up}][{up}0-9]*(?:_[{up}0-9]+)*(?![A-Za-z0-9_])")
    res = [(n, ix) for n, ix in res if len(n) >= 3]
    if not res:
        low = up.lower()
        res = [(n, ix) for n, ix in scan(rf"(?<=[a-z,;] )([{up}][a-z{low}]{{2,}})(?![A-Za-z0-9_])", 1)]
    return res[:limit]


def heroes_from_prompts(llm, prompts):
    """Герои по файлу готовых промптов: → [{"name", "desc", "portrait", "n"}], самые частые первыми."""
    cand = hero_candidates(prompts)
    if not cand:
        return []
    by = dict(cand)
    lines = []
    for n, ix in cand:
        pick = ix if len(ix) <= 6 else [ix[int(k * (len(ix) - 1) / 5)] for k in range(6)]
        lines.append(f"ИМЯ: {n} (кадров: {len(ix)})\n" + "\n".join("- " + " ".join(prompts[i].split())[:420] for i in pick))
    r = llm.chat_json(HERO_FIND_SYSTEM, "\n\n".join(lines), max_tokens=6000)
    out = []
    for h in (r.get("heroes") if isinstance(r, dict) else r) or []:
        n = str((h or {}).get("name") or "").strip()
        if n in by and not any(o["name"] == n for o in out):
            out.append({"name": n, "desc": " ".join(str(h.get("desc") or "").split())[:900], "portrait": " ".join(str(h.get("portrait") or "").split())[:1200], "n": len(by[n])})
    return sorted(out, key=lambda o: -o["n"])


def hero_name_re(name):
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")


def hero_portrait_prompt(h):
    if h.get("portrait"):
        return h["portrait"] + " " + NO_TEXT
    return ("Character portrait, waist-up, facing the camera, calm neutral expression, even soft lighting, plain light background, "
            "all clothing and distinguishing marks clearly visible. " + (h.get("desc") or h.get("name", "")) + " Only this character, nothing else. " + NO_TEXT)


def hero_make_portrait(cfg, h):
    """Рисует портрет героя первым же сервисом картинок, который ответит. Возвращает путь к файлу."""
    global FASTGEN_QUALITY, LAST_PORTRAIT_MODEL
    providers = normalize_providers(cfg.get("image_providers") or cfg.get("image_provider"))
    ctx = make_context(cfg, providers)
    apply_fg_models(cfg)  # выбранная модель картинок и режим качества — как у ролика (раньше портрет шёл по цепочке «скорости»: одна Flower без запасных)
    q = cfg.get("quality") or cfg.get("fastgen_quality") or "speed"
    FASTGEN_QUALITY = q if q in IMAGE_CHAINS else "speed"
    path = os.path.join(hero_dir(), h["name"] + ".png")
    tmp = path + ".new.png"
    scene = {"index": "hero-" + h["name"], "prompt": hero_portrait_prompt(h)}
    errs = []
    LAST_IMG_ERR.clear()
    for prov in ctx["providers"]:
        try:
            model = ctx["image_gen"][prov](scene, tmp, lambda *a: None, [])
        except Cancelled:
            raise
        except Exception as e:
            log(f"герой {h['name']}: {prov} — {str(e)[:160]}")
            errs.append(f"{prov}: {' '.join(str(e).split())[:140]}")
            continue
        if not (model and os.path.exists(tmp)) and str(prov) == "fastgen" and ctx.get("api") and ctx["gates"].get(prov):
            # у fast-gen на «скорости» одна модель; если у неё нет аккаунтов — пробуем остальные модели картинок (Nano Banana и др.)
            try:
                have = [c for c in IMAGE_CHAINS["quality"]]
                model = gen_fastgen_image(ctx["api"], ctx["gates"][prov], scene, tmp, lambda *a: None, [], chain=have)
            except Cancelled:
                raise
            except Exception as e:
                log(f"герой {h['name']}: {prov} (запасные модели) — {str(e)[:160]}")
        if model and os.path.exists(tmp):
            os.replace(tmp, path)
            LAST_PORTRAIT_MODEL = str(model)
            log(f"герой {h['name']}: портрет нарисован — {model}")
            return path
        why = LAST_IMG_ERR.get(str(prov).split("#")[0])
        errs.append(f"{prov}: картинку не отдала ни одна модель" + (f" (последняя причина — {why})" if why else ""))
        log(f"герой {h['name']}: {prov} — пустой ответ (картинка не получена)")
    raise RuntimeError("Портрет не получился. " + ("; ".join(errs) if errs else "Нет ни одного выбранного сервиса картинок.") + " Проверьте ключ, кредиты и связь.")


def hero_apply(scenes, heroes):
    """Находит имена героев в промптах кадров и готовит референсы. → {имя: путь к портрету}."""
    heroes = [dict(h, file=hero_file(h)) for h in (heroes or [])]
    act = [h for h in heroes if h.get("on", True) and h.get("name") and h.get("file")]
    if not act:
        return {}
    res = {h["name"]: (h, hero_name_re(h["name"])) for h in act}
    used = {n: 0 for n in res}
    for s in scenes:
        text = s.get("raw_prompt") or s.get("prompt") or ""
        found = sorted((m.start(), n) for n, (h, rx) in res.items() for m in [rx.search(text)] if m)
        names = [n for _, n in found][:HERO_MAX_REFS]
        if not names:
            continue
        s["characters"] = names
        s["use_refs"] = True
        if "attached reference image" not in s.get("prompt", ""):
            s["prompt"] = (s.get("prompt") or "") + HERO_REF_TEXT.format(names=", ".join(names))
        for n in names:
            used[n] += 1
    log("герои: " + ", ".join(f"{n} — кадров {c}" for n, c in used.items()))
    for n, c in used.items():
        if not c:
            log(f"герой {n}: имени нет ни в одном кадре — портрет не используется")
    return {n: res[n][0]["file"] for n, c in used.items() if c}


def make_references(ctx, style, job_dir, progress):
    """Один портрет на каждого героя. Возвращает {имя: путь}."""
    chars = style.get("characters") or []
    if not chars:
        return {}
    ref_dir = os.path.join(job_dir, "refs")
    os.makedirs(ref_dir, exist_ok=True)
    refs = {}
    for i, c in enumerate(chars):
        check_cancel()
        path = os.path.join(ref_dir, f"{c.get('latin') or 'Char%d' % (i + 1)}.png")
        if os.path.exists(path):
            refs[c["name"]] = path
            continue
        progress("refs", i, len(chars), f"рисую референс: {c['name']}")
        prompt = (f"Character reference sheet, single subject, full body and face clearly visible, neutral background, "
                  f"soft even lighting. {style.get('style', '')}. {c['description']} Only this character, nothing else. {NO_TEXT}")
        scene = {"index": f"ref-{i}", "prompt": prompt}
        model = None
        for prov in ctx["providers"]:
            model = ctx["image_gen"][prov](scene, path, progress, [])
            if model:
                break
        if model:
            refs[c["name"]] = path
        else:
            log(f"референс для {c['name']} не получился, герой пойдёт без референса")
    progress("refs", len(chars), len(chars), "референсы готовы")
    return refs


# ---- картинки всех сцен ----

def provider_chain(ctx, index):
    """Сцена i идёт в сервис номер i (по кругу), при сбое — в следующие по списку,
    а затем в любой другой сервис, для которого сохранён ключ."""
    provs = ctx["providers"]
    k = index % len(provs)
    return provs[k:] + provs[:k] + [p for p in ctx.get("fallback", []) if p not in provs]


# ============ автоотбор картинок: нейросеть-зритель смотрит каждый кадр, брак перерисовывается ============
QA_SYSTEM = """Ты контролёр качества кадров для видеоролика. Тебе дано описание кадра (то, что просили нарисовать) и сама картинка.
Реши, годится ли картинка в ролик. БРАК (ok=false), если есть хотя бы одно:
- читаемый текст, буквы, цифры, надписи, логотипы, вывески с буквами, субтитры, водяные знаки;
- лишние люди или животные, которых нет в описании; два одинаковых человека; лицо-дубль;
- уродства анатомии: лишние или кривые пальцы, руки, ноги, искажённое лицо, слившиеся тела;
- главный предмет или действие из описания не узнаётся или нарисовано не то (например бесформенный свёрток вместо ребёнка);
- картинка не про то, что в описании; пустой кадр; коллаж из нескольких картинок; рамки, чёрные полосы;
- сильные артефакты генерации: мыло, разваливающиеся объекты, невозможная геометрия.
НЕ брак: несовпадение мелких деталей, не идеальный свет, стиль чуть отличается, необычный ракурс.
Ответ строго JSON: {"ok": true|false, "score": 1-10 (общее качество кадра), "issues": "по-английски, 5-20 слов: что именно не так и чего избегать при перерисовке; пусто, если ok"}"""
QA_SYSTEM_EXACT = """Ты контролёр качества кадров для видеоролика. Тебе дано описание кадра (то, что просили нарисовать) и сама картинка.
Текст на картинке допустим ТОЛЬКО если он есть в описании. Реши, годится ли картинка в ролик. БРАК (ok=false), если есть хотя бы одно:
- надпись, которую просили в описании, написана с ошибкой: не та буква, лишняя или пропущенная буква, лишние или пропущенные диакритические знаки (точки, чёрточки, хвостики над и под буквами), лишние символы, звёздочки, кавычки;
- на картинке есть текст, буквы или цифры, которых нет в описании (в том числе слова на другом языке), логотипы, водяные знаки;
- лишние люди или животные, которых нет в описании; уродства анатомии: лишние или кривые пальцы, искажённое лицо, слившиеся тела;
- главный предмет или действие из описания не узнаётся или нарисовано не то; картинка не про то, что в описании;
- нарушен стиль, который прямо требует описание (например, цвет там, где просили только мел); коллаж, рамки, чёрные полосы;
- сильные артефакты генерации: мыло, разваливающиеся объекты, невозможная геометрия.
НЕ брак: несовпадение мелких деталей, не идеальный свет, необычный ракурс.
Ответ строго JSON: {"ok": true|false, "score": 1-10 (общее качество кадра), "issues": "по-английски, 5-20 слов: что именно не так и чего избегать при перерисовке; пусто, если ok"}"""
QA_MAX_REDO = 2  # сколько раз перерисовывать забракованный кадр, потом берём лучший из вариантов


def qa_check(client, scene, path):
    """→ (ok, score, issues). При любой ошибке проверки кадр считается годным (проверка не должна валить ролик)."""
    try:
        desc = scene.get("raw_prompt") or scene.get("prompt") or ""
        chars = ", ".join(scene.get("characters") or [])
        user = f"Описание кадра: {desc}" + (f"\nПерсонажи по описанию: {chars}" if chars else "") + "\nОцени картинку."
        j = client.see_json(QA_SYSTEM_EXACT if scene.get("exact") else QA_SYSTEM, user, path)
        ok = bool(j.get("ok", True))
        try:
            score = float(j.get("score") or (8 if ok else 3))
        except (TypeError, ValueError):
            score = 8 if ok else 3
        return ok, score, str(j.get("issues") or "")[:200]
    except Exception as e:
        log(f"автоотбор: проверка не удалась ({str(e)[:120]}), кадр оставлен")
        return True, 10, ""


QA_STATS = {"checked": 0, "bad": 0, "redone": 0, "kept_bad": 0}


# «Перерисовать» из окна: номера сцен, отмеченных пользователем во время создания ролика.
REDO = set()
REDO_LOCK = threading.Lock()


def request_redo(index):
    with REDO_LOCK:
        REDO.add(int(index))


def take_redo():
    """Забирает накопленные запросы (и очищает их)."""
    with REDO_LOCK:
        batch = set(REDO)
        REDO.clear()
    return batch


EDITS_FILE = "edits.json"  # свои промпты кадров из окна просмотра: {"номер": "промпт"}


def apply_edits(scenes, job_dir):
    """Свои правки промптов поверх сцен (правка из окна кадра переживает повторную сборку и «Продолжить»)."""
    ed = read_json(os.path.join(job_dir, EDITS_FILE), {}) or {}
    n = 0
    for s in scenes:
        p = ed.get(str(s["index"]))
        if p and s.get("prompt") != p:
            s["prompt"] = p
            n += 1
    if n:
        log(f"свои промпты из правки кадров: {n}")
    return scenes


def save_edit(job_dir, index, prompt):
    path = os.path.join(job_dir, EDITS_FILE)
    ed = read_json(path, {}) or {}
    ed[str(int(index))] = prompt
    write_json(path, ed)
    sp = os.path.join(job_dir, "scenes.json")
    sc = read_json(sp) or []
    if 0 <= int(index) < len(sc):
        sc[int(index)]["prompt"] = prompt
        write_json(sp, sc)


def redo_files(job_dir, index):
    """Удаляет картинку сцены и всё, что из неё сделано (клип с движением, оживление), чтобы нарисовать заново."""
    for rel in [f"images/{index:04d}.png", f"videos/{index:04d}.mp4"]:
        try:
            os.remove(os.path.join(job_dir, rel))
        except OSError:
            pass
    remove_scene_clips(job_dir, index)
    for name in ("images.json", "videos.json"):
        pth = os.path.join(job_dir, name)
        st = read_json(pth, {})
        if str(index) in st:
            st.pop(str(index), None)
            write_json(pth, st)
    try:  # стоковая сцена перерисована: теперь это генерация — метка «СТОК» снимается, сток эту сцену больше не берёт
        if (stock.record(job_dir).get(str(index)) or {}).get("src"):
            stock.to_generation(job_dir, index)
    except Exception:
        pass


class Prerender:
    """Кадры с движением камеры рендерятся, пока ещё рисуются остальные картинки: этап «сборка» почти исчезает."""

    def __init__(self, scenes, img_dir, job_dir, mode, motion, video_first=0):
        self.pool = cf.ThreadPoolExecutor(max_workers=max(2, min(4, (os.cpu_count() or 2) // 2)))
        self.img_dir = img_dir
        self.plan = clip_plan(scenes, motion)  # длины клипов (быстрые переходы или как раньше) — те же, что у сборки: клипы подойдут
        self.clips_dir = os.path.join(job_dir, clips_name(motion, self.plan[0]))
        os.makedirs(self.clips_dir, exist_ok=True)
        self.extra = TRANSITION if motion else 0.0
        self.skip = set()  # сцены, которые будут оживляться видео — их клип делается позже
        self.skip = {s["index"] for s in animated_scenes(scenes, mode, video_first)}
        self.futs = []

    def submit(self, s):
        if s["index"] in self.skip:
            return
        img = os.path.join(self.img_dir, f"{s['index']:04d}.png")
        clip = os.path.join(self.clips_dir, f"{s['index']:04d}.mp4")
        dur, kf = self.plan[3].get(s["index"], (s["duration"] + self.extra, []))
        self.futs.append(self.pool.submit(render_clip_kf, img, s["index"], dur, clip, kf))

    def wait(self, progress=None):
        """Дождаться клипов сцен. Картинки уже готовы, а клипы (движение камеры + эффекты) ещё кодируются —
        показываем, сколько осталось, иначе кажется, что программа зависла на «Картинках»."""
        n = len(self.futs)
        left = [f for f in self.futs if not f.done()]
        if left and progress:
            log(f"картинки готовы, дожидаюсь клипов сцен: осталось {len(left)} из {n}")
        last = 0.0
        for k, f in enumerate(self.futs):
            while True:
                try:
                    f.result(timeout=1)
                    break
                except cf.TimeoutError:
                    check_cancel()
                    if progress and time.time() - last > 2:
                        done = sum(1 for x in self.futs if x.done())
                        progress("render", done, n, f"клипы сцен (движение{' и эффекты' if fx_on(FX) else ''}): {done} из {n}")
                        last = time.time()
                except Exception as e:  # клип дорисует сборка
                    log(f"предварительный рендер: {str(e)[:120]}")
                    break
        self.pool.shutdown(wait=True)


def drop_failed_images(scenes, job_dir):
    """Сцены, которые в прошлый раз подменили копией соседнего кадра, рисуем заново: убираем их png и запись о неудаче."""
    img_dir = os.path.join(job_dir, "images")
    state_path = os.path.join(job_dir, "images.json")
    state = read_json(state_path, {})
    redo = 0
    for sc in scenes:
        st = state.get(str(sc["index"])) or {}
        pth = os.path.join(img_dir, f"{sc['index']:04d}.png")
        if st and not st.get("ok"):
            try:
                if os.path.exists(pth):
                    os.remove(pth)
                state.pop(str(sc["index"]), None)
                redo += 1
            except OSError:
                pass
    if redo:
        write_json(state_path, state)
        log(f"{redo} сцен были копиями соседних кадров — рисую их заново")


class VideoOverlap:
    """Оживление стартует вместе с картинками: сцена уходит в видео, как только её картинка готова,
    а не после всех картинок. Пока идут картинки, сообщения оживления пишутся только в журнал."""

    def __init__(self, ctx, scenes, job_dir, progress, mode, video_first):
        self.quiet = threading.Event()
        self.quiet.set()
        self.stop = threading.Event()
        img_dir = os.path.join(job_dir, "images")
        state_path = os.path.join(job_dir, "images.json")

        def ready(s):
            if self.stop.is_set():
                return None
            if os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png")):
                return True
            st = read_json(state_path, {}).get(str(s["index"])) or {}
            return None if st and not st.get("ok") else False

        self.pool = cf.ThreadPoolExecutor(max_workers=1)
        self.fut = self.pool.submit(generate_all_videos, ctx, scenes, img_dir, job_dir, progress, mode, video_first,
                                    image_ready=ready, quiet=self.quiet)

    def abort(self):
        self.stop.set()
        self.quiet.clear()

    def result(self):
        self.quiet.clear()
        try:
            return self.fut.result()
        finally:
            self.pool.shutdown(wait=True)


def warn_hours(ctx, todo, progress):
    """Длинный ролик на тарифе fast-gen: честно говорим, сколько часов уйдёт из-за лимита кредитов в час."""
    try:
        units = [u for u in ctx["providers"] if base_of(u) == "fastgen"]
        if not units or not todo:
            return
        per_scene = image_credits(IMAGE_CHAINS[FASTGEN_QUALITY][0][0])
        mine = sum(1 for s in todo if base_of(provider_chain(ctx, s["index"])[0]) == "fastgen")
        limit = sum(ctx["gates"][u].hour_limit for u in units)
        need = mine * per_scene
        if limit and need > limit:
            hours = need / limit
            msg = (f"внимание: {mine} сцен × {per_scene} кредита = {need} кредитов, а лимит fast-gen {limit} в час — "
                   f"картинки займут около {hours:.1f} ч, программа будет ждать лимит автоматически"
                   + (" (в режиме «скорость» было бы в 4 раза быстрее)" if per_scene > 1 else ""))
            log(msg)
            progress("images", 0, 0, msg)
    except Exception:
        pass


def generate_all_images(ctx, scenes, style, job_dir, progress, refs, on_image=None, only=None):
    """only — список сцен, которые надо нарисовать заново (кнопка «Перерисовать»): их файлы удаляются, остальные не трогаются."""
    img_dir = os.path.join(job_dir, "images")
    os.makedirs(img_dir, exist_ok=True)
    state_path = os.path.join(job_dir, "images.json")
    if only is not None:
        for s in only:
            redo_files(job_dir, s["index"])
    state = read_json(state_path, {})
    workers = sum(ctx["gates"][p].threads for p in ctx["providers"])
    # сцены, которые в прошлый раз не удались и были подменены копией соседнего кадра, при повторном запуске рисуем заново
    redo = 0
    for sc in scenes:
        st = state.get(str(sc["index"])) or {}
        pth = os.path.join(img_dir, f"{sc['index']:04d}.png")
        if st and not st.get("ok") and os.path.exists(pth):
            try:
                os.remove(pth)
                redo += 1
            except OSError:
                pass
    if redo:
        log(f"{redo} сцен были копиями соседних кадров — рисую их заново")
    todo = [s for s in scenes if not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png"))]
    done_count = len(scenes) - len(todo)
    names = " + ".join(f"{unit_name(p)} ({ctx['gates'][p].threads})" for p in ctx["providers"])
    progress("images", done_count, len(scenes), f"перерисовываю {len(todo)} кадров" if only is not None else f"генерирую картинки: {names}")
    if only is None:
        warn_hours(ctx, todo, progress)
    lock = threading.Lock()
    # Secret Slider: свои сцены (по кругу) — одним пакетом, до начала остальных
    if "slider" in ctx["bases"] and only is None:
        mine = [s for s in todo if base_of(provider_chain(ctx, s["index"])[0]) == "slider"] if len(ctx["bases"]) > 1 else list(todo)
        ok = slider_batch(ctx, mine, img_dir, progress)
        for s in mine:
            if s["index"] in ok:
                state[str(s["index"])] = {"ok": True, "model": "slider:batch"}
                done_count += 1
        write_json(state_path, state)
        progress("images", done_count, len(scenes), f"secretslider: готово {len(ok)} из {len(mine)}")
        todo = [s for s in todo if s["index"] not in ok]

    def draw(s, path, scene_refs):
        """Одна попытка нарисовать сцену по цепочке сервисов. → название модели или None."""
        model = None
        try:
            for prov in provider_chain(ctx, s["index"]):
                if prov not in ctx["providers"]:
                    log(f"сцена {s['index']}: выбранные сервисы не справились, пробую {unit_name(prov)}")
                try:
                    model = ctx["image_gen"][prov](s, path, progress, scene_refs)
                except Cancelled:
                    raise
                except Exception as e:
                    log(f"сцена {s['index']}: {prov} упал: {str(e)[:200]}")
                    model = None
                if model:
                    break
            if not model and ctx.get("api") and ctx["gates"].get("fastgen"):
                # последний рубеж: любая другая модель fast-gen, лишь бы сцена сделалась
                tried = set(m for m, _ in (IMAGE_CHAINS_REFS if scene_refs else IMAGE_CHAINS)[FASTGEN_QUALITY])
                rest = [(m, t) for m, t in LAST_RESORT_CHAIN if m not in tried]
                if rest:
                    log(f"сцена {s['index']}: последний рубеж fast-gen: {', '.join(m for m, _ in rest)}")
                    try:
                        model = gen_fastgen_image(ctx["api"], ctx["gates"]["fastgen"], s, path, progress, scene_refs, chain=rest)
                    except Cancelled:
                        raise
                    except Exception as e:
                        log(f"сцена {s['index']}: последний рубеж упал: {str(e)[:200]}")
        except Cancelled:
            return None
        return model

    def work(s):
        nonlocal done_count
        if CANCEL.is_set():
            return
        path = os.path.join(img_dir, f"{s['index']:04d}.png")
        scene_refs = [refs[n] for n in s.get("characters", []) if n in refs]
        model = draw(s, path, scene_refs)
        if model and ctx.get("qa") and not CANCEL.is_set():
            # автоотбор: смотрим кадр; брак перерисовываем с подсказкой, что было не так; из вариантов берём лучший
            ok, score, issues = qa_check(ctx["qa"], s, path)
            with lock:
                QA_STATS["checked"] += 1
            cands = []
            attempt = 0
            while not ok and attempt < QA_MAX_REDO and not CANCEL.is_set():
                attempt += 1
                with lock:
                    if attempt == 1:
                        QA_STATS["bad"] += 1
                    QA_STATS["redone"] += 1
                cand = f"{path}.qa{attempt}.png"
                try:
                    os.replace(path, cand)
                except OSError:
                    break
                cands.append((score, cand))
                log(f"сцена {s['index'] + 1}: автоотбор забраковал ({issues}), рисую заново ({attempt}/{QA_MAX_REDO})")
                progress("images", done_count, len(scenes), f"сцена {s['index'] + 1}: брак, перерисовываю ({attempt}/{QA_MAX_REDO})")
                s2 = dict(s)
                s2["prompt"] = f"{s['prompt']} IMPORTANT, previous attempt was rejected because: {issues}. Avoid this."
                m2 = draw(s2, path, scene_refs)
                if not m2:
                    break
                model = m2
                ok, score, issues = qa_check(ctx["qa"], s, path)
                with lock:
                    QA_STATS["checked"] += 1
            if cands:
                if os.path.exists(path):
                    cands.append((score, path))
                best = max(cands, key=lambda c: c[0])
                if not ok:
                    with lock:
                        QA_STATS["kept_bad"] += 1
                    log(f"сцена {s['index'] + 1}: все варианты с замечаниями, беру лучший (оценка {best[0]:.0f}/10)")
                if best[1] != path:
                    try:
                        os.replace(best[1], path)
                    except OSError:
                        pass
                for _, c in cands:
                    if c != path and os.path.exists(c):
                        try:
                            os.remove(c)
                        except OSError:
                            pass
        with lock:
            state[str(s["index"])] = {"ok": bool(model), "model": model}
            write_json(state_path, state)
            done_count += 1
            progress("images", done_count, len(scenes), f"сцена {s['index'] + 1}: {'OK ' + model if model else 'НЕ УДАЛОСЬ'}")
        if model and on_image:
            try:
                on_image(s)
            except Exception:
                pass

    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(work, todo))
    check_cancel()
    failed = [s for s in todo if not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png"))]
    if failed:
        # второй заход: к этому времени лимиты обычно отпустили, а копия соседнего кадра — худший вариант
        log(f"повторяю {len(failed)} сцен, которые не удались с первого раза")
        done_count -= len(failed)
        progress("images", done_count, len(scenes), f"повторяю {len(failed)} неудавшихся сцен")
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(work, failed))
        check_cancel()

    # кадры, которые пользователь отметил «Перерисовать», пока шли остальные
    while True:
        batch = take_redo()
        again = [s for s in scenes if s["index"] in batch]
        if not again:
            break
        log(f"перерисовываю {len(again)} кадров по кнопке в окне: {', '.join(str(s['index'] + 1) for s in again)}")
        for s in again:
            redo_files(job_dir, s["index"])
        done_count -= len(again)
        progress("images", done_count, len(scenes), f"перерисовываю {len(again)} кадров")
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(work, again))
        check_cancel()

    if ctx.get("qa") and QA_STATS["checked"]:
        q = QA_STATS
        msg = f"автоотбор: проверено {q['checked']} кадров, забраковано {q['bad']}, перерисовано {q['redone']}, осталось с замечаниями {q['kept_bad']}"
        log(msg)
        progress("images", done_count, len(scenes), msg)

    missing = [s for s in scenes if not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png"))]
    if len(missing) < len(scenes) and len(missing) > max(MAX_COPIES_MIN, int(len(scenes) * MAX_COPIES_SHARE)):
        # пара копий соседних кадров незаметна, а сотня одинаковых картинок — брак: честнее остановиться
        write_json(state_path, state)
        have = len(scenes) - len(missing)
        msg = (f"Нарисовано {have} из {len(scenes)} картинок — сервис перестал их отдавать (обычно это суточный или часовой лимит ключа). "
               f"Всё готовое сохранено. Запустите это же видео ещё раз позже или добавьте ключ другого сервиса — "
               f"программа продолжит с того же места и дорисует только недостающие {len(missing)}.")
        log(msg)
        raise Retryable(msg)

    last_good = None
    for s in scenes:
        p = os.path.join(img_dir, f"{s['index']:04d}.png")
        if os.path.exists(p):
            last_good = p
        elif last_good:
            shutil.copyfile(last_good, p)
            state[str(s["index"])] = {"ok": False, "model": "copy_prev"}
    for s in reversed(scenes):
        p = os.path.join(img_dir, f"{s['index']:04d}.png")
        if os.path.exists(p):
            last_good = p
        elif last_good:
            shutil.copyfile(last_good, p)
    write_json(state_path, state)
    if any(not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png")) for s in scenes):
        raise RuntimeError("Не удалось получить ни одной картинки — проверьте ключи и лимиты")
    return img_dir


# ============ шаг 4б: оживление картинок в видео ============

def gen_fastgen_video(api, gate, scene, img_path, out_path, progress):
    """Часовой лимит видео (Video Lite — 15 клипов) раньше сжигал попытки: после 15 клипов все остальные сцены за секунды
    помечались «не оживилась». Теперь, как и у картинок: сервер сказал «лимит» → ждём окно, попытка не сгорает."""
    prompt = video_prompt(scene)
    started = time.time()
    for op, tries in video_chain_for(scene):
        t = 0
        while t < tries:
            check_cancel()
            credits = VIDEO_CREDITS.get(op, 1)
            gate.acquire(credits, progress)
            err, st = None, None
            with gate.sem:
                payload = {"operation": op, "prompt": prompt, "aspect_ratio": "16:9", "inputs": [file_to_data_uri(img_path)]}
                if "keyframes" in op:
                    payload["keyframes"] = True
                if "omni_flash" in op:
                    payload["duration_seconds"] = int(op.rsplit("_", 1)[1].rstrip("s"))
                try:
                    st = api.run(payload, poll=3, max_wait=1500)
                except Exception as e:
                    err = str(e)
                    if "403" in err or "video.generate" in err:
                        gate.request_done(False, credits)
                        log(f"сцена {scene['index']}: fast-gen видео недоступно на этом ключе: {err[:160]}")
                        return None
                if st is not None:
                    if st.get("status") == "succeeded" and st.get("results"):
                        try:
                            api.download_result(st["results"][0], out_path + ".part.mp4")
                            os.replace(out_path + ".part.mp4", out_path)
                            gate.request_done(True, credits)
                            return "fastgen:" + op
                        except Exception as e:
                            err = f"не скачалось видео: {e}"
                    else:
                        err = f"{st.get('error_code')} {str(st.get('error'))}"
            log(f"сцена {scene['index']}: fast-gen видео {op} попытка {t + 1}/{tries}: {err[:200]}")
            if is_rate_limited(err):
                gate.server_limit_hit(progress)
                if time.time() - started < MAX_LIMIT_WAIT:
                    continue  # ждём окно лимита, попытка не сгорает
            else:
                gate.request_done(False, credits)
            t += 1
            time.sleep(5)
    return None


def gen_nonstop_video(api, gate, scene, img_path, out_path, progress):
    prompt = video_prompt(scene)
    for t in range(2):
        check_cancel()
        with gate.sem:
            try:
                api.generate_video_from_image(prompt, img_path, out_path + ".part.mp4", aspect_ratio="16:9", max_wait=1800)
                os.replace(out_path + ".part.mp4", out_path)
                return "nonstop:veo"
            except Exception as e:
                msg = str(e)
                log(f"сцена {scene['index']}: veononstop видео попытка {t + 1}/2: {msg[:200]}")
                if "401" in msg:
                    return None
                if is_rate_limited(msg):
                    time.sleep(30)
    return None


def animated_scenes(scenes, mode, video_first=0):
    """Какие сцены оживляются: «только видео» — все; иначе первые video_first сцен, а в «50 на 50» ещё и каждая вторая."""
    if mode == "video":
        return list(scenes)
    return [s for s in scenes if s["index"] < int(video_first or 0) or (mode == "mixed" and s["index"] % 2 == 0)]


def generate_all_videos(ctx, scenes, img_dir, job_dir, progress, mode="video", video_first=0, image_ready=None, quiet=None):
    """Оживляем сцены из animated_scenes(). Возвращает {index: mp4}.
    image_ready(s) → True (картинка готова) / False (ещё нет) / None (не будет); quiet — пока взведён, сообщения только в журнал."""
    def say(*a):
        if quiet is not None and quiet.is_set():
            if len(a) > 3 and a[3]:
                log(a[3])
            return
        return progress(*a)

    total_scenes = len(scenes)
    scenes = animated_scenes(scenes, mode, video_first)
    if not scenes:
        return {}
    why = {"video": "режим «Только видео» — все сцены",
           "mixed": "режим «50 на 50» — каждая вторая" + (f" плюс первые {int(video_first)}" if video_first else "")}.get(
        mode, f"первые {int(video_first)} сцен")
    msg = f"оживляю {len(scenes)} из {total_scenes} сцен: {why}"
    log(msg)
    say("videos", 0, len(scenes), msg)
    vid_dir = os.path.join(job_dir, "videos")
    os.makedirs(vid_dir, exist_ok=True)
    state_path = os.path.join(job_dir, "videos.json")
    state = read_json(state_path, {})
    video_gen = {}  # g=g в lambda обязателен: иначе все замыкания берут последний g (GoogleGate без acquire)
    if "fastgen" in ctx["bases"]:
        try:
            g = RateGate(ctx["api"], kind="video")
            if g.capabilities.get("video.generate", True):
                video_gen["fastgen"] = (g, lambda s, img, out, pr, g=g: gen_fastgen_video(ctx["api"], g, s, img, out, pr))
                need = sum(1 for s in scenes if not os.path.exists(os.path.join(vid_dir, f"{s['index']:04d}.mp4")))
                if g.hour_limit and need > g.hour_limit:
                    msg = (f"внимание: {need} клипов для оживления, а лимит fast-gen {g.hour_limit} видео в час — "
                           f"это около {need / g.hour_limit:.1f} ч, программа будет ждать лимит автоматически. Чтобы не ждать: "
                           f"«Стоп», затем режим «Только картинки» с ползунком «Оживить первые» — готовые картинки и клипы сохранятся")
                    log(msg)
                    say("videos", 0, 0, msg)
            else:
                log("fast-gen: на этом ключе видео недоступно (video.generate=false)")
        except Exception as e:
            log(f"fast-gen видео: не удалось прочитать лимиты: {e}")
    if "nonstop" in ctx["bases"]:
        g = ctx["gates"]["nonstop"]
        video_gen["nonstop"] = (g, lambda s, img, out, pr, g=g: gen_nonstop_video(ctx["nonstop"], g, s, img, out, pr))
    if "yougen" in ctx["bases"]:
        g = ctx["gates"]["yougen"]
        video_gen["yougen"] = (g, lambda s, img, out, pr, g=g: gen_yougen_video(ctx["yougen"], g, s, img, out, pr))
    if "royal" in ctx["bases"]:
        g = ctx["gates"]["royal"]
        video_gen["royal"] = (g, lambda s, img, out, pr, g=g: gen_royal_video(ctx["royal"], g, s, img, out, pr))
    if "google" in ctx["bases"]:
        g = ctx["gates"]["google"]
        video_gen["google"] = (g, lambda s, img, out, pr, g=g: gen_google_video(ctx["google"], g, s, img, out, pr))
    provs = [p for p in ctx["bases"] if p in video_gen]
    workers = sum(video_gen[p][0].threads for p in provs)
    if not provs:
        say("videos", 0, 0, "оживление недоступно на выбранных ключах — кадры останутся с плавным движением")
        return {}
    # не оживившиеся в прошлый раз сцены при повторном запуске пробуем снова
    todo = [s for s in scenes if not os.path.exists(os.path.join(vid_dir, f"{s['index']:04d}.mp4"))]
    done_count = len(scenes) - len(todo)
    say("videos", done_count, len(scenes), f"оживляю картинки ({workers} потоков, это самый долгий этап)")
    lock = threading.Lock()

    def work(s):
        nonlocal done_count
        if CANCEL.is_set():
            return
        img = os.path.join(img_dir, f"{s['index']:04d}.png")
        out = os.path.join(vid_dir, f"{s['index']:04d}.mp4")
        if image_ready is not None:
            while True:  # оживление идёт параллельно с картинками: ждём свою картинку
                r = image_ready(s)
                if r is True:
                    break
                if r is None or CANCEL.is_set():
                    return
                time.sleep(2)
        k = s["index"] % len(provs)
        model = None
        try:
            for prov in provs[k:] + provs[:k]:
                model = video_gen[prov][1](s, upload_copy(img), out, say)
                if model:
                    break
        except Cancelled:
            return
        with lock:
            state[str(s["index"])] = {"ok": bool(model), "model": model}
            write_json(state_path, state)
            done_count += 1
            say("videos", done_count, len(scenes), f"сцена {s['index'] + 1}: {'OK ' + model if model else 'не оживилась, останется картинка с движением'}")

    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(work, todo))
    check_cancel()
    made = sum(1 for s in scenes if os.path.exists(os.path.join(vid_dir, f"{s['index']:04d}.mp4")))
    if made < len(scenes):
        msg = (f"оживилось {made} из {len(scenes)} сцен — остальные сервис не отдал (обычно это лимит видео на ключе), "
               f"они останутся картинками с движением. Чтобы дооживить: запустите это же видео ещё раз позже")
        log(msg)
        say("videos", len(scenes), len(scenes), msg)
    return {s["index"]: os.path.join(vid_dir, f"{s['index']:04d}.mp4") for s in scenes
            if os.path.exists(os.path.join(vid_dir, f"{s['index']:04d}.mp4"))}


def redo_pass(ctx, scenes, style, job_dir, progress, refs, mode, motion, video_first, videos):
    """Кадры, отмеченные «Перерисовать» уже после этапа картинок (во время оживления): рисуем заново,
    обновляем клипы с движением и оживление, и только потом собираем ролик."""
    img_dir = os.path.join(job_dir, "images")
    anim = {s["index"] for s in animated_scenes(scenes, mode, video_first)}
    while True:
        batch = take_redo()
        again = [s for s in scenes if s["index"] in batch]
        if not again:
            return videos
        log(f"перерисовываю перед сборкой {len(again)} кадров: {', '.join(str(s['index'] + 1) for s in again)}")
        pre = Prerender(scenes, img_dir, job_dir, mode, motion, video_first)
        generate_all_images(ctx, scenes, style, job_dir, progress, refs, on_image=pre.submit, only=again)
        pre.wait(progress)
        if any(s["index"] in anim for s in again):
            for s in again:
                videos.pop(s["index"], None)
            videos.update(generate_all_videos(ctx, scenes, img_dir, job_dir, progress, mode, video_first))
        check_cancel()


# ============ шаг 5: сборка видео ============

def kenburns_path(i, duration, mode=None):
    """Движение картинки сцены. mode (по умолчанию KB_MODE):
    classic — цикл как было: статика, зум, статика, влево, статика, вправо;
    static — всё стоит; soft — каждый кадр медленно наезжает на 6 %;
    full — каждый кадр двигается: наезд, проезды в разные стороны, отъезд, диагонали."""
    D = max(duration, 0.1)
    mode = mode or KB_MODE

    def lin(t):
        x = min(1.0, max(0.0, t / D))
        return x * x * (3 - 2 * x) if mode == "full" else x  # в «максимуме» движение плавно разгоняется и тормозит

    if mode == "static":
        return None
    if mode == "soft":
        return lambda t: (1.0 + 0.06 * lin(t), 0.5, 0.5)
    if mode == "full":
        kinds = [
            lambda t: (1.0 + 0.15 * lin(t), 0.5, 0.5),
            lambda t: (1.12, 1.0 - lin(t), 0.5),
            lambda t: (1.15 - 0.15 * lin(t), 0.5, 0.5),
            lambda t: (1.12, lin(t), 0.5),
            lambda t: (1.12, 0.5, 1.0 - lin(t)),
            lambda t: (1.0 + 0.12 * lin(t), 0.2 + 0.6 * lin(t), 0.3),
            lambda t: (1.12, 0.5, lin(t)),
            lambda t: (1.12 - 0.08 * lin(t), 0.8 - 0.6 * lin(t), 0.7),
        ]
        return kinds[i % len(kinds)]
    kinds = [
        None,
        lambda t: (1.0 + 0.12 * lin(t), 0.5, 0.5),
        None,
        lambda t: (1.10, 1.0 - lin(t), 0.5),
        None,
        lambda t: (1.10, lin(t), 0.5),
    ]
    return kinds[i % len(kinds)]


EDGE_CROP = 0.0  # срез краёв картинок (логотип в углу у некоторых генераторов); по умолчанию не режем — config "edge_crop_pct"


def _edge_crop_for(img_path):
    """Срез краёв картинки (логотип генератора в углу) — из настройки edge_crop_pct, по умолчанию 0: картинка целиком."""
    return EDGE_CROP


def _fit_16_9(im, edge=None):
    sw, sh = im.size
    edge = EDGE_CROP if edge is None else edge
    dx, dy = int(sw * edge), int(sh * edge)
    im = im.crop((dx, dy, sw - dx, sh - dy))
    sw, sh = im.size
    if sw / sh > W / H:
        nw = int(round(sh * W / H)); im = im.crop(((sw - nw) // 2, 0, (sw - nw) // 2 + nw, sh))
    else:
        nh = int(round(sw * H / W)); im = im.crop((0, (sh - nh) // 2, sw, (sh - nh) // 2 + nh))
    return im


def render_scene_clip(img_path, i, duration, out_path, kb=None):
    if os.path.exists(out_path):
        try:
            if os.path.getmtime(out_path) >= os.path.getmtime(img_path) and clip_length_ok(out_path, max(0.3, float(duration))):
                return out_path
            os.remove(out_path)  # картинку перерисовали позже клипа или сцена стала другой длины — клип устарел
        except OSError:
            return out_path
    duration = max(0.3, float(duration))
    from PIL import Image

    path = kenburns_path(i, duration, kb)
    tmp = out_path + ".tmp.mp4"
    im = grade_image(_fit_16_9(Image.open(img_path).convert("RGB"), _edge_crop_for(img_path)))  # цвет и свечение — на картинку, один раз
    if path is None:
        still = out_path + ".still.png"
        im.resize((W, H), Image.LANCZOS).save(still)
        fx_in, fx_fc = fx_filter(i, None, False)
        enc = ["-t", f"{duration:.3f}", "-r", str(FPS), *venc(crf_clip()), "-pix_fmt", "yuv420p", "-an", tmp]
        try:  # эффекты — в том же проходе: вдвое быстрее, чем перекодировать клип второй раз
            run_ffmpeg(["-loop", "1", "-framerate", str(FPS), "-i", still] + ((fx_in or []) + ["-filter_complex", fx_fc, "-map", "[v]"] if fx_fc else []) + enc)
        except Exception as e:
            if not fx_fc:
                raise
            log(f"эффекты одним проходом не вышли ({str(e)[:120]}) — накладываю отдельно")
            run_ffmpeg(["-loop", "1", "-framerate", str(FPS), "-i", still] + enc)
            apply_fx(tmp, i, False)
        os.remove(still)
        os.replace(tmp, out_path)
        return out_path
    frames = max(2, int(round(duration * FPS)))
    if im.size[0] > W * 2:  # очень большие картинки уменьшаем один раз, иначе каждый кадр считается долго
        im = im.resize((W * 2, int(round(im.size[1] * W * 2 / im.size[0]))), Image.LANCZOS)
    fx_in, fx_fc = fx_filter(i, None, False)
    try:  # эффекты — в том же проходе: вдвое быстрее, чем перекодировать клип второй раз
        _kb_encode(im, path, frames, duration, tmp, i, (fx_in, fx_fc) if fx_fc else None)
    except RuntimeError as e:
        if not fx_fc:
            raise
        log(f"эффекты одним проходом не вышли ({str(e)[:120]}) — накладываю отдельно")
        _kb_encode(im, path, frames, duration, tmp, i, None)
        apply_fx(tmp, i, False)
    os.replace(tmp, out_path)
    return out_path


def _kb_encode(im, path, frames, duration, tmp, i, fx):
    """Кадры движения камеры → ffmpeg. fx=(входы, filter_complex) — эффекты в том же проходе."""
    from PIL import Image
    BW, BH = im.size
    extra = (list(fx[0] or []) + ["-filter_complex", fx[1], "-map", "[v]"]) if fx else []
    cmd = [ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", *extra, "-t", f"{duration:.3f}",
           *venc(crf_clip()), "-pix_fmt", "yuv420p", "-an", tmp]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    try:
        for n in range(frames):
            if n % 25 == 0:
                check_cancel()
            z, cx, cy = path(n / FPS)
            ww, wh = BW / z, BH / z
            x0, y0 = (BW - ww) * cx, (BH - wh) * cy
            x0, y0 = max(0.0, min(x0, BW - ww)), max(0.0, min(y0, BH - wh))
            frame = im.resize((W, H), Image.BICUBIC, box=(x0, y0, min(float(BW), x0 + ww), min(float(BH), y0 + wh)))
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg не смог закодировать клип {i}: {err[:400]}")
    except (BrokenPipeError, OSError) as e:
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        raise RuntimeError(f"ffmpeg не смог закодировать клип {i}: {err[:400] or e}")
    finally:
        if proc.poll() is None:
            proc.kill()


VIDEO_ZOOM = 1.04      # увеличение оживлённых клипов: водяной знак Veo (внизу справа) уходит за край кадра
VIDEO_ANCHOR = "top"   # к какому краю прижать увеличенный клип: top — срезается только низ (там знак), верх цел


def render_video_clip(src_mp4, duration, out_path):
    """Подогнать сгенерированный клип под длительность сцены: 1920x1080, 25 к/с, без звука.
    Если клип короче сцены — последний кадр держится до конца. Клип увеличивается на VIDEO_ZOOM и прижимается
    к краю VIDEO_ANCHOR — как «104 % и вверх» в CapCut; в том же проходе ffmpeg, лишней нагрузки нет."""
    if os.path.exists(out_path):
        if clip_length_ok(out_path, max(0.3, float(duration))):
            return out_path
        try:
            os.remove(out_path)  # сцена стала другой длины — клип пересоберём
        except OSError:
            return out_path
    duration = max(0.3, float(duration))  # как и для картинок: отрицательная длительность → ffmpeg «duration out of range»
    tmp = out_path + ".tmp.mp4"
    z = max(1.0, min(1.3, float(VIDEO_ZOOM or 1)))
    y = {"top": "0", "bottom": "ih-oh"}.get(VIDEO_ANCHOR, "(ih-oh)/2")
    pre = f"crop=iw/{z:.4f}:ih/{z:.4f}:(iw-ow)/2:{y}," if z > 1.0 else ""
    base_vf = f"{pre}scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={FPS}"
    enc = ["-an", *venc(crf_clip()), "-pix_fmt", "yuv420p"]
    try:
        clip_len = audio_duration(src_mp4)
    except Exception:
        clip_len = 0.0
    if clip_len and duration > clip_len + TAIL_MIN:
        # клип короче сцены: вместо застывшего последнего кадра — плавный наезд на него до конца сцены
        main, last, tail = out_path + ".main.mp4", out_path + ".last.png", out_path + ".tail.mp4"
        try:
            run_ffmpeg(["-i", src_mp4, "-vf", base_vf, "-t", f"{clip_len:.3f}", *enc, main])
            got = audio_duration(main)
            run_ffmpeg(["-sseof", "-0.25", "-i", main, "-update", "1", "-q:v", "2", last])
            render_tail_zoom(last, duration - got, tail)
            lst = out_path + ".concat.txt"
            with open(lst, "w", encoding="utf-8") as f:
                for c in (main, tail):
                    f.write("file '" + c.replace("\\", "/").replace("'", "'\\''") + "'\n")
            run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", tmp])
            apply_fx(tmp, zlib_seed(out_path))
            os.replace(tmp, out_path)
            return out_path
        except Exception as e:  # не вышло — как раньше: последний кадр держится
            log(f"клип {os.path.basename(src_mp4)}: наезд в хвосте не сделался ({str(e)[:120]}) — держу последний кадр")
        finally:
            for f in (main, last, tail, out_path + ".concat.txt"):
                try:
                    os.remove(f)
                except OSError:
                    pass
    vf = f"{base_vf},tpad=stop_mode=clone:stop_duration={duration + 1:.3f}"
    run_ffmpeg(["-i", src_mp4, "-vf", vf, "-t", f"{duration:.3f}", *enc, tmp])
    apply_fx(tmp, zlib_seed(out_path))
    os.replace(tmp, out_path)
    return out_path


TAIL_MIN = 0.3

# качество готового видео: (crf клипов сцен, crf итоговой склейки/субтитров) — меньше число, выше битрейт
VIDEO_QUALITIES = {"standard": (20, 20), "high": (16, 17), "max": (14, 15)}
VIDEO_QUALITY = "high"


def crf_clip():
    return VIDEO_QUALITIES.get(VIDEO_QUALITY, VIDEO_QUALITIES["high"])[0]


def crf_final():
    return VIDEO_QUALITIES.get(VIDEO_QUALITY, VIDEO_QUALITIES["high"])[1]


# ============ эффекты: пыль, белый шум, винтажный шум, виньетка, старая плёнка, VHS ============

OVL_KINDS = ("ovl1", "ovl2", "ovl3")   # свои оверлеи: mp4 с шумами на белом / чёрном / сером / зелёном фоне
OVL_MODES = ("multiply", "screen", "overlay", "chroma")
FX_KINDS = ("dust", "white", "vintage", "vignette", "film", "vhs", "grade", "glow") + OVL_KINDS
FX_ANIMATED = ("dust", "white", "vintage", "vhs")   # у этих есть живой слой поверх кадра
FX_TONES = ("sepia", "faded", "bw")
FX = {}                 # текущие эффекты сборки (нормализованные); пусто — без эффектов
FX_SECONDS = 8          # длина петли живого слоя (длиннее — повтор узора незаметнее)
FX_LAYER_W, FX_LAYER_H = 960, 540   # слой рисуется в половину кадра и растягивается — быстрее и мягче
_FX_LOCK = threading.Lock()


FX_OLD_LEVEL = {1: 25, 2: 50, 3: 80}   # p37: «слабо/средне/сильно» → положение ползунка


def fx_settings(cfg):
    """Эффекты из настроек → {вид: {"on", "pw" 0..100, "sp" 0..100, "tone", "fl" (мерцание винтажа)}}.
    Понимаем и старое: p37 {"power": 1..3, "speed": 1..3}, p36 {"dust": N}."""
    raw = cfg.get("fx") if isinstance(cfg.get("fx"), dict) else {}
    out = {}
    for k in FX_KINDS:
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):  # p36: {"dust": 2}
            v = {"on": v > 0, "power": v}
        v = v if isinstance(v, dict) else {}

        def pct(new, old, d=50):
            try:
                if v.get(new) is not None:
                    return max(0, min(100, int(round(float(v.get(new))))))
                if v.get(old) is not None:
                    return FX_OLD_LEVEL.get(max(1, min(3, int(v.get(old)))), d)
            except (TypeError, ValueError):
                pass
            return d
        e = {"on": bool(v.get("on")), "pw": pct("pw", "power", 100 if k in OVL_KINDS else {"grade": 60, "glow": 40}.get(k, 50)), "sp": pct("sp", "speed")}
        if k in OVL_KINDS:
            e["file"] = str(v.get("file") or "")
            e["mode"] = v.get("mode") if v.get("mode") in OVL_MODES else "multiply"
            e["clean"] = bool(v.get("clean"))
            e["name"] = str(v.get("name") or "")[:80]
            try:
                e["dur"] = max(1.0, min(120.0, float(v.get("dur") or 8)))
            except (TypeError, ValueError):
                e["dur"] = 8.0
        if k == "film":
            e["tone"] = v.get("tone") if v.get("tone") in FX_TONES else "sepia"
        if k == "grade":  # цвет ролика: пресет и/или свой .cube; без того и другого — выключен
            e["preset"] = v.get("preset") if v.get("preset") in GRADE_PRESETS else "none"
            e["lut"] = str(v.get("lut") or "")
            e["lutname"] = str(v.get("lutname") or "")[:80]
            e["on"] = e["on"] and (e["preset"] != "none" or _lut_ok(e))
        if k == "vintage":
            e["fl"] = pct("fl", "_", 20)
        out[k] = e
    out["bars"] = bars_settings(raw.get("bars"))  # кино-полосы: по времени, а не по кадрам — идут отдельным проходом по готовому ролику
    return out


def _fi(x, pts):
    """Значение по положению ползунка x (0..100): ломаная через опорные точки [(x, значение), …]."""
    x = max(0.0, min(100.0, float(x)))
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / ((x1 - x0) or 1)
    return pts[-1][1]


def _fn(x, pts):
    return int(round(_fi(x, pts)))


def _ovl_ready(e):
    return bool(e.get("on")) and bool(e.get("file")) and os.path.isfile(e["file"])


def fx_on(fx):
    fx = fx or {}
    return any(_ovl_ready(fx.get(k, {})) if k in OVL_KINDS else fx.get(k, {}).get("on") for k in FX_KINDS)


def fx_sig(fx):
    """Короткая подпись набора эффектов — для имени папки клипов и файла петли."""
    if not fx_on(fx):
        return ""
    parts = []
    for k in FX_KINDS:
        e = fx.get(k) or {}
        if (_ovl_ready(e) if k in OVL_KINDS else e.get("on")):
            parts.append(f"{k}{e.get('pw')}/{e.get('sp')}/{e.get('fl', '')}{e.get('tone', '')}{e.get('preset', '')}{os.path.basename(e.get('lut') or '')}"
                         + (f"/{os.path.basename(e.get('file', ''))}/{e.get('mode')}/{int(bool(e.get('clean')))}" if k in OVL_KINDS else ""))
    return hashlib.md5("|".join(parts).encode()).hexdigest()[:6]


def zlib_seed(text):
    return int(hashlib.md5(str(text).encode("utf-8")).hexdigest()[:6], 16)


class _Layer:
    """Рисует кадры живого слоя (RGBA, полкадра). Состояние между кадрами — у царапин и полосы VHS."""

    def __init__(self, fx, rng):
        self.fx, self.rng = fx, rng
        self.lines, self.band, self.pattern, self.left = [], None, None, 0
        self.share = 1.0

    def _hold(self):
        """Сколько кадров держится один узор: ползунок скорости 0 → 8 кадров, 50 → 2, 80 и выше → каждый кадр."""
        on = [self.fx[k]["sp"] for k in ("dust", "white", "vintage") if self.fx[k]["on"]]
        return max(1, _fn(max(on) if on else 100, [(0, 8), (25, 4), (50, 2), (80, 1), (100, 1)]))

    def _pattern(self):
        from PIL import Image, ImageDraw, ImageFilter
        rng, w, h = self.rng, FX_LAYER_W, FX_LAYER_H
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        e = self.fx["dust"]
        if e["on"]:  # пыль: шарики, рваные комочки, обрывки и ворсинки (белые и чёрные); квадратов нет
            n = max(1, int(round(_fn(e["pw"], [(0, 2), (25, 6), (50, 14), (80, 26), (100, 38)]) * self.share)))
            for _ in range(rng.randint(max(1, n // 2), max(1, n))):
                x, y = rng.uniform(0, w), rng.uniform(0, h)
                col = (255, 255, 255) if rng.random() < 0.55 else (12, 12, 12)
                a = rng.randint(140, 235)
                kind = rng.random()
                if kind < 0.35:  # шарик (чуть овальный)
                    r = rng.choice([0.8, 1.1, 1.4, 1.8, 2.3, 3.0])
                    rx, ry = r * rng.uniform(.85, 1.15), r * rng.uniform(.85, 1.15)
                    d.ellipse([x - rx, y - ry, x + rx, y + ry], fill=col + (a,))
                elif kind < 0.70:  # рваный комочек: неровный край
                    r, m = rng.uniform(1.3, 4.5), rng.randint(9, 14)
                    t0 = rng.uniform(0, 6.3)
                    pts = [(x + r * math.cos(t0 + q * 2 * math.pi / m) * rng.uniform(.35, 1.5),
                            y + r * math.sin(t0 + q * 2 * math.pi / m) * rng.uniform(.35, 1.5)) for q in range(m)]
                    d.polygon(pts, fill=col + (a,))
                elif kind < 0.88:  # обрывок: короткая кривая чёрточка, иногда с разрывом
                    ang, ln = rng.uniform(0, 6.3), rng.uniform(3, 11)
                    seg = rng.choice([1, 1, 2, 3])
                    for q in range(seg):
                        t1, t2 = q / seg, (q + 0.55 + 0.4 * rng.random() * (seg == 1)) / seg
                        d.line([(x + math.cos(ang) * ln * t1, y + math.sin(ang) * ln * t1),
                                (x + math.cos(ang + rng.uniform(-.4, .4)) * ln * t2, y + math.sin(ang + rng.uniform(-.4, .4)) * ln * t2)],
                               fill=col + (a,), width=rng.choice([1, 1, 2]))
                else:  # ворсинка: тонкая и закрученная
                    self._hair(d, col, 5, 16, alpha=(a - 40, a))
            if rng.random() < _fi(e["pw"], [(0, 0), (25, .1), (50, .2), (80, .3), (100, .4)]):
                self._hair(d, (15, 15, 15) if rng.random() < .6 else (240, 240, 240), 8, 28)
        im = im.filter(ImageFilter.GaussianBlur(0.45))
        e = self.fx["white"]
        if e["on"]:  # белый шум: яркие волоски-завитки и белые точки (без размытия — чёткие, как в CapCut)
            d = ImageDraw.Draw(im)
            hi = _fn(e["pw"], [(0, 0), (25, 1), (50, 2), (80, 3), (100, 4)])
            hi = int(hi * self.share) + (1 if rng.random() < (hi * self.share) % 1 else 0)
            for _ in range(rng.randint(max(0, hi - 1) if hi > 1 else 0, hi)):
                if rng.random() < 0.85:
                    self._hair(d, (255, 255, 255), 35, 95, alpha=(225, 255), width=2)
            lo = _fn(e["pw"], [(0, 0), (25, 1), (50, 2), (80, 3), (100, 4)])
            for _ in range(int(rng.randint(lo, 4 * lo) * self.share + rng.random())):
                x, y, r = rng.uniform(0, w), rng.uniform(0, h), rng.choice([1.3, 1.6, 1.9, 2.4])
                d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 255, rng.randint(190, 255)))
        return im  # хлопья винтажного шума — в frame(): у каждого своя короткая жизнь, без общего мигания узором

    def _hair(self, d, col, lo, hi, alpha=(170, 235), width=1):
        rng = self.rng
        x, y = rng.uniform(0, FX_LAYER_W), rng.uniform(0, FX_LAYER_H)
        ang, ln = rng.uniform(0, 2 * math.pi), rng.uniform(lo, hi)
        curl, ph = rng.uniform(2, 9), rng.uniform(0, 6)
        pts = []
        for k in range(18):
            t = k / 17
            bx, by = x + math.cos(ang) * ln * t, y + math.sin(ang) * ln * t
            off = math.sin(t * curl + ph) * ln * 0.18
            pts.append((bx - math.sin(ang) * off, by + math.cos(ang) * off))
        d.line(pts, fill=col + (rng.randint(*alpha),), width=width, joint="curve")

    def frame(self):
        from PIL import Image, ImageDraw
        rng = self.rng
        # пыль и белый шум — три независимых слоя, у каждого своя случайная длина жизни:
        # точки меняются вразнобой, а не всем узором разом через ровные промежутки
        if not hasattr(self, "subs"):
            self.share, self.subs = 1 / 3, [[None, 0] for _ in range(3)]
        hold = self._hold()
        for sub in self.subs:
            if sub[1] <= 0:
                sub[0], sub[1] = self._pattern(), rng.randint(max(1, hold // 2), max(1, hold * 2))
            sub[1] -= 1
        im = self.subs[0][0].copy()
        for sub in self.subs[1:]:
            im = Image.alpha_composite(im, sub[0])
        e = self.fx["vintage"]
        if e["on"]:  # мелкие мягкие хлопья: появляются по одному в случайный момент, живут 2–6 кадров и гаснут
            from PIL import ImageFilter
            if not hasattr(self, "flakes"):
                self.flakes = []
            rate = _fi(e["pw"], [(0, .5), (25, 1.1), (50, 2.0), (80, 3.4), (100, 4.8)]) * _fi(e["sp"], [(0, .5), (50, 1.0), (100, 1.6)])
            for _ in range(int(rate) + (1 if rng.random() < rate - int(rate) else 0)):
                life = rng.randint(2, 6)
                self.flakes.append([rng.uniform(0, FX_LAYER_W), rng.uniform(0, FX_LAYER_H), rng.uniform(0.9, 2.4), life, life, rng.randint(140, 220)])
            if self.flakes:
                soft = Image.new("RGBA", im.size, (0, 0, 0, 0))
                sd = ImageDraw.Draw(soft)
                for f in self.flakes:
                    x, y, r, left, life, a = f
                    k = left / life
                    sd.ellipse([x - r, y - r * 0.85, x + r, y + r * 0.85], fill=(255, 250, 240, int(a * k)))
                    f[3] -= 1
                im = Image.alpha_composite(im, soft.filter(ImageFilter.GaussianBlur(1.1)))
                self.flakes = [f for f in self.flakes if f[3] > 0]
        if e["on"]:  # вертикальные царапины: живут несколько кадров и чуть дрожат
            if rng.random() < _fi(e["pw"], [(0, .02), (25, .04), (50, .08), (80, .14), (100, .2)]):
                self.lines.append([rng.uniform(0, FX_LAYER_W), rng.randint(6, 40), rng.choice([(235, 230, 220), (40, 35, 30)]), rng.randint(50, 110)])
            d = ImageDraw.Draw(im)
            for ln in self.lines:
                ln[0] += rng.uniform(-0.8, 0.8)
                ln[1] -= 1
                d.line([(ln[0], 0), (ln[0] + rng.uniform(-1, 1), FX_LAYER_H)], fill=ln[2] + (ln[3],), width=1)
            self.lines = [ln for ln in self.lines if ln[1] > 0]
        e = self.fx["vhs"]
        if e["on"]:  # полоса трекинга: изредка проезжает сверху вниз
            if self.band is None and rng.random() < _fi(e["pw"], [(0, .005), (25, .01), (50, .02), (80, .04), (100, .06)]):
                self.band = [rng.uniform(-20, FX_LAYER_H * 0.5), rng.uniform(4, 9), rng.randint(5, 12)]
            if self.band:
                y, hh, life = self.band
                d = ImageDraw.Draw(im)
                for k in range(int(hh)):
                    d.line([(0, y + k), (FX_LAYER_W, y + k)], fill=(235, 235, 235, rng.randint(15, 55)), width=1)
                for _ in range(30):
                    x = rng.uniform(0, FX_LAYER_W)
                    d.line([(x, y + rng.uniform(0, hh)), (x + rng.uniform(4, 30), y + rng.uniform(0, hh))], fill=(255, 255, 255, rng.randint(40, 120)))
                self.band = None if life <= 1 else [y + rng.uniform(6, 14), hh, life - 1]
        return im


def fx_layer(fx):
    """Живой слой на FX_SECONDS секунд (прозрачный фон, полкадра) — рисуется один раз на набор настроек, лежит в data/fx."""
    import random
    if not any(fx[k]["on"] for k in FX_ANIMATED):
        return None
    key = hashlib.md5(repr(["v3", FX_SECONDS] + [(k, fx[k]) for k in FX_ANIMATED if fx[k]["on"]]).encode()).hexdigest()[:8]
    d = os.path.join(data_dir(), "fx")
    path = os.path.join(d, f"layer_{key}.mov")
    with _FX_LOCK:
        if os.path.exists(path) and os.path.getsize(path) > 1000:
            return path
        os.makedirs(d, exist_ok=True)
        lay = _Layer(fx, random.Random(int(key, 16)))
        tmp = path + ".tmp.mov"
        p = subprocess.Popen([ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{FX_LAYER_W}x{FX_LAYER_H}",
                              "-r", str(FPS), "-i", "-", "-c:v", "qtrle", tmp], stdin=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        try:
            for _ in range(FX_SECONDS * FPS):
                p.stdin.write(lay.frame().tobytes())
            p.stdin.close()
            if p.wait() != 0:
                raise RuntimeError(p.stderr.read().decode(errors="replace")[:300])
        finally:
            if p.poll() is None:
                p.kill()
        os.replace(tmp, path)
        try:  # каждый сдвиг ползунка — свой слой; храним последние 12
            old = sorted((os.path.join(d, x) for x in os.listdir(d) if x.startswith("layer_") and x.endswith(".mov")), key=os.path.getmtime)
            for x in old[:-12]:
                os.remove(x)
        except OSError:
            pass
        log("эффекты: живой слой готов")
        return path


def fx_filter(seed=0, fx=None, grade=True, size=None):
    """(доп. входы ffmpeg, filter_complex с выходом [v]) для эффектов поверх [0:v]; эффектов нет — (None, None).
    grade=False — без цвета и свечения: у неподвижных картинок они уже наложены на саму картинку (grade_image), это в десятки раз дешевле."""
    fx = FX if fx is None else fx
    if not grade and fx:
        fx = {**fx, "grade": {**(fx.get("grade") or {}), "on": False}, "glow": {**(fx.get("glow") or {}), "on": False}}
    if not fx_on(fx):
        return None, None
    pre = ["format=yuv420p"]
    e = fx["film"]
    if e["on"]:  # цвет старой плёнки
        m = _fi(e["pw"], [(0, .15), (25, .35), (50, .6), (80, .85), (100, 1.0)])
        if e["tone"] == "sepia":
            S = ((.393, .769, .189), (.349, .686, .168), (.272, .534, .131))
            c = [[(1 - m) * (1 if i == j else 0) + m * S[i][j] for j in range(3)] for i in range(3)]
            pre.append("colorchannelmixer=rr={:.3f}:rg={:.3f}:rb={:.3f}:gr={:.3f}:gg={:.3f}:gb={:.3f}:br={:.3f}:bg={:.3f}:bb={:.3f}"
                       .format(*[c[i][j] for i in range(3) for j in range(3)]))
        elif e["tone"] == "bw":
            pre.append(f"hue=s={1 - m:.2f}")
        else:
            pre.append(f"eq=saturation={1 - 0.45 * m:.2f}:contrast={1 - 0.12 * m:.2f}")
        lift = _fi(e["pw"], [(0, .01), (25, .025), (50, .05), (80, .075), (100, .09)])
        pre.append(f"curves=all='0/{lift:.3f} 1/{1 - lift:.3f}'")
    e = fx["vhs"]
    if e["on"]:  # сдвиг цветов
        sh = max(1, _fn(e["pw"], [(0, 1), (25, 2), (50, 4), (80, 6), (100, 8)]))
        pre.append(f"rgbashift=rh=-{sh}:bh={sh}")
    post = []
    e = fx["vintage"]
    if e["on"] and e.get("fl", 0) > 0:  # мерцание яркости — свой ползунок; 20 (по умолчанию) втрое тише, чем было
        a = 0.03 * e["fl"] / 100
        f = _fi(e["sp"], [(0, .5), (50, 1.0), (100, 1.5)])
        post.append(f"eq=brightness='{a:.4f}*(sin(t*{11.3 * f:.2f})+0.6*sin(t*{19.7 * f:.2f}+1.3))':eval=frame")
    e = fx["vignette"]
    if e["on"]:
        post.append(f"vignette=angle={_fi(e['pw'], [(0, .3), (25, .45), (50, .6), (80, .78), (100, .95)]):.3f}")
    e = fx["vhs"]
    if e["on"]:  # строки развёртки
        post.append(f"drawgrid=w=iw:h=4:t=1:c=black@{_fi(e['pw'], [(0, .03), (25, .05), (50, .09), (80, .14), (100, .18)]):.3f}")
    if fx["grade"]["on"]:  # цвет ролика (пресет); .cube и свечение — ниже, им нужен split
        pre += grade_filters(fx["grade"])
    gfr, gcur = grade_graph(fx, "[p0]", size)
    head = f"[0:v]{','.join(pre)}[p0]" + "".join(";" + x for x in gfr)
    inputs, layer = [], fx_layer(fx)
    if layer:
        off = (seed * 0.37) % FX_SECONDS  # у каждого клипа своё место в петле — слой не повторяется на стыках
        inputs = ["-stream_loop", "-1", "-ss", f"{off:.2f}", "-i", layer]
        base = f"{head};[1:v]scale={W}:{H},format=rgba[o];{gcur}[o]overlay=shortest=1:format=auto[l1]"
    else:
        base = f"{head};{gcur}null[l1]"
    frags, cur = [], "[l1]"
    for k in OVL_KINDS:  # свои оверлеи: ваши mp4 с шумами, режим зависит от фона файла
        e = fx.get(k) or {}
        if not _ovl_ready(e):
            continue
        off = (seed * 0.37 + OVL_KINDS.index(k) * 1.7) % max(1.0, float(e.get("dur") or 8))  # у каждого клипа своё место в петле
        inputs += ["-stream_loop", "-1", "-ss", f"{off:.2f}", "-i", e["file"]]
        idx = len(inputs) // 6
        mode = overlay_mode(e)
        spd = _fi(e["sp"], [(0, .5), (50, 1.0), (100, 2.0)])
        op = max(0.0, min(1.0, e["pw"] / 100.0))
        src = f"[{idx}:v]setpts=PTS/{spd:.3f},scale={W}:{H}"
        out = f"[o{idx}]"
        if mode == "chroma":  # зелёный фон: вырезаем, чистим зелёную кайму
            frags.append(f"{src},format=rgba,chromakey=color=0x00FF00:similarity=0.30:blend=0.10,despill=type=green:mix=0.6:expand=0.2,"
                         f"colorchannelmixer=aa={op:.3f}[k{idx}]")
            frags.append(f"{cur}[k{idx}]overlay=shortest=1:format=auto{out}")
        else:
            lv = ""
            if e.get("clean"):  # выравнивание фона файла: углы и серые пятна не затемняют кадр
                lv = ",colorlevels=rimax=0.86:gimax=0.86:bimax=0.86" if mode == "multiply" else (
                    ",colorlevels=rimin=0.07:gimin=0.07:bimin=0.07" if mode == "screen" else "")
            frags.append(f"{src},format=gbrp{lv}[k{idx}]")
            frags.append(f"{cur}scale={W}:{H},format=gbrp[b{idx}];[b{idx}][k{idx}]blend=all_mode={mode}:all_opacity={op:.3f}:shortest=1{out}")
        cur = out
    fc = base + "".join(";" + x for x in frags) + f";{cur}null" + "".join("," + x for x in post) + ",format=yuv420p[v]"
    return inputs, fc


_OVL_DET = {}


def overlay_mode(e):
    """Режим наложения для файла. Фон чёрный/белый/зелёный определяется по самому файлу и не зависит от выбора в списке:
    неверный режим портит кадр (белый фон в «светлых на чёрном» засвечивает, чёрный в «тёмных на белом» чернит).
    Выбор в списке действует только для серого фона."""
    f = e.get("file") or ""
    det = _OVL_DET.get(f)
    if det is None:
        try:
            det = _OVL_DET[f] = overlay_detect(f)
        except Exception:
            det = "overlay"
    if det in ("multiply", "screen", "chroma"):
        return det
    return e.get("mode") if e.get("mode") in ("overlay", "multiply", "screen") else "overlay"


def overlay_detect(path):
    """Режим наложения по фону файла: зелёный → chroma, белый → multiply, чёрный → screen, серый → overlay."""
    tmp = path + ".probe.png"
    try:
        run_ffmpeg(["-ss", "1", "-i", path, "-frames:v", "1", "-vf", "scale=96:54", tmp])
        from PIL import Image
        im = Image.open(tmp).convert("RGB")
        px = sorted(im.getdata(), key=lambda p: sum(p))
        r, g, b = px[len(px) // 2]
        if g > 100 and g > r * 1.3 and g > b * 1.3:
            return "chroma"
        lum = (r + g + b) / 3
        return "multiply" if lum > 200 else ("screen" if lum < 45 else "overlay")
    except Exception:
        return "multiply"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


OVL_BUILTIN = [  # (файл в папке overlays, название, режим, выровнять фон)
    ("white_noise.mp4", "Белый шум: волоски и точки", "screen", True),
    ("black_noise.mp4", "Тёмный шум: соринки и ворсинки", "multiply", True),
    ("noise2.mp4", "Шум: редкие светлые точки", "screen", False),
    ("dust_fall.mp4", "Падающая пыль (яркая)", "screen", False),
    ("dust_fall_soft.mp4", "Падающая пыль (слабая)", "screen", False),
    ("stars.mp4", "Звёзды и искры", "screen", False)]


def overlay_builtin_dir():
    for d in (os.path.join(getattr(sys, "_MEIPASS", app_dir()), "overlays"), os.path.join(app_dir(), "overlays")):
        if os.path.isdir(d):
            return d
    return os.path.join(app_dir(), "overlays")


def overlay_builtin_list():
    d = overlay_builtin_dir()
    return [{"id": f, "name": n, "mode": m, "clean": c} for f, n, m, c in OVL_BUILTIN if os.path.isfile(os.path.join(d, f))]


def overlay_builtin(fid):
    for f, n, m, c in OVL_BUILTIN:
        if f == fid:
            path, dur, _mode, _n = overlay_prepare(os.path.join(overlay_builtin_dir(), f))
            return path, dur, m, n, c
    raise RuntimeError("Такого готового шума нет.")


def overlay_prepare(src):
    """Ваш mp4 / mov с шумами → папка data/overlays: 1920×1080, 25 к/с, без звука, до 60 с. → (путь, длина, режим, имя)."""
    if not os.path.isfile(src):
        raise RuntimeError("Файл не найден.")
    h = hashlib.sha1()
    with open(src, "rb") as f:
        h.update(f.read(1 << 20))
    h.update(str(os.path.getsize(src)).encode())
    d = os.path.join(data_dir(), "overlays")
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, h.hexdigest()[:12] + ".mp4")
    if not (os.path.isfile(dst) and os.path.getsize(dst) > 1000):
        tmp = dst + ".tmp.mp4"
        run_ffmpeg(["-i", src, "-an", "-t", "60", "-vf", f"scale={W}:{H}:flags=lanczos,fps={FPS}", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "12", "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp])
        os.replace(tmp, dst)
    return dst, round(audio_duration(dst), 2), overlay_detect(dst), os.path.splitext(os.path.basename(src))[0][:60]


def apply_fx(clip, seed=0, grade=True):
    """Эффекты на готовый клип (на месте). Ошибка — клип остаётся без эффекта, ролик не падает."""
    inputs, fc = fx_filter(seed, None, grade)
    if not fc:
        return clip
    out = clip + ".fx.mp4"
    try:
        run_ffmpeg(["-i", clip, *inputs, "-filter_complex", fc, "-map", "[v]", "-an", *venc(crf_clip()), "-pix_fmt", "yuv420p", out])
        os.replace(out, clip)
    except Exception as e:
        log(f"эффекты: {os.path.basename(clip)} — {str(e)[:200]}")
        try:
            os.remove(out)
        except OSError:
            pass
    return clip


# ============ цвет и свет: грейд (пресеты и .cube), свечение, кино-полосы по моментам ============

GRADE_PRESETS = ("none", "warm", "cold", "grim", "archive", "cinema", "faded")
BARS_MODES = ("off", "all", "moments")
LUT_DIR = "luts"


def lut_prepare(src):
    """Свой грейд .cube → папка data/luts под коротким именем (путь в фильтре без пробелов и кириллицы). → (путь, имя).
    Нужен именно 3D-грейд (LUT_3D_SIZE): одномерные таблицы ffmpeg в lut3d не принимает."""
    if not os.path.isfile(src):
        raise RuntimeError("Файл не найден.")
    if os.path.getsize(src) > 60 * 1024 * 1024:
        raise RuntimeError("Файл слишком большой для грейда.")
    with open(src, "rb") as f:
        head = f.read(4096).decode("utf-8", errors="replace")
    if "LUT_3D_SIZE" not in head:
        raise RuntimeError("Это не 3D-грейд: в файле нет строки LUT_3D_SIZE. Нужен .cube для цветокоррекции (3D LUT).")
    h = hashlib.sha1()
    with open(src, "rb") as f:
        h.update(f.read(1 << 20))
    h.update(str(os.path.getsize(src)).encode())
    d = os.path.join(data_dir(), LUT_DIR)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, h.hexdigest()[:12] + ".cube")
    if not os.path.isfile(dst):
        shutil.copyfile(src, dst + ".tmp")
        os.replace(dst + ".tmp", dst)
    return dst, os.path.splitext(os.path.basename(src))[0][:60]


def _lut_ok(e):
    f = e.get("lut") or ""
    return bool(f) and os.path.isfile(f)


def _ff_opt_path(p):
    """Путь внутри фильтра ffmpeg: слэши прямые, двоеточие диска экранируется, всё в кавычках."""
    return "'" + str(p).replace("\\", "/").replace(":", "\\:").replace("'", "") + "'"


def grade_filters(e):
    """Пресет цвета → цепочка фильтров. Все числа тянутся от нейтрали пропорционально силе m (0..1)."""
    p, m = e.get("preset"), max(0.0, min(1.0, float(e.get("pw", 60)) / 100.0))
    if p == "warm":
        return [f"colorbalance=rs={.08 * m:.3f}:gs={.02 * m:.3f}:bs={-.10 * m:.3f}:rm={.10 * m:.3f}:gm={.03 * m:.3f}:bm={-.10 * m:.3f}:rh={.05 * m:.3f}:bh={-.06 * m:.3f}",
                f"eq=saturation={1 + .08 * m:.3f}"]
    if p == "cold":
        return [f"colorbalance=rs={-.06 * m:.3f}:bs={.10 * m:.3f}:rm={-.08 * m:.3f}:bm={.10 * m:.3f}:rh={-.04 * m:.3f}:bh={.06 * m:.3f}",
                f"eq=saturation={1 - .05 * m:.3f}"]
    if p == "grim":
        return [f"eq=saturation={1 - .38 * m:.3f}:contrast={1 + .14 * m:.3f}:brightness={-.05 * m:.3f}",
                f"colorbalance=rm={-.03 * m:.3f}:bm={.05 * m:.3f}"]
    if p == "archive":
        k = .75 * m
        S = ((.393, .769, .189), (.349, .686, .168), (.272, .534, .131))
        c = [[(1 - k) * (1 if i == j else 0) + k * S[i][j] for j in range(3)] for i in range(3)]
        lift = .05 * m
        return ["colorchannelmixer=rr={:.3f}:rg={:.3f}:rb={:.3f}:gr={:.3f}:gg={:.3f}:gb={:.3f}:br={:.3f}:bg={:.3f}:bb={:.3f}".format(*[c[i][j] for i in range(3) for j in range(3)]),
                f"eq=saturation={1 - .15 * m:.3f}:contrast={1 - .08 * m:.3f}", f"curves=all='0/{lift:.3f} 1/{1 - lift * .6:.3f}'"]
    if p == "cinema":
        return [f"colorbalance=rs={-.10 * m:.3f}:gs={-.02 * m:.3f}:bs={.12 * m:.3f}:rm={-.03 * m:.3f}:bm={.04 * m:.3f}:rh={.12 * m:.3f}:gh={.03 * m:.3f}:bh={-.10 * m:.3f}",
                f"eq=contrast={1 + .10 * m:.3f}:saturation={1 + .06 * m:.3f}"]
    if p == "faded":
        return [f"eq=saturation={1 - .38 * m:.3f}:contrast={1 - .14 * m:.3f}", f"curves=all='0/{.07 * m:.3f} 1/{1 - .04 * m:.3f}'"]
    return []


def grade_graph(fx, src="[p0]", size=None):
    """Части графа ffmpeg для .cube и свечения (им нужен split): → (список фрагментов, метка результата)."""
    frags, cur = [], src
    e = fx.get("grade") or {}
    if e.get("on") and _lut_ok(e):
        m = max(0.0, min(1.0, float(e.get("pw", 60)) / 100.0))
        frags.append(f"{cur}split[la][lb];[lb]format=gbrp,lut3d=file={_ff_opt_path(e['lut'])}:interp=tetrahedral,format=yuv420p[lc];"
                     f"[la][lc]blend=all_expr='A*{1 - m:.3f}+B*{m:.3f}'[p1]")
        cur = "[p1]"
    e = fx.get("glow") or {}
    if e.get("on"):
        sw, sh = size or (W, H)
        op = _fi(e.get("pw", 40), [(0, .0), (50, .38), (100, .85)])
        frags.append(f"{cur}split[ga][gb];[ga]format=gbrp[ga2];[gb]format=gbrp,curves=all='0/0 0.5/0.03 1/1',scale={max(2, sw // 4)}:{max(2, sh // 4)},gblur=sigma=5,scale={sw}:{sh}:flags=bicubic,format=gbrp[gc];"
                     f"[ga2][gc]blend=all_mode=screen:all_opacity={op:.3f},format=yuv420p[p2]")
        cur = "[p2]"
    return frags, cur


def bars_settings(raw):
    """Кино-полосы из настроек: {"mode": off|all|moments, "th" 4..20 (% высоты на полосу), "sm" 0,3..2 с, "auto", "moments": [{text, on, pos}]}."""
    v = raw if isinstance(raw, dict) else {}
    try:
        th = max(4, min(20, int(round(float(v.get("th", 12))))))
    except (TypeError, ValueError):
        th = 12
    try:
        sm = max(0.3, min(2.0, float(v.get("sm", 0.8))))
    except (TypeError, ValueError):
        sm = 0.8
    ms = []
    for m in (v.get("moments") or [])[:30]:
        if not isinstance(m, dict):
            continue
        t = " ".join(str(m.get("text") or "").split())[:300]
        if not t:
            continue
        try:
            pos = max(0.0, min(1.0, float(m.get("pos"))))
        except (TypeError, ValueError):
            pos = None
        ms.append({"text": t, "on": m.get("on", True) is not False, "pos": pos, "why": str(m.get("why") or "")[:60]})
    return {"mode": v.get("mode") if v.get("mode") in BARS_MODES else "off", "th": th, "sm": round(sm, 2), "auto": v.get("auto", True) is not False, "moments": ms}


MOMENTS_SYSTEM = """Ты монтажёр документальных роликов. В тексте озвучки найди самые эмоциональные и драматичные места: потеря, смерть, признание, правда, поворот сюжета, кульминация, шок. В этих местах на несколько секунд выезжают кино-полосы.
Верни только JSON: {"moments":[{"text":"точная цитата из текста, 5–14 слов подряд","why":"3–6 слов, чем место драматично"}]}
Правила: цитата дословно из текста, ничего не меняй и не склеивай из разных мест. Не больше %d мест. Места разнесены по ролику, не подряд. Выбирай только действительно сильные места: лучше меньше, чем много. Если таких нет — верни пустой список."""


def find_moments(llm, text, duration=None, limit=None):
    """Драматичные места по тексту озвучки → [{"text", "why", "pos"}], pos — доля текста (0..1), где фраза стоит."""
    text = (text or "").strip()
    if len(text.split()) < 40:
        return []
    words = len(text.split())
    n = limit or max(2, min(max(6, int((duration or 0) / 600)), int(round((duration / 180.0) if duration else words / 450.0))))
    items = sfx.chunk_items(llm, lambda per: MOMENTS_SYSTEM % per, text, n, "moments", 900)
    keys, idx = [], []  # текст как цепочка букв и цифр: ищем цитату без оглядки на пробелы и знаки
    for i, ch in enumerate(text.lower()):
        if ch.isalnum():
            keys.append(ch)
            idx.append(i)
    flat = "".join(keys)
    out = []
    for it in items or []:
        q = " ".join(str((it or {}).get("text") if isinstance(it, dict) else it or "").split())
        qk = "".join(ch for ch in q.lower() if ch.isalnum())
        if len(qk) < 12:
            continue
        at = sfx.find_near(flat, idx, qk, (it or {}).get("_off", 0) if isinstance(it, dict) else 0)
        if at < 0:
            continue
        pos = idx[at] / max(1, len(text))
        if any(abs(pos - o["pos"]) < 0.04 for o in out):
            continue
        out.append({"text": q, "why": str((it or {}).get("why") or "")[:60] if isinstance(it, dict) else "", "pos": round(pos, 4), "on": True})
    out.sort(key=lambda o: o["pos"])
    return out[:int(n * 1.5) + 2]


def locate_phrase(words, phrase):
    """Где в озвучке звучит фраза → (начало, конец) в секундах или None. words — распознанные слова со временем."""
    rk = [subs_style._key(str(w.get("text", ""))) for w in words or []]
    pk = [k for k in (subs_style._key(t) for t in str(phrase).split()) if k]
    n = len(pk)
    if n == 0 or not rk:
        return None
    pset = set(pk)
    best, bi = 0, None
    for i in range(len(rk)):
        sc = sum(1 for k in rk[i:i + n + 2] if k in pset)
        if sc > best:
            best, bi = sc, i
    if bi is None or best < max(2, 0.6 * n):
        return None
    win = range(bi, min(len(rk), bi + n + 2))
    hit = [j for j in win if rk[j] in pset]
    return float(words[hit[0]]["start"]), float(words[hit[-1]]["end"])


def bars_resolve(bars, words, total, llm=None, text=None):
    """Настройки полос + слова озвучки → то, что нужно монтажу: {"mode","th","sm","segs":[[от, до], …]} (секунды).
    «По моментам» без списка — фразы ищет нейросеть по тексту озвучки (если включено «авто»)."""
    b = bars_settings(bars)
    if b["mode"] == "off":
        return None
    if b["mode"] == "all":
        return {"mode": "all", "th": b["th"], "sm": b["sm"], "segs": []}
    ms = [m for m in b["moments"] if m["on"]]
    if not ms and b["auto"] and llm is not None:
        try:
            full = text or " ".join(str(w.get("text", "")) for w in words or [])
            ms = find_moments(llm, full, total)
            log(f"кино-полосы: нейросеть нашла {len(ms)} мест")
        except (Cancelled, SystemExit):
            raise
        except Exception as e:
            log(f"кино-полосы: места найти не вышло ({str(e)[:150]}) — полосы не ставлю")
    d, segs = b["sm"], []
    for m in ms:
        loc = locate_phrase(words, m["text"])
        if not loc and m.get("pos") is not None and total:
            c = m["pos"] * total  # слов нет — по положению фразы в тексте (грубо)
            loc = (c, c + 4.0)
        if not loc:
            log(f"кино-полосы: фраза не найдена в озвучке — «{m['text'][:60]}»")
            continue
        a = max(0.0, loc[0] - d * 0.5)
        e = min(total, loc[1] + 0.5 + d * 0.5) if total else loc[1] + 0.5 + d * 0.5
        e = max(e, a + 2 * d + 1.0)  # короче нельзя: полосы не успеют выехать и уйти
        segs.append([a, e])
    segs.sort()
    merged = []
    for a, e in segs:
        if merged and a - merged[-1][1] < 0.6:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([a, e])
    log(f"кино-полосы: {len(merged)} мест" + (": " + ", ".join(f"{a:.0f}–{e:.0f} с" for a, e in merged) if merged else ""))
    return {"mode": "moments", "th": b["th"], "sm": b["sm"], "segs": [[round(a, 2), round(e, 2)] for a, e in merged]}


def bars_expr(segs, d):
    """Выражение ffmpeg 0..1: насколько полосы выехали в момент t. Плавный старт и плавное торможение (smoothstep)."""
    parts = []
    for a, e in segs:
        x = f"clip(min((t-{a:.3f})/{d:.3f},({e:.3f}-t)/{d:.3f}),0,1)"
        parts.append(f"({x})*({x})*(3-2*({x}))")
    if not parts:
        return "0"
    expr = parts[0]
    for p in parts[1:]:
        expr = f"max({expr},{p})"
    return expr


# ============ вставки из пакета: прозрачные клипы из чата с графикой на нужных фразах ============

OVL_PACK_TYPES = ("date", "num", "place", "quote", "name", "other")
OVL_PACK_DIR = "packs"
OVL_X = ("left", "center", "right")
OVL_Y = ("top", "middle", "bottom")
_OVL_TYPE_PREFIX = (("date", "date"), ("num", "num"), ("place", "place"), ("quote", "quote"), ("name", "name"))


def overlay_type_of(fname, given=None):
    if given in OVL_PACK_TYPES:
        return given
    base = os.path.basename(str(fname)).lower()
    for pre, t in _OVL_TYPE_PREFIX:
        if base.startswith(pre + "_") or base.startswith(pre + "-"):
            return t
    return "other"


def _rel_ok(rel):
    """Путь из плана — только вниз по папкам пакета: без «..» и абсолютных."""
    p = str(rel or "").replace("\\", "/").strip()
    if not p or p.startswith("/") or re.match(r"^[A-Za-z]:", p) or any(x == ".." for x in p.split("/")):
        return ""
    return p


def _pos_val(v, words):
    if isinstance(v, str) and v in words:
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    return None


def overlays_settings(raw):
    """Вставки из пакета в настройках: {"pack": папка, "name", "size", "on", "items": [{id, file, phrase, dur, x, y, type, at, sound, sound_db, snd, on, clip_dur, w, h}]}."""
    v = raw if isinstance(raw, dict) else {}
    items = []
    for i, it in enumerate((v.get("items") or [])[:300]):
        if not isinstance(it, dict):
            continue
        rel = _rel_ok(it.get("file"))
        phrase = " ".join(str(it.get("phrase") or "").split())[:300]
        if not rel:
            continue
        try:
            dur = max(0.5, min(60.0, float(it.get("dur")))) if it.get("dur") not in (None, "") else None
        except (TypeError, ValueError):
            dur = None
        try:
            cd = max(0.0, float(it.get("clip_dur") or 0))
        except (TypeError, ValueError):
            cd = 0.0
        try:
            sdb = max(-40.0, min(6.0, float(it.get("sound_db", -12))))
        except (TypeError, ValueError):
            sdb = -12.0
        items.append({"id": str(it.get("id") or f"o{i + 1}")[:40], "file": rel, "name": os.path.basename(rel), "phrase": phrase, "dur": dur if dur else (round(cd, 2) or 3.0),
                      "x": _pos_val(it.get("x"), OVL_X), "y": _pos_val(it.get("y"), OVL_Y), "type": overlay_type_of(rel, it.get("type")),
                      "at": "end" if it.get("at") == "end" else "start", "sound": _rel_ok(it.get("sound")), "sound_db": round(sdb, 1), "snd": bool(it.get("snd")),
                      "on": it.get("on", True) is not False, "clip_dur": round(cd, 2), "w": int(it.get("w") or 0), "h": int(it.get("h") or 0)})
    return {"pack": str(v.get("pack") or ""), "name": str(v.get("name") or "")[:120], "size": round(float(v.get("size") or 0), 1) if isinstance(v.get("size"), (int, float)) else 0.0,
            "on": v.get("on", True) is not False, "items": items}


def _probe_clip(path):
    """Размер, длина, есть ли прозрачность — из ffprobe."""
    r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,pix_fmt,duration:format=duration",
                        "-of", "json", path], capture_output=True, text=True, creationflags=NO_WINDOW)
    d = json.loads(r.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    dur = 0.0
    for v in (st.get("duration"), (d.get("format") or {}).get("duration")):
        try:
            dur = float(v)
            break
        except (TypeError, ValueError):
            continue
    pf = str(st.get("pix_fmt") or "")
    alpha = bool(re.match(r"^(yuva|rgba|bgra|argb|abgr|gbrap|ayuv|ya)", pf)) or str(path).lower().endswith(".webm")  # у webm прозрачность видна только декодеру libvpx
    return {"w": int(st.get("width") or 0), "h": int(st.get("height") or 0), "dur": round(dur, 2), "alpha": alpha}


def _clip_in(path):
    """Входные ключи для клипа: webm с прозрачностью ffmpeg читает без альфы, пока не указан декодер libvpx."""
    return ["-c:v", "libvpx-vp9"] if str(path).lower().endswith(".webm") else []


def _pack_extract(zpath):
    """Архив пакета → data/packs/<отпечаток>. Пути внутри архива проверяются: наружу из папки ничего не пишется."""
    import zipfile
    st = os.stat(zpath)
    key = hashlib.sha1(f"{os.path.abspath(zpath)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:12]
    root = os.path.join(data_dir(), OVL_PACK_DIR)
    dst = os.path.join(root, key)
    done = os.path.join(dst, ".ok")
    if os.path.isfile(done):
        return dst
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(dst, exist_ok=True)
    total = 0
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = _rel_ok(info.filename)
            if not rel:
                continue
            total += info.file_size
            if total > 6 * 1024 ** 3:
                raise RuntimeError("Пакет слишком большой (больше 6 ГБ).")
            out = os.path.join(dst, *rel.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(info) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)
    with open(done, "w") as f:
        f.write("1")
    try:  # старые распакованные пакеты не копим: оставляем 6 последних
        old = sorted((os.path.join(root, x) for x in os.listdir(root) if os.path.isdir(os.path.join(root, x))), key=os.path.getmtime)
        for x in old[:-6]:
            if os.path.abspath(x) != os.path.abspath(dst):
                shutil.rmtree(x, ignore_errors=True)
    except OSError:
        pass
    return dst


def _find_plan(d):
    """overlays.json в корне папки пакета или на один уровень глубже (архив со вложенной папкой)."""
    p = os.path.join(d, "overlays.json")
    if os.path.isfile(p):
        return d, p
    for x in sorted(os.listdir(d)):
        q = os.path.join(d, x, "overlays.json")
        if os.path.isdir(os.path.join(d, x)) and os.path.isfile(q):
            return os.path.join(d, x), q
    return d, None


def overlay_thumb(pack_dir, it, out=None):
    """Миниатюра вставки: кадр клипа на тёмном фоне, 320×180 (кэш в папке пакета)."""
    out = out or os.path.join(pack_dir, ".thumbs", re.sub(r"[^\w\-]+", "_", it["id"]) + ".jpg")
    if os.path.isfile(out) and os.path.getsize(out) > 100:
        return out
    os.makedirs(os.path.dirname(out), exist_ok=True)
    clip = os.path.join(pack_dir, *it["file"].split("/"))
    t = max(0.0, min(float(it.get("clip_dur") or 1.0) * 0.6, max(0.0, float(it.get("clip_dur") or 1.0) - 0.1)))
    run_ffmpeg(["-f", "lavfi", "-i", f"color=c=0x2c3541:s={W}x{H}", "-ss", f"{t:.2f}", *_clip_in(clip), "-i", clip, "-filter_complex", f"[0:v][1:v]overlay=format=auto,scale=320:180",
                "-frames:v", "1", "-q:v", "4", out])
    return out


def overlay_pack_open(path):
    """Пакет (.zip, папка или сам overlays.json) → настройки вставок + список замечаний. Клипы проверяются ffprobe."""
    p = str(path or "")
    if not os.path.exists(p):
        raise RuntimeError("Файл не найден.")
    if os.path.isdir(p):
        base = p
    elif p.lower().endswith(".zip"):
        base = _pack_extract(p)
    elif p.lower().endswith(".json"):
        base = os.path.dirname(os.path.abspath(p))
    else:
        raise RuntimeError("Нужен архив пакета (.zip) или папка с overlays.json.")
    pack, plan = _find_plan(base)
    if not plan:
        raise RuntimeError("В пакете нет файла overlays.json — это не пакет вставок.")
    with open(plan, encoding="utf-8-sig") as f:
        data = json.load(f)
    lst = data.get("overlays") if isinstance(data, dict) else None
    if not isinstance(lst, list) or not lst:
        raise RuntimeError("В overlays.json нет списка вставок (overlays).")
    problems, items = [], []
    for i, it in enumerate(lst):
        if not isinstance(it, dict):
            continue
        rel = _rel_ok(it.get("file"))
        if not rel or not os.path.isfile(os.path.join(pack, *rel.split("/"))):
            problems.append(f"вставка {i + 1}: нет файла «{it.get('file')}»")
            continue
        if rel.lower().endswith(_PACK_BAD):
            problems.append(f"вставка {i + 1}: формат «{os.path.splitext(rel)[1]}» не подходит")
            continue
        if not " ".join(str(it.get("phrase") or "").split()):
            problems.append(f"вставка {i + 1} ({os.path.basename(rel)}): не указана фраза")
            continue
        try:
            pr = _probe_clip(os.path.join(pack, *rel.split("/")))
        except Exception:
            pr = {"w": 0, "h": 0, "dur": 0.0, "alpha": True}
        if not pr["w"]:
            problems.append(f"вставка {i + 1}: клип «{os.path.basename(rel)}» не открывается")
            continue
        if not pr["alpha"]:
            problems.append(f"«{os.path.basename(rel)}»: в клипе нет прозрачности — встанет с фоном")
        snd = _rel_ok(it.get("sound"))
        if snd and not os.path.isfile(os.path.join(pack, *snd.split("/"))):
            problems.append(f"«{os.path.basename(rel)}»: нет файла звука «{it.get('sound')}»")
            snd = ""
        items.append({**it, "id": str(it.get("id") or f"o{i + 1}"), "file": rel, "sound": snd, "clip_dur": pr["dur"], "w": pr["w"], "h": pr["h"],
                      "dur": it.get("dur") if it.get("dur") else pr["dur"], "snd": False})
    size = 0
    for d, _dn, fs in os.walk(pack):
        for f in fs:
            try:
                size += os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
    ov = overlays_settings({"pack": pack, "name": os.path.basename(p) if not os.path.isdir(p) else os.path.basename(os.path.abspath(p)), "size": size / 1048576.0, "on": True, "items": items})
    if not ov["items"]:
        raise RuntimeError("В пакете не нашлось ни одной рабочей вставки: " + "; ".join(problems[:4]))
    return ov, problems


_PACK_BAD = (".gif", ".png", ".jpg", ".jpeg", ".webp", ".txt", ".json")


def overlay_view(ov):
    """Настройки + миниатюры (jpg в base64) для окна. Миниатюра не вышла — пусто."""
    import base64
    ov = overlays_settings(ov)
    out = []
    for it in ov["items"]:
        th = ""
        try:
            with open(overlay_thumb(ov["pack"], it), "rb") as f:
                th = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
        except Exception:
            pass
        out.append({**it, "thumb": th})
    return {**ov, "items": out}


def _ovl_xy(it):
    """Выражения положения клипа для фильтра overlay (W, H — кадр; w, h — клип)."""
    x, y = it.get("x"), it.get("y")
    small = it.get("w", 0) and it.get("h", 0) and (it["w"] < W - 4 or it["h"] < H - 4)
    x = x if x is not None else ("center" if small else "left")
    y = y if y is not None else ("middle" if small else "top")
    xe = {"left": "0", "center": "(W-w)/2", "right": "W-w"}.get(x, str(x) if isinstance(x, int) else "0")
    ye = {"top": "0", "middle": "(H-h)/2", "bottom": "H-h"}.get(y, str(y) if isinstance(y, int) else "0")
    return xe, ye


def overlays_resolve(ov, words, total):
    """Вставки пакета + слова озвучки → [{"file", "t0", "dur", "xe", "ye", "sound", "sound_db"}]: где и когда ставить. Не нашлась фраза — вставка пропускается."""
    ov = overlays_settings(ov)
    if not ov["on"] or not ov["items"] or not ov["pack"] or not os.path.isdir(ov["pack"]):
        if ov["items"] and ov["on"]:
            log("вставки из пакета: папка пакета не найдена — вставок не будет")
        return None
    out, miss = [], 0
    for it in ov["items"]:
        if not it["on"]:
            continue
        loc = locate_phrase(words, it["phrase"])
        if not loc:
            miss += 1
            log(f"вставки: фраза не найдена в озвучке — «{it['phrase'][:60]}» ({it['name']}), пропускаю")
            continue
        dur = float(it["dur"] or it["clip_dur"] or 3.0)
        t0 = max(0.0, loc[0] - 0.1) if it["at"] == "start" else max(0.0, loc[1] - dur + 0.1)
        if total and t0 >= total - 0.5:
            continue
        if total:
            dur = min(dur, total - t0)
        xe, ye = _ovl_xy(it)
        snd = os.path.join(ov["pack"], *it["sound"].split("/")) if it["sound"] and it["snd"] else ""
        out.append({"file": os.path.join(ov["pack"], *it["file"].split("/")), "t0": round(t0, 2), "dur": round(dur, 2), "xe": xe, "ye": ye,
                    "sound": snd if snd and os.path.isfile(snd) else "", "sound_db": it["sound_db"], "name": it["name"], "type": it["type"]})
    log(f"вставки из пакета: поставлю {len(out)} из {len([i for i in ov['items'] if i['on']])}" + (f", не нашлись {miss}" if miss else ""))
    out.sort(key=lambda o: o["t0"])
    return out or None


def bars_graph(spec, cur, first_input):
    """Кино-полосы как куски графа: → (доп. входы, фрагменты, метка результата, число занятых входов)."""
    if not spec or spec.get("mode") not in ("all", "moments"):
        return [], [], cur, 0
    bh = max(2, int(round(H * spec["th"] / 100.0 / 2.0)) * 2)
    if spec["mode"] == "all":
        return [], [f"{cur}drawbox=x=0:y=0:w=iw:h={bh}:c=black:t=fill,drawbox=x=0:y=ih-{bh}:w=iw:h={bh}:c=black:t=fill[bx]"], "[bx]", 0
    if not spec.get("segs"):
        return [], [], cur, 0
    p = bars_expr(spec["segs"], spec["sm"])
    src = f"color=c=black:s={W}x{bh}:r={FPS}"
    a, b = first_input, first_input + 1
    return (["-f", "lavfi", "-i", src, "-f", "lavfi", "-i", src],
            [f"{cur}[{a}:v]overlay=x=0:y='-{bh}*(1-({p}))':eval=frame:shortest=1[bt];[bt][{b}:v]overlay=x=0:y='{H}-{bh}*({p})':eval=frame:shortest=1[bx]"], "[bx]", 2)


def _audio_channels(path):
    try:
        r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels", "-of", "csv=p=0", path],
                           capture_output=True, text=True, creationflags=NO_WINDOW)
        return int((r.stdout or "2").strip().split()[0])
    except Exception:
        return 2


def apply_extras(path, bars, overlays, progress=None, sounds=None, voice_lufs=None, atm_ranges=None, atm_depth=1.0):
    """Кино-полосы и вставки из пакета (+ их звуки) на готовый ролик — одним проходом, на месте.
    Полосы идут первыми, вставки поверх них: текст плашки не прячется под чёрной полосой. Ошибка — ролик остаётся как был."""
    bi, bfr, cur, nb = bars_graph(bars, "[0:v]", 1)
    ovs = [o for o in (overlays or []) if os.path.isfile(o["file"])]
    extra_snd = [x for x in (sounds or []) if os.path.isfile(x["file"])]
    v_corr, sc_thr = sfx.voice_corr_db(voice_lufs), sfx.sc_threshold(voice_lufs)  # звуки и фон — относительно настоящего уровня голоса
    atm_vexpr = sfx.atm_music_expr(atm_ranges, atm_depth) if atm_ranges and atm_depth < 0.999 else ""  # на блоках музыки фон тише или выключен
    if not bfr and not ovs and not extra_snd:
        return path
    inputs, frags, idx = list(bi), list(bfr), 1 + nb
    for k, o in enumerate(ovs):
        inputs += ["-itsoffset", f"{o['t0']:.3f}", "-t", f"{o['dur']:.3f}", *_clip_in(o["file"]), "-i", o["file"]]
        nxt = f"[v{k}]"
        frags.append(f"{cur}[{idx}:v]overlay=x={o['xe']}:y={o['ye']}:format=auto:eof_action=pass:enable='between(t,{o['t0']:.3f},{o['t0'] + o['dur']:.3f})'{nxt}")
        cur, idx = nxt, idx + 1
    layout = "mono" if _audio_channels(path) == 1 else "stereo"  # озвучку не «раздваиваем»: громкость голоса остаётся прежней
    snd, beds = [], {}  # beds: сила прижатия (дБ) → фоны и протяжённые звуки на этой шине
    for o in [{"sound": o["sound"], "t0": o["t0"], "sound_db": o.get("sound_db", -12)} for o in ovs if o.get("sound")] + [
            {"sound": x["file"], "t0": x["t0"], "sound_db": x["db"] + v_corr, "loop": x.get("loop"), "dur": x.get("dur"), "fade": x.get("fade"), "duck": x.get("duck"), "sc": x.get("sc"), "vexpr": atm_vexpr if x.get("loop") else ""} for x in extra_snd]:
        fade = ""
        if o.get("loop") and o.get("dur"):  # атмосфера: петля нужной длины с плавным входом и выходом
            inputs += ["-stream_loop", "-1", "-t", f"{float(o['dur']):.2f}", "-i", o["sound"]]
            fd = max(0.2, min(float(o.get("fade") or 2.0), float(o["dur"]) / 3.0))
            fade = f",afade=t=in:d={fd:.2f},afade=t=out:st={max(0.0, float(o['dur']) - fd):.2f}:d={fd:.2f}"
        else:
            inputs += ["-i", o["sound"]]
        ms = int(round(o["t0"] * 1000))
        frags.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts={layout}{fade},adelay={ms}|{ms},volume={o.get('sound_db', -12):.1f}dB" + (f",volume='{o['vexpr']}':eval=frame" if o.get("vexpr") else "") + f"[s{idx}]")
        if (o.get("loop") or o.get("sc")) and (o.get("duck") or 0) > 0:  # фон и протяжённые звуки: прижимаются, пока говорит диктор (как музыка)
            beds.setdefault(round(min(float(o["duck"]), 10.5), 1), []).append(f"[s{idx}]")
        else:
            snd.append(f"[s{idx}]")
        idx += 1
    video_filtered = bool(bfr or ovs)
    maps = ["-map", cur] if video_filtered else ["-map", "0:v"]
    acodec = ["-c:a", "copy"]
    if snd or beds:
        if beds:  # каждая шина прижимается голосом (sidechain) со своей силой, потом всё смешивается с озвучкой
            keys = list(beds)
            frags.append(f"[0:a]aresample=44100,aformat=channel_layouts={layout},asplit={len(keys) + 1}[a0]" + "".join(f"[vsc{j}]" for j in range(len(keys))))
            for j, dk in enumerate(keys):
                ratio = 1.0 / (1.0 - dk / 12.0)
                frags.append(f"{''.join(beds[dk])}amix=inputs={len(beds[dk])}:normalize=0:duration=longest:dropout_transition=0[bedraw{j}]")
                frags.append(f"[bedraw{j}][vsc{j}]sidechaincompress=threshold={sc_thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[bedd{j}]")
                snd.append(f"[bedd{j}]")
        else:
            frags.append(f"[0:a]aresample=44100,aformat=channel_layouts={layout}[a0]")
        frags.append(f"[a0]{''.join(snd)}amix=inputs={len(snd) + 1}:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97:level=disabled[aout]")  # звуки до +12 дБ: пики прижимаются, без хрипа
        maps += ["-map", "[aout]"]
        acodec = ["-c:a", "aac", "-b:a", "192k"]
    else:
        maps += ["-map", "0:a?"]
    out, script = path + ".extras.mp4", path + ".extras.txt"
    try:
        total = audio_duration(path)
        with open(script, "w", encoding="utf-8") as f:
            f.write(";".join(frags) + "\n")
        vc = [*venc(crf_final()), "-pix_fmt", "yuv420p"] if video_filtered else ["-c:v", "copy"]  # только звуки — картинку не перекодируем
        run_ffmpeg_progress(["-i", path, *inputs, "-filter_complex_script", script, *maps, *acodec, *vc, "-movflags", "+faststart", out],
                            total, lambda p: progress and progress("render", p, 100, f"вставки, полосы и звуки: {p}%"))
        os.replace(out, path)
        log(f"вставки, полосы и звуки: наложены (полосы: {(bars or {}).get('mode', 'нет')}, вставок: {len(ovs)}" + (f", звуков: {len(snd)}" if snd else "") + ")")
    except Cancelled:
        raise
    except Exception as e:
        log(f"вставки и полосы: не вышло ({str(e)[:240]}) — ролик остаётся без них")
        try:
            os.remove(out)
        except OSError:
            pass
    finally:
        try:
            os.remove(script)
        except OSError:
            pass
    return path


_SFX_READY = []


def sfx_setup():
    if not _SFX_READY:
        sfx.configure(ffmpeg_bin(), NO_WINDOW, data_dir(), [getattr(sys, "_MEIPASS", app_dir()), app_dir()], ffmpeg_bin("ffprobe"))
        _SFX_READY.append(1)


VOICER_BASE = "https://voicer.mat3u.com"


class VoicerError(RuntimeError):
    pass


def voicer_key(cfg):
    return str((cfg or {}).get("voicer_api_key") or "").strip()


def voicer_post(cfg, route, body, timeout=300):
    """POST в API Voicer (токен — в настройках программы). 429 — пауза и повтор; 401/402 — понятное сообщение."""
    key = voicer_key(cfg)
    if not key:
        raise VoicerError("Нет ключа Voicer: впишите его в настройках программы.")
    base = str(cfg.get("voicer_base_url") or VOICER_BASE).rstrip("/")
    net_retry = 0
    for attempt in range(6):
        check_cancel()
        try:
            r = requests.post(base + route, json=body, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=timeout)
        except requests.RequestException as e:
            if net_retry < 1:  # звук и музыка ничего не списывают: один повтор безопасен
                net_retry += 1
                time.sleep(3)
                continue
            raise VoicerError(f"Voicer не ответил: {str(e)[:140]}")
        if r.status_code == 429 and attempt < 5:
            time.sleep(20)
            continue
        if r.status_code == 401:
            raise VoicerError("Ключ Voicer не принят (401). Проверьте его в настройках.")
        if r.status_code == 402:
            raise VoicerError("У Voicer нет активной подписки (402): звуки и музыка идут по подписке.")
        try:
            j = r.json()
        except ValueError:
            j = {}
        if not r.ok:
            d = j.get("detail") if isinstance(j, dict) else None
            msg = (d.get("message") if isinstance(d, dict) else d) or r.text[:200]
            raise VoicerError(f"Voicer {r.status_code}: {str(msg)[:200]}")
        return j
    raise VoicerError("Voicer занят (429): попробуйте позже.")


def _gen_dir():
    d = os.path.join(data_dir(), "sounds_gen")
    os.makedirs(d, exist_ok=True)
    return d


def _audio_to_wav(src, out):
    run_ffmpeg(["-i", src, "-ar", "44100", "-ac", "2", out])
    return out


def voicer_music_wav(cfg, prompt, out_wav):
    """Длинный звук (30 с): через /v2/music с описанием «не музыка» — так сделана и библиотека атмосфер. Скачивается по download_url."""
    j = voicer_post(cfg, "/v2/music", {"prompt": prompt[:2000]}, 600)
    url = j.get("download_url")
    if not url:
        raise VoicerError(f"Voicer не отдал файл: {j.get('status') or ''} {j.get('failure_reason') or ''}".strip())
    r = requests.get(url, timeout=300)
    if not r.ok:
        raise VoicerError(f"файл Voicer не скачался ({r.status_code})")
    tmp = out_wav + ".src"
    with open(tmp, "wb") as f:
        f.write(r.content)
    try:
        return _audio_to_wav(tmp, out_wav)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def voicer_music_try(cfg, prompts, out_wav, pause=4.0):
    """voicer_music_wav с повторами: сервер иногда отвечает ошибкой на нормальный запрос. prompts — запросы по порядку попыток.
    Ключ, подписка, «занят» и обрыв связи не повторяем: там повтор не поможет или уже был."""
    for n, pr in enumerate(prompts):
        try:
            return voicer_music_wav(cfg, pr, out_wav)
        except VoicerError as e:
            s = str(e)
            if n == len(prompts) - 1 or any(x in s for x in ("(401)", "(402)", "(429)", "Нет ключа", "не ответил")):
                raise
            log(f"Voicer: музыка, попытка {n + 1} не вышла ({s[:120]}), повторяю")
            time.sleep(pause)
            check_cancel()


VOICE_TAG = re.compile(r"\[[^\]\n]{1,30}\]\s*:?\s*")  # метки голосов из сценария: [Voice_id_1]:


def _plain_music_prompt(prompt):
    """Описание звука для /v2/music как написал человек или нейросеть; добавляем только «без музыки и голосов», если этого там нет."""
    p = " ".join(str(prompt or "").split())
    low = p.lower()
    if "no music" not in low:
        p += (" " if p.endswith((".", "!", "?")) else ". ") + "No music."
    if "no voice" not in low:
        p += " No voices."
    return p[:1900]


def _strike_takes(cfg, prompt, need, outs):
    """Несколько попыток «как сам Voicer» параллельно (по одной на файл из outs). Все сохраняются; порядок по качеству: сначала те,
    где есть нужное число ровных ударов. → число готовых файлов."""
    tmp = [o + ".try.wav" for o in outs]
    def mk(o):
        try:
            voicer_music_wav(cfg, _plain_music_prompt(prompt), o)
        except VoicerError:  # сервер иногда отвечает ошибкой на нормальный запрос: ещё одна попытка
            voicer_music_wav(cfg, _plain_music_prompt(prompt), o)
        return o
    got = []
    with cf.ThreadPoolExecutor(max_workers=max(1, len(outs))) as ex:
        futs = [ex.submit(mk, o) for o in tmp]
        for fu in futs:
            try:
                o = fu.result()
            except Cancelled:
                raise
            except Exception:
                continue
            try:
                ons = sfx.onsets(sfx.envelope(o))
                ons = ([0.0] + ons) if (ons and ons[0] > 0.3) else ons
                gaps = [b - a for a, b in zip(ons, ons[1:])]
                even = 1.0 / (1.0 + (max(gaps) - min(gaps) if gaps else 9.0))
                score = min(len(ons), need) * 10 + even * 5 + (3 if len(ons) >= need else 0)
            except Exception:
                score = 0.0
            got.append((score, o))
    got.sort(key=lambda x: -x[0])
    for k, (_s, o) in enumerate(got):
        os.replace(o, outs[k])
    for o in tmp:
        try:
            os.remove(o)
        except OSError:
            pass
    return len(got)


def _short_sfx_prompt(prompt):
    """Генератор эффектов отказывает на длинные описания (502): берём главное — первое предложение/две фразы, без «no music, no voices», до ~100 знаков."""
    p = " ".join(str(prompt or "").split())
    p = re.split(r"(?<=[.!?])\s", p)[0]
    parts = [x.strip() for x in p.split(",")]
    keep = [x for x in parts if not re.search(r"\bno (music|voices?|speech|vocals)\b", x, re.I)]
    out = ""
    for x in keep:  # добавляем фразы, пока влезает в ~100 знаков (обрезать посреди слова нельзя)
        cand = (out + ", " + x) if out else x
        if len(cand) > 100 and out:
            break
        out = cand
    out = out.strip(" .,")
    return (out or p)[:100].rsplit(" ", 1)[0] if len(out or p) > 100 else (out or p)


def _tile_wav(src, out, seconds):
    """Короткий эффект → звук нужной длины: стыки плавные, по кругу (для «протяжённого» из генератора эффектов)."""
    seconds = max(3.0, min(30.0, float(seconds)))
    T = sfx.duration(src)
    base = src
    if T >= 1.2:
        base = out + ".seam.wav"
        sfx.make_seamless(src, base, xf=min(0.4, T / 4.0))
    sfx._run(["-stream_loop", "-1", "-i", base, "-t", f"{seconds:.2f}", "-ar", "44100", "-ac", "2", out])
    if base != src:
        try:
            os.remove(base)
        except OSError:
            pass
    return out


def _stitch_hits(hit, count, gap, out):
    """Один удар (wav) × count с равными промежутками (gap — от начала до начала) → out (wav). Число ударов задаём мы, а не нейросеть."""
    ln = max(0.05, sfx.duration(hit))
    sil = max(0.12, float(gap) - ln)
    parts, ins = [], []
    for k in range(count):
        parts.append(f"[h{k}]")
        if k + 1 < count:
            parts.append(f"[g{k}]")
    fo = min(0.12, ln / 2)
    fc = (f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,afade=t=out:st={max(0.0, ln - fo):.3f}:d={fo:.3f},asplit={count}" + "".join(f"[h{k}]" for k in range(count)) + ";"
          + "".join(f"anullsrc=r=44100:cl=stereo,atrim=0:{sil:.3f},asetpts=PTS-STARTPTS[g{k}];" for k in range(count - 1))
          + "".join(parts) + f"concat=n={len(parts)}:v=0:a=1[o]")
    sfx._run(["-i", hit, "-filter_complex", fc, "-map", "[o]", "-ar", "44100", "-ac", "2", out])
    return out


def gen_sound(cfg, cue, n=1, nonce=""):
    """Звук для момента сценария в Voicer → [{"id","name","file","dur","ru"}]. Один звук (книга, дверь) — /v2/sound-effects (до n вариантов);
    несколько подряд и протяжённые (шаги, дождь) — /v2/music, один файл на 30 с, дальше его режет автообрезка по числу шагов или длине."""
    import base64
    sfx_setup()
    prompt = " ".join(str(cue.get("prompt") or cue.get("ru") or "").split())[:480]
    if not prompt:
        raise VoicerError("Нет описания звука для запроса.")
    p0, prompt = prompt, sfx.focus_prompt(prompt, cue.get("ru"))[:480]  # без ветра и «атмосферы»: иначе вместо скрипа ворот выходит шум ветра
    if prompt != p0:
        log(f"звук «{cue.get('ru') or p0[:40]}»: запрос без фона — «{prompt[:90]}»")
    kind = cue.get("kind") if cue.get("kind") in ("single", "repeat", "loop", "auto") else "single"
    if kind in ("auto", "loop"):  # «авто»: тип по описанию (ровный шум → протяжённый; звон, стук, крик → события)
        k0 = kind
        kind, cnt_e = sfx.effective_kind(kind, prompt, cue.get("ru"), cue.get("count"))
        cue = dict(cue, kind=kind, count=cnt_e)
        log(f"звук «{cue.get('ru') or prompt[:40]}»: {'авто' if k0 == 'auto' else 'протяжённый'} → «{ {'single': 'один звук', 'repeat': 'несколько подряд ×' + str(cnt_e), 'loop': 'протяжённый'}[kind] }»")
    key = hashlib.sha1(f"{kind}|{prompt}|{n}|{nonce}|{cue.get('count') or 0}|{cue.get('dur') or 0}".encode("utf-8")).hexdigest()[:10]
    d = _gen_dir()
    ru = str(cue.get("ru") or prompt)[:60]
    files = sorted(os.path.join(d, x) for x in os.listdir(d) if x.startswith(f"g_{key}_") and x.endswith(".wav"))
    cnt = int(cue.get("count") or 0) if kind == "repeat" else 0
    if kind == "repeat" and cnt < 2:
        cnt = sfx.infer_count(cue.get("prompt"), cue.get("ru")) or 0
    if not files and kind == "repeat" and 2 <= cnt <= 12:
        # удары, стуки, шаги, звон: просим у генератора эффектов ОДИН удар и повторяем его нужное число раз (счёт точный);
        # при нескольких вариантах один делаем ещё и «как сам Voicer» (/v2/music, запрос как есть): иногда выходит живее, программа вырежет нужное число ударов
        import base64
        m_takes = min(3, int(n)) if int(n) >= 2 else 0   # «ещё 3 варианта»: три попытки Voicer на выбор + один «удар × N»
        music_ex = cf.ThreadPoolExecutor(max_workers=1)
        music_fut = music_ex.submit(_strike_takes, cfg, prompt, cnt, [os.path.join(d, f"g_{key}_{k}.wav") for k in range(m_takes)]) if m_takes else None
        one = f"One single isolated hit only, not several, then silence. {prompt}"[:480]
        try:
            j = voicer_post(cfg, "/v2/sound-effects", {"text": one, "loop": False}, 300)
        except VoicerError as e:  # сервер иногда отвечает 502 «попробуйте другой запрос» на нормальные запросы: ещё раз, потом проще
            log(f"звук «{cue.get('ru') or prompt[:40]}»: {str(e)[:100]} — пробую ещё раз")
            try:
                j = voicer_post(cfg, "/v2/sound-effects", {"text": one, "loop": False}, 300)
            except VoicerError:
                j = voicer_post(cfg, "/v2/sound-effects", {"text": f"A single {prompt}"[:480], "loop": False}, 300)
        total = float(cue.get("dur") or 0)
        gap = min(3.0, max(0.45, total / cnt)) if total >= cnt * 0.6 else 0.9
        for k, it in enumerate((j.get("items") or [])[:(1 if music_fut else max(1, int(n)))]):
            raw = base64.b64decode(it.get("audio_base64") or "")
            if not raw:
                continue
            tmp = os.path.join(d, f"g_{key}_{k}.opus")
            with open(tmp, "wb") as f:
                f.write(raw)
            try:
                hit_all, hit = os.path.join(d, f"g_{key}_{k}.hit.wav"), os.path.join(d, f"g_{key}_{k}.hit1.wav")
                _audio_to_wav(tmp, hit_all)
                # генератор нередко отдаёт серию ударов вместо одного: берём только ПЕРВЫЙ (до следующего удара); звон без серии — без тишины по краям
                ons = sfx.onsets(sfx.envelope(hit_all))
                if len(ons) >= 2:
                    sfx.prepare(hit_all, hit, "single")
                else:
                    sfx._run(["-i", hit_all, "-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=1:stop_duration=0.15:stop_threshold=-40dB",
                              "-t", "3.0", "-ar", "44100", "-ac", "2", hit])
                _stitch_hits(hit, cnt, gap, os.path.join(d, f"g_{key}_{m_takes + k}s.wav"))
            finally:
                for x in (tmp, os.path.join(d, f"g_{key}_{k}.hit.wav"), os.path.join(d, f"g_{key}_{k}.hit1.wav")):
                    try:
                        os.remove(x)
                    except OSError:
                        pass
        if music_fut is not None:
            try:
                music_fut.result()
            except Cancelled:
                raise
            except Exception as e:
                log(f"звук «{cue.get('ru') or prompt[:40]}»: вариант от музыкального генератора не вышел ({str(e)[:100]})")
        music_ex.shutdown(wait=False)
        files = sorted(os.path.join(d, x) for x in os.listdir(d) if x.startswith(f"g_{key}_") and x.endswith(".wav"))
    if not files:
        if kind == "single":
            j = voicer_post(cfg, "/v2/sound-effects", {"text": prompt, "loop": False}, 300)
            for k, it in enumerate((j.get("items") or [])[:max(1, int(n))]):
                raw = base64.b64decode(it.get("audio_base64") or "")
                if not raw:
                    continue
                tmp = os.path.join(d, f"g_{key}_{k}.opus")
                with open(tmp, "wb") as f:
                    f.write(raw)
                try:
                    _audio_to_wav(tmp, os.path.join(d, f"g_{key}_{k}.wav"))
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        else:
            what = "regular repeated sounds, steady rhythm" if kind == "repeat" else "one continuous steady sound"
            n_music = max(1, min(3, int(n) - 1)) if (kind == "loop" and int(n) >= 2) else max(1, min(3, int(n)))  # при нескольких вариантах часть делаем через генератор эффектов
            jobs = [os.path.join(d, f"g_{key}_{k}.wav") for k in range(n_music)]
            def _mk(out):
                try:
                    voicer_music_wav(cfg, _plain_music_prompt(prompt), out)  # запрос как есть: моя обёртка превращала звон в «шум ветра»
                except VoicerError:  # сервер иногда отвечает ошибкой на нормальный запрос: ещё одна попытка
                    voicer_music_wav(cfg, _plain_music_prompt(prompt), out)
            with cf.ThreadPoolExecutor(max_workers=len(jobs)) as ex:
                futs = [ex.submit(_mk, o) for o in jobs]
                errs = []
                for fu in futs:
                    try:
                        fu.result()
                    except Cancelled:
                        raise
                    except Exception as e:
                        errs.append(e)
            if kind == "loop" and int(n) >= 2:
                # второй путь: генератор эффектов с коротким запросом (даёт настоящие хлопки, крики, скрип), растягиваем до нужной длины
                try:
                    import base64
                    sp = _short_sfx_prompt(prompt)
                    try:
                        jj = voicer_post(cfg, "/v2/sound-effects", {"text": sp, "loop": True}, 300)
                    except VoicerError:
                        jj = voicer_post(cfg, "/v2/sound-effects", {"text": sp, "loop": False}, 300)
                    want = max(float(cue.get("dur") or 4.0) * 1.5, 8.0)
                    for k, it in enumerate((jj.get("items") or [])[:2]):
                        raw = base64.b64decode(it.get("audio_base64") or "")
                        if not raw:
                            continue
                        tmp = os.path.join(d, f"g_{key}_5{k}.opus")
                        with open(tmp, "wb") as f:
                            f.write(raw)
                        try:
                            w0 = os.path.join(d, f"g_{key}_5{k}.src.wav")
                            _audio_to_wav(tmp, w0)
                            _tile_wav(w0, os.path.join(d, f"g_{key}_5{k}.wav"), want)
                        finally:
                            for x in (tmp, os.path.join(d, f"g_{key}_5{k}.src.wav")):
                                try:
                                    os.remove(x)
                                except OSError:
                                    pass
                except Cancelled:
                    raise
                except Exception as e:
                    log(f"звук «{cue.get('ru') or prompt[:40]}»: вариант из генератора эффектов не вышел ({str(e)[:100]})")
            if errs and not any(os.path.isfile(o) for o in jobs) and not any(x.startswith(f"g_{key}_5") and x.endswith(".wav") for x in os.listdir(d)):
                raise errs[0]
        files = sorted(os.path.join(d, x) for x in os.listdir(d) if x.startswith(f"g_{key}_") and x.endswith(".wav"))
    if not files:
        raise VoicerError("Voicer не вернул ни одного варианта.")
    return [{"id": f"g_{key}_{k}", "name": ru, "file": f, "ru": ru, "dur": round(sfx.duration(f), 2), "gen": True} for k, f in enumerate(files[:max(1, int(n)) + (1 if (kind in ("repeat", "loop") and int(n) >= 2) else 0)])]


def _amb_event_clips(cfg, kind, work, want=5):
    """Настоящие события места (шаги, скрип, кашель) от генератора эффектов Voicer: короткие чистые клипы (пик −8 дБ)."""
    import base64
    phrases = sfx.amb_event_phrases(kind)[:4]
    clips = []
    for k, ph in enumerate(phrases):
        if len(clips) >= want:
            break
        try:
            j = voicer_post(cfg, "/v2/sound-effects", {"text": ph[:100], "loop": False}, 300)
        except Cancelled:
            raise
        except Exception as e:
            log(f"фон «{kind}»: событие «{ph[:40]}» не вышло ({str(e)[:80]})")
            continue
        for n, it in enumerate((j.get("items") or [])[:2]):
            raw = base64.b64decode(it.get("audio_base64") or "")
            if not raw:
                continue
            tmp, w = os.path.join(work, f"ev{k}_{n}.opus"), os.path.join(work, f"ev{k}_{n}.wav")
            with open(tmp, "wb") as f:
                f.write(raw)
            try:
                _audio_to_wav(tmp, w)
                t = os.path.join(work, f"ev{k}_{n}_t.wav")
                sfx._run(["-i", w, "-af", "silenceremove=start_periods=1:start_threshold=-50dB,areverse,silenceremove=start_periods=1:start_threshold=-50dB,areverse", "-ar", "44100", "-ac", "2", t])
                d = sfx.duration(t)
                if 0.3 <= d <= 6.0:
                    g = -8.0 - sfx._peak_db(t)
                    t2 = os.path.join(work, f"ev{k}_{n}_n.wav")
                    sfx._run(["-i", t, "-af", f"volume={g:.1f}dB,afade=t=in:d=0.02,afade=t=out:st={max(0.0, d - 0.25):.2f}:d=0.25", "-ar", "44100", "-ac", "2", t2])
                    clips.append((t2, d))
            except Exception as e:
                log(f"фон «{kind}»: клип события не подготовился ({str(e)[:80]})")
    return clips


def amb_add_events(cfg, kind, out, seed=""):
    """Ровный гул места + настоящие события, разложенные по петле: церковь с шагами и скрипом скамьи, а не просто шум. Петля остаётся бесшовной
    (события не заходят за её конец). → True, если события добавлены."""
    work = out + ".ev"
    os.makedirs(work, exist_ok=True)
    try:
        clips = _amb_event_clips(cfg, kind, work)
        if len(clips) < 2:
            return False
        total = sfx.duration(out)
        rnd = random.Random(hashlib.md5(f"{kind}|{seed}".encode()).hexdigest())
        order = list(clips)
        rnd.shuffle(order)
        t, placed, k = rnd.uniform(1.5, 3.5), [], 0
        while True:
            f, d = order[k % len(order)]
            if t + d > total - 0.8:
                break
            placed.append((f, t, rnd.uniform(-3.0, 0.0)))
            t += d + rnd.uniform(2.5, 6.5)
            k += 1
        if not placed:
            return False
        args, fl, labels = ["-i", out], ["[0:a]aresample=44100,aformat=channel_layouts=stereo[b]"], ["[b]"]
        for i, (f, t0, g) in enumerate(placed, 1):
            args += ["-i", f]
            ms = int(t0 * 1000)
            fl.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo,volume={g:.1f}dB,adelay={ms}|{ms}[e{i}]")
            labels.append(f"[e{i}]")
        fl.append("".join(labels) + f"amix=inputs={len(labels)}:duration=first:dropout_transition=0:normalize=0[o]")
        tmp = out + ".mix.wav"
        sfx._run([*args, "-filter_complex", ";".join(fl), "-map", "[o]", "-ar", "44100", "-ac", "2", tmp])
        os.replace(tmp, out)
        sfx.normalize_lufs(out, -30.0)
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _amb_check_events(cfg, kind, out, seed=""):
    """После генерации: фон места без событий — просто шум → добавляем настоящие события; результат и флаг пишем в data/amb_flags.json."""
    try:
        if sfx.amb_group(kind) == "nature":
            return
        before = sfx.bed_events(out)
        noisy = sfx.bed_is_noise(out, kind)
        added = False
        if noisy:
            log(f"фон «{kind}»: ровный гул без событий (разброс {before[0]} дБ) — добавляю настоящие события места")
            added = amb_add_events(cfg, kind, out, seed)
            sfx._MEAS.clear()
            noisy = sfx.bed_is_noise(out, kind)
        sfx.amb_flag_set(kind, noisy=bool(noisy), events=bool(added), ev=sfx.bed_events(out)[0])
    except Cancelled:
        raise
    except Exception as e:
        log(f"фон «{kind}»: проверка событий не вышла ({str(e)[:100]})")


def gen_ambience(cfg, kind):
    """Петля вида атмосферы, которого нет в библиотеке: Voicer /v2/music («не музыка») → бесшовная петля, кэш в data/sounds_gen."""
    sfx_setup()
    e = sfx.amb_index().get(kind)
    if not e:
        raise VoicerError(f"неизвестный вид атмосферы «{kind}»")
    out = os.path.join(_gen_dir(), f"amb_{kind}.wav")
    if sfx.amb_gen_file(kind):
        try:  # фоны, сделанные прежними сборками, были тихими: выравниваем один раз
            cur = sfx.lufs(out)
            if cur is not None and cur < -34:
                sfx.normalize_lufs(out, -30.0)
        except Exception:
            pass
        return out
    voices = "Only a faint indistinct murmur far in the background, no clear words, no singing." if e.get("murmur") else "No singing, no voices, no people."
    tmpl = ("Ambient field recording, not music. {scene} Only natural everyday sounds. No instruments, no melody, no chords, no drums, no synth pads, "
            + voices + " Constant from start to end, no intro, no ending.")
    raw = out + ".raw.wav"
    voicer_music_wav(cfg, tmpl.format(scene=e.get("scene") or e.get("ru") or kind), raw)
    try:
        sfx.make_seamless(raw, out)
        sfx.normalize_lufs(out, -30.0)  # как у встроенных петель: иначе фон от Voicer выходит на 10–20 дБ тише и его не слышно
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    _amb_check_events(cfg, kind, out)
    return out


AMB_VARIATIONS = [  # чем отличается вариант фона того же места: детали, расстояние, время суток
    "A bit more spacious and distant, softer details.",
    "With a few subtle distinct everyday details in the middle distance, still calm.",
    "Closer and more intimate, quieter, with gentle texture.",
    "Different small everyday details than usual, a different time of day.",
    "Emphasise distant sounds of the place rather than nearby ones.",
]


def gen_ambience_variant(cfg, base, nonce=""):
    """Другой вариант фона того же места для одного участка (Voicer): → (id вида «база~хэш», файл). Кэш data/sounds_gen, громкость −30 LUFS."""
    sfx_setup()
    base = str(base).split("~")[0]
    e = sfx.amb_index().get(base)
    if not e:
        raise VoicerError(f"неизвестный вид атмосферы «{base}»")
    h = hashlib.md5(f"{base}|{nonce}".encode("utf-8")).hexdigest()[:6]
    kid = f"{base}~{h}"
    out = os.path.join(_gen_dir(), f"amb_{kid}.wav")
    if sfx.amb_gen_file(kid):
        return kid, out
    var = AMB_VARIATIONS[int(h, 16) % len(AMB_VARIATIONS)]
    voices = "Only a faint indistinct murmur far in the background, no clear words, no singing." if e.get("murmur") else "No singing, no voices, no people."
    tmpl = ("Ambient field recording, not music. {scene} {var} Only natural everyday sounds. No instruments, no melody, no chords, no drums, no synth pads, "
            + voices + " Constant from start to end, no intro, no ending.")
    raw = out + ".raw.wav"
    voicer_music_wav(cfg, tmpl.format(scene=e.get("scene") or e.get("ru") or base, var=var), raw)
    try:
        sfx.make_seamless(raw, out)
        sfx.normalize_lufs(out, -30.0)
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    _amb_check_events(cfg, kid, out, seed=h)
    return kid, out


def _variant_score(r, cue):
    """Как хорош вариант звука для карточки (чем больше, тем лучше): для крика, звона, аплодисментов — «живость» (перепады уровня, настоящие события),
    для ровного шума (дождь, ветер) — ровность; для одиночного — подходящая длина. Тихие и пустые записи отсекаются."""
    try:
        f = r["file"]
        env = sfx.envelope(f)
        srt = sorted(env)
        live = srt[int(len(srt) * 0.95)] - srt[int(len(srt) * 0.2)]
        lu = sfx.lufs(f)
        quiet = (lu is None) or lu < -42
        kind = sfx.effective_kind(cue.get("kind"), cue.get("prompt"), cue.get("ru"), cue.get("count"))[0]
        base = -100.0 if quiet else 0.0
        if kind == "loop":
            txt = " ".join(str(x or "") for x in (cue.get("prompt"), cue.get("ru")))
            steady = sfx.is_steady(txt) and not sfx._has_word(txt, ("crow", "bark", "creak", "bell", "scream", "siren", "applaud", "cheer", "кукаре", "лай", "скрип", "колокол", "звон", "крик", "аплодис"))
            return base + (-live if steady else live)
        if kind == "single":
            return base + 10 - abs(float(r.get("dur") or 0) - 1.2)
        return base + (5 if sfx.is_stitched(f) else 0)
    except Exception:
        return 0.0


def sfx_autogen(cfg, st, user, only_missing=True, variants=1):
    """Моменты без звука, у которых есть описание: делаем звук в Voicer. variants>1 — несколько вариантов сразу: лучший ставится на момент, остальные остаются
    в c["_alts"] (окно покажет их на выбор). → (список «своих» с новыми, число сделанных, ошибки)."""
    if not voicer_key(cfg):
        return user, 0, []
    for c in st["cues"]:  # звук, сделанный Voicer, мог быть удалён с диска: делаем заново, а не пропускаем молча
        if c["on"] and str(c["sound"] or "").startswith("g_") and (c.get("prompt") or c.get("ru")) and not sfx.sound_file(c["sound"], user):
            log(f"звуки: файла «{c.get('ru') or c['sound']}» больше нет, делаю заново")
            c["sound"], c["trim"] = "", None
    todo = [c for c in st["cues"] if c["on"] and not c["sound"] and (c.get("prompt") or c.get("ru"))]
    made, errs = 0, []
    if not todo:
        return user, 0, errs

    def one(c):
        return c, gen_sound(cfg, c, max(1, int(variants)))
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(one, c) for c in todo]
        for fu in futs:
            try:
                c, res = fu.result()
            except Cancelled:
                raise
            except Exception as e:
                errs.append(str(e)[:160])
                continue
            if res:
                best = max(res, key=lambda r: _variant_score(r, c)) if len(res) > 1 else res[0]
                c["sound"] = best["id"]
                c["_alts"] = list(res)
                user = list(user) + list(res)
                made += 1
    return user, made, errs


def sfx_resolve(raw, cfg, words, total, overlays, bars):
    """Звуки ролика → [{"file", "t0", "db"}]: сюжетные по фразам (недостающие делаются в Voicer), атмосфера по участкам, звуки графики (вставки пакета и кино-полосы)."""
    st = sfx.settings(raw)
    if not st["on"] or not (st["cues"] or st["gfx"]["on"] or st["atm"]["on"]):
        if raw and not st["on"]:
            log("звуки: выключены целиком (кнопка «Выключить все звуки» в окне «Звуки») — в ролике только голос и музыка")
        return []
    sfx_setup()
    user = list((cfg or {}).get("sound_lib") or [])
    if st["cues"]:
        try:
            user, made, errs = sfx_autogen(cfg, st, user)
            if made or errs:
                log(f"звуки: сделано в Voicer {made}" + (f", не вышло {len(errs)}: {errs[0]}" if errs else ""))
        except (Cancelled, SystemExit):
            raise
        except Exception as e:
            log(f"звуки: генерация в Voicer не вышла ({str(e)[:140]})")
    out = sfx.cues_resolve(st, words, total, locate_phrase, user, log=log)
    out += sfx.atmos_resolve(st, words, total, locate_phrase, (lambda k: gen_ambience(cfg, k)) if voicer_key(cfg) else None, log=log)
    types = {o["file"]: o.get("type") for o in (overlays or [])}
    out += sfx.gfx_events(st, overlays, bars, types, log=log)
    out.sort(key=lambda x: x["t0"])
    return out


def apply_bars(path, spec, progress=None):
    return apply_extras(path, spec, None, progress)


def overlay_preview(ov, item_id, frame, out, video=True):
    """Вставка на кадре ролика: 3 секунды (mp4) или один кадр (jpg) — для окна предпросмотра. Кадр масштабируется до 1920×1080, клип кладётся как при сборке."""
    ov = overlays_settings(ov)
    it = next((x for x in ov["items"] if x["id"] == item_id), None)
    if not it or not ov["pack"]:
        raise RuntimeError("Вставка не найдена.")
    clip = os.path.join(ov["pack"], *it["file"].split("/"))
    xe, ye = _ovl_xy(it)
    dur = max(0.5, min(8.0, float(it["dur"] or it["clip_dur"] or 3.0)))
    fit = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    fc = f"[0:v]{fit}[b];[b][1:v]overlay=x={xe}:y={ye}:format=auto:eof_action=pass,scale=960:540,format=yuv420p[v]"
    if video:
        run_ffmpeg(["-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.2f}", "-i", frame, "-t", f"{dur:.2f}", *_clip_in(clip), "-i", clip, "-filter_complex", fc, "-map", "[v]", "-t", f"{dur:.2f}",
                    "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out])
    else:
        t = max(0.0, min(dur * 0.6, max(0.0, float(it.get("clip_dur") or dur) - 0.1)))
        run_ffmpeg(["-i", frame, "-ss", f"{t:.2f}", *_clip_in(clip), "-i", clip, "-filter_complex", fc, "-map", "[v]", "-frames:v", "1", "-q:v", "3", out])
    return out


_GRADE_WARNED = []


def grade_image(im, fx=None):
    """Цвет и свечение на одну картинку (PIL → ffmpeg → PIL). Клип из неё уже без этих фильтров: покадровый грейд вдвое-втрое
    замедлял сборку, а у неподвижной картинки кадры одинаковые."""
    fx = FX if fx is None else fx
    if not fx or not ((fx.get("grade") or {}).get("on") or (fx.get("glow") or {}).get("on")):
        return im
    import tempfile
    from PIL import Image
    only = fx_settings({})
    for k in ("grade", "glow"):
        only[k] = fx[k]
    _in, fc = fx_filter(0, only, True, im.size)
    if not fc:
        return im
    d = tempfile.mkdtemp(prefix="kg_gr_")
    try:
        a, b = os.path.join(d, "a.png"), os.path.join(d, "b.png")
        im.save(a)
        run_ffmpeg(["-i", a, "-filter_complex", fc, "-map", "[v]", "-frames:v", "1", b])
        out = Image.open(b).convert("RGB")
        out.load()
        return out
    except Exception as e:
        if not _GRADE_WARNED:
            _GRADE_WARNED.append(1)
            log(f"цвет и свет: на картинку не наложились ({str(e)[:200]}) — кадры без цвета")
        return im
    finally:
        shutil.rmtree(d, ignore_errors=True)


def color_preview(fx, image, out_before, out_after, size=(960, 540)):
    """Кадр до и после цвета и свечения (jpg) — для окна «Цвет и свет». out_before=None — только «после» (плитки пресетов)."""
    sw, sh = size
    st = fx_settings({"fx": fx or {}})
    only = fx_settings({})
    for k in ("grade", "glow"):
        only[k] = st[k]
    pre = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if out_before:
        run_ffmpeg(["-i", image, "-vf", f"{pre},scale={sw}:{sh}", "-frames:v", "1", "-q:v", "3", out_before])
    inputs, fc = fx_filter(0, only)
    if not fc:
        if out_before:
            shutil.copyfile(out_before, out_after)
        else:
            run_ffmpeg(["-i", image, "-vf", f"{pre},scale={sw}:{sh}", "-frames:v", "1", "-q:v", "3", out_after])
        return False
    fc = fc.replace("[0:v]", f"[0:v]{pre},", 1).replace(",format=yuv420p[v]", f",scale={sw}:{sh},format=yuv420p[v]")
    run_ffmpeg(["-i", image, *(inputs or []), "-filter_complex", fc, "-map", "[v]", "-frames:v", "1", "-q:v", "3", out_after])
    return True


def fx_preview(fx, image, out_mp4, seconds=3.0):
    """3 секунды картинки с эффектами — для окна (эффекты текущей сборки не трогаем)."""
    st = fx_settings({"fx": fx or {}})
    pre = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
    base = ["-loop", "1", "-framerate", str(FPS), "-t", f"{seconds:.2f}", "-i", image]
    inputs, fc = fx_filter(5, st)
    if fc:
        fc = fc.replace("[0:v]", f"[0:v]{pre}", 1).replace(",format=yuv420p[v]", ",scale=960:540,format=yuv420p[v]")
        run_ffmpeg(base + (inputs or []) + ["-filter_complex", fc, "-map", "[v]", "-t", f"{seconds:.2f}", "-an", "-c:v", "libx264",
                                             "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_mp4])
    else:
        run_ffmpeg(base + ["-vf", pre + "scale=960:540", "-t", f"{seconds:.2f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                           "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_mp4])
    return out_mp4


def render_tail_zoom(img_path, seconds, out_path):
    """Хвост сцены после конца клипа: медленный наезд на последний кадр (от 100 % и плавно дальше), без рывка на стыке."""
    from PIL import Image
    seconds = max(0.1, float(seconds))
    frames = max(1, int(round(seconds * FPS)))
    im = Image.open(img_path).convert("RGB")
    if im.size != (W, H):
        im = im.resize((W, H), Image.LANCZOS)
    big = im.resize((W * 2, H * 2), Image.LANCZOS)
    BW, BH = big.size
    zmax = 1.0 + min(0.10, 0.012 * seconds + 0.01)  # ~1,2 % в секунду, не больше 10 %
    cmd = [ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
           "-t", f"{seconds:.3f}", "-an", *venc(crf_clip()), "-pix_fmt", "yuv420p", out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    try:
        for n in range(frames):
            if n % 25 == 0:
                check_cancel()
            z = 1.0 + (zmax - 1.0) * (n / max(1, frames - 1))
            ww, wh = BW / z, BH / z
            x0, y0 = (BW - ww) / 2, (BH - wh) / 2
            proc.stdin.write(big.transform((W, H), Image.AFFINE, (ww / W, 0, x0, 0, wh / H, y0), resample=Image.BILINEAR).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise RuntimeError(err[:300])
    finally:
        if proc.poll() is None:
            proc.kill()
    return out_path


TRANSITIONS = ["fade", "slideleft", "circleopen", "wipeleft", "dissolve", "smoothleft", "fadeblack", "zoomin"]
TRANS_CLASSIC = list(TRANSITIONS)
# все переходы xfade из ffmpeg 4.4+ (имя для ffmpeg, название в окне)
XFADE_ALL = [("fade", "Затемнение"), ("dissolve", "Растворение"), ("fadeblack", "Через чёрный"), ("fadewhite", "Через белый"),
             ("fadegrays", "Через серый"), ("slideleft", "Сдвиг влево"), ("slideright", "Сдвиг вправо"), ("slideup", "Сдвиг вверх"),
             ("slidedown", "Сдвиг вниз"), ("smoothleft", "Плавно влево"), ("smoothright", "Плавно вправо"), ("smoothup", "Плавно вверх"),
             ("smoothdown", "Плавно вниз"), ("wipeleft", "Шторка влево"), ("wiperight", "Шторка вправо"), ("wipeup", "Шторка вверх"),
             ("wipedown", "Шторка вниз"), ("wipetl", "Шторка в угол ↖"), ("wipebr", "Шторка в угол ↘"), ("circleopen", "Круг раскрывается"),
             ("circleclose", "Круг закрывается"), ("circlecrop", "Круг через чёрный"), ("rectcrop", "Прямоугольник"),
             ("radial", "Радар"), ("vertopen", "Раскрытие по вертикали"), ("horzopen", "Раскрытие по горизонтали"),
             ("diagtl", "Диагональ ↖"), ("diagbr", "Диагональ ↘"), ("hlslice", "Полосы влево"), ("vdslice", "Полосы вниз"),
             ("pixelize", "Пикселизация"), ("hblur", "Размытие"), ("distance", "Перетекание"), ("squeezeh", "Сжатие"),
             ("zoomin", "Наезд")]
XFADE_NAMES = {k for k, _ in XFADE_ALL}
TRANS_SOFT = ["fade", "dissolve", "fadeblack"]
TRANS_PRESETS = {
    "classic": {"set": TRANS_CLASSIC, "order": "cycle", "duration": 0.5, "kb": "classic"},
    "soft": {"set": TRANS_SOFT, "order": "random", "duration": 0.6, "kb": "soft"},
    "full": {"set": [k for k, _ in XFADE_ALL], "order": "random", "duration": 0.5, "kb": "full"},
    "none": {"set": [], "order": "cycle", "duration": 0.5, "kb": "classic"},
}
TRANS_VIDEO = []  # переходы перед видео-сценами; пусто — те же, что перед картинками
TRANS_ORDER = "cycle"  # cycle — по кругу; random — вперемешку (у каждого стыка свой, без повтора подряд)
KB_MODE = "classic"


def trans_settings(cfg):
    """Настройки переходов из config.json → {preset, set, order, duration, kb}. Пусто — «как сейчас»."""
    t = cfg.get("transitions") if isinstance(cfg.get("transitions"), dict) else {}
    preset = t.get("preset") if t.get("preset") in TRANS_PRESETS or t.get("preset") == "custom" else "classic"
    base = dict(TRANS_PRESETS.get(preset) or TRANS_PRESETS["classic"])
    if preset == "custom":
        base["set"] = [x for x in (t.get("set") or []) if x in XFADE_NAMES]
        base["order"] = t.get("order") if t.get("order") in ("cycle", "random") else "cycle"
        try:
            base["duration"] = max(0.2, min(2.0, float(t.get("duration", 0.5))))
        except (TypeError, ValueError):
            base["duration"] = 0.5
        base["kb"] = t.get("kb") if t.get("kb") in ("classic", "static", "soft", "full") else "classic"
    base["preset"] = preset
    base["set"] = list(base["set"])
    # свои переходы перед видео-сценами (пусто — как у картинок); работают в любом наборе, кроме «без переходов»
    vs = [x for x in (t.get("video_set") or []) if x in XFADE_NAMES]
    base["video_set"] = vs if base["set"] else []
    return base


def apply_trans(cfg, motion):
    """Применить настройки переходов к сборке. → включены ли переходы (пустой набор = склейка встык)."""
    global TRANSITIONS, TRANSITION, TRANS_ORDER, KB_MODE, TRANS_VIDEO
    st = trans_settings(cfg)
    TRANSITIONS = st["set"] or list(TRANS_CLASSIC)
    TRANS_VIDEO = list(st["video_set"])
    TRANSITION = round(st["duration"], 2)
    TRANS_ORDER = st["order"]
    KB_MODE = st["kb"]
    return bool(motion and st["set"])


def trans_kind(k, kinds=None, order=None):
    """Переход для стыка номер k (0 — между первой и второй сценой)."""
    kinds = kinds or TRANSITIONS
    if (order or TRANS_ORDER) != "random" or len(kinds) < 2:
        return kinds[k % len(kinds)]
    n, b = len(kinds), k // len(kinds)
    if b >= 900:
        return kinds[(k * 7) % n]
    for x in range(0, b, 50):  # прогреть кэш по порядку — без глубокой рекурсии
        _bag(x, n)
    return kinds[_bag(b, n)[k % n]]


@functools.lru_cache(maxsize=4096)
def _bag(b, n):
    """Каждые n стыков — все переходы по разу в перемешанном порядке; на стыке «мешков» без повтора."""
    import random
    order = list(range(n))
    random.Random(b * 7919 + 13).shuffle(order)
    if b and order[0] == _bag(b - 1, n)[-1]:
        order.append(order.pop(0))
    return tuple(order)


def clips_name(motion, fast=False):
    """Папка клипов: своя для каждой длины перехода и вида движения, чтобы не взять клипы прошлой сборки с другой длиной.
    fast — клипы для быстрых переходов (длина кратна кадру, ключевые кадры на стыках): отдельная папка."""
    name = "clips" + ("_m" if motion else "") + ("_k" if fast else "")
    if motion and abs(TRANSITION - 0.5) > 1e-3:
        name += f"_{int(round(TRANSITION * 100))}"
    if KB_MODE != "classic":
        name += "_" + KB_MODE
    if VIDEO_QUALITY != "standard":
        name += "_q" + VIDEO_QUALITY
    if fx_on(FX):
        name += "_fx" + fx_sig(FX)
    return name


def remove_scene_clips(job_dir, index):
    """Убрать все готовые клипы сцены во всех папках клипов: NNNN.mp4, NNNN_v.mp4 (оживлённая), NNNN_x.mp4 / NNNN_v_x.mp4
    (последняя сцена группы переходов). Раньше чистились только «NNNN.mp4», и старый клип другой длины попадал в новую сборку."""
    names = {f"{index:04d}{a}{b}.mp4" for a in ("", "_v") for b in ("", "_x")}
    for sub in clip_dirs(job_dir):
        for n in names:
            try:
                os.remove(os.path.join(job_dir, sub, n))
            except OSError:
                pass


def clip_length_ok(path, duration, tol=None):
    """Клип, лежащий с прошлой сборки, годится, только если его длина совпадает с нужной (сцену могли удлинить / укоротить).
    Нужная длина кратна кадру (сборка без переходов) — сверяем с точностью до кадра, иначе с запасом в 0.12 с."""
    try:
        d = float(duration)
        if tol is None:
            tol = 0.021 if abs(d * FPS - round(d * FPS)) < 1e-6 else 0.12
        return abs(audio_duration(path) - d) <= tol
    except Exception:
        return False


def clip_dirs(job_dir):
    """Все папки клипов задания (clips, clips_m, clips_m_80_full…)."""
    try:
        return [n for n in os.listdir(job_dir) if n.startswith("clips") and os.path.isdir(os.path.join(job_dir, n))]
    except OSError:
        return []


_FAST_PROBE = {}


def fast_supported():
    """Умеет ли этот ffmpeg принудительные IDR-кадры x264 (нужны для разрезания клипов без перекодирования). Проверяется один раз."""
    if "v" not in _FAST_PROBE:
        try:
            r = subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25:d=1", "-frames:v", "10", "-c:v", "libx264",
                                "-force_key_frames", "0.2", "-forced-idr", "1", "-pix_fmt", "yuv420p", "-f", "null", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=60)
            _FAST_PROBE["v"] = r.returncode == 0
        except Exception:
            _FAST_PROBE["v"] = False
    return _FAST_PROBE["v"]


def fast_ok(motion, n):
    return bool(motion and n > 1 and FAST_TRANS and not (HW_ON and not HW_BAD and hw_encoder()) and fast_supported())


def clip_plan(scenes, motion):
    """Длины клипов и места ключевых кадров → (быстрые_переходы, кадров_в_переходе, границы_сцен_в_кадрах, {индекс: (длина_с, [ключевые_кадры_с])}).
    Быстрые переходы: сцена k занимает кадры [B[k], B[k+1]); клип k начинается на TF кадров раньше (идёт под переходом) и кончается на границе.
    Границы считаются от общего времени и округляются к кадру — ошибка не копится. Слишком короткая сцена для перехода — прежний способ."""
    n = len(scenes)
    if fast_ok(motion, n):
        TF = max(1, int(round(TRANSITION * FPS)))
        B, t = [0], 0.0
        for s in scenes:
            t += float(s["duration"])
            B.append(max(B[-1] + 1, int(round(t * FPS))))
        if all(B[k + 1] - B[k] >= TF + 1 for k in range(n)):
            T = TF / FPS
            plan = {}
            for k, s in enumerate(scenes):
                dur = (B[k + 1] - B[k] + (TF if k > 0 else 0)) / FPS
                plan[s["index"]] = (dur, ([T] if k > 0 else []) + ([dur - T] if k < n - 1 else []))
            return True, TF, B, plan
    extra = TRANSITION if motion else 0.0
    return False, 0, None, {s["index"]: (float(s["duration"]) + extra, []) for s in scenes}


def render_clip_kf(img, i, dur, clip, kf):
    """render_scene_clip с ключевыми кадрами на стыках (для потоков пула)."""
    _TLS.kf = kf or None
    try:
        return render_scene_clip(img, i, dur, clip)
    finally:
        _TLS.kf = None


def clip_workers():
    return max(2, min(8, os.cpu_count() or 2))


def _nframes(path):
    r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    try:
        return int((r.stdout or "0").strip().split()[0])
    except (ValueError, IndexError):
        return -1


def _assemble_fast(scenes, img_dir, videos, audio_path, job_dir, out_mp4, progress, fp):
    """Сборка с переходами, где перекодируется только сам переход (0,5 с на стык), а остальное — копия клипов.
    Раньше весь ролик дважды пропускался через xfade и кодировался заново: это были десятки минут на длинных роликах."""
    _fast, TF, B, plan = fp
    n = len(scenes)
    T = TF / FPS
    t0 = time.time()
    clips_dir = os.path.join(job_dir, clips_name(True, True))
    parts_dir = os.path.join(clips_dir, "parts")
    shutil.rmtree(parts_dir, ignore_errors=True)
    os.makedirs(parts_dir, exist_ok=True)
    vids = set(videos)

    def one(s):
        check_cancel()
        i = s["index"]
        dur, kf = plan[i]
        _TLS.kf = kf or None
        try:
            if i in videos:
                clip = os.path.join(clips_dir, f"{i:04d}_v.mp4")
                render_video_clip(videos[i], dur, clip)
            else:
                clip = os.path.join(clips_dir, f"{i:04d}.mp4")
                render_scene_clip(os.path.join(img_dir, f"{i:04d}.png"), i, dur, clip)
        finally:
            _TLS.kf = None
        return clip

    done, clips = 0, [None] * n
    pos = {s["index"]: k for k, s in enumerate(scenes)}
    with cf.ThreadPoolExecutor(max_workers=clip_workers()) as ex:
        futs = {ex.submit(one, s): s["index"] for s in scenes}
        for f in cf.as_completed(futs):
            clips[pos[futs[f]]] = f.result()
            done += 1
            progress("render", done, n, "собираю кадры")
    t_clips = time.time() - t0
    # разрезание клипов по стыкам: голова (идёт под переходом), тело (копируется как есть), хвост (под следующим переходом)
    progress("render", n, n, "готовлю стыки переходов")
    enc = [*venc(crf_clip()), "-pix_fmt", "yuv420p"]
    head, body, tail = {}, {}, {}

    def split(k):
        check_cancel()
        s = scenes[k]
        dur, _kf = plan[s["index"]]
        length = int(round(dur * FPS))
        cuts = ([T] if k > 0 else []) + ([dur - T] if k < n - 1 else [])
        want = ([TF] if k > 0 else []) + [length - (TF if k > 0 else 0) - (TF if k < n - 1 else 0)] + ([TF] if k < n - 1 else [])
        base = os.path.join(parts_dir, f"{k:04d}")
        names = [f"{base}.p{j}.mp4" for j in range(len(want))]
        ok = False
        try:
            run_ffmpeg(["-i", clips[k], "-c", "copy", "-f", "segment", "-segment_times", ",".join(f"{c:.4f}" for c in cuts), "-reset_timestamps", "1", f"{base}.p%d.mp4"])
            ok = all(os.path.exists(nm) and _nframes(nm) == w for nm, w in zip(names, want))
        except RuntimeError:
            ok = False
        if not ok:  # у клипа нет ключевых кадров на стыках (клип с прошлой сборки или с хвостовым наездом) — режем с перекодированием только его
            start = 0
            for nm, w in zip(names, want):
                try:
                    os.remove(nm)
                except OSError:
                    pass
                run_ffmpeg(["-i", clips[k], "-ss", f"{start / FPS:.4f}", "-frames:v", str(w), "-an", *enc, nm])
                if _nframes(nm) != w:
                    raise RuntimeError(f"часть клипа {k} вышла не той длины")
                start += w
        j = 0
        if k > 0:
            head[k] = names[j]
            j += 1
        body[k] = names[j]
        j += 1
        if k < n - 1:
            tail[k] = names[j]

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(split, range(n)))
    kinds = cut_kinds(n, vids)
    trans = {}

    def make_trans(k):  # переход на сцену k: хвост клипа k-1 растворяется в голове клипа k
        check_cancel()
        out = os.path.join(parts_dir, f"t{k:04d}.mp4")
        run_ffmpeg(["-i", tail[k - 1], "-i", head[k], "-filter_complex", f"[0:v][1:v]xfade=transition={kinds[k]}:duration={T:.4f}:offset=0[v]",
                    "-map", "[v]", "-an", *enc, out])
        if _nframes(out) != TF:
            raise RuntimeError(f"переход {k} вышел не той длины")
        trans[k] = out

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(make_trans, range(1, n)))
    t_split = time.time() - t0 - t_clips
    lst = os.path.join(parts_dir, "concat.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for k in range(n):
            f.write("file '" + body[k].replace("\\", "/").replace("'", "'\\''") + "'\n")
            if k < n - 1:
                f.write("file '" + trans[k + 1].replace("\\", "/").replace("'", "'\\''") + "'\n")
    progress("render", n, n, "склеиваю и добавляю звук")
    tmp = out_mp4 + ".tmp.mp4"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-shortest", "-movflags", "+faststart", tmp])
    got = _nframes(tmp)
    try:  # -shortest обрезает видео по концу озвучки: ждём не больше, чем в озвучке
        want = min(B[-1], int(audio_duration(audio_path) * FPS))
    except Exception:
        want = B[-1]
    if abs(got - want) > 2:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError(f"в ролике {got} кадров вместо {want}")
    os.replace(tmp, out_mp4)
    shutil.rmtree(parts_dir, ignore_errors=True)
    log(f"быстрые переходы: клипы {_dur(t_clips)}, стыки {_dur(t_split)}, склейка {_dur(time.time() - t0 - t_clips - t_split)}; переходов {n - 1}, кадров {B[-1]}")
    return out_mp4


def assemble_video(scenes, img_dir, videos, audio_path, job_dir, out_mp4, progress, motion=False):
    fp = clip_plan(scenes, motion)
    if fp[0]:
        try:
            return _assemble_fast(scenes, img_dir, videos, audio_path, job_dir, out_mp4, progress, fp)
        except Cancelled:
            raise
        except Exception as e:
            log(f"быстрые переходы не вышли ({str(e)[:240]}) — собираю прежним способом")
            shutil.rmtree(os.path.join(job_dir, clips_name(True, True), "parts"), ignore_errors=True)
    clips_dir = os.path.join(job_dir, clips_name(motion))
    os.makedirs(clips_dir, exist_ok=True)
    n = len(scenes)
    workers = clip_workers()
    extra = TRANSITION if motion else 0.0  # в моушн-режиме клипы длиннее на время перехода

    grouped = motion and n > XFADE_GROUP
    fq = {}
    if not (motion and n > 1):
        # склейка без переходов: клипы идут друг за другом, и округление длины каждого до кадра копилось (на 200 клипах — больше секунды).
        # Считаем длины от общего времени: клип i кончается на ближайшем к его настоящему концу кадре — ошибка не растёт.
        t, prev = 0.0, 0
        for s in scenes:
            t += float(s["duration"])
            cur = max(prev + 1, int(round(t * FPS)))
            fq[s["index"]] = (cur - prev) / FPS
            prev = cur

    def one(s):
        check_cancel()
        i = s["index"]
        dur = fq.get(i, s["duration"] + extra)  # каждый клип длиннее на переход: следующий начинается на T раньше и заканчивается вовремя
        tail = grouped and ((i + 1) % XFADE_GROUP == 0 or i == n - 1)  # последний клип группы: ещё +T, его съест переход второго уровня
        if tail:
            dur += TRANSITION
        suffix = "_x" if tail else ""
        if i in videos:
            clip = os.path.join(clips_dir, f"{i:04d}_v{suffix}.mp4")
            render_video_clip(videos[i], dur, clip)
        else:
            clip = os.path.join(clips_dir, f"{i:04d}{suffix}.mp4")
            render_scene_clip(os.path.join(img_dir, f"{i:04d}.png"), i, dur, clip)
        return clip

    done = 0
    clips = [None] * n
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, s): s["index"] for s in scenes}
        for f in cf.as_completed(futs):
            clips[futs[f]] = f.result()
            done += 1
            progress("render", done, n, "собираю кадры")
    if motion and n > 1:
        progress("render", n, n, "моушн-переходы и звук")
        return concat_with_transitions(clips, scenes, audio_path, out_mp4, job_dir, progress, vids=set(videos))
    progress("render", n, n, "склеиваю и добавляю звук")
    lst = os.path.join(job_dir, "concat.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for c in clips:
            f.write("file '" + c.replace("\\", "/").replace("'", "'\\''") + "'\n")
    tmp = out_mp4 + ".tmp.mp4"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-i", audio_path, "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", tmp])
    os.replace(tmp, out_mp4)
    return out_mp4


MAX_COPIES_SHARE = 0.05  # больше 5 % сцен без картинки (и больше MAX_COPIES_MIN штук) — останавливаемся, а не клеим копии
MAX_COPIES_MIN = 3
XFADE_GROUP = 30  # клипов в одной команде ffmpeg. Больше нельзя: 413 входов + 412 переходов = командная строка длиннее
                  # 32 767 символов, и Windows отвечает WinError 206 «имя файла слишком длинное» (тестеры ловили на длинных роликах)


def cut_kinds(n, vids=(), image_set=None, video_set=None, order=None):
    """Переходы для всех стыков ролика из n сцен: kinds[i] — переход НА сцену i (kinds[0] не используется).
    Перед видео-сценой — из video_set (если задан), перед картинкой — из image_set; у каждого набора свой счёт,
    чтобы «вперемешку» и «по кругу» шли ровно внутри набора."""
    image_set = image_set or TRANSITIONS
    video_set = video_set if video_set is not None else TRANS_VIDEO
    vids = set(vids or ())
    out, ci, cv = [None], 0, 0
    for i in range(1, n):
        if i in vids and video_set:
            out.append(trans_kind(cv, video_set, order))
            cv += 1
        else:
            out.append(trans_kind(ci, image_set, order))
            ci += 1
    return out


def xfade_chain(clips, durations, kind0=0, kinds=None):
    """Входы и filter_complex для цепочки xfade. durations — длительности сцен без T; каждый клип длиннее на T.
    kinds — переход на каждый следующий клип (len(clips) - 1 шт.); нет — по счёту с kind0."""
    args = []
    for c in clips:
        args += ["-i", c]
    parts, prev, offset = [], "[0:v]", 0.0
    for k in range(1, len(clips)):
        offset += durations[k - 1]
        kind = kinds[k - 1] if kinds else trans_kind(kind0 + k - 1)
        out = f"[v{k}]" if k < len(clips) - 1 else "[vout]"
        parts.append(f"{prev}[{k}:v]xfade=transition={kind}:duration={TRANSITION}:offset={offset - TRANSITION:.3f}{out}")
        prev = out
    return args, ";".join(parts)


def trans_preview(t, images, work_dir, seconds=1.6, kind="images", video=None):
    """video — путь к клипу или список клипов (для kind="videos" берутся по очереди)."""
    """Короткий ролик для предпросмотра в окне. → путь к mp4.
    kind="images" — три картинки подряд: видны переходы между картинками;
    kind="video" — картинка → оживлённый клип (video, если есть) → картинка: переход на видео-сцену и обратно."""
    st = trans_settings({"transitions": t or {}})
    os.makedirs(work_dir, exist_ok=True)
    T = st["duration"] if st["set"] else 0.0
    vids = {1} if kind == "video" else ({0, 1, 2} if kind == "videos" else set())
    durs = [seconds, (3.0 if kind == "video" else seconds), seconds] if kind != "videos" else [2.6, 2.6, 2.6]
    vlist = [v for v in (video if isinstance(video, (list, tuple)) else [video]) if v and os.path.exists(v)]
    clips = []
    for k, img in enumerate(images[:3]):
        out = os.path.join(work_dir, f"{kind}_p{k}.mp4")
        try:
            os.remove(out)
        except OSError:
            pass
        if k in vids and vlist:
            render_video_clip(vlist[k % len(vlist)] if kind == "videos" else vlist[0], durs[k] + T, out)
        else:
            render_scene_clip(img, k + 1, durs[k] + T, out, kb=st["kb"])  # с 1: в «как сейчас» первый кадр двигается
        clips.append(out)
    res = os.path.join(work_dir, f"preview_{kind}.mp4")
    args = []
    for c in clips:
        args += ["-i", c]
    if st["set"] and len(clips) > 1:
        pk = cut_kinds(len(clips), vids, st["set"], st["video_set"], st["order"])
        parts, prev, offset = [], "[0:v]", 0.0
        for k in range(1, len(clips)):
            offset += durs[k - 1]
            out = f"[v{k}]"
            parts.append(f"{prev}[{k}:v]xfade=transition={pk[k]}:duration={T}:offset={offset - T:.3f}{out}")
            prev = out
        fc = ";".join(parts) + f";{prev}scale=960:540[vout]"
    else:
        fc = "".join(f"[{k}:v]" for k in range(len(clips))) + f"concat=n={len(clips)}:v=1:a=0,scale=960:540[vout]"
    run_ffmpeg(args + ["-filter_complex", fc, "-map", "[vout]", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                       "-pix_fmt", "yuv420p", "-movflags", "+faststart", res])
    return res


def concat_with_transitions(clips, scenes, audio_path, out_mp4, job_dir=None, progress=None, vids=()):
    say = progress or (lambda *a: None)
    """Склейка через xfade: каждый переход длится TRANSITION с, сцены остаются синхронными с озвучкой.
    Длинные ролики — группами по XFADE_GROUP: сначала промежуточные ролики без звука, потом переходы между ними."""
    durs = [s["duration"] for s in scenes]
    K = cut_kinds(len(clips), vids)
    kinds_all = K[1:]
    enc = [*venc(crf_final()), "-pix_fmt", "yuv420p"]
    if len(clips) > XFADE_GROUP:
        gdir = os.path.join(job_dir or os.path.dirname(clips[0]), "groups")
        os.makedirs(gdir, exist_ok=True)
        gclips, gdurs = [], []
        groups = [list(range(b, min(b + XFADE_GROUP, len(clips)))) for b in range(0, len(clips), XFADE_GROUP)]
        for gi, idx in enumerate(groups):
            check_cancel()
            say("render", gi, len(groups), f"переходы: часть {gi + 1} из {len(groups)}")
            if len(idx) == 1:
                gclips.append(clips[idx[0]])
            else:
                gout = os.path.join(gdir, f"g{gi:03d}.mp4")
                args, fc = xfade_chain([clips[i] for i in idx], [durs[i] for i in idx], kinds=[K[i] for i in idx[1:]])
                run_ffmpeg(args + ["-filter_complex", fc, "-map", "[vout]", "-an", *enc, gout])
                gclips.append(gout)
            gdurs.append(sum(durs[i] for i in idx))
        clips, durs = gclips, gdurs
        kinds_all = [K[g[0]] for g in groups[1:]]  # стык групп — это переход на первую сцену следующей группы
    args, fc = xfade_chain(clips, durs, kinds=kinds_all)
    args += ["-i", audio_path]
    total_min = sum(durs) / 60
    say("render", 0, 100, f"финальная склейка всего ролика ({total_min:.0f} мин видео)")
    tmp = out_mp4 + ".tmp.mp4"
    glue = lambda pct: say("render", pct, 100, f"финальная склейка: {pct}% ({total_min:.0f} мин видео)")
    if fc:
        run_ffmpeg_progress(args + ["-filter_complex", fc, "-map", "[vout]", "-map", f"{len(clips)}:a:0", *enc,
                                    "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", tmp], sum(durs), glue)
    else:
        run_ffmpeg_progress(args + ["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", tmp],
                            sum(durs), glue)
    say("render", 100, 100, "финальная склейка готова")
    os.replace(tmp, out_mp4)
    return out_mp4


# ============ озвучка сценария ============

def script_job_dir(script_text):
    h = hashlib.sha1(script_text.strip().encode("utf-8")).hexdigest()[:10]
    d = os.path.join(data_dir(), "jobs", "script_" + h)
    os.makedirs(d, exist_ok=True)
    return d, "script_" + h


def detect_language(text):
    """Грубое определение языка сценария по буквам: нужно для озвучки (ElevenLabs/Lumean хотят код языка,
    у Edge голос по умолчанию зависит от языка). Возвращает ISO-код."""
    t = (text or "")[:6000].lower()
    letters = [ch for ch in t if ch.isalpha()]
    if not letters:
        return "ru"
    cyr = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    if cyr / len(letters) > 0.3:
        return "uk" if sum(t.count(ch) for ch in "іїєґ") > len(letters) * 0.004 else "ru"
    has = lambda s: any(ch in t for ch in s)
    if has("ąęłżźćńś"):
        return "pl"
    if has("ßäöü") and not has("ñ¿¡"):
        return "de"
    if has("ğşı"):
        return "tr"
    if has("ñ¿¡"):
        return "es"
    if has("ãõç") and not has("éèê"):
        return "pt"
    if has("àèéêçù") and t.count(" le ") + t.count(" les ") + t.count(" des ") > 2:
        return "fr"
    if t.count(" il ") + t.count(" che ") + t.count(" della ") > 3:
        return "it"
    return "en"


def _synth(client, text, voice_id, out, progress, language):
    """Передаём язык только тем сервисам, чей synthesize его принимает."""
    import inspect
    kw = {"progress": progress}
    if "language" in inspect.signature(client.synthesize).parameters:
        kw["language"] = language
    return client.synthesize(text, voice_id or None, out, **kw)


SPEECH_WPS = {"es": 3.0, "pt": 2.9, "it": 2.9, "fr": 2.8, "en": 2.6, "de": 2.3, "ru": 2.2, "uk": 2.2, "xx": 2.6}  # слов в секунду у озвучки


def text_lang(text):
    """Грубо: язык сценария по частым словам (для оценки длины озвучки до её создания)."""
    t = " " + " ".join(str(text or "").lower().split()[:3000]) + " "
    if len(re.findall(r"[а-яё]", t)) > len(t) * 0.3:
        return "uk" if len(re.findall(r"[іїєґ]", t)) > 20 else "ru"
    cnt = {lg: sum(t.count(f" {w} ") for w in ws) for lg, ws in {
        "es": ("que", "el", "los", "las", "y", "por", "una", "del", "se", "con"), "pt": ("que", "não", "uma", "os", "as", "do", "da", "em", "com", "por"),
        "en": ("the", "and", "of", "to", "was", "he", "she", "it", "that", "with"), "fr": ("le", "les", "et", "des", "est", "une", "pas", "que", "il", "elle"),
        "de": ("der", "die", "und", "das", "nicht", "ist", "ein", "sie", "mit", "auf"), "it": ("il", "che", "di", "non", "una", "per", "gli", "con", "è", "lo")}.items()}
    lg, best = max(cnt.items(), key=lambda kv: kv[1])
    return lg if best >= 5 else "xx"


def _rate_path():
    return os.path.join(data_dir(), "speech_rate.json")


def speech_rate(text):
    """Слов в секунду для оценки длины озвучки по сценарию: выученная по прошлым озвучкам этого языка, иначе типичная."""
    lg = text_lang(text)
    try:
        with open(_rate_path(), encoding="utf-8") as f:
            v = float((json.load(f) or {}).get(lg) or 0)
        if 1.2 <= v <= 4.5:
            return v
    except (OSError, ValueError, TypeError):
        pass
    return SPEECH_WPS.get(lg, 2.6)


def learn_speech_rate(text, seconds):
    """После озвучки: запоминаем настоящую скорость (слов в секунду) для языка — следующие оценки длины будут точнее."""
    try:
        words = len(str(text or "").split())
        if words < 200 or not seconds or seconds < 60:
            return
        v = max(1.2, min(4.5, words / float(seconds)))
        lg = text_lang(text)
        try:
            with open(_rate_path(), encoding="utf-8") as f:
                d = json.load(f) or {}
        except (OSError, ValueError):
            d = {}
        old = d.get(lg)
        d[lg] = round(v if not old else (float(old) + v) / 2.0, 3)
        with open(_rate_path(), "w", encoding="utf-8") as f:
            json.dump(d, f)
        log(f"скорость озвучки ({lg}): {v:.2f} слова/с — запомнил для оценки длины")
    except Exception:
        pass


def make_voiceover(cfg, script_text, tts_service, voice_id, job_dir, progress):
    """Озвучить сценарий выбранным сервисом; результат кэшируется в job_dir/voiceover.mp3."""
    out = os.path.join(job_dir, "voiceover.mp3")
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        progress("tts", 1, 1, "озвучка уже есть, пропускаю")
        return out
    key = cfg.get(f"{tts_service}_api_key")
    if tts_service in ("fastgen", "royal") and not key:
        key = (provider_keys(cfg, tts_service) or [""])[0]
    from tts_api import KEYLESS
    if not key and tts_service not in KEYLESS:
        raise SystemExit(f"Для озвучки выбран {tts_service}, но ключ не введён.")
    with open(os.path.join(job_dir, "script.txt"), "w", encoding="utf-8") as f:
        f.write(script_text)
    lang = detect_language(script_text)
    progress("tts", 0, 1, f"озвучиваю сценарий ({tts_service}, язык {lang})")
    client = make_tts(tts_service, key)
    try:
        _synth(client, script_text, voice_id, out + ".part", lambda m: progress("tts", 0, 1, m), lang)
    except Cancelled:
        raise
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        # до сервиса вообще не достучались — резать текст на части бессмысленно, говорим по-человечески
        host = {"lumean": "api.lumean.app", "voicer": "voicer.mat3u.com", "voicegen": "qw1voicegencore.pro", "fastgen": "api.fast-gen.ai", "royal": "api.royaltechno.cc"}.get(tts_service, tts_service)
        raise SystemExit(f"Не удалось подключиться к сервису озвучки {tts_service} ({host}). Сервис либо временно недоступен, либо не открывается "
                         f"из вашей сети: проверьте, открывается ли https://{host} в браузере, попробуйте включить или выключить VPN "
                         f"и запустите снова. Либо выберите озвучку «Edge · бесплатно» — она работает без ключа.") from e
    except Exception as e:
        # длинный сценарий сервис мог не принять целиком — озвучиваем частями и склеиваем
        if len(script_text) < 2500:
            raise
        log(f"озвучка целиком не удалась ({str(e)[:120]}), пробую частями")
        parts = split_text(script_text, 3500)
        files = []
        for k, part in enumerate(parts):
            check_cancel()
            progress("tts", k, len(parts), f"озвучиваю сценарий ({tts_service}), часть {k + 1} из {len(parts)}")
            f = os.path.join(job_dir, f"voice_part{k:03d}.mp3")
            if not (os.path.exists(f) and os.path.getsize(f) > 1000):
                _synth(client, part, voice_id, f + ".part", lambda m: progress("tts", k, len(parts), m), lang)
                os.replace(f + ".part", f)
            files.append(f)
        lst = os.path.join(job_dir, "voice_concat.txt")
        with open(lst, "w", encoding="utf-8") as fh:
            for f in files:
                fh.write("file '" + f.replace("\\", "/").replace("'", "'\\''") + "'\n")
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", out + ".part"])
        for f in files:
            try:
                os.remove(f)
            except OSError:
                pass
    os.replace(out + ".part", out)
    progress("tts", 1, 1, "озвучка готова")
    try:
        learn_speech_rate(script_text, audio_duration(out))
    except Exception:
        pass
    return out


def split_text(text, limit):
    """Режем текст на куски не длиннее limit символов по границам предложений (в крайнем случае — по пробелу)."""
    sents = re.split(r"(?<=[.!?…])\s+", text.strip())
    parts, cur = [], ""
    for snt in sents:
        while len(snt) > limit:  # одно гигантское «предложение»
            cut = snt.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if cur:
                parts.append(cur); cur = ""
            parts.append(snt[:cut].strip()); snt = snt[cut:].strip()
        if len(cur) + len(snt) + 1 > limit and cur:
            parts.append(cur); cur = snt
        else:
            cur = (cur + " " + snt).strip()
    if cur:
        parts.append(cur)
    return [p for p in parts if p]


# ============ главные функции ============

def dir_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


SPEED_COPIES = (0.98, 1.02)


def make_speed_copies(src, progress, speeds=SPEED_COPIES):
    """Копии готового ролика со скоростью 0,98 и 1,02 рядом с ним (<имя>_0,98.mp4, <имя>_1,02.mp4).
    Битрейт берётся у самого ролика (+10%), поэтому копии весят примерно как оригинал, а не в 2–3 раза больше,
    как при фиксированном «качестве». Один запуск ffmpeg: файл читается один раз, пишется сразу в два."""
    out = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", src],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    info = json.loads(out.stdout or "{}")
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    dur = float(info.get("format", {}).get("duration") or 0)
    br = int(video.get("bit_rate") or info.get("format", {}).get("bit_rate") or 0)
    if not br and dur:
        br = int(os.path.getsize(src) * 8 / dur)
    br = max(800_000, int(br * 1.1))
    try:
        n_, d_ = (video.get("r_frame_rate") or "25/1").split("/")
        fps = float(n_) / float(d_)
    except (ValueError, ZeroDivisionError):
        fps = 25.0
    base, _ = os.path.splitext(src)
    n = len(speeds)
    fc = ["[0:v]split=%d%s" % (n, "".join("[v%d]" % i for i in range(n)))]
    if audio:
        fc.append("[0:a]asplit=%d%s" % (n, "".join("[a%d]" % i for i in range(n))))
    outs, dsts = [], []
    for i, sp in enumerate(speeds):
        fc.append("[v%d]setpts=PTS/%s,fps=%s[vo%d]" % (i, sp, fps, i))
        dst = f"{base}_{str(sp).replace('.', ',')}.mp4"
        dsts.append(dst)
        outs += ["-map", "[vo%d]" % i, "-c:v", "libx264", "-preset", "fast", "-b:v", str(br), "-maxrate", str(int(br * 1.5)),
                 "-bufsize", str(br * 2), "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        if audio:
            fc.append("[a%d]atempo=%s[ao%d]" % (i, sp, i))
            outs += ["-map", "[ao%d]" % i, "-c:a", "aac", "-b:a", "192k"]
        outs += ["-sn", "-dn", "-map_metadata", "-1", dst + ".tmp.mp4"]
    names = " / ".join(str(sp).replace(".", ",") for sp in speeds)
    progress("render", 0, 100, f"копии со скоростью {names}: битрейт {br // 1000} кбит/с, как у ролика")
    cmd = [ffmpeg_bin(), "-y", "-nostdin", "-hide_banner", "-nostats", "-progress", "pipe:1", "-i", src,
           "-filter_complex", ";".join(fc)] + outs
    errlog = open(base + "_speed_err.txt", "w", encoding="utf-8")  # stderr в файл: через трубу ffmpeg забивает буфер и виснет
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errlog, text=True,
                            encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    out_dur = dur / min(speeds) if dur else 0
    last = -1
    for line in proc.stdout:
        if CANCEL.is_set():
            proc.kill()
            break
        m = re.match(r"out_time_us=(\d+)", line) or re.match(r"out_time_ms=(\d+)", line)
        if m and out_dur:
            pct = min(99, int(100 * int(m.group(1)) / 1e6 / out_dur))
            if pct != last:
                last = pct
                progress("render", pct, 100, f"копии со скоростью {names}: {pct}%")
    proc.wait()
    errlog.close()
    try:
        with open(errlog.name, encoding="utf-8", errors="replace") as f:
            err = f.read()
        os.remove(errlog.name)
    except OSError:
        err = ""
    check_cancel()
    if proc.returncode != 0:
        log("копии скорости: ffmpeg: " + err[-1500:])
        for d in dsts:
            try:
                os.remove(d + ".tmp.mp4")
            except OSError:
                pass
        raise RuntimeError("копии скорости не сделались: " + (err.strip().splitlines() or ["ffmpeg"])[-1][:200])
    for d in dsts:
        os.replace(d + ".tmp.mp4", d)
    progress("render", 100, 100, f"копии со скоростью {names} готовы: " + ", ".join(os.path.basename(d) for d in dsts))
    return dsts


def cleanup_job(job_dir):
    """После успешной сборки убираем то, что легко пересобрать: клипы, группы переходов, видео без субтитров.
    Картинки, оживлённые клипы, озвучка и json остаются — повторный запуск по-прежнему ничего не рисует заново.
    Раньше не удалялось ничего: сорокаминутный ролик оставлял около 5 ГБ."""
    freed = 0
    for name in clip_dirs(job_dir) + ["groups"]:
        p = os.path.join(job_dir, name)
        if os.path.isdir(p):
            freed += dir_size(p)
            shutil.rmtree(p, ignore_errors=True)
    for name in ("nosubs.mp4", "concat.txt", "voice_concat.txt"):
        p = os.path.join(job_dir, name)
        if os.path.exists(p):
            try:
                freed += os.path.getsize(p)
                os.remove(p)
            except OSError:
                pass
    if freed > 50 * 1024 * 1024:
        log(f"убрал промежуточные файлы задания: освобождено {freed / 1e9:.1f} ГБ")


JOB_KEEP_DAYS = 30


def prune_old_jobs():
    """При запуске программы: папки заданий, к которым не прикасались JOB_KEEP_DAYS дней, удаляются целиком. Готовые видео лежат
    в output и не затрагиваются."""
    root = os.path.join(data_dir(), "jobs")
    if not os.path.isdir(root):
        return 0
    limit, freed = time.time() - JOB_KEEP_DAYS * 86400, 0
    for name in os.listdir(root):
        p = os.path.join(root, name)
        try:
            newest = max([os.path.getmtime(p)] + [os.path.getmtime(os.path.join(p, f)) for f in os.listdir(p)]) if os.path.isdir(p) else os.path.getmtime(p)
        except OSError:
            continue
        if newest < limit:
            size = dir_size(p) if os.path.isdir(p) else os.path.getsize(p)
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
            freed += size
    if freed:
        log(f"удалены задания старше {JOB_KEEP_DAYS} дней: освобождено {freed / 1e9:.1f} ГБ")
    return freed


QA_ENGINES = {  # движок автоотбора: (название, модель по умолчанию, адрес для OpenAI-совместимых)
    "gemini": ("Gemini", "gemini-3.5-flash-lite", None),  # у 3.6-flash на бесплатном ключе всего 20 запросов в сутки
    "anthropic": ("Claude", "claude-haiku-5-5", None),
    "openai": ("OpenAI", "gpt-4.1-mini", None),
    "openrouter": ("OpenRouter", "google/gemini-2.5-flash", "https://openrouter.ai/api/v1"),
}


class OpenAIVision:
    """Зрение через OpenAI или совместимый сервис (OpenRouter): единый интерфейс see_json/model/check."""

    def __init__(self, key, model, base=None):
        self.c = OpenAIClient(key)
        self.model, self.base = model, base

    def check(self):
        if self.base:  # у OpenRouter список моделей открытый, ключ проверится первым же запросом
            return "OK"
        return self.c.check()

    def see_json(self, system, user, image_path, max_tokens=600):
        return self.c.see_json(system, user, image_path, model=self.model, max_tokens=max_tokens, base=self.base)


def make_qa_client(cfg, force=False):
    """Нейросеть-зритель для автоотбора по ключу пользователя. None — автоотбор выключен или нет ключа.
    force — для проверки стоковых кадров: нужен только ключ зрителя, галочка «Автоотбор» не обязательна."""
    if not cfg.get("qa_images") and not force:
        return None
    eng = cfg.get("qa_engine") or "gemini"
    if eng not in QA_ENGINES:
        eng = "gemini"
    key = cfg.get(f"{eng}_api_key")
    if not key:
        return None
    _, default_model, base = QA_ENGINES[eng]
    model = cfg.get("qa_model") or default_model
    if eng == "gemini":
        return GeminiClient(key, model)
    if eng == "anthropic":
        return AnthropicClient(key, model)
    return OpenAIVision(key, model, base)


def vision_ready(cfg):
    """Есть ли ключ нейросети-зрителя (Gemini / Claude / OpenAI) — для проверки кадров со стоков."""
    eng = cfg.get("qa_engine") or "gemini"
    return bool(cfg.get(f"{eng if eng in QA_ENGINES else 'gemini'}_api_key"))


def stock_verify(cfg, log=None):
    """verify(scene, still) → (ok, why) для стоков или None (проверка выключена / нет ключа зрителя)."""
    if not stock.settings(cfg).get("verify", True):
        return None
    client = make_qa_client(cfg, force=True)
    if client is None:
        if log:
            log("стоки: проверка кадров выключена — нет ключа нейросети-зрителя (Gemini / Claude / OpenAI в «Автоотборе»), беру кадры как есть")
        return None
    return lambda scene, still: stock.verify_still(client, scene, still)


def stock_llm(cfg):
    """Модель текстов для поисковых запросов стоков (для кнопок в окне «Кадры»); нет ключа — None (запросы из промптов)."""
    try:
        engine, text_api, llm_name, llm_api = make_text_engine(cfg)
        return LLM(llm_name, llm_api, cfg.get("openai_model") if llm_name == "openai" else cfg.get("llm_model"))
    except (SystemExit, Exception):
        return None


def make_context(cfg, providers):
    """providers — выбранные сервисы. Каждый ключ сервиса — отдельный «юнит» (fastgen, fastgen#2, …) со своими лимитами;
    сцены делятся между юнитами по кругу. Сервисы с ключом, но без галочки, — подстраховка."""
    keys = {p: provider_keys(cfg, p) for p in PROVIDERS}
    for p in providers:
        if not keys[p]:
            raise SystemExit(f"Отмечен {PROVIDER_NAMES[p]}, но его ключ не введён")
    api = FastGen(keys["fastgen"][0]) if keys["fastgen"] else None
    ctx = {"api": api, "providers": [], "bases": list(providers), "gates": {}, "image_gen": {},
           "nonstop": None, "yougen": None, "royal": None, "slider": None, "google": None, "sliders": [], "fallback": []}

    def add(p, n, key, selected):
        unit = p if n == 0 else f"{p}#{n + 1}"
        try:
            if p == "fastgen":
                c = api if n == 0 else FastGen(key)
                g = RateGate(c, "image")
                fn = lambda sc, out, pr, refs, c=c, g=g: gen_fastgen_image(c, g, sc, out, pr, refs)
            elif p == "nonstop":
                c = NonStop(key); g = NonStopGate(c); ctx["nonstop"] = ctx["nonstop"] or c
                fn = lambda sc, out, pr, refs, c=c, g=g: gen_nonstop_image(c, g, sc, out, pr, refs)
            elif p == "yougen":
                c = YouGen(key); g = YouGenGate(c); ctx["yougen"] = ctx["yougen"] or c
                fn = lambda sc, out, pr, refs, c=c, g=g: gen_yougen_image(c, g, sc, out, pr, refs)
            elif p == "royal":
                c = RoyalTechno(key); g = RoyalGate(c); ctx["royal"] = ctx["royal"] or c
                fn = lambda sc, out, pr, refs, c=c, g=g: gen_royal_image(c, g, sc, out, pr, refs)
            elif p == "google":
                c = GoogleAI(key); g = GoogleGate(c); ctx["google"] = ctx["google"] or c
                fn = lambda sc, out, pr, refs, c=c, g=g: gen_google_image(c, g, sc, out, pr, refs)
            else:
                c = SecretSlider(key); g = SliderGate(c); ctx["slider"] = ctx["slider"] or c; ctx["sliders"].append((c, g))
                fn = lambda sc, out, pr, refs: None
        except Exception as e:
            if selected:
                raise
            log(f"подстраховка {unit_name(unit)} недоступна: {str(e)[:120]}")
            return
        ctx["gates"][unit] = g
        ctx["image_gen"][unit] = fn
        (ctx["providers"] if selected else ctx["fallback"]).append(unit)

    for p in providers:
        for n, k in enumerate(keys[p]):
            add(p, n, k, True)
    for p in ("fastgen", "nonstop", "yougen", "royal", "google"):
        if p not in providers:
            for n, k in enumerate(keys[p]):
                add(p, n, k, False)
    return ctx


LAST_JOB_DIR = None
REWRITE_KEYS = {"openai": "openai_api_key", "anthropic": "anthropic_api_key", "gemini": "gemini_api_key", "fastgen": "fastgen_api_key"}


def rewrite_script(cfg, rw, progress):
    """Источник (ссылка YouTube или текст) → переписанный сценарий выбранной моделью."""
    import rewrite as rwmod
    say = lambda m: progress("rewrite", 0, 1, m)
    if (rw.get("source") or "text") == "youtube":
        url = (rw.get("url") or "").strip()
        if not url:
            raise SystemExit("Вставьте ссылку на ролик YouTube.")
        try:
            text = rwmod.youtube_transcript(url, say)
        except Exception as e:
            log(f"субтитры YouTube не получены ({str(e)[:120]}), пробую скачать звук")
            audio = rwmod.youtube_audio(url, os.path.join(data_dir(), "jobs"), os.path.dirname(ffmpeg_bin()), say)
            engine, api, _, _ = make_text_engine(cfg)
            jd, _ = job_dir_for(audio)
            text = transcribe(engine, api, audio, jd, progress, audio_duration(audio))["text"]
    else:
        text = (rw.get("text") or "").strip()
        if not text:
            raise SystemExit("Вставьте текст сценария для рерайта.")
    engine = rw.get("engine") or cfg.get("rewrite_engine") or "fastgen"
    key = cfg.get(REWRITE_KEYS.get(engine, ""), "")
    if not key:
        raise SystemExit(f"Для рерайта выбран {rwmod.ENGINE_NAMES.get(engine, engine)}, но его ключ не введён.")
    return rwmod.rewrite(text, engine, key, None, rw.get("words") or cfg.get("rewrite_words") or 1500,
                         rw.get("language") or cfg.get("rewrite_lang") or "польском", os.path.join(data_dir(), "jobs"), say)


# ============ профили: свои мастер-промпты (profiles.py) ============

def profile_search_dirs():
    return profiles.profile_dirs(data_dir(), app_dir())


def list_profiles():
    return profiles.list_profiles(profile_search_dirs())


def load_active_profile(cfg, name=None, need_master=True):
    """Профиль по имени; name=None — из настроек (config.json, поле profile). Пусто — без профиля."""
    name = (cfg.get("profile") or "") if name is None else name
    if not name:
        return None
    try:
        return profiles.load_profile(name, profile_search_dirs(), need_master)
    except profiles.ProfileError as e:
        raise SystemExit(str(e))


def profile_job_dir(job_dir, prof):
    """У профиля своя папка задания рядом с обычной: свои сцены и картинки, не путаются с обычным режимом.
    Распознавание и сценарий берутся из обычной папки, чтобы не платить за них второй раз."""
    d = f"{job_dir}@{profiles.safe_name(prof['name'])}"
    os.makedirs(d, exist_ok=True)
    src, dst = os.path.join(job_dir, "transcript.json"), os.path.join(d, "transcript.json")
    if os.path.exists(src) and not os.path.exists(dst):
        try:
            shutil.copy(src, dst)
        except OSError:
            pass
    src, dst = os.path.join(job_dir, "script.txt"), os.path.join(d, "script.txt")
    try:  # сценарий всегда как в обычной папке: правили текст — профиль видит новый
        if os.path.exists(src):
            shutil.copy(src, dst)
        elif os.path.exists(dst):
            os.remove(dst)
    except OSError:
        pass
    return d


# ============ новый ролик из готового: тот же визуал, другая озвучка ============

REMIX_DIR = "новая озвучка"


def remix_job_dir(job_dir, src_dir):
    """Папка ремикса рядом с папкой новой озвучки. Совпала с исходной (тот же файл озвучки) — стоп."""
    d = profile_job_dir(job_dir, {"name": REMIX_DIR})
    if os.path.normcase(os.path.abspath(d)) == os.path.normcase(os.path.abspath(src_dir)):
        raise SystemExit("Новая озвучка должна быть другим файлом — этот ролик и так сделан из неё.")
    return d


def _link_or_copy(src, dst):
    if os.path.exists(dst):
        return
    try:
        os.link(src, dst)  # жёсткая ссылка: место на диске не тратится
    except OSError:
        shutil.copy2(src, dst)


def remix_prepare(src_dir, job_dir):
    """Картинки и оживлённые клипы исходного ролика → в папку ремикса."""
    n = 0
    for sub, ext in (("images", ".png"), ("videos", ".mp4")):
        sd, dd = os.path.join(src_dir, sub), os.path.join(job_dir, sub)
        if not os.path.isdir(sd):
            continue
        os.makedirs(dd, exist_ok=True)
        for f in os.listdir(sd):
            if f.endswith(ext) and f[:4].isdigit():
                _link_or_copy(os.path.join(sd, f), os.path.join(dd, f))
                n += 1
    for f in ("images.json", "videos.json"):
        if os.path.exists(os.path.join(src_dir, f)) and not os.path.exists(os.path.join(job_dir, f)):
            shutil.copy(os.path.join(src_dir, f), os.path.join(job_dir, f))
    return n


def remap_times(old_words, new_words, times, old_dur, new_dur):
    """Моменты старой озвучки → моменты новой: по совпавшим словам (та же речь, другой голос/темп).
    Не совпало и половины слов — растягиваем пропорционально длительности. → (новые моменты, способ)."""
    import bisect
    ow = [w for w in old_words or [] if str(w.get("text", "")).strip()]
    nw = [w for w in new_words or [] if str(w.get("text", "")).strip()]
    scale = (new_dur / old_dur) if old_dur else 1.0
    if len(ow) < 10 or len(nw) < 10:
        return [t * scale for t in times], "пропорционально"
    m = subs_style.match_keys([subs_style._key(str(w["text"])) for w in ow], [subs_style._key(str(w["text"])) for w in nw])
    pairs = [(i, j) for i, j in enumerate(m) if j is not None]
    if len(pairs) < 0.5 * len(ow):
        return [t * scale for t in times], "пропорционально"
    starts = [float(w["start"]) for w in ow]
    out = []
    pa = [i for i, _ in pairs]
    for t in times:
        i = min(len(ow) - 1, bisect.bisect_left(starts, t - 0.05))  # первое слово сцены
        k = bisect.bisect_left(pa, i)
        if k < len(pairs) and pairs[k][0] == i:
            j = pairs[k][1]
            nt = float(nw[j]["start"])
            if i > 0 and m[i - 1] is not None and m[i - 1] == j - 1:  # граница в паузе — на той же доле паузы, что в исходнике
                gap_old = starts[i] - float(ow[i - 1]["end"])
                pos = (t - float(ow[i - 1]["end"])) / gap_old if gap_old > 0 else 1.0
                pe = float(nw[j - 1]["end"])
                nt = pe + max(0.0, min(1.0, pos)) * max(0.0, nt - pe)
        elif k == 0:
            i1, j1 = pairs[0]
            nt = max(0.0, float(nw[j1]["start"]) - (starts[i1] - t) * scale)
        elif k >= len(pairs):
            i0, j0 = pairs[-1]
            nt = float(nw[j0]["end"]) + (t - float(ow[i0]["end"])) * scale
        else:
            (i0, j0), (i1, j1) = pairs[k - 1], pairs[k]
            a, b = float(ow[i0]["end"]), starts[i1]
            na, nb = float(nw[j0]["end"]), float(nw[j1]["start"])
            nt = na + (nb - na) * ((t - a) / (b - a) if b > a else 0.5)
        out.append(nt)
    return out, f"по словам ({len(pairs)} из {len(ow)} совпали)"


def remix_scenes(src_dir, tr, duration, job_dir, progress):
    """Сцены исходного ролика с новыми таймкодами под новую озвучку; промпты и картинки те же."""
    old = read_json(os.path.join(src_dir, "scenes.json")) or []
    if not old:
        raise SystemExit("У исходного ролика нет сцен (scenes.json) — сначала доделайте его.")
    old_tr = read_json(os.path.join(src_dir, "transcript.json")) or {}
    old_dur = float(old[-1].get("end") or 0) or duration
    starts = [float(s.get("start") or 0) for s in old]
    new_starts, how = remap_times(old_tr.get("words"), tr.get("words"), starts[1:], old_dur, duration)
    bounds = [0.0] + new_starts + [duration]
    for k in range(1, len(bounds) - 1):  # только вперёд, сцена не короче 0,4 с
        bounds[k] = max(bounds[k], bounds[k - 1] + 0.4)
    if bounds[-2] > duration - 0.4:  # хвост не влез — сжимаем последние границы
        for k in range(len(bounds) - 2, 0, -1):
            bounds[k] = min(bounds[k], bounds[k + 1] - 0.4)
    scenes = []
    for k, sc in enumerate(old):
        s2 = dict(sc)
        s2.update({"index": k, "start": round(bounds[k], 3), "end": round(bounds[k + 1], 3)})
        s2["duration"] = round(s2["end"] - s2["start"], 3)
        scenes.append(s2)
    write_json(os.path.join(job_dir, "scenes.json"), scenes)
    msg = f"сцены разложены по новой озвучке {how}: {len(scenes)} сцен, {old_dur:.0f} с → {duration:.0f} с"
    log(msg)
    progress("scenes", len(scenes), len(scenes), msg)
    return scenes


def run_job_dir(cfg, audio_path=None, script_text=None, voice_file=None, rewrite=None, profile=None, prompts_file=None, remix_from=None):
    """Папка задания заранее (для окна, чтобы показывать кадры). None — станет известна только после рерайта."""
    if rewrite and rewrite.get("on"):
        return None
    if script_text and script_text.strip():
        d = job_dir_for(os.path.abspath(voice_file))[0] if voice_file else script_job_dir(script_text)[0]
    elif audio_path:
        d = job_dir_for(os.path.abspath(audio_path))[0]
    else:
        return None
    if remix_from:
        return profile_job_dir(d, {"name": REMIX_DIR})
    if prompts_file:
        return profile_job_dir(d, {"name": READY_DIR})
    try:
        prof = load_active_profile(cfg, profile)
    except SystemExit:
        prof = None
    return profile_job_dir(d, prof) if prof else d


def make_profile_chat(prof, cfg, progress):
    """Чат для мастер-промпта: fast-gen (по умолчанию) или OpenAI-совместимый адрес (openai_base_url)."""
    def wait(sec, why):
        log(why)
        set_wait("llm", time.time() + sec)
        try:
            for _ in range(int(sec)):
                check_cancel()
                time.sleep(1)
        finally:
            clear_wait("llm")

    engine = (prof.get("llm") or "fastgen").lower()
    if engine == "manual" or cfg.get("profile_manual"):  # промпты пишет пользователь в своём чате и вставляет в окне
        return None, "вы сами (вставка ответа из чата)"
    if engine == "fastgen":
        key = cfg.get("fastgen_api_key") or (provider_keys(cfg, "fastgen") or [""])[0]
        if not key:
            raise SystemExit(f"Профиль «{prof['name']}» пишет промпты через fast-gen, но ключ fast-gen не введён.")
        model = prof.get("llm_model") or cfg.get("llm_model") or DEFAULT_LLM_MODEL
        return profiles.make_chat(prof, lambda: FastGen(key).s, BASE_URL + "/v1/chat/completions", model,
                                  wait=wait, check_cancel=check_cancel, log=log, service="fast-gen"), f"fast-gen ({model})"
    if engine == "openai":
        key = cfg.get("openai_api_key")
        if not key:
            raise SystemExit(f"Профиль «{prof['name']}» пишет промпты через OpenAI, но ключ OpenAI не введён.")
        model = prof.get("llm_model") or cfg.get("openai_model") or OPENAI_DEFAULT_MODEL

        def session():
            s = requests.Session()
            s.headers["Authorization"] = f"Bearer {key}"
            return s
        return profiles.make_chat(prof, session, endpoints.base("openai") + "/chat/completions", model,
                                  wait=wait, check_cancel=check_cancel, log=log, service="OpenAI"), f"OpenAI ({model})"
    raise SystemExit(f"Профиль «{prof['name']}»: неизвестная модель llm={engine!r} (можно fastgen или openai)")


def profile_script_text(job_dir, tr):
    """Текст для профиля: сценарий, если он есть (озвучка программой или «Готовая озвучка» к сценарию), иначе распознанный текст."""
    p = os.path.join(job_dir, "script.txt")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                t = f.read().strip()
            if t:
                return t, "сценарий"
        except OSError:
            pass
    return (tr.get("text") or " ".join(w["text"] for w in tr.get("words") or [])).strip(), "распознанный текст озвучки"


def apply_new_scenes(job_dir, scenes):
    """Записать сцены задания. Промпт кадра поменялся — его картинка и клипы удаляются (нарисуется заново);
    поменялась только длительность — пересобирается лишь клип. → сколько кадров перерисуется."""
    apply_edits(scenes, job_dir)  # свои промпты из правки кадра — не считаем их «изменившимися» и не стираем кадр
    scenes_path = os.path.join(job_dir, "scenes.json")
    old = {s.get("index"): s for s in (read_json(scenes_path) or []) if isinstance(s, dict)}
    redrawn = 0
    for s in scenes:
        o = old.get(s["index"])
        if not o:
            continue
        if o.get("prompt") != s["prompt"]:
            redo_files(job_dir, s["index"])
            redrawn += 1
        elif abs(float(o.get("duration") or 0) - s["duration"]) > 0.02:
            remove_scene_clips(job_dir, s["index"])
    for i in [i for i in old if isinstance(i, int) and i >= len(scenes)]:  # кадров стало меньше — лишние убрать
        redo_files(job_dir, i)
    if redrawn:
        log(f"у {redrawn} кадров изменились промпты — эти кадры будут нарисованы заново")
    write_json(scenes_path, scenes)
    return redrawn


# ============ готовые промпты из файла (.txt рядом с озвучкой) ============

READY_DIR = "готовые"


def find_prompts_file(audio_path):
    """Файл готовых промптов рядом с озвучкой: <имя>.prompts.txt или <имя>.txt, если в нём пронумерованные промпты."""
    if not audio_path:
        return ""
    base = os.path.splitext(audio_path)[0]
    for p in (base + ".prompts.txt", base + ".txt"):
        if os.path.isfile(p):
            try:
                blocks = read_prompts_file(p)
            except (OSError, UnicodeDecodeError):
                continue
            if sum(len(b["prompts"]) for b in blocks) >= profiles.READY_MIN_PROMPTS:
                return p
    return ""


def read_prompts_file(path):
    with open(path, encoding="utf-8-sig") as f:
        return profiles.parse_blocks(f.read())


def ready_scenes(prompts_file, tr, duration, job_dir, progress):
    """Сцены из готовых промптов: блок кончается фразой SYNC — она ищется в озвучке, кадры блока делят его время поровну."""
    blocks = read_prompts_file(prompts_file)
    if not blocks:
        raise SystemExit(f"В файле «{os.path.basename(prompts_file)}» не нашёл ни одного промпта. Нужны строки вида «001. …», "
                         f"после блока — строка SYNC и фраза.")
    summ = profiles.blocks_summary(blocks, duration)
    for w in summ["issues"]:
        log(f"готовые промпты: {w}")
    bounds, report = profiles.block_bounds(blocks, tr["words"], duration, log)
    scenes = profiles.build_scenes(profiles.ready_profile(), [""] * len(blocks), [b["prompts"] for b in blocks], bounds)
    profiles.BOARD.reset(profiles.READY_NAME, [""] * len(blocks), 0)
    for k, b in enumerate(blocks):
        profiles.BOARD.update(k + 1, first=b["numbers"][0], per=len(b["prompts"]), status="done", prompts=b["prompts"],
                              count=len(b["prompts"]), note="из файла", model=os.path.basename(prompts_file))
    apply_new_scenes(job_dir, scenes)
    found = sum(1 for r in report if r[1])
    log("готовые промпты: " + ", ".join(f"блок {k + 1}: {bounds[k + 1] - bounds[k]:.0f} с / {len(b['prompts'])} кадров"
                                         for k, b in enumerate(blocks))
        + (f"; фраз SYNC найдено {found} из {len(report)}" if report else ""))
    progress("scenes", len(scenes), len(scenes), f"сцен: {len(scenes)} (готовые промпты: блоков {len(blocks)}, "
                                                 f"~{summ.get('sec_per_frame', 0)} с на кадр)")
    return scenes


def profile_scenes(prof, cfg, tr, duration, job_dir, progress):
    """Сцены по мастер-промпту профиля: части сценария → промпты от модели → время частей в озвучке ÷ число кадров."""
    text, source = profile_script_text(job_dir, tr)
    parts = profiles.split_parts(text, prof)
    if not parts:
        raise SystemExit("Профиль: пустой текст — нечего делить на части.")
    chat, chat_name = make_profile_chat(prof, cfg, progress)
    progress("scenes", 0, 0, f"профиль «{prof['name']}»: {len(parts)} частей по ~{len(text) // len(parts)} символов "
                             f"({source}), промпты пишет {chat_name}")
    cache_dir = os.path.join(job_dir, "profile")
    profiles.BOARD.reset(prof["name"], parts, prof["prompts_per_part"], prof=prof, cache_dir=cache_dir, manual=chat is None)
    try:
        prompts = profiles.all_prompts(chat, prof, parts, cache_dir, progress, log, check_cancel, profiles.BOARD)
    except profiles.ProfileError as e:
        raise Retryable(str(e))
    bounds = profiles.part_bounds(parts, tr["words"], duration, log)
    scenes = profiles.build_scenes(prof, parts, prompts, bounds)
    apply_new_scenes(job_dir, scenes)
    per = ", ".join(f"{bounds[k + 1] - bounds[k]:.0f} с/{len(p)} кадров" for k, p in enumerate(prompts))
    log(f"профиль «{prof['name']}»: части {per}")
    progress("scenes", len(scenes), len(scenes), f"сцен: {len(scenes)} (профиль «{prof['name']}», частей {len(parts)})")
    return scenes


def resolve_source(cfg, audio_path, script_text, tts_service, tts_voice, progress, rewrite=None, voice_file=None):
    """Либо готовый mp3, либо сценарий (свой или после рерайта), который надо озвучить. Возвращает (audio_path, job_dir, base).
    voice_file — готовая озвучка к сценарию: озвучка не делается, сценарий сохраняется в задание (нужен профилям)."""
    global LAST_JOB_DIR
    if rewrite and rewrite.get("on"):
        script_text = rewrite_script(cfg, rewrite, progress)
        progress("rewrite", 1, 1, f"сценарий переписан: {len(script_text.split())} слов")
    if script_text and script_text.strip() and voice_file:
        audio_path = os.path.abspath(voice_file)
        job_dir, base = job_dir_for(audio_path)
        LAST_JOB_DIR = job_dir
        with open(os.path.join(job_dir, "script.txt"), "w", encoding="utf-8") as f:
            f.write(script_text.strip())
        progress("tts", 1, 1, "озвучка готовая — беру файл")
        return audio_path, job_dir, base
    if script_text and script_text.strip():
        job_dir, base = script_job_dir(script_text)
        LAST_JOB_DIR = job_dir
        audio_path = make_voiceover(cfg, script_text.strip(), tts_service or cfg.get("tts_service") or "voicegen",
                                    tts_voice if tts_voice is not None else cfg.get("tts_voice", ""), job_dir, progress)
        return audio_path, job_dir, base
    audio_path = os.path.abspath(audio_path)
    job_dir, base = job_dir_for(audio_path)
    LAST_JOB_DIR = job_dir
    return audio_path, job_dir, base


def prepare(audio_path=None, progress_cb=None, provider=None, mode="images", use_refs=False,
            script_text=None, tts_service=None, tts_voice=None, rewrite=None, profile=None, voice_file=None, prompts_file=None):
    """Первая половина: (озвучка) + транскрипция + сцены. Возвращает оценку для подтверждения."""
    progress = Progress(progress_cb)
    CANCEL.clear()
    cfg = load_config()
    providers = normalize_providers(provider or cfg.get("image_providers") or cfg.get("image_provider"))
    prof = None if prompts_file else load_active_profile(cfg, profile)
    audio_path, job_dir, base = resolve_source(cfg, audio_path, script_text, tts_service, tts_voice, progress, rewrite, voice_file)
    if prompts_file:
        job_dir = profile_job_dir(job_dir, {"name": READY_DIR})
    elif prof:
        job_dir = profile_job_dir(job_dir, prof)
    duration = audio_duration(audio_path)
    engine, text_api, _, _ = make_text_engine(cfg)
    tr = transcribe(engine, text_api, audio_path, job_dir, progress, duration)
    try:  # озвучка идёт минимум до конца последнего распознанного слова: страховка от заниженной длины файла
        last_word = float((tr.get("words") or [{}])[-1].get("end") or 0)
        if last_word > duration + 0.2:
            log(f"длина озвучки по файлу {duration:.1f} с, а последнее слово кончается на {last_word:.1f} с — беру {last_word:.1f} с")
            duration = last_word
    except (TypeError, ValueError, IndexError, AttributeError):
        pass
    scenes_path = os.path.join(job_dir, "scenes.json")
    if prompts_file:  # кадров = промптов в файле
        scenes = [{"index": i} for i in range(sum(len(b["prompts"]) for b in read_prompts_file(prompts_file)))]
        use_refs = False
    elif prof:  # кадров = частей × промптов на часть; сами промпты пишутся только при запуске
        text, _ = profile_script_text(job_dir, tr)
        scenes = [{"index": i} for i in range(len(profiles.split_parts(text, prof)) * prof["prompts_per_part"])]
        use_refs = False
    else:
        scenes = read_json(scenes_path)
        if scenes and not scenes_ok(scenes):
            log("сцены из старой версии с битыми таймкодами — режу заново")
            scenes = None
        if not scenes:
            scenes = split_scenes(tr["words"], duration)
            write_json(scenes_path, scenes)
    n = len(scenes)
    img_dir = os.path.join(job_dir, "images")
    have_images = sum(1 for s in scenes if os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png")))
    todo = n - have_images
    share = {p: len([i for i in range(todo) if providers[i % len(providers)] == p]) for p in providers}
    est = {
        "scenes": n, "duration": round(duration), "have_images": have_images,
        "providers": providers, "text_engine": engine,
        "fastgen_credits_images": share.get("fastgen", 0) * (4 if use_refs else 1) + (8 if use_refs and "fastgen" in providers else 0),
        "nonstop_images": share.get("nonstop", 0),
        "yougen_images": share.get("yougen", 0),
        "royal_images": share.get("royal", 0),
        "slider_images": share.get("slider", 0),
        "google_images": share.get("google", 0),
        "video_clips": n if mode == "video" else ((n + 1) // 2 if mode == "mixed" else 0),
        "minutes": round(1 + n * {"images": 0.15, "mixed": 0.7, "video": 1.2}.get(mode, 0.15)),
        "audio_path": audio_path, "job_dir": job_dir,
        "text_preview": tr["text"][:300],
    }
    progress("prepare", 1, 1, f"сцен: {n}, длительность {duration:.0f} с")
    return est


# ============ монтаж: сразу или в фоне, пока следующий ролик из очереди уже генерируется ============

ASSEMBLE_SPEC = "assemble.json"         # всё, что нужно монтажу: сцены, файлы, настройки вида на момент отправки
ASSEMBLE_STATUS = "assemble_status.json"  # как идёт фоновый монтаж (пишет процесс монтажа, читает окно)
ASSEMBLY_DEFERRED = False               # последний make_video отдал монтаж в фон


def look_snapshot():
    """Настройки, от которых зависит монтаж: переходы, движение картинок, обрезка клипов Veo."""
    return {"transitions": list(TRANSITIONS), "transition": TRANSITION, "order": TRANS_ORDER, "video_set": list(TRANS_VIDEO),
            "kb": KB_MODE, "zoom": VIDEO_ZOOM, "anchor": VIDEO_ANCHOR, "quality": VIDEO_QUALITY, "fx": FX, "edge": EDGE_CROP, "fast": FAST_TRANS}


def apply_look(lk):
    global TRANSITIONS, TRANSITION, TRANS_ORDER, TRANS_VIDEO, KB_MODE, VIDEO_ZOOM, VIDEO_ANCHOR, VIDEO_QUALITY
    lk = lk or {}
    global EDGE_CROP, FAST_TRANS
    EDGE_CROP = float(lk.get("edge") or 0)
    FAST_TRANS = lk.get("fast", True) is not False
    VIDEO_QUALITY = lk.get("quality") if lk.get("quality") in VIDEO_QUALITIES else "high"
    global FX
    FX = fx_settings({"fx": lk.get("fx") if isinstance(lk.get("fx"), dict) else {}})
    TRANSITIONS = list(lk.get("transitions") or TRANS_CLASSIC)
    TRANSITION = float(lk.get("transition") or 0.5)
    TRANS_ORDER = lk.get("order") or "cycle"
    TRANS_VIDEO = list(lk.get("video_set") or [])
    KB_MODE = lk.get("kb") or "classic"
    VIDEO_ZOOM = float(lk.get("zoom") or 1.04)
    VIDEO_ANCHOR = lk.get("anchor") or "top"


def _video_stream_len(path):
    out = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, creationflags=NO_WINDOW).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return audio_duration(path)


def ensure_full_length(mp4, audio_path, scenes=None):
    """Ролик не должен быть короче озвучки, что бы ни пошло не так при сборке: если короче больше чем на 0.3 с —
    дотягиваем видео плавным наездом на последний кадр (поток видео копируется, перекодирования нет) и заново ставим озвучку."""
    try:
        got, want = _video_stream_len(mp4), audio_duration(audio_path)
    except Exception as e:
        log(f"проверка длины не вышла: {str(e)[:100]}")
        return False
    tot = sum(float(s.get("duration") or 0) for s in (scenes or []))
    log(f"длины: сумма сцен {tot:.1f} с · видео {got:.1f} с · озвучка {want:.1f} с")
    need = want - got
    if need <= 0.3:
        return False
    log(f"видео короче озвучки на {need:.1f} с — дотягиваю последний кадр до конца озвучки")
    base = mp4 + ".fix"
    vonly, last, tail, lst, outp = base + ".v.mp4", base + ".png", base + ".tail.mp4", base + ".txt", base + ".out.mp4"
    try:
        run_ffmpeg(["-i", mp4, "-an", "-c:v", "copy", vonly])
        run_ffmpeg(["-sseof", "-0.25", "-i", vonly, "-update", "1", "-q:v", "2", last])
        render_tail_zoom(last, need + 0.1, tail)
        with open(lst, "w", encoding="utf-8") as f:
            for c in (vonly, tail):
                f.write("file '" + c.replace("\\", "/").replace("'", "'\\''") + "'\n")
        run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst, "-i", audio_path, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", outp])
        os.replace(outp, mp4)
        log(f"длина после дотяжки: {_video_stream_len(mp4):.1f} с")
        return True
    except Cancelled:
        raise
    except Exception as e:
        log(f"не удалось дотянуть видео до конца озвучки ({str(e)[:160]})")
        return False
    finally:
        for f in (vonly, last, tail, lst, outp):
            try:
                os.remove(f)
            except OSError:
                pass


def _dur(sec):
    sec = int(sec)
    return f"{sec // 3600} ч {sec % 3600 // 60} мин" if sec >= 3600 else f"{sec // 60} мин {sec % 60} с" if sec >= 60 else f"{sec} с"


# ===================== фоновая музыка =====================
MUSIC_FADE_IN, MUSIC_FADE_OUT, MUSIC_XF = 2.0, 3.0, 2.0   # плавность: вход, выход, перекрытие участков
MUSIC_EXT = (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus")


def music_lib_dir():
    return os.path.join(data_dir(), "music")


# настроение музыки: ключ → (название, описание для Voicer, слова в названии трека)
MOODS = {
    "calm": ("Спокойно", "calm gentle ambient piano and soft pads, warm, slow, peaceful, no drums",
             ("calm", "piano", "soft", "peace", "quiet", "gentle", "ambient", "relax", "light", "спокой", "тих", "нежн", "мягк", "пианино")),
    "tense": ("Тревожно", "slow tense dark strings, low drone, suspense, uneasy, no melody, no drums",
              ("dark", "tense", "tension", "suspense", "fear", "horror", "thriller", "uneasy", "mystery", "тревож", "мрач", "напряж", "страх", "тайн")),
    "sad": ("Грустно", "sad slow solo cello and soft piano, melancholic, mournful, emotional, no drums",
            ("sad", "cello", "melanch", "sorrow", "tear", "mourn", "lonely", "grief", "груст", "печал", "тоск", "слез", "виолонч")),
    "win": ("Торжественно", "triumphant uplifting orchestral brass and strings, hopeful, noble, no vocals",
            ("epic", "triumph", "victory", "brass", "hero", "glory", "hope", "uplift", "anthem", "торжеств", "побед", "эпик", "геро", "слав")),
    "act": ("Действие", "driving rhythmic percussion and fast strings, urgent, action, chase, no vocals",
            ("action", "chase", "drum", "battle", "fast", "rhythm", "drive", "fight", "run", "действи", "погон", "бит", "драк", "быстр")),
}


def mood_guess(name):
    """Настроение трека по названию файла: calm_piano → calm. Не поняли — пустая строка."""
    n = str(name or "").lower()
    best, hit = "", 0
    for k, (_ru, _pr, words) in MOODS.items():
        c = sum(1 for w in words if w in n)
        if c > hit:
            best, hit = k, c
    return best


MOOD_SYSTEM = """Ты музыкальный редактор документальных роликов. Раздели текст озвучки на %d–%d последовательных блоков по настроению повествования и для каждого блока выбери одно настроение из списка: calm (спокойно), tense (тревожно), sad (грустно), win (торжественно), act (действие). Блок меняется там, где меняется эмоция сцены, а не по абзацам; соседние блоки с одним настроением объединяй.
Верни только JSON: {"blocks":[{"from_text":"фраза из текста, с которой начинается блок, 4–10 слов подряд, дословно","mood":"calm|tense|sad|win|act"}]}
Текст может быть на любом языке: from_text — дословно из текста. Блоки идут по порядку, первый начинается с самого начала."""


def find_mood_blocks(llm, text, duration_s=None, limit=None):
    """Блоки музыки по сценарию → [{"id","from_text","mood","pos"}], pos — доля текста, где блок начинается."""
    text = (text or "").strip()
    words = len(text.split())
    if words < 60:
        return []
    n = limit or max(3, min(max(8, int((duration_s or 0) / 420)), int(round((duration_s / 150.0) if duration_s else words / 400.0))))
    items = sfx.chunk_items(llm, lambda per: MOOD_SYSTEM % (max(2, per - 2), per), text, n, "blocks", 1500)
    flat, idx = sfx._flat(text)
    out = []
    for k, it in enumerate(items or []):
        if not isinstance(it, dict):
            continue
        q = " ".join(str(it.get("from_text") or "").split())
        qk, _ = sfx._flat(q)
        at = sfx.find_near(flat, idx, qk, it.get("_off", 0)) if len(qk) >= 8 else -1
        if at < 0:
            if k == 0:
                at, q = 0, " ".join(text.split()[:8])
            else:
                continue
        pos = idx[at] / max(1, len(text)) if at > 0 else 0.0
        mood = str(it.get("mood") or "").strip().lower()
        mood = mood if mood in MOODS else "calm"
        if out and abs(pos - out[-1]["pos"]) < 0.03:
            continue
        if out and out[-1]["mood"] == mood:
            continue
        out.append({"id": f"m{len(out) + 1}", "from_text": q, "mood": mood, "pos": round(pos, 4)})
    if out and out[0]["pos"] > 0.01:
        out[0]["pos"] = 0.0
    return out[:int(n * 1.5) + 2]


MOOD_FIT_SYSTEM = """Ты музыкальный редактор документальных роликов, который слушают с закрытыми глазами. Выбери из текста озвучки ТОЛЬКО отрывки, где музыка уместна и усиливает историю: эмоциональные сцены, напряжение, перелом, кульминация, прощание. Сухие места (даты, цифры, перечисления, объяснения, обычный разговор) пропускай: там остаётся только голос. Нужно примерно %d отрывков из этого текста; отрывок длится от нескольких десятков секунд до нескольких минут.
Настроение каждого отрывка одно из: calm (спокойно), tense (тревожно), sad (грустно), win (торжественно), act (действие).
Верни только JSON: {"start_mood":"настроение самого начала этого текста","end_mood":"настроение самого конца этого текста","blocks":[{"from_text":"фраза, с которой отрывок начинается, 4–10 слов подряд, дословно","to_text":"фраза, на которой отрывок заканчивается, 4–10 слов подряд, дословно","mood":"calm|tense|sad|win|act"}]}
Текст может быть на любом языке: from_text и to_text — дословно из текста. Отрывки идут по порядку и не пересекаются."""


def find_music_fit(llm, text, duration_s=None, limit=None, edge_s=60.0):
    """Музыка только где уместна: отрывки сценария с настроением и концом + обязательные начало (хук) и финал.
    → [{"id","from_text","mood","pos","end","role"}] (pos/end — доли текста 0..1; role: intro | outro | "")."""
    text = (text or "").strip()
    words = len(text.split())
    if words < 60:
        return []
    n = limit or max(2, min(max(8, int((duration_s or 0) / 480)), int(round((duration_s / 480.0) if duration_s else words / 1200.0))))
    resps = sfx.chunk_resps(llm, lambda per: MOOD_FIT_SYSTEM % per, text, n, 1800)
    flat, idx = sfx._flat(text)
    L = max(1, len(text))
    ok = lambda m: m if m in MOODS else ""
    start_mood = ok(str((resps[0] or {}).get("start_mood") or "").strip().lower()) if isinstance(resps[0], dict) else ""
    end_mood = ok(str((resps[-1] or {}).get("end_mood") or "").strip().lower()) if isinstance(resps[-1], dict) else ""
    raw = []
    for r in resps:
        items = r.get("blocks") if isinstance(r, dict) else r
        for it in items or []:
            if not isinstance(it, dict):
                continue
            q = " ".join(str(it.get("from_text") or "").split())
            qk, _ = sfx._flat(q)
            at = sfx.find_near(flat, idx, qk, it.get("_off", 0)) if len(qk) >= 8 else -1
            if at < 0:
                continue
            pos = idx[at] / L
            e = pos
            tq, _ = sfx._flat(" ".join(str(it.get("to_text") or "").split()))
            if len(tq) >= 8:
                at2 = flat.find(tq, at)
                if at2 >= 0:
                    e = idx[min(len(idx) - 1, at2 + len(tq) - 1)] / L
            mood = ok(str(it.get("mood") or "").strip().lower()) or "calm"
            raw.append({"from_text": q, "mood": mood, "pos": pos, "end": e})
    raw.sort(key=lambda b: b["pos"])
    sec = float(duration_s or 0)
    edge = min(0.2, (edge_s / sec)) if sec else 0.04
    out = []
    for b in raw:
        if out and b["pos"] < out[-1]["end"] - 0.002:  # пересечение: поджимаем прошлый
            out[-1]["end"] = max(out[-1]["pos"] + 0.003, b["pos"] - 0.001)
        if b["end"] <= b["pos"] + 0.003:  # конец не нашёлся: берём около полутора минут
            b["end"] = min(1.0, b["pos"] + (min(0.2, 90.0 / sec) if sec else 0.03))
        out.append(b)
    for i in range(len(out) - 1):
        out[i]["end"] = min(out[i]["end"], out[i + 1]["pos"] - 0.001)
    # начало ролика — всегда (эмоциональный хук): первые edge, настроение начала
    first = out[0] if out else None
    intro_mood = start_mood or (first["mood"] if first else "calm")
    if first and first["pos"] < edge * 1.2:
        first.update(pos=0.0, role="intro", from_text=" ".join(text.split()[:8]))
        first["end"] = max(first["end"], edge)
    else:
        out.insert(0, {"from_text": " ".join(text.split()[:8]), "mood": intro_mood, "pos": 0.0, "end": edge, "role": "intro"})
    # финал — всегда: последние edge
    last = out[-1]
    outro_mood = end_mood or last["mood"]
    if len(out) > 1 and last["end"] > 1.0 - edge * 1.2:
        last.update(end=1.0, role="outro")
    elif len(out) > 1 or last["end"] < 1.0 - edge * 1.2:
        out.append({"from_text": " ".join(text.split()[-8:]), "mood": outro_mood, "pos": max(out[-1]["end"] + 0.001, 1.0 - edge), "end": 1.0, "role": "outro"})
    res = []
    for b in out:
        b.setdefault("role", "")
        if b["end"] - b["pos"] < 0.002:
            continue
        res.append({"id": f"m{len(res) + 1}", "from_text": b["from_text"], "mood": b["mood"], "pos": round(b["pos"], 4), "end": round(min(1.0, b["end"]), 4), "role": b["role"]})
    return res


def music_gen_dir():
    d = os.path.join(data_dir(), "music_gen")
    os.makedirs(d, exist_ok=True)
    return d


MOOD_VARIANTS = 9  # сколько общих треков на настроение копится на компьютере: новый ролик берёт те, что звучали давнее всего (или ещё не звучали)
MOOD_PER_VIDEO = 3  # сколько разных общих треков одного настроения играет в одном ролике: соседние блоки не повторяются
_MOOD_USED_LOCK = threading.Lock()


def mood_variants_for(video_key):
    """Какие общие треки взять ролику: {настроение: [номера]} — звучавшие давнее всего, сначала новые. Тот же ролик получает те же номера.
    Память — data/music_gen/used.json: {настроение: {номер: [когда, ролик]}}. Файлы, сделанные до появления памяти, считаются звучавшими в день создания."""
    path = os.path.join(music_gen_dir(), "used.json")
    out = {}
    with _MOOD_USED_LOCK:
        mem = read_json(path, {}) or {}
        if not isinstance(mem, dict):
            mem = {}
        for mood in MOODS:
            m = mem.get(mood) if isinstance(mem.get(mood), dict) else {}
            mine = sorted((int(k) for k, v in m.items() if str(k).isdigit() and int(k) < MOOD_VARIANTS and isinstance(v, list) and len(v) > 1 and v[1] == video_key),
                          key=lambda k: m[str(k)][2] if len(m[str(k)]) > 2 else k)
            if len(mine) >= MOOD_PER_VIDEO:
                out[mood] = mine[:MOOD_PER_VIDEO]
                continue

            def last(k):
                v = m.get(str(k))
                if isinstance(v, list) and v:  # намечен другому ролику (файл мог ещё не сделаться: ролик ждёт сборки)
                    return float(v[0])
                f = mood_track_file(mood, k)
                return os.path.getmtime(f) if os.path.isfile(f) else 0.0
            out[mood] = (mine + sorted((k for k in range(MOOD_VARIANTS) if k not in mine), key=lambda k: (last(k), k)))[:MOOD_PER_VIDEO]
        return out


def mood_variants_mark(video_key, used):
    """Запомнить, что ролик взял эти общие треки. used — {настроение: [номера по порядку]}."""
    path = os.path.join(music_gen_dir(), "used.json")
    with _MOOD_USED_LOCK:
        mem = read_json(path, {}) or {}
        if not isinstance(mem, dict):
            mem = {}
        for mood, ks in (used or {}).items():
            m = mem.setdefault(mood, {})
            for o, k in enumerate(ks):
                m[str(k)] = [time.time(), video_key, o]
        write_json(path, mem)


def mood_id_parts(x):
    """«sad», «sad~1», «voicer:sad~2» → ("sad", 2): настроение и номер общего трека (0 — основной)."""
    t = str(x or "").split(":", 1)[-1]
    m, _, k = t.partition("~")
    try:
        return m, max(0, min(MOOD_VARIANTS - 1, int(k))) if k else 0
    except ValueError:
        return m, 0


def mood_track_file(mood, variant=0):
    return os.path.join(music_gen_dir(), f"mood_{mood}.wav" if not variant else f"mood_{mood}_{variant}.wav")


def gen_music_mood(cfg, mood, variant=0):
    """Музыка настроения mood от Voicer (/v2/music): один раз на 30 с, бесшовная петля, кэш в data/music_gen. variant 1…2 — другой «голос» того же настроения."""
    sfx_setup()
    mood, v0 = mood_id_parts(mood) if ("~" in str(mood) or ":" in str(mood)) else (mood, 0)
    variant = variant or v0
    if mood not in MOODS:
        raise VoicerError(f"неизвестное настроение «{mood}»")
    out = mood_track_file(mood, variant)
    if os.path.isfile(out) and os.path.getsize(out) > 10000:
        return out
    style = ""
    if variant and mood in MOOD_STYLES:
        style = " Instrumentation: " + MOOD_STYLES[mood][variant % len(MOOD_STYLES[mood])] + "."
    prompt = ("Instrumental background music for a documentary narration, must not distract from speech. " + MOODS[mood][1]
              + "." + style + " No vocals, no lyrics, no speech. Steady mood from start to end, no intro, no ending.")
    raw = out + ".raw.wav"
    voicer_music_try(cfg, [prompt] * 3, raw)
    try:
        sfx.make_seamless(raw, out, xf=3.0)
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    return out


MOOD_STYLES = {  # разные «голоса» одного настроения: чтобы два грустных участка не звучали одинаково
    "calm": ["solo piano, slow and warm", "soft acoustic guitar and gentle pads", "harp and light strings, airy", "music box and soft piano, tender",
             "felt piano with distant warm pads", "nylon guitar, slow arpeggios", "soft woodwinds and strings, pastoral", "vibraphone and airy synth, dreamy"],
    "tense": ["low cello drone and sparse pizzicato", "dark synth pads with slow pulse", "dissonant strings, quiet and creeping", "deep bass notes and distant metallic textures",
              "muted piano notes in a dark space, sparse", "slow heartbeat pulse and low strings", "bowed double bass and breathy textures", "tremolo strings, restrained and cold"],
    "sad": ["solo cello, slow and mournful", "soft piano with a lonely violin", "viola and harp, quiet and tender", "melancholic acoustic guitar with soft strings",
            "solo violin, fragile and slow", "sparse felt piano, long pauses", "string quartet, mournful", "clarinet and soft piano, wistful"],
    "win": ["warm brass chorale and strings, noble", "full orchestra swelling gently, hopeful", "french horns and strings, dignified", "uplifting piano and strings, gradually rising",
            "soft choir-like pads and brass, solemn", "cellos and timpani, majestic and slow", "acoustic guitar and strings, proud and warm", "solo trumpet over strings, noble"],
    "act": ["fast driving percussion and staccato strings", "taiko drums and urgent low strings", "pulsing synth bass with tense strings", "rhythmic cellos and snare, relentless",
            "galloping low toms and brass stabs", "fast acoustic guitar strumming and percussion", "driving piano ostinato and strings", "deep drums and urgent brass"],
}


def _block_style(tid, mood, hint):
    """Какими инструментами сделан трек блока: из записи рядом с файлом; у старых без записи — если номер варианта был «0»."""
    f = music_block_file(tid)
    m = read_json(f[:-4] + ".json", None) if f else None
    if isinstance(m, dict) and m.get("mood") == mood and m.get("style"):
        return m["style"]
    if tid == "blk:" + hashlib.md5(f"{mood}|{hint}|0".encode("utf-8")).hexdigest()[:10]:
        styles = MOOD_STYLES.get(mood) or [MOODS[mood][1]]
        return styles[int(hashlib.md5(b"0").hexdigest(), 16) % len(styles)]
    return ""


def gen_music_block(cfg, mood, hint="", nonce="", like=""):
    """Отдельная музыка под один блок сценария (Voicer /v2/music): → (id, файл). id вида «blk:…» годится как track в настройках музыки."""
    sfx_setup()
    if mood not in MOODS:
        raise VoicerError(f"неизвестное настроение «{mood}»")
    hint = " ".join(str(hint or "").split())[:160]
    bid = hashlib.md5(f"{mood}|{hint}|{nonce}".encode("utf-8")).hexdigest()[:10]
    out = os.path.join(music_gen_dir(), f"blk_{bid}.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 10000:
        return "blk:" + bid, out
    styles = MOOD_STYLES.get(mood) or [MOODS[mood][1]]
    style = styles[int(hashlib.md5(str(nonce or "0").encode()).hexdigest(), 16) % len(styles)]
    pair = _block_style(like, mood, hint) if like else ""  # второй кусок «как в кино»: теми же инструментами
    style = pair or style
    said = " ".join(VOICE_TAG.sub(" ", hint).split())
    scene = f". It scores this moment of the story: {said}" if said else ""
    prompt = ("Instrumental background music for a documentary narration, must not distract from speech. " + MOODS[mood][0] + " mood: " + style
              + scene
              + (". A second cue of the same score: same instruments and slow tempo, a different, more open melody" if like else "")
              + ". No vocals, no lyrics, no speech. Steady mood from start to end, no intro, no ending.")
    raw = out + ".raw.wav"
    voicer_music_try(cfg, [prompt, prompt, prompt.replace(scene, "") if scene else prompt], raw)  # последняя попытка — без текста истории: на нём сервер иногда спотыкается
    try:
        sfx.make_seamless(raw, out, xf=3.0)
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    write_json(out[:-4] + ".json", {"mood": mood, "style": style, "like": str(like or "")})
    return "blk:" + bid, out


def music_block_file(tid):
    """Файл музыки под блок по id «blk:…» (или пустая строка)."""
    bid = re.sub(r"[^0-9a-f]", "", str(tid or "").split(":", 1)[-1])[:16]
    f = os.path.join(music_gen_dir(), f"blk_{bid}.wav")
    return f if bid and os.path.isfile(f) else ""


# ===== музыка «как в кино»: в длинном блоке музыка входит тихо, раскрывается, уходит в тишину и возвращается, а не крутится по кругу =====
CINE_MIN = 90.0  # короче — блок играет ровно, как раньше
CINE_FI, CINE_FO = 3.5, 6.0  # вход и уход захода, секунды
CINE_SYSTEM = """Ты композитор и музыкальный редактор кино. Даны куски озвучки, под которыми стоит музыка; предложения пронумерованы. Для каждого куска выбери:
peak — номер предложения, где чувство сильнее всего (там музыка звучит в полную силу);
hush — номер предложения, на котором музыке лучше замолчать: важные слова, тихое признание, пауза, сухие факты. hush не равен peak и не стоит рядом с ним.
Верни только JSON: {"blocks":[{"n":1,"peak":5,"hush":9}]}. Язык текста любой."""


def cine_moments(llm, texts):
    """Самое сильное и самое тихое место в каждом куске: [(peak, hush)] в долях куска 0..1 или None."""
    cuts, lines = [], []
    for n, t in enumerate(texts):
        t = " ".join(str(t or "").split())
        sents, at = [], 0
        for s in re.split(r"(?<=[.!?…])\s+", t):
            if s.strip():
                sents.append((at / max(1, len(t)), (at + len(s)) / max(1, len(t)), s))
            at += len(s) + 1
        cuts.append(sents)
        lines.append(f"КУСОК {n + 1}\n" + "\n".join(f"{k + 1}. {s[2][:220]}" for k, s in enumerate(sents)))
    res = [(None, None)] * len(texts)
    r = llm.chat_json(CINE_SYSTEM, "\n\n".join(lines)[:60000], max_tokens=1500)
    for it in (r.get("blocks") if isinstance(r, dict) else r) or []:
        try:
            n = int(it.get("n")) - 1
            def mid(k):
                k = int(it.get(k) or 0) - 1
                return (cuts[n][k][0] + cuts[n][k][1]) / 2 if 0 <= k < len(cuts[n]) else None
            if 0 <= n < len(res):
                res[n] = (mid("peak"), mid("hush"))
        except (TypeError, ValueError, AttributeError):
            continue
    return res


def cine_layout(sec, peak=None, hush=None, role=""):
    """Заходы музыки в блоке длиной sec секунд: [{a, b (секунды от начала блока), open — секунда, где тихое вступление раскрывается (или None), pk — секунда пика (или None), x — второй трек}]."""
    L = float(sec)
    if L < CINE_MIN:
        return []
    n = 2 if L < 200 else 3 if L < 330 else max(4, min(8, int(round(L / 100.0))))
    gap = max(12.0, min(45.0, L * (0.22 if n == 2 else 0.30 / (n - 1))))
    ph = (L - gap * (n - 1)) / n
    gaps = [[ph * (k + 1) + gap * k, ph * (k + 1) + gap * (k + 1)] for k in range(n - 1)]
    lim = ph * 0.35
    P, H = (float(peak) * L if peak is not None else None), (float(hush) * L if hush is not None else None)
    if H is not None and (P is None or abs(H - P) > gap):  # тишина — на важных словах
        k = min(range(len(gaps)), key=lambda q: abs(sum(gaps[q]) / 2 - H))
        d = max(-lim, min(lim, H - sum(gaps[k]) / 2))
        gaps[k] = [gaps[k][0] + d, gaps[k][1] + d]
    if P is not None:  # пик не должен попасть в тишину: музыка успевает войти до него
        for k, (g0, g1) in enumerate(gaps):
            if g0 - 4 < P < g1 + 8:
                lo = (gaps[k - 1][1] if k else 0.0) + 18.0  # короче 18 секунд заход не бывает
                hi = (gaps[k + 1][0] if k + 1 < len(gaps) else L) - 18.0
                w = g1 - g0
                opts = [x for x in ((P - 12.0 - w, P - 12.0), (P + 8.0, P + 8.0 + w)) if x[0] >= lo and x[1] <= hi]
                if opts:
                    gaps[k] = list(min(opts, key=lambda x: abs(x[0] - g0)))
                break
    edges = [0.0] + [x for g in gaps for x in g] + [L]
    out = []
    for k in range(n):
        a, b = edges[2 * k], edges[2 * k + 1]
        out.append({"a": round(a, 2), "b": round(b, 2), "open": None, "pk": None, "x": bool(k % 2) and L >= 150})
    for q in out:
        if P is not None and q["a"] + 6 < P < q["b"] - 6:
            q["pk"] = round(P, 2)
    first = out[0]
    if role != "intro" and first["b"] - first["a"] >= 25:  # начало ролика входит сразу в полную силу: это хук
        d = first["b"] - first["a"]
        first["open"] = round(first["a"] + max(10.0, min(d * 0.45, (first["pk"] - first["a"] - 8.0) if first["pk"] else d * 0.35)), 2)
    if P is None:
        last = out[-1]
        last["pk"] = round(last["a"] + (last["b"] - last["a"]) * 0.45, 2)
    return out


def voice_pause_near(audio, t, reach=4.0):
    """Ближайшая к секунде t пауза в озвучке (середина самой длинной паузы рядом). Нет паузы — t."""
    import array
    a = max(0.0, t - reach)
    r = subprocess.run([ffmpeg_bin(), "-loglevel", "error", "-ss", f"{a:.2f}", "-t", f"{reach * 2:.2f}", "-i", audio, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                       capture_output=True, creationflags=NO_WINDOW)
    s = array.array("h", r.stdout[:len(r.stdout) // 2 * 2])
    w = 400  # 50 мс
    lev = [math.sqrt(sum(x * x for x in s[i:i + w]) / w) for i in range(0, len(s) - w + 1, w)]
    if len(lev) < 20:
        return t
    thr = max(40.0, sorted(lev)[int(len(lev) * 0.8)] * 0.12)
    best, i = None, 0
    while i < len(lev):
        if lev[i] >= thr:
            i += 1
            continue
        j = i
        while j < len(lev) and lev[j] < thr:
            j += 1
        if j - i >= 4:  # от 0,2 с
            mid = a + (i + j) / 2 * 0.05
            score = min(1.5, (j - i) * 0.05) - abs(mid - t) * 0.12
            if best is None or score > best[0]:
                best = (score, mid)
        i = j
    return round(best[1], 2) if best else t


def cine_snap(ph, start, audio):
    """Вход и уход каждого захода — в паузах голоса. ph — из cine_layout, start — секунда начала блока в озвучке."""
    for k, q in enumerate(ph):
        if k > 0:
            q["a"] = round(voice_pause_near(audio, start + q["a"]) - start, 2)
        if k < len(ph) - 1:
            q["b"] = round(voice_pause_near(audio, start + q["b"]) - start, 2)
    return ph


_CINE_SRC = {}  # собранный заход → исходный трек: по нему меряется общая громкость, чтобы тихое вступление её не сбивало


def cine_dir():
    d = os.path.join(music_gen_dir(), "cine")
    os.makedirs(d, exist_ok=True)
    return d


def cine_render(src, length, op=None, pk=None):
    """Заход как один файл: трек по кругу, вступление приглушено и раскрывается на секунде op, на pk чуть громче. Вход и уход добавляет микшер."""
    st = os.stat(src)
    ln = math.ceil(float(length)) + 12
    key = hashlib.md5(f"3|{os.path.abspath(src)}|{st.st_size}|{int(st.st_mtime)}|{ln}|{op}|{pk}".encode("utf-8")).hexdigest()[:14]
    out = os.path.join(cine_dir(), f"cine_{key}.flac")
    if not (os.path.isfile(out) and os.path.getsize(out) > 5000):
        norm = track_norm_db(src)
        sw = f"(1+0.33*max(0,1-abs(t-{pk:.2f})/14))" if pk is not None else "1"  # до +2,5 дБ
        if op is None:
            fc = f"[0:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln},volume={norm:.2f}dB,volume='{sw}':eval=frame,alimiter=limit=0.95[o]"
        else:
            lp = os.path.join(cine_dir(), f"lp_{key}.wav")
            run_ffmpeg(["-i", src, "-t", "90", "-af", "lowpass=f=900:p=2", "-ar", "44100", "-ac", "2", lp])
            try:
                lift = max(-2.0, min(8.0, _lufs(src, 90) - _lufs(lp) - 2.0))  # приглушённое на 2 дБ тише открытого, но слышно
            finally:
                try:
                    os.remove(lp)
                except OSError:
                    pass
            m = f"clip((t-{op:.2f})/7,0,1)"
            fc = (f"[0:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln},volume={norm:.2f}dB,asplit=2[x][y];"
                  f"[x]lowpass=f=900:p=2,volume='{10 ** (lift / 20.0):.4f}*(1-{m})':eval=frame[q];[y]volume='{m}*{sw}':eval=frame[w];"
                  f"[q][w]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95[o]")
        tmp = out + ".part.flac"
        run_ffmpeg(["-stream_loop", "-1", "-i", src, "-filter_complex", fc, "-map", "[o]", "-t", str(ln), "-c:a", "flac", "-sample_fmt", "s16", tmp])
        os.replace(tmp, out)
        cine_prune()
    else:
        try:
            os.utime(out)
        except OSError:
            pass
    _CINE_SRC[out] = src
    return out


def cine_prune(limit=2_000_000_000):
    """Собранные заходы не копим: больше 2 ГБ — удаляются самые давние, кроме тронутых за последние двое суток."""
    try:
        fs = sorted(((os.path.getmtime(f), os.path.getsize(f), f) for f in (os.path.join(cine_dir(), n) for n in os.listdir(cine_dir()))), reverse=True)
        tot = 0
        for mt, sz, f in fs:
            tot += sz
            if tot > limit and time.time() - mt > 172800:
                os.remove(f)
    except OSError:
        pass


def cine_expand(seg, phrases, total, alt=""):
    """Блок → заходы: каждый — свой отрезок со своим файлом. Поправка громкости блока и номер блока сохраняются."""
    ln = (seg["b"] - seg["a"]) * total
    base = float(phrases[-1]["b"])
    k = ln / base if base > 1 else 1.0  # блок подвинули или озвучка другой длины — заходы растягиваются вместе с ним
    out = []
    for i, q in enumerate(phrases):
        a, b = float(q["a"]) * k, float(q["b"]) * k
        if b - a < 8:
            continue
        rel = lambda v: round((float(v) * k) - a, 2) if v is not None else None
        f = cine_render(alt if q.get("x") and alt else seg["file"], b - a, rel(q.get("open")), rel(q.get("pk")))
        s = dict(seg, file=f, a=seg["a"] + a / total, b=seg["a"] + b / total, loop=False)
        if i > 0:
            s["fi"] = CINE_FI
        if i < len(phrases) - 1:
            s["fo"] = CINE_FO
        out.append(s)
    return out


def music_resolve(cfg, ui):
    """Настройка музыки из окна → {"segs": [{file, a, b, loop}], rel, duck, duck_db} или None. Треки берутся из библиотеки по id."""
    if not isinstance(ui, dict) or not ui.get("on"):
        return None
    lib = {t.get("id"): t for t in (cfg.get("music_lib") or []) if isinstance(t, dict)}
    segs = []
    for ui_i, s in enumerate(ui.get("segs") or []):
        if (s or {}).get("on", True) is False:
            continue
        tid = str((s or {}).get("track") or "")
        if tid.startswith("blk:"):  # музыка, сделанная под этот блок (уже лежит на диске)
            bf = music_block_file(tid)
            t = {"file": bf, "name": "Под участок"} if bf else None
        elif tid.startswith("voicer:"):  # музыку этого настроения делает Voicer (один раз, дальше из кэша)
            try:
                t = {"file": gen_music_mood(cfg, tid.split(":", 1)[1]), "name": "Voicer · " + MOODS.get(mood_id_parts(tid)[0], ("",))[0]}
            except Cancelled:
                raise
            except Exception as e:
                log(f"музыка: Voicer не сделал «{tid}» ({str(e)[:140]}) — участок пропущен")
                continue
        else:
            t = lib.get(tid)
        f = (t or {}).get("file") or ""
        if not (f and os.path.isfile(f)):
            log(f"музыка: трека «{(t or {}).get('name') or (s or {}).get('track')}» нет на диске — участок пропущен")
            continue
        tr = sfx._trim_of((s or {}).get("trim"))
        if tr and tr[1] - tr[0] >= 5.0:  # блок использует только выбранную часть трека (бесшовной петлёй)
            try:
                f = sfx.amb_trim(f, tr[0], tr[1])
            except Exception as e:
                log(f"музыка: обрезка трека не вышла ({str(e)[:100]}) — беру трек целиком")
        try:
            a = max(0.0, min(1.0, float(s.get("a", 0))))
            b = max(0.0, min(1.0, float(s.get("b", 1))))
        except (TypeError, ValueError):
            continue
        if b - a < 0.002:
            continue
        try:
            gn = max(-36.0, min(12.0, float(s.get("gain") or 0.0)))  # поправка громкости этого блока, дБ
        except (TypeError, ValueError):
            gn = 0.0
        one = {"file": f, "a": a, "b": b, "loop": s.get("loop", True) is not False, "gain": gn, "ui": ui_i}
        parts = None
        if isinstance(s.get("cine"), list) and len(s["cine"]) > 1 and tid.startswith(("blk:", "voicer:")):
            try:
                tot = float(ui.get("dur") or 0)
                if tot > 60:
                    alt = music_block_file(s["alt"]) if str(s.get("alt") or "").startswith("blk:") else ""
                    parts = cine_expand(one, s["cine"], tot, alt)
            except Cancelled:
                raise
            except Exception as e:
                log(f"музыка: блок {ui_i + 1} «как в кино» не вышел ({str(e)[:140]}) — играет ровно")
        segs.extend(parts or [one])
    if not segs:
        return None
    try:
        rel = max(-40.0, min(-3.0, float(ui.get("rel", -11))))
    except (TypeError, ValueError):
        rel = -11.0
    try:
        dk = max(3.0, min(10.5, float(ui.get("duck_db", 5))))
    except (TypeError, ValueError):
        dk = 5.0
    return {"segs": segs, "rel": rel, "duck": ui.get("duck", True) is not False, "duck_db": dk, "atm": ("low" if (ui.get("atm") == "off" and not ui.get("atm_set")) else ui.get("atm")) if ui.get("atm") in ("off", "low", "soft", "keep") else "low"}


def _lufs(path, seconds=None):
    """Интегральная громкость файла (LUFS); тишина — −70."""
    args = [ffmpeg_bin(), "-hide_banner", "-nostats"]
    if seconds:
        args += ["-t", str(seconds)]
    args += ["-i", path, "-filter_complex", "ebur128", "-f", "null", "-"]
    r = subprocess.run(args, capture_output=True, creationflags=NO_WINDOW)
    txt = r.stderr.decode(errors="replace")
    found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", txt)
    return float(found[-1]) if found else -70.0


def music_plan(segs, total, offset=0.0, span=None, with_idx=False):
    """Участки в секундах относительно начала выбранного куска: [(файл, начало, конец, loop, плавный_вход, плавный_выход)].
    Соседние участки перекрываются на MUSIC_XF — стык без щелчка."""
    end_all = span if span else total - offset
    out = []
    n = len(segs)
    for i, s in enumerate(segs):
        s0, e0 = s["a"] * total - offset, s["b"] * total - offset
        has_prev = i > 0 and abs(segs[i - 1]["b"] - s["a"]) < 0.02 and s.get("fi") is None  # fi/fo — заход «как в кино»: вокруг него тишина
        has_next = i < n - 1 and abs(segs[i + 1]["a"] - s["b"]) < 0.02 and s.get("fo") is None
        st = s0 - (MUSIC_XF / 2 if has_prev else 0)
        en = e0 + (MUSIC_XF / 2 if has_next else 0)
        fi = s["fi"] if s.get("fi") is not None else MUSIC_XF if has_prev else MUSIC_FADE_IN
        fo = s["fo"] if s.get("fo") is not None else MUSIC_XF if has_next else MUSIC_FADE_OUT
        if en <= 0 or st >= end_all:
            continue
        out.append((s["file"], st, en, s["loop"], fi, fo, float(s.get("gain") or 0.0)) + ((s.get("ui", i),) if with_idx else ()))
    return out


_TRK_LU = {}


def track_norm_db(path, target=-20.0):
    """На сколько дБ поднять или опустить трек, чтобы все треки звучали одинаково громко (по первым 90 секундам); кэш на файл. Тихие и громкие треки выравниваются сами."""
    if os.path.basename(path).startswith("cine_"):
        return 0.0  # выровнен при сборке захода
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_size, int(st.st_mtime))
        if key not in _TRK_LU:
            lu = _lufs(path, 90)
            _TRK_LU[key] = None if lu <= -69 else max(-20.0, min(20.0, target - lu))
        return _TRK_LU[key] or 0.0
    except Exception:
        return 0.0


def _bed_lufs(plan, bed, work):
    """Громкость музыки куска. Если есть заходы «как в кино», меряем те же места с исходными треками: тихое вступление не должно поднимать всю музыку."""
    if not any(x[0] in _CINE_SRC for x in plan):
        return _lufs(bed)
    args, filt = [], []
    for k, x in enumerate(plan):
        f, st, en = _CINE_SRC.get(x[0], x[0]), x[1], x[2]
        ss = max(0.0, st)
        args += (["-stream_loop", "-1"] if (x[0] in _CINE_SRC or x[3]) else []) + ["-t", f"{en - ss:.2f}", "-i", f]
        filt.append(f"[{k}:a]aresample=44100,aformat=channel_layouts=stereo,volume={track_norm_db(f):.1f}dB,adelay={int(ss * 1000)}|{int(ss * 1000)}[m{k}]")
    filt.append("".join(f"[m{k}]" for k in range(len(plan))) + (f"amix=inputs={len(plan)}:duration=longest:dropout_transition=0:normalize=0[o]" if len(plan) > 1 else "anull[o]"))
    flat = os.path.join(work, "bed_flat.flac")
    run_ffmpeg([*args, "-filter_complex", ";".join(filt), "-map", "[o]", "-c:a", "flac", flat])
    return _lufs(flat)


def build_music_mix(voice, segs, total, rel_db, duck, duck_db, out_path, offset=0.0, span=None, voice_lufs=None):
    """Голос + музыка → out_path (m4a). total — длина всей озвучки (для долей), offset/span — кусок для прослушивания.
    Музыка подгоняется так, чтобы её громкость была на rel_db ниже голоса; под речью прижимается на duck_db."""
    plan = music_plan(segs, total, offset, span)
    if not plan:
        raise RuntimeError("нет участков музыки в этом куске")
    work = out_path + ".work"
    os.makedirs(work, exist_ok=True)
    try:
        # 1) «постель» из участков: у каждого свой трек, повтор по кругу, плавный вход и выход
        args, filt, labels = [], [], []
        for k, (f, st, en, loop, fi, fo, gn) in enumerate(plan):
            ss = max(0.0, st)
            ln = en - ss
            skip = max(0.0, -st)  # участок уже идёт к началу куска — входим в трек не с нуля
            if loop:
                args += ["-stream_loop", "-1"]
            if skip > 0:
                args += ["-ss", f"{skip:.2f}"]
            args += ["-i", f]
            fade_in = min(fi, ln / 2)
            fade_out = min(fo, ln / 2)
            fl = (f"[{k}:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln:.3f},asetpts=PTS-STARTPTS,volume={track_norm_db(f):.1f}dB,"
                  f"afade=t=in:st=0:d={fade_in:.2f},afade=t=out:st={max(0.0, ln - fade_out):.3f}:d={fade_out:.2f},"
                  f"adelay={int(ss * 1000)}|{int(ss * 1000)}[m{k}]")
            filt.append(fl)
            labels.append(f"[m{k}]")
        if len(plan) == 1:
            filt.append("[m0]anull[bed]")
        else:
            filt.append("".join(labels) + f"amix=inputs={len(plan)}:duration=longest:dropout_transition=0:normalize=0[bed]")
        bed = os.path.join(work, "bed.flac")
        run_ffmpeg([*args, "-filter_complex", ";".join(filt), "-map", "[bed]", "-c:a", "flac", bed])
        # 2) громкость: голос и музыка в LUFS → добавка в дБ
        lv = voice_lufs if voice_lufs is not None else _lufs(voice)
        lm = _bed_lufs(plan, bed, work)
        gain = max(-40.0, min(20.0, (lv + rel_db) - lm))
        log(f"музыка: голос {lv:.1f} LUFS, музыка {lm:.1f} LUFS → добавка {gain:+.1f} дБ (цель: на {abs(rel_db):.0f} дБ тише голоса)")
        # 3) смешивание; под речью музыка прижимается (sidechain по голосу)
        # поправка громкости отдельных блоков (дБ) накладывается ПОСЛЕ выравнивания всей музыки, плавно (1,5 с на входе и выходе), иначе выравнивание её съело бы
        terms = [f"if(between(t,{max(0.0, st):.2f},{en:.2f}),1+({10 ** (gn / 20.0):.4f}-1)*min(1,min((t-{st:.2f})/1.5,({en:.2f}-t)/1.5)),1)" for (_f, st, en, _l, _fi, _fo, gn) in plan if abs(gn) > 0.05]
        flt = f"[1:a]volume={gain:.2f}dB[mu0]" + (f";[mu0]volume='{'*'.join(terms)}':eval=frame[mu]" if terms else ";[mu0]anull[mu]")
        if duck:
            thr = max(0.001, min(1.0, 10 ** ((lv - 12.0) / 20.0)))
            ratio = 1.0 / (1.0 - min(duck_db, 10.5) / 12.0)
            flt += (f";[0:a]asplit=2[v][sc];[mu][sc]sidechaincompress=threshold={thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[md]"
                    f";[v][md]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.97[out]")
        else:
            flt += ";[0:a][mu]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.97[out]"
        run_ffmpeg(["-i", voice, "-i", bed, "-filter_complex", flt, "-map", "[out]", "-c:a", "aac", "-b:a", "192k", out_path])
        return {"voice_lufs": lv, "music_lufs": lm, "gain": gain}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_music_stems(voice, segs, total, rel_db, duck, duck_db, out_dir, offset=0.0, span=None, voice_lufs=None):
    """Для плеера «в сцене»: музыка БЕЗ голоса, отдельным файлом на каждый блок в куске — с той же громкостью и прижатием под голос, что в ролике.
    → [{"file", "block" (номер блока в окне), "gain" (поправка блока, дБ), "rel"}]."""
    plan = music_plan(segs, total, offset, span, with_idx=True)
    if not plan:
        return []
    os.makedirs(out_dir, exist_ok=True)
    def src_chain(k, f, st, en, loop, fi, fo):
        ss = max(0.0, st)
        ln = en - ss
        skip = max(0.0, -st)
        args = (["-stream_loop", "-1"] if loop else []) + (["-ss", f"{skip:.2f}"] if skip > 0 else []) + ["-i", f]
        fl = (f"[{k}:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln:.3f},asetpts=PTS-STARTPTS,volume={track_norm_db(f):.1f}dB,"
              f"afade=t=in:st=0:d={min(fi, ln / 2):.2f},afade=t=out:st={max(0.0, ln - min(fo, ln / 2)):.3f}:d={min(fo, ln / 2):.2f},adelay={int(ss * 1000)}|{int(ss * 1000)}")
        return args, fl
    # общая добавка — как в ролике: по громкости всей музыки куска
    args, filt = [], []
    for k, (f, st, en, loop, fi, fo, gn, ui) in enumerate(plan):
        a1, f1 = src_chain(k, f, st, en, loop, fi, fo)
        args += a1
        filt.append(f1 + f"[m{k}]")
    filt.append("".join(f"[m{k}]" for k in range(len(plan))) + (f"amix=inputs={len(plan)}:duration=longest:dropout_transition=0:normalize=0[bed]" if len(plan) > 1 else "anull[bed]"))
    bed = os.path.join(out_dir, "bed.flac")
    run_ffmpeg([*args, "-filter_complex", ";".join(filt), "-map", "[bed]", "-c:a", "flac", bed])
    lv = voice_lufs if voice_lufs is not None else _lufs(voice)
    lm = _bed_lufs(plan, bed, out_dir)
    gain = max(-40.0, min(20.0, (lv + rel_db) - lm))
    ln_all = span or (total - offset)
    out = []
    for k, (f, st, en, loop, fi, fo, gn, ui) in enumerate(plan):
        a1, f1 = src_chain(1, f, st, en, loop, fi, fo)
        fl = f1 + f",apad,atrim=0:{ln_all:.3f},volume={gain + gn:.2f}dB[mu]"
        if duck:
            thr = max(0.001, min(1.0, 10 ** ((lv - 12.0) / 20.0)))
            ratio = 1.0 / (1.0 - min(duck_db, 10.5) / 12.0)
            fl += f";[mu][0:a]sidechaincompress=threshold={thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[o]"
        else:
            fl += ";[mu]anull[o]"
        o = os.path.join(out_dir, f"mus_{k}.wav")
        run_ffmpeg(["-i", voice, *a1, "-filter_complex", fl, "-map", "[o]", "-t", f"{ln_all:.3f}", "-ar", "24000", "-ac", "2", "-c:a", "pcm_s16le", o])
        same = next((x for x in out if x["block"] == ui), None)
        if same:  # два захода одного блока в куске — одна дорожка в плеере
            j = os.path.join(out_dir, f"mus_{k}j.wav")
            run_ffmpeg(["-i", same["file"], "-i", o, "-filter_complex", "[0:a][1:a]amix=inputs=2:normalize=0:duration=longest[o]", "-map", "[o]", "-ar", "24000", "-ac", "2", "-c:a", "pcm_s16le", j])
            same["file"] = j
            continue
        out.append({"file": o, "block": ui, "gain": gn, "rel": rel_db})
    return out


def mix_music(spec, audio_path, job_dir, progress=None):
    """Монтаж: озвучка + фоновая музыка → новый файл звука. Любая неудача — ролик идёт без музыки, а не падает."""
    m = spec.get("music")
    if not m or not m.get("segs"):
        return audio_path
    try:
        if progress:
            progress("render", 0, 0, "микшер: музыка под озвучку")
        total = audio_duration(audio_path)
        out = os.path.join(job_dir, "audio_music.m4a")
        t0 = time.time()
        build_music_mix(audio_path, m["segs"], total, m.get("rel", -11.0), m.get("duck", True), m.get("duck_db", 5.0), out)
        log(f"время: музыка (микшер) — {_dur(time.time() - t0)}")
        return out
    except Cancelled:
        raise
    except Exception as e:
        log(f"музыка: не получилось ({str(e)[:200]}) — ролик собираю без музыки")
        return audio_path


def finish_video(spec, progress):
    """Монтаж готового задания: клипы, переходы, звук, субтитры, копии скорости, уборка. spec — из make_video."""
    apply_look(spec.get("look"))
    scenes, img_dir, job_dir, out_mp4 = spec["scenes"], spec["img_dir"], spec["job_dir"], spec["out_mp4"]
    videos = {int(k): v for k, v in (spec.get("videos") or {}).items()}
    audio_path, motion = spec["audio_path"], spec.get("motion")
    voice_lu = None
    if spec.get("sounds"):  # громкость голоса нужна, чтобы звуки и фон были «тише голоса на N дБ» по-настоящему, а не от эталона
        try:
            voice_lu = _lufs(audio_path, 600)
            if voice_lu <= -69:
                voice_lu = None
            else:
                log(f"звуки и фон: голос {voice_lu:.1f} LUFS, поправка {sfx.voice_corr_db(voice_lu):+.1f} дБ к эталону {sfx.VOICE_REF_LUFS:.0f}")
        except Exception:
            voice_lu = None
    atm_ranges, atm_depth = None, 1.0
    _m = spec.get("music")
    if _m and _m.get("segs") and spec.get("sounds") and _m.get("atm", "low") != "keep":  # музыка играет — фон под ней выключается или едва слышен, потом плавно возвращается
        try:
            _tot = audio_duration(audio_path)
            atm_ranges = [(float(s["a"]) * _tot, float(s["b"]) * _tot) for s in _m["segs"]]
            atm_depth = sfx.ATM_UNDER_MUSIC.get(_m.get("atm", "low"), 0.08)
        except Exception:
            atm_ranges = None
    audio_path = mix_music(spec, audio_path, job_dir, progress)  # фоновая музыка под озвучку (если включена)
    t_asm = time.time()
    if spec.get("subtitles"):
        raw_mp4 = os.path.join(job_dir, "nosubs.mp4")
        assemble_video(scenes, img_dir, videos, audio_path, job_dir, raw_mp4, progress, motion=motion)
        ensure_full_length(raw_mp4, audio_path, scenes)
        apply_extras(raw_mp4, spec.get("bars"), spec.get("overlays"), progress, spec.get("sounds"), voice_lu, atm_ranges, atm_depth)  # кино-полосы и вставки из пакета — до субтитров, чтобы текст остался поверх
        log(f"время: сборка (клипы, переходы, звук) — {_dur(time.time() - t_asm)}" + (" · кодирование: видеокарта" if (HW_ON and not HW_BAD and hw_encoder()) else " · кодирование: процессор"))
        t_sub = time.time()
        check_cancel()
        progress("subtitles", 0, 1, "накладываю субтитры")
        sub_words = spec.get("sub_words") or []
        srt_path = spec["srt_path"]
        os.makedirs(os.path.dirname(srt_path), exist_ok=True)
        subs.write_srt(sub_words, srt_path)
        style_cfg = spec.get("sub_style")
        if style_cfg:
            subs_style.write_ass(sub_words, os.path.join(job_dir, "subs.ass"), style_cfg, font_dirs())
            fonts_sub = subs_style.prepare_fonts(job_dir, subs_style.normalize(style_cfg)["font"], font_dirs())
            subs_style.burn(ffmpeg_bin(), raw_mp4, "subs.ass", out_mp4 + ".tmp.mp4", job_dir, fonts_sub, NO_WINDOW, crf=crf_final(), venc=venc, on_pct=lambda p: progress("subtitles", p, 100, f"накладываю субтитры: {p}%"))
        else:
            try:
                subs_style.burn_classic(ffmpeg_bin(), raw_mp4, srt_path, out_mp4 + ".tmp.mp4", job_dir, font_dirs(), NO_WINDOW, crf=crf_final(), venc=venc, on_pct=lambda p: progress("subtitles", p, 100, f"накладываю субтитры: {p}%"))
            except Exception as e:  # не вышло — старый способ
                log(f"субтитры «Как было»: {str(e)[:150]} — вжигаю старым способом")
                subs.burn(ffmpeg_bin(), raw_mp4, srt_path, out_mp4 + ".tmp.mp4", NO_WINDOW)
        os.replace(out_mp4 + ".tmp.mp4", out_mp4)
        log(f"время: субтитры — {_dur(time.time() - t_sub)}")
        progress("subtitles", 1, 1, "субтитры наложены, .srt — в «файлах ролика» проекта")
    else:
        assemble_video(scenes, img_dir, videos, audio_path, job_dir, out_mp4, progress, motion=motion)
        ensure_full_length(out_mp4, audio_path, scenes)
        apply_extras(out_mp4, spec.get("bars"), spec.get("overlays"), progress, spec.get("sounds"), voice_lu, atm_ranges, atm_depth)
        log(f"время: сборка (клипы, переходы, звук) — {_dur(time.time() - t_asm)}" + (" · кодирование: видеокарта" if (HW_ON and not HW_BAD and hw_encoder()) else " · кодирование: процессор"))
    try:  # контроль: ролик не должен быть короче озвучки
        got, want = audio_duration(out_mp4), audio_duration(audio_path)
        if want - got > 0.5:
            log(f"ВНИМАНИЕ: ролик {got:.1f} с, озвучка {want:.1f} с — конец озвучки обрезан на {want - got:.1f} с. Пришлите «Отчёт» (кнопка на экране создания)")
        else:
            log(f"проверка длины: ролик {got:.1f} с, озвучка {want:.1f} с — совпадают")
    except Exception:
        pass
    if spec.get("speed_copies"):
        try:
            make_speed_copies(out_mp4, progress)
        except Cancelled:
            raise
        except Exception as e:  # ролик готов, копии — довесок: не роняем результат
            log(f"копии скорости: {e}")
            progress("render", 100, 100, f"копии скорости не сделались: {str(e)[:120]}")
    clear_wait()
    cleanup_job(job_dir)
    return out_mp4


def remix_audio(job_dir, src_mp4, music, sounds, cfg, progress=None):
    """«Пересобрать только звук»: музыка, звуки и фон собираются заново по новым настройкам, готовая картинка не трогается (видео копируется как есть).
    Звук считается теми же функциями, что при сборке: озвучка + музыка → звуки и фон поверх (на чёрной «болванке»), затем эта дорожка ставится под видео из готового ролика.
    → путь к новому файлу «… · звук N.mp4» рядом со старым. Настройки запоминаются за роликом (music.json, sounds.json, assemble.json, job.json)."""
    spec_path = os.path.join(job_dir, ASSEMBLE_SPEC)
    spec = read_json(spec_path)
    if not isinstance(spec, dict) or not spec.get("audio_path"):
        raise RuntimeError("Для этого ролика нет данных о монтаже (он собран старой версией). Пересоберите его целиком кнопкой «Весь ролик заново из готового».")
    if not src_mp4 or not os.path.isfile(src_mp4):
        raise RuntimeError("Готовое видео не найдено: возможно, его переместили или удалили. Пересоберите ролик целиком.")
    audio_path = spec["audio_path"]
    if not os.path.isfile(audio_path):
        raise RuntimeError("Файл озвучки ролика не найден в его папке.")
    tr = read_json(os.path.join(job_dir, "transcript.json")) or {}
    words = tr.get("words") or []
    if not words:
        raise RuntimeError("Нет распознанного текста ролика (transcript.json): пересоберите ролик целиком.")
    say = progress or (lambda *a: None)
    total = audio_duration(audio_path)
    sounds = sounds if isinstance(sounds, dict) else (cfg or {}).get("sounds")
    new_music = music_resolve(cfg, music)
    say("render", 0, 3, "звук: музыка под озвучку")
    new = dict(spec, music=new_music)
    mixed = mix_music(new, audio_path, job_dir, None)
    check_cancel()
    say("render", 1, 3, "звук: звуки и фон")
    snd_spec = sfx_resolve(sounds, cfg, words, total, spec.get("overlays"), spec.get("bars")) if sounds else []
    voice_lu = None
    if snd_spec:
        try:
            voice_lu = _lufs(audio_path, 600)
            if voice_lu <= -69:
                voice_lu = None
        except Exception:
            voice_lu = None
    atm_ranges, atm_depth = None, 1.0
    if new_music and new_music.get("segs") and snd_spec and new_music.get("atm", "low") != "keep":
        atm_ranges = [(float(sg["a"]) * total, float(sg["b"]) * total) for sg in new_music["segs"]]
        atm_depth = sfx.ATM_UNDER_MUSIC.get(new_music.get("atm", "low"), 0.08)
    carrier = os.path.join(job_dir, "_remix_carrier.mp4")
    try:
        run_ffmpeg(["-f", "lavfi", "-i", f"color=c=black:s=160x90:r=5:d={total + 1:.2f}", "-i", mixed, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "45",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest", carrier])
        apply_extras(carrier, None, None, None, snd_spec, voice_lu, atm_ranges, atm_depth)  # звуки и фон — тем же кодом, что при сборке
        check_cancel()
        say("render", 2, 3, "звук: склейка с готовым видео")
        base = os.path.splitext(src_mp4)[0]
        base = re.sub(r" · звук \d+$", "", base)
        n = 2
        while os.path.exists(f"{base} · звук {n}.mp4"):
            n += 1
        out = f"{base} · звук {n}.mp4"
        run_ffmpeg(["-i", src_mp4, "-i", carrier, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy", "-shortest", "-movflags", "+faststart", out + ".tmp.mp4"])
        os.replace(out + ".tmp.mp4", out)
    finally:
        for f in (carrier, ):
            try:
                os.remove(f)
            except OSError:
                pass
    try:  # после проверки настройки становятся «настройками ролика»: полная пересборка и «Новая озвучка» возьмут их
        write_json(os.path.join(job_dir, "music.json"), music if (isinstance(music, dict) and music.get("on")) else {"on": False})
        write_json(os.path.join(job_dir, "sounds.json"), sfx.settings(sounds) if sounds else {})
        spec["music"], spec["sounds"] = new_music, snd_spec
        write_json(spec_path, spec)
        jp = os.path.join(job_dir, "job.json")
        rec = read_json(jp)
        if isinstance(rec, dict):
            if isinstance(rec.get("args"), dict):
                rec["args"]["music"] = music if (isinstance(music, dict) and music.get("on")) else None
            if isinstance(rec.get("cfg"), dict):
                rec["cfg"]["sounds"] = sfx.settings(sounds) if sounds else {}
            write_json(jp, rec)
    except Exception as e:
        log(f"звук: настройки ролика не обновились ({str(e)[:100]})")
    say("render", 3, 3, "звук пересобран")
    return out


def assemble_from_spec(spec_path):
    """Фоновый монтаж в отдельном процессе (KadroGen.exe --assemble <assemble.json>): пишет ход в assemble_status.json
    и итог в job.json — окно может быть уже закрыто, ролик всё равно доделается."""
    spec = read_json(spec_path)
    job_dir = spec["job_dir"]
    st_path = os.path.join(job_dir, ASSEMBLE_STATUS)
    st = {"state": "running", "pid": os.getpid(), "started": time.time(), "stage": "render", "done": 0, "total": 0, "message": "монтаж"}
    last = [0.0]

    def put(force=False):
        st["updated"] = time.time()
        if force or st["updated"] - last[0] > 0.8:
            last[0] = st["updated"]
            write_json(st_path, st)

    def progress(stage, done, total, msg=""):
        st.update({"stage": stage, "done": done, "total": total})
        if msg:
            st["message"] = msg
            log(f"[фоновый монтаж] {msg}")
        put()
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # не засыпать, пока монтируем
    except Exception:
        pass
    put(True)
    try:
        finish_video(spec, progress)
        st.update({"state": "done", "result": spec["out_mp4"], "message": f"готово: {spec['out_mp4']}"})
        status, err = "done", None
    except BaseException as e:
        st.update({"state": "error", "error": f"{type(e).__name__}: {e}"[:600]})
        status, err = "error", st["error"]
        log(f"[фоновый монтаж] ошибка: {st['error']}")
    put(True)
    jp = os.path.join(job_dir, "job.json")
    rec = read_json(jp, {}) or {}
    rec.update({"status": status, "updated": time.time()})
    if status == "done":
        rec["result"] = spec["out_mp4"]
    else:
        rec["error"] = err
    write_json(jp, rec)
    return status == "done"


def safe_title(name, limit=120):
    """Название ролика → имя файла Windows: без \\ / : * ? " < > |, без точки и пробела в конце."""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name or ""))
    s = " ".join(s.split()).strip(" .")
    s = s[:limit].rstrip(" .")
    if s.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}:
        s = "_" + s  # зарезервированные имена Windows
    return s


FILES_DIR = "файлы ролика"   # сценарий и .srt готового ролика — внутри папки проекта
PATH_MAX = 240               # Windows (и VLC, плеер, проводник) не открывают пути длиннее 260; оставляем запас на «(2)», .mp4 и .tmp.mp4


def title_limit(root, subfolder, want=120):
    """Сколько знаков можно оставить в названии, чтобы путь к готовому видео не вышел за предел Windows.
    С подпапкой название встречается в пути дважды (папка и файл)."""
    room = PATH_MAX - len(os.path.abspath(root) if os.name == "nt" else str(root)) - 1 - 4 - 4 - 8 - (1 if subfolder else 0)  # «\», («(2)»), .mp4, .tmp.mp4
    lim = room // 2 if subfolder else room
    return max(20, min(want, lim))


def named_output(out_dir, name, job_dir, limit=120):
    """Имя готового файла по названию ролика. Занято другим роликом — «Название (2)»; этим же (пересборка) — то же имя."""
    base = safe_title(name, limit) or "ролик"
    prev = (read_json(os.path.join(job_dir, "job.json"), {}) or {}).get("result") or ""
    for k in range(1, 100):
        cand = base if k == 1 else f"{base} ({k})"
        p = os.path.join(out_dir, cand + ".mp4")
        if not os.path.exists(p) or os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(prev)):
            return cand
    return f"{base} {int(time.time())}"


def make_video(audio_path=None, progress_cb=None, out_dir=None, provider=None, mode="images", style_key=None, use_refs=False,
               subtitles=False, motion=False, script_text=None, tts_service=None, tts_voice=None, fastgen_quality=None, rewrite=None,
               video_first=0, hd=False, profile=None, voice_file=None, prompts_file=None, remix_from=None, look=None, assembly_hook=None,
               out_name=None, out_sub=None, music=None, overlays=None, sounds=None):
    """remix_from — папка готового ролика: его картинки и клипы под новую озвучку, без генерации;
    look — разовые настройки вида {"transitions": пресет}; profile — имя профиля (None — из настроек, "" — без профиля); voice_file — готовая озвучка к сценарию;
    prompts_file — готовые промпты из .txt (профиль и модель для промптов тогда не нужны)."""
    global FASTGEN_QUALITY, HD_IMAGES, LAST_JOB_DIR, VIDEO_PROMPT, VIDEO_ZOOM, VIDEO_ANCHOR, ASSEMBLY_DEFERRED, VIDEO_QUALITY, FX
    ASSEMBLY_DEFERRED = False
    HD_IMAGES = bool(hd)
    LAST_FAILURES.update({"images": 0, "videos": 0})
    progress = Progress(progress_cb)
    CANCEL.clear()
    clear_wait()
    take_redo()
    cfg = load_config()
    if isinstance(look, dict):  # вид, запомненный за этим роликом (новая озвучка): эффекты и субтитры — его, а не текущие в программе
        for k in ("fx", "sub_style", "sub_source"):
            if k in look:
                cfg = dict(cfg, **{k: look[k]})
    VIDEO_PROMPT = " ".join(str(cfg.get("video_prompt") or "").split())
    global EDGE_CROP
    try:
        EDGE_CROP = max(0.0, min(10.0, float(cfg.get("edge_crop_pct") or 0))) / 100
    except (TypeError, ValueError):
        EDGE_CROP = 0.0
    try:
        VIDEO_ZOOM = max(100.0, min(130.0, float(cfg.get("video_zoom_pct", 104)))) / 100
    except (TypeError, ValueError):
        VIDEO_ZOOM = 1.04
    VIDEO_ANCHOR = cfg.get("video_anchor") if cfg.get("video_anchor") in ("top", "center", "bottom") else "top"
    VIDEO_QUALITY = cfg.get("video_quality") if cfg.get("video_quality") in VIDEO_QUALITIES else "high"
    FX = fx_settings(cfg)
    global HW_ON, HW_BAD, FAST_TRANS
    HW_ON = bool(cfg.get("hw_encode")); HW_BAD = False
    FAST_TRANS = cfg.get("fast_transitions", True) is not False
    fg_img, fg_vid = apply_fg_models(cfg)
    providers = normalize_providers(provider or cfg.get("image_providers") or cfg.get("image_provider"))
    if mode not in MODES:
        raise SystemExit(f"Неизвестный режим: {mode}")
    style_key, style_name, style_hint = resolve_style(style_key or cfg.get("style") or DEFAULT_STYLE, cfg)
    FASTGEN_QUALITY = (fastgen_quality or cfg.get("quality") or cfg.get("fastgen_quality") or "speed")
    if FASTGEN_QUALITY not in IMAGE_CHAINS:
        FASTGEN_QUALITY = "speed"
    if remix_from:
        prompts_file, profile = None, ""
        if not os.path.isdir(remix_from):
            raise SystemExit("Папка исходного ролика не найдена.")
    prof = None if (prompts_file or remix_from) else load_active_profile(cfg, profile)
    look_prof = prof
    if look_prof is None and prompts_file and (profile or cfg.get("profile")):
        try:  # готовые промпты: профиль для текстов не нужен, но вид ролика (переходы, движение, папка) берём из выбранного
            look_prof = load_active_profile(cfg, profile or cfg.get("profile"), need_master=False)
        except SystemExit:
            look_prof = None
    pfx = (look_prof or {}).get("fx")
    if isinstance(pfx, dict) and pfx.get("none"):
        FX = fx_settings({})  # профиль: без эффектов
    elif isinstance(pfx, dict) and fx_on(fx_settings({"fx": pfx})):
        FX = fx_settings({"fx": pfx})  # эффекты ниши из профиля
    if fx_on(FX):
        log("эффекты: " + ", ".join(f"{k} сила {FX[k]['pw']}" + (f" скорость {FX[k]['sp']}" if k in FX_ANIMATED else "") + (f" мерцание {FX[k]['fl']}" if k == "vintage" else "") for k in FX_KINDS if FX[k]["on"]))
    pt = (look or {}).get("transitions") or (look_prof or {}).get("transitions")
    if isinstance(pt, str):
        pt = {"preset": pt}
    if isinstance(pt, dict) and pt.get("preset") in list(TRANS_PRESETS) + ["custom"]:
        cfg = dict(cfg, transitions=pt)
        motion = pt.get("preset") != "none"
        log(f"переходы: {pt.get('preset')}" + (f" (профиль «{look_prof['name']}»)" if look_prof and not (look or {}).get("transitions") else ""))
    motion = apply_trans(cfg, motion)
    if motion or KB_MODE != "classic":
        log(f"переходы: {'вперемешку' if TRANS_ORDER == 'random' else 'по кругу'} из {len(TRANSITIONS)} по {TRANSITION} с, движение картинок: {KB_MODE}"
            if motion else f"переходы выключены, движение картинок: {KB_MODE}")
    if prompts_file and not os.path.isfile(prompts_file):
        raise SystemExit(f"Файл готовых промптов не найден: {prompts_file}")
    profiles.BOARD.reset(profiles.READY_NAME if prompts_file else (prof["name"] if prof else None))  # панель частей в окне
    if prof or prompts_file:
        use_refs = False  # героев с портретами нет: всё описано в самих промптах
    audio_path, job_dir, base = resolve_source(cfg, audio_path, script_text, tts_service, tts_voice, progress, rewrite, voice_file)
    if remix_from:
        job_dir = remix_job_dir(job_dir, remix_from)
        LAST_JOB_DIR = job_dir
        n = remix_prepare(remix_from, job_dir)
        log(f"новая озвучка для готового ролика: взято {n} картинок и клипов из «{os.path.basename(remix_from)}»")
    elif prompts_file:
        job_dir = profile_job_dir(job_dir, {"name": READY_DIR})
        LAST_JOB_DIR = job_dir
    elif prof:
        job_dir = profile_job_dir(job_dir, prof)
        LAST_JOB_DIR = job_dir
    custom_out = str((look_prof or {}).get("output_dir") or cfg.get("output_dir") or "").strip()  # папка профиля → общая → output
    if not out_dir and custom_out:
        try:
            os.makedirs(custom_out, exist_ok=True)  # своя папка для готовых видео (флешка отключена — вернёмся в output)
            out_dir = custom_out
        except OSError as e:
            log(f"папка для готовых видео «{custom_out}» недоступна ({e}) — сохраняю в output")
    out_dir = out_dir or os.path.join(data_dir(), "output")
    if out_sub is None:
        out_sub = bool((look_prof or {}).get("subfolder"))
    tlim = title_limit(out_dir, bool(out_sub))
    if out_name and len(safe_title(out_name, 400)) > tlim:
        log(f"название ролика длиннее, чем позволяет Windows для такого пути ({len(out_dir)} знаков до него) — укорочено до {tlim} знаков, иначе видео не открывалось бы в плеере")
    if out_sub:  # «Ниша\Название ролика\Название ролика.mp4» — рядом с превью, если папка уже есть
        folder = safe_title(out_name, tlim) or base
        out_dir = os.path.join(out_dir, folder)
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as e:
            log(f"подпапка «{folder}» не создалась ({e}) — кладу в общую папку")
            out_dir = os.path.dirname(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    if out_name:
        base = named_output(out_dir, out_name, job_dir, tlim)
    elif "~" in base:  # вторая озвучка с тем же именем — файл «имя (2)», а не «имя~2» и не поверх первого
        base = named_output(out_dir, plain_base(base), job_dir, tlim)
    out_mp4 = os.path.join(out_dir, base + ".mp4")
    # в папку сохранения — только готовое видео; сценарий и .srt под тем же названием — в папку проекта (jobs\…\файлы ролика)
    files_dir = os.path.join(job_dir, FILES_DIR)
    os.makedirs(files_dir, exist_ok=True)
    if os.path.exists(os.path.join(job_dir, "script.txt")):
        shutil.copy(os.path.join(job_dir, "script.txt"), os.path.join(files_dir, base + ".txt"))

    duration = audio_duration(audio_path)
    progress("start", 0, 0, f"аудио {duration:.0f} с · картинки: {' + '.join(PROVIDER_NAMES[p] for p in providers)} · режим: {mode} · "
                            + (f"готовые промпты: {os.path.basename(prompts_file)}" if prompts_file
                               else (f"профиль: {prof['name']}" if prof else f"стиль: {style_name}")))
    ctx = make_context(cfg, providers)
    ctx["qa"] = make_qa_client(cfg)
    for k in QA_STATS:
        QA_STATS[k] = 0
    if ctx["qa"]:
        progress("start", 0, 0, f"автоотбор картинок: {ctx['qa'].model}")
    engine, text_api, llm_name, llm_api = make_text_engine(cfg)
    llm = LLM(llm_name, llm_api, cfg.get("openai_model") if llm_name == "openai" else cfg.get("llm_model"))
    if llm_name == "fastgen":
        # запасной движок на случай часового лимита fast-gen: свой ключ Claude, иначе OpenAI
        if cfg.get("anthropic_api_key"):
            llm.fallback = LLM("anthropic", AnthropicClient(cfg["anthropic_api_key"], cfg.get("anthropic_model")))
        elif cfg.get("openai_api_key"):
            llm.fallback = LLM("openai", OpenAIClient(cfg["openai_api_key"]), cfg.get("openai_model"))
    llm.progress = progress
    progress("start", 0, 0, f"речь: {engine} · тексты: {llm_name} ({llm.model}) · fast-gen: {FASTGEN_QUALITY}"
                            + (f" · модель картинок: {fg_img}" if fg_img else "") + (f" · модель видео: {fg_vid}" if fg_vid else ""))

    tr = transcribe(engine, text_api, audio_path, job_dir, progress, duration)
    try:  # озвучка идёт минимум до конца последнего распознанного слова: страховка от заниженной длины файла
        last_word = float((tr.get("words") or [{}])[-1].get("end") or 0)
        if last_word > duration + 0.2:
            log(f"длина озвучки по файлу {duration:.1f} с, а последнее слово кончается на {last_word:.1f} с — беру {last_word:.1f} с")
            duration = last_word
    except (TypeError, ValueError, IndexError, AttributeError):
        pass
    refs, ref_pool = {}, None
    if remix_from:
        scenes = remix_scenes(remix_from, tr, duration, job_dir, progress)
        style = {"style_key": "remix", "style": "", "characters": [], "props": [], "locations": []}
        use_refs = False
    elif prompts_file:
        scenes = ready_scenes(prompts_file, tr, duration, job_dir, progress)
        style = {"style_key": "ready", "style": "", "characters": [], "props": [], "locations": []}
    elif prof:
        scenes = profile_scenes(prof, cfg, tr, duration, job_dir, progress)
        style = {"style_key": "profile:" + prof["key"], "style": "", "characters": [], "props": [], "locations": []}
    else:
        scenes_path = os.path.join(job_dir, "scenes.json")
        scenes = read_json(scenes_path)
        if scenes and not scenes_ok(scenes):
            log("сцены из старой версии с битыми таймкодами — режу заново")
            scenes = None
        if not scenes:
            scenes = split_scenes(tr["words"], duration)
            write_json(scenes_path, scenes)
        progress("scenes", len(scenes), len(scenes), f"сцен: {len(scenes)}")
        style = build_style(llm, tr["text"], job_dir, progress, style_key, style_hint)
    scenes = fit_scenes_to_audio(scenes, duration, job_dir)  # сцены, сделанные по неточной длине озвучки, дотягиваем до её конца
    if remix_from:  # всё нарисовано и оживлено — только сборка
        img_dir = os.path.join(job_dir, "images")
        missing = [s["index"] + 1 for s in scenes if not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png"))]
        if missing:
            raise SystemExit(f"В исходном ролике нет {len(missing)} картинок (кадры {', '.join(map(str, missing[:8]))}"
                             f"{'…' if len(missing) > 8 else ''}) — сначала доделайте его кнопкой «Продолжить».")
        vid_dir = os.path.join(job_dir, "videos")
        videos = {s["index"]: os.path.join(vid_dir, f"{s['index']:04d}.mp4") for s in scenes
                  if os.path.exists(os.path.join(vid_dir, f"{s['index']:04d}.mp4"))}
        progress("images", len(scenes), len(scenes), f"картинки готовые: {len(scenes)}" + (f", клипов: {len(videos)}" if videos else ""))
    else:
        if use_refs:
            # портреты героев зависят только от библии — рисуем их, пока пишутся промпты сцен (сообщения пока в журнал)
            ref_quiet = threading.Event()
            ref_quiet.set()

            def ref_progress(*a):
                if ref_quiet.is_set():
                    if len(a) > 3 and a[3]:
                        log(a[3])
                    return
                return progress(*a)
            ref_pool = cf.ThreadPoolExecutor(max_workers=1)
            ref_fut = ref_pool.submit(make_references, ctx, style, job_dir, ref_progress)
        if not prof and not prompts_file:
            scenes = build_prompts(llm, style, scenes, job_dir, progress, use_refs)
        if ref_pool:
            ref_quiet.clear()
            if not ref_fut.done():
                progress("refs", 0, 0, "дорисовываю портреты героев")
            refs = ref_fut.result()
            ref_pool.shutdown(wait=True)
        apply_edits(scenes, job_dir)
        if (prof or prompts_file) and cfg.get("heroes"):  # карточки героев: портрет прикладывается к кадрам с именем героя
            try:
                refs = hero_apply(scenes, cfg.get("heroes")) or refs
            except Exception as e:
                log(f"герои: не вышло ({str(e)[:160]})")
        stock_vids = {}
        if stock.settings(cfg)["active"]:  # часть сцен (или все) — со стоков: живое видео / фото / архив вместо генерации
            try:
                stock_vids = stock.fill(cfg, scenes, job_dir, data_dir(), llm=llm, progress=progress, log=log, ffmpeg=ffmpeg_bin(),
                                        creationflags=NO_WINDOW, check_cancel=check_cancel, verify=stock_verify(cfg, log),
                                        topic=" ".join(str(tr.get("text") or "").split())[:400])
            except (Cancelled, SystemExit):
                raise
            except Exception as e:
                log(f"стоки: не получилось ({str(e)[:160]}) — все сцены будут сгенерированы")
        if stock.settings(cfg)["active"] and stock.settings(cfg).get("check"):  # проверка стоков зрителем до генерации картинок: плохие заменяются или уходят в генерацию
            try:
                qa = make_qa_client(cfg, force=True)
                if qa is None:
                    log("стоки: проверка при создании пропущена — нет ключа нейросети-зрителя (Gemini / Claude / OpenAI в «Автоотборе»)")
                else:
                    def _stk_clear(i):
                        for rel in (f"images/{i:04d}.png", f"videos/{i:04d}.mp4"):
                            try:
                                os.remove(os.path.join(job_dir, rel))
                            except OSError:
                                pass
                        remove_scene_clips(job_dir, i)
                    stock.auto_check(cfg, scenes, job_dir, data_dir(), qa, llm, topic=" ".join(str(tr.get("text") or "").split())[:400], clear=_stk_clear,
                                     verify=stock_verify(cfg, log), ffmpeg=ffmpeg_bin(), creationflags=NO_WINDOW, log=log,
                                     say=(lambda d, n, m: progress("images", d, n, m)), check_cancel=check_cancel)
                    stock_vids = stock.video_map(job_dir)
            except (Cancelled, SystemExit):
                raise
            except Exception as e:
                log(f"стоки: проверка при создании не вышла ({str(e)[:160]}) — оставляю как подобрано")
        anim_now = animated_scenes(scenes, mode, video_first) if (mode in ("video", "mixed") or video_first) else []
        anim_now = [sc for sc in anim_now if not os.path.exists(os.path.join(job_dir, "videos", f"{sc['index']:04d}.mp4"))]
        motion_prof = prof or look_prof
        if anim_now and not VIDEO_PROMPT and (prof or prompts_file) and (motion_prof or {}).get("auto_motion", True):
            guide = (motion_prof or {}).get("motion") if motion_prof else ""
            if guide == profiles.DEFAULTS.get("motion"):
                guide = ""
            write_motions(llm, anim_now, job_dir, progress, guide)
        drop_failed_images(scenes, job_dir)
        pre = Prerender(scenes, os.path.join(job_dir, "images"), job_dir, mode, motion, video_first)
        pre.skip |= set(stock_vids)  # у сцен с видео со стока клип делается из самого видео
        overlap = VideoOverlap(ctx, scenes, job_dir, progress, mode, video_first) if (mode in ("video", "mixed") or video_first) else None
        try:
            img_dir = generate_all_images(ctx, scenes, style, job_dir, progress, refs, on_image=pre.submit)
        except BaseException:
            if overlap:
                overlap.abort()
            raise
        videos = overlap.result() if overlap else {}
        videos.update({i: p for i, p in stock_vids.items() if os.path.exists(p)})  # видео со стоков — как оживлённые клипы
        pre.wait(progress)
        videos = redo_pass(ctx, scenes, style, job_dir, progress, refs, mode, motion, video_first, videos)
    # что не получилось, известно до монтажа: картинки-копии соседних кадров и неоживлённые сцены
    img_state = read_json(os.path.join(job_dir, "images.json"), {}) or {}
    bad_img = sum(1 for v in img_state.values() if isinstance(v, dict) and not v.get("ok"))
    anim = animated_scenes(scenes, mode, video_first) if (mode in ("video", "mixed") or video_first) else []
    have_vid = [s for s in anim if os.path.exists(os.path.join(job_dir, "videos", f"{s['index']:04d}.mp4"))]
    bad_vid = len(anim) - len(have_vid) if have_vid else 0  # ни одного клипа — оживление недоступно, повторять бессмысленно
    srt_path = None
    sub_words = None
    if subtitles:
        # .srt — в папку проекта, не рядом с mp4: файл с тем же именем рядом с видео плееры подхватывают сами
        # и рисуют свои субтитры поверх уже вшитых — у тестера текст «двоился»
        srt_path = os.path.join(files_dir, base + ".srt")
        sub_words = subtitle_words(cfg, job_dir, tr, bool((script_text and script_text.strip()) or (rewrite and rewrite.get("on"))))
    bars_spec = None
    try:  # кино-полосы: фразы → секунды по распознанным словам (нет списка — места ищет нейросеть)
        bars_spec = bars_resolve(FX.get("bars"), tr["words"], duration, llm, script_text or tr.get("text"))
    except (Cancelled, SystemExit):
        raise
    except Exception as e:
        log(f"кино-полосы: {str(e)[:160]}")
    ov_spec = None
    try:  # вставки из пакета: фразы → секунды по распознанным словам
        ov_spec = overlays_resolve(overlays if isinstance(overlays, dict) else cfg.get("overlays"), tr["words"], duration)
    except (Cancelled, SystemExit):
        raise
    except Exception as e:
        log(f"вставки из пакета: {str(e)[:160]}")
    snd_spec = []
    try:  # звуки по сюжету и звуки графики: фразы → секунды, куски обрезаются и выравниваются по громкости
        snd_spec = sfx_resolve(sounds if isinstance(sounds, dict) else cfg.get("sounds"), cfg, tr["words"], duration, ov_spec, bars_spec)
    except (Cancelled, SystemExit):
        raise
    except Exception as e:
        log(f"звуки: {str(e)[:160]}")
    spec = {"version": 1, "bars": bars_spec, "overlays": ov_spec, "sounds": snd_spec, "scenes": scenes, "img_dir": img_dir, "videos": {str(k): v for k, v in videos.items()}, "audio_path": audio_path,
            "job_dir": job_dir, "out_mp4": out_mp4, "motion": bool(motion), "subtitles": bool(subtitles), "srt_path": srt_path,
            "sub_words": sub_words, "sub_style": sub_style_of(cfg), "speed_copies": bool(cfg.get("speed_copies")), "look": look_snapshot(),
            "music": music_resolve(cfg, music)}
    try:  # настройка музыки запоминается за роликом: «Новая озвучка» по умолчанию берёт её же
        write_json(os.path.join(job_dir, "music.json"), music if (isinstance(music, dict) and music.get("on")) else {"on": False})
    except Exception:
        pass
    try:  # звуки и фон тоже запоминаются за роликом: «Новая озвучка» ищет те же места по фразам в новой озвучке
        write_json(os.path.join(job_dir, "sounds.json"), sfx.settings(sounds if isinstance(sounds, dict) else cfg.get("sounds")))
    except Exception:
        pass
    spec_path = os.path.join(job_dir, ASSEMBLE_SPEC)
    write_json(spec_path, spec)
    if assembly_hook and assembly_hook(spec_path, out_mp4, not (bad_img or bad_vid)):
        ASSEMBLY_DEFERRED = True
        LAST_FAILURES.update({"images": 0, "videos": 0})
        progress("render", 0, 0, "картинки и видео готовы — монтаж идёт в фоне, берусь за следующий ролик")
        return out_mp4
    finish_video(spec, progress)
    LAST_FAILURES.update({"images": bad_img, "videos": bad_vid})
    progress("done", 1, 1, f"готово: {out_mp4}")
    return out_mp4


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    def arg(name, default=None):
        return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default

    def _read_script(path):
        if not path:
            return None
        with open(path, encoding="utf-8-sig") as f:
            return f.read()

    make_video(sys.argv[1], provider=arg("--provider"), mode=arg("--mode", "images"), style_key=arg("--style"),
               use_refs="--refs" in sys.argv, subtitles="--subs" in sys.argv, motion="--motion" in sys.argv,
               fastgen_quality=arg("--quality"), profile=arg("--profile"), script_text=_read_script(arg("--script")), prompts_file=arg("--prompts"),
               voice_file=sys.argv[1] if arg("--script") else None)
