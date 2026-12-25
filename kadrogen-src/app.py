import hashlib
"""VideoGen: обычное окно Windows (pywebview).
Экраны: 1) чем делать картинки, 2) режим и стиль, 3) ключи + озвучка, 4) расчёт и подтверждение, 5) прогресс.

Запуск: python app.py   (после сборки — VideoGen.exe)
Скрытый режим без окна: VideoGen.exe --run файл.mp3 [--provider ...] [--mode images|video] [--style ...] [--refs]
"""
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zipfile

import requests



try:
    import webview
except Exception as _e:  # pythonnet / .NET не загрузился — объясняем по-человечески
    import ctypes
    if "--run" in sys.argv or "--assemble" in sys.argv:
        raise
    ctypes.windll.user32.MessageBoxW(
        0,
        "Не удалось загрузить компоненты окна (.NET / pythonnet).\n\n"
        "Что попробовать:\n"
        "1. Правой кнопкой по скачанному архиву → Свойства → галочка «Разблокировать» → OK, распаковать заново.\n"
        "2. Установить .NET Framework 4.8 (входит в Windows 10/11, но может быть отключён).\n"
        "3. Распаковать программу в папку без русских букв и пробелов, например C:\\KadroGen.\n\n"
        f"Техническая причина: {str(_e)[:300]}",
        "Kadro.Gen", 0x10)
    raise

from fastgen_api import FastGen, app_dir, data_dir
import endpoints
import pipeline

VERSION = "1.7.1-p241"
# Публичная папка Google Диска с архивами VideoGen-x.y.z.zip. Программа при запуске смотрит список файлов
# и предлагает скачать самую свежую версию. Пусто — проверка выключена.
UPDATE_FOLDER_ID = ""  # своя сборка с профилями: автообновление от автора выключено, иначе оно затрёт правки

CONFIG_PATH = os.path.join(data_dir(), "config.json")
RES_DIR = getattr(sys, "_MEIPASS", app_dir())
HTML_PATH = os.path.join(RES_DIR, "ui.html")

STAGE_NAMES = {
    "start": "Подготовка", "transcribe": "Распознавание речи", "scenes": "Разбиение на сцены",
    "style": "Стиль ролика", "prompts": "Описания сцен", "refs": "Референсы героев", "images": "Картинки",
    "videos": "Оживление картинок", "render": "Сборка видео", "subtitles": "Субтитры", "prepare": "Расчёт", "done": "Готово",
    "rewrite": "Рерайт сценария", "tts": "Озвучка",
    "tts": "Озвучка",
}

STATE = {"running": False, "preparing": False, "stage": "", "done": 0, "total": 0, "message": "", "log": [],
         "result": None, "error": None, "started_at": None, "estimate": None, "cancelled": False, "job_dir": None,
         "scenes": 0, "script": None, "update": None, "queue": None, "queue_active": False}
QUEUE = []          # задания на ночь: [{id, title, source, script, audio, rewrite, voice, status, result, error}]
QUEUE_STOP = False  # «Стоп» во время очереди: текущее задание прерывается, следующие не стартуют


def queue_path():
    return os.path.join(data_dir(), "queue.json")


def queue_load():
    global QUEUE
    try:
        with open(queue_path(), encoding="utf-8") as f:
            QUEUE = [x for x in json.load(f) if isinstance(x, dict) and x.get("id")]
    except Exception:
        QUEUE = []
    for x in QUEUE:
        if x.get("status") == "running" or (x.get("status") == "queued" and (x.get("args") or {}).get("remix_from")):
            # программу закрыли посреди задания. Монтаж мог дойти до конца в фоне — смотрим в папку задания, а не просто возвращаем в «ждёт»
            jd = x.get("job_dir") or ""
            if not jd and (x.get("args") or {}).get("remix_from"):  # новая озвучка: папка считается по файлу озвучки
                try:
                    a = x["args"]
                    jd = pipeline.run_job_dir(load_cfg(), a.get("audio"), a.get("script"), a.get("voice_file"), None, "", None, a.get("remix_from")) or ""
                except Exception:
                    jd = ""
            rec0 = pipeline.read_json(os.path.join(jd, "job.json"), {}) if jd else {}
            if rec0 and rec0.get("status") == "done" and rec0.get("result"):
                x["status"], x["result"], x["job_dir"] = "done", rec0["result"], jd
            elif rec0 and rec0.get("status") == "assembling":
                x["status"], x["job_dir"] = "assembling", jd
            else:  # доделаем при следующем запуске очереди
                x["status"] = "queued"
        if x.get("status") == "assembling":  # монтаж шёл в фоне, когда программу закрыли — смотрим, чем кончился
            rec = pipeline.read_json(os.path.join(x.get("job_dir") or "", "job.json"), {}) or {}
            if rec.get("status") == "done" and rec.get("result"):
                x["status"], x["result"] = "done", rec["result"]
            elif rec.get("status") != "assembling":
                x["status"], x["error"] = "error", rec.get("error") or "монтаж прервался — доделайте ролик кнопкой «Продолжить»"


def queue_save():
    try:
        with open(queue_path() + ".tmp", "w", encoding="utf-8") as f:
            json.dump(QUEUE, f, ensure_ascii=False, indent=1)
        os.replace(queue_path() + ".tmp", queue_path())
    except Exception:
        traceback.print_exc()


def queue_public():
    out = []
    for x in QUEUE:
        d = {k: x.get(k) for k in ("id", "title", "name", "source", "voice", "style", "status", "result", "error", "profile", "out_dir", "prompts_file", "out_sub", "audio", "origin_title")}
        d["words"] = len(str(x.get("script") or "").split())
        d["job"] = os.path.basename(x["job_dir"]) if x.get("job_dir") else ""
        out.append(d)
    return out


def style_key(v, default=None):
    """Ключ стиля из интерфейса: один из STYLES или «свой»; иначе default."""
    return v if v in pipeline.STYLES or v == pipeline.CUSTOM_STYLE else default


def _video_fit(cfg, data):
    """Увеличение и прижим оживлённых клипов (убрать водяной знак Veo) — из окна в настройки."""
    if "video_zoom_pct" in data:
        try:
            cfg["video_zoom_pct"] = max(100, min(130, int(data.get("video_zoom_pct"))))
        except (TypeError, ValueError):
            pass
    if data.get("video_anchor") in ("top", "center", "bottom"):
        cfg["video_anchor"] = data["video_anchor"]


def job_title(opts):
    if pipeline.safe_title(opts.get("name")):
        return pipeline.safe_title(opts.get("name"))[:80]
    rw = opts.get("rewrite") or {}
    if rw.get("on"):
        return (rw.get("url") or " ".join((rw.get("text") or "").split()[:7]) or "рерайт")[:80]
    if opts.get("source") == "script":
        return " ".join((opts.get("script") or "").split()[:7]).lstrip("—–-:;,. ")[:80] or "сценарий"
    return os.path.basename((opts.get("audio") or "").strip().strip('"')) or "озвучка"


def run_queue(common):
    """Задания по очереди, одно за другим. Общие настройки у всех одни, у каждого задания свои текст/файл и голос."""
    global QUEUE_STOP, QRUN_ALL
    QRUN_ALL = True
    try:
        while not QUEUE_STOP:
            with LOCK:
                item = next((x for x in QUEUE if x.get("status") == "queued"), None)
                if item is None:
                    break
                item["status"] = "running"
                pos = QUEUE.index(item) + 1
                STATE.update({"running": True, "stage": "start", "done": 0, "total": 0, "message": "запуск", "log": [],
                              "result": None, "error": None, "cancelled": False, "started_at": time.time(), "scenes": 0,
                              "queue": {"id": item["id"], "pos": pos, "total": len(QUEUE), "title": item.get("title", "")}})
            queue_save()
            if item.get("args"):  # «Новая озвучка» из очереди — аргументы уже готовы
                with LOCK:
                    STATE["title"] = item.get("title") or "ролик"
                run_job(**item["args"])
                if item_after_run(item):
                    break
                continue
            if item.get("opts"):  # поставлено во время работы — со своими настройками
                err, args, _ = Api()._job(item["opts"])
                if err:
                    with LOCK:
                        item["status"], item["error"] = "error", err
                    queue_save()
                    continue
                run_job(**args)
                if item_after_run(item):
                    break
                continue
            rw = item.get("rewrite") if item.get("source") == "rewrite" else None
            script = item.get("script") if item.get("source") == "script" else None
            audio = item.get("audio") if item.get("source") == "mp3" else None
            # стиль у задания свой, если включён «Разный стиль» и выбран; иначе общий
            run_job(audio, common["provider"], common["mode"], style_key(item.get("style"), common["style"]), common["use_refs"], common["subtitles"], common["motion"],
                    script, rw, common["tts"], (item.get("voice") or "").strip(), common["video_first"], common["hd"],
                    voice_file=(item.get("voice_file") or None) if script else None, out_name=item.get("name") or None,
                    profile=item.get("profile") if "profile" in item else None,
                    prompts_file=item.get("prompts_file") or None, out_dir=item.get("out_dir") or None,
                    out_sub=item.get("out_sub") if "out_sub" in item else None, music=item.get("music"),
                    overlays=item.get("overlays") if isinstance(item.get("overlays"), dict) else None,
                    sounds=item.get("sounds") if isinstance(item.get("sounds"), dict) else None)
            if item_after_run(item):
                break
    finally:
        QRUN_ALL = False
        with LOCK:
            STATE["queue_active"] = False
            STATE["running"] = False
        pipeline.log("очередь: " + ", ".join(f"{x.get('title','')[:30]}: {x.get('status')}" for x in QUEUE))
_FG_LIMITS = {}  # ключ fast-gen -> (время, лимит кредитов в час, потоков)


def _vf(v):
    """«Оживить первые N сцен»: целое 0..150."""
    try:
        return max(0, min(150, int(v or 0)))
    except (TypeError, ValueError):
        return 0


def fg_limits(key):
    """Лимиты тарифа fast-gen для прогноза времени; кэш 10 минут, чтобы не дёргать сервер на каждый клик."""
    hit = _FG_LIMITS.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1], hit[2], hit[3]
    try:
        u = FastGen(key).usage()
        lim = u.get("account_limits", {})
        vid_on = (u.get("capabilities") or {}).get("video.generate", True)
        out = (int(lim.get("img_gen_per_hour_limit") or 0), int(lim.get("img_generation_threads_allowed") or 1),
               int(lim.get("video_gen_per_hour_limit") or 0) if vid_on else 0)
    except Exception:
        out = (0, 0, 0)
    _FG_LIMITS[key] = (time.time(), *out)
    return out


_FG_USAGE = {"at": 0.0, "key": None, "data": None, "logged": False}
_LIMIT_KINDS = (("ultra", None), ("img", "картинки"), ("image", "картинки"), ("video", "видео"), ("prompt", "тексты"), ("text", "тексты"), ("token", "тексты"),
                ("aistudio", "озвучка"),
                ("llm", "тексты"), ("chat", "тексты"), ("tts", "озвучка"), ("voice", "озвучка"), ("speech", "озвучка"), ("audio", "озвучка"))


def _limit_kind(name):
    n = name.lower()
    return next((label for k, label in _LIMIT_KINDS if k in n), None)


def _days_left(obj):
    """Сколько дней до конца тарифа, если сервер это сообщает (поле с expire/until/ends в названии)."""
    import datetime
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                kl = k.lower()
                if isinstance(v, (dict, list)):
                    stack.append(v)
                elif any(w in kl for w in ("expir", "until", "ends", "end_at", "valid_to")) and v:
                    try:
                        if isinstance(v, (int, float)):
                            t = datetime.datetime.fromtimestamp(v / (1000 if v > 1e11 else 1), datetime.timezone.utc)
                        else:
                            t = datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                            if t.tzinfo is None:
                                t = t.replace(tzinfo=datetime.timezone.utc)
                        return max(0, (t - datetime.datetime.now(datetime.timezone.utc)).days)
                    except (ValueError, OSError, OverflowError):
                        pass
                elif "days" in kl and isinstance(v, (int, float)):
                    return int(v)
        elif isinstance(o, list):
            stack.extend(o)
    return None


def fg_usage_summary(u):
    """Лимиты fast-gen на час и сколько осталось — для строки лимитов в окне."""
    lim = u.get("account_limits") or {}
    hourly = (u.get("current_usage") or {}).get("hourly_usage") or {}
    used_by = {}
    for hk, hv in hourly.items():
        kind = _limit_kind(hk)
        if isinstance(hv, dict):  # {"current_usage": N, "window_start": …}
            hv = hv.get("current_usage")
        if hv is None and kind:
            hv = 0  # в этом часе ещё не тратили
        if kind and isinstance(hv, (int, float)) and kind not in used_by:
            used_by[kind] = hv
    items, seen = [], set()
    for k, v in lim.items():
        kind = _limit_kind(k)
        if not kind or kind in seen or not isinstance(v, (int, float)) or "thread" in k.lower() or not v:
            continue
        seen.add(kind)
        used = used_by.get(kind)
        items.append({"label": kind, "limit": int(v), "used": None if used is None else int(used),
                      "left": None if used is None else max(0, int(v - used))})
    return {"items": items, "days": _days_left(u)}


def estimate_plan(opts):
    """Прогноз до запуска: сколько сцен, кредитов и времени, с учётом часового лимита fast-gen.
    Сцены считаются по длительности (в среднем 5,7 с на сцену по реальным роликам), точное число даст распознавание."""
    cfg = load_cfg()
    providers = pipeline.normalize_providers(opts.get("providers"))
    mode = opts.get("mode", "images")
    quality = ("quality" if opts.get("use_refs") else "speed") if "use_refs" in opts else cfg.get("quality", "speed")
    duration, words = None, 0
    audio = (opts.get("audio") or "").strip().strip('"')
    if audio and os.path.exists(audio):  # есть файл озвучки (свой или уже сделанный программой) — длина по нему, точно
        try:
            duration = pipeline.audio_duration(audio)
        except Exception:
            duration = None
    if not duration and opts.get("source") == "script":
        words = len((opts.get("script") or "").split())
        duration = words / pipeline.speech_rate(opts.get("script")) if words else None  # по языку и по вашим прошлым озвучкам
    if not duration:
        return {"ok": False}
    scenes = max(1, round(duration / 5.7))
    pf = str(opts.get("prompts_file") or "").strip().strip('"')
    if pf and os.path.isfile(pf):  # готовые промпты: кадров ровно столько, сколько промптов
        try:
            scenes = sum(len(b["prompts"]) for b in pipeline.read_prompts_file(pf)) or scenes
        except Exception:
            pass
    fg = "fastgen" in providers
    fgm = str(opts.get("fg_image_model", cfg.get("fg_image_model")) or "").strip() if fg else ""
    limit, threads, vlimit = fg_limits(cfg.get("fastgen_api_key", "")) if fg and cfg.get("fastgen_api_key") else (0, 0, 0)
    vf = _vf(opts.get("video_first", cfg.get("video_first", 0)))
    clips = scenes if mode == "video" else len({i for i in range(scenes) if i < vf or (mode == "mixed" and i % 2 == 0)})
    per_min = {"images": 0.15, "mixed": 0.7, "video": 1.2}.get(mode, 0.15)
    if mode == "images" and vf:
        per_min = 0.15 + 1.05 * min(1.0, vf / max(1, scenes))  # оживлённые сцены ≈ как в режиме видео
    # оживление через fast-gen: свой часовой лимит (Video Lite — 15 клипов в час), а на ключе без видео его нет вовсе
    video_off = bool(fg and clips and len(providers) == 1 and vlimit == 0)
    vwait = max(0, int(math.ceil(clips / len(providers) / vlimit)) - 1) if fg and clips and vlimit and clips / len(providers) > vlimit else 0

    hd = bool(opts.get("hd", cfg.get("hd_images", False)))

    def plan(q):
        per_scene = (8 if hd else 1) if q == "quality" else 1
        if fgm:  # выбрана своя модель: рисует она, цена её
            price = next((int(m.get("credits") or 0) for m in pipeline.fastgen_models().get("image", []) if m.get("op") == fgm), 0) or pipeline.IMAGE_CREDITS.get(fgm, 4)
            per_scene = price * 2 if hd and fgm in pipeline.HD_OPS else price
        credits = (int(math.ceil(scenes / len(providers))) * per_scene + (8 if q == "quality" and not pf else 0)) if fg else 0
        wait_h = max(0, int(math.ceil(credits / limit)) - 1) if limit and credits > limit else 0
        work = scenes * per_min
        minutes = int(round(1 + max(work, wait_h * 60 + work * 0.35) + vwait * 60))  # пока ждём лимит картинок, клипы из готовых уже собираются: час ожидания не прибавляется целиком
        return {"credits": credits, "wait_hours": wait_h + vwait, "minutes": minutes}

    cur, alt = plan(quality), plan("speed" if quality == "quality" else "quality")
    return {"ok": True, "duration": int(round(duration)), "scenes": scenes, "words": words, "quality": quality, "fastgen": fg,
            "limit": limit, "threads": threads, "clips": clips, "vlimit": vlimit, "video_off": video_off, "video_wait_hours": vwait, "ready": bool(pf and os.path.isfile(pf)),
            **cur, "alt_minutes": alt["minutes"], "alt_wait_hours": alt["wait_hours"], "own_model": bool(fgm)}


def key_error(e):
    """Текст для строки «Проверить»: обрыв связи и отказ по ключу — разные вещи."""
    s = str(e)
    low = s.lower()
    if isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)) or "connection aborted" in low \
            or "10054" in low or "getaddrinfo" in low or "timed out" in low or "max retries" in low:
        return "Ошибка: нет связи с сервисом — проверьте интернет, VPN или антивирус и нажмите «Проверить» ещё раз"
    return f"Ошибка: ключ не принят ({s[:80]})"


def set_clipboard(text):
    """Текст в буфер обмена Windows (юникод), без сторонних библиотек."""
    import ctypes
    from ctypes import wintypes
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(0x0002, len(data))
        p = k32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        k32.GlobalUnlock(h)
        return bool(u32.SetClipboardData(13, h))
    finally:
        u32.CloseClipboard()


def build_report():
    """Отчёт для поддержки: версия, настройки без ключей, последняя ошибка и хвост журнала. Сохраняется в report.txt."""
    cfg = load_cfg()
    keys = ", ".join(k.replace("_api_key", "") for k in cfg if k.endswith("_api_key") and cfg.get(k)) or "нет"
    with LOCK:
        st = dict(STATE)
    lines = [f"Kadro.Gen {VERSION} · Windows {platform.version()} · папка данных: {'рядом с программой' if data_dir() == app_dir() else data_dir()}",
             f"сервисы: {', '.join(cfg.get('image_providers') or []) or '—'} · режим: {cfg.get('mode')} · {cfg.get('quality')} · моушн: {cfg.get('motion')} · HD: {cfg.get('hd_images')} · субтитры: {cfg.get('subtitles')}",
             f"речь: {cfg.get('stt_engine')} · тексты: {cfg.get('llm_engine')} ({cfg.get('llm_model')}) · источник: {cfg.get('source')} · озвучка: {cfg.get('tts_service')}",
             f"ключи введены: {keys}"]
    if st.get("error"):
        lines += ["", "ОШИБКА: " + str(st["error"])]
    tb = [l for l in (st.get("log") or []) if "Traceback" in l]
    if tb:
        lines += ["", tb[-1]]
    lines += ["", "--- журнал, последние 150 строк ---"]
    try:
        with open(pipeline.LOG_PATH, encoding="utf-8", errors="replace") as f:
            lines += [l.rstrip() for l in f.readlines()[-150:]]
    except OSError:
        lines.append("(журнал не найден)")
    text = "\n".join(lines)
    path = os.path.join(data_dir(), "report.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        path = ""
    return text, path


def apply_update(target, pid):
    """Режим помощника: `KadroGen.exe --apply-update <папка программы> <pid старой копии>`, запущен из папки обновления.
    Ждёт выхода старой копии, копирует свою папку поверх программы (config.json, jobs, output не трогает), запускает её."""
    import ctypes
    k32 = ctypes.windll.kernel32
    try:
        h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if h:
            k32.WaitForSingleObject(h, 60000)
            k32.CloseHandle(h)
    except Exception:
        pass
    time.sleep(0.5)
    src = app_dir()
    skip = {"config.json", "jobs", "output", "report.txt", "videogen.log", "update"}
    failed = None
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        if rel == ".":
            dirs[:] = [d for d in dirs if d not in skip]
            files = [f for f in files if f not in skip]
        dst_dir = target if rel == "." else os.path.join(target, rel)
        os.makedirs(dst_dir, exist_ok=True)
        for f in files:
            if f.endswith((".old", ".new")):
                continue
            for attempt in range(40):  # антивирус или ещё не до конца вышедший процесс — ждём до 20 с на файл
                try:
                    shutil.copy2(os.path.join(root, f), os.path.join(dst_dir, f))
                    break
                except OSError as e:
                    if attempt == 39:
                        failed = failed or f"{os.path.join(rel, f)}: {e}"
                    time.sleep(0.5)
    exe = os.path.join(target, "KadroGen.exe")
    if failed:
        ctypes.windll.user32.MessageBoxW(0, "Не удалось обновить часть файлов:\n" + failed[:300] + "\n\nСкачайте архив с Диска и распакуйте "
                                         "поверх папки программы — ключи и задания останутся.", "Kadro.Gen", 0x30)
    if os.path.exists(exe):
        subprocess.Popen([exe], cwd=target, close_fds=True, creationflags=0x00000008 | 0x00000200)


def cleanup_old_files():
    """После автообновления: убрать *.old, когда прошлая копия программы уже вышла."""
    def work():
        app = app_dir()
        for _ in range(20):
            left = False
            for root, dirs, files in os.walk(app):
                if "jobs" in root or "output" in root:
                    continue
                for f in files:
                    if f.endswith(".old") or f.endswith(".new"):
                        try:
                            os.remove(os.path.join(root, f))
                        except OSError:
                            left = True
            upd = os.path.join(data_dir(), "update")
            if os.path.isdir(upd):
                shutil.rmtree(upd, ignore_errors=True)
                left = left or os.path.isdir(upd)
            if not left:
                return
            time.sleep(3)
    threading.Thread(target=work, daemon=True).start()


def update_bat(app, src, upd):
    """Скрипт подмены файлов: ждёт, пока KadroGen.exe перестанет быть занят (copy поверх работающего exe не проходит),
    копирует новую версию поверх старой, не трогая config.json, jobs и output, и запускает программу заново."""
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f'set "APP={app}"',
        f'set "NEW={src}"',
        "set /a N=0",
        ":wait",
        "timeout /t 1 /nobreak >nul",
        "set /a N+=1",
        "if %N% gtr 180 goto run",
        'copy /y "%NEW%\\KadroGen.exe" "%APP%\\KadroGen.exe" >nul 2>&1 || goto wait',
        'robocopy "%NEW%" "%APP%" /E /IS /IT /R:10 /W:2 /XD jobs output update /XF config.json >nul',
        ":run",
        'start "" "%APP%\\KadroGen.exe"',
        f'rd /s /q "{upd}" >nul 2>&1',
        'del "%~f0"',
    ]
    return "\r\n".join(lines) + "\r\n"


def _phase(**kw):
    with LOCK:
        STATE["update"] = {**(STATE.get("update") or {}), **kw}


def launch_helper(src):
    """Новая версия из папки обновления запускается как помощник: дождётся нашего выхода, скопирует себя на место, запустит программу."""
    helper = os.path.join(src, "KadroGen.exe")
    subprocess.Popen([helper, "--apply-update", app_dir(), str(os.getpid())], cwd=src, close_fds=True,
                     creationflags=0x00000008 | 0x00000200)


def prepare_update(u):
    """Тихое автообновление: архив скачивается и распаковывается заранее, установка — при закрытии программы."""
    try:
        src = download_update(u["url"], u["version"], _phase)
        _phase(phase="ready", src=src, version=u["version"], error=None)
        pipeline.log(f"обновление {u['version']} скачано, установится при закрытии программы")
    except Exception as e:
        _phase(phase="error", error=str(e)[:200])


def run_update(url, version):
    """Кнопка «Установить»: если архив уже скачан заранее — сразу ставим, иначе скачиваем и ставим."""
    phase = _phase
    try:
        with LOCK:
            cur = dict(STATE.get("update") or {})
        src = cur.get("src") if cur.get("phase") == "ready" and cur.get("version") == version else None
        if not src:
            src = download_update(url, version, phase)
        phase(phase="install")
        launch_helper(src)
        time.sleep(1.0)
        try:
            WINDOW.destroy()
        except Exception:
            pass
        time.sleep(0.5)
        os._exit(0)
    except Exception as e:
        phase(phase="error", error=str(e)[:200])


def download_update(url, version, phase):
    """Скачать архив новой версии и распаковать в папку обновления. Возвращает папку с KadroGen.exe."""
    upd = os.path.join(data_dir(), "update")
    if True:
        shutil.rmtree(upd, ignore_errors=True)
        os.makedirs(upd, exist_ok=True)
        zpath = os.path.join(upd, f"KadroGen-{version}.zip")
        phase(phase="download", done=0, total=0, version=version, error=None)
        with requests.get(url, stream=True, timeout=60) as r:
            if r.status_code != 200 or "text/html" in (r.headers.get("Content-Type") or ""):
                raise RuntimeError("Google Диск не отдал файл напрямую")
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(zpath, "wb") as f:
                for chunk in r.iter_content(1024 * 256):
                    f.write(chunk)
                    done += len(chunk)
                    phase(done=done, total=total)
        phase(phase="unpack")
        with zipfile.ZipFile(zpath) as z:
            if z.testzip() is not None:
                raise RuntimeError("архив повреждён")
            exe = [n for n in z.namelist() if n.lower().endswith("kadrogen.exe")]
            if not exe:
                raise RuntimeError("в архиве нет KadroGen.exe")
            z.extractall(os.path.join(upd, "new"))
        src = os.path.dirname(os.path.join(upd, "new", exe[0].replace("/", os.sep)))
        return src
THUMBS = {}  # путь -> (mtime, data-url)


def make_thumb(path, size=480):
    """Миниатюра картинки как data-url (для галереи в окне)."""
    import base64, io
    from PIL import Image
    try:
        mt = os.path.getmtime(path)
        cached = THUMBS.get((path, size))
        if cached and cached[0] == mt:
            return cached[1]
        im = Image.open(path).convert("RGB")
        im.thumbnail((size, size))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80)
        url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        THUMBS[(path, size)] = (mt, url)
        return url
    except Exception:
        return None
LOCK = threading.Lock()
PREVIEW_LOCK = threading.Lock()
PREP_LOCK = threading.Lock()
REVIEW = {}  # проверка стоков: папка ролика → {running, cancel, total, done, error}
REVIEW_LOCK = threading.Lock()
REMIXA = {}  # быстрая пересборка звука: папка ролика → {running, step, total, msg, out, error}
REG_LOCK = threading.Lock()
PREP = {"id": 0, "run": False, "cancel": False, "items": [], "res": {"snd": {}, "mus": {}}, "t0": 0, "t1": 0}  # «Подготовить всё»
COLOR_PV_LOCK = threading.Lock()  # предпросмотр «Цвета и света» не ждёт плитки пресетов
WINDOW = None


CFG_LOCK = threading.RLock()  # окно читает config.json каждые 1.5 с, пайплайн пишет — без замка os.replace ловил WinError 5


def load_cfg():
    with CFG_LOCK:
        if os.path.exists(CONFIG_PATH):
            for attempt in range(5):
                try:
                    with open(CONFIG_PATH, encoding="utf-8") as f:
                        return json.load(f)
                except PermissionError:
                    time.sleep(0.1 * (attempt + 1))
                except Exception:
                    break
    return {}


def sync_keys(cfg):
    """image_keys — списки ключей по сервисам; старые одиночные поля = первый ключ (их читают речь, тексты, видео)."""
    ik = cfg.get("image_keys") if isinstance(cfg.get("image_keys"), dict) else {}
    for p, single in pipeline.SINGLE_KEY.items():
        lst = [k.strip() for k in (ik.get(p) or []) if isinstance(k, str) and k.strip()]
        if not lst and cfg.get(single):
            lst = [str(cfg[single]).strip()]
        ik[p] = lst
        cfg[single] = lst[0] if lst else ""
    cfg["image_keys"] = ik


def save_cfg(cfg):
    sync_keys(cfg)
    cfg.setdefault("fastgen_api_key", "")
    cfg.setdefault("veononstop_api_key", "")
    cfg.setdefault("yougen_api_key", "")
    cfg.setdefault("royaltechno_api_key", "")
    cfg.setdefault("google_api_key", "")
    cfg.setdefault("secretslider_api_key", "")
    cfg.setdefault("anthropic_api_key", "")
    cfg.setdefault("gemini_api_key", "")
    cfg.setdefault("assemblyai_api_key", "")
    cfg.setdefault("voicegen_api_key", "")
    cfg.setdefault("voicer_api_key", "")
    cfg.setdefault("lumean_api_key", "")
    cfg.setdefault("stt_engine", "fastgen")
    cfg.setdefault("llm_engine", "fastgen")
    cfg.setdefault("anthropic_model", "claude-sonnet-5-5")
    cfg.setdefault("gemini_model", "gemini-3.6-flash")
    for k in ("openai", "anthropic", "gemini"):
        cfg.setdefault(k + "_base_url", "")
    # старые идентификаторы моделей → актуальные
    cfg["anthropic_model"] = {"claude-haiku-4-5-20251001": "claude-haiku-4-5"}.get(cfg.get("anthropic_model"), cfg.get("anthropic_model"))
    endpoints.configure(cfg)
    cfg.setdefault("quality", cfg.get("fastgen_quality", "speed"))
    cfg.setdefault("tts_recent", [])
    cfg.setdefault("motion", False)
    cfg.setdefault("hd_images", False)
    cfg.setdefault("source", "mp3")
    cfg.setdefault("tts_service", "voicegen")
    cfg.setdefault("tts_voice", "")
    cfg.setdefault("openai_api_key", "")
    cfg.setdefault("openai_model", "gpt-4.1-mini")
    cfg.setdefault("text_engine", "fastgen")
    if "image_providers" not in cfg:
        cfg["image_providers"] = pipeline.normalize_providers(cfg["image_provider"]) if cfg.get("image_provider") else []
    cfg.pop("image_provider", None)
    cfg.setdefault("lang", "ru")
    cfg.setdefault("mode", "images")
    cfg.setdefault("style", pipeline.DEFAULT_STYLE)
    cfg.setdefault("use_refs", False)
    cfg.setdefault("subtitles", False)
    cfg.setdefault("llm_model", pipeline.DEFAULT_LLM_MODEL)
    tmp = CONFIG_PATH + ".tmp"
    with CFG_LOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        for attempt in range(10):  # файл может держать антивирус или параллельное чтение — ждём и пробуем снова
            try:
                os.replace(tmp, CONFIG_PATH)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.15 * (attempt + 1))


def music_tracks():
    """Фоновые треки из папки music (в сборке — рядом с ui.html)."""
    try:
        d = os.path.join(RES_DIR, "music")
        return sorted(f for f in os.listdir(d) if f.lower().endswith(".mp3"))
    except OSError:
        return []


def mask(key):
    """Точки вместо символов ключа, длина как у ключа (последние 4 знака видны)."""
    if not key:
        return ""
    return "•" * max(4, min(len(key) - 4, 60)) + key[-4:]


def progress_cb(stage, done, total, message):
    with LOCK:
        STATE.update({"stage": stage, "done": done, "total": total, "message": message})
        line = f"{time.strftime('%H:%M:%S')}  {message}" + (f"  {done}/{total}" if total else "")
        key = stage + re.sub(r"\d+", "#", str(message))  # та же строка, поменялись только числа («склейка: 41%») — обновляем, а не копим
        if STATE["log"] and STATE.get("_logkey") == key:
            STATE["log"][-1] = line
        else:
            STATE["log"].append(line)
        STATE["_logkey"] = key
        STATE["log"] = STATE["log"][-400:]


def apply_engine(providers):
    """Есть ключ fast-gen — речь и тексты по умолчанию через него; иначе — выбранные движки."""
    cfg = load_cfg()
    if cfg.get("fastgen_api_key"):
        # с ключом fast-gen по умолчанию всё через него, но свой выбор (Claude/OpenAI/Gemini) уважаем
        cfg.setdefault("stt_engine", "fastgen"); cfg.setdefault("llm_engine", "fastgen")
        if cfg.get("llm_engine") == "fastgen":
            cfg["llm_model"] = pipeline.DEFAULT_LLM_MODEL  # при fast-gen модель для описаний сцен зафиксирована
    else:
        if cfg.get("stt_engine") == "fastgen":
            cfg["stt_engine"] = "whisper"
        if cfg.get("llm_engine") == "fastgen":
            cfg["llm_engine"] = "openai"
    save_cfg(cfg)


def run_rewrite(rw):
    """Только рерайт: результат кладётся в STATE["script"], пользователь смотрит и правит его на экране проверки."""
    try:
        apply_engine(None)
        text = pipeline.rewrite_script(load_cfg(), rw, progress_cb)
        with LOCK:
            STATE["script"] = text
    except SystemExit as e:
        with LOCK:
            STATE["error"] = str(e)
    except Exception as e:
        with LOCK:
            STATE["error"] = f"{type(e).__name__}: {e}"
            STATE["log"].append(traceback.format_exc()[-1500:])
    finally:
        with LOCK:
            STATE["preparing"] = False


def run_prepare(audio, provider, mode, use_refs, script=None, rewrite=None, profile=None, voice_file=None):
    try:
        apply_engine(provider)
        d = pipeline.run_job_dir(load_cfg(), audio, script, voice_file, rewrite, profile)
        with LOCK:
            STATE["job_dir"] = d
        est = pipeline.prepare(audio, progress_cb=progress_cb, provider=provider, mode=mode, use_refs=use_refs, script_text=script, rewrite=rewrite,
                               profile=profile, voice_file=voice_file)
        with LOCK:
            STATE["estimate"] = est
            STATE["job_dir"] = est.get("job_dir") or d
            STATE["scenes"] = est.get("scenes", 0)
    except SystemExit as e:
        with LOCK:
            STATE["error"] = str(e)
    except Exception as e:
        with LOCK:
            STATE["error"] = f"{type(e).__name__}: {e}"
            STATE["log"].append(traceback.format_exc()[-1500:])
    finally:
        with LOCK:
            STATE["preparing"] = False


def keep_awake(on):
    """ES_CONTINUOUS | ES_SYSTEM_REQUIRED: пока идёт работа, Windows не уходит в сон (экран гаснет как обычно)."""
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)
    except Exception:
        pass


RETRY_DELAYS = (120, 300, 600, 1200, 1800)  # повтор ролика после сбоя сервиса: 2, 5, 10, 20, 30 мин
FIX_DELAYS = (300, 900)                      # доводка собранного ролика: подменённые картинки и неоживлённые сцены
LAST_RUN = {}                                # последний запуск — для кнопки «Повторить»


class _Failed(Exception):
    pass


JOB_CFG_KEYS = ("quality", "qa_images", "speed_copies", "custom_style", "video_prompt", "fg_image_model", "fg_video_model", "profile_manual", "video_zoom_pct", "video_anchor",
                "sub_style", "sub_source", "transitions", "video_quality", "output_dir", "fx", "overlays", "sounds", "stock", "heroes", "tts_service", "tts_voice", "style", "image_providers")


def job_record(d, status, result=None, error=None):
    """job.json в папке задания: с какими настройками ролик запускали — для «Недавних роликов» и кнопки «Продолжить»."""
    if not d or not LAST_RUN:
        return
    try:
        p = os.path.join(d, "job.json")
        rec = pipeline.read_json(p, {}) or {}
        if status == "running":
            args = {k: v for k, v in LAST_RUN.items() if k != "script"}
            cfg = load_cfg()
            title = STATE.get("title") or job_title({"source": "script" if LAST_RUN.get("script") else "mp3", "script": LAST_RUN.get("script") or "",
                                                       "audio": LAST_RUN.get("voice_file") or LAST_RUN.get("audio") or ""})
            rec.update({"version": 1, "title": title, "args": args, "script": LAST_RUN.get("script"),
                        "cfg": {k: cfg.get(k) for k in JOB_CFG_KEYS}, "started": time.time(), "result": None, "error": None})
        rec.update({"status": status, "updated": time.time()})
        if result:
            rec["result"] = result
        if error:
            rec["error"] = str(error)[:500]
        pipeline.write_json(p, rec)
    except Exception as e:  # запись истории не должна мешать ролику
        pipeline.log(f"job.json не записан: {e}")


def _pause(sec, why):
    """Пауза перед повтором с обратным отсчётом в окне. False — нажали «Стоп»."""
    pipeline.log(why)
    with LOCK:
        STATE["message"] = why
        STATE["log"].append(f"{time.strftime('%H:%M:%S')}  {why}")
    pipeline.WAIT.clear()
    pipeline.set_wait("retry", time.time() + sec)
    pipeline.WAIT["why"] = why
    try:
        end = time.time() + sec
        while time.time() < end:
            if pipeline.CANCEL.is_set():
                return False
            time.sleep(1)
        return True
    finally:
        pipeline.clear_wait("retry")


