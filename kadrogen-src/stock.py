"""Стоки: живые видео и фото с Pexels / Pixabay и архивные снимки и хроника с Wikimedia Commons — вместо генерации
для части сцен (или для всех).

Для каждой выбранной сцены модель текстов пишет короткий английский поисковый запрос по её предложению и промпту
(и отмечает, историческая ли это сцена). Программа ищет на стоках горизонтальное видео не короче сцены или фото,
скачивает лучшее и кладёт его в проект как кадр сцены: фото → images/NNNN.png (дальше как обычная картинка: движение,
эффекты), видео → videos/NNNN.mp4 (как оживлённый клип: обрезка под сцену, наезд на хвост) + кадр из него в images.
Не нашлось — сцена генерируется как обычно. Использованные клипы запоминаются (data/stock_used.json) и не повторяются.

Лицензии: Pexels и Pixabay — бесплатно для своих роликов, в т.ч. монетизированных, без указания автора.
С Commons берутся только файлы в общественном достоянии (Public domain / CC0), чтобы не нужно было указывать авторов.
"""
import json
import os
import re
import subprocess
import threading
import time

import requests

UA = "KadroGen/1.7 (stock footage for the user's own videos)"
SOURCES = ("pexels", "pixabay", "openverse", "commons", "archive_org")
SOURCE_NAMES = {"pexels": "Pexels", "pixabay": "Pixabay", "openverse": "Openverse", "commons": "Wikimedia Commons (архив)",
                "archive_org": "Internet Archive (хроника)"}
ARCHIVES = ("archive_org", "commons")   # архив: для исторических сцен — первыми, для остальных — последними
NO_KEY = ("openverse", "commons", "archive_org")
ARCHIVE_SECONDS = 5.0                    # из старого фильма берём кусок не длиннее 5 с
KEYS = {"pexels": "pexels_api_key", "pixabay": "pixabay_api_key"}
_USED_LOCK = threading.Lock()


def settings(cfg):
    """cfg["stock"] → {"share" 0..100, "media" both|video|photo, "sources" [...], "archive" bool}."""
    raw = cfg.get("stock") if isinstance(cfg.get("stock"), dict) else {}
    try:
        share = max(0, min(100, int(round(float(raw.get("share") or 0)))))
    except (TypeError, ValueError):
        share = 0
    media = raw.get("media") if raw.get("media") in ("both", "video", "photo") else "both"
    src = [s for s in (raw.get("sources") or ["pexels", "pixabay"]) if s in SOURCES]
    on = bool(raw.get("on", share > 0))  # галочка «Использовать стоки»: выключили — настройки помнятся, но не применяются
    return {"on": on, "share": share, "media": media, "sources": src, "archive": bool(raw.get("archive", "commons" in src)),
            "verify": bool(raw.get("verify", True)), "select": bool(raw.get("select", True)), "check": bool(raw.get("check", True)),
            "active": on and share > 0}


def keys_of(cfg):
    return {s: str(cfg.get(k) or "").strip() for s, k in KEYS.items()}


def usable_sources(st, keys):
    """Источники, которыми можно пользоваться: у Pexels и Pixabay нужен ключ, у Commons — нет."""
    out = [s for s in st["sources"] if s in NO_KEY or keys.get(s)]
    if st["archive"]:
        out += [a for a in ARCHIVES if a not in out]
    else:
        out = [s for s in out if s not in ARCHIVES]
    return out


def source_order(srcs, historic):
    rest = [x for x in srcs if x not in ARCHIVES]
    arch = [x for x in ARCHIVES if x in srcs]
    return arch + rest if historic else rest + arch


def pick_scenes(scenes, share):
    """Какие сцены берём со стоков: share % равномерно по ролику (100 — все)."""
    if share >= 100:
        return [s["index"] for s in scenes]
    if share <= 0:
        return []
    out = []
    for k, s in enumerate(scenes):
        if int((k + 1) * share / 100) > int(k * share / 100):
            out.append(s["index"])
    return out


# ---------------------------------------------------------------- запросы

_STOP = set("a an the of in on at to with and or for from by into over under near is are was were be this that these those "
            "his her their its very ultra realistic photo photograph image cinematic shot frame scene style film black white "
            "sepia vintage 16 9 1920 1080 hd 4k 8k detailed high quality no modern camera movement wide general view".split())


def fallback_query(scene):
    """Без модели текстов: первые значимые английские слова промпта."""
    words = re.findall(r"[A-Za-z][A-Za-z\-']+", str(scene.get("prompt") or ""))
    keep = [w.lower() for w in words if w.lower() not in _STOP and len(w) > 2][:5]
    return " ".join(keep)


QUERY_SYSTEM = (
    "You pick stock footage for a narrated video. For each scene you get its narration sentence and the image prompt, "
    "and the main topic of the whole video. Return a short English search query for stock sites (2-5 words, concrete visible things: "
    "objects, places, actions; no names of people, no years, no style words like cinematic or vintage). "
    "IMPORTANT: if the sentence is abstract or general, keep the main subject of the video topic in the query "
    "(topic 'hedgehog': 'hedgehog garden', not 'winter preparation'). "
    "Also set historic=true if the scene shows the past (before ~1970: old photos, newsreels, archive), else false. "
    "Also give q2: a different search query for the SAME main subject but another look (another angle, action or setting), "
    "so that different clips are found for neighbouring scenes. "
    "Also give subj: the ONE main thing that must be visible on screen, 1-2 English words (a species, object or place, e.g. 'great tit', 'hedgehog', 'old lighthouse'); "
    "if the sentence is abstract, use the main subject of the video topic. subj must not be a style or an adjective alone. "
    'Answer JSON: {"items": [{"i": <scene number>, "q": "<query>", "q2": "<other query>", "subj": "<main subject>", "historic": true|false}]}'
)


def make_queries(llm, scenes, log=print, topic=""):
    """{index: (query, historic)} — пачками по 40 сцен; модель не ответила — запрос из промпта."""
    out = {}
    for b in range(0, len(scenes), 40):
        chunk = scenes[b:b + 40]
        listing = (f"Video topic: {topic[:400]}\n" if topic else "") + "\n".join(f"{s['index'] + 1}. narration: {str(s.get('text') or '')[:300]} | prompt: {str(s.get('prompt') or '')[:300]}"
                            for s in chunk)
        got = {}
        if llm is not None:
            try:
                resp = llm.chat_json(QUERY_SYSTEM, listing, max_tokens=60 * len(chunk) + 300)
                for it in (resp or {}).get("items") or []:
                    try:
                        i = int(it.get("i")) - 1
                    except (TypeError, ValueError):
                        continue
                    q = " ".join(str(it.get("q") or "").split())[:80]
                    q2 = " ".join(str(it.get("q2") or "").split())[:80]
                    subj = " ".join(str(it.get("subj") or "").split())[:40]
                    if q:
                        got[i] = (q, bool(it.get("historic")), q2, subj)
            except Exception as e:
                log(f"стоки: запросы от модели не получены ({str(e)[:120]}) — беру слова из промптов")
        for s in chunk:
            out[s["index"]] = got.get(s["index"]) or (fallback_query(s), False, "", "")
    return out


# ---------------------------------------------------------------- поиск

_GAP = {"pixabay.com": 0.75, "api.pexels.com": 1.0}   # пауза между запросами к одному стоку: у Pixabay лимит ~100 в минуту
_NEXT_OK = {}
_THROTTLE = threading.Lock()


