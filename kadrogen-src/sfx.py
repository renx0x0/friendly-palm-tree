"""Звуки ролика: встроенная библиотека, «Мои звуки», автообрезка, подбор звуков по сценарию, звуки графики.
Только стандартная библиотека и ffmpeg; всё остальное (ffmpeg, папка данных, поиск фразы в озвучке) передаёт pipeline через configure()."""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
NOWIN = 0
DATA = ""
RES_DIRS = []
_SR = 22050
_HOP = _SR // 100           # 10 мс
_INDEX = {}


def configure(ffmpeg="ffmpeg", no_window=0, data_dir="", res_dirs=None, ffprobe="ffprobe"):
    global FFMPEG, FFPROBE, NOWIN, DATA, RES_DIRS
    FFMPEG, FFPROBE, NOWIN, DATA, RES_DIRS = ffmpeg, ffprobe, no_window, data_dir, list(res_dirs or [])
    _INDEX.clear()


def _run(args, check=True):
    r = subprocess.run([FFMPEG, "-y", "-v", "error", *args], capture_output=True, creationflags=NOWIN)
    if check and r.returncode != 0:
        raise RuntimeError("ffmpeg: " + r.stderr.decode(errors="replace")[:300])
    return r


# ---------- библиотека ----------

def lib_dir():
    for d in RES_DIRS:
        if d and os.path.isfile(os.path.join(d, "sounds", "index.json")):
            return os.path.join(d, "sounds")
    return ""


def index():
    if not _INDEX:
        d = lib_dir()
        try:
            with open(os.path.join(d, "index.json"), encoding="utf-8") as f:
                _INDEX.update(json.load(f).get("sounds") or {})
        except (OSError, ValueError):
            pass
    return _INDEX


def lib_path(sid):
    e = index().get(sid)
    return os.path.join(lib_dir(), *e["file"].split("/")) if e else ""


def kind_variants(kind):
    return sorted(i for i, e in index().items() if e["kind"] == kind)


def story_catalog():
    """Виды звуков для сюжета: [(вид, описание, [id вариантов])] — для подбора нейросетью."""
    seen = {}
    for sid, e in index().items():
        if "story" in e.get("cat", []):
            seen.setdefault(e["kind"], {"ru": e["ru"], "ids": []})["ids"].append(sid)
    return [(k, v["ru"], sorted(v["ids"])) for k, v in sorted(seen.items())]


def user_sound_path(u):
    p = (u or {}).get("file") or ""
    return p if os.path.isfile(p) else ""


def sound_file(sid, user_lib):
    """id → путь к файлу: встроенный или из «Моих звуков»."""
    if sid in index():
        return lib_path(sid)
    for u in user_lib or []:
        if u.get("id") == sid:
            return user_sound_path(u)
    return ""


def add_user_sound(src, user_dir=None):
    """Свой файл звука → копия в data/sounds_user (чтобы не зависеть от исходного места) + запись для библиотеки."""
    if not os.path.isfile(src):
        raise RuntimeError("Файл не найден.")
    d = user_dir or os.path.join(DATA, "sounds_user")
    os.makedirs(d, exist_ok=True)
    h = hashlib.sha1()
    with open(src, "rb") as f:
        h.update(f.read(1 << 20))
    h.update(str(os.path.getsize(src)).encode())
    sid = "u_" + h.hexdigest()[:10]
    ext = os.path.splitext(src)[1].lower()
    ext = ext if ext in (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".mp4", ".webm") else ".wav"
    dst = os.path.join(d, sid + ext)
    if not os.path.isfile(dst):
        shutil.copyfile(src, dst)
    dur = duration(dst)
    if dur <= 0:
        os.remove(dst)
        raise RuntimeError("В файле нет звука.")
    return {"id": sid, "name": os.path.splitext(os.path.basename(src))[0][:60], "file": dst, "ru": "", "dur": round(dur, 2)}


def duration(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path], capture_output=True, text=True, creationflags=NOWIN)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


# ---------- автообрезка ----------