def prune_generated_sounds(extra_sounds=None):
    """Звуки, сделанные в Voicer для карточек, но НЕ выбранные (остались от «Ещё 3 варианта»), удаляются, когда ролик уходит на сборку.
    Остаются: выбранные в карточках текущих настроек, у роликов в очереди и у запускаемого ролика, а также сохранённые в «Мои звуки»."""
    try:
        cfg = load_cfg()
        used = set()
        def take(st):
            for c in ((st or {}).get("cues") or []):
                if isinstance(c, dict) and c.get("sound"):
                    used.add(c["sound"])
        take(extra_sounds); take(cfg.get("sounds"))
        for it in list(QUEUE):
            take(it.get("sounds"))
        root = os.path.join(data_dir(), "jobs")  # и звуки готовых роликов: их ещё могут пересобрать («Только звук»)
        for n in (os.listdir(root) if os.path.isdir(root) else []):
            take(pipeline.read_json(os.path.join(root, n, "sounds.json"), None))
        keep, drop = [], []
        for u in cfg.get("sound_lib") or []:
            (drop if (u.get("gen") and u.get("id") not in used) else keep).append(u)
        for u in drop:
            try:
                os.remove(u.get("file") or "")
            except OSError:
                pass
        if drop:
            cfg["sound_lib"] = keep
            save_cfg(cfg)
            pipeline.log(f"звуки: убрано неиспользованных вариантов, сделанных ранее: {len(drop)}")
    except Exception as e:
        pipeline.log(f"звуки: очистка вариантов не удалась ({str(e)[:100]})")


def run_job(audio, provider, mode, style, use_refs, subtitles=False, motion=False, script=None, rewrite=None, tts=None, voice=None, video_first=0, hd=False,
            profile=None, voice_file=None, prompts_file=None, remix_from=None, look=None, out_name=None, out_dir=None, out_sub=None, music=None, overlays=None, sounds=None):
    """Один ролик. Сбой сервиса — пауза и повтор (всё готовое берётся из задания); ролик собран, но часть картинок
    подменена соседними или сцены не оживились — пауза и доводка только их. Выключить: "auto_retry": false в config.json."""
    prune_generated_sounds(sounds)
    LAST_RUN.clear()
    LAST_RUN.update(dict(audio=audio, provider=provider, mode=mode, style=style, use_refs=use_refs, subtitles=subtitles, motion=motion,
                         script=script, rewrite=rewrite, tts=tts, voice=voice, video_first=video_first, hd=hd, profile=profile, voice_file=voice_file,
                         prompts_file=prompts_file, remix_from=remix_from, look=look, out_name=out_name, out_dir=out_dir, out_sub=out_sub, music=music, overlays=overlays, sounds=sounds))
    keep_awake(True)
    tries = fixes = 0
    with LOCK:
        STATE["deferred"] = False
    try:
        apply_engine(provider)
        pipeline.LAST_JOB_DIR = None  # кадры прошлого проекта не должны мелькать в окне нового ролика
        d = pipeline.run_job_dir(load_cfg(), audio, script, voice_file, rewrite, profile, prompts_file, remix_from)
        with LOCK:
            STATE["job_dir"] = d
            for qx in QUEUE:
                if qx.get("status") == "running":
                    qx["job_dir"] = d
        queue_save()
        job_record(d, "running")
        auto = load_cfg().get("auto_retry", True)
        while True:
            err = None
            try:
                out = pipeline.make_video(audio, progress_cb=progress_cb, provider=provider, mode=mode, style_key=style,
                                          use_refs=use_refs, subtitles=subtitles, motion=motion, script_text=script, rewrite=rewrite,
                                          tts_service=tts, tts_voice=voice, video_first=video_first, hd=hd, profile=profile, voice_file=voice_file,
                                          prompts_file=prompts_file, remix_from=remix_from, look=look, assembly_hook=assembly_hook,
                                          out_name=out_name, out_dir=out_dir or None, out_sub=out_sub, music=music, overlays=overlays, sounds=sounds)
            except pipeline.Retryable as e:  # сервис не отдаёт картинки, часть не написалась — стоит повторить позже
                err = str(e)
            except (pipeline.Cancelled, SystemExit):  # «Стоп» или ошибка настроек (нет ключа и т.п.) — повтор не поможет
                raise
            except Exception as e:  # сбой сети или сервиса
                err = f"{type(e).__name__}: {e}"
                with LOCK:
                    STATE["log"].append(traceback.format_exc()[-1500:])
            if err is None:
                if pipeline.ASSEMBLY_DEFERRED:  # картинки и видео готовы, монтаж идёт в фоне — очередь идёт дальше
                    with LOCK:
                        STATE["deferred"] = True
                        STATE["job_dir"] = pipeline.LAST_JOB_DIR or STATE.get("job_dir")
                    break
                with LOCK:  # у профиля папка задания своя — окно смотрит туда
                    STATE["result"] = out
                    STATE["job_dir"] = pipeline.LAST_JOB_DIR or STATE.get("job_dir")
                bad = dict(pipeline.LAST_FAILURES)
                if not (auto and (bad["images"] or bad["videos"]) and fixes < len(FIX_DELAYS)):
                    break
                what = " и ".join(x for x in (f"картинок подменено соседними: {bad['images']}" if bad["images"] else "",
                                              f"сцен не оживилось: {bad['videos']}" if bad["videos"] else "") if x)
                sec = FIX_DELAYS[fixes]
                fixes += 1
                if not _pause(sec, f"ролик готов, но {what} — через {sec // 60} мин доделаю их и пересоберу ролик "
                                   f"(доводка {fixes} из {len(FIX_DELAYS)}; «Стоп» — оставить как есть)"):
                    break
                with LOCK:
                    STATE["result"] = None
                continue
            if not auto or tries >= len(RETRY_DELAYS):
                raise _Failed(err if tries == 0 else f"{err} (после {tries} повторов)")
            sec = RETRY_DELAYS[tries]
            tries += 1
            if not _pause(sec, f"сбой: {err[:300]} — повтор {tries} из {len(RETRY_DELAYS)} через {sec // 60} мин, всё готовое сохранено"):
                raise pipeline.Cancelled()
    except pipeline.Cancelled:
        with LOCK:
            STATE["cancelled"] = True
            STATE["message"] = "остановлено"
    except (_Failed, SystemExit) as e:
        with LOCK:
            STATE["error"] = str(e)
    except Exception as e:
        with LOCK:
            STATE["error"] = f"{type(e).__name__}: {e}"
            STATE["log"].append(traceback.format_exc()[-1500:])
    finally:
        with LOCK:
            STATE["running"] = False
            STATE["ended_at"] = time.time()
            res, err, stopped, jd = STATE.get("result"), STATE.get("error"), STATE.get("cancelled"), STATE.get("job_dir")
            deferred = STATE.get("deferred") and not err and not stopped
        if deferred:
            with ASM_LOCK:
                e = ASM_JOBS.get(os.path.normcase(jd or ""))
                final = e and e.get("state") in ("done", "error", "stopped")
            if not final:  # если монтаж уже успел кончиться, job.json записал он сам
                job_record(jd, "assembling")
        else:
            job_record(jd or pipeline.LAST_JOB_DIR, "done" if res and not err else ("stopped" if stopped else "error"), res, err)
        keep_awake(False)


# ===== фоновый монтаж: следующий ролик очереди генерируется, пока предыдущий монтируется =====
ASM_LOCK = threading.Lock()
ASSEMBLY = {}    # текущий фоновый монтаж: proc, job_dir, title, out, started
ASM_JOBS = {}    # папка задания (normcase) → {"state": running|done|error|stopped, "result", "error", "item", "title"}
ASM_DONE = []    # недавно закончившиеся — окно показывает уведомление
QRUN_ALL = False  # очередь запущена «Начать» (берёт все задания), а не дозапуском во время работы


FIND_LOCK = threading.Lock()


def music_opts(cfg):
    o = cfg.get("music_opts") if isinstance(cfg.get("music_opts"), dict) else {}
    return {"mode": o.get("mode") if o.get("mode") in ("mine_voicer", "mine", "voicer") else "voicer",
            "blk": o.get("blk") if o.get("blk") in ("none", "main", "all") else "main",
            "scope": o.get("scope") if o.get("scope") in ("fit", "all") else "fit",
            "bymood": o.get("bymood", True) is not False, "cine": o.get("cine", True) is not False}


def _find_key(kind, text, seconds):
    return hashlib.sha1(f"{kind}|{round(float(seconds or 0) / 10)}|{' '.join((text or '').split())}".encode("utf-8")).hexdigest()[:20]


def _find_get(key):
    """Результат прошлого поиска по тому же сценарию: повторное «Найти по сценарию» даёт тот же набор, а не новый."""
    try:
        with FIND_LOCK, open(os.path.join(data_dir(), "find_cache.json"), encoding="utf-8") as f:
            return (json.load(f) or {}).get(key)
    except (OSError, ValueError):
        return None


def _find_put(key, val):
    try:
        with FIND_LOCK:
            path = os.path.join(data_dir(), "find_cache.json")
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f) or {}
            except (OSError, ValueError):
                d = {}
            d.pop(key, None)
            d[key] = val
            for k in list(d)[:-30]:
                d.pop(k, None)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
    except OSError:
        pass


def _clear_stale_stop():
    """«Стоп» остаётся взведённым после остановки; пока ничего не работает, снимаем его, иначе поиск по сценарию сразу падает."""
    with LOCK:
        busy = bool(STATE["running"] or STATE["preparing"] or STATE.get("queue_active"))
    if not busy:
        pipeline.CANCEL.clear()


def assembly_busy():
    with ASM_LOCK:
        p = ASSEMBLY.get("proc")
        return p is not None and p.poll() is None


def _queue_has_next():
    with LOCK:
        if QUEUE_STOP or STATE.get("cancelled"):
            return False
        return any(x.get("status") == "queued" and (x.get("opts") or x.get("args") or QRUN_ALL) for x in QUEUE)


def assembly_hook(spec_path, out_mp4, can_defer):
    """Вызывается из make_video перед монтажом. Сначала ждём фоновый монтаж прошлого ролика (два сразу комп не тянет).
    → True — монтаж отдан в фон (в очереди есть следующий ролик), False — монтировать здесь же, как обычно."""
    if assembly_busy():
        with ASM_LOCK:
            t = ASSEMBLY.get("title") or ""
        progress_cb("render", 0, 0, f"жду, пока смонтируется предыдущий ролик «{t}» — потом смонтирую этот")
        while assembly_busy():
            pipeline.check_cancel()
            time.sleep(1)
    if not (can_defer and load_cfg().get("parallel_assembly", True) and _queue_has_next()):
        return False
    try:
        start_assembly(spec_path, out_mp4)
    except Exception as e:  # не запустился отдельный процесс — монтируем по-старому
        pipeline.log(f"фоновый монтаж не запустился ({e}) — монтирую сразу")
        return False
    return True