def _throttle(url):
    from urllib.parse import urlparse
    host = urlparse(url).netloc
    gap = _GAP.get(host, 0.4)
    with _THROTTLE:
        now = time.time()
        at = max(now, _NEXT_OK.get(host, 0.0))
        _NEXT_OK[host] = at + gap
    if at > now:
        time.sleep(at - now)


def _get(url, params=None, headers=None, timeout=25):
    h = {"User-Agent": UA}
    h.update(headers or {})
    for attempt in range(4):
        _throttle(url)
        r = requests.get(url, params=params, headers=h, timeout=timeout)
        if r.status_code == 429 and attempt < 3:  # лимит запросов: ждём окно и повторяем, а не считаем «ничего не найдено»
            time.sleep(25 * (attempt + 1))
            continue
        if r.status_code == 429:
            raise RuntimeError("лимит запросов стока (429)")
        r.raise_for_status()
        return r.json()


def _slug_desc(url):
    """Описание из ссылки Pexels: .../video/brown-hedgehog-in-the-grass-12345/ → «brown hedgehog in the grass»."""
    m = re.search(r"/(?:video|photo)/([^/]+?)-?\d*/?$", str(url or ""))
    return re.sub(r"[-_]+", " ", re.sub(r"-\d+$", "", m.group(1))).strip() if m else ""


MIN_VIDEO_W = 960    # уже не берём: растянутый вдвое клип в ролике заметно мыльный
GOOD_VIDEO_W = 1280  # от этой ширины клип «нормальный»; 960–1279 — запасной, идёт после нормальных


def search_pexels(key, q, kind, page=1):
    if kind == "video":
        data = _get("https://api.pexels.com/videos/search", {"query": q, "orientation": "landscape", "per_page": 40, "size": "small", "page": page},
                    {"Authorization": key})
        out = []
        for v in data.get("videos") or []:
            files = [f for f in v.get("video_files") or [] if (f.get("file_type") == "video/mp4" and (f.get("width") or 0) >= MIN_VIDEO_W
                                                                and (f.get("width") or 0) >= (f.get("height") or 1))]
            if not files:
                continue
            f = min(files, key=lambda f: abs((f.get("width") or 0) - 1920))
            out.append({"src": "pexels", "id": str(v.get("id")), "kind": "video", "url": f["link"], "w": f.get("width"), "h": f.get("height"),
                        "dur": float(v.get("duration") or 0), "page": v.get("url"), "author": (v.get("user") or {}).get("name", ""),
                        "desc": _slug_desc(v.get("url")), "small": (f.get("width") or 0) < GOOD_VIDEO_W})
        out.sort(key=lambda c: c["small"])
        return out
    data = _get("https://api.pexels.com/v1/search", {"query": q, "orientation": "landscape", "per_page": 40, "page": page}, {"Authorization": key})
    return [{"src": "pexels", "id": str(p.get("id")), "kind": "photo", "url": (p.get("src") or {}).get("large2x") or (p.get("src") or {}).get("original"),
             "w": p.get("width"), "h": p.get("height"), "page": p.get("url"), "author": p.get("photographer", ""),
             "desc": " ".join(x for x in (str(p.get("alt") or ""), _slug_desc(p.get("url"))) if x)}
            for p in data.get("photos") or [] if (p.get("width") or 0) >= (p.get("height") or 1)]


def _pix_bad(h):
    """Отсев мусора Pixabay (как в офисе): низкое качество, сделано нейросетью, не для всех возрастов — не берём."""
    return bool(h.get("isLowQuality") or h.get("isAiGenerated") or h.get("isGRated") is False)


def search_pixabay(key, q, kind, page=1):
    if kind == "video":
        data = _get("https://pixabay.com/api/videos/", {"key": key, "q": q[:100], "per_page": 50, "page": page, "safesearch": "true"})
        out = []
        for v in data.get("hits") or []:
            if _pix_bad(v):
                continue
            vs = v.get("videos") or {}
            f = next((vs[k] for k in ("large", "medium", "small") if (vs.get(k) or {}).get("url") and (vs[k].get("width") or 0) >= MIN_VIDEO_W), None)
            if not f or (f.get("width") or 0) < (f.get("height") or 1):
                continue
            out.append({"src": "pixabay", "id": str(v.get("id")), "kind": "video", "url": f["url"], "w": f.get("width"), "h": f.get("height"),
                        "dur": float(v.get("duration") or 0), "page": v.get("pageURL"), "author": v.get("user", ""), "desc": str(v.get("tags") or ""),
                        "small": (f.get("width") or 0) < GOOD_VIDEO_W})
        out.sort(key=lambda c: c["small"])  # мелкие (960–1279) — после нормальных
        return out
    data = _get("https://pixabay.com/api/", {"key": key, "q": q[:100], "image_type": "photo", "orientation": "horizontal", "per_page": 50, "page": page,
                                             "safesearch": "true"})
    return [{"src": "pixabay", "id": str(p.get("id")), "kind": "photo", "url": p.get("largeImageURL"), "w": p.get("imageWidth"),
             "h": p.get("imageHeight"), "page": p.get("pageURL"), "author": p.get("user", ""), "desc": str(p.get("tags") or "")}
            for p in data.get("hits") or [] if p.get("largeImageURL") and not _pix_bad(p)]


_PD = re.compile(r"^(public domain|pd\b|pd-|cc0|cc-zero|no restrictions)", re.I)


def search_commons(q, kind):
    """Wikimedia Commons — только общественное достояние (Public domain / CC0): архивные фото и хроника."""
    ft = "video" if kind == "video" else "bitmap"
    data = _get("https://commons.wikimedia.org/w/api.php", {
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"{q} filetype:{ft}", "gsrnamespace": 6,
        "gsrlimit": 20, "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": 1920})
    out = []
    for p in ((data.get("query") or {}).get("pages") or {}).values():
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        lic = str((meta.get("LicenseShortName") or {}).get("value") or "")
        if not _PD.search(lic.strip()):
            continue
        w, h = ii.get("width") or 0, ii.get("height") or 0
        if w < 800 or w < h:
            continue
        if kind == "video":
            if not str(ii.get("mime") or "").startswith("video/"):
                continue
            out.append({"src": "commons", "id": str(p.get("pageid")), "kind": "video", "url": ii.get("url"), "w": w, "h": h,
                        "dur": float(ii.get("duration") or 0), "page": ii.get("descriptionurl"), "author": lic, "desc": str(p.get("title") or "")[5:]})
        else:
            out.append({"src": "commons", "id": str(p.get("pageid")), "kind": "photo", "url": ii.get("thumburl") or ii.get("url"),
                        "w": w, "h": h, "page": ii.get("descriptionurl"), "author": lic, "desc": str(p.get("title") or "")[5:]})
    return out


def search_openverse(q, kind):
    """Openverse (WordPress): свободные фото — только CC0 и общественное достояние, ключ не нужен."""
    if kind != "photo":
        return []
    data = _get("https://api.openverse.org/v1/images/", {"q": q[:200], "license": "cc0,pdm", "aspect_ratio": "wide", "page_size": 20})
    out = []
    for r in data.get("results") or []:
        w, h = r.get("width") or 0, r.get("height") or 0
        if (w and w < 1000) or (w and h and w < h) or not r.get("url"):
            continue
        out.append({"src": "openverse", "id": str(r.get("id")), "kind": "photo", "url": r["url"], "w": w, "h": h,
                    "page": r.get("foreign_landing_url"), "author": str(r.get("license") or ""),
                    "desc": " ".join([str(r.get("title") or "")] + [str(t.get("name") or "") for t in (r.get("tags") or [])[:8]])})
    return out