def _decode(path):
    r = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-ac", "1", "-ar", str(_SR), "-f", "s16le", "-"], capture_output=True, creationflags=NOWIN)
    raw = r.stdout[: len(r.stdout) // 2 * 2]
    return memoryview(raw).cast("h") if raw else memoryview(b"").cast("B")  # без модуля array: его может не быть в сборке


def envelope(path):
    """Огибающая в дБ через 10 мс (среднеквадратичная, окно 30 мс)."""
    a = _decode(path)
    n = len(a) // _HOP
    sq = [0.0] * n
    for i in range(n):
        seg = a[i * _HOP:(i + 1) * _HOP]
        sq[i] = sum(v * v for v in seg) / max(1, len(seg))
    env = []
    for i in range(n):
        lo, hi = max(0, i - 1), min(n, i + 2)
        m = sum(sq[lo:hi]) / (hi - lo)
        env.append(10 * math.log10(m / 32768.0 ** 2 + 1e-12))
    return env


def onsets(env, rel=30.0, rise=14.0, gap=0.15):
    """Начала событий (удар, шаг): резкий рост уровня (≥ rise дБ за 60 мс), громкость не ниже пика−rel."""
    if not env:
        return []
    peak = max(env)
    res = []
    for i in range(6, len(env)):
        if env[i] >= peak - rel and env[i] - min(env[i - 6:i]) >= rise:
            t = i / 100.0
            if not res or t - res[-1] >= gap:
                j = i
                while j > 0 and env[j - 1] < env[j] and env[j] - env[j - 1] > 1.0:
                    j -= 1
                res.append(j / 100.0)
    return res


def _event_end(env, t0, t_limit, drop=40.0, max_len=2.5):
    """Конец события: уровень упал на drop дБ от его пика — но не позже следующего события и не длиннее max_len."""
    i0 = int(t0 * 100)
    lim = min(len(env), int(t_limit * 100), i0 + int(max_len * 100))
    seg = env[i0:max(i0 + 5, lim)]
    pk = max(seg[:60] or seg)
    for i in range(i0 + 5, lim):
        if env[i] < pk - drop:
            return i / 100.0
    return lim / 100.0


def _stable_window(env, dur):
    """Окно длиной dur с самым ровным уровнем (без вспышек и перепадов) — для дождя, ветра."""
    n = int(dur * 100)
    best, bi = 1e18, 0
    for i in range(0, max(1, len(env) - n), 25):
        w = env[i:i + n]
        m = sum(w) / len(w)
        var = sum((v - m) ** 2 for v in w) / len(w)
        if var < best:
            best, bi = var, i
    return bi / 100.0, bi / 100.0 + dur


def _peak_db(path):
    r = subprocess.run([FFMPEG, "-v", "info", "-i", path, "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, creationflags=NOWIN)
    m = re.search(r"max_volume:\s*(-?[\d.]+) dB", r.stderr or "")
    return float(m.group(1)) if m else -3.0


def prepare(src, out, kind="single", count=1, dur=3.0, peak_db=-3.0):
    """Звук → готовый кусок для сведения: тишина и хвост обрезаны, затухание на стыках, пик выровнен.
    kind: single — первое событие (книга, дверь); repeat — count событий подряд (шаги); loop — ровный кусок dur секунд (дождь, ветер);
    whole — как есть (короткие звуки библиотеки). Возвращает {"start","end","len"} в секундах исходного файла."""
    total = duration(src)
    if kind == "whole" or total <= 0:
        t0, t1, fi, fo = 0.0, total, 0.005, min(0.12, max(0.02, total * 0.1))
    else:
        env = envelope(src)
        total = len(env) / 100.0
        if kind in ("single", "repeat"):
            ons = onsets(env)
            if not ons:  # ударов не нашли — звук ровный: берём начало
                t0, t1, fi, fo = 0.0, min(total, max(0.3, float(dur) or 2.0)), 0.01, 0.15
            else:
                k = min(max(1, int(count)), len(ons)) if kind == "repeat" else 1
                t0 = max(0.0, ons[0] - 0.02)
                nxt = ons[k] - 0.03 if k < len(ons) else total
                t1 = _event_end(env, ons[k - 1], nxt)
                fi, fo = 0.01, 0.08
        else:
            d = max(1.0, min(float(dur) or 6.0, total - 0.5))
            t0, t1 = _stable_window(env, d)
            fi, fo = 0.3, 0.3
    ln = max(0.1, t1 - t0)
    gain = 0.0
    if kind != "loop":
        try:
            probe = out + ".probe.wav"
            _run(["-i", src, "-af", f"atrim=start={t0:.3f}:end={t1:.3f}", probe])
            gain = peak_db - _peak_db(probe)
            os.remove(probe)
        except Exception:
            gain = 0.0
    gain = max(-30.0, min(40.0, gain))
    af = f"atrim=start={t0:.3f}:end={t1:.3f},asetpts=PTS-STARTPTS,volume={gain:.2f}dB,afade=t=in:d={fi:.3f},afade=t=out:st={max(0.0, ln - fo):.3f}:d={fo:.3f}"
    if kind != "loop":
        af += f",alimiter=limit={10 ** ((peak_db + 0.5) / 20):.3f}"
    _run(["-i", src, "-af", af, "-ar", "44100", "-ac", "2", out])
    return {"start": round(t0, 2), "end": round(t1, 2), "len": round(ln, 2)}


def prepared(src, kind="single", count=1, dur=3.0, cache_dir=None):
    """prepare() с кэшем: тот же файл с теми же настройками второй раз не режется."""
    d = cache_dir or os.path.join(DATA, "sfx_cache")
    os.makedirs(d, exist_ok=True)
    st = os.stat(src)
    key = hashlib.sha1(f"{os.path.abspath(src)}|{st.st_size}|{int(st.st_mtime)}|{kind}|{int(count)}|{round(float(dur), 1)}|v1".encode()).hexdigest()[:14]
    out = os.path.join(d, key + ".wav")
    if not (os.path.isfile(out) and os.path.getsize(out) > 200):
        prepare(src, out, kind, count, dur)
        try:  # кэш не растёт бесконечно: оставляем 200 последних
            old = sorted((os.path.join(d, x) for x in os.listdir(d) if x.endswith(".wav")), key=os.path.getmtime)
            for x in old[:-200]:
                os.remove(x)
        except OSError:
            pass
    return out


# ---------- настройки ----------

def vol_to_db(vol):
    """Ползунок 0..100 → усиление в дБ относительно пика −3 дБ: 50 → −18 дБ, 100 → 0, 0 → тишина."""
    v = max(0.0, min(100.0, float(vol)))
    return -90.0 if v <= 0 else -36.0 + v * 0.36


def settings(raw):
    """Настройки звуков: {"on", "cues": [...], "gfx": {"on","ovl","bars","vol"}}."""
    v = raw if isinstance(raw, dict) else {}
    cues = []
    for i, c in enumerate((v.get("cues") or [])[:60]):
        if not isinstance(c, dict):
            continue
        text = " ".join(str(c.get("text") or "").split())[:300]
        trig = " ".join(str(c.get("trigger") or "").split())[:120]
        if not (text or trig):
            continue
        kind = c.get("kind") if c.get("kind") in ("single", "repeat", "loop") else "single"
        try:
            pos = max(0.0, min(1.0, float(c.get("pos")))) if c.get("pos") is not None else None
        except (TypeError, ValueError):
            pos = None
        try:
            vol = max(0.0, min(100.0, float(c.get("vol", 55))))
        except (TypeError, ValueError):
            vol = 55.0
        cues.append({"id": str(c.get("id") or f"c{i + 1}")[:30], "text": text, "trigger": trig, "ru": " ".join(str(c.get("ru") or "").split())[:80],
                     "kind": kind, "count": max(1, min(30, int(c.get("count") or 1))), "dur": max(0.5, min(20.0, float(c.get("dur") or 3.0))),
                     "sound": str(c.get("sound") or "")[:60], "prompt": " ".join(str(c.get("prompt") or "").split())[:400], "vol": vol, "pos": pos,
                     "on": c.get("on", True) is not False})
    g = v.get("gfx") if isinstance(v.get("gfx"), dict) else {}
    try:
        gv = max(0.0, min(100.0, float(g.get("vol", 45))))
    except (TypeError, ValueError):
        gv = 45.0
    return {"on": v.get("on", True) is not False, "cues": cues,
            "gfx": {"on": bool(g.get("on")), "ovl": g.get("ovl", True) is not False, "bars": g.get("bars", True) is not False, "vol": gv}}


# ---------- подбор звуков по сценарию ----------

CUES_SYSTEM = """Ты звукорежиссёр документальных роликов. В тексте озвучки найди места, где текст ПРЯМО описывает звук, который можно услышать: упала книга, хлопнула дверь, зазвонил телефон, шаги по лестнице, ударил гром, вода, огонь, выстрел. Метафоры и абстракции («тишина повисла», «сердце упало») не подходят.
Верни только JSON: {"cues":[{"text":"цитата из текста, 5–14 слов подряд, дословно","trigger":"1–4 слова внутри цитаты, дословно, где должен прозвучать звук","ru":"что за звук, по-русски, 2–5 слов с большой буквы","kind":"single | repeat | loop","count":число,"dur":число,"sound":"id из каталога или пустая строка","prompt":"запрос для генератора звуков по-английски: что звучит, на какой поверхности, без музыки и голосов"}]}
kind: single — один звук; repeat — несколько одинаковых подряд (шаги; в count их число из текста, иначе 3); loop — протяжённый фон нужной длины (дождь, ветер; в dur секунды 2–8).
Текст может быть на любом языке: text и trigger — дословно как в тексте, ru и prompt пиши сам.
Каталог встроенных звуков (id — описание): %s
В sound ставь id из каталога, только если он действительно подходит по смыслу; иначе пустая строка (звук потом сделают отдельно). Не больше %d мест, разнесённых по ролику. Лучше меньше, чем притянуто за уши."""


def _flat(text):
    keys, idx = [], []
    for i, ch in enumerate(text.lower()):
        if ch.isalnum():
            keys.append(ch)
            idx.append(i)
    return "".join(keys), idx


def find_cues(llm, text, duration_s=None, user_lib=None, limit=None):
    """Места со звуками по тексту озвучки → [{"text","trigger","ru","kind","count","dur","sound","prompt","pos"}]. Работает на любом языке сценария."""
    text = (text or "").strip()
    words = len(text.split())
    if words < 40:
        return []
    n = limit or max(3, min(12, int(round((duration_s / 90.0) if duration_s else words / 220.0))))
    cat = [f"{ids[0]}… ({ru}; варианты: {', '.join(ids)})" for _k, ru, ids in story_catalog()]
    for u in (user_lib or [])[:40]:
        cat.append(f"{u['id']} — {u.get('ru') or u.get('name') or 'свой звук'} (мой звук)")
    resp = llm.chat_json(CUES_SYSTEM % ("; ".join(cat) or "пусто", n), "Текст озвучки:\n\n" + text[:14000], max_tokens=1800)
    items = resp.get("cues") if isinstance(resp, dict) else resp
    flat, idx = _flat(text)
    valid = set(index()) | {u.get("id") for u in (user_lib or [])}
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        q = " ".join(str(it.get("text") or "").split())
        qk, _ = _flat(q)
        if len(qk) < 10:
            continue
        at = flat.find(qk)
        if at < 0:
            continue
        trig = " ".join(str(it.get("trigger") or "").split())
        tk, _ = _flat(trig)
        if not tk or tk not in qk:
            trig = q  # триггер не нашли внутри цитаты — ставим на всю цитату
        pos = idx[at] / max(1, len(text))
        if any(abs(pos - o["pos"]) < 0.006 and o["trigger"] == trig for o in out):
            continue
        sid = str(it.get("sound") or "").strip()
        if sid not in valid:
            m = [i for i in index() if i.startswith(sid.rstrip("…")) and sid][:1]  # «paper_11…» → paper_11
            sid = m[0] if m else ""
        kind = it.get("kind") if it.get("kind") in ("single", "repeat", "loop") else "single"
        try:
            cnt = max(1, min(30, int(it.get("count") or (3 if kind == "repeat" else 1))))
        except (TypeError, ValueError):
            cnt = 3 if kind == "repeat" else 1
        try:
            dur = max(1.0, min(10.0, float(it.get("dur") or 4.0)))
        except (TypeError, ValueError):
            dur = 4.0
        out.append({"id": f"c{len(out) + 1}", "text": q, "trigger": trig, "ru": " ".join(str(it.get("ru") or "").split())[:80] or "Звук", "kind": kind, "count": cnt, "dur": dur,
                    "sound": sid, "prompt": " ".join(str(it.get("prompt") or "").split())[:400], "vol": 55, "pos": round(pos, 4), "on": True})
    out.sort(key=lambda o: o["pos"])
    return out[:n]


# ---------- сведение ----------

def cues_resolve(st, words, total, locate, user_lib=None, cache_dir=None, log=print):
    """Настройки звуков + слова озвучки → [{"file","t0","db","name"}]: готовые куски и моменты, где их поставить."""
    st = settings(st)
    if not st["on"]:
        return []
    out, miss = [], 0
    for c in st["cues"]:
        if not c["on"]:
            continue
        src = sound_file(c["sound"], user_lib) if c["sound"] else ""
        if not src:
            miss += 1
            log(f"звуки: для «{c['ru'] or c['trigger']}» нет файла звука — пропускаю")
            continue
        loc = locate(words, c["trigger"] or c["text"]) or locate(words, c["text"])
        if not loc:
            miss += 1
            log(f"звуки: фраза не найдена в озвучке — «{(c['trigger'] or c['text'])[:60]}», пропускаю")
            continue
        entry = index().get(c["sound"])
        try:
            if entry:  # звуки библиотеки уже короткие и чистые
                f = prepared(src, "whole", 1, 0, cache_dir)
            else:
                f = prepared(src, c["kind"], c["count"], c["dur"], cache_dir)
        except Exception as e:
            miss += 1
            log(f"звуки: «{c['ru']}» не подготовился ({str(e)[:120]}) — пропускаю")
            continue
        t0 = max(0.0, loc[0] - 0.05)
        if total and t0 >= total - 0.3:
            continue
        out.append({"file": f, "t0": round(t0, 2), "db": round(vol_to_db(c["vol"]), 1), "name": c["ru"] or c["sound"]})
    log(f"звуки по сюжету: поставлю {len(out)} из {len([c for c in st['cues'] if c['on']])}" + (f", не вышло {miss}" if miss else ""))
    return out


GFX_KIND = {"date": "hit", "num": "ding", "place": "mapdot", "quote": "swoosh", "name": "whoosh", "other": "whoosh"}


def gfx_events(st, overlays, bars, types_by_file=None, cache_dir=None, log=print):
    """Звуки графики: влёт плашек и вставок пакета, выезд кино-полос → [{"file","t0","db","name"}]."""
    st = settings(st)
    g = st["gfx"]
    if not st["on"] or not g["on"]:
        return []
    db = round(vol_to_db(g["vol"]) - 4.0, 1)  # звуки графики тише звуков сюжета
    out = []

    def pick(kind, seed):
        ids = kind_variants(kind) or kind_variants("whoosh")
        return ids[seed % len(ids)] if ids else ""
    if g["ovl"]:
        for n, o in enumerate(overlays or []):
            t = (types_by_file or {}).get(o.get("file")) or "other"
            sid = pick(GFX_KIND.get(t, "whoosh"), n)
            p = lib_path(sid) if sid else ""
            if p:
                try:
                    out.append({"file": prepared(p, "whole", 1, 0, cache_dir), "t0": round(max(0.0, o["t0"] - 0.05), 2), "db": db, "name": sid})
                except Exception as e:
                    log(f"звуки графики: {sid} — {str(e)[:100]}")
    if g["bars"] and bars and bars.get("mode") == "moments":
        sid = pick("swoosh", 3)
        p = lib_path(sid) if sid else ""
        if p:
            try:
                f = prepared(p, "whole", 1, 0, cache_dir)
                for a, _e in bars.get("segs") or []:
                    out.append({"file": f, "t0": round(max(0.0, a), 2), "db": round(db - 4.0, 1), "name": sid})
            except Exception as e:
                log(f"звуки графики: {sid} — {str(e)[:100]}")
    log(f"звуки графики: {len(out)}")
    return out