def start_assembly(spec_path, out_mp4):
    d = os.path.dirname(spec_path)
    try:
        os.remove(os.path.join(d, pipeline.ASSEMBLE_STATUS))
    except OSError:
        pass
    cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) + ["--assemble", spec_path]
    proc = subprocess.Popen(cmd, cwd=app_dir(), creationflags=0x08000000 if os.name == "nt" else 0,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with LOCK:
        title = STATE.get("title") or (STATE.get("queue") or {}).get("title") or os.path.basename(out_mp4)
    with ASM_LOCK:
        ASSEMBLY.clear()
        ASSEMBLY.update({"proc": proc, "job_dir": d, "title": title, "out": out_mp4, "started": time.time()})
        ASM_JOBS[os.path.normcase(d)] = {"state": "running", "title": title, "item": None}
    pipeline.log(f"монтаж «{title}» идёт в фоне (процесс {proc.pid}), берусь за следующий ролик")
    threading.Thread(target=_watch_assembly, args=(proc, d, title, out_mp4), daemon=True).start()


def _watch_assembly(proc, d, title, out_mp4):
    proc.wait()
    st = pipeline.read_json(os.path.join(d, pipeline.ASSEMBLE_STATUS), {}) or {}
    with ASM_LOCK:
        e = ASM_JOBS.setdefault(os.path.normcase(d), {})
        if e.get("state") == "stopped":
            state, err = "stopped", "монтаж остановлен"
        elif st.get("state") == "done" and os.path.exists(out_mp4):
            state, err = "done", None
        else:
            state, err = "error", st.get("error") or f"процесс монтажа завершился с кодом {proc.returncode}"
        e.update({"state": state, "result": out_mp4 if state == "done" else None, "error": err})
        item = e.get("item")
        ASM_DONE.append({"title": title, "state": state, "result": e["result"], "error": err, "at": time.time()})
        del ASM_DONE[:-5]
    if state != "done":
        if st.get("state") not in ("done", "error"):  # процесс убит — файл хода монтажа он поправить не успел
            st.update({"state": state, "error": err, "updated": time.time()})
            pipeline.write_json(os.path.join(d, pipeline.ASSEMBLE_STATUS), st)
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        if rec.get("status") == "assembling":
            rec.update({"status": "stopped" if state == "stopped" else "error", "error": err, "updated": time.time()})
            pipeline.write_json(os.path.join(d, "job.json"), rec)
    pipeline.log(f"фоновый монтаж «{title}»: " + ({"done": f"готово — {out_mp4}", "stopped": "остановлен"}.get(state) or f"ошибка — {err}"))
    if item is not None:
        with LOCK:
            item["status"] = state
            if state == "done":
                item["result"] = out_mp4
            else:
                item["error"] = err
        queue_save()


def item_after_run(item):
    """Статус задания очереди после run_job. Монтаж ушёл в фон — «монтируется», итог допишет _watch_assembly."""
    with LOCK:
        if STATE.get("cancelled"):
            item["status"] = "stopped"
        elif STATE.get("error"):
            item["status"], item["error"] = "error", STATE["error"]
        elif STATE.get("deferred"):
            jd = STATE.get("job_dir") or ""
            item["job_dir"] = jd
            with ASM_LOCK:
                e = ASM_JOBS.get(os.path.normcase(jd))
                if e and e.get("state") in ("done", "error", "stopped"):
                    item["status"] = e["state"]
                    item["result"], item["error"] = e.get("result"), e.get("error")
                else:
                    item["status"] = "assembling"
                    if e is not None:
                        e["item"] = item
        else:
            item["status"], item["result"] = "done", STATE.get("result")
        stopped = STATE.get("cancelled")
        failed = item.get("status") == "error"
    queue_save()
    if failed and not stopped and not load_cfg().get("queue_continue", True):
        return True  # «если ролик упал, продолжать со следующим» выключено — очередь останавливается на ошибке
    return stopped


def assembly_state():
    """Для окна: что монтируется в фоне и что недавно домонтировалось."""
    with ASM_LOCK:
        p, d = ASSEMBLY.get("proc"), ASSEMBLY.get("job_dir")
        cur = None
        if p is not None and p.poll() is None and d:
            st = pipeline.read_json(os.path.join(d, pipeline.ASSEMBLE_STATUS), {}) or {}
            cur = {"title": ASSEMBLY.get("title"), "message": st.get("message") or "монтаж", "stage": st.get("stage"),
                   "done": st.get("done") or 0, "total": st.get("total") or 0, "since": int(time.time() - ASSEMBLY.get("started", time.time())),
                   "job_id": os.path.basename(d)}
        done = [dict(x) for x in ASM_DONE]
    return cur, done


def job_chain(args):
    """Ролик, а после него — задания, поставленные в очередь во время работы (у каждого свои настройки)."""
    api, item, chained, item_failed = Api(), None, False, False
    try:
        while args:
            run_job(**args)
            item_failed = bool(item is not None and item_after_run(item))
            args, item = None, None
            while True:
                with LOCK:
                    if STATE.get("cancelled") or QUEUE_STOP:
                        break
                    if item_failed and not load_cfg().get("queue_continue", True):
                        break
                    nxt = next((x for x in QUEUE if x.get("status") == "queued" and (x.get("opts") or x.get("args"))), None)
                    if nxt is None:
                        break
                    nxt["status"] = "running"
                if nxt.get("args"):  # «Новая озвучка», поставленная в очередь, — аргументы уже готовы
                    err, a, title = None, dict(nxt["args"]), nxt.get("title") or "ролик"
                else:
                    err, a, title = api._job(nxt["opts"])
                if err:
                    with LOCK:
                        nxt["status"], nxt["error"] = "error", err
                    queue_save()
                    continue
                with LOCK:
                    pos = QUEUE.index(nxt) + 1
                    STATE.update({"running": True, "queue_active": True, "stage": "start", "done": 0, "total": 0, "message": "следующий ролик из очереди",
                                  "log": [], "result": None, "error": None, "cancelled": False, "started_at": time.time(), "scenes": 0,
                                  "title": title, "queue": {"id": nxt["id"], "pos": pos, "total": len(QUEUE), "title": title}})
                queue_save()
                args, item, chained = a, nxt, True
                break
    finally:
        if chained:
            with LOCK:
                STATE["queue_active"] = False
                STATE["running"] = False


def _vtuple(v):
    return tuple(int(x) for x in v.split(".") if x.isdigit())


def check_update():
    """Ищет в папке на Google Диске файл VideoGen-x.y.z.zip новее текущей версии."""
    if not UPDATE_FOLDER_ID:
        return None
    import re
    try:
        r = requests.get(f"https://drive.google.com/embeddedfolderview?id={UPDATE_FOLDER_ID}", timeout=10)
        if r.status_code != 200:
            return None
        html = r.text
        best = None
        # в списке папки каждая запись: ссылка file/d/<id>/view и заголовок с именем файла
        for m in re.finditer(r'href="https://drive\.google\.com/file/d/([\w-]+)/view.*?class="flip-entry-title">([^<]+)<', html, re.S):
            fid, name = m.group(1), m.group(2).strip()
            vm = re.match(r"(?:KadroGen|Kadro\.Gen|VideoGen)-(\d+\.\d+\.\d+)\.zip$", name, re.I)
            if not vm:
                continue
            ver = vm.group(1)
            if _vtuple(ver) > _vtuple(VERSION) and (best is None or _vtuple(ver) > _vtuple(best["version"])):
                best = {"version": ver, "url": f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t",
                        "page": f"https://drive.google.com/file/d/{fid}/view", "notes": ""}
        return best
    except Exception:
        return None


class Api:
    def get_state(self):
        cfg = load_cfg()
        if not cfg.get("atm_def2"):  # один раз: старые уровни фона по умолчанию → новые
            cfg["atm_def2"] = True
            if isinstance(cfg.get("sounds"), dict):
                cfg["sounds"] = pipeline.sfx.migrate_levels(cfg["sounds"])
            save_cfg(cfg)
        with LOCK:
            st = dict(STATE)
        st["stage_name"] = STAGE_NAMES.get(st["stage"], st["stage"])
        st["queue_items"] = queue_public()
        st["assembly"], st["asm_done"] = assembly_state()
        st["elapsed"] = int(((not st.get("running") and st.get("ended_at")) or time.time()) - st["started_at"]) if st.get("started_at") else 0
        w = dict(pipeline.WAIT)
        st["wait"] = ({"kind": w.get("kind"), "why": w.get("why", ""), "left": max(0, int(w["until"] - time.time())) if w.get("until") else None,
                       "since": int(time.time() - w.get("since", time.time()))} if w and st["running"] else None)
        st["config"] = {
            "fastgen": mask(cfg.get("fastgen_api_key", "")),
            "nonstop": mask(cfg.get("veononstop_api_key", "")),
            "yougen": mask(cfg.get("yougen_api_key", "")),
            "has_fastgen": bool(cfg.get("fastgen_api_key")),
            "has_nonstop": bool(cfg.get("veononstop_api_key")),
            "has_yougen": bool(cfg.get("yougen_api_key")),
            "royal": mask(cfg.get("royaltechno_api_key", "")),
            "has_royal": bool(cfg.get("royaltechno_api_key")),
            "slider": mask(cfg.get("secretslider_api_key", "")), "has_slider": bool(cfg.get("secretslider_api_key")),
            "anthropic": mask(cfg.get("anthropic_api_key", "")), "has_anthropic": bool(cfg.get("anthropic_api_key")),
            "gemini": mask(cfg.get("gemini_api_key", "")), "has_gemini": bool(cfg.get("gemini_api_key")),
            "assemblyai": mask(cfg.get("assemblyai_api_key", "")), "has_assemblyai": bool(cfg.get("assemblyai_api_key")),
            "voicegen": mask(cfg.get("voicegen_api_key", "")), "has_voicegen": bool(cfg.get("voicegen_api_key")),
            "voicer": mask(cfg.get("voicer_api_key", "")), "has_voicer": bool(cfg.get("voicer_api_key")),
            "lumean": mask(cfg.get("lumean_api_key", "")), "has_lumean": bool(cfg.get("lumean_api_key")),
            "stt_engine": cfg.get("stt_engine", "fastgen"), "llm_engine": cfg.get("llm_engine", "fastgen"),
            "anthropic_model": cfg.get("anthropic_model", "claude-sonnet-5-5"), "gemini_model": cfg.get("gemini_model", "gemini-3.6-flash"),
            "base_urls": {k: cfg.get(k + "_base_url", "") for k in ("openai", "anthropic", "gemini")}, "base_defaults": dict(endpoints.DEFAULTS),
            "quality": cfg.get("quality", "speed"), "motion": bool(cfg.get("motion", False)), "hd_images": bool(cfg.get("hd_images", False)), "video_first": _vf(cfg.get("video_first", 0)),
            "tts_recent": cfg.get("tts_recent", []), "data_dir": data_dir(), "portable": data_dir() == app_dir(),
            "profiles": pipeline.list_profiles(), "profile": cfg.get("profile", ""), "profiles_on": profiles_on(cfg),
            "source": cfg.get("source", "mp3"), "tts_service": cfg.get("tts_service", "voicegen"), "tts_voice": cfg.get("tts_voice", ""),
            "rewrite": bool(cfg.get("rewrite", False)), "rewrite_engine": cfg.get("rewrite_engine", "fastgen"), "rewrite_source": cfg.get("rewrite_source", "youtube"),
            "rewrite_url": cfg.get("rewrite_url", ""), "rewrite_words": cfg.get("rewrite_words", 1500), "rewrite_lang": cfg.get("rewrite_lang", "польском"),
            "openai": mask(cfg.get("openai_api_key", "")),
            "has_openai": bool(cfg.get("openai_api_key")),
            "text_engine": cfg.get("text_engine", "fastgen"),
            "openai_model": cfg.get("openai_model", "gpt-4.1-mini"),
            "theme": cfg.get("theme", "dark"), "accent": cfg.get("accent", "blue"), "hw_encode": bool(cfg.get("hw_encode", False)),
            "music": cfg.get("music_volume", 50),
            "tracks": music_tracks(),
            "providers": [p for p in (cfg.get("image_providers") or []) if p in pipeline.PROVIDERS],
            "keys": {p: [mask(k) for k in pipeline.provider_keys(cfg, p)] for p in pipeline.PROVIDERS},
            "lang": cfg.get("lang", "ru"),
            "mode": cfg.get("mode", "images"),
            "style": style_key(cfg.get("style"), pipeline.DEFAULT_STYLE),
            "custom_style": cfg.get("custom_style", ""), "video_prompt": cfg.get("video_prompt", ""),
            "fg_models": pipeline.fastgen_models(), "fg_image_model": cfg.get("fg_image_model", ""), "fg_video_model": cfg.get("fg_video_model", ""),
            "profile_manual": bool(cfg.get("profile_manual", False)), "video_zoom_pct": cfg.get("video_zoom_pct", 104), "video_anchor": cfg.get("video_anchor", "top"),
            "video_quality": cfg.get("video_quality") if cfg.get("video_quality") in pipeline.VIDEO_QUALITIES else "high",
            "output_dir": cfg.get("output_dir") or "", "default_output": os.path.join(data_dir(), "output"),
            "out_sub": bool(cfg.get("out_sub", True)),
            "fx": pipeline.fx_settings(cfg),
            "overlays": pipeline.overlays_settings(cfg.get("overlays")),
            "music_opts": music_opts(cfg),
            "sounds": pipeline.sfx.settings(cfg.get("sounds")), "sound_lib": cfg.get("sound_lib") or [],
            "draft": self._draft_view(cfg),
            "stock": pipeline.stock.settings(cfg), "stock_vision": pipeline.vision_ready(cfg), "stock_keys": {k: bool(v) for k, v in pipeline.stock.keys_of(cfg).items()},
            "speed_copies": bool(cfg.get("speed_copies", False)),
            "qa_images": bool(cfg.get("qa_images", False)), "qa_engine": cfg.get("qa_engine", "gemini"),
            "openrouter": mask(cfg.get("openrouter_api_key", "")), "has_openrouter": bool(cfg.get("openrouter_api_key")),
            "qa_model": cfg.get("qa_model", ""),
            "queue_styles": bool(cfg.get("queue_styles", False)),
            "ui_mem": cfg.get("ui_mem") if isinstance(cfg.get("ui_mem"), dict) else {},
            "queue_continue": bool(cfg.get("queue_continue", True)),
            "use_refs": bool(cfg.get("use_refs", False)),
            "subtitles": bool(cfg.get("subtitles", False)),
            "llm_model": cfg.get("llm_model", pipeline.DEFAULT_LLM_MODEL),
        }
        st["styles"] = [{"key": k, "name": v[0], "name_en": v[2]} for k, v in pipeline.STYLES.items()]
        st["version"] = VERSION
        return st

    @staticmethod
    def _draft_view(cfg):
        """Черновик для окна: файл озвучки должен ещё существовать, иначе он не восстанавливается."""
        d = cfg.get("draft")
        if not isinstance(d, dict):
            return None
        d = dict(d)
        if d.get("audio") and not os.path.exists(d["audio"]):
            d["audio"] = ""
        return d if (d.get("audio") or d.get("script") or d.get("rwText") or d.get("rwUrl")) else None

    def save_config(self, data):
        cfg = load_cfg()
        for field, key in (("fastgen", "fastgen_api_key"), ("nonstop", "veononstop_api_key"), ("yougen", "yougen_api_key"),
                           ("openai", "openai_api_key"), ("royal", "royaltechno_api_key"), ("slider", "secretslider_api_key"), ("google", "google_api_key"),
                           ("anthropic", "anthropic_api_key"), ("gemini", "gemini_api_key"), ("assemblyai", "assemblyai_api_key"), ("openrouter", "openrouter_api_key"),
                           ("voicegen", "voicegen_api_key"), ("voicer", "voicer_api_key"), ("lumean", "lumean_api_key"),
                           ("pexels", "pexels_api_key"), ("pixabay", "pixabay_api_key")):
            if field in data:
                v = (data.get(field) or "").strip()
                if v and "•" not in v:
                    cfg[key] = v
                elif v == "":
                    cfg[key] = ""
                if field in pipeline.SINGLE_KEY and "•" not in v:
                    cfg.setdefault("image_keys", {})[field] = [v] if v else []
        if "out_sub" in data:  # «в подпапку с названием ролика» — запоминается, по умолчанию включено
            cfg["out_sub"] = bool(data["out_sub"])
        if isinstance(data.get("keys"), dict):
            ik = cfg.setdefault("image_keys", {})
            for p, rows in data["keys"].items():
                if p not in pipeline.PROVIDERS:
                    continue
                old = pipeline.provider_keys(cfg, p)
                new = []
                for r in rows or []:
                    v, idx = (str((r or {}).get("value") or "")).strip(), (r or {}).get("idx", -1)
                    if not v:
                        continue
                    if "•" in v:
                        if isinstance(idx, int) and 0 <= idx < len(old) and old[idx] not in new:
                            new.append(old[idx])
                    elif v not in new:
                        new.append(v)
                ik[p] = new
        if "providers" in data:
            cfg["image_providers"] = [p for p in (data["providers"] or []) if p in pipeline.PROVIDERS]
        if "profile" in data:
            p = str(data.get("profile") or "").strip()
            cfg["profile"] = p if (not p or p in pipeline.list_profiles()) else cfg.get("profile", "")
        if "profiles_on" in data:
            on = bool(data["profiles_on"])
            if not on and cfg.get("profile"):  # выключили: скрытый профиль не должен ничего менять, но помним, какой был
                cfg["profile_last"], cfg["profile"] = cfg["profile"], ""
            elif on and not cfg.get("profile") and cfg.get("profile_last") in pipeline.list_profiles():
                cfg["profile"] = cfg["profile_last"]
            cfg["profiles_on"] = on
        if data.get("lang") in ("ru", "en"):
            cfg["lang"] = data["lang"]
        for k in ("openai", "anthropic", "gemini"):
            if k + "_base_url" in data:
                v = str(data[k + "_base_url"] or "").strip().rstrip("/")
                cfg[k + "_base_url"] = v if v.startswith(("http://", "https://")) else ""
        if data.get("mode") in pipeline.MODES:
            cfg["mode"] = data["mode"]
        if style_key(data.get("style")):
            cfg["style"] = data["style"]
        if "video_prompt" in data:
            cfg["video_prompt"] = str(data.get("video_prompt") or "").strip()[:4000]
        for k in ("fg_image_model", "fg_video_model"):
            if k in data:
                cfg[k] = str(data.get(k) or "").strip()[:120]
        if "profile_manual" in data:
            cfg["profile_manual"] = bool(data.get("profile_manual"))
        _video_fit(cfg, data)
        if "custom_style" in data:
            cfg["custom_style"] = " ".join(str(data.get("custom_style") or "").split())
        if isinstance(data.get("ui_mem"), dict):  # что свёрнуто и развёрнуто в окнах: память страницы стирается при каждом запуске
            cfg["ui_mem"] = {str(k)[:40]: v for k, v in list(data["ui_mem"].items())[:60] if isinstance(v, (bool, int, str)) and len(str(v)) <= 60}
        if "queue_styles" in data:
            cfg["queue_styles"] = bool(data.get("queue_styles"))
        if "queue_continue" in data:
            cfg["queue_continue"] = bool(data.get("queue_continue"))
        if data.get("text_engine") in pipeline.TEXT_ENGINES:
            cfg["text_engine"] = data["text_engine"]
        if data.get("openai_model"):
            cfg["openai_model"] = data["openai_model"].strip()
        if "music" in data:
            try:
                cfg["music_volume"] = max(0, min(100, int(data["music"])))
            except (TypeError, ValueError):
                pass
        if data.get("theme") in ("light", "dark"):
            cfg["theme"] = data["theme"]
        if "hw_encode" in data:
            cfg["hw_encode"] = bool(data["hw_encode"])
        if data.get("accent") in ("blue", "sage", "lilac", "sand", "steel"):
            cfg["accent"] = data["accent"]
        for k, allowed in (("stt_engine", ("fastgen", "whisper", "assemblyai")), ("llm_engine", ("fastgen", "openai", "anthropic", "gemini")),
                           ("quality", ("speed", "quality")), ("source", ("mp3", "script")),
                           ("tts_service", ("voicegen", "voicer", "lumean", "edge", "fastgen", "royal"))):
            if data.get(k) in allowed:
                cfg[k] = data[k]
        for k in ("anthropic_model", "gemini_model"):
            if data.get(k):
                cfg[k] = data[k].strip()
        if "tts_voice" in data:
            cfg["tts_voice"] = (data.get("tts_voice") or "").strip()
        if "motion" in data:
            cfg["motion"] = bool(data["motion"])
        if isinstance(data.get("stock"), dict):
            cfg["stock"] = pipeline.stock.settings({"stock": data["stock"]})
        if isinstance(data.get("fx"), dict):
            cfg["fx"] = pipeline.fx_settings({"fx": data["fx"]})
        if isinstance(data.get("music_opts"), dict):  # как подбирать музыку: откуда треки, свои треки под блоки, где играет — помнится между запусками
            cfg["music_opts"] = music_opts({"music_opts": data["music_opts"]})
        if "sounds" in data:  # звуки ролика: по сюжету и графики
            cfg["sounds"] = pipeline.sfx.settings(data["sounds"]) if isinstance(data["sounds"], dict) else {}
        if "draft" in data:  # незаконченный ролик: переживает перезапуск программы
            d = data["draft"]
            if isinstance(d, dict):
                cfg["draft"] = {"sm": max(2, min(5, int(d.get("sm") or 2))), "audio": str(d.get("audio") or "")[:1000], "source": "script" if d.get("source") == "script" else "mp3",
                                "script": str(d.get("script") or "")[:400000], "name": str(d.get("name") or "")[:200],
                                "rwText": str(d.get("rwText") or "")[:400000], "rwUrl": str(d.get("rwUrl") or "")[:1000]}
            else:
                cfg.pop("draft", None)
        if "overlays" in data:  # вставки из пакета: пусто — убрать пакет у этого ролика
            cfg["overlays"] = pipeline.overlays_settings(data["overlays"]) if isinstance(data["overlays"], dict) and data["overlays"].get("items") else {}
        if data.get("video_quality") in ("standard", "high", "max"):
            cfg["video_quality"] = data["video_quality"]
        if "parallel_assembly" in data:
            cfg["parallel_assembly"] = bool(data["parallel_assembly"])
        if "hd" in data:
            cfg["hd_images"] = bool(data["hd"])
        if "qa" in data:
            cfg["qa_images"] = bool(data["qa"])
        if "speed" in data:
            cfg["speed_copies"] = bool(data["speed"])
        if data.get("qa_engine") in pipeline.QA_ENGINES:
            cfg["qa_engine"] = data["qa_engine"]
        if "qa_model" in data:
            cfg["qa_model"] = str(data.get("qa_model") or "").strip()
        if "video_first" in data:
            cfg["video_first"] = _vf(data["video_first"])
        if "rewrite" in data:
            cfg["rewrite"] = bool(data["rewrite"])
        if data.get("rewrite_engine") in ("openai", "anthropic", "gemini", "fastgen"):
            cfg["rewrite_engine"] = data["rewrite_engine"]
        if data.get("rewrite_source") in ("youtube", "text"):
            cfg["rewrite_source"] = data["rewrite_source"]
        if "rewrite_url" in data:
            cfg["rewrite_url"] = (data.get("rewrite_url") or "").strip()
        if "rewrite_words" in data:
            try:
                cfg["rewrite_words"] = max(100, min(20000, int(data["rewrite_words"])))
            except (TypeError, ValueError):
                pass
        if data.get("rewrite_lang"):
            cfg["rewrite_lang"] = str(data["rewrite_lang"]).strip()
        if "use_refs" in data:
            cfg["use_refs"] = bool(data["use_refs"])
        if "subtitles" in data:
            cfg["subtitles"] = bool(data["subtitles"])
        if data.get("llm_model"):
            cfg["llm_model"] = data["llm_model"].strip()
        save_cfg(cfg)
        return {"ok": True}

    def check_keys(self, which):
        cfg = load_cfg()
        out = {}

        def ck_fastgen(key):
            u = FastGen(key).usage()
            lim = u.get("account_limits", {})
            caps = u.get("capabilities") or {}
            video = "видео доступно" if caps.get("video.generate") else "видео на ключе выключено"
            base = f"OK · {lim.get('img_gen_per_hour_limit')} кредитов картинок в час · {lim.get('img_generation_threads_allowed')} потоков · {video}"
            try:  # тексты сцен идут через чат fast-gen — проверяем, что модель реально отвечает
                r = FastGen(key).s.post(pipeline.BASE_URL + "/v1/chat/completions", json={
                    "model": pipeline.DEFAULT_LLM_MODEL, "max_tokens": 30, "temperature": 0,
                    "messages": [{"role": "user", "content": 'Ответь строго JSON: {"ok": true}'}]}, timeout=45)
                if r.status_code >= 400:
                    return base + f" · тексты: модель не ответила ({r.status_code})"
                pipeline.extract_json(r.json()["choices"][0]["message"]["content"])
                return base + " · тексты отвечают"
            except Exception as e:
                return base + f" · тексты: {str(e)[:60]}"

        def qa_ping(client, name):
            """Проверка ключа для автоотбора: модель должна увидеть картинку."""
            client.check()
            from PIL import Image, ImageDraw
            tmp = os.path.join(data_dir(), "_qa_test.png")
            im = Image.new("RGB", (320, 180), (40, 60, 90))
            ImageDraw.Draw(im).ellipse((110, 40, 210, 140), fill=(230, 200, 60))
            im.save(tmp)
            try:
                j = client.see_json("Ответь строго JSON.", 'Что на картинке? Верни {"shape": "circle|square|other", "ok": true}', tmp, max_tokens=100)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if not isinstance(j, dict):
                raise RuntimeError("модель ответила не JSON")
            return f"OK · {name} видит картинки"

        def llm_ping(client, name):
            client.check()
            j = client.chat_json("Отвечай строго JSON.", 'Верни {"ok": true}', max_tokens=200)
            if not isinstance(j, dict):
                raise RuntimeError("модель ответила не JSON")
            return f"OK · {name} отвечает"

        def ck_nonstop(key):
            from nonstop_api import NonStop
            info = NonStop(key).account_info()
            return f"OK · тариф {info.get('plan')} · {info.get('concurrent_tasks')} одновременных задач"

        def ck_yougen(key):
            from yougen_api import YouGen
            u = YouGen(key).usage()
            img = u.get("image") if isinstance(u.get("image"), dict) else {}
            rem = img.get("remaining", u.get("image_remaining"))
            lim = img.get("limit", u.get("image_limit"))
            return "OK" + (f" · картинок сегодня осталось {rem} из {lim}" if rem is not None else "")

        def ck_royal(key):
            from royaltechno_api import RoyalTechno
            a = RoyalTechno(key).account()
            plans = ", ".join(pl.get("name", "") for pl in a.get("plans") or []) or "без плана"
            return f"OK · баланс {a.get('balance_usd')} · {plans} · до {(a.get('limits') or {}).get('recommended_max_in_flight')} задач сразу"

        def ck_slider(key):
            from secretslider_api import SecretSlider
            b = SecretSlider(key).balance()
            return f"OK · кредитов {b.get('api_credits')} · лимит {b.get('rate_limit_per_day')} в день"

        def ck_google(key):
            from google_api import GoogleAI
            return GoogleAI(key).check()

        checkers = {"fastgen": ck_fastgen, "nonstop": ck_nonstop, "yougen": ck_yougen, "royal": ck_royal, "slider": ck_slider, "google": ck_google}
        for p, fn in checkers.items():
            if p not in which:
                continue
            keys = pipeline.provider_keys(cfg, p)
            if not keys:
                out[p] = ["Ключ не введён"]
                continue
            res = []
            for k in keys:
                try:
                    res.append(fn(k))
                except Exception as e:
                    res.append(key_error(e))
            out[p] = res
        from llm_api import AnthropicClient, GeminiClient, AssemblyAI
        if "qa" in which:
            eng = cfg.get("qa_engine") or "gemini"
            if cfg.get(f"{eng}_api_key"):
                try:
                    c = pipeline.make_qa_client({**cfg, "qa_images": True})
                    out["qa"] = qa_ping(c, c.model)
                except Exception as e:
                    out["qa"] = f"Ошибка: {str(e)[:120]}"
            else:
                out["qa"] = "Ключ не введён"
        for name, key, cls in (("anthropic", "anthropic_api_key", AnthropicClient), ("gemini", "gemini_api_key", GeminiClient), ("assemblyai", "assemblyai_api_key", AssemblyAI)):
            if name in which:
                if cfg.get(key):
                    try:
                        c = cls(cfg[key]) if name == "assemblyai" else cls(cfg[key], cfg.get(f"{name}_model"))
                        out[name] = llm_ping(c, cfg.get(f"{name}_model")) if name != "assemblyai" else c.check()
                    except Exception as e:
                        out[name] = f"Ошибка: {str(e)[:100]}"
                else:
                    out[name] = "Ключ не введён"
        from tts_api import make_tts
        if "edge" in which:
            try:
                from tts_api import make_tts
                out["edge"] = make_tts("edge", "").check()
            except Exception as e:
                out["edge"] = f"Ошибка: {str(e)[:100]}"
        for name in ("voicegen", "voicer", "lumean"):
            if name in which:
                if cfg.get(f"{name}_api_key"):
                    try:
                        out[name] = make_tts(name, cfg[f"{name}_api_key"]).check()
                    except Exception as e:
                        out[name] = f"Ошибка: {str(e)[:100]}"
                else:
                    out[name] = "Ключ не введён"
        if "openai" in which:
            if cfg.get("openai_api_key"):
                try:
                    from openai_api import OpenAIClient
                    c = OpenAIClient(cfg["openai_api_key"])
                    c.check()
                    j = c.chat_json("Отвечай строго JSON.", 'Верни {"ok": true}', model=cfg.get("openai_model") or "gpt-4.1-mini", max_tokens=200)
                    out["openai"] = f"OK · {cfg.get('openai_model') or 'gpt-4.1-mini'} отвечает" if isinstance(j, dict) else "Ошибка: модель ответила не JSON"
                except Exception as e:
                    out["openai"] = key_error(e)
            else:
                out["openai"] = "Ключ не введён"
        return out

    def pick_file(self):
        res = WINDOW.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=False,
            file_types=("Аудио (*.mp3;*.wav;*.m4a;*.ogg)", "Все файлы (*.*)"),
        )
        if not res:
            return ""
        return res[0] if isinstance(res, (list, tuple)) else str(res)

    def _rewrite_opts(self, opts):
        rw = opts.get("rewrite") or {}
        if not rw.get("on"):
            return None
        return {"on": True, "source": rw.get("source") or "youtube", "url": (rw.get("url") or "").strip(), "text": (rw.get("text") or "").strip(),
                "engine": rw.get("engine") or "fastgen", "words": rw.get("words") or 1500, "language": (rw.get("language") or "польском").strip()}

    def _validate(self, opts, providers):
        return self._validate_source(opts) or self._validate_common(providers)

    def _validate_source(self, opts):
        cfg = load_cfg()
        pf = (opts.get("prompts_file") or "").strip().strip('"')
        if pf and not os.path.isfile(pf):
            return "Файл готовых промптов не найден — выберите его заново."
        rw = self._rewrite_opts(opts)
        if rw:
            if rw["source"] == "youtube" and not rw["url"]:
                return "Вставьте ссылку на ролик YouTube."
            if rw["source"] == "text" and not rw["text"]:
                return "Вставьте текст сценария для рерайта."
            if not cfg.get(pipeline.REWRITE_KEYS[rw["engine"]]):
                return "Для рерайта выбран " + {"openai": "ChatGPT", "anthropic": "Claude", "gemini": "Gemini", "fastgen": "fast-gen"}[rw["engine"]] + ", введите его ключ."
            tts = opts.get("tts") or cfg.get("tts_service")
            if not cfg.get(f"{tts}_api_key") and tts != "edge":
                return f"После рерайта сценарий озвучивается ({tts}), введите ключ озвучки."
        elif opts.get("source") == "script":
            if not (opts.get("script") or "").strip():
                return "Вставьте текст сценария."
            vf = (opts.get("voice_file") or "").strip().strip('"')
            if vf:
                return None if os.path.isfile(vf) else "Файл готовой озвучки не найден."
            tts = opts.get("tts") or cfg.get("tts_service")
            if not cfg.get(f"{tts}_api_key") and tts != "edge":
                return f"Для озвучки выбран {tts}, но его ключ не введён."
        elif not os.path.isfile(opts.get("audio") or ""):
            return "Файл озвучки не найден. Выберите mp3 или перетащите его в окно."
        return None

    def _validate_common(self, providers):
        cfg = load_cfg()
        if "fastgen" in providers and not cfg.get("fastgen_api_key"):
            return "Введите ключ fast-gen."
        if cfg.get("qa_images"):
            eng = cfg.get("qa_engine") or "gemini"
            if not cfg.get(f"{eng}_api_key"):
                return f"Включён автоотбор картинок, введите ключ {pipeline.QA_ENGINES.get(eng, ('', '', None))[0]} в строке «Автоотбор» или выключите опцию."
        has_fg = bool(cfg.get("fastgen_api_key"))
        stt = cfg.get("stt_engine") or ("fastgen" if has_fg else "whisper"); llm = cfg.get("llm_engine") or ("fastgen" if has_fg else "openai")
        if stt == "assemblyai" and not cfg.get("assemblyai_api_key"):
            return "Для распознавания речи выбран AssemblyAI, введите его ключ."
        if (stt == "whisper" or (stt == "fastgen" and not has_fg)) and not cfg.get("openai_api_key"):
            return "Для распознавания речи нужен ключ OpenAI (Whisper)."
        if llm != "fastgen" or not has_fg:
            need = {"openai": "openai_api_key", "anthropic": "anthropic_api_key", "gemini": "gemini_api_key"}.get(llm, "openai_api_key")
            if not cfg.get(need):
                return "Для текстов выбран " + {"openai": "OpenAI", "anthropic": "Claude", "gemini": "Gemini"}.get(llm, llm) + ", введите его ключ."
        if "nonstop" in providers and not cfg.get("veononstop_api_key"):
            return "Отмечен veononstop, но его ключ не введён."
        if "yougen" in providers and not cfg.get("yougen_api_key"):
            return "Отмечен yougen, но его ключ не введён."
        if "royal" in providers and not cfg.get("royaltechno_api_key"):
            return "Отмечен royaltechno, но его ключ не введён."
        if "slider" in providers and not cfg.get("secretslider_api_key"):
            return "Отмечен secretslider, но его ключ не введён."
        if "google" in providers and not cfg.get("google_api_key"):
            return "Отмечен Google, но его ключ не введён."
        return None

    def prepare(self, opts):
        """Озвучка (если сценарий), транскрипция и расчёт: сколько сцен, кредитов, минут."""
        audio = (opts.get("audio") or "").strip().strip('"')
        provider = pipeline.normalize_providers(opts.get("providers"))
        mode = opts.get("mode", "images")
        use_refs = (load_cfg().get("quality") == "quality")  # качество = Nano Banana с портретами героев
        err = self._validate(opts, provider)
        if err:
            return {"ok": False, "error": err}
        cfg = load_cfg()
        cfg.update({"source": opts.get("source", "mp3"), "tts_service": opts.get("tts") or cfg.get("tts_service"),
                    "tts_voice": opts.get("voice") or ""})
        v = (opts.get("voice") or "").strip()
        if v:
            rec = [x for x in cfg.get("tts_recent", []) if x.get("id") != v]
            rec.insert(0, {"id": v, "service": cfg["tts_service"]})
            cfg["tts_recent"] = rec[:12]
        save_cfg(cfg)
        script = (opts.get("script") or "").strip() if opts.get("source") == "script" else None
        rw = self._rewrite_opts(opts)
        if rw:
            script = None
            cfg = load_cfg()
            cfg.update({"rewrite": True, "rewrite_engine": rw["engine"], "rewrite_source": rw["source"], "rewrite_url": rw["url"],
                        "rewrite_words": int(rw["words"]), "rewrite_lang": rw["language"]})
            save_cfg(cfg)
        with LOCK:
            if STATE["running"] or STATE["preparing"]:
                return {"ok": False, "error": "Программа уже занята."}
            STATE.update({"preparing": True, "stage": "prepare", "done": 0, "total": 0, "message": "распознаю речь",
                          "log": [], "result": None, "error": None, "estimate": None, "cancelled": False, "started_at": time.time()})
        threading.Thread(target=run_prepare, args=(audio, provider, mode, use_refs, script, rw), daemon=True).start()
        return {"ok": True}

    def rewrite(self, opts):
        """Переписать сценарий (YouTube или текст) и вернуть его на экран проверки."""
        rw = self._rewrite_opts(opts)
        if not rw:
            return {"ok": False, "error": "Рерайт не включён."}
        cfg = load_cfg()
        if rw["source"] == "youtube" and not rw["url"]:
            return {"ok": False, "error": "Вставьте ссылку на ролик YouTube."}
        if rw["source"] == "text" and not rw["text"]:
            return {"ok": False, "error": "Вставьте текст сценария для рерайта."}
        if not cfg.get(pipeline.REWRITE_KEYS[rw["engine"]]):
            return {"ok": False, "error": "Для рерайта выбран " + {"openai": "ChatGPT", "anthropic": "Claude", "gemini": "Gemini", "fastgen": "fast-gen"}[rw["engine"]] + ", введите его ключ."}
        cfg.update({"rewrite": True, "rewrite_engine": rw["engine"], "rewrite_source": rw["source"], "rewrite_url": rw["url"],
                    "rewrite_words": int(rw["words"]), "rewrite_lang": rw["language"]})
        save_cfg(cfg)
        with LOCK:
            if STATE["running"] or STATE["preparing"]:
                return {"ok": False, "error": "Программа уже занята."}
            STATE.update({"preparing": True, "stage": "rewrite", "done": 0, "total": 0, "message": "переписываю сценарий",
                          "log": [], "result": None, "error": None, "script": None, "cancelled": False, "started_at": time.time()})
        threading.Thread(target=run_rewrite, args=(rw,), daemon=True).start()
        return {"ok": True}

    def _job(self, opts):
        """Проверить запуск и записать его настройки в config.json. → (ошибка, аргументы run_job, название)."""
        audio = (opts.get("audio") or "").strip().strip('"')
        provider = pipeline.normalize_providers(opts.get("providers"))
        mode, style, subtitles = opts.get("mode", "images"), style_key(opts.get("style"), pipeline.DEFAULT_STYLE), bool(opts.get("subtitles"))
        cfg = load_cfg()
        use_refs = (cfg.get("quality") == "quality")
        profile = opts.get("profile")
        if profile is None:
            profile = cfg.get("profile", "")
        custom_style = " ".join(str(opts.get("custom_style") or "").split())
        prompts_file = (opts.get("prompts_file") or "").strip().strip('"') or None
        if style == pipeline.CUSTOM_STYLE and not custom_style and not profile and not prompts_file:  # с профилем/готовыми промптами стиль не нужен
            return "Опишите свой стиль на шаге «Картинки» или выберите стиль из списка.", None, None
        motion = bool(opts.get("motion"))
        hd = bool(opts.get("hd"))
        video_first = _vf(opts.get("video_first"))
        script = (opts.get("script") or "").strip() if opts.get("source") == "script" else None
        voice_file = (opts.get("voice_file") or "").strip().strip('"') or None if script else None
        rw = self._rewrite_opts(opts)
        if rw:
            script = None
        err = self._validate(opts, provider)
        if err:
            return err, None, None
        tts = opts.get("tts") or cfg.get("tts_service") or "voicegen"
        voice = (opts.get("voice") or "").strip()
        cfg.update({"image_providers": provider, "mode": mode, "style": style, "custom_style": custom_style, "use_refs": use_refs, "subtitles": subtitles, "motion": motion, "hd_images": hd,
                    "qa_images": bool(opts.get("qa", cfg.get("qa_images", False))), "speed_copies": bool(opts.get("speed", cfg.get("speed_copies", False))),
                    "source": opts.get("source", cfg.get("source", "mp3")), "tts_service": tts, "tts_voice": voice, "video_first": video_first, "profile": profile})
        if "video_prompt" in opts:
            cfg["video_prompt"] = str(opts.get("video_prompt") or "").strip()[:4000]
        for k in ("fg_image_model", "fg_video_model"):
            if k in opts:
                cfg[k] = str(opts.get(k) or "").strip()[:120]
        if "profile_manual" in opts:
            cfg["profile_manual"] = bool(opts.get("profile_manual"))
        _video_fit(cfg, opts)
        if voice:
            rec = [x for x in cfg.get("tts_recent", []) if x.get("id") != voice]
            rec.insert(0, {"id": voice, "service": tts})
            cfg["tts_recent"] = rec[:12]
        save_cfg(cfg)
        args = dict(audio=audio, provider=provider, mode=mode, style=style, use_refs=use_refs, subtitles=subtitles, motion=motion,
                    script=script, rewrite=rw, tts=tts, voice=voice, video_first=video_first, hd=hd,
                    profile=profile, voice_file=voice_file, prompts_file=prompts_file,
                    out_name=pipeline.safe_title(opts.get("name")) or None,
                    out_dir=str(opts.get("out_dir") or "").strip().strip('"') or None,
                    out_sub=bool(opts["out_sub"]) if "out_sub" in opts else None,
                    music=opts.get("music") if isinstance(opts.get("music"), dict) else None,
                    overlays=pipeline.overlays_settings(opts["overlays"]) if isinstance(opts.get("overlays"), dict) else None,
                    sounds=pipeline.sfx.settings(opts["sounds"]) if isinstance(opts.get("sounds"), dict) else None)
        return None, args, job_title(opts)

    def _enqueue(self, opts):
        """Запуск во время работы: ролик встаёт в очередь со своими настройками и начнётся сам после текущего."""
        o = dict(opts)
        if o.get("profile") is None:
            o["profile"] = load_cfg().get("profile", "")
        err = self._validate(o, pipeline.normalize_providers(o.get("providers")))
        if err:
            return {"ok": False, "error": err}
        title = job_title(o)
        src = "rewrite" if (o.get("rewrite") or {}).get("on") else ("script" if o.get("source") == "script" else "mp3")
        entry = {"id": uuid.uuid4().hex[:8], "title": title[:80], "name": pipeline.safe_title(o.get("name")) or None, "source": src,
                 "script": (o.get("script") or "").strip() or None,
                 "audio": (o.get("audio") or "").strip().strip('"') or None, "rewrite": None, "voice": (o.get("voice") or "").strip(),
                 "style": style_key(o.get("style"), ""), "status": "queued", "result": None, "error": None, "opts": o}
        with LOCK:
            QUEUE.append(entry)
            pos = sum(1 for x in QUEUE if x.get("status") == "queued")
        queue_save()
        return {"ok": True, "queued": True, "pos": pos, "title": title, "items": queue_public()}

    def start(self, opts):
        global QUEUE_STOP
        with LOCK:
            busy = STATE["running"] or STATE["preparing"] or STATE.get("queue_active")
        if busy:
            return self._enqueue(opts)
        err, args, title = self._job(opts)
        if err:
            return {"ok": False, "error": err}
        with LOCK:
            busy = STATE["running"] or STATE["preparing"] or STATE.get("queue_active")
            if not busy:
                STATE.update({"running": True, "stage": "start", "done": 0, "total": 0, "message": "запуск", "log": [], "result": None,
                              "error": None, "cancelled": False, "started_at": time.time(), "title": title, "queue": None})
        if busy:
            return self._enqueue(opts)
        QUEUE_STOP = False
        threading.Thread(target=job_chain, args=(args,), daemon=True).start()
        return {"ok": True}

    def retry_last(self):
        """Кнопка «Повторить»: тот же ролик с теми же настройками; всё готовое возьмётся из задания."""
        global QUEUE_STOP
        with LOCK:
            if STATE["running"] or STATE["preparing"] or STATE.get("queue_active"):
                return {"ok": False, "error": "Уже идёт создание видео."}
            if not LAST_RUN:
                return {"ok": False, "error": "Повторять нечего: программа перезапускалась. Запустите ролик заново — готовое возьмётся из задания."}
            STATE.update({"running": True, "stage": "start", "done": 0, "total": 0, "message": "повтор", "log": [], "result": None,
                          "error": None, "cancelled": False, "started_at": time.time(), "queue": None})
        QUEUE_STOP = False
        threading.Thread(target=job_chain, args=(dict(LAST_RUN),), daemon=True).start()
        return {"ok": True}

    # ---------- очередь заданий ----------
    def queue_list(self):
        with LOCK:
            return {"items": queue_public(), "active": bool(STATE.get("queue_active"))}

    _qest = {}  # прогноз ждущих роликов: ключ → {"minutes", "credits"}

    def queue_estimate(self):
        """Сколько займёт каждый ждущий ролик: тот же прогноз, что на «Проверке». Очередь по нему показывает время начала."""
        cfg = load_cfg()
        with LOCK:
            items = [dict(x) for x in QUEUE if x.get("status") == "queued"]
        out = {}
        for x in items:
            o = dict(x.get("opts") or {})
            o.update({"source": "script" if x.get("source") == "script" else "mp3", "script": x.get("script") or "",
                      "audio": x.get("voice_file") or o.get("voice_file") or x.get("audio") or ""})
            if x.get("prompts_file"):
                o["prompts_file"] = x["prompts_file"]
            o.setdefault("mode", cfg.get("mode", "images"))
            o.setdefault("providers", cfg.get("image_providers"))
            key = (x.get("id"), o["mode"], str(o["providers"]), cfg.get("quality"), cfg.get("hd_images"), cfg.get("video_first"), o["audio"], len(o["script"]),
                   str(o.get("prompts_file") or ""), str(o.get("fg_image_model", cfg.get("fg_image_model")) or ""))
            if key not in self._qest:
                try:
                    e = estimate_plan(o)
                except Exception:
                    e = {}
                if not e.get("ok"):
                    continue
                self._qest[key] = {"minutes": e["minutes"], "credits": e["credits"]}
            out[x["id"]] = self._qest[key]
        return {"ok": True, "items": out}

    def queue_add(self, item):
        src = (item or {}).get("source") or "mp3"
        opts = {"source": "script" if src == "script" else "mp3", "script": item.get("script") or "", "audio": item.get("audio") or "",
                "rewrite": {**(item.get("rewrite") or {}), "on": src == "rewrite"}, "tts": item.get("tts"),
                "voice_file": (item.get("voice_file") or "").strip().strip('"') if src == "script" else ""}
        err = self._validate_source(opts)
        if err:
            return {"ok": False, "error": err}
        if src == "script":
            title = " ".join((item.get("script") or "").split()[:7]).lstrip("—–-:;,. ")
        elif src == "rewrite":
            rw = self._rewrite_opts(opts["rewrite"] and opts) or {}
            title = rw.get("url") or " ".join((rw.get("text") or "").split()[:7]) or "рерайт"
        else:
            title = os.path.basename(item.get("audio") or "")
        name = pipeline.safe_title(item.get("name"))
        extra = {}
        if "profile" in item:
            extra["profile"] = str(item.get("profile") or "")
        pf = str(item.get("prompts_file") or "").strip().strip('"')
        if pf:
            extra["prompts_file"] = pf
        od = str(item.get("out_dir") or "").strip().strip('"')
        if od:
            extra["out_dir"] = od
        if "out_sub" in item:
            extra["out_sub"] = bool(item.get("out_sub"))
        if isinstance(item.get("music"), dict):
            extra["music"] = item["music"]
        if isinstance(item.get("overlays"), dict):
            extra["overlays"] = pipeline.overlays_settings(item["overlays"])
        if isinstance(item.get("sounds"), dict):
            extra["sounds"] = pipeline.sfx.settings(item["sounds"])
        entry = {"id": uuid.uuid4().hex[:8], "title": (name or title)[:80], "name": name or None, **extra, "source": src,
                 "script": (item.get("script") or "").strip() or None,
                 "audio": (item.get("audio") or "").strip().strip('"') or None,
                 "rewrite": self._rewrite_opts(opts) if src == "rewrite" else None,
                 "voice_file": opts["voice_file"] or None,
                 "voice": (item.get("voice") or "").strip(), "style": style_key(item.get("style"), ""), "status": "queued", "result": None, "error": None}
        with LOCK:
            QUEUE.append(entry)
        queue_save()
        return {"ok": True, "items": queue_public()}

    def queue_detail(self, qid):
        """Подробности задания очереди: что за ролик, из чего, с каким оформлением и музыкой — для окна по клику на карточку."""
        with LOCK:
            x = next((i for i in QUEUE if i.get("id") == qid), None)
            if x is None:
                return {"ok": False}
            waiting = [i for i in QUEUE if i.get("status") == "queued"]
            pos = waiting.index(x) + 1 if x in waiting else 0
            args, opts = dict(x.get("args") or {}), dict(x.get("opts") or {})
            x = dict(x)
        d = {"ok": True, "id": qid, "title": x.get("title"), "status": x.get("status"), "pos": pos, "total": len(waiting), "name": x.get("name"),
             "voice": x.get("voice") or opts.get("voice") or args.get("voice") or "", "error": x.get("error"), "result": x.get("result")}
        if x.get("source") == "remix":
            d["kind"] = "remix"
            origin = args.get("remix_from") or ""
            rec = pipeline.read_json(os.path.join(origin, "job.json"), {}) if origin else {}
            d["origin"] = {"id": os.path.basename(origin), "title": (rec or {}).get("title") or x.get("origin_title") or os.path.basename(origin)}
            d["audio"] = args.get("voice_file") or args.get("audio") or ""
            d["out_dir"] = args.get("out_dir") or ""
            look = args.get("look") or {}
            d["fx"], d["transitions"] = look.get("fx") or {}, look.get("transitions") or {}
            d["subtitles"], d["motion"] = bool(args.get("subtitles")), bool(args.get("motion"))
            d["music"] = args.get("music") if isinstance(args.get("music"), dict) else None
            d["style"] = args.get("style") or ""
        else:
            d["kind"] = "new"
            src = opts or x
            d["audio"] = src.get("audio") or ""
            d["words"] = len(str(src.get("script") or "").split())
            d["profile"] = src.get("profile") or ""
            d["prompts_file"] = src.get("prompts_file") or ""
            d["out_dir"] = src.get("out_dir") or ""
            d["music"] = src.get("music") if isinstance(src.get("music"), dict) else None
            d["style"] = src.get("style") or ""
            d["subtitles"] = opts.get("subtitles") if opts else None
        return d

    def queue_set_name(self, qid, name):
        """Название ролика в очереди — так будет назван готовый файл."""
        name = pipeline.safe_title(name)
        with LOCK:
            for x in QUEUE:
                if x["id"] == qid and x.get("status") in ("queued", "error", "stopped"):
                    x["name"] = name or None
                    if x.get("opts"):
                        x["opts"]["name"] = name
                    if name:
                        x["title"] = name[:80]
        queue_save()
        return {"ok": True, "items": queue_public()}

    def queue_set_voice(self, qid, voice):
        with LOCK:
            for x in QUEUE:
                if x["id"] == qid:
                    x["voice"] = (voice or "").strip()
        queue_save()
        return True

    def queue_set_style(self, qid, style):
        """Стиль одного задания; пусто — как у всех."""
        with LOCK:
            for x in QUEUE:
                if x["id"] == qid:
                    x["style"] = style_key(style, "")
        queue_save()
        return True

    def queue_remove(self, qid):
        with LOCK:
            QUEUE[:] = [x for x in QUEUE if not (x["id"] == qid and x.get("status") != "running")]
        queue_save()
        return queue_public()

    def queue_move(self, qid, delta):
        with LOCK:
            ids = [x["id"] for x in QUEUE]
            if qid in ids:
                i = ids.index(qid); j = max(0, min(len(QUEUE) - 1, i + int(delta)))
                QUEUE.insert(j, QUEUE.pop(i))
        queue_save()
        return queue_public()

    def queue_retry(self, qid):
        with LOCK:
            for x in QUEUE:
                if x["id"] == qid and x.get("status") in ("error", "stopped"):
                    x.update({"status": "queued", "error": None})
        queue_save()
        return queue_public()

    def queue_clear(self, only_done=True):
        with LOCK:
            QUEUE[:] = [x for x in QUEUE if x.get("status") in ("queued", "running")] if only_done else [x for x in QUEUE if x.get("status") == "running"]
        queue_save()
        return queue_public()

    def queue_start(self, opts):
        """Общие настройки — как у обычного запуска; текст/файл и голос у каждого задания свои."""
        global QUEUE_STOP
        provider = pipeline.normalize_providers(opts.get("providers"))
        err = self._validate_common(provider)
        if err:
            return {"ok": False, "error": err}
        cfg = load_cfg()
        tts = opts.get("tts") or cfg.get("tts_service") or "voicegen"
        with LOCK:
            todo = [x for x in QUEUE if x.get("status") == "queued"]
            if not todo:
                return {"ok": False, "error": "Очередь пуста — добавьте хотя бы одно задание."}
            if STATE["running"] or STATE["preparing"] or STATE.get("queue_active"):
                return {"ok": False, "error": "Уже идёт создание видео."}
            if any(x.get("source") in ("script", "rewrite") for x in todo) and not cfg.get(f"{tts}_api_key") and tts not in ("edge", "fastgen", "royal"):
                return {"ok": False, "error": f"Для озвучки выбран {tts}, но его ключ не введён."}
            for x in todo:
                if x.get("source") == "rewrite" and not cfg.get(pipeline.REWRITE_KEYS.get((x.get("rewrite") or {}).get("engine", "fastgen"), "fastgen_api_key")):
                    return {"ok": False, "error": "Для рерайта не введён ключ выбранной модели."}
            style = style_key(opts.get("style"), pipeline.DEFAULT_STYLE)
            custom_style = " ".join(str(opts.get("custom_style") or "").split())
            if not custom_style and (style == pipeline.CUSTOM_STYLE or any(x.get("style") == pipeline.CUSTOM_STYLE for x in todo)):
                return {"ok": False, "error": "Для «Своего стиля» опишите его на шаге «Картинки» или выберите стиль из списка."}
            STATE.update({"queue_active": True, "running": True, "stage": "start", "message": "очередь: запуск", "log": [], "result": None, "error": None, "cancelled": False})
            QUEUE_STOP = False
        common = {"provider": provider, "mode": opts.get("mode", "images"), "style": style, "use_refs": cfg.get("quality") == "quality",
                  "subtitles": bool(opts.get("subtitles")), "motion": bool(opts.get("motion")), "hd": bool(opts.get("hd")),
                  "video_first": _vf(opts.get("video_first")), "tts": tts}
        cfg.update({"image_providers": provider, "mode": common["mode"], "style": style, "custom_style": custom_style, "use_refs": common["use_refs"], "subtitles": common["subtitles"],
                    "motion": common["motion"], "hd_images": common["hd"], "qa_images": bool(opts.get("qa", cfg.get("qa_images", False))),
                    "speed_copies": bool(opts.get("speed", cfg.get("speed_copies", False))),
                    "tts_service": tts, "video_first": common["video_first"]})
        for x in todo:
            v = (x.get("voice") or "").strip()
            if v:
                rec = [r for r in cfg.get("tts_recent", []) if r.get("id") != v]
                rec.insert(0, {"id": v, "service": tts}); cfg["tts_recent"] = rec[:12]
        save_cfg(cfg)
        threading.Thread(target=run_queue, args=(common,), daemon=True).start()
        return {"ok": True}

    def fg_usage(self):
        """Строка лимитов fast-gen в окне: осталось в этом часе / лимит в час. Обновляется не чаще раза в минуту."""
        key = load_cfg().get("fastgen_api_key", "")
        if not key:
            return {"ok": False}
        c = _FG_USAGE
        if c["key"] != key or time.time() - c["at"] > 60 or c["data"] is None:
            try:
                u = FastGen(key).usage()
            except Exception as e:
                return {"ok": False, "error": str(e)[:200]}
            if not c["logged"]:  # один раз за запуск — полный ответ в журнал, чтобы сверить названия полей
                pipeline.log("fast-gen usage: " + json.dumps(u, ensure_ascii=False)[:3000])
                c["logged"] = True
            c.update({"at": time.time(), "key": key, "data": u})
        return {"ok": True, **fg_usage_summary(c["data"])}

    def profile_state(self):
        """Панель «Промпты по частям»: состояние частей профиля (без самих промптов)."""
        return pipeline.profiles.BOARD.summary()

    def find_prompts(self, audio):
        """Готовые промпты рядом с озвучкой (<имя>.prompts.txt или <имя>.txt) — подставляются сами при выборе mp3."""
        p = pipeline.find_prompts_file(str(audio or "").strip().strip('"'))
        return self.prompts_info(p, audio) if p else {"ok": False}

    def pick_output_dir(self):
        """Своя папка для готовых видео. → путь или ""."""
        res = WINDOW.create_file_dialog(getattr(webview, "FOLDER_DIALOG", 20))
        if not res:
            return ""
        p = res[0] if isinstance(res, (list, tuple)) else str(res)
        cfg = load_cfg()
        cfg["output_dir"] = p
        save_cfg(cfg)
        return p

    def clear_output_dir(self):
        cfg = load_cfg()
        cfg["output_dir"] = ""
        save_cfg(cfg)
        return True

    def pick_script(self):
        """Сценарий из текстового файла: выбор .txt → текст для поля «Сценарий» (кодировка UTF-8 или Windows-1251)."""
        res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=("Текст (*.txt;*.md)", "Все файлы (*.*)"))
        if not res:
            return {"ok": False}
        path = res[0] if isinstance(res, (list, tuple)) else str(res)
        try:
            raw = open(path, "rb").read(3_000_000)
        except OSError as e:
            return {"ok": False, "error": f"Не открылся файл: {e}"}
        text = None
        for enc in ("utf-8-sig", "cp1251"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None or not text.strip():
            return {"ok": False, "error": "В файле нет текста или неизвестная кодировка."}
        return {"ok": True, "text": text.strip(), "name": os.path.basename(path), "title": script_title(path), "words": len(text.split())}

    def pick_prompts(self):
        res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=("Промпты (*.txt)", "Все файлы (*.*)"))
        if not res:
            return ""
        return res[0] if isinstance(res, (list, tuple)) else str(res)

    def prompts_info(self, path, audio=None):
        """Сводка до запуска: блоки, промпты, секунды на кадр, сколько клипа Veo уйдёт в обрезку, замечания."""
        path = str(path or "").strip().strip('"')
        try:
            blocks = pipeline.read_prompts_file(path)
        except (OSError, UnicodeDecodeError) as e:
            return {"ok": False, "error": f"Не открылся файл: {e}"}
        if not blocks:
            return {"ok": False, "error": "В файле нет пронумерованных промптов («001. …»)."}
        dur = None
        audio = str(audio or "").strip().strip('"')
        if audio and os.path.isfile(audio):
            try:
                dur = pipeline.audio_duration(audio)
            except Exception:
                dur = None
        return {"ok": True, "path": path, "name": os.path.basename(path), **pipeline.profiles.blocks_summary(blocks, dur)}

    def profile_request(self, n):
        """«Скопировать запрос для чата»: мастер-промпт с этой частью — в буфер обмена (и в окно, если буфер недоступен)."""
        try:
            text = pipeline.profiles.BOARD.request_text(int(n))
        except (TypeError, ValueError):
            text = None
        if not text:
            return {"ok": False, "error": "Нет ролика с профилем: запустите ролик — части появятся в этой панели."}
        copied = False
        try:
            copied = bool(set_clipboard(text))
        except Exception:
            pass
        return {"ok": True, "copied": copied, "text": text, "chars": len(text)}

    def profile_paste(self, n, text, dry=False):
        """«Вставить ответ»: свои промпты из чата для части n (dry — только проверить, не сохраняя)."""
        try:
            return pipeline.profiles.BOARD.paste(int(n), str(text or ""), bool(dry))
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def profile_part(self, n):
        """Промпты одной части — по клику на часть в панели."""
        try:
            return pipeline.profiles.BOARD.part(int(n))
        except (TypeError, ValueError):
            return {"n": n, "prompts": [], "problems": [], "status": "wait", "live": ""}

    def _stock_clear(self, d):
        def clear(i):  # старые файлы сцены и клипы из неё — пересоберутся
            for rel in [f"images/{i:04d}.png", f"videos/{i:04d}.mp4"]:
                try:
                    os.remove(os.path.join(d, rel))
                except OSError:
                    pass
            pipeline.remove_scene_clips(d, i)
        return clear

    @staticmethod
    def _topic(scenes):
        return " ".join(str(s.get("text") or "") for s in scenes[:12])[:400]

    def stock_replace(self, job_id, i, query=None):
        """Просмотр кадра: «Другой со стока» / «Свой запрос…» для стоковой сцены."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() and os.path.normcase(self._running_dir()) == os.path.normcase(d):
            return {"ok": False, "error": "Ролик сейчас делается — замените кадр, когда он закончится."}
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        i = int(i)
        if not (0 <= i < len(scenes)):
            return {"ok": False, "error": "Нет такой сцены."}
        cfg = load_cfg()
        return pipeline.stock.replace(cfg, d, data_dir(), scenes[i], query, ffmpeg=pipeline.ffmpeg_bin(), creationflags=pipeline.NO_WINDOW,
                                      log=pipeline.log, clear=self._stock_clear(d), verify=pipeline.stock_verify(cfg),
                                      llm=pipeline.stock_llm(cfg), topic=self._topic(scenes))

    def stock_to_generation(self, job_id, i):
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() and os.path.normcase(self._running_dir()) == os.path.normcase(d):
            return {"ok": False, "error": "Ролик сейчас делается — сделайте это, когда он закончится."}
        return pipeline.stock.to_generation(d, int(i), clear=self._stock_clear(d))

    def _stock_rec(self, d):
        if getattr(self, "_srec_dir", None) != d or time.time() - getattr(self, "_srec_at", 0) > 2:
            self._srec, self._srec_dir, self._srec_at = pipeline.stock.record(d), d, time.time()
        return self._srec

    def frames_action(self, job_id, idxs, action):
        """Окно «Кадры», выбрано несколько: redo — перерисовать (стоковые — сгенерировать вместо стока);
        stock_next — другие со стока (только стоковые); stock_gen — стоковые сгенерировать вместо стока;
        to_stock — сгенерированные заменить кадрами со стока (подошло — заменяем, нет — генерация остаётся)."""
        import concurrent.futures as cf
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() and os.path.normcase(self._running_dir()) == os.path.normcase(d):
            return {"ok": False, "error": "Ролик сейчас делается — дождитесь конца."}
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        rec = pipeline.stock.record(d)
        clear = self._stock_clear(d)
        idxs = sorted({int(x) for x in idxs or [] if 0 <= int(x) < len(scenes)})
        stock_idx = [i for i in idxs if (rec.get(str(i)) or {}).get("src")]
        plain_idx = [i for i in idxs if i not in stock_idx]
        done, skipped, errors = 0, 0, []
        if action == "redo":
            for i in idxs:
                if i in stock_idx:
                    pipeline.stock.to_generation(d, i, clear=clear)
                else:
                    pipeline.redo_files(d, i)
                done += 1
        elif action == "stock_gen":
            for i in stock_idx:
                pipeline.stock.to_generation(d, i, clear=clear)
                done += 1
            skipped = len(plain_idx)
        elif action in ("stock_next", "to_stock"):
            target = stock_idx if action == "stock_next" else plain_idx
            skipped = len(idxs) - len(target)
            cfg = load_cfg()
            verify = pipeline.stock_verify(cfg, pipeline.log)
            queries = {}
            llm, topic = pipeline.stock_llm(cfg), self._topic(scenes)
            if action == "to_stock" and target:  # запросы по предложениям сцен — моделью текстов (нет ключа — из промптов)
                queries = pipeline.stock.make_queries(llm, [scenes[i] for i in target], pipeline.log, topic)

            def one(i):
                q, hist = (queries.get(i) or (None, None, ""))[:2] if action == "to_stock" else (None, None)
                return i, pipeline.stock.replace(cfg, d, data_dir(), scenes[i], q, ffmpeg=pipeline.ffmpeg_bin(), creationflags=pipeline.NO_WINDOW,
                                                 log=pipeline.log, clear=clear, verify=verify, historic=hist, llm=llm, topic=topic)
            with cf.ThreadPoolExecutor(max_workers=3) as ex:
                for i, r in ex.map(one, target):
                    if r.get("ok"):
                        done += 1
                    else:
                        errors.append(f"{i + 1}: {r.get('error')}")
        self._srec_dir = None
        return {"ok": True, "done": done, "skipped": skipped, "kept": len(errors) if action == "to_stock" else 0, "errors": errors[:5]}

    # ---------- «Проверка стоков»: зритель смотрит каждый сток-кадр рядом с текстом сцены ----------
    def _review_ctx(self, d):
        """Сцены, запись стоков и номера сток-кадров, у которых есть картинка."""
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        rec = pipeline.stock.record(d)
        idx = sorted(int(k) for k, v in rec.items() if isinstance(v, dict) and v.get("src") and k.isdigit() and int(k) < len(scenes)
                     and os.path.exists(os.path.join(d, "images", f"{int(k):04d}.png")))
        return scenes, rec, idx

    @staticmethod
    def _stext(scenes, i):
        return str((scenes[i] or {}).get("text") or "") if 0 <= i < len(scenes) and isinstance(scenes[i], dict) else ""

    def _review_one(self, d, scenes, rec, i, client):
        """Проверить один кадр и записать вердикт в stock_review.json."""
        sc = scenes[i]
        key = f"{rec[str(i)]['src']}:{rec[str(i)]['id']}"
        v, why = pipeline.stock.review_frame(client, sc, self._stext(scenes, i - 1), self._stext(scenes, i + 1), os.path.join(d, "images", f"{i:04d}.png"),
                                             pipeline.stock.load_review(d).get("setting") or "")
        def put(dd):
            it = dd.setdefault("items", {}).setdefault(str(i), {})
            it.update({"key": key, "v": v, "why": why, "at": int(time.time())})
        pipeline.stock.update_review(d, put)
        return v

    def _review_run(self, d, st, idxs, client, llm):
        try:
            scenes, rec, _all = self._review_ctx(d)
            def prog(n):
                st["done"] = n
            pipeline.stock.review_job(d, scenes, idxs, client, llm, topic=self._topic(scenes), on_progress=prog, cancelled=lambda: st["cancel"], log=pipeline.log)
        except Exception as e:
            st["error"] = str(e)[:160]
        finally:
            st["running"] = False

    def stock_review_start(self, job_id, only=None):
        """Запустить проверку всех сток-кадров ролика (или только номеров only) в фоне."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        cfg = load_cfg()
        client = pipeline.make_qa_client(cfg, force=True)
        if client is None:
            return {"ok": False, "error": "Для проверки нужен ключ нейросети-зрителя (Gemini, Claude или OpenAI): впишите его в Настройках, в блоке «Автоотбор»."}
        scenes, rec, idxs = self._review_ctx(d)
        if only is not None:
            want = {int(x) for x in only}
            idxs = [i for i in idxs if i in want]
        if not idxs:
            return {"ok": False, "error": "В ролике нет кадров со стоков."}
        with REVIEW_LOCK:
            old = REVIEW.get(d)
            if old and old.get("running"):
                return {"ok": True, "already": True, "total": old["total"]}
            st = {"running": True, "cancel": False, "total": len(idxs), "done": 0, "error": ""}
            REVIEW[d] = st
        threading.Thread(target=self._review_run, args=(d, st, idxs, client, pipeline.stock_llm(cfg)), daemon=True).start()
        return {"ok": True, "total": len(idxs)}

    def stock_review_cancel(self, job_id):
        d = self._frame_dir(job_id)
        st = REVIEW.get(d) if d else None
        if st:
            st["cancel"] = True
        return {"ok": True}

    def stock_review_status(self, job_id, img_for=None, old_for=None):
        """Состояние проверки и вердикты. img_for — номера кадров, для которых нужна миниатюра (или «all»); old_for — для прежних (до замены)."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        scenes, rec, idxs = self._review_ctx(d)
        data = pipeline.stock.load_review(d)
        items_d, ru = data.get("items") or {}, data.get("ru") or {}
        first = {}
        for i in idxs:
            first.setdefault(f"{rec[str(i)]['src']}:{rec[str(i)]['id']}", i)
        want = set(idxs) if img_for == "all" else {int(x) for x in (img_for or [])}
        want_old = set(idxs) if old_for == "all" else {int(x) for x in (old_for or [])}
        out = []
        for i in idxs:
            key = f"{rec[str(i)]['src']}:{rec[str(i)]['id']}"
            it = items_d.get(str(i)) or {}
            v, why = (it.get("v") or ""), (it.get("why") or "")
            if it.get("key") != key:
                v, why = "", ""  # кадр заменён после проверки — вердикт устарел
            if v in ("ok", "doubt") and first.get(key, i) != i:
                v, why = "rep", f"Тот же клип, что в кадре {first[key] + 1}"
            bak = os.path.join(d, "_stock_bak", f"{i:04d}.png")
            row = {"i": i, "text": self._stext(scenes, i), "ru": ru.get(str(i), ""), "prev": self._stext(scenes, i - 1)[:160], "next": self._stext(scenes, i + 1)[:160],
                   "v": v, "why": why, "src": pipeline.stock.SOURCE_NAMES.get(rec[str(i)]["src"], rec[str(i)]["src"]), "pending": os.path.exists(bak), "small": bool(rec[str(i)].get("small")),
                   "old_v": (items_d.get(str(i)) or {}).get("old_v", "") if os.path.exists(bak) else "", "old_why": (items_d.get(str(i)) or {}).get("old_why", "") if os.path.exists(bak) else ""}
            if i in want:
                row["img"] = make_thumb(os.path.join(d, "images", f"{i:04d}.png"), 420)
            if i in want_old and os.path.exists(bak):
                row["old_img"] = make_thumb(bak, 420)
            out.append(row)
        st = REVIEW.get(d) or {}
        return {"ok": True, "running": bool(st.get("running")), "total": st.get("total", 0), "done": st.get("done", 0), "error": st.get("error", ""),
                "items": out, "n": len(idxs)}

    def stock_review_replace(self, job_id, i):
        """«Другой клип»: ищем замену, старый кадр откладываем в _stock_bak — его можно вернуть («Оставить старый») или забыть («Взять новый»)."""
        import shutil
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() and os.path.normcase(self._running_dir()) == os.path.normcase(d):
            return {"ok": False, "error": "Ролик сейчас делается — заменяйте кадры, когда он закончится."}
        i = int(i)
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        if not (0 <= i < len(scenes)):
            return {"ok": False, "error": "Нет такой сцены."}
        bak = os.path.join(d, "_stock_bak")
        os.makedirs(bak, exist_ok=True)
        keep = os.path.join(bak, f"{i:04d}.json")
        created = not os.path.exists(keep)
        if created:  # первый «другой клип» запоминает исходный кадр; следующие «ещё вариант» его не затирают
            rec = pipeline.stock.record(d)
            for rel in (f"images/{i:04d}.png", f"videos/{i:04d}.mp4"):
                src = os.path.join(d, rel)
                if os.path.exists(src):
                    shutil.copy2(src, os.path.join(bak, os.path.basename(src)))
            old_it = (pipeline.stock.load_review(d).get("items") or {}).get(str(i)) or {}
            with open(keep, "w", encoding="utf-8") as f:
                json.dump({"rec": rec.get(str(i)), "has_video": os.path.exists(os.path.join(d, "videos", f"{i:04d}.mp4"))}, f, ensure_ascii=False)
            def putold(dd):
                it = dd.setdefault("items", {}).setdefault(str(i), {})
                it["old_v"], it["old_why"] = old_it.get("v", ""), old_it.get("why", "")
            pipeline.stock.update_review(d, putold)
        r = self.stock_replace(job_id, i)
        if not r.get("ok"):
            if created:  # ничего не заменили — прежний кадр на месте, копию не держим
                self.stock_review_keep(job_id, i)
            return r
        try:  # новый кадр сразу проверяем тем же зрителем
            client = pipeline.make_qa_client(load_cfg(), force=True)
            if client is not None:
                scenes, rec, _ = self._review_ctx(d)
                if str(i) in rec:
                    self._review_one(d, scenes, rec, i, client)
        except Exception:
            pass
        return {"ok": True}

    def stock_review_to_gen(self, job_id, i):
        """«Сгенерировать вместо»: сток с этой сцены убирается, картинка рисуется по её промпту при пересборке."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() and os.path.normcase(self._running_dir()) == os.path.normcase(d):
            return {"ok": False, "error": "Ролик сейчас делается — сделайте это, когда он закончится."}
        i = int(i)
        self.stock_review_keep(job_id, i)
        r = pipeline.stock.to_generation(d, i, clear=self._stock_clear(d))
        self._srec_dir = None
        return r

    def stock_review_keep(self, job_id, i):
        """«Взять новый»: прежний кадр забываем."""
        d = self._frame_dir(job_id)
        i = int(i)
        if d:
            bak = os.path.join(d, "_stock_bak")
            if os.path.isdir(bak):
                for f in os.listdir(bak):
                    if f.startswith(f"{i:04d}."):
                        try:
                            os.remove(os.path.join(bak, f))
                        except OSError:
                            pass
        return {"ok": True}

    def stock_review_undo(self, job_id, i):
        """«Оставить старый»: вернуть прежний кадр и его запись."""
        import shutil
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        i = int(i)
        bak = os.path.join(d, "_stock_bak")
        meta = pipeline.read_json(os.path.join(bak, f"{i:04d}.json"), None)
        png = os.path.join(bak, f"{i:04d}.png")
        if meta is None or not os.path.exists(png):
            return {"ok": False, "error": "Прежнего кадра нет."}
        self._stock_clear(d)(i)
        os.makedirs(os.path.join(d, "images"), exist_ok=True)
        shutil.copy2(png, os.path.join(d, "images", f"{i:04d}.png"))
        mp4 = os.path.join(bak, f"{i:04d}.mp4")
        if meta.get("has_video") and os.path.exists(mp4):
            os.makedirs(os.path.join(d, "videos"), exist_ok=True)
            shutil.copy2(mp4, os.path.join(d, "videos", f"{i:04d}.mp4"))
        rec = pipeline.stock.record(d)
        if meta.get("rec"):
            rec[str(i)] = meta["rec"]
            pipeline.stock._save_rec(d, rec)
        self._srec_dir = None
        pipeline.stock._set_img_state(d, i, {"ok": True, "model": f"stock:{(meta.get('rec') or {}).get('src', '')}:{(meta.get('rec') or {}).get('kind', 'photo')}"})
        old_v = (pipeline.stock.load_review(d).get("items") or {}).get(str(i)) or {}
        def back(dd):
            it = dd.setdefault("items", {}).setdefault(str(i), {})
            it.update({"key": f"{(meta.get('rec') or {}).get('src')}:{(meta.get('rec') or {}).get('id')}", "v": old_v.get("old_v", ""), "why": old_v.get("old_why", "")})
        pipeline.stock.update_review(d, back)
        self.stock_review_keep(job_id, i)
        return {"ok": True}

    def stock_check(self, source, key=None):
        """Проверить ключ стока (Pexels / Pixabay): введённый в окне или сохранённый."""
        key = str(key or "").strip()
        if not key or "•" in key:
            key = pipeline.stock.keys_of(load_cfg()).get(source, "")
        if not key:
            return {"ok": False, "error": "Ключ не введён."}
        return pipeline.stock.check_key(source, key)

    def job_stats(self):
        """Цифры для панели прогресса: картинки, клипы сцен, оживление, брак — прямо по файлам проекта."""
        with LOCK:
            jd, n = STATE.get("job_dir") or pipeline.LAST_JOB_DIR, STATE.get("scenes") or 0
        if not jd or not os.path.isdir(jd):
            return {"ok": False}
        cnt = lambda d, ext: sum(1 for f in os.listdir(d) if f.endswith(ext) and f[:4].isdigit()) if os.path.isdir(d) else 0
        scenes = pipeline.read_json(os.path.join(jd, "scenes.json")) or []
        n = n or len(scenes)
        clips = max([cnt(os.path.join(jd, c), ".mp4") for c in pipeline.clip_dirs(jd)] or [0])
        img_state = pipeline.read_json(os.path.join(jd, "images.json"), {}) or {}
        bad = sum(1 for v in img_state.values() if isinstance(v, dict) and not v.get("ok"))
        vids = cnt(os.path.join(jd, "videos"), ".mp4")
        anim = 0
        try:
            rec = pipeline.read_json(os.path.join(jd, "job.json"), {}) or {}
            a = rec.get("args") or {}
            if scenes and (a.get("mode") in ("video", "mixed") or a.get("video_first")):
                anim = len(pipeline.animated_scenes(scenes, a.get("mode") or "images", a.get("video_first") or 0))
        except Exception:
            anim = 0
        return {"ok": True, "job": os.path.basename(jd), "scenes": n, "images": cnt(os.path.join(jd, "images"), ".png"),
                "clips": clips, "videos": vids, "anim": anim, "bad": bad}

    def gallery(self, known):
        """Кадры сцен, которых окно ещё не видело. known — список индексов, уже показанных."""
        with LOCK:
            job_dir, n = STATE.get("job_dir") or pipeline.LAST_JOB_DIR, STATE.get("scenes") or 0
        if not job_dir:
            return {"total": 0, "items": [], "job": ""}
        known = set(int(x) for x in (known or []))
        img_dir = os.path.join(job_dir, "images")
        vid_dir = os.path.join(job_dir, "videos")
        items = []
        with pipeline.REDO_LOCK:
            redo = sorted(pipeline.REDO)
        if os.path.isdir(img_dir):
            for name in sorted(os.listdir(img_dir)):
                if not name.endswith(".png") or name.endswith(".part"):
                    continue
                try:
                    i = int(name[:4])
                except ValueError:
                    continue
                if i in redo:  # ждёт перерисовки — старую картинку не показываем
                    continue
                has_video = os.path.exists(os.path.join(vid_dir, f"{i:04d}.mp4"))
                key = i * 2 + (1 if has_video else 0)
                if key in known or (i * 2 in known and not has_video):
                    continue
                thumb = make_thumb(os.path.join(img_dir, name))
                if thumb:
                    items.append({"i": i, "key": key, "img": thumb, "video": has_video,
                                  "stock": bool((self._stock_rec(job_dir).get(str(i)) or {}).get("src"))})
        if not n:
            scenes = pipeline.read_json(os.path.join(job_dir, "scenes.json")) or []
            n = len(scenes)
        return {"total": n, "items": items[:24], "redo": redo, "job": os.path.basename(job_dir)}

    def redo_scene(self, index):
        """Кнопка ↻ на кадре. Пока ролик рисуется — кадр перерисуется до сборки; когда ролик готов — картинка
        удаляется, и повторный запуск того же ролика дорисует только её."""
        try:
            i = int(index)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad index"}
        with LOCK:
            job_dir, running, stage = STATE.get("job_dir") or pipeline.LAST_JOB_DIR, STATE.get("running"), STATE.get("stage")
        if not job_dir:
            return {"ok": False, "error": "нет задания"}
        if running:
            if stage in ("render", "subtitles", "done"):
                return {"ok": False, "late": True}
            pipeline.request_redo(i)
            pipeline.log(f"кадр {i + 1}: отмечен на перерисовку")
            return {"ok": True, "queued": True}
        pipeline.redo_files(job_dir, i)
        pipeline.log(f"кадр {i + 1}: удалён, будет нарисован заново при следующем запуске")
        return {"ok": True, "queued": False}

    def reveal_key(self, name, idx=0):
        """Показать сохранённый ключ целиком (по нажатию на глаз). idx — номер ключа у сервисов картинок."""
        cfg = load_cfg()
        if name in pipeline.PROVIDERS:
            keys = pipeline.provider_keys(cfg, name)
            return keys[idx] if isinstance(idx, int) and 0 <= idx < len(keys) else ""
        key = {"fastgen": "fastgen_api_key", "nonstop": "veononstop_api_key", "yougen": "yougen_api_key", "royal": "royaltechno_api_key",
               "slider": "secretslider_api_key", "google": "google_api_key", "openai": "openai_api_key", "anthropic": "anthropic_api_key", "gemini": "gemini_api_key",
               "assemblyai": "assemblyai_api_key", "voicegen": "voicegen_api_key", "voicer": "voicer_api_key", "lumean": "lumean_api_key"}.get(name)
        return cfg.get(key, "") if key else ""

    def tts_voices(self, service):
        cfg = load_cfg()
        key = cfg.get(f"{service}_api_key")
        if service in ("fastgen", "royal") and not key:
            key = (pipeline.provider_keys(cfg, service) or [""])[0]
        if not key and service != "edge":
            return {"ok": False, "error": "Сначала введите ключ."}
        try:
            from tts_api import make_tts
            vs = make_tts(service, key).voices()
            return {"ok": True, "voices": vs[:200]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def cancel(self):
        global QUEUE_STOP
        QUEUE_STOP = True
        with LOCK:
            busy = bool(STATE["running"] or STATE["preparing"] or STATE.get("queue_active"))
            if busy:
                STATE["message"] = "останавливаю… (дожидаюсь текущих запросов)"
        if busy:
            pipeline.CANCEL.set()
            pipeline.log("нажат «Стоп»")
        return {"ok": True, "running": busy}

    KEY_ROWS = (("fastgen", "fast-gen", "картинки, видео, тексты"), ("nonstop", "veononstop", "картинки и видео"), ("yougen", "yougen", "картинки и видео"),
                ("royal", "royaltechno", "картинки и видео"), ("slider", "secretslider", "картинки"), ("google", "Google", "картинки и видео"),
                ("openai", "OpenAI", "тексты, автоотбор"), ("anthropic", "Claude", "тексты, автоотбор"), ("gemini", "Gemini", "тексты, автоотбор"),
                ("assemblyai", "AssemblyAI", "распознавание речи"), ("voicegen", "voicegen", "озвучка"), ("voicer", "voicer", "озвучка"), ("lumean", "lumean", "озвучка"),
                ("pexels", "Pexels", "стоки"), ("pixabay", "Pixabay", "стоки"))

    def keys_table(self):
        """Раздел «Ключи и сервисы»: какие ключи введены (без самих ключей)."""
        cfg = load_cfg()
        rows = []
        for kid, name, role in self.KEY_ROWS:
            if kid in pipeline.PROVIDERS:
                keys = pipeline.provider_keys(cfg, kid)
            else:
                k = cfg.get(f"{kid}_api_key") or ""
                keys = [k] if k else []
            rows.append({"id": kid, "name": name, "role": role, "count": len(keys), "mask": mask(keys[0]) if keys else "",
                         "selected": kid in (cfg.get("image_providers") or [])})
        return rows

    def keys_check(self, kid):
        """Проверка одного сервиса для таблицы ключей. → {"ok", "text"}"""
        kid = str(kid or "")
        try:
            if kid in ("pexels", "pixabay"):
                r = self.stock_check(kid)
                return {"ok": bool(r.get("ok")), "text": "OK" + (f" · {r.get('note')}" if r.get("note") else "") if r.get("ok") else (r.get("error") or "ошибка")}
            r = self.check_keys([kid]).get(kid)
            vals = r if isinstance(r, list) else [r]
            vals = [str(v or "") for v in vals]
            ok = bool(vals) and all(v.startswith("OK") for v in vals)
            return {"ok": ok, "text": " | ".join(vals) if vals else "нет ответа"}
        except Exception as e:
            return {"ok": False, "text": str(e)[:200]}

    def hw_check(self):
        """Настройки → «Кодирование на видеокарте»: есть ли подходящий кодек и проходит ли пробное кодирование."""
        try:
            e = pipeline.hw_encoder()
            return {"ok": True, "found": bool(e), "label": e[1] if e else ""}
        except Exception as ex:
            return {"ok": False, "error": str(ex)[:200]}

    def hero_counts(self, prompts_file):
        """В скольких кадрах файла готовых промптов встречается имя каждого героя. → {"ok", "total", "counts": {имя: N}}"""
        path = str(prompts_file or "").strip().strip('"')
        if not path or not os.path.isfile(path):
            return {"ok": False}
        try:
            blocks = pipeline.read_prompts_file(path)
            prompts = [t for b in blocks for t in b["prompts"]]
            counts = {}
            for h in (load_cfg().get("heroes") or []):
                n = h.get("name") or ""
                if n:
                    rx = pipeline.hero_name_re(n)
                    counts[n] = sum(1 for t in prompts if rx.search(t))
            return {"ok": True, "total": len(prompts), "counts": counts}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def heroes_find(self, prompts_file):
        """«Найти в промптах»: программа сама находит героев в файле готовых промптов и заводит им карточки. Ваши карточки с теми же именами не меняются, только включаются."""
        path = str(prompts_file or "").strip().strip('"')
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": "Сначала выберите файл готовых промптов на шаге «Озвучка и файлы»."}
        try:
            prompts = [t for b in pipeline.read_prompts_file(path) for t in b["prompts"]]
            key = _find_key("heroes1", "\n".join(prompts), 0)
            hit = _find_get(key)
            found = hit.get("h") if hit else None
            if not found:
                _clear_stale_stop()
                found = pipeline.heroes_from_prompts(pipeline.make_llm(load_cfg()), prompts)
                if found:
                    _find_put(key, {"h": found})
            if not found:
                return {"ok": True, "found": [], "total": len(prompts), "heroes": self._heroes_view()}
            with CFG_LOCK:
                cfg = load_cfg()
                cur = cfg.get("heroes") or []
                by = {h.get("name"): h for h in cur}
                new = []
                for f in found:
                    if f["name"] in by:
                        by[f["name"]]["on"] = True
                    else:
                        new.append({"name": f["name"], "desc": f["desc"], "portrait": f["portrait"], "file": "", "on": True})
                cfg["heroes"] = new + cur
                save_cfg(cfg)
            rx = [pipeline.hero_name_re(f["name"]) for f in found]
            return {"ok": True, "found": [[f["name"], f["n"]] for f in found], "new": [h["name"] for h in new], "total": len(prompts), "with": sum(1 for t in prompts if any(r.search(t) for r in rx)), "heroes": self._heroes_view()}
        except SystemExit as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": "Не получилось найти героев: " + str(e)[:220]}

    def job_summary(self):
        """Что делается на экране создания — по записи самого ролика (job.json), а не по текущим настройкам шагов."""
        with LOCK:
            d = STATE.get("job_dir") or pipeline.LAST_JOB_DIR
        if not d:
            return {"ok": False}
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        args, cfg = rec.get("args") or {}, rec.get("cfg") or {}
        fx = [k for k, v in ((cfg.get("fx") or {}).items()) if isinstance(v, dict) and v.get("on")]
        heroes = [h for h in (cfg.get("heroes") or []) if h.get("on", True) and pipeline.hero_file(h)]
        stock = cfg.get("stock") or {}
        return {"ok": bool(rec), "title": rec.get("title") or "", "mode": args.get("mode") or "", "subtitles": bool(args.get("subtitles")),
                "motion": bool(args.get("motion")), "fx": fx, "heroes": len(heroes) if (args.get("profile") or args.get("prompts_file")) else 0,
                "stock": int(stock.get("share") or 0) if stock.get("on") else 0, "profile": args.get("profile") or "",
                "ready": bool(args.get("prompts_file")), "remix": bool(args.get("remix_from"))}

    def result_info(self):
        """Готовый ролик: длина и размер файла — для экрана «Готово»."""
        with LOCK:
            res = STATE.get("result")
        if not res or not os.path.exists(res):
            return {"ok": False}
        out = {"ok": True, "path": res, "name": os.path.basename(res), "size_mb": round(os.path.getsize(res) / 1048576, 1), "duration": 0}
        try:
            out["duration"] = round(float(pipeline.audio_duration(res)), 1)
        except Exception:
            pass
        try:  # кредиты fast-gen по оставшимся кадрам: модель кадра × цена модели; повторы и брак сюда не попадают
            with LOCK:
                d = STATE.get("job_dir") or pipeline.LAST_JOB_DIR
            models = pipeline.fastgen_models() or {}
            price = {m.get("op"): m.get("credits") or 0 for kind in ("image", "video") for m in (models.get(kind) or []) if m.get("op")}
            total, other = 0, 0
            for name in ("images.json", "videos.json"):
                for v in (pipeline.read_json(os.path.join(d, name), {}) or {}).values():
                    m = str((v or {}).get("model") or "") if isinstance(v, dict) else ""
                    if not m or not (v or {}).get("ok", True):
                        continue
                    if m.startswith("fastgen:"):
                        total += price.get(m.split(":", 1)[1], 0)
                    elif not m.startswith(("stock:", "copy_prev")):
                        other += 1
            out["credits"], out["other"] = total, other
        except Exception:
            pass
        return out

    def open_result(self):
        with LOCK:
            res = STATE.get("result")
        if res and os.path.exists(res):
            os.startfile(res)
            return True
        return False

    # ===== профили: создать, изменить, удалить =====
    def profiles_list(self):
        return pipeline.list_profiles()

    def profile_read(self, name):
        try:
            r = pipeline.profiles.read_profile_raw(name, pipeline.profile_search_dirs())
            r.pop("dir", None)
            r["placeholders"] = pipeline.profiles.PLACEHOLDERS
            r["defaults"] = {k: pipeline.profiles.DEFAULTS.get(k) for k in pipeline.profiles.EDIT_KEYS}
            return {"ok": True, **r}
        except pipeline.profiles.ProfileError as e:
            return {"ok": False, "error": str(e)}

    def profile_blank(self):
        """Пустой профиль для «Создать»: настройки по умолчанию."""
        d = {k: pipeline.profiles.DEFAULTS.get(k) for k in pipeline.profiles.EDIT_KEYS}
        d["transitions"] = ""
        return {"ok": True, "name": "", "master": "", "settings": d, "rules": 0, "placeholders": pipeline.profiles.PLACEHOLDERS, "defaults": d}

    def profile_save(self, data):
        with LOCK:
            busy = STATE["running"] or STATE["preparing"] or STATE.get("queue_active")
        old = (data or {}).get("old_name")
        if busy and old and old != (data or {}).get("name"):
            return {"ok": False, "error": "Пока делается ролик, профиль нельзя переименовать — его папка занята."}
        try:
            name = pipeline.profiles.save_profile_raw(pipeline.profile_search_dirs(), data or {})
        except (pipeline.profiles.ProfileError, OSError) as e:
            return {"ok": False, "error": str(e)}
        cfg = load_cfg()
        if old and cfg.get("profile") == old and old != name:
            cfg["profile"] = name
            save_cfg(cfg)
        pipeline.log(f"профиль «{name}» сохранён")
        return {"ok": True, "name": name, "profiles": pipeline.list_profiles(),
                "check": pipeline.profiles.master_check((data or {}).get("master"))}

    def profile_delete(self, name):
        with LOCK:
            busy = STATE["running"] or STATE["preparing"] or STATE.get("queue_active")
        if busy:
            return {"ok": False, "error": "Пока делается ролик, профили лучше не удалять — дождитесь конца."}
        try:
            pipeline.profiles.delete_profile_raw(name, pipeline.profile_search_dirs())
        except (pipeline.profiles.ProfileError, OSError) as e:
            return {"ok": False, "error": str(e)}
        cfg = load_cfg()
        if cfg.get("profile") == name:
            cfg["profile"] = ""
            save_cfg(cfg)
        return {"ok": True, "profiles": pipeline.list_profiles()}

    def profile_voice(self, name):
        return pipeline.profiles.profile_voice(name, pipeline.profile_search_dirs()) if name else None

    def profile_defaults(self, name):
        """Что профиль подставляет в окно: голос и папку выкладки."""
        if not name:
            return {}
        try:
            st = pipeline.profiles.read_profile_raw(name, pipeline.profile_search_dirs())["settings"]
        except pipeline.profiles.ProfileError:
            return {}
        out = {"voice": pipeline.profiles.profile_voice(name, pipeline.profile_search_dirs()), "output_dir": st.get("output_dir") or "",
               "look": st.get("look") or ""}
        if st.get("subfolder"):  # профиль просит подпапку — включаем; не просит — не трогаем выбор пользователя
            out["subfolder"] = True
        return out

    def pick_folder(self):
        """Выбрать папку (без сохранения в настройки) — для папки выкладки профиля."""
        res = WINDOW.create_file_dialog(getattr(webview, "FOLDER_DIALOG", 20))
        if not res:
            return ""
        return res[0] if isinstance(res, (list, tuple)) else str(res)

    def profile_master_check(self, master):
        return pipeline.profiles.master_check(master)

    # ===== вид субтитров =====
    def sub_style_get(self):
        cfg = load_cfg()
        st = cfg.get("sub_style")
        fonts = [f["name"] for f in pipeline.subs_style.list_fonts(pipeline.font_dirs())]
        return {"style": pipeline.subs_style.normalize(st if isinstance(st, dict) else {}), "classic": not pipeline.sub_style_of(cfg),
                "presets": {k: pipeline.subs_style.normalize(v) for k, v in pipeline.subs_style.PRESETS.items()},
                "fonts": fonts, "defaults": pipeline.subs_style.DEFAULT,
                "source": "asr" if cfg.get("sub_source") == "asr" else "script"}

    def sub_style_save(self, style, classic=False, source=None):
        cfg = load_cfg()
        cfg["sub_style"] = {"classic": True} if classic else pipeline.subs_style.normalize(style or {})
        if source in ("script", "asr"):
            cfg["sub_source"] = source
        save_cfg(cfg)
        return {"ok": True}

    def sub_preview(self, style):
        """Субтитр тем же ffmpeg, что и при сборке: живой ролик на пару секунд (видно появление, караоке, по словам).
        Фон — видео или картинка из набора для предпросмотра, иначе кадр последнего ролика."""
        import base64
        work = os.path.join(data_dir(), "jobs", "_subs_preview")
        out = os.path.join(work, "preview.mp4")
        own_vid = self._pv_files(self.PV_VID)
        bg = own_vid[0] if own_vid else self._preview_images(1)[0]
        try:
            pipeline.subs_style.preview(pipeline.ffmpeg_bin(), style or {}, out, work, pipeline.font_dirs(), background=bg,
                                        creationflags=pipeline.NO_WINDOW)
            with open(out, "rb") as f:
                return {"ok": True, "video": "data:video/mp4;base64," + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def look_preview(self, subs=True):
        """Шаг «Оформление»: 3 секунды кадра с текущими эффектами и, если включены, субтитрами — как будет в ролике."""
        import base64
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            cfg = load_cfg()
            work = os.path.join(data_dir(), "jobs", "_look_preview")
            os.makedirs(work, exist_ok=True)
            fxv = pipeline.fx_preview(cfg.get("fx") if isinstance(cfg.get("fx"), dict) else {}, self._preview_images(1)[0], os.path.join(work, "fx.mp4"))
            out = fxv
            if subs:
                st = cfg.get("sub_style")
                out = os.path.join(work, "look.mp4")
                pipeline.subs_style.preview(pipeline.ffmpeg_bin(), pipeline.subs_style.normalize(st if isinstance(st, dict) else {}) if pipeline.sub_style_of(cfg) else {},
                                            out, work, pipeline.font_dirs(), background=fxv, creationflags=pipeline.NO_WINDOW)
            with open(out, "rb") as f:
                return {"ok": True, "video": "data:video/mp4;base64," + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    # ===== переходы и движение картинок =====
    def trans_get(self):
        cfg = load_cfg()
        st = pipeline.trans_settings(cfg)
        return {"settings": st, "all": [{"id": k, "name": n} for k, n in pipeline.XFADE_ALL],
                "presets": {k: dict(v, set=list(v["set"])) for k, v in pipeline.TRANS_PRESETS.items()}, "motion": bool(cfg.get("motion"))}

    def trans_save(self, t):
        cfg = load_cfg()
        t = dict(t or {})
        st = pipeline.trans_settings({"transitions": t})
        cfg["transitions"] = {"preset": st["preset"]} if st["preset"] != "custom" else \
            {"preset": "custom", "set": st["set"], "order": st["order"], "duration": st["duration"], "kb": st["kb"]}
        if st["video_set"]:
            cfg["transitions"]["video_set"] = st["video_set"]
        save_cfg(cfg)
        return {"ok": True, "settings": st}

    # ===== шаблоны оформления: эффекты + субтитры + переходы + движение под своим названием =====
    LOOK_KEYS = ("fx", "sub_style", "sub_source", "subtitles", "transitions", "motion")

    def looks_list(self):
        cfg = load_cfg()
        looks = cfg.get("looks") if isinstance(cfg.get("looks"), dict) else {}
        return {"names": sorted(looks, key=str.lower), "current": cfg.get("look_current") or ""}

    def look_save(self, name):
        name = " ".join(str(name or "").split())[:60]
        if not name:
            return {"ok": False, "error": "Введите название шаблона."}
        cfg = load_cfg()
        looks = cfg.get("looks") if isinstance(cfg.get("looks"), dict) else {}
        looks[name] = {k: cfg.get(k) for k in self.LOOK_KEYS if k in cfg}
        cfg["looks"], cfg["look_current"] = looks, name
        save_cfg(cfg)
        return dict(self.looks_list(), ok=True)

    def look_apply(self, name):
        cfg = load_cfg()
        tpl = (cfg.get("looks") or {}).get(name) if isinstance(cfg.get("looks"), dict) else None
        if not isinstance(tpl, dict):
            return {"ok": False, "error": f"Шаблона «{name}» нет."}
        for k in self.LOOK_KEYS:
            if k in tpl:
                cfg[k] = tpl[k]
        cfg["look_current"] = name
        save_cfg(cfg)
        return {"ok": True, "fx": pipeline.fx_settings(cfg), "subtitles": bool(cfg.get("subtitles")), "motion": bool(cfg.get("motion"))}

    def look_get(self, name):
        cfg = load_cfg()
        tpl = (cfg.get("looks") or {}).get(name) if isinstance(cfg.get("looks"), dict) else None
        if not isinstance(tpl, dict):
            return {"ok": False}
        return {"ok": True, "subtitles": bool(tpl.get("subtitles")), "motion": bool(tpl.get("motion")), "fx": pipeline.fx_settings(tpl)}

    def look_delete(self, name):
        cfg = load_cfg()
        looks = cfg.get("looks") if isinstance(cfg.get("looks"), dict) else {}
        looks.pop(name, None)
        cfg["looks"] = looks
        if cfg.get("look_current") == name:
            cfg["look_current"] = ""
        save_cfg(cfg)
        return dict(self.looks_list(), ok=True)

    # ===== набор для предпросмотра: свои картинки и видео в папке preview — одни и те же во всех окнах =====
    PV_IMG, PV_VID = (".png", ".jpg", ".jpeg", ".webp"), (".mp4", ".mov", ".webm")

    def _pv_dir(self):
        return os.path.join(data_dir(), "preview")

    def _pv_files(self, ext):
        d = self._pv_dir()
        try:
            return [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.lower().endswith(ext)]
        except OSError:
            return []

    def preview_set_info(self):
        return {"dir": self._pv_dir(), "images": len(self._pv_files(self.PV_IMG)), "videos": len(self._pv_files(self.PV_VID))}

    def preview_set_open(self):
        os.makedirs(self._pv_dir(), exist_ok=True)
        os.startfile(self._pv_dir())
        return True

    def preview_set_from_last(self):
        """Набор из последнего ролика: 4 картинки и до 3 оживлённых клипов подряд из середины."""
        imgs = [p for p in self._preview_images(4, use_set=False) if os.sep + "_trans_preview" + os.sep not in p]
        vids = self._preview_video(3, use_set=False) or []
        if not imgs:
            return {"ok": False, "error": "В последних роликах нет картинок — сначала сделайте хотя бы один ролик."}
        d = self._pv_dir()
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(d):
            if f.lower().endswith(self.PV_IMG + self.PV_VID):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass
        for k, p in enumerate(imgs):
            shutil.copy(p, os.path.join(d, f"кадр{k + 1}{os.path.splitext(p)[1]}"))
        for k, p in enumerate(vids):
            shutil.copy(p, os.path.join(d, f"видео{k + 1}.mp4"))
        return dict(self.preview_set_info(), ok=True)

    def _preview_images(self, n=3, use_set=True):
        """n картинок для предпросмотров: из набора preview (если там есть картинки), иначе подряд из последнего ролика.
        Нет ничего — рисуем пробные."""
        own = self._pv_files(self.PV_IMG) if use_set else []
        if own:
            return [own[k % len(own)] for k in range(n)]
        with LOCK:
            jd = STATE.get("job_dir") or pipeline.LAST_JOB_DIR
        root = os.path.join(data_dir(), "jobs")
        dirs = [jd] if jd else []
        if os.path.isdir(root):
            dirs += sorted((os.path.join(root, x) for x in os.listdir(root) if not x.startswith("_")), key=lambda d: -os.path.getmtime(d))[:6]
        for d in dirs:
            idir = os.path.join(d, "images") if d else ""
            imgs = sorted(f for f in os.listdir(idir) if f.endswith(".png")) if idir and os.path.isdir(idir) else []
            if len(imgs) >= n:
                k = max(0, len(imgs) // 2 - 1)
                return [os.path.join(idir, f) for f in imgs[k:k + n]]
        from PIL import Image, ImageDraw
        work = os.path.join(data_dir(), "jobs", "_trans_preview")
        os.makedirs(work, exist_ok=True)
        out = []
        for k in range(n):
            p = os.path.join(work, f"sample{k}.png")
            if not os.path.exists(p):
                im = Image.new("RGB", (1376, 768), (40 + 50 * k, 70 + 20 * k, 120 - 30 * k))
                dr = ImageDraw.Draw(im)
                for x in range(0, 1376, 86):
                    dr.line([(x, 0), (x, 768)], fill=(230, 230, 230), width=2)
                dr.ellipse([520, 220, 856, 556], outline=(255, 220, 0), width=10)
                im.save(p)
            out.append(p)
        return out

    def fx_overlay_pick(self):
        """Свой оверлей: выбираем mp4/mov с шумами, готовим (1920×1080, 25 к/с) и определяем режим по фону."""
        try:
            res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                            file_types=("Видео (*.mp4;*.mov;*.webm;*.mkv;*.avi)", "Все файлы (*.*)"))
            if not res:
                return {"ok": False, "cancel": True}
            src = res[0] if isinstance(res, (list, tuple)) else str(res)
            path, dur, mode, name = pipeline.overlay_prepare(src)
            return {"ok": True, "file": path, "dur": dur, "mode": mode, "name": name}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    # ----- герои из карточек чата -----
    def _heroes_view(self):
        out = []
        for h in (load_cfg().get("heroes") or []):
            f = pipeline.hero_file(h)
            ok = bool(f)
            out.append({"name": h.get("name", ""), "desc": h.get("desc", ""), "portrait": h.get("portrait", ""), "on": h.get("on", True) is not False,
                        "img": make_thumb(f, 320) if ok else None})
        return out

    # ===== музыка: библиотека треков и прослушивание =====
    def music_lib(self):
        return self._music_view()

    def job_music(self, job_id):
        """Настройка музыки готового ролика (для «Новой озвучки»): как была в окне, с id треков из библиотеки."""
        d = self._job_path(job_id)
        m = pipeline.read_json(os.path.join(d, "music.json"), None) if d else None
        return m if isinstance(m, dict) and m.get("on") else None

    def _music_view(self):
        out = []
        cfg0 = load_cfg()
        moods = cfg0.get("music_moods") or {}
        for t in (cfg0.get("music_lib") or []):
            f = t.get("file") or ""
            mood = moods.get(t.get("id")) or pipeline.mood_guess(t.get("name") or t.get("orig") or "")
            out.append({"id": t.get("id"), "name": t.get("name") or "", "orig": t.get("orig") or "", "dur": t.get("dur") or 0, "ok": bool(f) and os.path.isfile(f),
                        "mood": mood, "mood_set": bool(moods.get(t.get("id"))), "wave": self._wave_of(f, 40) if (f and os.path.isfile(f)) else []})
        return out

    def music_set_mood(self, tid, mood):
        """Настроение трека вручную («Править метки»); пустое — вернуть автоопределение по названию."""
        cfg = load_cfg()
        moods = dict(cfg.get("music_moods") or {})
        if mood in pipeline.MOODS:
            moods[tid] = mood
        else:
            moods.pop(tid, None)
        cfg["music_moods"] = moods
        save_cfg(cfg)
        return self._music_view()

    def music_auto_find(self, text, seconds=0, mode="mine_voicer", fresh=False, scope="fit"):
        """Музыка по сценарию: нейросеть делит текст на блоки по настроению, на каждый берётся ваш трек этого настроения, а если нет — Voicer."""
        text = (text or "").strip()
        if len(text.split()) < 60:
            return {"ok": False, "error": "Для подбора нужен сценарий хотя бы на несколько абзацев. Участки можно добавить и вручную."}
        try:
            cfg = load_cfg()
            scope = "all" if scope == "all" else "fit"   # fit — только где уместно (+ начало и финал), all — на весь ролик
            fkey = _find_key("mood4" if scope == "all" else "musicfit2", text, seconds)
            hit = None if fresh else _find_get(fkey)
            blocks = hit.get("blocks") if hit else None
            if not blocks:
                _clear_stale_stop()
                llm = pipeline.make_llm(cfg)
                blocks = (pipeline.find_music_fit if scope == "fit" else pipeline.find_mood_blocks)(llm, text, float(seconds or 0) or None)
                if blocks:
                    _find_put(fkey, {"blocks": blocks})
            if not blocks:
                return {"ok": True, "blocks": [], "voicer": bool(pipeline.voicer_key(cfg))}
            lib = [t for t in self._music_view() if t["ok"]]
            has_key = bool(pipeline.voicer_key(cfg))
            mode = mode if mode in ("mine_voicer", "mine", "voicer") else "mine_voicer"
            used = {}
            vc = {}
            vkey = hashlib.sha1(" ".join(text.split()).encode("utf-8")).hexdigest()[:12]
            vset = pipeline.mood_variants_for(vkey)  # общие треки этого ролика: не те, что звучали в прошлых
            out = []
            for i, b in enumerate(blocks):
                a = float(b["pos"])
                e = float(b["end"]) if b.get("end") else (float(blocks[i + 1]["pos"]) if i + 1 < len(blocks) else 1.0)
                track, match = "", "none"
                same = [t for t in lib if t["mood"] == b["mood"]]
                if mode != "voicer" and same:
                    track = min(same, key=lambda t: used.get(t["id"], 0))["id"]; match = "mood"
                elif mode != "mine" and has_key:
                    kk = vc.get(b["mood"], 0); vc[b["mood"]] = kk + 1  # общие треки настроения идут по кругу: соседние блоки не повторяются
                    vs = vset.get(b["mood"]) or [0]
                    vn = vs[kk % len(vs)]
                    track, match = "voicer:" + b["mood"] + (f"~{vn}" if vn else ""), "voicer"
                elif mode == "mine" and lib:
                    track = min(lib, key=lambda t: used.get(t["id"], 0))["id"]; match = "any"
                elif mode != "mine" and not has_key:
                    match = "nokey"
                if track:
                    used[track] = used.get(track, 0) + 1
                secs = float(seconds or 0)
                if match == "mood" and secs and (e - a) * secs > 600 and len(same) >= 2:
                    # блок дольше 10 минут: режем на куски по ~8 минут и чередуем ваши треки этого настроения, чтобы не играл один трек час
                    k = max(2, int(round((e - a) * secs / 480.0)))
                    order = sorted(same, key=lambda t: used.get(t["id"], 0))
                    for j in range(k):
                        aj, bj = a + (e - a) * j / k, a + (e - a) * (j + 1) / k
                        out.append({"id": f'{b["id"]}_{j + 1}', "mood": b["mood"], "from_text": b["from_text"] if j == 0 else "", "a": round(aj, 4), "b": round(bj, 4),
                                    "track": order[j % len(order)]["id"], "match": "mood", "role": b.get("role", "") if j == 0 else ""})
                    continue
                out.append({"id": b["id"], "mood": b["mood"], "from_text": b["from_text"], "a": round(a, 4), "b": round(e, 4), "track": track, "match": match, "role": b.get("role", "")})
            if vc:
                pipeline.mood_variants_mark(vkey, {md: (vset.get(md) or [0])[:cnt] for md, cnt in vc.items()})
            return {"ok": True, "blocks": out, "voicer": has_key, "vset": vset}
        except SystemExit as e:
            return {"ok": False, "error": str(e) or "Не хватает ключа для текстов."}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_voicer_clip(self, mood):
        """Послушать музыку настроения от Voicer (делается один раз, ~30 с, дальше из кэша): первые 12 секунд."""
        try:
            cfg = load_cfg()
            _clear_stale_stop()
            f = pipeline.gen_music_mood(cfg, mood)  # mood — «sad» или «sad~1»: номер общего трека
            out = os.path.join(data_dir(), "jobs", "_music_preview", "clip.m4a")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            pipeline.run_ffmpeg(["-t", "12", "-i", f, "-vn", "-c:a", "aac", "-b:a", "128k", out])
            return {"ok": True, "audio": self._audio_uri(out)}
        except pipeline.VoicerError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def music_track_info(self, tid):
        """Окно «Трек блока»: трек целиком (до 6 минут) для прослушивания с любого места, волна и длина."""
        try:
            tid = str(tid or "")
            if tid.startswith("blk:"):
                f = pipeline.music_block_file(tid)
            elif tid.startswith("voicer:"):
                f = pipeline.mood_track_file(*pipeline.mood_id_parts(tid))
                if not os.path.isfile(f):
                    return {"ok": False, "error": "Этот общий трек Voicer ещё не сделан: нажмите ▶ на карточке блока, он сделается один раз."}
            else:
                t = next((x for x in (load_cfg().get("music_lib") or []) if x.get("id") == tid), None)
                f = (t or {}).get("file") or ""
            if not f or not os.path.isfile(f):
                return {"ok": False, "error": "Файл трека не найден."}
            work = os.path.join(data_dir(), "jobs", "_music_preview")
            os.makedirs(work, exist_ok=True)
            out = os.path.join(work, "track_listen.m4a")
            pipeline.run_ffmpeg(["-i", f, "-t", "360", "-vn", "-ac", "1", "-ar", "22050", "-c:a", "aac", "-b:a", "64k", out])
            dur = min(360.0, pipeline.audio_duration(f))
            return {"ok": True, "dur": round(dur, 2), "wave": self._wave_of(f, 110), "uri": self._audio_uri(out)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_block_make(self, seg, nonce=""):
        """Отдельный трек под один блок (Voicer): → {id: «blk:…», dur, wave}. Каждый новый nonce даёт другой «голос» настроения."""
        try:
            seg = seg if isinstance(seg, dict) else {}
            mood = seg.get("mood") or "calm"
            cfg = load_cfg()
            if not pipeline.voicer_key(cfg):
                return {"ok": False, "error": "Нужен ключ Voicer (Настройки)."}
            _clear_stale_stop()
            tid, f = pipeline.gen_music_block(cfg, mood, seg.get("from_text") or "", str(nonce or ""), like=str(seg.get("like") or ""))
            return {"ok": True, "id": tid, "dur": round(pipeline.audio_duration(f), 1), "wave": self._wave_of(f, 40)}
        except pipeline.VoicerError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_cine(self, segs, text, audio, seconds, idx=None):
        """«Как в кино»: где в длинных блоках музыка входит, раскрывается, молчит и возвращается. → {i: заходы}. Самые сильные места выбирает нейросеть, без неё — по длине блока."""
        try:
            sec = float(seconds or 0)
            segs = [s if isinstance(s, dict) else {} for s in segs or []]
            text = str(text or "").strip()
            audio = str(audio or "").strip().strip('"')
            if audio and os.path.isfile(audio):
                sec = pipeline.audio_duration(audio)
            else:
                audio = ""
            todo = [i for i in (idx if isinstance(idx, list) else range(len(segs))) if 0 <= int(i) < len(segs) and (float(segs[i].get("b") or 0) - float(segs[i].get("a") or 0)) * sec >= pipeline.CINE_MIN]
            if not todo:
                return {"ok": True, "map": {}, "dur": sec}
            cuts = [text[int(float(segs[i]["a"]) * len(text)):int(float(segs[i]["b"]) * len(text))] for i in todo]
            marks, smart = [(None, None)] * len(todo), False
            if len(text) > 400:
                key = _find_key("cine1", "|".join(cuts), sec)
                hit = _find_get(key)
                try:
                    if hit and len(hit.get("m") or []) == len(todo):
                        marks = [tuple(x) for x in hit["m"]]
                    else:
                        _clear_stale_stop()
                        marks = pipeline.cine_moments(pipeline.make_llm(load_cfg()), cuts)
                        _find_put(key, {"m": [list(x) for x in marks]})
                    smart = any(x[0] is not None for x in marks)
                except (Exception, SystemExit) as e:
                    pipeline.log(f"музыка «как в кино»: места выбраны по длине, нейросеть не ответила ({str(e)[:120]})")
            out = {}
            for i, (pk, hs) in zip(todo, marks):
                a0 = float(segs[i]["a"]) * sec
                ph = pipeline.cine_layout((float(segs[i]["b"]) - float(segs[i]["a"])) * sec, pk, hs, segs[i].get("role") or "")
                if ph and audio:
                    ph = pipeline.cine_snap(ph, a0, audio)
                if ph:
                    out[str(i)] = ph
            return {"ok": True, "map": out, "dur": sec, "smart": smart}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_block_listen(self, snd, mus, audio, i):
        """Послушать блок музыки целиком: ваша озвучка от начала до конца блока с музыкой и фоном, с теми же уровнями, что в ролике."""
        try:
            sf = self._sfx()
            cfg = load_cfg()
            audio = str(audio or "").strip().strip('"')
            if not (audio and os.path.isfile(audio)):
                return {"ok": False, "error": "Нужен файл озвучки (mp3)."}
            total = pipeline.audio_duration(audio)
            seg = mus["segs"][int(i)]
            ws = max(0.0, float(seg["a"]) * total - 4.0)
            ln = min(total - ws, (float(seg["b"]) - float(seg["a"])) * total + 8.0, 900.0)
            work = os.path.join(data_dir(), "jobs", "_music_preview")
            os.makedirs(work, exist_ok=True)
            voice = os.path.join(work, "block_voice.wav")
            pipeline.run_ffmpeg(["-ss", f"{ws:.2f}", "-t", f"{ln:.2f}", "-i", audio, "-vn", "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", voice])
            m = pipeline.music_resolve(cfg, dict(mus, on=True))
            if not m:
                return {"ok": False, "error": "У блока ещё нет трека."}
            mo = os.path.join(work, "block_music.m4a")
            pipeline.build_music_mix(voice, m["segs"], total, m["rel"], m["duck"], m["duck_db"], mo, offset=ws, span=ln)
            st = sf.settings(snd if isinstance(snd, dict) else {})
            at = st["atm"]
            layers = []
            if st["on"] and at["on"]:
                pl = sorted([x for x in at["segs"] if x.get("pos") is not None], key=lambda x: x["pos"])
                vexpr = "" if m.get("atm", "low") == "keep" else sf.atm_music_expr([(float(s["a"]) * total - ws, float(s["b"]) * total - ws) for s in m["segs"]], sf.ATM_UNDER_MUSIC.get(m.get("atm", "low"), 0.08))
                for k, x in enumerate(pl):
                    t0, t1 = x["pos"] * total - ws, (pl[k + 1]["pos"] * total if k + 1 < len(pl) else total) - ws
                    if not (x["on"] and x["kind"]) or t1 <= 1 or t0 >= ln - 1:
                        continue
                    bed = sf.amb_any(x["kind"])
                    if bed and x.get("trim"):
                        bed = sf.amb_trim(bed, x["trim"][0], x["trim"][1])
                    if bed:
                        layers.append((bed, max(0.0, t0), min(ln, t1), sf.atm_gain_db(x["vol"] if x.get("vol") is not None else at["vol"], x["kind"])))
            out = mo
            if layers:
                vlu = self._voice_lufs(audio)
                args, fl = ["-i", mo, "-i", voice], []
                for k, (f, t0, t1, db) in enumerate(layers):
                    args += ["-stream_loop", "-1", "-t", f"{t1 - t0:.2f}", "-i", f]
                    fl.append(f"[{k + 2}:a]aresample=44100,aformat=channel_layouts=stereo,afade=t=in:d=1.5,afade=t=out:st={max(0.0, t1 - t0 - 1.5):.2f}:d=1.5,volume={db + sf.voice_corr_db(vlu):.1f}dB,adelay={int(t0 * 1000)}|{int(t0 * 1000)}[l{k}]")
                fl.append("".join(f"[l{k}]" for k in range(len(layers))) + (f"amix=inputs={len(layers)}:normalize=0:duration=longest[a0]" if len(layers) > 1 else "anull[a0]"))
                chain = "[a0]" + (f"volume='{vexpr}':eval=frame," if vexpr else "") + f"apad,atrim=0:{ln:.2f}[a1]"
                fl.append(chain)
                if at["duck"]:
                    dk = max(3.0, min(10.5, float(at["duck_db"] or 6.0)))
                    fl.append(f"[1:a]aresample=44100,aformat=channel_layouts=stereo[v];[a1][v]sidechaincompress=threshold={sf.sc_threshold(vlu):.4f}:ratio={1.0 / (1.0 - dk / 12.0):.2f}:attack=100:release=2000:makeup=1:detection=rms[a2]")
                else:
                    fl.append("[a1]anull[a2]")
                fl.append("[0:a]aresample=44100,aformat=channel_layouts=stereo[b0];[b0][a2]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]")
                out = os.path.join(work, "block_all.m4a")
                pipeline.run_ffmpeg([*args, "-filter_complex", ";".join(fl), "-map", "[o]", "-t", f"{ln:.2f}", "-c:a", "aac", "-b:a", "128k", out])
            return {"ok": True, "uri": self._audio_uri(out), "dur": round(ln, 1), "start": round(ws, 1), "atm": len(layers)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_scene_preview(self, ui, audio, pos, phrase="", atm=None):
        """Музыка в сцене: ~15 секунд вашей озвучки вокруг места блока + музыка по текущим настройкам (+ фон атмосферы, если он стоит на этом месте)."""
        try:
            m = pipeline.music_resolve(load_cfg(), ui)
            if not m:
                return {"ok": False, "error": "Нет блоков музыки с треком."}
            if not PREVIEW_LOCK.acquire(blocking=False):
                return {"ok": False, "error": "Предыдущее прослушивание ещё готовится."}
            try:
                # музыка в ролике стоит по долям длины озвучки (как и блоки в окне), поэтому и окно берём по той же доле, без поиска фразы
                voice, ws, at, ln, exact = self._scene_voice(audio, pos, 3.0, 18.0, None)
                total = pipeline.audio_duration(str(audio).strip().strip('"'))
                work = os.path.join(data_dir(), "jobs", "_music_preview")
                os.makedirs(work, exist_ok=True)
                out = os.path.join(work, "scene_mix.m4a")
                info = pipeline.build_music_mix(voice, m["segs"], total, m["rel"], m["duck"], m["duck_db"], out, offset=ws, span=ln)
                atm_used = False
                a = atm if isinstance(atm, dict) and atm.get("on") else None
                if a:
                    sf = self._sfx()
                    t_abs = ws + at
                    segs = sorted([x for x in (a.get("segs") or []) if x.get("pos") is not None], key=lambda x: float(x["pos"]))
                    cur = None
                    for x in segs:
                        if float(x["pos"]) * total <= t_abs + 0.5:
                            cur = x
                    if cur and cur.get("on", True) is not False and cur.get("kind"):
                        bed = sf.amb_any(cur["kind"])
                        if bed:
                            vlu = self._voice_lufs(audio)
                            db = sf.atm_gain_db(float(cur.get("vol") if cur.get("vol") is not None else a.get("vol", 50)), cur["kind"]) + sf.voice_corr_db(vlu)
                            thr = sf.sc_threshold(vlu)
                            dk = max(3.0, min(10.5, float(a.get("duck_db") or 6.0)))
                            ratio = 1.0 / (1.0 - dk / 12.0)
                            out2 = os.path.join(work, "scene_mix_atm.m4a")
                            fl = (f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln + 0.5:.2f},afade=t=in:d=1.0,volume={db:.1f}dB[b];"
                                  + (f"[b][2:a]sidechaincompress=threshold={thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[bd];[0:a][bd]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]"
                                     if a.get("duck", True) is not False else "[0:a][b]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]"))
                            pipeline.run_ffmpeg(["-i", out, "-stream_loop", "-1", "-i", bed, "-i", voice, "-filter_complex", fl, "-map", "[o]", "-t", f"{ln:.2f}", "-c:a", "aac", "-b:a", "192k", out2])
                            out, atm_used = out2, True
                return {"ok": True, "audio": self._audio_uri(out), "start": round(ws, 1), "exact": True, "atm": atm_used, "rel": m["rel"], "duck": bool(m["duck"]), "duck_db": m["duck_db"],
                        "music_lufs": round(info["music_lufs"] + info["gain"], 1), "voice_lufs": round(info["voice_lufs"], 1)}
            finally:
                PREVIEW_LOCK.release()
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def music_pick(self):
        """Выбор файла трека (копия в библиотеку делается в music_add после ввода названия)."""
        res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                        file_types=("Музыка (*.mp3;*.wav;*.m4a;*.ogg;*.flac;*.aac)", "Все файлы (*.*)"))
        if not res:
            return {"ok": False}
        path = res[0] if isinstance(res, (list, tuple)) else str(res)
        return {"ok": True, "path": path, "name": os.path.splitext(os.path.basename(path))[0]}

    def music_add(self, path, name):
        path = str(path or "").strip().strip('"')
        if not os.path.isfile(path) or not path.lower().endswith(pipeline.MUSIC_EXT):
            return {"ok": False, "error": "Нужен аудиофайл: mp3, wav, m4a, ogg, flac."}
        try:
            dur = pipeline.audio_duration(path)
        except Exception as e:
            return {"ok": False, "error": f"Файл не читается: {str(e)[:120]}"}
        tid = uuid.uuid4().hex[:8]
        os.makedirs(pipeline.music_lib_dir(), exist_ok=True)
        dst = os.path.join(pipeline.music_lib_dir(), tid + os.path.splitext(path)[1].lower())
        shutil.copyfile(path, dst)
        cfg = load_cfg()
        lib = list(cfg.get("music_lib") or [])
        lib.append({"id": tid, "name": " ".join(str(name or "").split())[:80] or os.path.splitext(os.path.basename(path))[0], "file": dst,
                    "orig": os.path.basename(path), "dur": round(dur, 1)})
        cfg["music_lib"] = lib
        save_cfg(cfg)
        return {"ok": True, "id": tid, "lib": self._music_view()}

    def music_rename(self, tid, name):
        cfg = load_cfg()
        for t in cfg.get("music_lib") or []:
            if t.get("id") == tid:
                t["name"] = " ".join(str(name or "").split())[:80] or t.get("name")
        save_cfg(cfg)
        return self._music_view()

    def music_delete(self, tid):
        cfg = load_cfg()
        keep = []
        for t in cfg.get("music_lib") or []:
            if t.get("id") == tid:
                try:
                    os.remove(t.get("file") or "")
                except OSError:
                    pass
            else:
                keep.append(t)
        cfg["music_lib"] = keep
        save_cfg(cfg)
        return self._music_view()

    def _audio_uri(self, path):
        import base64
        with open(path, "rb") as f:
            return "data:audio/mp4;base64," + base64.b64encode(f.read()).decode()

    def music_clip(self, tid):
        """Послушать трек: из библиотеки — первые 12 секунд, сделанный под блок — целиком."""
        if str(tid or "").startswith("blk:"):
            bf = pipeline.music_block_file(tid)
            t = {"file": bf} if bf else None
        else:
            t = next((x for x in (load_cfg().get("music_lib") or []) if x.get("id") == tid), None)
        if not t or not os.path.isfile(t.get("file") or ""):
            return {"ok": False, "error": "Файл трека не найден."}
        out = os.path.join(data_dir(), "jobs", "_music_preview", "clip.m4a")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        try:
            pipeline.run_ffmpeg(["-t", "60" if str(tid or "").startswith("blk:") else "12", "-i", t["file"], "-vn", "-c:a", "aac", "-b:a", "128k", out])
            return {"ok": True, "audio": self._audio_uri(out)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def music_preview(self, ui, audio, start=None, mode="start"):
        """Послушать 15 секунд: голос вашей озвучки + музыка по текущим настройкам. mode: start | middle | at (start — секунды)."""
        audio = str(audio or "").strip().strip('"')
        m = pipeline.music_resolve(load_cfg(), ui)
        if not m:
            return {"ok": False, "error": "Добавьте хотя бы один участок с треком из библиотеки."}
        if not audio or not os.path.isfile(audio):
            return {"ok": False, "error": "Чтобы послушать с голосом, выберите файл озвучки на шаге «Озвучка и файлы». Если озвучивает программа, голос появится только при сборке."}
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "error": "Предыдущее прослушивание ещё готовится."}
        try:
            total = pipeline.audio_duration(audio)
            span = min(15.0, total)
            st = total / 2 - span / 2 if mode == "middle" else float(start or 0) if mode == "at" else 0.0
            st = max(0.0, min(st, max(0.0, total - span)))
            work = os.path.join(data_dir(), "jobs", "_music_preview")
            os.makedirs(work, exist_ok=True)
            ex, out = os.path.join(work, "voice.wav"), os.path.join(work, "mix.m4a")
            pipeline.run_ffmpeg(["-ss", f"{st:.2f}", "-t", f"{span:.2f}", "-i", audio, "-vn", "-ar", "44100", "-ac", "2", ex])
            info = pipeline.build_music_mix(ex, m["segs"], total, m["rel"], m["duck"], m["duck_db"], out, offset=st, span=span)
            return {"ok": True, "audio": self._audio_uri(out), "start": round(st, 1), "span": round(span, 1), "total": round(total, 1),
                    "voice_lufs": round(info["voice_lufs"], 1), "music_lufs": round(info["music_lufs"] + info["gain"], 1)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    def heroes_list(self):
        return self._heroes_view()

    def hero_big(self, name, size=900):
        """Портрет героя крупно — для панели героя."""
        h = next((x for x in (load_cfg().get("heroes") or []) if x.get("name") == name), None)
        f = pipeline.hero_file(h)
        return {"ok": bool(f), "img": make_thumb(f, max(200, min(2000, int(size or 900)))) if f else None}

    def heroes_add(self, text):
        """Вставили карточки из чата (HERO / DESCRIPTION / PORTRAIT): добавляем новых, у существующих обновляем описание."""
        cards = pipeline.hero_cards(text)
        if not cards:
            return {"ok": False, "error": "Не нашёл карточек. Нужны строки «HERO: ИМЯ», «DESCRIPTION: …», «PORTRAIT: …» (имя латиницей, без пробелов)."}
        cfg = load_cfg()
        cur = cfg.get("heroes") or []
        by = {h["name"]: h for h in cur}
        for c in cards:
            if c["name"] in by:
                by[c["name"]].update({"desc": c["desc"] or by[c["name"]].get("desc", ""), "portrait": c["portrait"]})
            else:
                h = {"name": c["name"], "desc": c["desc"], "portrait": c["portrait"], "file": "", "on": True}
                cur.append(h)
                by[c["name"]] = h
        cfg["heroes"] = cur
        save_cfg(cfg)
        return {"ok": True, "added": [c["name"] for c in cards], "heroes": self._heroes_view()}

    def hero_make(self, name):
        cfg = load_cfg()
        h = next((x for x in (cfg.get("heroes") or []) if x.get("name") == name), None)
        if not h:
            return {"ok": False, "error": "нет такого героя"}
        try:
            _clear_stale_stop()
            path = pipeline.hero_make_portrait(cfg, h)
        except BaseException as e:
            return {"ok": False, "error": str(e)[:600]}
        with CFG_LOCK:  # портрет рисуется долго: настройки перечитываем заново, иначе затрём чужие изменения (и портреты соседних героев)
            cfg2 = load_cfg()
            h2 = next((x for x in (cfg2.get("heroes") or []) if x.get("name") == name), None)
            if h2 is not None:
                h2["file"] = path
                save_cfg(cfg2)
        return {"ok": True, "heroes": self._heroes_view(), "model": pipeline.LAST_PORTRAIT_MODEL}

    def hero_upload(self, name):
        """Свой портрет вместо нарисованного: файл → png ≤1600 px."""
        cfg = load_cfg()
        h = next((x for x in (cfg.get("heroes") or []) if x.get("name") == name), None)
        if not h:
            return {"ok": False, "error": "нет такого героя"}
        res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                        file_types=("Картинки (*.png;*.jpg;*.jpeg;*.webp)", "Все файлы (*.*)"))
        if not res:
            return {"ok": False, "cancel": True}
        src = res[0] if isinstance(res, (list, tuple)) else str(res)
        try:
            from PIL import Image
            im = Image.open(src).convert("RGB")
            im.thumbnail((1600, 1600))
            dst = os.path.join(pipeline.hero_dir(), name + ".png")
            im.save(dst)
            h["file"] = dst
            save_cfg(cfg)
            return {"ok": True, "heroes": self._heroes_view()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def hero_set(self, name, patch):
        cfg = load_cfg()
        h = next((x for x in (cfg.get("heroes") or []) if x.get("name") == name), None)
        if not h or not isinstance(patch, dict):
            return {"ok": False}
        for k in ("on", "desc", "portrait"):
            if k in patch:
                h[k] = bool(patch[k]) if k == "on" else str(patch[k])[:2000]
        save_cfg(cfg)
        return {"ok": True, "heroes": self._heroes_view()}

    def hero_delete(self, name):
        cfg = load_cfg()
        cfg["heroes"] = [h for h in (cfg.get("heroes") or []) if h.get("name") != name]
        save_cfg(cfg)
        try:
            os.remove(os.path.join(pipeline.hero_dir(), name + ".png"))
        except OSError:
            pass
        return {"ok": True, "heroes": self._heroes_view()}

    def heroes_delete_many(self, names):
        """Удалить выбранных героев вместе с их портретами."""
        names = {str(n) for n in (names or [])}
        cfg = load_cfg()
        cfg["heroes"] = [h for h in (cfg.get("heroes") or []) if h.get("name") not in names]
        save_cfg(cfg)
        for n in names:
            try:
                os.remove(os.path.join(pipeline.hero_dir(), n + ".png"))
            except OSError:
                pass
        return {"ok": True, "heroes": self._heroes_view()}

    def fx_overlay_list(self):
        try:
            return pipeline.overlay_builtin_list()
        except Exception:
            return []

    def fx_overlay_builtin(self, fid):
        try:
            path, dur, mode, name, clean = pipeline.overlay_builtin(fid)
            return {"ok": True, "file": path, "dur": dur, "mode": mode, "name": name, "clean": clean}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def fx_preview(self, fx):
        """3 секунды кадра вашего ролика с выбранными эффектами — для окна."""
        import base64
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            p = pipeline.fx_preview(fx if isinstance(fx, dict) else {}, self._preview_images(1)[0], os.path.join(work, "fx_preview.mp4"))
            with open(p, "rb") as f:
                return {"ok": True, "video": "data:video/mp4;base64," + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    # ===== цвет и свет =====
    def color_lut_pick(self):
        """Свой грейд: выбор .cube → копия в data/luts (проверяем, что это 3D-таблица)."""
        try:
            res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=("Грейд (*.cube)", "Все файлы (*.*)"))
            if not res:
                return {"ok": False, "cancel": True}
            src = res[0] if isinstance(res, (list, tuple)) else str(res)
            path, name = pipeline.lut_prepare(src)
            return {"ok": True, "file": path, "name": name}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def color_preview(self, fx):
        """Кадр вашего ролика до и после цвета и свечения — для окна «Цвет и свет»."""
        import base64
        if not COLOR_PV_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            b, a = os.path.join(work, "color_before.jpg"), os.path.join(work, "color_after.jpg")
            pipeline.color_preview(fx if isinstance(fx, dict) else {}, self._preview_images(1)[0], b, a)

            def uri(p):
                with open(p, "rb") as f:
                    return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
            return {"ok": True, "before": uri(b), "after": uri(a)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            COLOR_PV_LOCK.release()

    # ===== звуки: библиотека, «мои звуки», подбор по сценарию =====
    def _sfx(self):
        pipeline.sfx_setup()
        return pipeline.sfx

    def sounds_library(self):
        """Встроенные звуки (по видам) и «Мои звуки» — для окна библиотеки и подбора вариантов."""
        try:
            sf = self._sfx()
            built = [{"id": i, "kind": e["kind"], "ru": e["ru"], "cat": e.get("cat", []), "dur": e.get("dur", 0), "wave": e.get("wave") or self._wave_of(sf.sound_file(i, [])), "group": self.SND_GROUP.get(e["kind"], "action")}
                     for i, e in sf.index().items()]
            cfg = load_cfg()
            user = [{**u, "ok": bool(sf.user_sound_path(u)), "wave": self._wave_of(sf.user_sound_path(u))} for u in (cfg.get("sound_lib") or [])]
            amb = [{"id": k, "ru": e.get("ru", ""), "theme": e.get("theme", ""), "group": e.get("group", "nature"), "have": bool(sf.amb_any(k)), "wave": e.get("wave") or (self._wave_of(sf.amb_any(k)) if sf.amb_any(k) else []), "dur": e.get("dur", 0), "mine": bool(e.get("user")), "video": e.get("video", ""), "made": e.get("made", 0)} for k, e in sf.amb_index().items()]
            self._wave_flush()  # новые волны — на диск одним разом
            return {"ok": True, "builtin": built, "user": user, "amb": amb, "voicer": bool(pipeline.voicer_key(cfg)), "ambflags": {k: bool(v.get("noisy")) for k, v in sf.amb_flags().items()}}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300], "builtin": [], "user": []}

    def sound_add_file(self, src=None):
        """«Мои звуки»: свой файл звука (mp3, wav, m4a…) — копируется в папку программы."""
        try:
            sf = self._sfx()
            if not src:
                res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                                file_types=("Звук (*.mp3;*.wav;*.m4a;*.aac;*.ogg;*.flac;*.opus)", "Все файлы (*.*)"))
                if not res:
                    return {"ok": False, "cancel": True}
                src = res[0] if isinstance(res, (list, tuple)) else str(res)
            u = sf.add_user_sound(src)
            cfg = load_cfg()
            lib = [x for x in (cfg.get("sound_lib") or []) if x.get("id") != u["id"]]
            lib.append(u)
            cfg["sound_lib"] = lib
            save_cfg(cfg)
            return {"ok": True, "sound": u, "user": lib}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def sound_keep(self, sid):
        """Звук, сделанный для ролика, → «Мои звуки» (для других роликов)."""
        cfg = load_cfg()
        lib = list(cfg.get("sound_lib") or [])
        for u in lib:
            if u.get("id") == sid:
                u["gen"] = False
        cfg["sound_lib"] = lib
        save_cfg(cfg)
        return {"ok": True, "user": lib}

    def sound_remove(self, sid):
        cfg = load_cfg()
        keep = []
        for u in cfg.get("sound_lib") or []:
            if u.get("id") == sid:
                try:
                    os.remove(u.get("file") or "")
                except OSError:
                    pass
            else:
                keep.append(u)
        cfg["sound_lib"] = keep
        save_cfg(cfg)
        return {"ok": True, "user": keep}

    def sounds_fix_names(self, items):
        """Названия карточек, которые когда-то записались не по-русски (фраза из сценария вместо названия): одним запросом к модели текстов.
        items — [{id, ru, sound, prompt, trigger, text}] → {id: русское название}. Имена сделанных под них звуков в библиотеке правятся тоже."""
        try:
            sf = self._sfx()
            todo = [dict(x) for x in (items or []) if isinstance(x, dict) and x.get("id") and not sf._has_ru(x.get("ru"))][:40]
            if not todo:
                return {"ok": True, "names": {}}
            old = {str(x["id"]): str(x.get("ru") or "") for x in todo}
            for x in todo:  # описание для Voicer часто собрано из того же названия: модели нужен сам смысл
                x["prompt"] = x.get("prompt") or x.get("ru") or ""
            sf.fix_ru_names(pipeline.stock_llm(load_cfg()), todo)
            names = {str(x["id"]): x["ru"] for x in todo if sf._has_ru(x.get("ru"))}
            ren = {old[i]: n for i, n in names.items() if old.get(i)}
            user = None
            if ren:
                cfg = load_cfg()
                hit = False
                for u in cfg.get("sound_lib") or []:
                    for k in ("ru", "name"):
                        if u.get(k) in ren:
                            u[k] = ren[u[k]]
                            hit = True
                if hit:
                    save_cfg(cfg)
                    user = cfg.get("sound_lib")
            return {"ok": True, "names": names, "user": user}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200], "names": {}}

    def sound_set_note(self, sid, ru):
        """Русское описание «моего» звука (для подбора по сценарию)."""
        cfg = load_cfg()
        for u in cfg.get("sound_lib") or []:
            if u.get("id") == sid:
                u["ru"] = " ".join(str(ru or "").split())[:80]
        save_cfg(cfg)
        return {"ok": True, "user": cfg.get("sound_lib") or []}

    # категории библиотеки звуков (окно «Библиотека звуков»)
    SND_GROUP = {"draw": "gfx", "mapdot": "gfx", "pop": "gfx", "scan": "gfx", "swoosh": "gfx", "tick": "gfx", "whoosh": "gfx",
                 "wind": "nature", "drip": "nature", "splash": "nature", "flap": "nature", "fire": "nature", "crack": "nature", "rumble": "nature",
                 "paper": "action", "tape": "action", "type": "action", "hit": "action", "swell": "action", "ding": "signal"}

    _WC = None  # кэш волн звуков: читается с диска один раз, дальше в памяти; на диск пишется пачкой

    def _wave_cache(self):
        if Api._WC is None:
            try:
                with open(os.path.join(data_dir(), "sounds_wave.json"), encoding="utf-8") as f:
                    Api._WC = json.load(f) or {}
            except (OSError, ValueError):
                Api._WC = {}
        return Api._WC

    def _wave_flush(self):
        """Записать кэш волн на диск (после окна «Звуки» и пачками при расчёте)."""
        c = Api._WC
        if c is None:
            return
        try:
            if len(c) > 5000:
                Api._WC = c = dict(list(c.items())[-4000:])
            tmp = os.path.join(data_dir(), "sounds_wave.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(c, f)
            os.replace(tmp, os.path.join(data_dir(), "sounds_wave.json"))
        except Exception:
            pass

    def _wave_of(self, path, n=44):
        """Волна для рисования (столбики 0…100); считается один раз на файл и кэшируется (в памяти и на диске).
        Раньше кэш перечитывался и переписывался на каждый звук и обрезался до 300 записей: с ростом библиотеки (новые звуки под каждый ролик)
        окно «Звуки» открывалось всё дольше — каждый раз волны считались заново."""
        if not path or not os.path.isfile(path):
            return []
        try:
            st = os.stat(path)
            key = f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}|{n}"
            cache = self._wave_cache()
            if key in cache:
                return cache[key]
            w = self._sfx().wave(path, n)
            cache[key] = w
            Api._wave_new = getattr(Api, "_wave_new", 0) + 1
            if Api._wave_new % 25 == 0:
                self._wave_flush()
            return w
        except Exception:
            return []

    def voice_wave(self, path, n=150):
        """Настоящая волна озвучки для шага «Озвучка» и «Проверки». Час звука читается потоком (8 кГц), результат — в кэше волн."""
        path = str(path or "").strip().strip('"')
        if not path or not os.path.isfile(path):
            return {"ok": False}
        try:
            import array
            n = max(20, min(400, int(n)))
            st = os.stat(path)
            key = f"voice|{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}|{n}"
            cache = self._wave_cache()
            if key not in cache:
                proc = subprocess.Popen([pipeline.ffmpeg_bin(), "-loglevel", "error", "-i", path, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=pipeline.NO_WINDOW)
                peaks, step = [], 8000  # пик за каждые полсекунды
                while True:
                    b = proc.stdout.read(step)
                    if len(b) < 2:
                        break
                    s = array.array("h", b[:len(b) // 2 * 2])
                    peaks.append(max(max(s), -min(s)))
                proc.wait()
                if not peaks:
                    return {"ok": False}
                k = len(peaks) / float(n)
                bars = []
                for i in range(n):
                    w = peaks[int(i * k):max(int(i * k) + 1, int((i + 1) * k))]
                    bars.append(sum(w) / len(w))
                top = max(bars) or 1.0
                cache[key] = [max(6, int(round(100 * (x / top) ** 1.3))) for x in bars]
                self._wave_flush()
            return {"ok": True, "wave": cache[key]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def sound_info(self, sid, cue=None):
        """Окно «Звук для момента»: полная волна файла, длина и границы обрезки (автоматические или заданные вручную)."""
        try:
            sf = self._sfx()
            cue = cue if isinstance(cue, dict) else {}
            src = sf.sound_file(sid, load_cfg().get("sound_lib") or [])
            if not src:
                return {"ok": False, "error": "Файл звука не найден."}
            total = sf.duration(src)
            kind = "whole" if (sid in sf.index() or sf.is_stitched(src)) else sf.effective_kind(cue.get("kind") if cue.get("kind") in ("single", "repeat", "loop", "auto") else "single", cue.get("prompt"), cue.get("ru"), int(cue.get("count") or 1))[0]
            tmp = os.path.join(data_dir(), "jobs", "_trans_preview", "sound_info.wav")
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            auto = sf.prepare(src, tmp, kind, int(cue.get("count") or 1), float(cue.get("dur") or 4.0))
            # весь звук целиком (до 45 с) для прослушивания с любого места: моно, 22 кГц, громкость выровнена
            import base64
            lis = os.path.join(data_dir(), "jobs", "_trans_preview", "sound_listen.wav")
            gain = max(-10.0, min(30.0, -3.0 - sf._peak_db(src)))
            pipeline.run_ffmpeg(["-i", src, "-t", "45", "-ac", "1", "-ar", "22050", "-af", f"volume={gain:.1f}dB", lis])
            with open(lis, "rb") as f:
                uri = "data:audio/wav;base64," + base64.b64encode(f.read()).decode()
            return {"ok": True, "dur": round(total, 3), "wave": self._wave_of(src, 110), "start": auto["start"], "end": auto["end"], "fade": auto.get("fade", 0.1), "auto": True, "uri": uri}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def sound_preview(self, sid, cue=None):
        """Звук так, как он прозвучит в ролике (после обрезки), — для кнопки ▶. Отдаётся wav в base64."""
        import base64
        try:
            sf = self._sfx()
            cue = cue if isinstance(cue, dict) else {}
            src = sf.sound_file(sid, load_cfg().get("sound_lib") or [])
            if not src:
                return {"ok": False, "error": "Файл звука не найден."}
            trim = sf._trim_of(cue.get("trim"))
            if trim:
                f = sf.prepared(src, "whole", 1, 0, trim=trim)
            elif sid in sf.index() or sf.is_stitched(src):
                f = sf.prepared(src, "whole", 1, 0)
            else:
                k0, n0 = sf.effective_kind(cue.get("kind") if cue.get("kind") in ("single", "repeat", "loop", "auto") else "single", cue.get("prompt"), cue.get("ru"), int(cue.get("count") or 1))
                f = sf.prepared(src, k0, n0, float(cue.get("dur") or 4.0))
            with open(f, "rb") as fh:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(fh.read()).decode(), "dur": round(sf.duration(f), 2)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    # ===== предпросмотр «в сцене»: кусок озвучки вокруг места + звук или фон, как будет в ролике =====
    def _locate_exact(self, audio, est, phrase, total):
        """Настоящее время фразы: режем кусок озвучки вокруг оценки, распознаём (тем же сервисом, что в ролике) и ищем фразу по таймкодам слов.
        Не вышло (нет ключа, фразы нет в куске) → None, и тогда остаётся оценка по доле текста."""
        import tempfile
        phrase = str(phrase or "").strip()
        if not phrase or not total:
            return None
        key = (os.path.abspath(audio), int(os.path.getmtime(audio)), round(est / 5.0), phrase[:80])
        cache = getattr(self, "_loc_cache", None)
        if cache is None:
            cache = self._loc_cache = {}
        if key in cache:
            return cache[key]
        sf = self._sfx()
        res = None
        try:
            cfg = load_cfg()
            _clear_stale_stop()
            engine, api, _, _ = pipeline.make_text_engine(cfg)
            base = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(base, exist_ok=True)
            for half in (90.0, 270.0):
                ws = max(0.0, est - half)
                ln = min(total - ws, 2 * half)
                if ln < 5:
                    break
                jd = tempfile.mkdtemp(dir=base)
                part = os.path.join(jd, "part.mp3")
                pipeline.run_ffmpeg(["-ss", f"{ws:.2f}", "-t", f"{ln:.2f}", "-i", audio, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", part])
                tr = pipeline.transcribe(engine, api, part, jd, lambda *a, **k: None, ln)
                words = [dict(w, start=float(w["start"]) + ws, end=float(w["end"]) + ws) for w in (tr.get("words") or [])]
                loc = pipeline.locate_phrase(words, phrase)
                if loc:
                    res = float(loc[0])
                    break
                if ws <= 0 and ws + ln >= total - 0.5:
                    break
        except (Exception, SystemExit):  # нет ключа распознавания (SystemExit) или сервис не ответил — остаётся оценка по доле текста
            res = None
        cache[key] = res
        return res

    def _scene_voice(self, audio, pos, before, length, phrase=None, tag=""):
        """Кусок озвучки → (wav-путь, начало окна, момент места внутри окна, длина, точно ли место). Место — по доле текста (примерное), а если есть
        фраза и распознавание доступно — по настоящим таймкодам слов."""
        audio = str(audio or "").strip().strip('"')
        if not audio or not os.path.isfile(audio):
            raise ValueError("Для предпросмотра «в сцене» нужна озвучка (mp3): выберите её на шаге «Озвучка и файлы».")
        total = pipeline.audio_duration(audio)
        t = max(0.0, min(total, float(pos if pos is not None else 0.5) * total))
        exact = False
        real = self._locate_exact(audio, t, phrase, total) if phrase else None
        if real is not None:
            t, exact = max(0.0, min(total, real)), True
        ws = max(0.0, min(t - before, max(0.0, total - length)))
        out = os.path.join(data_dir(), "jobs", "_trans_preview", f"scene_voice{tag}.wav")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        pipeline.run_ffmpeg(["-ss", f"{ws:.2f}", "-t", f"{length:.2f}", "-i", audio, "-ac", "2", "-ar", "44100", out])
        return out, ws, t - ws, min(length, total - ws), exact

    def sound_scene_preview(self, cue, audio):
        """Звук карточки вместе с озвучкой вокруг этого места: громкость, обрезка и тип — как при сборке."""
        import base64
        try:
            sf = self._sfx()
            cue = cue if isinstance(cue, dict) else {}
            src = sf.sound_file(cue.get("sound") or "", load_cfg().get("sound_lib") or [])
            if not src:
                return {"ok": False, "error": "У этого момента ещё нет звука."}
            voice, ws, at, ln, exact = self._scene_voice(audio, cue.get("pos"), 5.0, 15.0, cue.get("trigger") or cue.get("text"))
            trim = sf._trim_of(cue.get("trim"))
            if trim:
                f = sf.prepared(src, "whole", 1, 0, trim=trim)
            elif cue.get("sound") in sf.index() or sf.is_stitched(src):
                f = sf.prepared(src, "whole", 1, 0)
            else:
                k0, n0 = sf.effective_kind(cue.get("kind") if cue.get("kind") in ("single", "repeat", "loop", "auto") else "single", cue.get("prompt"), cue.get("ru"), int(cue.get("count") or 1))
                f = sf.prepared(src, k0, n0, float(cue.get("dur") or 4.0))
            ms = int(round(max(0.0, at - 0.05) * 1000))
            vlu = self._voice_lufs(audio)
            db = sf.vol_to_db(cue.get("vol", 55)) + sf.voice_corr_db(vlu)
            thr = sf.sc_threshold(vlu)
            out = os.path.join(data_dir(), "jobs", "_trans_preview", "scene_sound.wav")
            kind0 = cue.get("kind") if cue.get("kind") in ("single", "repeat", "loop") else (cue.get("etype") or "single")
            if kind0 == "auto":
                kind0 = sf.effective_kind("auto", cue.get("prompt"), cue.get("ru"), int(cue.get("count") or 1))[0]
            if kind0 == "loop":  # как в ролике: протяжённый звук прижимается, пока говорит диктор
                ratio = 1.0 / (1.0 - sf.cue_duck(cue, src) / 12.0)
                fl = (f"[1:a]aresample=44100,aformat=channel_layouts=stereo,adelay={ms}|{ms},volume={db:.1f}dB[s];[0:a]asplit=2[v][sc];"
                      f"[s][sc]sidechaincompress=threshold={thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[sd];[v][sd]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]")
            else:
                fl = f"[1:a]aresample=44100,aformat=channel_layouts=stereo,adelay={ms}|{ms},volume={db:.1f}dB[s];[0:a][s]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]"
            pipeline.run_ffmpeg(["-i", voice, "-i", f, "-filter_complex", fl, "-map", "[o]", "-ar", "44100", out])
            with open(out, "rb") as fh:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(fh.read()).decode(), "start": round(ws, 1), "at": round(at, 1), "exact": exact}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def _voice_lufs(self, audio):
        """Громкость вашей озвучки (LUFS по первым 10 минутам), кэш на файл: звуки и фон подстраиваются под неё так же, как при сборке ролика."""
        audio = str(audio or "").strip().strip('"')
        cache = getattr(self, "_vlu_cache", None)
        if cache is None:
            cache = self._vlu_cache = {}
        try:
            key = (os.path.abspath(audio), int(os.path.getmtime(audio)))
        except OSError:
            return None
        if key not in cache:
            try:
                v = pipeline._lufs(audio, 600)
                cache[key] = None if v <= -69 else v
            except Exception:
                cache[key] = None
        return cache[key]

    def _cue_layer(self, sf, c, user_lib):
        """Готовый к наложению файл звука карточки и его тип (single / repeat / loop) — как при сборке; None, если звука нет."""
        src = sf.sound_file(c.get("sound") or "", user_lib)
        if not src:
            return None
        trim = sf._trim_of(c.get("trim"))
        kind = c.get("kind") if c.get("kind") in ("single", "repeat", "loop", "auto") else "single"
        k0, n0 = sf.effective_kind(kind, c.get("prompt"), c.get("ru"), int(c.get("count") or 1))
        if trim:
            f = sf.prepared(src, "whole", 1, 0, trim=trim)
        elif c.get("sound") in sf.index() or sf.is_stitched(src):
            f = sf.prepared(src, "whole", 1, 0)
        else:
            f = sf.prepared(src, k0, n0, float(c.get("dur") or 4.0))
        return f, k0, src

    def mix_scene_preview(self, snd, mus, audio, pos, phrase=""):
        """«Послушать итог»: ~18 секунд вашей озвучки вокруг места со ВСЕМИ слоями вместе: звуки по сюжету, фон атмосферы и музыка — с теми же уровнями и приглушением, что при сборке."""
        import base64
        try:
            sf = self._sfx()
            cfg = load_cfg()
            user_lib = cfg.get("sound_lib") or []
            st = sf.settings(snd if isinstance(snd, dict) else {})
            voice, ws, at, ln, exact = self._scene_voice(audio, pos, 6.0, 18.0, phrase or None)
            audio = str(audio).strip().strip('"')
            total = pipeline.audio_duration(audio)
            t_c = ws + at
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            base, used, layers = voice, [], []
            m = pipeline.music_resolve(cfg, mus) if isinstance(mus, dict) and mus.get("on") else None
            if m:
                mo = os.path.join(work, "mix_music.m4a")
                pipeline.build_music_mix(voice, m["segs"], total, m["rel"], m["duck"], m["duck_db"], mo, offset=ws, span=ln)
                base = mo
                used.append("музыка")
            if st["on"]:
                n_s = 0
                for c in st["cues"]:
                    if not c["on"] or not c["sound"] or c.get("pos") is None:
                        continue
                    est = float(c["pos"]) * total
                    if abs(est - t_c) > 90:
                        continue
                    real = self._locate_exact(audio, est, c.get("trigger") or c.get("text"), total)
                    t = real if real is not None else est
                    if t < ws - 0.5 or t > ws + ln - 0.3:
                        continue
                    got = self._cue_layer(sf, c, user_lib)
                    if not got:
                        continue
                    layers.append({"file": got[0], "t0": max(0.0, t - ws - 0.05), "db": sf.vol_to_db(c["vol"]), "sc": got[1] == "loop", "duck": sf.cue_duck(c, got[2]), "loop": False})
                    n_s += 1
                if n_s:
                    used.append("звук" if n_s == 1 else f"звуки ×{n_s}")
                a = st["atm"]
                if a["on"]:
                    segs = sorted([x for x in a["segs"] if x.get("pos") is not None], key=lambda x: x["pos"])
                    cur = None
                    for x in segs:
                        if x["pos"] * total <= t_c + 0.5:
                            cur = x
                    if cur and cur["on"] and cur["kind"]:
                        bed = sf.amb_any(cur["kind"])
                        if bed and cur.get("trim"):
                            bed = sf.amb_trim(bed, cur["trim"][0], cur["trim"][1])
                        if bed:
                            vexpr = ""
                            if m and m.get("atm", "low") != "keep":  # на блоках музыки фон выключается или едва слышен
                                vexpr = sf.atm_music_expr([(float(sg["a"]) * total - ws, float(sg["b"]) * total - ws) for sg in m["segs"]], sf.ATM_UNDER_MUSIC.get(m.get("atm", "low"), 0.08))
                            layers.append({"file": bed, "t0": 0.0, "db": sf.atm_gain_db(cur["vol"] if cur.get("vol") is not None else a["vol"], cur["kind"]),
                                           "sc": bool(a["duck"]), "duck": a["duck_db"], "loop": True, "vexpr": vexpr})
                            used.append("фон")
            vlu = self._voice_lufs(audio)
            for L in layers:
                L["db"] = L["db"] + sf.voice_corr_db(vlu)
            thr = sf.sc_threshold(vlu)
            if not layers and not m:
                return {"ok": False, "error": "Здесь нет других слоёв: включите звук, фон или музыку на этом месте."}
            out = os.path.join(work, "mix_all.wav")
            if not layers:
                pipeline.run_ffmpeg(["-i", base, "-ar", "44100", "-ac", "2", "-t", f"{ln:.2f}", out])
            else:
                args, fl, plain, scs, idx = ["-i", base, "-i", voice], [], [], [], 2
                for L in layers:
                    args += (["-stream_loop", "-1", "-t", f"{ln + 0.5:.2f}"] if L["loop"] else []) + ["-i", L["file"]]
                    ms = int(round(L["t0"] * 1000))
                    fade = ",afade=t=in:d=1.0" if L["loop"] else ""
                    fl.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo{fade},adelay={ms}|{ms},volume={L['db']:.1f}dB" + (f",volume='{L['vexpr']}':eval=frame" if L.get("vexpr") else "") + f"[l{idx}]")
                    (scs if L["sc"] else plain).append((idx, L))
                    idx += 1
                outs = [f"[l{i}]" for i, _ in plain]
                if scs:
                    fl.append(f"[1:a]aresample=44100,aformat=channel_layouts=stereo,asplit={len(scs)}" + "".join(f"[v{j}]" for j in range(len(scs))))
                    for j, (i, L) in enumerate(scs):
                        dk = max(3.0, min(10.5, float(L["duck"] or 6.0)))
                        fl.append(f"[l{i}][v{j}]sidechaincompress=threshold={thr:.4f}:ratio={1.0 / (1.0 - dk / 12.0):.2f}:attack=100:release=2000:makeup=1:detection=rms[d{i}]")
                        outs.append(f"[d{i}]")
                fl.append(f"[0:a]aresample=44100,aformat=channel_layouts=stereo[b0];[b0]{''.join(outs)}amix=inputs={len(outs) + 1}:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]")
                pipeline.run_ffmpeg([*args, "-filter_complex", ";".join(fl), "-map", "[o]", "-t", f"{ln:.2f}", "-ar", "44100", out])
            with open(out, "rb") as fh:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(fh.read()).decode(), "exact": (exact if phrase else True), "used": used, "start": round(ws, 1)}  # без фразы (блок музыки) место берётся по доле, как у музыки в ролике: предупреждать «примерное» не о чем
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    # ===== плеер «в сцене»: дорожки слоёв, кэш на диске, «Подготовить всё» =====
    def _live_dir(self):
        d = os.path.join(data_dir(), "live_cache")
        os.makedirs(d, exist_ok=True)
        return d

    def _live_key(self, st, m, audio, pos, phrase, before, length, whole=False):
        """Ключ кэша: что звучит в этом месте (какие файлы и где), без громкостей — громкость плеер применяет на ходу."""
        import hashlib
        audio = str(audio or "").strip().strip('"')
        try:
            ka = (os.path.abspath(audio), int(os.path.getmtime(audio)), os.path.getsize(audio))
        except OSError:
            ka = (audio,)
        cues = sorted([(c["id"], c["sound"], c.get("kind"), c.get("etype"), c.get("count"), round(float(c.get("dur") or 0), 1), tuple(c["trim"]) if c.get("trim") else None,
                        bool(c["on"]), c.get("pos"), c.get("trigger")) for c in st["cues"]], key=str)
        a = st["atm"]
        atm = (bool(a["on"]), bool(a["duck"]), a.get("duck_db"), sorted((x["id"], x["kind"], tuple(x["trim"]) if x.get("trim") else None, bool(x["on"]), x.get("pos")) for x in a["segs"]))
        mus = None
        if m:
            mus = (m.get("atm"), bool(m["duck"]), round(float(m["duck_db"]), 1), [(x["file"], round(x["a"], 4), round(x["b"], 4), bool(x["loop"])) for x in m["segs"]])
        raw = repr((ka, round(float(pos if pos is not None else 0.5), 5), str(phrase or ""), float(before), float(length), bool(st["on"]), cues, atm, mus, "v4") + (("whole1",) if whole else ()))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]

    def _live_prune(self, keep_mb=600):
        try:
            d = self._live_dir()
            items = []
            for n in os.listdir(d):
                p = os.path.join(d, n)
                if os.path.isdir(p) and not n.endswith(".tmp"):
                    sz = sum(os.path.getsize(os.path.join(p, f)) for f in os.listdir(p))
                    items.append((os.path.getmtime(p), sz, p))
            items.sort(reverse=True)
            tot = 0
            for mt, sz, p in items:
                tot += sz
                if tot > keep_mb * 1024 * 1024:
                    shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass

    def _live_build(self, snd, mus, audio, pos, phrase, before, length, work, whole=False):
        """Собирает дорожки места в папку work: голос и каждый слой отдельным файлом, с громкостью и прижатием как в ролике. → meta.
        whole — блок музыки целиком (минуты): все участки фона и звуки внутри, дорожки сжаты в m4a и обрезаны до своего места (t0)."""
        sf = self._sfx()
        cfg = load_cfg()
        user_lib = cfg.get("sound_lib") or []
        st = sf.settings(snd if isinstance(snd, dict) else {})
        tag = os.path.basename(work.rstrip("/\\"))[:10]
        voice, ws, at, ln, exact = self._scene_voice(audio, pos, float(before), float(length), phrase or None, tag)
        audio = str(audio).strip().strip('"')
        total = pipeline.audio_duration(audio)
        t_c = ws + at
        os.makedirs(work, exist_ok=True)
        vlu = self._voice_lufs(audio)
        thr = sf.sc_threshold(vlu)
        vo = os.path.join(work, "voice.wav")
        pipeline.run_ffmpeg(["-i", voice, "-t", f"{ln:.3f}", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", vo])
        stems = []
        m = pipeline.music_resolve(cfg, mus) if isinstance(mus, dict) and mus.get("on") else None
        if m:
            for x in pipeline.build_music_stems(voice, m["segs"], total, m["rel"], m["duck"], m["duck_db"], os.path.join(work, "mus"), offset=ws, span=ln, voice_lufs=None):
                stems.append({"id": f"mus:{x['block']}", "kind": "mus", "block": x["block"], "file": os.path.relpath(x["file"], work), "bake": round(float(x["gain"]) + float(x["rel"]), 2)})
        def pack(fn, cut=None):  # длинный кусок: сжать и оставить только место, где слой звучит
            src, o = os.path.join(work, fn), os.path.splitext(fn)[0] + ".m4a"
            pipeline.run_ffmpeg((["-ss", f"{cut[0]:.3f}"] if cut else []) + ["-i", src] + (["-t", f"{cut[1] - cut[0]:.3f}"] if cut else [])
                                + ["-ar", "24000", "-ac", "1" if ln > 420 or fn == "voice.wav" else "2", "-c:a", "aac", "-b:a", "96k", os.path.join(work, o)])
            os.remove(src)
            return o
        def layer(L, name):
            ms = int(round(L["t0"] * 1000))
            args = ["-i", voice] + (["-stream_loop", "-1", "-t", f"{ln + 0.5:.2f}"] if L["loop"] else []) + ["-i", L["file"]]
            fade = ",afade=t=in:d=1.0" if L["loop"] else ""
            fl = (f"[1:a]aresample=44100,aformat=channel_layouts=stereo{fade},adelay={ms}|{ms},apad,atrim=0:{ln:.3f},volume={L['db'] + sf.voice_corr_db(vlu):.1f}dB"
                  + (f",volume='{L['vexpr']}':eval=frame" if L.get("vexpr") else "") + "[l]")
            if L["sc"]:
                dk = max(3.0, min(10.5, float(L["duck"] or 6.0)))
                fl += f";[0:a]aresample=44100,aformat=channel_layouts=stereo[v];[l][v]sidechaincompress=threshold={thr:.4f}:ratio={1.0 / (1.0 - dk / 12.0):.2f}:attack=100:release=2000:makeup=1:detection=rms[o]"
            else:
                fl += ";[l]anull[o]"
            o = os.path.join(work, name + ".wav")
            pipeline.run_ffmpeg([*args, "-filter_complex", fl, "-map", "[o]", "-t", f"{ln:.3f}", "-ar", "24000", "-ac", "2", "-c:a", "pcm_s16le", o])
            return os.path.basename(o)
        if st["on"]:
            for c in st["cues"]:
                if not c["on"] or not c["sound"] or c.get("pos") is None:
                    continue
                est = float(c["pos"]) * total
                if (est < ws - 45 or est > ws + ln + 45) if whole else abs(est - t_c) > 90:
                    continue
                real = self._locate_exact(audio, est, c.get("trigger") or c.get("text"), total)
                t = real if real is not None else est
                if t < ws - 0.5 or t > ws + ln - 0.3:
                    continue
                got = self._cue_layer(sf, c, user_lib)
                if not got:
                    continue
                fn = layer({"file": got[0], "t0": max(0.0, t - ws - 0.05), "db": sf.vol_to_db(c["vol"]), "sc": got[1] == "loop", "duck": sf.cue_duck(c, got[2]), "loop": False}, "snd_" + re.sub(r"[^A-Za-z0-9_]", "_", c["id"]))
                stems.append({"id": "snd:" + c["id"], "kind": "snd", "cue": c["id"], "at": round(t - ws, 2), "file": fn, "bake": c["vol"]})
                if whole:
                    c0 = max(0.0, t - ws - 0.05)
                    c1 = max(c0 + 0.5, min(ln, c0 + pipeline.audio_duration(got[0]) + 0.3))
                    stems[-1].update(cut=(c0, c1), t0=round(c0, 3))
            a = st["atm"]
            if a["on"]:
                segs = sorted([x for x in a["segs"] if x.get("pos") is not None], key=lambda x: x["pos"])
                cur = None
                for x in segs:
                    if x["pos"] * total <= t_c + 0.5:
                        cur = x
                if cur is None and segs and segs[0]["pos"] * total <= t_c + 6.0:
                    cur = segs[0]  # первое место ролика: фраза найдена чуть раньше оценки начала участка
                spans = [(cur, None)] if cur else []
                if whole:  # все участки фона внутри блока, каждый на своём месте
                    spans = []
                    for k, x in enumerate(segs):
                        t0, t1 = max(0.0, x["pos"] * total - ws), min(ln, (segs[k + 1]["pos"] * total if k + 1 < len(segs) else total) - ws)
                        if t1 - t0 > 1:
                            spans.append((x, (t0, t1)))
                for cur, cut in spans:
                    if not (cur["on"] and cur["kind"]):
                        continue
                    bed = sf.amb_any(cur["kind"])
                    if bed and cur.get("trim"):
                        bed = sf.amb_trim(bed, cur["trim"][0], cur["trim"][1])
                    if bed:
                        vexpr = ""
                        if m and m.get("atm", "low") != "keep":
                            vexpr = sf.atm_music_expr([(float(sg["a"]) * total - ws, float(sg["b"]) * total - ws) for sg in m["segs"]], sf.ATM_UNDER_MUSIC.get(m.get("atm", "low"), 0.08))
                        vv = cur["vol"] if cur.get("vol") is not None else a["vol"]
                        fn = layer({"file": bed, "t0": 0.0, "db": sf.atm_gain_db(vv, cur["kind"]), "sc": bool(a["duck"]), "duck": a["duck_db"], "loop": True, "vexpr": vexpr}, "atm" + ("_" + re.sub(r"[^A-Za-z0-9_]", "_", str(cur["id"])) if cut else ""))
                        stems.append({"id": "atm:" + cur["id"], "kind": "atm", "seg": cur["id"], "file": fn, "bake": vv})
                        if cut:
                            stems[-1].update(cut=cut, t0=round(cut[0], 3))
        if whole:  # сжимаем все дорожки сразу, параллельно
            import concurrent.futures as cf
            with cf.ThreadPoolExecutor(max_workers=4) as ex:
                fv, fs = ex.submit(pack, "voice.wav"), [ex.submit(pack, x["file"], x.pop("cut", None)) for x in stems]
                fv.result()
                for x, fu in zip(stems, fs):
                    x["file"] = fu.result()
            md = os.path.join(work, "mus")
            for n in (os.listdir(md) if os.path.isdir(md) else []):
                if not n.endswith(".m4a"):
                    try:
                        os.remove(os.path.join(md, n))
                    except OSError:
                        pass
        return {"voice": "voice.m4a" if whole else "voice.wav", "stems": stems, "start": round(ws, 2), "len": round(ln, 2), "at": round(at, 2), "exact": bool(exact if phrase else True)}

    def _live_cached(self, snd, mus, audio, pos, phrase="", before=6.0, length=18.0, whole=False):
        """Дорожки места: из кэша на диске или собрать (и положить в кэш). → {ok, voice, stems(uri), bake, start, len, at, exact, cached}."""
        import base64
        sf = self._sfx()
        cfg = load_cfg()
        st = sf.settings(snd if isinstance(snd, dict) else {})
        m = pipeline.music_resolve(cfg, mus) if isinstance(mus, dict) and mus.get("on") else None
        key = self._live_key(st, m, audio, pos, phrase, before, length, whole)
        d = os.path.join(self._live_dir(), key)
        mp = os.path.join(d, "meta.json")
        cached = os.path.isfile(mp)
        if not cached:
            tmp = d + ".tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            meta = self._live_build(snd, mus, audio, pos, phrase, before, length, tmp, whole)
            if not meta["stems"]:
                shutil.rmtree(tmp, ignore_errors=True)
                return {"ok": False, "error": "Здесь нет других слоёв: включите звук, фон или музыку на этом месте."}
            with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False)
            shutil.rmtree(d, ignore_errors=True)
            os.replace(tmp, d)
            self._live_prune()
        try:
            os.utime(d, None)
        except OSError:
            pass
        with open(mp, encoding="utf-8") as f:
            meta = json.load(f)
        uri = lambda fn: ("data:audio/mp4;base64," if fn.endswith(".m4a") else "data:audio/wav;base64,") + base64.b64encode(open(os.path.join(d, fn), "rb").read()).decode()
        stems = [dict({k: v for k, v in x.items() if k != "file"}, uri=uri(x["file"])) for x in meta["stems"]]
        return {"ok": True, "voice": uri(meta["voice"]), "stems": stems, "start": meta["start"], "len": meta["len"], "at": meta["at"], "exact": meta["exact"], "cached": cached, **self._live_map(m, audio, meta)}

    def _live_map(self, m, audio, meta):
        """Где в этом куске звучит музыка — по тому же плану, по которому она сведена: [[начало, конец, вход, уход, номер блока]], секунды от начала куска."""
        if not m:
            return {}
        try:
            total, ln = pipeline.audio_duration(str(audio).strip().strip('"')), float(meta["len"])
            out = []
            for (_f, st, en, _l, fi, fo, _g, ui) in pipeline.music_plan(m["segs"], total, float(meta["start"]), ln, with_idx=True):
                a = max(0.0, st)
                out.append([round(a, 2), round(min(ln, en), 2), round(min(fi, (en - a) / 2), 2), round(min(fo, (en - a) / 2), 2), ui])
            return {"mus": out, "total": round(total, 3)}
        except Exception:
            return {}

    def live_scene(self, snd, mus, audio, pos, phrase="", before=6.0, length=18.0, whole=False):
        """Плеер «в сцене» с ползунками: кусок озвучки и КАЖДЫЙ слой отдельной дорожкой (музыка по блокам, фон, звуки) — с той же громкостью
        и прижатием под голос, что в ролике. Готовые места берутся из кэша на диске («Подготовить всё» собирает их заранее)."""
        try:
            if not PREVIEW_LOCK.acquire(blocking=False):
                return {"ok": False, "error": "Предыдущее прослушивание ещё готовится."}
            try:
                return self._live_cached(snd, mus, audio, pos, phrase or "", float(before), min(900.0, float(length)), bool(whole))
            finally:
                PREVIEW_LOCK.release()
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    # ----- «Подготовить всё»: очередь в фоне -----
    def prep_start(self, req):
        """req: {snd, mus, audio, video, atm: [kind], cues: [cue], mus_own: [{i, mood, from_text}], moods: [track id], scenes: [{type, id, pos, phrase, before, label}]}"""
        import copy
        try:
            with PREP_LOCK:
                if PREP["run"]:
                    return {"ok": False, "error": "Подготовка уже идёт."}
                req = copy.deepcopy(req) if isinstance(req, dict) else {}
                cfg = load_cfg()
                if (req.get("cues") or req.get("mus_own") or req.get("atm") or req.get("moods")) and not pipeline.voicer_key(cfg):
                    return {"ok": False, "error": "Нужен ключ Voicer (Настройки): без него фоны, звуки и музыку не сделать."}
                PREP.update({"id": PREP["id"] + 1, "run": True, "cancel": False, "items": [], "res": {"snd": {}, "mus": {}, "alt": {}}, "t0": time.time(), "t1": 0})
                threading.Thread(target=self._prep_run, args=(req, PREP["id"]), daemon=True).start()
            return {"ok": True, "id": PREP["id"]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def prep_cancel(self):
        PREP["cancel"] = True
        return {"ok": True}

    def prep_status(self):
        with PREP_LOCK:
            items = [dict(x) for x in PREP["items"]]
            done = sum(1 for x in items if x["st"] in ("ok", "bad", "skip"))
            el = (PREP["t1"] or time.time()) - (PREP["t0"] or time.time())
            eta = int(el / done * (len(items) - done)) if (PREP["run"] and done >= 2 and len(items) > done) else None
            out = {"id": PREP["id"], "run": PREP["run"], "items": items, "done": done, "total": len(items), "eta": eta, "cancel": PREP["cancel"], "elapsed": int(el)}
            if not PREP["run"]:
                out["res"] = PREP["res"]
            return out

    def _prep_run(self, req, rid):
        import concurrent.futures as cf
        cfg = load_cfg()
        sf = self._sfx()
        snd, mus, audio, video = req.get("snd") or {}, req.get("mus"), req.get("audio") or "", " ".join(str(req.get("video") or "").split())[:60]
        def add(g, key, label):
            it = {"g": g, "k": key, "l": label, "st": "wait", "n": ""}
            with PREP_LOCK:
                PREP["items"].append(it)
            return it
        def setst(it, st, n=""):
            with PREP_LOCK:
                it["st"], it["n"] = st, n
        def guarded(it, fn, tries=3):
            if PREP["cancel"]:
                setst(it, "skip", "отменено"); return None
            setst(it, "run")
            last = ""
            for t in range(tries):
                if PREP["cancel"]:
                    setst(it, "skip", "отменено"); return None
                try:
                    r = fn()
                    setst(it, "ok"); return r
                except Exception as e:
                    last = str(e)[:140]
                    if not any(w in last for w in ("502", "Не удалось сгенерировать", "занят", "не ответил")) or t == tries - 1:
                        break
                    time.sleep(3 + 3 * t)
            setst(it, "bad", last or "ошибка"); return None
        try:
            _clear_stale_stop()
            jobs = []
            for kind in req.get("atm") or []:
                it = add("atm", "atm:" + kind, (sf.amb_index().get(kind) or {}).get("ru") or kind)
                jobs.append((it, (lambda k=kind: pipeline.gen_ambience(cfg, k)), None))
            for c in req.get("cues") or []:
                it = add("snd", "snd:" + str(c.get("id")), c.get("ru") or "Звук")
                def mk(c=c):
                    return self.sounds_generate(c, 3, str(int(time.time() * 1000)), video)
                jobs.append((it, mk, ("snd", str(c.get("id")))))
            import hashlib as _hl
            def cached_blk(o):  # свой трек блока уже сделан раньше (тот же блок, то же настроение, тот же номер варианта)
                hint = " ".join(str(o.get("from_text") or "").split())[:160]
                bid = _hl.md5(f"{o.get('mood') or 'calm'}|{hint}|{str(o.get('nonce') or '0')}".encode("utf-8")).hexdigest()[:10]
                f = os.path.join(pipeline.music_gen_dir(), f"blk_{bid}.wav")
                return os.path.isfile(f) and os.path.getsize(f) > 10000
            quick = []  # уже готовое: проверяем сразу и в очередь за медленными фонами не ставим
            for o in req.get("mus_own") or []:
                it = add("mus", "mus:" + str(o.get("i")), "Блок " + str(int(o.get("i")) + 1) + " · свой трек")
                def mk(o=o):
                    r = self.music_block_make({"mood": o.get("mood"), "from_text": o.get("from_text") or ""}, str(o.get("nonce") or "0"))
                    if not r.get("ok"):
                        raise RuntimeError(r.get("error") or "Voicer не сделал трек")
                    return dict(r, a=o.get("a"), b=o.get("b"), i=o.get("i"))
                (quick if cached_blk(o) else jobs).append((it, mk, ("mus", str(o.get("i")))))
            for tid in req.get("moods") or []:
                md, vn = pipeline.mood_id_parts(tid)
                it = add("mus", "mood:" + tid, "Общий трек: " + (pipeline.MOODS.get(md) or (md,))[0].lower() + (f", {vn + 1}-й" if vn else ""))
                f = pipeline.mood_track_file(*pipeline.mood_id_parts(tid))
                if os.path.isfile(f) and os.path.getsize(f) > 10000:
                    setst(it, "ok", "уже есть")
                    continue
                jobs.append((it, (lambda t=tid: pipeline.gen_music_mood(cfg, t)), None))
            for it, fn, slot in quick:
                r = guarded(it, fn)
                if slot and r is not None:
                    PREP["res"][slot[0]][slot[1]] = r
                    setst(it, "ok", "уже есть")
            alts = [(add("mus", "musx:" + str(o.get("i")), "Блок " + str(int(o.get("i")) + 1) + " · второй кусок"), o) for o in req.get("mus_alt") or []]
            for sc in req.get("scenes") or []:
                add("pre", "pre:" + str(sc.get("type")) + ":" + str(sc.get("id")), sc.get("label") or "Место")
            # 1) создание: по 3 запроса к Voicer сразу (больше он не держит: на 6 отдаёт ошибки)
            with cf.ThreadPoolExecutor(max_workers=3) as ex:
                futs = []
                for it, fn, slot in jobs:
                    futs.append((slot, ex.submit(guarded, it, fn)))
                for slot, fu in futs:
                    r = fu.result()
                    if slot and r is not None:
                        PREP["res"][slot[0]][slot[1]] = r
            # вторые куски длинных блоков «как в кино»: после основных, теми же инструментами
            def mk_alt(it, o):
                i = str(o.get("i"))
                like = str(o.get("like") or (PREP["res"]["mus"].get(i) or {}).get("id") or "")
                if not like:
                    setst(it, "skip", "нет основного трека")
                    return
                def run():
                    r = self.music_block_make({"mood": o.get("mood"), "from_text": o.get("from_text") or "", "like": like}, "alt|" + like)
                    if not r.get("ok"):
                        raise RuntimeError(r.get("error") or "Voicer не сделал трек")
                    return dict(r, a=o.get("a"), b=o.get("b"), i=o.get("i"), like=like)
                r = guarded(it, run)
                if r is not None:
                    PREP["res"]["alt"][i] = r
            with cf.ThreadPoolExecutor(max_workers=3) as ex:
                list(ex.map(lambda p: mk_alt(*p), alts))
            # 2) подставляем сделанное и собираем «в сцене» заранее
            for cid, r in PREP["res"]["snd"].items():
                if isinstance(r, dict) and r.get("ok") and r.get("best"):
                    for c in snd.get("cues") or []:
                        if str(c.get("id")) == cid and not c.get("sound"):
                            c["sound"] = r["best"]
            if isinstance(mus, dict):
                for i, r in PREP["res"]["mus"].items():
                    try:
                        mus["segs"][int(i)]["track"] = r["id"]
                    except Exception:
                        pass
                for i, r in PREP["res"]["alt"].items():
                    try:
                        mus["segs"][int(i)]["alt"] = r["id"]
                    except Exception:
                        pass
            scene_items = [x for x in PREP["items"] if x["g"] == "pre"]
            def scene(it, sc):
                def run():
                    r = self._live_cached(snd, mus, audio, sc.get("pos"), sc.get("phrase") or "", float(sc.get("before") or 4), 18.0)
                    if not r.get("ok"):
                        raise RuntimeError(r.get("error") or "не вышло")
                    return True
                return guarded(it, run, 2)
            with cf.ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(lambda p: scene(*p), zip(scene_items, req.get("scenes") or [])))
            self._live_prune()
        except Exception as e:
            with PREP_LOCK:
                PREP["items"].append({"g": "pre", "k": "err", "l": "Подготовка остановилась", "st": "bad", "n": str(e)[:160]})
        finally:
            with PREP_LOCK:
                if PREP["id"] == rid:
                    PREP["run"] = False
                    PREP["t1"] = time.time()

    def levels_auto(self, snd, audio=""):
        """Авто-поправка громкости: для каждого участка фона — запись (разброс, частоты), голос в этом месте, акцент сцены; для звука — запись.
        → {"atm": {id: {auto, why}}, "cues": {id: {auto, why}}}. Замеры кэшируются по файлу."""
        try:
            sf = self._sfx()
            st = sf.settings(snd if isinstance(snd, dict) else {})
            cfg = load_cfg()
            audio = str(audio or "").strip().strip('"')
            have_audio = bool(audio and os.path.isfile(audio))
            total = pipeline.audio_duration(audio) if have_audio else 0
            vg = self._voice_lufs(audio) if have_audio else None
            fmt = lambda x: ("+" if x > 0 else "−" if x < 0 else "") + f"{abs(x):.1f}".replace(".", ",")
            res = {"atm": {}, "cues": {}}
            segs = sorted([x for x in st["atm"]["segs"] if x.get("pos") is not None], key=lambda x: x["pos"])
            for k, x in enumerate(segs):
                if not x["kind"]:
                    continue
                bed = sf.amb_any(x["kind"])
                if bed and x.get("trim"):
                    bed = sf.amb_trim(bed, x["trim"][0], x["trim"][1])
                rec = sf.amb_rec_db(bed) if bed else 0.0
                vterm = 0.0
                if have_audio and vg is not None and total:
                    a = x["pos"] * total
                    b = (segs[k + 1]["pos"] * total) if k + 1 < len(segs) else total
                    mid, span = (a + b) / 2, min(90.0, max(10.0, b - a))
                    try:
                        r = subprocess.run([pipeline.ffmpeg_bin("ffmpeg"), "-nostats", "-ss", f"{max(0.0, mid - span / 2):.1f}", "-t", f"{span:.1f}", "-i", audio, "-af", "ebur128", "-f", "null", "-"],
                                           capture_output=True, text=True, timeout=120, creationflags=pipeline.NO_WINDOW)
                        I = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", r.stderr or "")
                        if I and float(I[-1]) > -60:
                            vterm = max(-3.0, min(3.0, float(I[-1]) - vg))
                    except Exception:
                        pass
                sc = sf.SCENE_DB * int(x.get("scene") or 0)
                auto = round(max(-6.0, min(6.0, rec + vterm + sc)), 1)
                why = [f"запись {fmt(rec)}"] + ([f"голос здесь {fmt(round(vterm, 1))}"] if abs(vterm) >= 0.1 else []) + ([f"сцена {fmt(sc)}"] if sc else [])
                try:
                    noisy = bool(bed and sf.bed_is_noise(bed, x["kind"]))  # у места (не вода и ветер) ровный гул без событий: «церковь» звучит как шум
                except Exception:
                    noisy = False
                res["atm"][x["id"]] = {"auto": auto, "why": " · ".join(why), "noisy": noisy, "kind": x["kind"]}
            user_lib = cfg.get("sound_lib") or []
            for c in st["cues"]:
                if not c["sound"]:
                    continue
                got = self._cue_layer(sf, c, user_lib)
                if not got:
                    continue
                rec = sf.snd_rec_db(got[0])
                res["cues"][c["id"]] = {"auto": rec, "why": f"запись {fmt(rec)}", "ev": bool(sf.is_eventful(got[2]))}
            return {"ok": True, **res}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_scene_preview(self, seg, atm, audio, length=15.0, before=2.0, out_name="scene_atm.wav"):
        """Фон участка вместе с озвучкой: громкость и приглушение под диктора — как при сборке (место по тексту примерное)."""
        import base64
        try:
            sf = self._sfx()
            seg = seg if isinstance(seg, dict) else {}
            atm = atm if isinstance(atm, dict) else {}
            kind = seg.get("kind") or ""
            if not kind:
                return {"ok": False, "error": "У этого участка нет фона."}
            bed = sf.amb_any(kind)
            if not bed:
                cfg = load_cfg()
                if not pipeline.voicer_key(cfg):
                    return {"ok": False, "error": "Этого фона нет в библиотеке: его делает Voicer (нужен ключ в настройках)."}
                _clear_stale_stop()
                bed = pipeline.gen_ambience(cfg, kind)
            tr = sf._trim_of(seg.get("trim"))
            if tr and kind == seg.get("kind"):
                bed = sf.amb_trim(bed, tr[0], tr[1])
            voice, ws, at, ln, exact = self._scene_voice(audio, seg.get("pos"), float(before), float(length), seg.get("from_text"))
            vlu = self._voice_lufs(audio)
            db = sf.atm_gain_db(float(seg.get("vol") if seg.get("vol") is not None else atm.get("vol", 50)), kind) + sf.voice_corr_db(vlu)
            thr = sf.sc_threshold(vlu)
            duck = atm.get("duck", True) is not False
            dk = max(3.0, min(10.5, float(atm.get("duck_db") or 6.0)))
            ratio = 1.0 / (1.0 - dk / 12.0)
            fl = (f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{ln + 0.5:.2f},afade=t=in:d=1.0,volume={db:.1f}dB[b];"
                  + (f"[0:a]asplit=2[v][sc];[b][sc]sidechaincompress=threshold={thr:.4f}:ratio={ratio:.2f}:attack=100:release=2000:makeup=1:detection=rms[bd];[v][bd]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]"
                     if duck else "[0:a][b]amix=inputs=2:normalize=0:duration=first:dropout_transition=0,alimiter=limit=0.97[o]"))
            out = os.path.join(data_dir(), "jobs", "_trans_preview", out_name)
            pipeline.run_ffmpeg(["-i", voice, "-stream_loop", "-1", "-i", bed, "-filter_complex", fl, "-map", "[o]", "-t", f"{ln:.2f}", "-ar", "44100", out])
            with open(out, "rb") as fh:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(fh.read()).decode(), "start": round(ws, 1), "exact": exact}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_compare(self, seg, atm, audio, kinds):
        """Сравнить фоны одного участка на слух: один и тот же кусок озвучки (~10 с) с каждым фоном подряд, между ними короткая пауза."""
        import base64
        try:
            kinds = [k for k in (kinds or []) if k][:3]
            if len(kinds) < 2:
                return {"ok": False, "error": "Для сравнения нужно хотя бы два фона."}
            files, exact = [], True
            for n, k in enumerate(kinds):
                r = self.atmos_scene_preview(dict(seg, kind=k), atm, audio, 10.0, 1.0, f"cmp_{n}.wav")
                if not r.get("ok"):
                    return r
                exact = exact and r.get("exact", True)
                files.append(os.path.join(data_dir(), "jobs", "_trans_preview", f"cmp_{n}.wav"))
            out = os.path.join(data_dir(), "jobs", "_trans_preview", "cmp_all.wav")
            args, parts = [], []
            for n, f in enumerate(files):
                args += ["-i", f]
                parts.append(f"[{n}:a]aresample=44100,aformat=channel_layouts=stereo[a{n}]")
            chain, lab = [], []
            for n in range(len(files)):
                lab.append(f"[a{n}]")
                if n < len(files) - 1:
                    chain.append(f"anullsrc=r=44100:cl=stereo,atrim=0:0.8[g{n}]")
                    lab.append(f"[g{n}]")
            fl = ";".join(parts + chain) + ";" + "".join(lab) + f"concat=n={len(lab)}:v=0:a=1[o]"
            pipeline.run_ffmpeg([*args, "-filter_complex", fl, "-map", "[o]", "-ar", "44100", out])
            with open(out, "rb") as fh:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(fh.read()).decode(), "exact": exact}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def _register_sounds(self, entries):
        with REG_LOCK:  # «Подготовить всё» делает несколько звуков сразу: запись в настройки по одному
            cfg = load_cfg()
            lib = list(cfg.get("sound_lib") or [])
            have = {u.get("id") for u in lib}
            for e in entries:
                if e["id"] not in have:
                    lib.append({k: e.get(k) for k in ("id", "name", "file", "ru", "dur", "gen", "video")})
            cfg["sound_lib"] = lib
            save_cfg(cfg)
            return lib

    def sounds_generate(self, cue, n=1, nonce="", video=""):
        """Звук для момента в Voicer (по ключу из настроек): один или несколько вариантов. Готовые попадают в «Мои звуки»."""
        try:
            self._sfx()
            cfg = load_cfg()
            cue = cue if isinstance(cue, dict) else {}
            res = pipeline.gen_sound(cfg, cue, max(1, min(4, int(n or 1))), str(nonce or ""))
            new_cue = None
            sf0 = self._sfx()
            if cue.get("kind") in ("auto", "loop"):  # окно покажет, что определила программа (для «авто» тип остаётся «авто»)
                ek = sf0.effective_kind(cue.get("kind"), cue.get("prompt"), cue.get("ru"), cue.get("count"))
                new_cue = {"kind": ek[0], "count": ek[1], "auto": cue.get("kind") == "auto"}
            vid = " ".join(str(video or "").split())[:60]
            lib = self._register_sounds([dict(x, video=vid) for x in res] if vid else res)
            for r in res:
                r["wave"] = self._wave_of(r.get("file"))
            best = max(res, key=lambda r: pipeline._variant_score(r, cue))["id"] if len(res) > 1 else (res[0]["id"] if res else "")
            return {"ok": True, "sounds": res, "user": lib, "cue": new_cue, "best": best}
        except pipeline.VoicerError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def sounds_find(self, text, seconds=0, autogen=True, fresh=False, density=3, video=""):
        """Места со звуками по сценарию (на любом языке): русское описание, фраза, звук из библиотеки или «нужен звук»."""
        text = (text or "").strip()
        if len(text.split()) < 40:
            return {"ok": False, "error": "Для поиска нужен сценарий (хотя бы абзац). Свои моменты можно добавить кнопкой «+ Свой момент»."}
        try:
            sf = self._sfx()
            cfg = load_cfg()
            fkey = _find_key(f"cues3d{int(density or 3)}", text, seconds)
            hit = None if fresh else _find_get(fkey)
            if hit and hit.get("cues"):
                return {**hit, "ok": True, "made": 0, "errors": [], "cached": True, "voicer": bool(pipeline.voicer_key(cfg))}
            _clear_stale_stop()
            llm = pipeline.make_llm(cfg)
            cues = sf.find_cues(llm, text, float(seconds or 0) or None, [], density=int(density or 3))
            if pipeline.voicer_key(cfg):  # новые звуки под этот ролик (Voicer); готовые из библиотеки и прошлых роликов — только если выбрать вручную
                for c in cues:
                    c["sound"] = ""
            info = {"made": 0, "errors": [], "voicer": bool(pipeline.voicer_key(cfg))}
            if autogen and cues and info["voicer"]:  # недостающие звуки сразу делаем в Voicer (по одному варианту)
                st = sf.settings({"cues": cues})
                user, made, errs = pipeline.sfx_autogen(cfg, st, list(cfg.get("sound_lib") or []), variants=3)
                alts = {}
                if made:
                    by = {c["id"]: c["sound"] for c in st["cues"]}
                    for c in cues:
                        if not c.get("sound") and by.get(c["id"]):
                            c["sound"] = by[c["id"]]
                    vid = " ".join(str(video or "").split())[:60] or " ".join(text.split()[:5])[:60]
                    self._register_sounds([dict(u, video=vid) for u in user if u.get("gen")])
                    for c in st["cues"]:  # остальные варианты — в карточку на выбор
                        if c.get("_alts"):
                            alts[c["id"]] = [{"id": x["id"], "dur": x.get("dur"), "wave": self._wave_of(x.get("file"))} for x in c["_alts"]]
                info.update(made=made, errors=errs, alts=alts)
            if cues:
                _find_put(fkey, {"cues": cues})
            return {"ok": True, "cues": cues, **info}
        except SystemExit as e:
            return {"ok": False, "error": str(e) or "Не хватает ключа для текстов."}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_find(self, text, seconds=0, fresh=False, video=""):
        """Участки атмосферы по сценарию: нейросеть делит текст на части и выбирает вид фона (или тишину) для каждой."""
        text = (text or "").strip()
        if len(text.split()) < 60:
            return {"ok": False, "error": "Для поиска нужен сценарий хотя бы на несколько абзацев. Участки можно добавить и вручную."}
        try:
            sf = self._sfx()
            cfg = load_cfg()
            _clear_stale_stop()
            video = " ".join(str(video or "").split())[:60] or " ".join(text.split()[:5])[:60]  # подпись «из ролика …» у новых фонов
            fkey = _find_key("atm7|" + video, text, seconds)
            hit = None if fresh else _find_get(fkey)
            valid = set(sf.amb_index())
            def fill(segs):  # пустые места получают фон по описанию места; дубли на одном месте убираем (и в запомненном результате тоже)
                seen, keep = [], []
                for sg in sorted(segs, key=lambda x: (x.get("pos") if x.get("pos") is not None else 9)):
                    ps = sg.get("pos")
                    if ps is not None and any(abs(ps - q) < 0.006 for q in seen):
                        continue
                    if ps is not None:
                        seen.append(ps)
                    keep.append(sg)
                segs[:] = keep
                for sg in segs:
                    if not sg.get("kind"):
                        g = sf.guess_amb(sg.get("ru"))
                        if g in valid:
                            sg["kind"] = g
                return segs
            if hit and hit.get("segs"):
                return {"ok": True, "segs": fill(hit["segs"]), "cached": True}
            llm = pipeline.make_llm(cfg)
            segs = fill(sf.find_atmos(llm, text, float(seconds or 0) or None, video=video))
            if segs:
                _find_put(fkey, {"segs": segs})
            return {"ok": True, "segs": segs}
        except SystemExit as e:
            return {"ok": False, "error": str(e) or "Не хватает ключа для текстов."}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_info(self, kind):
        """Окно «Фон участка»: фон целиком (до 45 с) для прослушивания с любого места, волна и длина."""
        try:
            sf = self._sfx()
            src = sf.amb_any(kind)
            if not src:
                return {"ok": False, "error": "Этого фона ещё нет: нажмите ▶ на карточке, чтобы Voicer его сделал."}
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            out = os.path.join(work, "amb_listen.m4a")
            pipeline.run_ffmpeg(["-i", src, "-t", "45", "-vn", "-ac", "1", "-ar", "22050", "-c:a", "aac", "-b:a", "96k", out])
            return {"ok": True, "dur": round(min(45.0, sf.duration(src)), 2), "wave": self._wave_of(src, 110), "uri": self._audio_uri(out)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_variant(self, base, nonce=""):
        """Другой вариант фона для одного участка: → {kind: «база~хэш», dur, wave}."""
        try:
            cfg = load_cfg()
            if not pipeline.voicer_key(cfg):
                return {"ok": False, "error": "Нужен ключ Voicer (Настройки)."}
            _clear_stale_stop()
            kid, f = pipeline.gen_ambience_variant(cfg, base, str(nonce or ""))
            return {"ok": True, "kind": kid, "dur": round(pipeline.audio_duration(f), 1), "wave": self._wave_of(f, 40)}
        except pipeline.VoicerError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def atmos_preview(self, kind):
        """Прослушать вид атмосферы (первые 10 секунд петли), если она есть в библиотеке или уже сделана."""
        import base64
        try:
            sf = self._sfx()
            src = sf.amb_any(kind)
            if not src:
                cfg = load_cfg()
                if not pipeline.voicer_key(cfg):
                    return {"ok": False, "error": "Этого вида нет в библиотеке: его делает Voicer (нужен ключ в настройках)."}
                _clear_stale_stop()
                src = pipeline.gen_ambience(cfg, kind)  # один раз около 25 секунд, дальше из кэша — и при сборке ролика заново не делается
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            out = os.path.join(work, "atm_prev.wav")
            pipeline.run_ffmpeg(["-i", src, "-t", "10", "-af", "afade=t=out:st=9:d=1", "-ar", "44100", "-ac", "2", out])
            with open(out, "rb") as f:
                return {"ok": True, "uri": "data:audio/wav;base64," + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    # ===== вставки из пакета (графика из чата) =====
    def overlay_pack_pick(self):
        """Выбор пакета: архив .zip (или overlays.json из распакованной папки) → настройки вставок с миниатюрами."""
        try:
            res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=("Пакет вставок (*.zip;*.json)", "Все файлы (*.*)"))
            if not res:
                return {"ok": False, "cancel": True}
            src = res[0] if isinstance(res, (list, tuple)) else str(res)
            ov, problems = pipeline.overlay_pack_open(src)
            return {"ok": True, "overlays": pipeline.overlay_view(ov), "problems": problems}
        except Exception as e:
            return {"ok": False, "error": str(e)[:400]}

    def overlay_view(self, ov):
        """Вставки текущего ролика с миниатюрами — при открытии окна."""
        try:
            return {"ok": True, "overlays": pipeline.overlay_view(ov if isinstance(ov, dict) else {})}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def overlay_preview(self, ov, item_id, kind="video"):
        """Вставка на кадре вашего ролика: 3 секунды (video) или один кадр (still)."""
        import base64
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            video = kind != "still"
            out = os.path.join(work, "ovl_preview." + ("mp4" if video else "jpg"))
            pipeline.overlay_preview(ov if isinstance(ov, dict) else {}, str(item_id), self._preview_images(1)[0], out, video)
            with open(out, "rb") as f:
                return {"ok": True, "uri": ("data:video/mp4;base64," if video else "data:image/jpeg;base64,") + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    def color_thumbs(self):
        """Миниатюры пресетов на кадре вашего ролика — для плиток в окне «Цвет и свет»."""
        import base64
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            os.makedirs(work, exist_ok=True)
            img = self._preview_images(1)[0]
            out = {}
            for p in pipeline.GRADE_PRESETS:
                path = os.path.join(work, f"color_t_{p}.jpg")
                if not (os.path.exists(path) and os.path.getmtime(path) >= os.path.getmtime(img)):
                    fx = {"grade": {"on": True, "preset": p, "pw": 80}} if p != "none" else {}
                    pipeline.color_preview(fx, img, None, path, size=(240, 135))
                with open(path, "rb") as f:
                    out[p] = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
            return {"ok": True, "thumbs": out}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    def color_find_moments(self, text, seconds=0, fresh=False):
        """Драматичные места по сценарию (для кино-полос): список фраз с положением в тексте."""
        text = (text or "").strip()
        if len(text.split()) < 40:
            return {"ok": False, "error": "Для поиска нужен сценарий (хотя бы абзац). Если сценария нет — оставьте «По моментам»: места найдутся при запуске по озвучке."}
        try:
            cfg = load_cfg()
            _clear_stale_stop()
            fkey = _find_key("moments2", text, seconds)
            hit = None if fresh else _find_get(fkey)
            if hit and hit.get("moments"):
                return {"ok": True, "moments": hit["moments"], "cached": True}
            llm = pipeline.make_llm(cfg)
            moments = pipeline.find_moments(llm, text, float(seconds or 0) or None)
            if moments:
                _find_put(fkey, {"moments": moments})
            return {"ok": True, "moments": moments}
        except SystemExit as e:
            return {"ok": False, "error": str(e) or "Не хватает ключа для текстов."}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}

    def _preview_video(self, n=1, use_set=True):
        """Оживлённые клипы для предпросмотра: из набора preview, иначе из последних роликов. n>1 — список подряд идущих."""
        own = self._pv_files(self.PV_VID) if use_set else []
        if own:
            got = [own[k % len(own)] for k in range(n)]
            return got if n > 1 else got[0]
        with LOCK:
            jd = STATE.get("job_dir") or pipeline.LAST_JOB_DIR
        root = os.path.join(data_dir(), "jobs")
        dirs = [jd] if jd else []
        if os.path.isdir(root):
            dirs += sorted((os.path.join(root, x) for x in os.listdir(root) if not x.startswith("_")), key=lambda d: -os.path.getmtime(d))[:10]
        for d in dirs:
            vd = os.path.join(d, "videos") if d else ""
            vids = sorted(f for f in os.listdir(vd) if f.endswith(".mp4") and f[:4].isdigit()) if vd and os.path.isdir(vd) else []
            if vids:
                k = max(0, min(len(vids) - n, len(vids) // 2 - n // 2))
                got = [os.path.join(vd, f) for f in vids[k:k + n]]
                return got if n > 1 else got[0]
        return [] if n > 1 else None

    def trans_preview(self, t, kind="images"):
        """Предпросмотр переходов: kind="images" — три картинки; "video" — картинка → оживлённый клип → картинка."""
        import base64
        if not PREVIEW_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            work = os.path.join(data_dir(), "jobs", "_trans_preview")
            kind = kind if kind in ("video", "videos") else "images"
            video = self._preview_video() if kind == "video" else (self._preview_video(3) if kind == "videos" else None)
            p = pipeline.trans_preview(t or {}, self._preview_images(3), work, kind=kind, video=video)
            with open(p, "rb") as f:
                return {"ok": True, "kind": kind, "real_video": bool(video),
                        "video": "data:video/mp4;base64," + base64.b64encode(f.read()).decode()}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        finally:
            PREVIEW_LOCK.release()

    # ===== кадры готового ролика =====
    def _job_path(self, job_id):
        name = os.path.basename(str(job_id or ""))
        d = os.path.join(data_dir(), "jobs", name)
        return d if name and not name.startswith(".") and os.path.isdir(d) else None

    def job_frames(self, job_id, offset=0, limit=24):
        """Миниатюры кадров ролика порциями: номер, картинка, есть ли оживлённое видео."""
        d = self._job_path(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        img_dir, vid_dir = os.path.join(d, "images"), os.path.join(d, "videos")
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        imgs = {}
        if os.path.isdir(img_dir):
            for f in os.listdir(img_dir):
                if f.endswith(".png") and f[:4].isdigit():
                    imgs[int(f[:4])] = os.path.join(img_dir, f)
        vids = set()
        if os.path.isdir(vid_dir):
            vids = {int(f[:4]) for f in os.listdir(vid_dir) if f.endswith(".mp4") and f[:4].isdigit()}
        total = max([len(scenes)] + [i + 1 for i in imgs] + [i + 1 for i in vids])
        items = []
        for i in range(int(offset), min(total, int(offset) + int(limit))):
            sc = scenes[i] if i < len(scenes) and isinstance(scenes[i], dict) else {}
            items.append({"i": i, "img": make_thumb(imgs[i], 360) if i in imgs else None, "video": i in vids, "stock": bool((self._stock_rec(d).get(str(i)) or {}).get("src")),
                          "t": round(float(sc.get("start", 0) or 0), 1), "text": str(sc.get("text") or "")[:300],
                          "prompt": str(sc.get("raw_prompt") or sc.get("prompt") or "")[:400]})
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        res = rec.get("result")
        return {"ok": True, "total": total, "images": len(imgs), "videos": len(vids), "items": items,
                "result": res if res and os.path.exists(res) else None}

    def open_frame(self, job_id, i, kind="auto"):
        """Открыть кадр в обычном просмотрщике: видео (если оживлён) или картинку."""
        d = self._frame_dir(job_id)
        if not d:
            return False
        i = int(i)
        vid, img = os.path.join(d, "videos", f"{i:04d}.mp4"), os.path.join(d, "images", f"{i:04d}.png")
        for p in ((vid, img) if kind in ("auto", "video") else (img,)):
            if os.path.exists(p):
                os.startfile(p)
                return True
        return False

    def _frame_dir(self, job_id):
        if job_id:
            return self._job_path(job_id)
        with LOCK:
            return STATE.get("job_dir") or pipeline.LAST_JOB_DIR

    def frame_media(self, job_id, i):
        """Просмотр кадра в окне: картинка покрупнее, есть ли видео, текст сцены и промпт."""
        import base64, io
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        i = int(i)
        img = os.path.join(d, "images", f"{i:04d}.png")
        vid = os.path.join(d, "videos", f"{i:04d}.mp4")
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        sc = scenes[i] if 0 <= i < len(scenes) and isinstance(scenes[i], dict) else {}
        url = None
        if os.path.exists(img):
            try:
                from PIL import Image
                im = Image.open(img).convert("RGB")
                im.thumbnail((1920, 1920))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=88)
                url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
            except Exception:
                url = None
        sk = pipeline.stock.record(d).get(str(i)) or {}
        stock_info = {"src": pipeline.stock.SOURCE_NAMES.get(sk["src"], sk["src"]), "kind": sk.get("kind"), "q": sk.get("q"), "page": sk.get("page")} if sk.get("src") else None
        run = self._running_dir()
        live = bool(run) and os.path.normcase(run) == os.path.normcase(d)
        with pipeline.REDO_LOCK:
            waiting = live and i in pipeline.REDO
        return {"ok": True, "i": i, "img": url, "video": os.path.exists(vid), "total": len(scenes), "stock": stock_info,
                "job": os.path.basename(d), "live": live, "redo": waiting,
                "video_mb": round(os.path.getsize(vid) / 1048576, 1) if os.path.exists(vid) else 0,
                "text": str(sc.get("text") or ""), "prompt": str(sc.get("raw_prompt") or sc.get("prompt") or ""),
                "start": round(float(sc.get("start", 0) or 0), 1), "end": round(float(sc.get("end", 0) or 0), 1)}

    def _running_dir(self):
        with LOCK:
            if STATE["running"] or STATE["preparing"]:
                return STATE.get("job_dir")
        return None

    def frame_edit(self, job_id, i, prompt=None):
        """Правка кадра: новый промпт (или тот же) → картинка удаляется и рисуется заново при «Продолжить».
        Пока этот ролик делается — только перерисовка с тем же промптом (как кнопка ↻)."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        i = int(i)
        scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
        if not 0 <= i < len(scenes):
            return {"ok": False, "error": "Нет такого кадра."}
        cur = scenes[i].get("prompt") or ""
        prompt = " ".join(str(prompt or "").split())
        # в окне показан raw_prompt: если его не трогали, это не правка
        same = {" ".join(str(x or "").split()) for x in (cur, scenes[i].get("raw_prompt"))}
        changed = bool(prompt) and prompt not in same
        with ASM_LOCK:
            if (ASM_JOBS.get(os.path.normcase(d)) or {}).get("state") == "running":  # монтируется в фоне: файлы кадров сейчас читает сборка
                return {"ok": False, "running": True, "late": True}
        run = self._running_dir()
        if run and os.path.normcase(run) == os.path.normcase(d):
            if changed:
                return {"ok": False, "error": "Пока этот ролик делается, промпт менять нельзя — дождитесь конца или нажмите «Стоп». "
                                              "Перерисовать с тем же промптом можно сейчас."}
            return dict(self.redo_scene(i), running=True)
        if changed:
            pipeline.save_edit(d, i, prompt)
        pipeline.redo_files(d, i)
        pipeline.log(f"кадр {i + 1}: {'новый промпт, ' if changed else ''}будет нарисован заново")
        return {"ok": True, "changed": changed, "job_id": os.path.basename(d)}

    def frame_replace(self, job_id, i):
        """Своя картинка вместо кадра: выбрать файл → он станет кадром (оживление этого кадра удаляется)."""
        d = self._frame_dir(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        run = self._running_dir()
        if run and os.path.normcase(run) == os.path.normcase(d):
            return {"ok": False, "error": "Пока этот ролик делается, кадры не заменить — дождитесь конца или нажмите «Стоп»."}
        res = WINDOW.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                        file_types=("Картинки (*.png;*.jpg;*.jpeg;*.webp)", "Все файлы (*.*)"))
        if not res:
            return {"ok": False, "cancel": True}
        src = res[0] if isinstance(res, (list, tuple)) else str(res)
        i = int(i)
        try:
            from PIL import Image
            im = Image.open(src).convert("RGB")
        except Exception as e:
            return {"ok": False, "error": f"Не открылась картинка: {e}"}
        pipeline.redo_files(d, i)
        os.makedirs(os.path.join(d, "images"), exist_ok=True)
        im.save(os.path.join(d, "images", f"{i:04d}.png"))
        st_path = os.path.join(d, "images.json")
        st = pipeline.read_json(st_path, {}) or {}
        st[str(i)] = {"ok": True, "model": "своя картинка"}
        pipeline.write_json(st_path, st)
        THUMBS.pop(os.path.join(d, "images", f"{i:04d}.png"), None)
        pipeline.log(f"кадр {i + 1}: заменён своей картинкой {os.path.basename(src)}")
        return {"ok": True, "job_id": os.path.basename(d)}

    def frame_video(self, job_id, i):
        """Оживлённый клип целиком для плеера в окне (до 40 МБ; больше — открыть в обычном плеере)."""
        import base64
        d = self._frame_dir(job_id)
        p = os.path.join(d, "videos", f"{int(i):04d}.mp4") if d else ""
        if not p or not os.path.exists(p):
            return {"ok": False, "error": "Видео нет."}
        if os.path.getsize(p) > 40 * 1048576:
            return {"ok": False, "big": True, "error": "Видео большое — откройте его в плеере."}
        with open(p, "rb") as f:
            return {"ok": True, "video": "data:video/mp4;base64," + base64.b64encode(f.read()).decode()}

    def open_job_folder(self, job_id, sub=""):
        d = self._job_path(job_id)
        if not d:
            return False
        p = os.path.join(d, sub) if sub in ("images", "videos") and os.path.isdir(os.path.join(d, sub)) else d
        os.startfile(p)
        return True

    def open_path(self, path):
        """Открыть готовый ролик (только из папок программы)."""
        p = os.path.abspath(str(path or ""))
        roots = [os.path.abspath(data_dir())] + ([os.path.abspath(load_cfg().get("output_dir"))] if load_cfg().get("output_dir") else [])
        if os.path.exists(p) and p.lower().endswith((".mp4", ".srt", ".txt")) and any(os.path.normcase(p).startswith(os.path.normcase(r)) for r in roots):
            os.startfile(p)
            return True
        return False

    def reveal_file(self, path):
        """Папка с готовым роликом, файл выделен (Проводник) — из карточки очереди."""
        p = os.path.abspath(str(path or ""))
        roots = [os.path.abspath(data_dir())] + ([os.path.abspath(load_cfg().get("output_dir"))] if load_cfg().get("output_dir") else [])
        if os.path.exists(p) and any(os.path.normcase(p).startswith(os.path.normcase(r)) for r in roots):
            try:
                subprocess.Popen(["explorer", "/select,", p], creationflags=pipeline.NO_WINDOW)
            except Exception:
                os.startfile(os.path.dirname(p))
            return True
        return False

    def reveal_job(self, job_id):
        """Папка с готовым роликом, файл выделен (Проводник). Ролик ещё не готов — папка output."""
        d = self._job_path(job_id)
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) if d else {}
        res = (rec or {}).get("result")
        if res and os.path.exists(res):
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(res)])
                return {"ok": True}
            except Exception:
                os.startfile(os.path.dirname(res))
                return {"ok": True}
        return {"ok": False, "error": "Готового видео у этого ролика нет — возможно, его переместили или ещё не собрали."}

    def open_job_files(self, job_id):
        """Сценарий и .srt готового ролика — папка «файлы ролика» внутри проекта."""
        d = self._job_path(job_id)
        f = os.path.join(d, pipeline.FILES_DIR) if d else ""
        if not f or not os.path.isdir(f) or not os.listdir(f):
            return {"ok": False, "error": "У этого ролика нет сохранённых файлов (сценарий и .srt появляются после сборки, начиная с p41)."}
        os.startfile(f)
        return {"ok": True}

    @staticmethod
    def _lp(path):
        """Путь с префиксом \\\\?\\ — Windows принимает такие пути длиннее 260 знаков."""
        p = os.path.abspath(path)
        if os.name == "nt" and not p.startswith("\\\\?\\"):
            p = "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p
        return p

    def shorten_result(self, job_id):
        """Готовое видео с путём длиннее предела Windows: укорачиваем имя файла и папки (обходным способом для длинных путей),
        чтобы оно открывалось в плеере. Запись о ролике обновляется."""
        d = self._job_path(job_id)
        jp = os.path.join(d, "job.json") if d else ""
        rec = pipeline.read_json(jp, {}) if jp else {}
        res = (rec or {}).get("result") or ""
        if not res:
            return {"ok": False, "error": "У этого ролика нет готового видео."}
        lp = self._lp
        if not os.path.exists(lp(res)):
            return {"ok": False, "error": "Файл не найден по записанному пути: " + res}
        folder, fname = os.path.split(res)
        stem, ext = os.path.splitext(fname)
        m = re.match(r"^(.*?)( \(\d+\))?$", stem)
        core, num = m.group(1), m.group(2) or ""
        parent, pname = os.path.split(folder)
        in_sub = bool(pname) and pname.strip().lower() == core.strip().lower()
        root = parent if in_sub else folder
        lim = pipeline.title_limit(root, in_sub)
        new_core = pipeline.safe_title(core, lim) or "ролик"
        new_folder = os.path.join(parent, pipeline.safe_title(pname, lim) or "ролик") if in_sub else folder
        if len(res) <= 250 and new_core == core:
            return {"ok": True, "result": res, "unchanged": True}
        try:
            # сначала папка (её собственный путь короткий), потом файл
            if in_sub and os.path.normcase(new_folder) != os.path.normcase(folder):
                tgt = new_folder
                for k in range(2, 50):
                    if not os.path.exists(lp(tgt)):
                        break
                    tgt = f"{new_folder} ({k})"
                os.rename(lp(folder), lp(tgt))
                new_folder = tgt
            new_path = os.path.join(new_folder, new_core + num + ext)
            for k in range(2, 50):
                if not os.path.exists(lp(new_path)) or os.path.normcase(new_path) == os.path.normcase(os.path.join(new_folder, fname)):
                    break
                new_path = os.path.join(new_folder, f"{new_core} ({k}){ext}")
            old_in_new = os.path.join(new_folder, fname)
            if os.path.exists(lp(old_in_new)) and os.path.normcase(old_in_new) != os.path.normcase(new_path):
                os.rename(lp(old_in_new), lp(new_path))
        except OSError as e:
            return {"ok": False, "error": f"Не удалось переименовать: {e}"}
        rec["result"] = new_path
        pipeline.write_json(jp, rec)
        return {"ok": True, "result": new_path, "length": len(new_path)}

    def play_job(self, job_id):
        d = self._job_path(job_id)
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) if d else {}
        res = (rec or {}).get("result")
        if res and os.path.exists(res):
            os.startfile(res)
            return {"ok": True}
        return {"ok": False, "error": "Готового видео у этого ролика нет — возможно, его переместили или ещё не собрали."}

    def open_jobs(self):
        d = os.path.join(data_dir(), "jobs")
        os.makedirs(d, exist_ok=True)
        os.startfile(d)
        return True

    def open_output(self):
        out = load_cfg().get("output_dir") or os.path.join(data_dir(), "output")
        try:
            os.makedirs(out, exist_ok=True)
        except OSError:
            out = os.path.join(data_dir(), "output")
            os.makedirs(out, exist_ok=True)
        os.startfile(out)
        return True

    def open_url(self, url):
        if url and url.startswith("http"):
            os.startfile(url)
        return True

    def open_help(self):
        """Инструкция из папки программы — в браузере."""
        p = os.path.join(RES_DIR, "docs", "instruction.html")
        if not os.path.exists(p):
            p = os.path.join(app_dir(), "docs", "instruction.html")
        if os.path.exists(p):
            os.startfile(p)
            return True
        return False

    def check_update(self):
        u = check_update()
        if u:
            with LOCK:
                u["phase"] = (STATE.get("update") or {}).get("phase")
        return u

    def recent_jobs(self, limit=15):
        """«Недавние ролики»: папки заданий с кадрами, свежие сверху, с прогрессом и тем, чего не хватает для продолжения."""
        root = os.path.join(data_dir(), "jobs")
        if not os.path.isdir(root):
            return []
        with LOCK:
            running_dir = STATE.get("job_dir") if (STATE["running"] or STATE.get("queue_active")) else None
        out = []
        for n in os.listdir(root):
            d = os.path.join(root, n)
            if not os.path.isdir(d):
                continue
            rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
            scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
            if not rec and not scenes:
                continue  # служебная папка (распознавание, озвучка) — кадров в ней нет
            base, _, prof = n.partition("@")
            img_dir, vid_dir = os.path.join(d, "images"), os.path.join(d, "videos")
            imgs = sum(1 for f in os.listdir(img_dir) if f.endswith(".png")) if os.path.isdir(img_dir) else 0
            vids = sum(1 for f in os.listdir(vid_dir) if f.endswith(".mp4")) if os.path.isdir(vid_dir) else 0
            try:
                updated = max([os.path.getmtime(d)] + [os.path.getmtime(os.path.join(d, f)) for f in os.listdir(d)])
            except OSError:
                updated = 0
            args = rec.get("args") or {}
            title = rec.get("title")
            if not title:
                st = self._job_script(d, base)
                title = " ".join(st.split()[:7]) if st else base
            label = "новая озвучка" if args.get("remix_from") else "готовые промпты" if args.get("prompts_file") else ((args.get("profile") if rec else prof) or prof or "")
            thumb = None
            if imgs:
                try:
                    first = sorted(f for f in os.listdir(img_dir) if f.endswith(".png"))[0]
                    thumb = make_thumb(os.path.join(img_dir, first), 420)
                except Exception:
                    thumb = None
            try:
                length = int(float(scenes[-1].get("end") or 0)) if scenes else 0
            except (TypeError, ValueError, AttributeError):
                length = 0
            out.append({"id": n, "title": title[:80], "profile": label, "thumb": thumb, "length": length,
                        "scenes": len(scenes), "images": imgs, "videos": vids, "updated": int(updated),
                        "status": "running" if running_dir and os.path.normcase(running_dir) == os.path.normcase(d) else self._asm_status(d, rec),
                        "result": rec.get("result"), "has_video": bool(rec.get("result") and os.path.exists(self._lp(rec.get("result")))), "long_path": bool(rec.get("result") and len(rec.get("result")) > 250),
                        "known": bool(rec), "mode": args.get("mode", ""),
                        "parent": os.path.basename(os.path.normpath(args["remix_from"])) if args.get("remix_from") else "",
                        "fg_image_model": (rec.get("cfg") or {}).get("fg_image_model") or "", "fg_video_model": (rec.get("cfg") or {}).get("fg_video_model") or ""})
        # переозвучки — под своим оригиналом (раскрываются), а не отдельными строками
        by_id = {x["id"]: x for x in out}
        top = []
        for x in out:
            par = by_id.get(x.get("parent") or "")
            if par is not None and par is not x:
                par.setdefault("children", []).append(x)
            else:
                top.append(x)
        for x in top:
            kids = sorted(x.get("children") or [], key=lambda k: -k["updated"])
            x["children"] = kids
            x["group_updated"] = max([x["updated"]] + [k["updated"] for k in kids])
        top.sort(key=lambda x: -x["group_updated"])
        return top[:limit]

    @staticmethod
    def _asm_status(d, rec):
        """«монтируется» только пока процесс монтажа жив; иначе — чем он кончился (файл статуса монтажа)."""
        st = rec.get("status", "")
        if st != "assembling":
            return st
        with ASM_LOCK:
            p = ASSEMBLY.get("proc")
            alive = p is not None and p.poll() is None and os.path.normcase(ASSEMBLY.get("job_dir") or "") == os.path.normcase(d)
        if alive:
            return "assembling"
        a = pipeline.read_json(os.path.join(d, pipeline.ASSEMBLE_STATUS), {}) or {}
        if a.get("state") == "running" and time.time() - float(a.get("updated") or 0) < 120:
            return "assembling"  # монтаж из прошлого запуска программы ещё идёт
        return "done" if a.get("state") == "done" else "error"

    @staticmethod
    def _job_script(d, base):
        for p in (os.path.join(d, "script.txt"), os.path.join(os.path.dirname(d), base, "script.txt")):
            try:
                with open(p, encoding="utf-8") as f:
                    t = f.read().strip()
                if t:
                    return t
            except OSError:
                pass
        return ""

    def continue_job(self, job_id, audio=None, opts=None):
        """«Продолжить»: тот же ролик с теми же настройками; всё готовое возьмётся из задания.
        Нужен файл озвучки, а он неизвестен (ролик из старой версии или файл переехал) → need_audio.
        opts — перезапуск с изменениями: fg_image_model / fg_video_model ("__keep__" — как было), mode,
        reset_images (картинки нарисовать заново), reset_videos (оживить заново). Промпты, распознавание и озвучка остаются."""
        global QUEUE_STOP
        name = os.path.basename(str(job_id or ""))
        root = os.path.join(data_dir(), "jobs")
        d = os.path.join(root, name)
        if not name or not os.path.isdir(d):
            return {"ok": False, "error": "Папка этого ролика не найдена — возможно, заготовки удалены."}
        with LOCK:
            if STATE["running"] or STATE["preparing"] or STATE.get("queue_active"):
                return {"ok": False, "error": "Сейчас делается другой ролик. Продолжите этот, когда он закончится."}
        if assembly_busy() and os.path.normcase(ASSEMBLY.get("job_dir") or "") == os.path.normcase(d):
            return {"ok": False, "error": "Этот ролик сейчас монтируется в фоне — дождитесь конца."}
        base, _, prof = name.partition("@")
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        cfg = load_cfg()
        if rec.get("args"):
            args = dict(rec["args"])
            args["script"] = rec.get("script")
            if args.get("rewrite"):  # рерайт уже сделан — продолжаем по готовому тексту, заново не переписываем
                args["rewrite"], args["script"] = None, args["script"] or self._job_script(d, base)
            heroes = self._merge_heroes((rec.get("cfg") or {}).get("heroes"), cfg.get("heroes"))
            cfg.update({k: v for k, v in (rec.get("cfg") or {}).items() if v is not None})
            cfg["heroes"] = heroes
        else:  # ролик из версии без job.json: настройки — текущие, профиль — из имени папки, сценарий — из script.txt
            args = dict(audio=None, provider=pipeline.normalize_providers(cfg.get("image_providers")), mode=cfg.get("mode", "images"),
                        style=style_key(cfg.get("style"), pipeline.DEFAULT_STYLE), use_refs=cfg.get("quality") == "quality",
                        subtitles=bool(cfg.get("subtitles")), motion=bool(cfg.get("motion")), script=self._job_script(d, base) or None,
                        rewrite=None, tts=cfg.get("tts_service") or "voicegen", voice=cfg.get("tts_voice", ""), video_first=_vf(cfg.get("video_first")),
                        hd=bool(cfg.get("hd_images")), profile=prof, voice_file=None)
        if audio:
            audio = str(audio).strip().strip('"')
            got = pipeline.short_base(os.path.splitext(os.path.basename(audio))[0])
            if not base.startswith("script_") and got != pipeline.plain_base(base):
                return {"ok": False, "error": f"У этого файла другое имя: задание ролика лежит в папке «{base}», а файл «{os.path.basename(audio)}» "
                                              f"начнёт новую папку «{got}». Выберите тот же файл озвучки, что и в прошлый раз."}
            if args.get("script"):
                args["voice_file"] = audio
            else:
                args["audio"] = audio
        if base.startswith("script_"):  # озвучку делала программа — она лежит в задании и возьмётся сама
            args["voice_file"] = None
        elif args.get("script"):
            if not (args.get("voice_file") and os.path.isfile(args["voice_file"])):
                return {"ok": False, "need_audio": True, "expect": base}
        elif not (args.get("audio") and os.path.isfile(args["audio"])):
            return {"ok": False, "need_audio": True, "expect": base}
        o = opts or {}
        for k in ("fg_image_model", "fg_video_model"):
            if k in o and o[k] != "__keep__":
                cfg[k] = str(o[k] or "").strip()
        if o.get("mode") in pipeline.MODES:
            args["mode"] = o["mode"]
        if o.get("reset_images") or o.get("reset_videos"):
            freed = self._reset_job(d, images=bool(o.get("reset_images")), videos=True)
            pipeline.log(f"перезапуск «{name}»: удалено {'картинки и ' if o.get('reset_images') else ''}оживление ({freed / 1e6:.0f} МБ)")
        if not args.get("prompts_file"):  # у готовых промптов профиля нет — выбранный в окне не трогаем
            if profiles_on(load_cfg()):
                cfg["profile"] = args.get("profile") or ""
        save_cfg(cfg)
        with LOCK:
            STATE.update({"running": True, "stage": "start", "done": 0, "total": 0, "message": "продолжаю", "log": [], "result": None,
                          "error": None, "cancelled": False, "started_at": time.time(), "scenes": 0, "queue": None,
                          "title": rec.get("title") or base})
        QUEUE_STOP = False
        threading.Thread(target=job_chain, args=(args,), daemon=True).start()
        return {"ok": True, "mode": args.get("mode", "images")}

    def remix_default_dir(self, job_id):
        d = self._job_path(job_id)
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) if d else {}
        res = (rec or {}).get("result") or ""
        return os.path.dirname(res) if res and os.path.isdir(os.path.dirname(res)) else ""

    # ---------- «Пересобрать только звук»: музыка, звуки и фон готового ролика меняются без генерации и без перекодирования картинки ----------
    @staticmethod
    def _merge_heroes(old, cur):
        """Герои ролика при «Продолжить» и «Изменить». В окне те же герои — берём их как есть сейчас (портреты могли поправить, лишних убрать).
        В окне совсем другие (уже делали следующий ролик) — возвращаем тех, с кем ролик запускали."""
        old, cur = [h for h in (old or []) if isinstance(h, dict)], [h for h in (cur or []) if isinstance(h, dict)]
        names = {h.get("name") for h in cur}
        if not old or any(h.get("name") in names for h in old):
            return cur  # те же герои: берём нынешний список со всеми правками
        return old

    def job_form(self, job_id=None):
        """Остановленный или незаконченный ролик обратно в шаги: озвучка, сценарий, название, промпты, папка, музыка, звуки, вставки, герои."""
        d = self._frame_dir(job_id)
        if not d or not os.path.isdir(d):
            return {"ok": False, "error": "Папка этого ролика не найдена."}
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        args = rec.get("args")
        if not isinstance(args, dict):
            return {"ok": False, "error": "Этот ролик сделан старой версией: его настройки не сохранились."}
        if args.get("remix_from"):
            return {"ok": False, "error": "Это новая озвучка готового ролика: её настройки меняются в окне «Новая озвучка»."}
        with LOCK:
            busy = bool(STATE["running"] or STATE.get("queue_active")) and os.path.normcase(str(STATE.get("job_dir") or "")) == os.path.normcase(d)
        if busy:
            return {"ok": False, "error": "Ролик ещё делается: сначала остановите его."}
        rc = rec.get("cfg") if isinstance(rec.get("cfg"), dict) else {}
        script = str(rec.get("script") or "")
        voiced = bool(script.strip()) and not args.get("voice_file")  # озвучку делала программа
        audio = str(args.get("voice_file") or args.get("audio") or "")
        with CFG_LOCK:
            cfg = load_cfg()
            merged = self._merge_heroes(rc.get("heroes"), cfg.get("heroes"))
            if merged != cfg.get("heroes"):
                cfg["heroes"] = merged
                save_cfg(cfg)
        pf = str(args.get("prompts_file") or "")
        img = os.path.join(d, "images")
        sounds = args.get("sounds") if isinstance(args.get("sounds"), dict) else rc.get("sounds")
        overlays = args.get("overlays") if isinstance(args.get("overlays"), dict) else rc.get("overlays")
        return {"ok": True, "id": os.path.basename(d), "title": rec.get("title") or "", "source": "script" if voiced else "mp3", "script": script,
                "audio": "" if voiced else audio, "audio_lost": bool(audio and not voiced and not os.path.isfile(audio)), "name": args.get("out_name") or "", "tts": args.get("tts") or "", "voice": args.get("voice") or "",
                "prompts": self.prompts_info(pf, audio) if pf else None, "prompts_file": pf, "profile": args.get("profile") or "", "out_dir": args.get("out_dir") or "", "out_sub": args.get("out_sub"),
                "mode": args.get("mode") or "images", "video_first": args.get("video_first") or 0, "music": args.get("music") if isinstance(args.get("music"), dict) else None,
                "sounds": sounds if isinstance(sounds, dict) else None, "overlays": overlays if isinstance(overlays, dict) else None, "heroes": self._heroes_view(),
                "images": len([f for f in os.listdir(img) if re.fullmatch(r"\d{4}\.png", f)]) if os.path.isdir(img) else 0}

    def hero_stale(self, job_id=None, opts=None):
        """Готовые кадры, нарисованные до того, как герою сменили портрет: → сколько у каждого героя и номера кадров."""
        try:
            cfg = load_cfg()
            if isinstance(opts, dict):
                scr = opts.get("source") == "script"
                rw = opts.get("rewrite") if isinstance(opts.get("rewrite"), dict) else None
                d = pipeline.run_job_dir(cfg, None if scr else opts.get("audio"), opts.get("script") if scr or opts.get("voice_file") else None, opts.get("voice_file") or None, rw, None, opts.get("prompts_file") or None)
            else:
                d = self._frame_dir(job_id)
            if not d or not os.path.isdir(d):
                return {"ok": True, "idxs": []}
            scenes = pipeline.read_json(os.path.join(d, "scenes.json"), []) or []
            srec = pipeline.stock.record(d) or {}
            act = [(h["name"], pipeline.hero_name_re(h["name"]), os.path.getmtime(f)) for h in (cfg.get("heroes") or []) for f in [pipeline.hero_file(h)] if h.get("on", True) and h.get("name") and f]
            idxs, by = [], {}
            for k, s in enumerate(scenes):
                i = int(s.get("index", k))
                p = os.path.join(d, "images", f"{i:04d}.png")
                if not os.path.isfile(p) or (srec.get(str(i)) or {}).get("src"):
                    continue
                t, text = os.path.getmtime(p), s.get("raw_prompt") or s.get("prompt") or ""
                hit = [n for n, rx, mt in act if mt > t + 1 and rx.search(text)]
                if hit:
                    idxs.append(i)
                    for n in hit:
                        by[n] = by.get(n, 0) + 1
            return {"ok": True, "job": os.path.basename(d), "idxs": idxs, "names": sorted(by.items(), key=lambda x: -x[1])}
        except Exception as e:
            pipeline.log(f"проверка портретов: {str(e)[:160]}")
            return {"ok": True, "idxs": []}

    def job_audio_settings(self, job_id):
        """Настройки музыки и звуков готового ролика (как при сборке) и озвучка: чтобы открыть окна «Музыка» и «Звуки» на этом ролике."""
        d = self._job_path(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        spec = pipeline.read_json(os.path.join(d, pipeline.ASSEMBLE_SPEC), {}) or {}
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        audio = spec.get("audio_path") or ""
        res = rec.get("result") or ""
        music = pipeline.read_json(os.path.join(d, "music.json"), None)
        sounds = pipeline.read_json(os.path.join(d, "sounds.json"), None)
        if music is None and isinstance(rec.get("args"), dict):
            music = rec["args"].get("music")
        if sounds is None and isinstance(rec.get("cfg"), dict):
            sounds = rec["cfg"].get("sounds")
        why = ""
        if not spec.get("audio_path"):
            why = "Для этого ролика нет данных о монтаже (он собран старой версией): быструю пересборку звука сделать нельзя, только полную."
        elif not (res and os.path.isfile(res)):
            why = "Готовое видео не найдено: возможно, его переместили или удалили."
        base = os.path.basename(d).partition("@")[0]
        text = str(rec.get("script") or "").strip() or self._job_script(d, base) or str((pipeline.read_json(os.path.join(d, "transcript.json"), {}) or {}).get("text") or "").strip()
        return {"ok": True, "text": text, "title": rec.get("title") or base, "music": music if isinstance(music, dict) else None, "sounds": sounds if isinstance(sounds, dict) else None,
                "audio": audio if audio and os.path.isfile(audio) else "", "result": res if res and os.path.isfile(res) else "", "can_fast": not why, "why": why}

    def job_save_audio(self, job_id, music, sounds):
        """Запомнить новые настройки музыки и звуков за роликом (для полной пересборки «из готового»): music.json, sounds.json, job.json."""
        d = self._job_path(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        try:
            if isinstance(music, dict):
                pipeline.write_json(os.path.join(d, "music.json"), music if music.get("on") else {"on": False})
            if isinstance(sounds, dict):
                pipeline.write_json(os.path.join(d, "sounds.json"), pipeline.sfx.settings(sounds))
            jp = os.path.join(d, "job.json")
            rec = pipeline.read_json(jp, None)
            if isinstance(rec, dict):
                if isinstance(music, dict) and isinstance(rec.get("args"), dict):
                    rec["args"]["music"] = music if music.get("on") else None
                if isinstance(sounds, dict) and isinstance(rec.get("cfg"), dict):
                    rec["cfg"]["sounds"] = pipeline.sfx.settings(sounds)
                pipeline.write_json(jp, rec)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def job_remix_audio(self, job_id, music, sounds):
        d = self._job_path(job_id)
        if not d:
            return {"ok": False, "error": "Папка ролика не найдена."}
        if self._running_dir() or assembly_busy():
            return {"ok": False, "error": "Сейчас делается или монтируется другой ролик. Дождитесь конца."}
        info = self.job_audio_settings(job_id)
        if not info.get("can_fast"):
            return {"ok": False, "error": info.get("why") or "Нельзя."}
        with REVIEW_LOCK:
            old = REMIXA.get(d)
            if old and old.get("running"):
                return {"ok": True, "already": True}
            st = {"running": True, "step": 0, "total": 3, "msg": "начинаю", "out": "", "error": ""}
            REMIXA[d] = st
        cfg = load_cfg()
        src = info["result"]

        def prog(stage, done, total, msg=""):
            st["step"], st["total"] = done, max(1, total or 3)
            if msg:
                st["msg"] = msg

        def run():
            try:
                _clear_stale_stop()
                st["out"] = pipeline.remix_audio(d, src, music if isinstance(music, dict) else None, sounds if isinstance(sounds, dict) else None, cfg, prog)
            except pipeline.Cancelled:
                st["error"] = "Остановлено."
            except Exception as e:
                st["error"] = str(e)[:300]
            finally:
                st["running"] = False
        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    def job_remix_status(self, job_id):
        d = self._job_path(job_id)
        st = REMIXA.get(d) if d else None
        if not st:
            return {"ok": True, "running": False, "idle": True}
        return {"ok": True, "running": bool(st["running"]), "step": st["step"], "total": st["total"], "msg": st["msg"], "out": st["out"], "error": st["error"]}

    def remix_job(self, job_id, audio, opts=None):
        """«Новая озвучка»: тот же визуал готового ролика под другую озвучку. Картинки и клипы не генерируются заново,
        сцены раскладываются по новой озвучке; переходы и субтитры — как выбрано сейчас (или из opts)."""
        global QUEUE_STOP
        d = self._job_path(job_id)
        if not d:
            return {"ok": False, "error": "Папка этого ролика не найдена."}
        audio = str(audio or "").strip().strip('"')
        if not os.path.isfile(audio):
            return {"ok": False, "error": "Файл новой озвучки не найден."}
        if not pipeline.read_json(os.path.join(d, "scenes.json")):
            return {"ok": False, "error": "У этого ролика ещё нет сцен — сначала доделайте его."}
        rec = pipeline.read_json(os.path.join(d, "job.json"), {}) or {}
        a = rec.get("args") or {}
        cfg = load_cfg()
        o = opts or {}
        base = os.path.basename(d).partition("@")[0]
        script = rec.get("script") or self._job_script(d, base) or None
        # вид ролика запоминается сейчас, в момент нажатия: постоит в очереди — соберётся ровно так, что бы ни поменяли в программе
        src = dict(cfg)
        tname = o.get("look_name")
        tpl = (cfg.get("looks") or {}).get(tname) if tname and isinstance(cfg.get("looks"), dict) else None
        if isinstance(tpl, dict):
            src.update({k: tpl[k] for k in self.LOOK_KEYS if k in tpl})
        look = {"fx": src.get("fx") or {}, "sub_style": src.get("sub_style"), "sub_source": src.get("sub_source")}
        if isinstance(src.get("transitions"), dict):
            look["transitions"] = src["transitions"]
        motion = bool(src.get("motion"))
        subtitles = bool(src.get("subtitles"))
        if o.get("fx") == "none":
            look["fx"] = {}
        elif isinstance(o.get("fx"), dict):
            look["fx"] = pipeline.fx_settings({"fx": o["fx"]})
        if isinstance(o.get("sub_style"), dict):
            look["sub_style"] = {"classic": True} if o["sub_style"].get("classic") else pipeline.subs_style.normalize(o["sub_style"])
        if o.get("sub_source") in ("script", "asr"):
            look["sub_source"] = o["sub_source"]
        if "subtitles" in o:
            subtitles = bool(o["subtitles"])
        if isinstance(o.get("transitions"), dict):  # свои переходы и движение из окна «Вид ›»
            st = pipeline.trans_settings({"transitions": dict(o["transitions"])})
            t = {"preset": "custom", "set": st["set"], "order": st["order"], "duration": st["duration"], "kb": st["kb"]}
            if st.get("video_set"):
                t["video_set"] = st["video_set"]
            look["transitions"] = t
        elif o.get("transitions") in pipeline.TRANS_PRESETS:
            look["transitions"] = {"preset": o["transitions"]}
        if "motion" in o:
            motion = bool(o["motion"])
        if not motion:  # «без движения»: ни переходов, ни наездов
            look["transitions"] = {"preset": "none"}
        args = dict(audio=None if script else audio, provider=a.get("provider") or pipeline.normalize_providers(cfg.get("image_providers")),
                    mode=a.get("mode") or cfg.get("mode", "images"), style=a.get("style") or style_key(cfg.get("style"), pipeline.DEFAULT_STYLE),
                    use_refs=False, subtitles=subtitles, motion=motion, script=script, rewrite=None,
                    tts=cfg.get("tts_service"), voice=cfg.get("tts_voice", ""), video_first=a.get("video_first", 0), hd=bool(a.get("hd")),
                    profile="", voice_file=audio if script else None, prompts_file=None, remix_from=d, look=look)
        if os.path.normcase(os.path.abspath(pipeline.run_job_dir(cfg, args["audio"], script, args["voice_file"], None, "", None, d))) == os.path.normcase(os.path.abspath(d)):
            return {"ok": False, "error": "Это тот же файл озвучки, из которого сделан ролик. Выберите новую озвучку."}
        so = o.get("sounds")              # звуки и фон — как у оригинала (запоминаются за роликом), а не «текущие» настройки другого ролика
        if isinstance(so, dict):
            args["sounds"] = pipeline.sfx.settings(so)
        elif so == "none":
            args["sounds"] = pipeline.sfx.settings({"on": False})
        else:
            sj = pipeline.read_json(os.path.join(d, "sounds.json"), None)
            args["sounds"] = pipeline.sfx.settings(sj) if isinstance(sj, dict) else pipeline.sfx.settings({"on": False})
        mu = o.get("music")
        if isinstance(mu, dict):          # своя музыка для этой озвучки
            args["music"] = mu
        elif mu != "none":                # по умолчанию — как в оригинале
            args["music"] = pipeline.read_json(os.path.join(d, "music.json"), None)
        name = pipeline.safe_title(o.get("name"))
        if name:
            args["out_name"] = name
        od = str(o.get("out_dir") or "").strip().strip('"')
        orig = rec.get("result") or ""
        if od:  # выбрал свою папку в окне
            args["out_dir"], args["out_sub"] = od, False
        elif orig and os.path.isdir(os.path.dirname(orig)):  # по умолчанию — туда же, где лежит оригинал
            args["out_dir"], args["out_sub"] = os.path.dirname(orig), False
        title = name or f"{rec.get('title') or base} · новая озвучка"
        with LOCK:
            busy = STATE["running"] or STATE["preparing"] or STATE.get("queue_active")
            if busy:  # сейчас делается другой ролик — в очередь, запустится сам после него
                entry = {"id": uuid.uuid4().hex[:8], "title": title[:80], "name": name or None, "source": "remix", "script": None, "audio": None,
                         "rewrite": None, "voice": "", "style": "", "status": "queued", "result": None, "error": None, "args": args,
                         "origin_title": str(rec.get("title") or base)[:80]}
                QUEUE.append(entry)
                pos = len(QUEUE)
        if busy:
            queue_save()
            pipeline.log(f"«{title}» поставлен в очередь (№{pos}) — начнётся после текущего ролика")
            return {"ok": True, "queued": True, "pos": pos, "title": title, "items": queue_public()}
        with LOCK:
            STATE.update({"running": True, "stage": "start", "done": 0, "total": 0, "message": "новая озвучка для готового ролика", "log": [],
                          "result": None, "error": None, "cancelled": False, "started_at": time.time(), "scenes": 0, "queue": None, "title": title})
        QUEUE_STOP = False
        threading.Thread(target=job_chain, args=(args,), daemon=True).start()
        return {"ok": True, "mode": args["mode"]}

    @staticmethod
    def _reset_job(d, images=False, videos=True):
        """Удалить из задания картинки и/или оживление (и всё, что из них собрано). Промпты и сцены остаются. → освобождено байт."""
        names = ["clips", "clips_m", "groups", "nosubs.mp4"]
        if videos:
            names += ["videos", "videos.json"]
        if images:
            names += ["images", "images.json"]
        freed = 0
        for n in names:
            p = os.path.join(d, n)
            try:
                if os.path.isdir(p):
                    freed += pipeline.dir_size(p)
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    freed += os.path.getsize(p)
                    os.remove(p)
            except OSError:
                pass
        return freed

    def assembly_info(self):
        cur, done = assembly_state()
        return {"current": cur, "done": done, "parallel": bool(load_cfg().get("parallel_assembly", True))}

    def assembly_cancel(self):
        """Остановить фоновый монтаж. Картинки и клипы ролика остаются — «Продолжить» смонтирует заново."""
        with ASM_LOCK:
            p, d = ASSEMBLY.get("proc"), ASSEMBLY.get("job_dir")
            if p is None or p.poll() is not None:
                return {"ok": False, "error": "Сейчас ничего не монтируется."}
            ASM_JOBS.setdefault(os.path.normcase(d), {})["state"] = "stopped"
        try:
            if os.name == "nt":  # вместе с ffmpeg, который запустил процесс монтажа
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, creationflags=0x08000000)
            else:
                p.kill()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    def delete_job(self, job_id, with_video=False):
        """«Удалить проект»: папка задания целиком. with_video — ещё и готовый файл видео (job.json → result)."""
        name = os.path.basename(str(job_id or ""))
        d = os.path.join(data_dir(), "jobs", name)
        if not name or not os.path.isdir(d):
            return {"ok": False, "error": "Папка этого ролика не найдена."}
        with LOCK:
            if assembly_busy() and os.path.normcase(ASSEMBLY.get("job_dir") or "") == os.path.normcase(d):
                return {"ok": False, "error": "Этот ролик сейчас монтируется в фоне — дождитесь конца или остановите монтаж."}
            if (STATE["running"] or STATE.get("queue_active")) and STATE.get("job_dir") and \
                    os.path.normcase(STATE["job_dir"]) == os.path.normcase(d):
                return {"ok": False, "error": "Этот ролик сейчас делается — сначала нажмите «Стоп»."}
        freed, video_error = pipeline.dir_size(d), None
        if with_video:
            res = (pipeline.read_json(os.path.join(d, "job.json"), {}) or {}).get("result")
            if res and os.path.isfile(res) and res.lower().endswith((".mp4", ".mov", ".mkv")):
                try:
                    freed += os.path.getsize(res)
                    os.remove(res)
                except OSError:
                    video_error = "Видео не удалилось — возможно, оно открыто в плеере."
        shutil.rmtree(d, ignore_errors=True)
        return {"ok": not os.path.isdir(d), "freed_mb": round(freed / 1048576), "video_error": video_error,
                "error": None if not os.path.isdir(d) else "Не удалось удалить папку (открыта в другой программе?)."}

    def storage_info(self):
        out, jobs = os.path.join(data_dir(), "output"), os.path.join(data_dir(), "jobs")
        mb = lambda p: round(pipeline.dir_size(p) / 1048576, 1) if os.path.isdir(p) else 0
        return {"output_mb": mb(out), "jobs_mb": mb(jobs)}

    def clear_jobs(self):
        """Удалить заготовки (картинки, озвучку, клипы) всех заданий. Готовые видео в output не трогаем."""
        with LOCK:
            if STATE["running"] or STATE["preparing"]:
                return {"ok": False, "error": "Сначала дождитесь окончания или нажмите «Стоп»."}
        jobs = os.path.join(data_dir(), "jobs")
        before = pipeline.dir_size(jobs) if os.path.isdir(jobs) else 0
        if os.path.isdir(jobs):
            for n in os.listdir(jobs):
                shutil.rmtree(os.path.join(jobs, n), ignore_errors=True)
        after = pipeline.dir_size(jobs) if os.path.isdir(jobs) else 0
        return {"ok": True, "freed_mb": round((before - after) / 1048576)}

    def install_update(self, url, version):
        """Автообновление: только если программа лежит в папке, куда можно писать."""
        if data_dir() != app_dir():
            return {"ok": False, "error": "noport"}
        with LOCK:
            if STATE["running"] or STATE["preparing"]:
                return {"ok": False, "error": "busy"}
            STATE["update"] = {"phase": "download", "done": 0, "total": 0, "version": version, "error": None}
        threading.Thread(target=run_update, args=(url, version), daemon=True).start()
        return {"ok": True}

    def update_state(self):
        with LOCK:
            return STATE.get("update")

    def estimate(self, opts):
        try:
            return estimate_plan(opts)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def js_error(self, msg):
        """Ошибка в окне (JavaScript) — в журнал программы, чтобы её было видно в отчёте."""
        pipeline.log(f"ошибка окна: {str(msg)[:600]}")
        return True

    def report(self):
        text, path = build_report()
        try:
            copied = set_clipboard(text)
        except Exception:
            copied = False
        return {"ok": True, "copied": copied, "path": path}

    def open_report(self):
        p = os.path.join(data_dir(), "report.txt")
        if os.path.exists(p):
            subprocess.Popen(["explorer", "/select,", p])
            return True
        return False


def script_title(path):
    """Название ролика по файлу сценария. Общее имя («сценарий.txt») ничего не говорит — тогда берём имя папки ролика."""
    stem = os.path.splitext(os.path.basename(path))[0].strip()
    if stem.lower().replace("ё", "е") in ("сценарий", "текст", "script", "guion", "texto", "text", "skript", "drehbuch", "scenariusz", "tekst", "новый текстовый документ"):
        stem = os.path.basename(os.path.dirname(os.path.abspath(path))).strip() or stem
    return stem[:120].strip()


def profiles_on(cfg):
    """Профили — включаемая опция в настройках. Пока её не трогали: включена только у тех, у кого профиль выбран."""
    v = cfg.get("profiles_on")
    return bool(cfg.get("profile")) if v is None else bool(v)


def on_drop(event):
    files = event.get("dataTransfer", {}).get("files", [])
    for f in files:
        path = f.get("pywebviewFullPath")
        if not path:
            continue
        if path.lower().endswith((".txt", ".md")):  # текст сценария — в поле сценария
            try:
                raw = open(path, "rb").read()
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("cp1251", errors="replace")
                WINDOW.evaluate_js(f"window.setScript({json.dumps(text)}, {json.dumps(script_title(path))})")
            except Exception:
                pass
        else:
            WINDOW.evaluate_js(f"window.setAudio({json.dumps(path)})")
        break


def on_loaded():
    try:
        zone = WINDOW.dom.get_element("#dropzone")
        if zone:
            zone.events.drop += on_drop
    except Exception:
        traceback.print_exc()


def on_closing():
    with LOCK:
        running = STATE["running"]
        upd = dict(STATE.get("update") or {})
    if running:
        ok = WINDOW.create_confirm_dialog("Kadro.Gen", "Видео ещё создаётся. Закрыть программу? Прогресс сохранится — "
                                                      "при следующем запуске того же mp3 работа продолжится."
                                          + (" Ролик, который монтируется в фоне, доделается сам." if assembly_busy() else ""))
        if not ok:
            return False
        pipeline.CANCEL.set()
    if upd.get("phase") == "ready" and upd.get("src") and data_dir() == app_dir():
        try:
            launch_helper(upd["src"])  # скачанное заранее обновление встанет, пока программа закрыта
        except Exception:
            traceback.print_exc()
    return True


def single_instance():
    """Вторая копия программы не открывается: одна общая config.json на два окна — путаница в настройках.
    Если Kadro.Gen уже запущен, показываем его окно и выходим."""
    import ctypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    global _MUTEX
    _MUTEX = k32.CreateMutexW(None, False, "KadroGen.SingleInstance")
    if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return True
    hwnd = u32.FindWindowW(None, "Kadro.Gen")
    if hwnd:
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(hwnd)
    return False


_MUTEX = None


def main():
    global WINDOW
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if "--apply-update" in sys.argv:
        i = sys.argv.index("--apply-update")
        apply_update(sys.argv[i + 1], sys.argv[i + 2] if len(sys.argv) > i + 2 else 0)
        return
    if not os.path.exists(CONFIG_PATH):
        save_cfg({})
    if len(sys.argv) > 1 and sys.argv[1] == "-m":
        return  # кто-то запустил exe как «python -m …» — это не наш сценарий, окно не открываем
    if "--engine" in sys.argv:  # «Контент завод» делает видео без окна (engine.py); мьютекс окна не нужен
        import engine
        try:
            engine.run(sys.argv[sys.argv.index("--engine") + 1])
        except BaseException:
            pass  # ошибка уже записана в файл статуса и журнал
        return
    if "--assemble" in sys.argv:  # фоновый монтаж ролика из очереди — без окна, отдельным процессом
        try:
            pipeline.assemble_from_spec(sys.argv[sys.argv.index("--assemble") + 1])
        except BaseException:
            traceback.print_exc()
        return
    if "--run" not in sys.argv and not single_instance():
        return
    cleanup_old_files()
    queue_load()
    threading.Thread(target=pipeline.prune_old_jobs, daemon=True).start()

    def auto_update():
        if data_dir() != app_dir() or not load_cfg().get("auto_update", True):
            return
        u = check_update()
        if u:
            prepare_update(u)
    threading.Thread(target=auto_update, daemon=True).start()
    if "--run" in sys.argv:
        def arg(name, default=None):
            return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default
        try:
            script = None
            if arg("--script"):
                with open(arg("--script"), encoding="utf-8-sig") as f:
                    script = f.read()
            out = pipeline.make_video(arg("--run"), provider=arg("--provider"), mode=arg("--mode", "images"),
                                      style_key=arg("--style"), use_refs="--refs" in sys.argv, subtitles="--subs" in sys.argv,
                                      profile=arg("--profile"), script_text=script, voice_file=arg("--run") if script else None)
            pipeline.log(f"RUN OK: {out}")
        except BaseException as e:
            pipeline.log(f"RUN FAILED: {type(e).__name__}: {e}")
            raise
        return
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
    WINDOW = webview.create_window(
        "Kadro.Gen", HTML_PATH, js_api=Api(),
        width=1280, height=820, min_size=(900, 640), text_select=True,
        background_color="#f3f5f8" if load_cfg().get("theme", "dark") == "light" else "#0a0d12", maximized=True,
    )
    WINDOW.events.loaded += on_loaded
    WINDOW.events.closing += on_closing
    webview.start(debug="--debug" in sys.argv)


if __name__ == "__main__":
    main()