def _secs(v):
    """Длительность из метаданных archive.org: «623.4» или «10:23» / «1:02:03»."""
    try:
        if ":" in str(v):
            t = 0.0
            for part in str(v).split(":"):
                t = t * 60 + float(part)
            return t
        return float(v or 0)
    except ValueError:
        return 0.0


def search_archive_org(q, kind):
    """Internet Archive: старые фильмы и кинохроника в общественном достоянии (Prelinger и др.).
    Фильм длинный — берём из него кусок до ARCHIVE_SECONDS с (3 места на фильм), качаем только этот кусок."""
    if kind != "video":
        return []
    from urllib.parse import quote
    data = _get("https://archive.org/advancedsearch.php", {
        "q": f"({q}) AND mediatype:movies AND (collection:prelinger OR licenseurl:*publicdomain*)",
        "fl[]": ["identifier", "title"], "rows": 10, "output": "json"})
    out = []
    for d in ((data.get("response") or {}).get("docs") or [])[:5]:
        ident, title = d.get("identifier"), str(d.get("title") or "")
        if not ident:
            continue
        try:
            md = _get(f"https://archive.org/metadata/{quote(ident)}")
        except Exception:
            continue
        mp4 = [f for f in md.get("files") or [] if str(f.get("name", "")).lower().endswith(".mp4")]
        if not mp4:
            continue
        f = max(mp4, key=lambda f: int(f.get("size") or 0))
        w, h = int(float(f.get("width") or 0)), int(float(f.get("height") or 0))
        if w and h and w < h:
            continue
        length = _secs(f.get("length")) or _secs((md.get("metadata") or {}).get("runtime"))
        url = f"https://archive.org/download/{quote(ident)}/{quote(f['name'])}"
        spots = [length * x for x in (0.2, 0.45, 0.7)] if length > 3 * ARCHIVE_SECONDS else [0.0]
        for st in spots:
            out.append({"src": "archive_org", "id": f"{ident}@{int(st)}", "kind": "video", "url": url, "seg": [round(st, 1), ARCHIVE_SECONDS],
                        "dur": ARCHIVE_SECONDS, "w": w, "h": h, "page": f"https://archive.org/details/{ident}", "author": "public domain",
                        "desc": title})
    return out


PAGED = ("pexels", "pixabay")   # у этих стоков есть вторая страница результатов


def search(source, keys, q, kind, page=1):
    if source == "pexels":
        return search_pexels(keys["pexels"], q, kind, page)
    if source == "pixabay":
        return search_pixabay(keys["pixabay"], q, kind, page)
    if page > 1:
        return []
    if source == "openverse":
        return search_openverse(q, kind)
    if source == "archive_org":
        return search_archive_org(q, kind)
    return search_commons(q, kind)


# ---------------------------------------------------------------- использованные

def _used_path(data_dir):
    return os.path.join(data_dir, "stock_used.json")


def load_used(data_dir):
    try:
        with open(_used_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_used(data_dir, cand, job):
    with _USED_LOCK:
        d = load_used(data_dir)
        d[f"{cand['src']}:{cand['id']}"] = {"job": job, "at": int(time.time())}
        tmp = _used_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _used_path(data_dir))


# ---------------------------------------------------------------- скачивание

def _download(url, path, timeout=120):
    tmp = path + ".part"
    with requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
    os.replace(tmp, path)
    return path


def save_photo(cand, img_path):
    from PIL import Image
    raw = img_path + ".dl"
    _download(cand["url"], raw)
    try:
        im = Image.open(raw).convert("RGB")
        if im.width > 2560:
            im = im.resize((2560, int(im.height * 2560 / im.width)), Image.LANCZOS)
        im.save(img_path)
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass


def save_video(cand, vid_path, img_path, ffmpeg, creationflags=0):
    """Клип в videos/NNNN.mp4 (не mp4 — перекодируем в h264) и его средний кадр в images/NNNN.png для окна."""
    if cand.get("seg"):  # кусок из длинного фильма (архив): ffmpeg берёт только его, весь фильм не качаем
        ss, t = cand["seg"]
        tmp = vid_path + ".part.mp4"
        r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{float(ss):.2f}", "-t", f"{float(t):.2f}", "-user_agent", UA, "-i", cand["url"],
                            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                            "-vf", "scale='min(1920,iw)':-2", tmp], capture_output=True, creationflags=creationflags, timeout=300)
        if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 2000:
            raise RuntimeError("ffmpeg: " + r.stderr.decode(errors="replace")[:200])
        os.replace(tmp, vid_path)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{float(t) / 2:.2f}", "-i", vid_path, "-frames:v", "1", img_path],
                       capture_output=True, creationflags=creationflags)
        return
    ext = os.path.splitext(cand["url"].split("?")[0])[1].lower() or ".mp4"
    raw = vid_path + ".dl" + ext
    _download(cand["url"], raw, timeout=300)
    try:
        if ext == ".mp4":
            os.replace(raw, vid_path)
        else:
            r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", raw, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                                "-pix_fmt", "yuv420p", "-vf", "scale='min(1920,iw)':-2", vid_path], capture_output=True, creationflags=creationflags)
            if r.returncode != 0:
                raise RuntimeError("ffmpeg: " + r.stderr.decode(errors="replace")[:200])
        mid = max(0.0, min(float(cand.get("dur") or 2) / 2, 4.0))
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{mid:.2f}", "-i", vid_path, "-frames:v", "1", img_path],
                       capture_output=True, creationflags=creationflags)
    finally:
        if os.path.exists(raw):
            try:
                os.remove(raw)
            except OSError:
                pass


# ---------------------------------------------------------------- проверка кадра нейросетью-зрителем

VERIFY_SYSTEM = (
    "Ты подбираешь стоковый кадр для видеоролика. Тебе дано предложение закадрового текста, описание желаемого кадра и сам кадр. "
    "Реши, годится ли кадр как иллюстрация к этому предложению. ПОДХОДИТ (ok=true), если по смыслу та же тема: те же предметы, место, "
    "действие или эпоха; точного совпадения мелких деталей не нужно. НЕ ПОДХОДИТ (ok=false), если: на кадре другая тема, другой предмет или место; "
    "виден крупный текст, логотип или водяной знак; современная съёмка там, где речь явно об истории (и наоборот); кадр случайный или абстрактный. "
    'Ответ строго JSON: {"ok": true|false, "why": "по-русски, до 10 слов"}')


def verify_still(client, scene, still_path):
    """→ (ok, почему). Любая ошибка проверки — кадр годится (проверка не должна валить ролик)."""
    try:
        user = (f"Закадровый текст: {str(scene.get('text') or '')[:300]}\n"
                f"Описание желаемого кадра: {str(scene.get('raw_prompt') or scene.get('prompt') or '')[:300]}\nОцени кадр.")
        j = client.see_json(VERIFY_SYSTEM, user, still_path)
        return bool(j.get("ok", True)), str(j.get("why") or "")[:80]
    except Exception:
        return True, ""


# ---------------------------------------------------------------- отбор по описанию клипа (без картинок и ключа зрителя)

CHOOSE_SYSTEM = (
    "Ты подбираешь стоковый клип для видеоролика. Дано: тема ролика, предложение закадрового текста и список кандидатов — у каждого "
    "только текстовое описание (теги или название). Выбери кандидатов, которые по описанию подходят как иллюстрация к ЭТОМУ предложению "
    "в рамках темы ролика: на кадре должно быть то, о чём говорится, или близкая по смыслу сцена из той же темы. "
    "НЕ подходят: другая тема (спорт, телефоны, технологии, города, море, если ролик про другое), абстрактные фоны, «зелёный экран», "
    "случайные кадры, не связанные с предложением. Лучше не выбрать ничего, чем взять не то. "
    'Ответ строго JSON: {"fit": [номера кандидатов от самого подходящего; пустой список, если ничего не подходит]}')


def _words(text):
    return [w for w in re.findall(r"[a-z]{3,}", str(text or "").lower())]


def lexical_ok(query, desc):
    """Без модели: у клипа есть описание — в нём должно встретиться хотя бы одно слово запроса (по первым 5 буквам)."""
    if not str(desc or "").strip():
        return True
    d = {w[:5] for w in _words(desc)}
    ws = [w for w in _words(query) if len(w) > 3]
    return any(w[:5] in d for w in ws) if ws else True


def _parse_fit(resp):
    """Номера кандидатов (с нуля) из ответа модели; None — ответ не похож на ответ. Пустой список — модель явно сказала «ничего»."""
    val = None
    if isinstance(resp, dict):
        for k in ("fit", "choose", "chosen", "selected", "answer", "result", "indices", "ids", "best"):
            if k in resp:
                val = resp[k]
                break
    elif isinstance(resp, list):
        val = resp
    if val is None:
        return None
    if isinstance(val, (int, float)):
        val = [val]
    if isinstance(val, str):
        val = re.findall(r"\d+", val)
    if not isinstance(val, list):
        return None
    out = []
    for x in val:
        m = re.search(r"-?\d+", str(x))
        if m:
            out.append(int(m.group()) - 1)
    return out


def make_chooser(llm, topic="", log=print):
    """choose(scene, query, cands) → кандидаты, годные по описанию, лучшие первыми. Нет модели — отсев по словам запроса."""
    def choose(scene, query, cands):
        cands = [c for c in cands if lexical_ok(query, c.get("desc"))]
        if llm is None or not cands:
            return cands
        subj = str(scene.get("_subj") or "").strip()
        out = []
        for b in range(0, min(len(cands), 40), 10):  # пачками по 10: модель не теряется в длинном списке
            part = cands[b:b + 10]
            listing = "\n".join(f"{k + 1}. {str(c.get('desc') or '(без описания)')[:140]}" for k, c in enumerate(part))
            user = (f"Тема ролика: {topic[:300]}\nПредложение: {str(scene.get('text') or '')[:300]}\nПоисковый запрос: {query}\n"
                    + (f"Главный объект кадра: {subj}. Клип, где вместо него другое животное, растение или предмет (другая птица, другой зверь), НЕ подходит.\n" if subj else "")
                    + f"Кандидаты:\n{listing}")
            try:
                resp = llm.chat_json(CHOOSE_SYSTEM, user, max_tokens=120)
                fit = _parse_fit(resp)
                if fit is None:  # ответ не разобрали — это не «ничего не подходит»: берём прошедших отсев по словам
                    log(f"стоки: отбор по описанию ответил непонятно ({str(resp)[:80]}) — беру по порядку")
                    out += part
                else:
                    out += [part[k] for k in fit if 0 <= k < len(part)]
            except Exception as e:
                log(f"стоки: отбор по описанию не ответил ({str(e)[:100]}) — беру по порядку")
                out += part
        return out
    return choose


# ---------------------------------------------------------------- подбор: кандидаты → скачать → проверить

_REC_LOCK = threading.Lock()


def _rm(*paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


class _Run:
    """Общее состояние одного прогона (кэш поиска, занятые клипы, негодные источники) — для параллельной работы по сценам."""

    def __init__(self, cfg, data_dir, log=print, ffmpeg="ffmpeg", creationflags=0, verify=None, choose=None, job=""):
        self.st = settings(cfg)
        self.keys = keys_of(cfg)
        self.srcs = usable_sources(self.st, self.keys)
        self.data_dir, self.log, self.ffmpeg, self.flags, self.verify, self.choose = data_dir, log, ffmpeg, creationflags, verify, choose
        self.lock = threading.Lock()
        self.cache, self.dead = {}, set()
        self.stats = {"search": 0, "fail": 0, "found": 0, "pool": 0, "fit": 0}
        # не повторяем клипы внутри одного ролика; в других роликах тот же клип брать можно (на узкую тему стоков иначе не хватает)
        self.used = {k for k, v in load_used(data_dir).items() if isinstance(v, dict) and v.get("job") == job}

    def _search(self, src, q, kind, page=1):
        ck = (src, q, kind, page)
        with self.lock:
            if ck in self.cache:
                return self.cache[ck]
            self.stats["search"] += 1
        try:
            res = search(src, self.keys, q, kind, page)
        except Exception as e:
            self.log(f"стоки: {SOURCE_NAMES[src]} «{q}» — {str(e)[:120]}")
            with self.lock:
                self.stats["fail"] += 1
                if "401" in str(e) or "403" in str(e):
                    self.dead.add(src)  # ключ не подходит — дальше этот сток не спрашиваем
            return []  # сбой не запоминаем: следующая сцена с таким запросом спросит снова
        with self.lock:
            self.cache[ck] = res
            self.stats["found"] += len(res)
        return res

    def candidates(self, q, historic, dur, alt=""):
        for qq in [x for x in (q, alt) if x]:
            yield from self._candidates(qq, historic, dur)

    def _candidates(self, q, historic, dur):
        kinds = {"video": ["video"], "photo": ["photo"], "both": ["video", "photo"]}[self.st["media"]]
        for kind in kinds:  # сначала видео со всех источников, потом фото
            for src in source_order(self.srcs, historic):
                if src in self.dead:
                    continue
                for page in ((1, 2) if src in PAGED else (1,)):  # вторая страница — только если первой не хватило
                    cands = [c for c in self._search(src, q, kind, page) if c.get("url")]
                    if kind == "video":
                        cands = [c for c in cands if (c.get("dur") or 0) >= dur] or cands
                    yield from cands

    def fetch(self, scene, q, historic, tmp_dir, skip=(), tries=3, alt="", subj=""):
        """→ (cand, tmp_video, tmp_image) или None. Файлы лежат во временной папке, пока кадр не проверен."""
        i = scene["index"]
        os.makedirs(tmp_dir, exist_ok=True)
        tv, ti = os.path.join(tmp_dir, f"{i:04d}.mp4"), os.path.join(tmp_dir, f"{i:04d}.png")
        n = 0
        dur = float(scene.get("duration") or 0)
        scene = dict(scene, _subj=subj)
        if self.st.get("select", True):
            # запрос по этапам: свой, запасной, потом всё короче — но главный объект остаётся всегда (синица не станет орлом)
            stages = [x for x in (q, alt) if x]
            if subj:
                rest = [w for w in q.split() if w.lower() not in subj.lower().split()]
                for v in (" ".join([subj] + rest[:1]), subj):
                    if v and v not in stages:
                        stages.append(v)
            seen, stream = set(), []
            for si, qq in enumerate(stages):
                pool = []
                for c in self._candidates(qq, historic, dur):
                    key = f"{c['src']}:{c['id']}"
                    with self.lock:
                        if key in self.used or key in skip:
                            continue
                    if key in seen:
                        continue
                    seen.add(key)
                    if si >= 2 and subj and not lexical_ok(subj, c.get("desc")):
                        continue  # на расширенном запросе описание обязано называть главный объект
                    pool.append(c)
                    if len(pool) >= 30:
                        break
                with self.lock:
                    self.stats["pool"] += len(pool)
                    if si >= 2 and pool:
                        self.stats["wide"] = self.stats.get("wide", 0) + 1
                if not pool:
                    continue
                if self.choose is not None:
                    stream = self.choose(scene, qq, pool)
                else:
                    stream = [c for c in pool if lexical_ok(qq, c.get("desc"))]
                if stream:
                    break
            stream = sorted(stream, key=lambda c: bool(c.get("small")))  # мелкие клипы — только если нормальных не нашлось
            with self.lock:
                self.stats["fit"] += len(stream)
            if not stream:
                self.log(f"стоки: сцена {i + 1} «{q}» — по описаниям ничего подходящего (кандидатов было {len(seen)}, запросов {len(stages)})")
                return None
        else:
            stream = self.candidates(q, historic, dur, alt)
        for c in stream:
            key = f"{c['src']}:{c['id']}"
            with self.lock:
                if key in self.used or key in skip:
                    continue
                self.used.add(key)  # занят сразу: параллельные сцены не возьмут тот же клип
            n += 1
            try:
                if c["kind"] == "video":
                    save_video(c, tv, ti, self.ffmpeg, self.flags)
                else:
                    save_photo(c, ti)
            except Exception as e:
                self.log(f"стоки: сцена {i + 1} — не скачалось ({str(e)[:100]})")
                _rm(tv, ti)
                if n >= tries:
                    break
                continue
            if self.verify is not None and os.path.exists(ti):
                ok, why = self.verify(scene, ti)
                if not ok:
                    self.log(f"стоки: сцена {i + 1} «{q}» — кадр не подходит ({why or 'не по теме'}), беру следующий")
                    _rm(tv, ti)
                    if n >= tries:
                        break
                    continue
            return c, tv, ti
        return None


def _install(job_dir, i, cand, tv, ti):
    img_dir, vid_dir = os.path.join(job_dir, "images"), os.path.join(job_dir, "videos")
    os.makedirs(img_dir, exist_ok=True)
    os.replace(ti, os.path.join(img_dir, f"{i:04d}.png"))
    if cand["kind"] == "video":
        os.makedirs(vid_dir, exist_ok=True)
        os.replace(tv, os.path.join(vid_dir, f"{i:04d}.mp4"))
    else:
        _rm(tv)


def _commit(job_dir, data_dir, i, cand, q, historic, tried=()):
    mark_used(data_dir, cand, os.path.basename(job_dir))
    with _REC_LOCK:
        rec = record(job_dir)
        rec[str(i)] = {"src": cand["src"], "id": cand["id"], "kind": cand["kind"], "q": q, "page": cand.get("page"),
                       "author": cand.get("author"), "historic": bool(historic), "tried": list(tried)[-30:],
                       "small": bool(cand.get("small")), "w": cand.get("w"), "h": cand.get("h")}
        _save_rec(job_dir, rec)
        _set_img_state(job_dir, i, {"ok": True, "model": f"stock:{cand['src']}:{cand['kind']}"})


# ---------------------------------------------------------------- главное

def fill(cfg, scenes, job_dir, data_dir, llm=None, progress=None, log=print, ffmpeg="ffmpeg", creationflags=0, check_cancel=None, verify=None, topic=""):
    """Подобрать стоки для части сцен. → {index: путь к видео со стока}. Фото со стока ложатся в images как обычные картинки.
    verify(scene, still) → (ok, why): нейросеть-зритель смотрит кадр; не подошёл — следующий кандидат, а если все не подошли — сцена генерируется."""
    topic = topic or " ".join(str(s.get("text") or "") for s in scenes[:12])[:400]
    run = _Run(cfg, data_dir, log, ffmpeg, creationflags, verify, make_chooser(llm, topic, log), os.path.basename(job_dir))
    st = run.st
    if not st["active"]:
        return {}
    if not run.srcs:
        log("стоки: нет ключа ни Pexels, ни Pixabay и не включены Openverse / архив — сцены будут сгенерированы")
        return {}
    img_dir, vid_dir = os.path.join(job_dir, "images"), os.path.join(job_dir, "videos")
    os.makedirs(img_dir, exist_ok=True)
    rec = record(job_dir)
    stock_vids = {int(i): os.path.join(vid_dir, f"{int(i):04d}.mp4") for i, r in rec.items()
                  if r.get("kind") == "video" and os.path.exists(os.path.join(vid_dir, f"{int(i):04d}.mp4"))}
    want = set(pick_scenes(scenes, st["share"]))
    todo = [s for s in scenes if s["index"] in want and str(s["index"]) not in rec
            and not os.path.exists(os.path.join(img_dir, f"{s['index']:04d}.png"))]
    if not todo:
        return stock_vids
    say = (lambda d, n, m: progress("images", d, n, m)) if progress else (lambda *a: None)
    say(0, len(todo), f"стоки: подбираю запросы для {len(todo)} сцен ({', '.join(SOURCE_NAMES[s] for s in run.srcs)})"
        + (", кадры проверяет нейросеть-зритель" if verify else ""))
    queries = make_queries(llm, todo, log, topic)
    tmp_dir = os.path.join(job_dir, "_stk")
    counter = {"done": 0, "got": 0}

    def work(s):
        if check_cancel:
            check_cancel()
        i = s["index"]
        q, historic, alt, subj = (tuple(queries.get(i) or ()) + ("", "", "", ""))[:4] if queries.get(i) else (fallback_query(s), False, "", "")
        if not q:
            return
        r = run.fetch(s, q, historic, tmp_dir, alt=alt, subj=subj)
        if r is None:
            log(f"стоки: сцена {i + 1} «{q}» — подходящего не нашлось, будет генерация")
        else:
            cand, tv, ti = r
            _install(job_dir, i, cand, tv, ti)
            _commit(job_dir, data_dir, i, cand, q, historic)
            with run.lock:
                counter["got"] += 1
                if cand["kind"] == "video":
                    stock_vids[i] = os.path.join(vid_dir, f"{i:04d}.mp4")
        with run.lock:
            counter["done"] += 1
            d = counter["done"]
        if r is not None:
            say(d, len(todo), f"стоки: сцена {i + 1} — {SOURCE_NAMES[r[0]['src']]}, {'видео' if r[0]['kind'] == 'video' else 'фото'} «{q}»")

    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for f in [ex.submit(work, s) for s in todo]:
            f.result()
    try:
        os.rmdir(tmp_dir)
    except OSError:
        pass
    stt = run.stats
    log(f"стоки: взято {counter['got']} из {len(todo)} сцен, остальные будут сгенерированы · поисков {stt['search']} (сбоев {stt['fail']}), "
        f"найдено клипов {stt['found']}, в пуле {stt['pool']}, прошло отбор {stt['fit']}, "
        f"сцен с расширенным запросом {stt.get('wide', 0)}")
    return stock_vids


def check_key(source, key):
    """Проверка ключа из окна: один пробный запрос."""
    try:
        if source == "pexels":
            search_pexels(key, "nature", "photo")
        elif source == "pixabay":
            search_pixabay(key, "nature", "photo")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


# ---------------------------------------------------------------- замена одного кадра из окна просмотра

def record(job_dir):
    try:
        with open(os.path.join(job_dir, "stock.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_rec(job_dir, rec):
    with open(os.path.join(job_dir, "stock.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)


def _set_img_state(job_dir, i, val):
    p = os.path.join(job_dir, "images.json")
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if val is None:
        st.pop(str(i), None)
    else:
        st[str(i)] = val
    with open(p, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


def replace(cfg, job_dir, data_dir, scene, query=None, ffmpeg="ffmpeg", creationflags=0, log=print, clear=None, verify=None, historic=None, llm=None, topic=""):
    """Заменить кадр сцены кадром со стока: по запросу сцены (или своему), без уже взятых. Сцена может быть и стоковой, и сгенерированной.
    Старые файлы сцены (clear) убираются только когда новый кадр найден, скачан и подошёл — иначе остаётся как было."""
    run = _Run(cfg, data_dir, log, ffmpeg, creationflags, verify, make_chooser(llm, topic, log), os.path.basename(job_dir))
    if not run.srcs:
        return {"ok": False, "error": "Нет ключа ни Pexels, ни Pixabay и не включены Openverse / архив — откройте «Стоки» на шаге «Картинки»."}
    i = scene["index"]
    old = record(job_dir).get(str(i)) or {}
    q = " ".join(str(query or old.get("q") or fallback_query(scene)).split())[:80]
    if not q:
        return {"ok": False, "error": "Пустой запрос."}
    hist = bool(old.get("historic")) if historic is None else bool(historic)
    skip = set(old.get("tried") or [])
    if old.get("src"):
        skip.add(f"{old['src']}:{old['id']}")
    r = run.fetch(scene, q, hist, os.path.join(job_dir, "_stk"), skip)
    if r is None:
        return {"ok": False, "error": f"По запросу «{q}» ничего подходящего не нашлось — кадр оставлен как есть. Попробуйте свой запрос."}
    cand, tv, ti = r
    if clear:
        clear(i)
    _install(job_dir, i, cand, tv, ti)
    tried = list(old.get("tried") or []) + ([f"{old['src']}:{old['id']}"] if old.get("src") else [])
    _commit(job_dir, data_dir, i, cand, q, hist, tried)
    try:
        os.rmdir(os.path.join(job_dir, "_stk"))
    except OSError:
        pass
    return {"ok": True, "src": SOURCE_NAMES[cand["src"]], "kind": cand["kind"], "q": q}


def to_generation(job_dir, i, clear=None):
    """Убрать сток со сцены: при следующем запуске она будет сгенерирована (и стоки её больше не трогают)."""
    rec = record(job_dir)
    rec[str(i)] = {"skip": True}
    _save_rec(job_dir, rec)
    if clear:
        clear(i)
    _set_img_state(job_dir, i, None)
    return {"ok": True}


# ---------------------------------------------------------------- проверка стоковых кадров по тексту (окно «Проверка стоков»)

REVIEW_SYSTEM = (
    "Ты проверяешь стоковый кадр для видеоролика: показывает ли он то, о чём говорит диктор. Дано: фраза сцены, фразы до и после неё, "
    "описание желаемого кадра и сам кадр. Оцени ТОЛЬКО по смыслу фразы, а не по красоте. "
    "ok — кадр показывает то, о чём фраза, или близкую по смыслу сцену того же места, времени и обстановки. "
    "doubt — похоже, но не уверен: общий фон, не те детали, возможно не та эпоха, место или обстановка. "
    "bad — другая тема; чужая география, климат или эпоха (горы вместо равнины, современный город там, где речь про старину); "
    "крупный текст, логотип или водяной знак; кадр без связи с фразой. "
    'Ответ строго JSON: {"verdict": "ok" | "doubt" | "bad", "why": "по-русски, до 12 слов: что на кадре и почему не подходит (для ok — что подходит)"}')


class QuotaError(Exception):
    """Дневной лимит ключа исчерпан: ждать секунды бесполезно, нужно другую модель, другой ключ или завтра."""


def _quota_msg(text):
    t = str(text or "")
    low = t.lower()
    if any(w in low for w in ("per day", "perday", "daily", "retry in 1", "retry in 2", "billing details")) and ("429" in low or "quota" in low or "resource_exhausted" in low):
        import re as _re
        m = _re.search(r"model: ([\w.\-]+)", t)
        lim = _re.search(r"limit: (\d+)", t)
        return ("Дневной лимит ключа исчерпан" + (f" для модели {m.group(1)}" if m else "") + (f" (на бесплатном тарифе {lim.group(1)} запросов в сутки)" if lim else "")
                + ". Выберите другую модель зрителя (например, gemini-3.5-flash-lite) в «Автоотборе», вставьте другой ключ или подождите до завтра.")
    return ""


def _see(client, system, user, img, max_tokens, tries=4):
    """Запрос зрителю с ожиданием при лимитах (бесплатный ключ Gemini: ~10–15 запросов в минуту): 429 / quota / rate — подождать и повторить."""
    last = None
    for k in range(tries):
        try:
            return client.see_json(system, user, img, max_tokens=max_tokens)
        except Exception as e:
            last = e
            qm = _quota_msg(e)
            if qm:
                raise QuotaError(qm)
            t = str(e).lower()
            if k + 1 < tries and any(w in t for w in ("429", "quota", "rate", "resource_exhausted", "too many", "overloaded", "503")):
                time.sleep((8, 20, 40)[k])
                continue
            raise
    raise last


def review_frame(client, scene, prev_text, next_text, still_path, setting=""):
    """→ (verdict, why). verdict '' — проверить не удалось (ошибка зрителя): кадр остаётся без метки."""
    try:
        user = (f"{_setting_line(setting)}Фраза сцены: {str(scene.get('text') or '')[:300]}\nДо неё: {str(prev_text or '')[:160]}\nПосле неё: {str(next_text or '')[:160]}\n"
                f"Описание желаемого кадра: {str(scene.get('raw_prompt') or scene.get('prompt') or '')[:300]}\nОцени кадр.")
        j = _see(client, REVIEW_SYSTEM, user, still_path, 300)
        v = str(j.get("verdict") or "").strip().lower()
        v = {"ok": "ok", "good": "ok", "doubt": "doubt", "unsure": "doubt", "maybe": "doubt", "bad": "bad", "no": "bad"}.get(v, "")
        if not v:
            return "", "зритель ответил непонятно"
        return v, " ".join(str(j.get("why") or "").split())[:110]
    except QuotaError:
        raise
    except Exception as e:
        return "", str(e)[:80]


def _is_ru(t):
    t = str(t or "")
    letters = [c for c in t if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if "\u0400" <= c <= "\u04ff") / len(letters) > 0.5


TRANSLATE_SYSTEM = ("Переведи фразы закадрового текста на русский: точно, коротко, одной строкой каждую, без пояснений. "
                    'Ответ строго JSON: {"ru": ["перевод 1", "перевод 2", ...]} — по одному на каждую фразу, в том же порядке.')


def translate_texts(llm, texts, log=print):
    """Русский перевод фраз пачками по 25 одним запросом. Нет модели или ошибка — пустые строки (окно покажет только оригинал)."""
    out = ["" for _ in texts]
    if llm is None:
        return out
    todo = [i for i, t in enumerate(texts) if str(t or "").strip() and not _is_ru(t)]
    for b in range(0, len(todo), 25):
        part = todo[b:b + 25]
        try:
            r = llm.chat_json(TRANSLATE_SYSTEM, "\n".join(f"{k + 1}. {str(texts[i])[:300]}" for k, i in enumerate(part)), max_tokens=3000)
            ru = (r.get("ru") if isinstance(r, dict) else r) or []
            for i, t in zip(part, ru):
                out[i] = " ".join(str(t or "").split())[:300]
        except Exception as e:
            log(f"стоки: перевод фраз не вышел ({str(e)[:100]})")
    return out


def review_path(job_dir):
    return os.path.join(job_dir, "stock_review.json")


def load_review(job_dir):
    try:
        with open(review_path(job_dir), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_REVIEW_LOCK = threading.Lock()


def update_review(job_dir, fn):
    """Прочитать stock_review.json, изменить fn(dict) и записать (под замком: проверка идёт в нескольких потоках)."""
    with _REVIEW_LOCK:
        d = load_review(job_dir)
        fn(d)
        with open(review_path(job_dir), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)


def _setting_line(setting):
    return f"Где и когда происходит ролик: {setting}\n" if setting else ""


def review_setting(llm, topic, log=print):
    """Одна короткая строка «страна, эпоха, обстановка» по началу сценария: зрителю, чтобы ловил горы вместо равнины и современность вместо старины."""
    if llm is None or not str(topic or "").strip():
        return ""
    try:
        r = llm.chat_json("Определи по началу сценария ролика, где и когда происходит действие. "
                          'Ответ строго JSON: {"setting": "страна или регион, эпоха, обстановка — одной короткой строкой по-русски, например: Мексика, начало XX века, сельская местность"}',
                          str(topic)[:900], max_tokens=200)
        return " ".join(str((r.get("setting") if isinstance(r, dict) else "") or "").split())[:160]
    except Exception as e:
        log(f"стоки: место и время ролика не определились ({str(e)[:80]})")
        return ""


SHEET_SYSTEM = (
    "Ты проверяешь стоковые кадры видеоролика по ЛИСТУ: на нём плитки с номерами, под каждой плиткой фраза закадрового текста. "
    "Для каждой плитки оцени, показывает ли кадр то, о чём фраза: по смыслу, месту и времени действия ролика, а не по красоте. "
    "ok — кадр показывает то, о чём фраза, или близкую сцену того же места и времени. "
    "doubt — похоже, но не уверен. "
    "bad — другая тема; чужая география, климат или эпоха (горы вместо равнины, современный город там, где речь про старину); крупный текст, логотип, водяной знак. "
    "rep — кадр почти не отличается от другой плитки листа (тот же клип, тот же план или место); тогда в same_as номер плитки, на которую он похож. "
    'Ответ строго JSON: {"frames": [{"n": номер плитки, "verdict": "ok" | "doubt" | "bad" | "rep", "why": "по-русски до 12 слов", "same_as": номер или null}, ...]} — по одному на каждую плитку.')

TILE_W, TILE_H, TILE_LH, TILE_COLS = 480, 270, 62, 4


def _font(size):
    from PIL import ImageFont
    for name in ("arial.ttf", "Arial.ttf", "segoeui.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def make_sheet(job_dir, scenes, idxs, out_path):
    """Лист проверки: плитки 480×270 по 4 в ряд, на каждой номер сцены, под ней фраза (как в офисе: review-sheets)."""
    from PIL import Image, ImageDraw
    rows = (len(idxs) + TILE_COLS - 1) // TILE_COLS
    sheet = Image.new("RGB", (TILE_COLS * TILE_W, rows * (TILE_H + TILE_LH)), (14, 16, 20))
    f_n, f_t = _font(22), _font(15)
    for k, i in enumerate(idxs):
        x, y = (k % TILE_COLS) * TILE_W, (k // TILE_COLS) * (TILE_H + TILE_LH)
        try:
            im = Image.open(os.path.join(job_dir, "images", f"{i:04d}.png")).convert("RGB")
            r = max(TILE_W / im.width, TILE_H / im.height)
            im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))))
            l, t = (im.width - TILE_W) // 2, (im.height - TILE_H) // 2
            sheet.paste(im.crop((l, t, l + TILE_W, t + TILE_H)), (x, y))
        except Exception:
            pass
        d = ImageDraw.Draw(sheet)
        d.rectangle((x, y, x + 58, y + 30), fill=(0, 0, 0))
        d.text((x + 8, y + 3), str(i + 1), font=f_n, fill=(255, 255, 255))
        d.rectangle((x, y + TILE_H, x + TILE_W - 1, y + TILE_H + TILE_LH), fill=(24, 27, 33))
        text = str((scenes[i] or {}).get("text") or "") if i < len(scenes) else ""
        words, lines, cur = text.split(), [], ""
        for w in words:
            if len(cur) + len(w) + 1 > 52:
                lines.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        lines.append(cur)
        for n, ln in enumerate(lines[:3]):
            d.text((x + 6, y + TILE_H + 4 + n * 19), ln, font=f_t, fill=(225, 228, 235))
        d.rectangle((x, y, x + TILE_W - 1, y + TILE_H + TILE_LH - 1), outline=(60, 64, 72))
    sheet.save(out_path, "JPEG", quality=85)


def review_sheet(client, setting, sheet_path, idxs, scenes):
    """Один запрос на лист → {индекс сцены: (verdict, why)}. Нет ответа по плитке — её нет в словаре (уйдёт на проверку по одному)."""
    listing = "\n".join(f"{i + 1}. {str((scenes[i] or {}).get('text') or '')[:200]}" for i in idxs)
    j = _see(client, SHEET_SYSTEM, f"{_setting_line(setting)}Плитки листа и их фразы:\n{listing}\nОцени каждую плитку.", sheet_path, 2000)
    arr = j.get("frames") if isinstance(j, dict) else (j if isinstance(j, list) else [])
    ok_n = {i + 1: i for i in idxs}
    out = {}
    for it in arr or []:
        if not isinstance(it, dict):
            continue
        try:
            n = int(it.get("n"))
        except (TypeError, ValueError):
            continue
        if n not in ok_n:
            continue
        v = {"ok": "ok", "doubt": "doubt", "bad": "bad", "rep": "rep"}.get(str(it.get("verdict") or "").strip().lower(), "")
        if not v:
            continue
        why = " ".join(str(it.get("why") or "").split())[:110]
        if v == "rep":
            sa = it.get("same_as")
            why = (why or "Похож на другой кадр") + (f" (кадр {int(sa)})" if isinstance(sa, (int, float)) else "")
        out[ok_n[n]] = (v, why)
    return out


def _key(rec, i):
    r = rec.get(str(i)) or {}
    return f"{r.get('src')}:{r.get('id')}"


def review_job(job_dir, scenes, idxs, client, llm, topic="", on_progress=None, cancelled=None, log=print, workers=2, sheets=None):
    """Две ступени: лист по 12 кадров (дёшево, зритель видит соседей рядом), потом по одному, крупно, только то, что не получило чёткое «годится».
    Результат — в stock_review.json; on_progress(сколько кадров получили итоговый вердикт). → число проверенных."""
    import concurrent.futures as cf
    rec = record(job_dir)
    idxs = [i for i in idxs if str(i) in rec and (rec[str(i)] or {}).get("src")]
    if not idxs:
        return 0
    cancelled = cancelled or (lambda: False)
    data = load_review(job_dir)
    setting = data.get("setting") or ""
    if not setting:
        setting = review_setting(llm, topic, log)
        if setting:
            update_review(job_dir, lambda dd: dd.__setitem__("setting", setting))
    need = [i for i in idxs if not (data.get("ru") or {}).get(str(i))]
    if need and llm is not None:
        tr = translate_texts(llm, [str((scenes[i] or {}).get("text") or "") for i in need], log)
        def putr(dd):
            r = dd.setdefault("ru", {})
            for i, t in zip(need, tr):
                if t:
                    r[str(i)] = t
        update_review(job_dir, putr)
    lock = threading.Lock()
    state = {"done": 0}
    sheet_v = {}
    fatal = []
    _cancelled = cancelled
    cancelled = lambda: bool(fatal) or _cancelled()

    def put(i, v, why):
        def f(dd):
            it = dd.setdefault("items", {}).setdefault(str(i), {})
            it.update({"key": _key(rec, i), "v": v, "why": why, "at": int(time.time())})
        update_review(job_dir, f)
        with lock:
            state["done"] += 1
            if on_progress:
                on_progress(state["done"])

    def stext(i):
        return str((scenes[i] or {}).get("text") or "") if 0 <= i < len(scenes) else ""

    suspects = []
    use_sheets = (len(idxs) > 3) if sheets is None else bool(sheets)
    if use_sheets:
        chunks = [idxs[k:k + 12] for k in range(0, len(idxs), 12)]

        def do_chunk(ch):
            if cancelled():
                return
            path = os.path.join(job_dir, f"_review_sheet_{ch[0]}.jpg")
            res = {}
            try:
                make_sheet(job_dir, scenes, ch, path)
                res = review_sheet(client, setting, path, ch, scenes)
            except QuotaError as e:
                fatal.append(str(e))
                return
            except Exception as e:
                log(f"стоки: лист проверки не вышел ({str(e)[:100]}) — кадры проверю по одному")
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            for i in ch:
                v, why = res.get(i, ("", ""))
                if v in ("ok", "rep"):
                    put(i, v, why)
                else:
                    with lock:
                        suspects.append(i)
                        if v:
                            sheet_v[i] = (v, why)
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(do_chunk, chunks))
    else:
        suspects = list(idxs)

    def detail(i):
        if cancelled():
            return
        try:
            v, why = review_frame(client, scenes[i], stext(i - 1), stext(i + 1), os.path.join(job_dir, "images", f"{i:04d}.png"), setting)
        except QuotaError as e:
            fatal.append(str(e))
            return
        if not v and i in sheet_v:
            v, why = sheet_v[i]
        put(i, v, why)
    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(detail, sorted(suspects)))
    if fatal:
        raise QuotaError(fatal[0])
    return state["done"]


def video_map(job_dir):
    """{номер сцены: путь к видео со стока} по записи стоков (после замен и переходов на генерацию)."""
    vid_dir = os.path.join(job_dir, "videos")
    return {int(i): os.path.join(vid_dir, f"{int(i):04d}.mp4") for i, r in record(job_dir).items()
            if isinstance(r, dict) and r.get("src") and r.get("kind") == "video" and os.path.exists(os.path.join(vid_dir, f"{int(i):04d}.mp4"))}


def auto_check(cfg, scenes, job_dir, data_dir, client, llm, topic="", clear=None, verify=None, ffmpeg="ffmpeg", creationflags=0,
               log=print, say=None, check_cancel=None):
    """Проверка при создании ролика (до генерации картинок): «Не то» и «Повтор» заменяются другим стоком (до двух попыток),
    не нашлось — сцена идёт в генерацию по своему промпту. «Сомнительно» не трогаем: их видно в окне «Проверка стоков».
    → {"checked", "fixed", "generated", "kept"}."""
    rec = record(job_dir)
    idxs = sorted(int(k) for k, v in rec.items() if isinstance(v, dict) and v.get("src") and k.isdigit() and int(k) < len(scenes)
                  and os.path.exists(os.path.join(job_dir, "images", f"{int(k):04d}.png")))
    if not idxs:
        return {"checked": 0, "fixed": 0, "generated": 0, "kept": 0}
    if say:
        say(0, len(idxs), f"стоки: нейросеть-зритель проверяет {len(idxs)} кадров рядом с текстом")
    def stopped():
        if not check_cancel:
            return False
        try:
            check_cancel()
            return False
        except BaseException:
            return True
    review_job(job_dir, scenes, idxs, client, llm, topic, on_progress=(lambda n: say(n, len(idxs), "стоки: проверяю кадры") if say else None),
               cancelled=stopped, log=log)
    if check_cancel:
        check_cancel()
    items = (load_review(job_dir).get("items")) or {}
    rec = record(job_dir)
    seen, bad = {}, []
    for i in idxs:
        k = _key(rec, i)
        if k in seen:
            bad.append(i)  # тот же клип во второй сцене — повтор
            continue
        seen[k] = i
        it = items.get(str(i)) or {}
        if it.get("key") == k and it.get("v") in ("bad", "rep"):
            bad.append(i)
    fixed = gen = 0
    setting = (load_review(job_dir).get("setting")) or ""

    def stext(i):
        return str((scenes[i] or {}).get("text") or "") if 0 <= i < len(scenes) else ""
    for i in bad:
        if check_cancel:
            check_cancel()
        good = False
        for _ in range(2):
            r = replace(cfg, job_dir, data_dir, scenes[i], None, ffmpeg=ffmpeg, creationflags=creationflags, log=log, clear=clear, verify=verify, llm=llm, topic=topic)
            if not r.get("ok"):
                break
            try:
                v, why = review_frame(client, scenes[i], stext(i - 1), stext(i + 1), os.path.join(job_dir, "images", f"{i:04d}.png"), setting)
            except QuotaError:
                v, why = "", ""  # лимит кончился посреди замен: новый кадр оставляем как есть
            rec2 = record(job_dir)
            def f(dd, i=i, v=v, why=why, key=_key(rec2, i)):
                dd.setdefault("items", {}).setdefault(str(i), {}).update({"key": key, "v": v, "why": why, "at": int(time.time())})
            update_review(job_dir, f)
            if v in ("ok", "doubt", ""):
                good = True
                break
        if good:
            fixed += 1
        else:
            to_generation(job_dir, i, clear=clear)
            gen += 1
    left = len(idxs) - gen
    log(f"стоки: после проверки {left} из {len(idxs)} сток-кадров, заменено другим стоком {fixed}, будет сгенерировано {gen}")
    if say:
        say(len(idxs), len(idxs), f"стоки: после проверки {left} из {len(idxs)}, заменено {fixed}, сгенерировано {gen}")
    return {"checked": len(idxs), "fixed": fixed, "generated": gen, "kept": left}

