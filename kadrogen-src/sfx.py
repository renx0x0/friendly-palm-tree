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


def _loudest_window(env, dur):
    """Окно длиной dur, где звук насыщеннее всего (больше всего энергии): для крика, звона, сирены — само событие, а не пауза или фон до него."""
    n = max(1, int(dur * 100))
    if len(env) <= n:
        return 0.0, len(env) / 100.0
    lin = [10 ** (max(-80.0, v) / 10.0) for v in env]   # мощность
    acc = [0.0]
    for v in lin:
        acc.append(acc[-1] + v)
    best, bi = -1.0, 0
    for i in range(0, len(env) - n + 1, 10):
        e = acc[i + n] - acc[i]
        if e > best:
            best, bi = e, i
    return bi / 100.0, bi / 100.0 + dur


def _eventful(env):
    """Есть ли в записи события (звон, крик): сильный перепад уровня между тихими и громкими местами. Ровный шум (дождь, ветер) — нет."""
    if not env or len(env) < 200:
        return False
    srt = sorted(env)
    lo, hi = srt[int(len(srt) * 0.2)], srt[int(len(srt) * 0.95)]
    return hi - lo >= 12.0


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


def wave(path, n=44):
    """Форма звука для рисования волны: n столбиков 0…100 (громкость по участкам, самый громкий = 100)."""
    env = envelope(path)
    if not env:
        return []
    lin = [10 ** (max(-70.0, e) / 20.0) for e in env]
    n = max(8, int(n))
    step = len(lin) / float(n)
    bars = [max(lin[int(i * step):max(int(i * step) + 1, int((i + 1) * step))]) for i in range(n)]
    top = max(bars) or 1.0
    return [max(6, int(round(100 * (b / top) ** 0.6))) for b in bars]


def prepare(src, out, kind="single", count=1, dur=3.0, peak_db=-3.0, trim=None):
    """Звук → готовый кусок для сведения: тишина и хвост обрезаны, затухание на стыках, пик выровнен.
    kind: single — первое событие (книга, дверь); repeat — count событий подряд (шаги); loop — ровный кусок dur секунд (дождь, ветер);
    whole — как есть (короткие звуки библиотеки). Возвращает {"start","end","len"} в секундах исходного файла."""
    total = duration(src)
    try:
        tr = (float(trim[0]), float(trim[1])) if trim and len(trim) == 2 else None
    except (TypeError, ValueError):
        tr = None
    if tr and total > 0 and 0 <= tr[0] < tr[1] <= total + 0.05:  # границы подвинул сам пользователь
        t0, t1 = tr[0], min(tr[1], total)
        fi, fo = 0.01, min(0.35, max(0.05, (t1 - t0) * 0.15))
    elif kind == "whole" or total <= 0:
        t0, t1, fi, fo = 0.0, total, 0.005, min(0.3, max(0.03, total * 0.12))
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
                t1 = _event_end(env, ons[k - 1], nxt, max_len=max(0.6, min(6.0, float(dur) if dur else 2.5)))
                if kind == "repeat" and dur:  # серия не длиннее задуманного (по умолчанию в полтора раза от «за сколько секунд»)
                    t1 = min(t1, t0 + max(2.0, float(dur) * 1.5))
                fi, fo = 0.01, min(0.35, max(0.1, (t1 - t0) * 0.2))
        else:
            d = max(1.0, min(float(dur) or 6.0, total - 0.5))
            if _eventful(env):  # крик, звон, скрип: самый насыщенный кусок (само событие, а не улица или пауза до него), начало подтягиваем к началу звука
                t0, _t1 = _loudest_window(env, d)
                near = [o for o in onsets(env) if t0 - 0.6 <= o <= t0 + 0.6]
                if near:
                    t0 = max(0.0, min(near) - 0.05)
                t1 = min(total, t0 + d)
                t0 = max(0.0, t1 - d)
                fi, fo = 0.05, min(1.5, max(0.3, d * 0.3))
            else:  # ровный шум (дождь, ветер, толпа): самый ровный кусок
                t0, t1 = _stable_window(env, d)
                fi, fo = 0.5, 0.8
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
    af = f"atrim=start={t0:.3f}:end={t1:.3f},asetpts=PTS-STARTPTS,volume={gain:.2f}dB,afade=t=in:d={fi:.3f}:curve=qsin,afade=t=out:st={max(0.0, ln - fo):.3f}:d={fo:.3f}:curve=qsin"
    if kind != "loop":
        af += f",alimiter=limit={10 ** ((peak_db + 0.5) / 20):.3f}"
    _run(["-i", src, "-af", af, "-ar", "44100", "-ac", "2", out])
    return {"start": round(t0, 2), "end": round(t1, 2), "len": round(ln, 2), "fade": round(fo, 2)}


def is_stitched(src):
    """Звук, который мы сами собрали из одного удара × N (имя вида g_…_0s.wav): число ударов уже точное, обрезка по ударам не нужна."""
    return bool(re.search(r"_\d+s\.wav$", str(src or "")))


def prepared(src, kind="single", count=1, dur=3.0, cache_dir=None, trim=None):
    """prepare() с кэшем: тот же файл с теми же настройками второй раз не режется."""
    d = cache_dir or os.path.join(DATA, "sfx_cache")
    os.makedirs(d, exist_ok=True)
    st = os.stat(src)
    key = hashlib.sha1(f"{os.path.abspath(src)}|{st.st_size}|{int(st.st_mtime)}|{kind}|{int(count)}|{round(float(dur), 1)}|{list(trim) if trim else ''}|v1".encode()).hexdigest()[:14]
    out = os.path.join(d, key + ".wav")
    if not (os.path.isfile(out) and os.path.getsize(out) > 200):
        prepare(src, out, kind, count, dur, trim=trim)
        try:  # кэш не растёт бесконечно: оставляем 200 последних
            old = sorted((os.path.join(d, x) for x in os.listdir(d) if x.endswith(".wav")), key=os.path.getmtime)
            for x in old[:-200]:
                os.remove(x)
        except OSError:
            pass
    return out


# ---------- настройки ----------

SND_MIN_DB = -34.0  # самый тихий уровень включённого звука по сюжету
ATM_MAX_BELOW = 40.0  # фон не тише, чем на 40 дБ ниже голоса (иначе его просто нет)
ATM_MIN_BELOW = 12.0  # и не громче, чем на 12 дБ ниже голоса: фон — только дополнение
ATM_VOL_DEF = 70.0     # громкость фона по умолчанию: на 16 дБ тише голоса (было 50 — 20 дБ: под речью фон терялся)
ATM_DUCK_DEF = 4.0     # и прижимается под речью на 4 дБ (было 6)


SND_MAX_VOL = 133.3  # ползунок звука выше 100 — громче оригинала, до +12 дБ (как в CapCut); пики прижимает ограничитель


def vol_to_db(vol):
    """Ползунок 0..133 → усиление в дБ относительно пика −3 дБ: 50 → −18 дБ, 100 → 0, 133 → +12, 0 → тишина."""
    v = max(0.0, min(SND_MAX_VOL, float(vol)))
    if v <= 0:
        return -90.0
    return max(SND_MIN_DB, -36.0 + v * 0.36 - (max(0.0, 5.0 - v) * 6.0))  # предохранитель: включённый звук не тише SND_MIN_DB (выключают его включателем)


_NUMW = {"several": 3, "multiple": 3, "few": 3, "couple": 2, "несколько": 3, "пару": 2, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twice": 2, "thrice": 3,
         "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "дважды": 2, "трижды": 3}


_DISCRETE = ("bell", "knock", "strike", "gunshot", "gun shot", "footstep", "step", "thud", "slam", "clap", "chime", "hammer", "clang",
             "crow", "bark", "meow", "roar", "howl", "chirp", "quack", "cluck", "neigh", "bleat", "moo", "snort", "scream", "shout",
             "колокол", "звон", "стук", "удар", "шаг", "выстрел", "хлопок", "кукаре", "лай", "мяу", "рык", "вой", "чирик", "кряк", "ржан", "мычан", "фырка", "крик")
_STEADY = ("rain", "wind", "breeze", "river", "stream", "waterfall", "ocean", "sea", "waves", "crowd", "chatter", "murmur", "humming", "hum", "drone", "ambience",
           "ambient", "background", "traffic", "engine", "crackling", "rustl", "storm", "forest", "noise", "sizzl",
           "шум", "дожд", "ветер", "река", "ручей", "море", "толп", "гул", "фон", "треск огня", "лес", "шелест", "прибой", "гроза")


def _has_word(text, words):
    """Есть ли в тексте одно из слов: короткие (до 3 букв) — целиком, длинные — как начало слова (bark → barking, колокол → колокола). Подстрока внутри слова не считается (hum ≠ human)."""
    toks = re.findall(r"[a-zа-яё]+", str(text or "").lower())
    for w in words:
        w = w.strip()
        if " " in w:
            if w in " ".join(toks):
                return True
        elif w.isascii():  # английское слово: только его формы (crow → crows, crowing, crowed), но не «crowd» и не «human» для «hum»
            forms = {w, w + "s", w + "es", w + "ed", w + "ing", w + w[-1] + "ing", w + w[-1] + "ed"}
            if w.endswith("e"):
                forms |= {w[:-1] + "ing", w + "d"}
            if any(tk in forms for tk in toks):
                return True
        elif any(tk.startswith(w) for tk in toks):  # русский корень: колокол → колокола, колоколов
            return True
    return False


def is_steady(*texts):
    """Ровный непрерывный звук (дождь, ветер, толпа): только такому подходит «протяжённый». Всё остальное — отдельные события."""
    return _has_word(" ".join(str(x or "") for x in texts), _STEADY)


def is_discrete(*texts):
    """Звук из отдельных событий (колокол, стук, шаги, крик), а не ровный шум: такому нужен «удар × N», а не протяжённый звук."""
    return _has_word(" ".join(str(x or "") for x in texts), _DISCRETE)


def infer_count(*texts):
    """Сколько раз звучит звук, если в описании сказано словом или цифрой («three slow knocks», «три удара», «5 шагов»); иначе 0."""
    for t in texts:
        for w in re.findall(r"[a-zа-яё]+|\d+", str(t or "").lower()):
            if w.isdigit() and 2 <= int(w) <= 12:
                return int(w)
            if w in _NUMW:
                return _NUMW[w]
    return 0


def event_kind(prompt, ru, count=0):
    """Тип «Протяжённый» подходит только ровному шуму. Для остального → ("repeat", n) или ("single", 1); ровный шум → None (остаётся протяжённым)."""
    if is_steady(prompt, ru) and not is_discrete(prompt, ru):
        return None
    n = int(count or 0) if int(count or 0) > 1 else (infer_count(prompt, ru) or 0)
    once = _has_word(" ".join(str(x or "") for x in (prompt, ru)), ("once", "single", "one", "одна", "один"))
    if n >= 2:
        return ("repeat", n)
    if is_discrete(prompt, ru) and not once:
        return ("repeat", 3)
    return ("single", 1)


_REPEAT_W = ("knock", "step", "footstep", "walk", "walking", "march", "hammer", "gunshots", "shots", "tick", "drip", "typing",
             "стук", "шаг", "ход", "топот", "марш", "молот", "выстрелы", "капл", "печата")
_LONG_W = ("crow", "bark", "howl", "meow", "neigh", "bleat", "quack", "cluck", "moo", "scream", "shout", "yell", "creak", "squeak", "screech", "scrape", "siren",
           "whistle", "horn", "bell", "chime", "ring", "moan", "groan", "roar", "buzz", "rumble", "thunder", "thunderclap", "applaud", "applause", "cheer", "cheering", "ovation", "аплодис", "овац", "ликован", "ура",
           "кукаре", "лай", "вой", "мяу", "ржан", "мычан", "кряк", "крик", "скрип", "скрежет", "сирен", "свист", "гудок", "колокол", "звон", "стон", "рык", "гул", "гром", "жужж")
_ONCE_W = ("once", "single", "one", "одна", "один", "одиночн")


def effective_kind(kind, prompt, ru, count=0):
    """Тип звука: «авто» (и «протяжённый» у старых карточек) определяется по описанию, как его слышит человек:
    повторяющиеся удары (стук, шаги, выстрелы) → repeat (число из текста, иначе 3);
    один звук, который длится (крик петуха, скрип ворот, звон, сирена, дождь) → loop («протяжённый»);
    короткий удар (кулаком в дверь, хлопнула дверь, упала книга) → single.  → (kind, count)."""
    if kind not in ("auto", "loop"):
        return kind, count
    t = " ".join(str(x or "") for x in (prompt, ru))
    once = _has_word(t, _ONCE_W)
    rep, lng = _has_word(t, _REPEAT_W), _has_word(t, _LONG_W)
    n = int(count or 0) if int(count or 0) > 1 else (infer_count(prompt, ru) or 0)
    if rep and not once:
        return "repeat", max(2, n or 3)
    if lng:
        return "loop", 1
    if is_steady(prompt, ru):
        return "loop", 1
    if n >= 2:
        return "repeat", n
    return "single", 1


def _trim_of(v):
    try:
        a, b = float(v[0]), float(v[1])
        return [round(a, 3), round(b, 3)] if 0 <= a < b <= 600 else None
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def _duck_of(v):
    try:
        return max(3.0, min(10.5, float(v if v is not None else ATM_DUCK_DEF)))
    except (TypeError, ValueError):
        return ATM_DUCK_DEF


def _db_or_none(x, lim):
    """Поправка громкости в дБ (±lim) или None — «не задана»."""
    if x is None or x == "":
        return None
    try:
        return round(max(-float(lim), min(float(lim), float(x))), 1)
    except (TypeError, ValueError):
        return None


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
        kind = c.get("kind") if c.get("kind") in ("single", "repeat", "loop", "auto") else "single"
        try:
            pos = max(0.0, min(1.0, float(c.get("pos")))) if c.get("pos") is not None else None
        except (TypeError, ValueError):
            pos = None
        try:
            vol = max(0.0, min(SND_MAX_VOL, float(c.get("vol", 55))))
        except (TypeError, ValueError):
            vol = 55.0
        cues.append({"id": str(c.get("id") or f"c{i + 1}")[:30], "text": text, "trigger": trig, "ru": " ".join(str(c.get("ru") or "").split())[:80],
                     "kind": kind, "count": max(1, min(30, int(c.get("count") or 1) if (int(c.get("count") or 1) > 1 or kind != "repeat") else (infer_count(c.get("prompt"), c.get("ru")) or 1))), "dur": max(0.5, min(60.0, float(c.get("dur") or 3.0))),
                     "trim": _trim_of(c.get("trim")), "etype": effective_kind(kind, c.get("prompt"), c.get("ru"), c.get("count") or 1)[0] if kind in ("auto", "loop") else kind, "sound": str(c.get("sound") or "")[:60], "prompt": " ".join(str(c.get("prompt") or "").split())[:400], "vol": vol, "pos": pos,
                     "on": c.get("on", True) is not False, "key": c.get("key", True) is not False, "off": _db_or_none(c.get("off"), 24), "auto": _db_or_none(c.get("auto"), 12),
                     "ev": (bool(c.get("ev")) if c.get("ev") is not None else None)})
    g = v.get("gfx") if isinstance(v.get("gfx"), dict) else {}
    try:
        gv = max(0.0, min(100.0, float(g.get("vol", 45))))
    except (TypeError, ValueError):
        gv = 45.0
    a = v.get("atm") if isinstance(v.get("atm"), dict) else {}
    segs = []
    for i, sg in enumerate((a.get("segs") or [])[:30]):
        if not isinstance(sg, dict):
            continue
        try:
            pos = max(0.0, min(1.0, float(sg.get("pos")))) if sg.get("pos") is not None else None
        except (TypeError, ValueError):
            pos = None
        try:
            sv = max(0.0, min(100.0, float(sg.get("vol")))) if sg.get("vol") is not None else None  # своя громкость участка (поверх общей)
        except (TypeError, ValueError):
            sv = None
        vars_ = [str(x)[:40] for x in (sg.get("vars") or []) if isinstance(x, str) and "~" in x][:6]  # сделанные для участка варианты фона
        segs.append({"id": str(sg.get("id") or f"a{i + 1}")[:30], "from_text": " ".join(str(sg.get("from_text") or "").split())[:200], "kind": str(sg.get("kind") or "")[:40],
                     "ru": " ".join(str(sg.get("ru") or "").split())[:80], "pos": pos, "on": sg.get("on", True) is not False, "vol": sv, "vars": vars_, "trim": _trim_of(sg.get("trim")),
                     "off": _db_or_none(sg.get("off"), 12), "auto": _db_or_none(sg.get("auto"), 8), "scene": max(-1, min(1, int(sg.get("scene") or 0))) if str(sg.get("scene") or "0").lstrip("-").isdigit() else 0,
                     "why": " ".join(str(sg.get("why") or "").split())[:80]})
    try:
        av = max(0.0, min(100.0, float(a.get("vol", ATM_VOL_DEF))))
    except (TypeError, ValueError):
        av = ATM_VOL_DEF
    try:
        dens = max(1, min(5, int(v.get("density") or 3)))
    except (TypeError, ValueError):
        dens = 3
    return {"on": v.get("on", True) is not False, "density": dens, "cues": cues, "allofs": _db_or_none(v.get("allofs"), 12) or 0.0,
            "gfx": {"on": bool(g.get("on")), "ovl": g.get("ovl", True) is not False, "bars": g.get("bars", True) is not False, "vol": gv},
            "atm": {"on": bool(a.get("on")), "vol": av, "segs": segs, "duck": a.get("duck", True) is not False, "duck_db": _duck_of(a.get("duck_db"))}}


# ---------- подбор звуков по сценарию ----------

CUES_SYSTEM = """Ты звукорежиссёр документальных роликов. В тексте озвучки найди места, где текст ПРЯМО описывает звук, который можно услышать: упала книга, хлопнула дверь, зазвонил телефон, шаги по лестнице, ударил гром, вода, огонь, выстрел. Метафоры и абстракции («тишина повисла», «сердце упало») не подходят.
Верни только JSON: {"cues":[{"text":"цитата из текста, 5–14 слов подряд, дословно","trigger":"1–4 слова внутри цитаты, дословно, где должен прозвучать звук","ru":"что за звук, по-русски, 2–5 слов с большой буквы","kind":"single | repeat | loop","count":число,"dur":число,"sound":"id из каталога или пустая строка","prompt":"запрос для генератора звуков по-английски: только сам звук крупно — что звучит и из чего (металл, дерево), без погоды, ветра, атмосферы и фона места (фон — отдельный слой), без музыки и голосов","imp":число}]}
kind: single — короткий одиночный звук-удар (удар кулаком в дверь, хлопнула дверь, упала книга, щелчок); repeat — повторяющиеся удары: шаги, ходьба, стук в дверь, выстрелы, аплодисменты (в count их число из текста, иначе 3; dur — за сколько секунд); loop — один звук, который длится: крик петуха, скрип ворот, звон колоколов, сирена, вой, а также ровный шум (дождь, ветер; в dur секунды 2–8).
imp — значимость звука: 3 — без него сцена теряет силу (выстрел, удар грома, звон колоколов, крик, падение, ключевой стук); 2 — хороший, усиливает; 1 — мелкая деталь. Тройки редкие: примерно одна на 8–10 минут текста.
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


def find_near(flat, idx, qk, off=0, start=0):
    """Позиция фразы qk в «плоском» тексте: сначала в своём куске (от смещения off), потом с начала. Одинаковые фразы в разных частях сценария больше не склеиваются в первое место."""
    import bisect
    s0 = bisect.bisect_left(idx, off) if off else 0
    at = flat.find(qk, max(s0, start))
    return at if at >= 0 else flat.find(qk, start)


def split_text(text, size=12000):
    """Длинный сценарий → куски до size символов по границам слов: нейросети нельзя отдавать весь текст за раз, а резать «первые N символов» нельзя — теряется всё остальное."""
    text = text or ""
    if len(text) <= size:
        return [text]
    parts, i = [], 0
    while i < len(text):
        j = min(len(text), i + size)
        if j < len(text):
            k = text.rfind(" ", i + size - 400, j)
            j = k if k > i else j
        parts.append(text[i:j])
        i = j
    return parts


def chunk_resps(llm, make_system, text, n_total, max_tokens):
    """Ответы нейросети по каждому куску сценария по порядку (до 3 запросов параллельно). n_total делится по кускам."""
    import concurrent.futures as cf
    parts = split_text(text)
    per = max(2, -(-int(n_total) // len(parts)))
    def ask(part):
        return llm.chat_json(make_system(per), "Текст озвучки:\n\n" + part, max_tokens=max_tokens)
    if len(parts) == 1:
        resps = [ask(parts[0])]
    else:
        with cf.ThreadPoolExecutor(max_workers=3) as ex:
            resps = list(ex.map(ask, parts))
    off = 0
    for part, r in zip(parts, resps):  # смещение куска в полном тексте: фразу ищем в «своём» куске, а не с начала сценария
        if isinstance(r, dict):
            r["_off"] = off
        off += len(part)
    return resps


def chunk_items(llm, make_system, text, n_total, key, max_tokens):
    """Как chunk_resps, но сразу список items из поля key всех кусков."""
    items = []
    resps = chunk_resps(llm, make_system, text, n_total, max_tokens)
    for r in resps:
        got = r.get(key) if isinstance(r, dict) else r
        off = r.get("_off", 0) if isinstance(r, dict) else 0
        for x in (got or []):
            if isinstance(x, dict):
                x["_off"] = off
                items.append(x)
            elif x:
                items.append(x)
    return items


def _imp_of(v):
    try:
        return max(1, min(3, int(float(v))))
    except (TypeError, ValueError):
        return 2


_AMBIENT_RE = re.compile(r"\b(wind|windy|gusts?|breeze|atmosphere|atmospheric|ambien\w*|background|outdoors?|rural|weather|air)\b", re.I)
_AMBIENT_RU = ("ветер", "ветр", "вьюг", "метел", "шторм", "дожд", "гроз", "атмосфер", "фон")


def focus_prompt(prompt, ru=""):
    """Запрос звука без «атмосферы»: модель пишет «скрип ворот в порывах ветра, атмосфера деревни» — и генератор отдаёт ветер.
    Убираем куски про ветер, погоду и фон места (если сам звук не про них) и просим звук крупно, без фона."""
    p = " ".join(str(prompt or "").split())
    if not p or any(w in str(ru or "").lower() for w in _AMBIENT_RU):
        return p
    p = re.sub(r"\s*\b(in|with|amid|among|under|against|through)\b[^,.;]*?" + _AMBIENT_RE.pattern + r"[^,.;]*", "", p, flags=re.I)
    parts = [x for x in re.split(r"\s*[,;]\s*", p) if x and not _AMBIENT_RE.search(x)]
    p = ", ".join(parts).strip(" ,.")
    return (p + ", close-up, isolated, no background ambience") if p else " ".join(str(prompt or "").split())


def find_cues(llm, text, duration_s=None, user_lib=None, limit=None, density=3):
    """Места со звуками по тексту озвучки → [{"text","trigger","ru","kind","count","dur","sound","prompt","pos"}]. Работает на любом языке сценария."""
    text = (text or "").strip()
    words = len(text.split())
    if words < 40:
        return []
    n = limit or max(3, min(max(12, int((duration_s or 0) / 300)), int(round((duration_s / 90.0) if duration_s else words / 220.0))))
    mult = {1: 0.4, 2: 0.7, 3: 1.0, 4: 1.5, 5: 2.2}.get(int(density or 3), 1.0)  # «Сколько звуков»: минимум … максимум
    if not limit:
        n = max(2, int(round(n * mult)))
    cat = [f"{ids[0]}… ({ru}; варианты: {', '.join(ids)})" for _k, ru, ids in story_catalog()]
    for u in (user_lib or [])[:40]:
        cat.append(f"{u['id']} — {u.get('ru') or u.get('name') or 'свой звук'} (мой звук)")
    items = chunk_items(llm, lambda per: CUES_SYSTEM % ("; ".join(cat) or "пусто", per), text, n, "cues", 1800)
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
        at = find_near(flat, idx, qk, it.get("_off", 0))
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
        hint = it.get("kind")
        kind = "auto"  # тип определяет программа по описанию звука; подсказку нейросети (single/repeat/loop) используем только для числа ударов
        try:
            cnt = max(1, min(30, int(it.get("count") or (3 if hint == "repeat" else 1))))
        except (TypeError, ValueError):
            cnt = 3 if hint == "repeat" else 1
        try:
            dur = max(1.0, min(10.0, float(it.get("dur") or 4.0)))
        except (TypeError, ValueError):
            dur = 4.0
        out.append({"id": f"c{len(out) + 1}", "text": q, "trigger": trig, "ru": " ".join(str(it.get("ru") or "").split())[:80] or "Звук", "kind": kind, "count": cnt, "dur": dur,
                    "sound": sid, "prompt": " ".join(str(it.get("prompt") or "").split())[:400], "vol": 55, "pos": round(pos, 4), "on": True,
                    "imp": _imp_of(it.get("imp"))})
    out.sort(key=lambda o: o["pos"])
    limit = int(n * 1.5) + 2  # всего звуков не больше; оставляем самые значимые и равномерно по ролику (а не «первые N»: пропадёт конец)
    if len(out) > limit:
        keep, room = set(), limit
        for imp in (3, 2, 1):
            grp = [i for i, o in enumerate(out) if o["imp"] == imp]
            if room <= 0 or not grp:
                continue
            take = grp if len(grp) <= room else [grp[int(k * len(grp) / room)] for k in range(room)]
            keep |= set(take); room -= len(take)
        out = [o for i, o in enumerate(out) if i in keep]
        for i, o in enumerate(out):
            o["id"] = f"c{i + 1}"
    # главные: значимость 3, но не больше одного на ~10 минут (и не меньше 3); если нейросеть тройки не расставила — равномерно четверть списка
    cap = max(2, int(round((max(3, int((duration_s or 0) / 600) + 2) if duration_s else max(3, len(out) // 3)) * mult)))
    keys = [i for i, o in enumerate(out) if o["imp"] >= 3]
    if not keys and out:
        keys = [int(i * len(out) / max(1, len(out) // 4 or 1)) for i in range(max(1, len(out) // 4 or 1))]
    if len(keys) > cap:
        keys = [keys[int(i * len(keys) / cap)] for i in range(cap)]
    need = min(len(out), max(2 if mult < 1 else 3, int(((duration_s or 0) / 900 + 1) * mult)))  # главных не меньше двух-трёх (и по одному на ~15 минут)
    if int(density or 3) >= 5:  # «Максимум»: все найденные считаются главными
        keys = list(range(len(out)))
    if len(keys) < need:
        free = [i for i in range(len(out)) if i not in set(keys)]
        step = max(1, len(free) // max(1, need - len(keys)))
        keys = sorted(set(keys) | set(free[::step][:need - len(keys)]))
    for i, o in enumerate(out):
        o["key"] = i in set(keys)
        o["on"] = o["key"]  # остальные найдены, но выключены: включаются по желанию
    fix_ru_names(llm, out)
    return out


def _has_ru(t):
    return bool(re.search("[а-яёА-ЯЁ]", str(t or "")))


def fix_ru_names(llm, cues):
    """Название карточки по-русски: если нейросеть его не дала (пусто, «Звук» или не по-русски) — берём из каталога по звуку,
    иначе одним запросом просим перевести описание. Не вышло — оставляем как есть (карточка не падает)."""
    bad = [c for c in cues if not c.get("ru") or c["ru"] == "Звук" or not _has_ru(c["ru"])]
    if not bad:
        return
    idx = index()
    left = []
    for c in bad:
        e = idx.get(str(c.get("sound") or ""))
        if e and e.get("ru") and _has_ru(e["ru"]):
            c["ru"] = str(e["ru"])[:80]
        else:
            left.append(c)
    if not left or llm is None:
        return
    try:
        lst = "\n".join(f'{i + 1}. {str(c.get("prompt") or c.get("ru") or "")[:140]} | фраза: {str(c.get("trigger") or c.get("text") or "")[:100]}' for i, c in enumerate(left[:40]))
        r = llm.chat_json("Дай короткое русское название звука для карточки (2–4 слова, без точки), по описанию звука и фразе из сценария. "
                          'Ответ строго JSON: {"names": ["название 1", "название 2", ...]} — по одному на каждый пункт, в том же порядке.',
                          lst, max_tokens=600)
        names = (r.get("names") if isinstance(r, dict) else r) or []
        for c, n in zip(left, names):
            n = " ".join(str(n or "").split())[:80]
            if n and _has_ru(n):
                c["ru"] = n
    except Exception:
        pass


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
            if c.get("trim"):  # границы выставлены вручную
                f = prepared(src, "whole", 1, 0, cache_dir, trim=c["trim"])
            elif entry or is_stitched(src):  # звуки библиотеки и собранные нами удары уже короткие и чистые
                f = prepared(src, "whole", 1, 0, cache_dir)
            else:
                k2, n2 = effective_kind(c["kind"], c.get("prompt"), c.get("ru"), c["count"])  # «авто»: по описанию; крик, звон, стук — события, а не ровный шум
                f = prepared(src, k2, n2, c["dur"], cache_dir, trim=c.get("trim"))
        except Exception as e:
            miss += 1
            log(f"звуки: «{c['ru']}» не подготовился ({str(e)[:120]}) — пропускаю")
            continue
        t0 = max(0.0, loc[0] - 0.05)
        if total and t0 >= total - 0.3:
            continue
        item = {"file": f, "t0": round(t0, 2), "db": round(vol_to_db(c["vol"]), 1), "name": c["ru"] or c["sound"]}
        if (c.get("etype") or c.get("kind")) == "loop":  # протяжённые звуки (аплодисменты, толпа, дождь) идут под голосом: прижимаются, пока говорит диктор
            item["sc"] = True
            item["duck"] = cue_duck(c, src)
        out.append(item)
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


# ---------- атмосфера: тихий фон под картинку, участками по сценарию ----------

_AMB_EXTRA = {'room_calm': {'ru': 'тихая комната, дом', 'theme': 'помещение, дом, комната, разговор, тишина', 'scene': 'Quiet indoor room tone inside a house: very faint low air hum, soft distant creaks of an old wooden house, a clock ticking very quietly far away, calm.', 'gain': -1.0, 'group': 'interior'}, 'house_night': {'ru': 'ночной дом: тишина и сверчки за окном', 'theme': 'ночь, дом, спальня, тишина', 'scene': 'A quiet house at night: deep silence with faint crickets chirping outside the window, slight wooden creaks, a very light distant breeze.', 'gain': -1.0, 'group': 'interior'}, 'hearth': {'ru': 'в доме потрескивает очаг', 'theme': 'очаг, камин, печь, тёплый дом, вечер', 'scene': 'A small wood fire crackling softly in a hearth inside a quiet room, soft wood pops, warm and calm, close.', 'gain': 0.0, 'group': 'interior'}, 'shop_crowd': {'ru': 'лавка, рынок: приглушённый гул людей', 'theme': 'лавка, магазин, рынок, люди вдали', 'scene': 'Inside a small village shop: soft muffled murmur of a few people talking in the background, no clear words, faint rustle of goods and footsteps.', 'gain': -1.0, 'group': 'interior', 'murmur': True}, 'church_hall': {'ru': 'церковь, гулкое каменное помещение', 'theme': 'церковь, храм, зал, каменные стены', 'scene': 'Inside a large stone church: very quiet reverberant room tone, faint distant echo, hushed air.', 'gain': -1.0, 'group': 'interior'}, 'courtyard': {'ru': 'двор: куры, ветер, далёкие птицы', 'theme': 'двор, ферма, ранчо, хозяйство', 'scene': 'A rural farmyard in daytime: light breeze, a few chickens clucking softly, distant birds, calm.', 'gain': 0.0, 'group': 'street'}, 'street_town': {'ru': 'улица городка: шаги и голоса вдали', 'theme': 'улица, площадь, городок, прохожие', 'scene': 'A quiet old town street in daytime: distant footsteps, a cart rolling far away, faint indistinct murmur of people far in the background, no clear words, light breeze.', 'gain': -1.0, 'group': 'street', 'murmur': True}, 'night_outdoor': {'ru': 'ночь на улице: сверчки, лёгкий ветер', 'theme': 'ночь, улица, двор, сверчки', 'scene': 'A calm night outdoors in a village: crickets chirping steadily, light wind in the trees, otherwise very quiet.', 'gain': -1.0, 'group': 'street'}}  # виды фона для помещений и улицы: заложены в программу, чтобы работали и со старой папкой sounds без этих записей


def amb_index():
    d = lib_dir()
    try:
        with open(os.path.join(d, "index.json"), encoding="utf-8") as f:
            file_amb = json.load(f).get("ambience") or {}
    except (OSError, ValueError):
        file_amb = {}
    out = {k: dict(v) for k, v in _AMB_EXTRA.items()}  # новые виды — в начале списка
    out.update(file_amb)
    for k, v in amb_user().items():  # фоны, сделанные под ролики (Voicer по описанию места из сценария)
        out[k] = dict(v, user=True)
    return out


def _amb_user_path():
    return os.path.join(DATA or ".", "amb_user.json")


def amb_user():
    """Фоны под ролики: {id: {ru, scene, group, video, made}}; id начинается с «u_»."""
    try:
        with open(_amb_user_path(), encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, dict) and str(k).startswith("u_")} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def amb_user_add(entries):
    """Добавить/обновить фоны под ролик: [{id, ru, scene, group, video}]."""
    import time as _t
    d = amb_user()
    for e in entries:
        k = e["id"]
        old = d.get(k) or {}
        d[k] = {"ru": e.get("ru") or old.get("ru") or "фон", "scene": e.get("scene") or old.get("scene") or "", "group": e.get("group") or old.get("group") or "nature",
                "theme": e.get("ru") or "", "video": e.get("video") or old.get("video") or "", "made": old.get("made") or int(_t.time()), "gain": 0.0,
                "events": e.get("events") or old.get("events") or []}
    try:
        os.makedirs(os.path.dirname(_amb_user_path()) or ".", exist_ok=True)
        tmp = _amb_user_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _amb_user_path())
    except OSError:
        pass
    return d


def amb_user_id(video, place):
    import hashlib
    return "u_" + hashlib.md5(f"{video}|{place}".lower().encode("utf-8")).hexdigest()[:10]


def amb_file(kind):
    """Петля встроенного вида атмосферы (путь) или пустая строка, если её надо сделать (Voicer)."""
    e = amb_index().get(kind)
    if e and e.get("file"):
        p = os.path.join(lib_dir(), *e["file"].split("/"))
        return p if os.path.isfile(p) else ""
    return ""


def amb_gen_file(kind):
    """Уже сделанная для этого компьютера петля вида (кэш data/sounds_gen)."""
    p = os.path.join(DATA, "sounds_gen", f"amb_{kind}.wav")
    return p if os.path.isfile(p) and os.path.getsize(p) > 1000 else ""


def amb_any(kind):
    return amb_file(kind) or amb_gen_file(kind)


def lufs(path):
    """Интегральная громкость файла (LUFS) или None."""
    try:
        r = subprocess.run([FFMPEG, "-nostats", "-i", path, "-af", "ebur128", "-f", "null", "-"], capture_output=True, text=True, timeout=120,
                           **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
        m = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", r.stderr or "")
        return float(m[-1]) if m else None
    except Exception:
        return None


def normalize_lufs(path, target=-30.0):
    """Выровнять громкость файла на месте до target LUFS (как у встроенных петель), с ограничителем пиков."""
    cur = lufs(path)
    if cur is None or cur < -70:
        return path
    gain = max(-20.0, min(32.0, target - cur))
    tmp = path + ".norm.wav"
    _run(["-i", path, "-af", f"volume={gain:.2f}dB,alimiter=limit=0.89", "-ar", "44100", "-ac", "2", tmp])
    os.replace(tmp, path)
    return path


def make_seamless(src, out, xf=2.0):
    """Склеить конец с началом плавно (равная мощность), чтобы кусок можно было крутить по кругу без шва."""
    T = duration(src)
    xf = max(0.5, min(float(xf), T / 4.0))
    fc = (f"[0:a]atrim=start={T - xf:.3f}:end={T:.3f},asetpts=PTS-STARTPTS[tl];"
          f"[0:a]atrim=start=0:end={xf:.3f},asetpts=PTS-STARTPTS[hd];"
          f"[tl][hd]acrossfade=d={xf:.3f}:c1=qsin:c2=qsin[x];"
          f"[0:a]atrim=start={xf:.3f}:end={T - xf:.3f},asetpts=PTS-STARTPTS[mid];"
          f"[x][mid]concat=n=2:v=0:a=1[o]")
    _run(["-i", src, "-filter_complex", fc, "-map", "[o]", "-ar", "44100", "-ac", "2", out])
    return out


def amb_trim(src, a, b):
    """Часть петли фона [a, b] секунд как новая бесшовная петля (кэш data/sounds_gen); громкость −30 LUFS как у остальных."""
    import hashlib
    a, b = max(0.0, float(a)), float(b)
    if b - a < 5.0:
        b = a + 5.0
    h = hashlib.md5(f"{os.path.abspath(src)}|{int(os.path.getmtime(src))}|{a:.2f}|{b:.2f}".encode("utf-8")).hexdigest()[:10]
    d = os.path.join(DATA, "sounds_gen")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, f"amb_trim_{h}.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        return out
    raw = out + ".cut.wav"
    _run(["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", src, "-ar", "44100", "-ac", "2", raw])
    try:
        make_seamless(raw, out, xf=min(2.0, (b - a) / 4.0))
        normalize_lufs(out, -30.0)
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    return out


AMB_EVENTS = {  # слышимые события места: к ровному гулу фона добавляются настоящие шаги, скрипы, кашель (иначе «церковь» звучит как шум)
    "church_hall": ["Slow footsteps echoing on a stone church floor", "A wooden pew creaks in a large empty church", "A distant cough echoing in a stone church", "A heavy wooden church door closes with a long echo"],
    "room_calm": ["An old wooden house creaks softly", "Distant footsteps in another room of a house", "A door latch clicks in a quiet house", "A clock ticks twice in a quiet room"],
    "house_night": ["A floorboard creaks in a quiet house at night", "A distant dog barks outside at night", "An owl hoots far away at night"],
    "hearth": ["A log shifts and pops in a fireplace", "Embers crackle in a hearth", "A wooden chair creaks near a fire"],
    "shop_crowd": ["A small shop door bell jingles", "Footsteps on a wooden shop floor", "A coin is placed on a wooden counter"],
    "courtyard": ["A chicken clucks in a farmyard", "A rooster crows in the distance", "A wooden gate creaks in the wind", "A horse snorts in a barn"],
    "street_town": ["Distant footsteps on a cobblestone street", "A cart wheel rolls over cobblestones far away", "A dog barks in the distance"],
    "night_outdoor": ["An owl hoots at night", "A distant dog barks at night", "Leaves rustle in a night breeze"],
}
AMB_EVENTS_GENERIC = {
    "interior": ["An old wooden house creaks softly", "Distant footsteps in another room", "A door latch clicks in a quiet room"],
    "street": ["Distant footsteps outdoors", "A dog barks in the distance", "A wooden gate creaks in the wind"],
}
BED_NOISE_EV = 4.5   # разброс редких событий (p99−p50, дБ) ниже этого у фона места — «просто гул»
BED_NOISE_LRA = 4.0  # и общий разброс (p95−p20)


def amb_group(kind):
    return (amb_index().get(str(kind).split("~")[0]) or {}).get("group") or "nature"


def amb_event_phrases(kind):
    base = str(kind).split("~")[0]
    e = amb_index().get(base) or {}
    ev = [x for x in (e.get("events") or []) if isinstance(x, str) and x.strip()]
    return ev or AMB_EVENTS.get(base) or AMB_EVENTS_GENERIC.get(e.get("group") or "", [])


def bed_events(path):
    """Насколько в фоне есть события, а не ровный гул: (p99−p50, p95−p20) по уровню 100-мс окон, дБ."""
    try:
        key = ("bed", os.path.abspath(path), int(os.path.getmtime(path)))
    except OSError:
        return (0.0, 0.0)
    if key in _MEAS:
        return _MEAS[key]
    w = sorted(x for x in _rms_windows(path, 0.1) if x > -80)
    if len(w) < 10:
        res = (0.0, 0.0)
    else:
        q = lambda p: w[min(len(w) - 1, int(len(w) * p))]
        res = (round(q(0.99) - q(0.5), 1), round(q(0.95) - q(0.2), 1))
    _MEAS[key] = res
    return res


def bed_is_noise(path, kind):
    """Фон места (дом, улица, церковь), в котором нет событий — просто шум. Природные (вода, ветер, дождь) шумом не считаются."""
    if amb_group(kind) == "nature":
        return False
    a, b = bed_events(path)
    return a < BED_NOISE_EV and b < BED_NOISE_LRA


def _flags_path():
    return os.path.join(DATA or ".", "amb_flags.json")


def amb_flags():
    try:
        with open(_flags_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def amb_flag_set(kind, **kv):
    d = amb_flags()
    d[str(kind)] = dict(d.get(str(kind)) or {}, **kv)
    try:
        os.makedirs(os.path.dirname(_flags_path()) or ".", exist_ok=True)
        with open(_flags_path() + ".tmp", "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(_flags_path() + ".tmp", _flags_path())
    except OSError:
        pass


def amb_catalog():
    return [(k, e.get("ru", ""), e.get("theme", "")) for k, e in amb_index().items() if not e.get("user")]  # фоны прошлых роликов нейросети не предлагаем: под ролик делается новый


ATM_SYSTEM = """Ты звукорежиссёр документальных роликов. Раздели текст озвучки на %d–%d последовательных частей по месту действия и обстановке (новое место, время суток или смена помещения/улицы — новая часть) и для каждой части выбери тихую фоновую атмосферу из каталога, чтобы зритель «слышал» место: в доме — звуки дома, на улице — улицы, во дворе — двора, ночью — ночи.
Правила: 1) действие в помещении (дом, комната, лавка, церковь, спальня) — берёшь вид «в помещении» (тихая комната, ночной дом, очаг, лавка…), разговор в доме — это тоже дом, а не тишина; 2) на улице, во дворе, в деревне, в городе — вид улицы или природы; 3) место не названо — бери атмосферу соседней части; 4) пустая строка — только если фон точно помешает (чистый закадровый комментарий без места, воспоминание-перебивка); 5) если в каталоге нет подходящего вида, kind пустой, а в prompt опиши фон по-английски (что звучит, без музыки и голосов).
Верни только JSON: {"segments":[{"from_text":"фраза из текста, с которой начинается часть, 4–10 слов подряд, дословно","kind":"id из каталога или пустая строка","ru":"что за обстановка, по-русски, 2–5 слов","place":"короткий ключ места латиницей (ranch_yard, silvia_bedroom, village_road_night): ОДНО и то же место ролика — один и тот же ключ, даже если оно встречается снова через несколько частей","group":"interior | street | nature","prompt":"фон именно этого места по-английски, 1–2 предложения: что тихо звучит вокруг (детали из текста: ранчо — лошади, скот, скрип ворот; спальня ночью — сверчки за окном), без музыки, без речи; пустая строка — только для тишины","events":["2–4 коротких слышимых события этого места по-английски (шаги по камню, скрип скамьи, далёкий кашель, лай собаки, стук копыт), каждое 4–8 слов, без музыки и речи — их добавят к ровному гулу, иначе фон звучит как шум"],"presence":"-1 | 0 | 1 — насколько место должно быть слышно под голосом: -1 тише обычного (спальня ночью, тихий разговор, напряжённая тишина), 0 обычно, 1 заметнее (гроза, шторм, рынок, вокзал, толпа, праздник); голос всегда главный"}]}
Текст может быть на любом языке: from_text — дословно из текста, ru пиши сам. Части идут по порядку текста, первая начинается с самого начала. Соседние части не должны иметь один и тот же вид.
Каталог (id — что звучит; темы): %s"""


_AMB_WORDS = (  # если нейросеть оставила место без фона, угадываем по её же описанию места (по-русски); порядок важен: частное раньше общего
    (("лавк", "магазин", "рынок", "базар", "торгов"), "shop_crowd"),
    (("церков", "храм", "собор", "костёл", "костел"), "church_hall"),
    (("камин", "очаг", "печь", "печк"), "hearth"),
    (("ночн", "ночью", "ночь"), None),   # ночь решается ниже: в доме или на улице
    (("двор", "ранчо", "ферм", "хозяйств", "загон"), "courtyard"),
    (("улиц", "площад", "городок", "город", "рынк", "дорог"), "street_town"),
    (("дом", "комнат", "спальн", "кухн", "интерьер", "помещен", "квартир", "прихож", "двер", "зал"), "room_calm"),
)


def guess_amb(*texts):
    """Вид фона по описанию места («Интерьер деревенской лавки» → shop_crowd), если нейросеть оставила пусто; не поняли — пусто."""
    t = " ".join(str(x or "") for x in texts).lower()
    night = any(w in t for w in ("ночн", "ночью", "ночь"))
    inside = any(w in t for w in ("дом", "комнат", "спальн", "кухн", "интерьер", "помещен", "квартир", "прихож", "двер"))
    if night:
        return "house_night" if inside else "night_outdoor"
    for words, kind in _AMB_WORDS:
        if kind and any(w in t for w in words):
            return kind
    return ""


ATM_PART_S = 240.0     # длинный ролик: примерно один участок на 4 минуты
ATM_LONG_S = 480.0     # участок длиннее 8 минут — разбираем этот кусок текста ещё раз (нейросеть могла пропустить смену места)


def find_atmos(llm, text, duration_s=None, limit=None, video="", _deep=True):
    """Участки атмосферы по тексту озвучки → [{"id","from_text","kind","ru","prompt","pos"}], pos — доля текста, где участок начинается."""
    text = (text or "").strip()
    words = len(text.split())
    if words < 60:
        return []
    n = limit or max(3, min(30, max(10, int(round((duration_s or 0) / ATM_PART_S))), int(round((duration_s / 100.0) if duration_s else words / 250.0))))
    cat = "; ".join(f"{k} — {ru} ({th})" for k, ru, th in amb_catalog())
    items = chunk_items(llm, lambda per: ATM_SYSTEM % (max(2, per // 2), per, cat), text, n, "segments", 1500)
    flat, idx = _flat(text)
    valid = set(amb_index())
    out = []
    for k, it in enumerate(items or []):
        if not isinstance(it, dict):
            continue
        q = " ".join(str(it.get("from_text") or "").split())
        qk, _ = _flat(q)
        at = find_near(flat, idx, qk, it.get("_off", 0)) if len(qk) >= 8 else -1
        if at < 0:
            if k == 0:
                at, q = 0, " ".join(text.split()[:8])  # первая часть — с начала
            else:
                continue
        pos = idx[at] / max(1, len(text)) if at > 0 else 0.0
        kind = str(it.get("kind") or "").strip()
        kind = kind if kind in valid else ""
        if not kind:
            g = guess_amb(it.get("ru"))
            kind = g if g in valid else ""
        if any(abs(pos - o["pos"]) < 0.006 for o in out) or (out and abs(pos - out[-1]["pos"]) < 0.02):
            continue
        ru = " ".join(str(it.get("ru") or "").split())[:80] or "Атмосфера"
        scene = " ".join(str(it.get("prompt") or "").split())[:400]
        place = re.sub(r"[^a-z0-9_]+", "_", str(it.get("place") or "").lower()).strip("_")[:40] or re.sub(r"[^a-z0-9_]+", "_", scene.lower())[:30]
        try:
            pres = max(-1, min(1, int(round(float(it.get("presence") or 0)))))
        except (TypeError, ValueError):
            pres = 0
        seg = {"id": f"a{len(out) + 1}", "from_text": q, "kind": kind, "ru": ru, "pos": round(pos, 4), "on": True, "lib": kind, "scene": pres}
        if video and scene:  # новый фон под этот ролик: одно место — один фон
            grp = str(it.get("group") or "").strip().lower()
            grp = grp if grp in ("interior", "street", "nature") else ((amb_index().get(kind) or {}).get("group") or "nature")
            evs = [" ".join(str(x).split())[:90] for x in (it.get("events") or []) if isinstance(x, str) and x.strip()][:4]
            seg.update(kind=amb_user_id(video, place), _new={"ru": ru, "scene": scene, "group": grp, "place": place, "events": evs})
        out.append(seg)
    out.sort(key=lambda o: o["pos"])
    out = out[:int(n * 1.5) + 2]
    if video:  # одно место — один фон: имя и описание берём у первого участка этого места
        first = {}
        for o in out:
            nw = o.pop("_new", None)
            if nw and o["kind"] not in first:
                first[o["kind"]] = {"id": o["kind"], "ru": nw["ru"], "scene": nw["scene"], "group": nw["group"], "video": video, "events": nw.get("events") or []}
        if first:
            amb_user_add(list(first.values()))
    if _deep and duration_s and out:
        out = _split_long_atm(llm, text, out, float(duration_s), video)
    return out  # куски дают по чуть-чуть сверх n: обрезать «первыми n» нельзя — пропадёт конец ролика


def _split_long_atm(llm, text, segs, dur, video):
    """Участки длиннее ATM_LONG_S: этот кусок текста разбираем ещё раз и вставляем найденные внутри места. Место одно — участок остаётся."""
    L = max(1, len(text))
    res = []
    for k, sg in enumerate(segs):
        res.append(sg)
        a = sg["pos"]
        b = segs[k + 1]["pos"] if k + 1 < len(segs) else 1.0
        span = (b - a) * dur
        if span <= ATM_LONG_S:
            continue
        ca, cb = int(a * L), int(b * L)
        sub = text[ca:cb]
        try:
            inner = find_atmos(llm, sub, span, limit=max(2, int(round(span / ATM_PART_S))), video=video, _deep=False)
        except Exception:
            inner = []
        for x in inner:
            gp = round((ca + x["pos"] * len(sub)) / L, 4)
            if gp - a < 60.0 / dur or b - gp < 60.0 / dur:   # у самого начала или конца участка — не новое место
                continue
            if x.get("kind") == sg.get("kind") and (not res or res[-1].get("kind") == x.get("kind")):
                continue  # то же место подряд — не дробим
            res.append(dict(x, pos=gp))
    for i, x in enumerate(res):
        x["id"] = f"a{i + 1}"
    return res


_MEAS = {}


def _measure(path, band=False):
    """Громкость файла: (интегральная LUFS, разброс LRA, макс. мгновенная M, пик дБ) — и при band — та же интегральная в полосе голоса 300–3400 Гц."""
    import hashlib
    try:
        k = (os.path.abspath(path), int(os.path.getmtime(path)), band)
    except OSError:
        return None
    if k in _MEAS:
        return _MEAS[k]
    def run(af):
        r = subprocess.run([FFMPEG, "-nostats", "-t", "120", "-i", path, "-af", af, "-f", "null", "-"], capture_output=True, text=True, timeout=180,
                           **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
        return r.stderr or ""
    try:
        e = run("ebur128=peak=true")
        I = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", e)
        L = re.findall(r"LRA:\s+(-?\d+(?:\.\d+)?)\s+LU", e)
        M = [float(x) for x in re.findall(r"\sM:\s*(-?\d+(?:\.\d+)?)", e) if float(x) > -70]
        Pk = re.findall(r"Peak:\s+(-?\d+(?:\.\d+)?)\s+dBFS", e)
        res = {"I": float(I[-1]) if I else None, "LRA": float(L[-1]) if L else 0.0, "M": max(M) if M else None, "peak": float(Pk[-1]) if Pk else None}
        if band:
            eb = run("highpass=f=300,lowpass=f=3400,ebur128")
            Ib = re.findall(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", eb)
            res["Iband"] = float(Ib[-1]) if Ib else None
    except Exception:
        res = None
    _MEAS[k] = res
    return res


def amb_rec_db(path):
    """Поправка записи фона (дБ): редкие громкие события (большой разброс) и шум в «голосовых» частотах — тише; ровный низкий гул — чуть громче."""
    m = _measure(path, band=True)
    if not m or m.get("I") is None:
        return 0.0
    lra = -0.35 * max(0.0, (m.get("LRA") or 0.0) - 4.0)
    b = (m.get("Iband") - m["I"]) if m.get("Iband") is not None else -3.5  # 0 — всё в полосе голоса, −8 и ниже — в основном низ
    band = max(-1.5, min(1.5, -1.5 + (-b - 1.5) * (3.0 / 6.5)))
    return round(max(-4.0, min(3.0, lra + band)), 1)


def _rms_windows(path, win=0.05):
    """Уровень (дБ RMS) файла окнами по win секунд — только ffmpeg."""
    n = int(44100 * win)
    try:
        r = subprocess.run([FFMPEG, "-nostats", "-t", "60", "-i", path, "-ac", "1", "-ar", "44100", "-af",
                            f"asetnsamples=n={n}:p=0,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120, **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
        return [float(x) for x in re.findall(r"RMS_level=(-?\d+(?:\.\d+)?)", (r.stderr or "").replace("-inf", "-120"))]
    except Exception:
        return []


SND_REF_DB = -12.0   # самое громкое 50-мс окно звука «как у обычного удара»; к нему и подтягиваем


def snd_rec_db(path):
    """Поправка записи звука (дБ): звуки выравниваются по пику, а слышим мы громкость самого сильного момента. Короткий щелчок с высоким
    пиком звучит заметно тише всплеска, а протяжённый звук вообще остаётся на уровне, который дал генератор. Меряем самое громкое окно в 50 мс."""
    k = _MEAS.get(("rec", os.path.abspath(path), int(os.path.getmtime(path)))) if os.path.isfile(path) else None
    if k is not None:
        return k
    w = [x for x in _rms_windows(path) if x > -90]
    if not w:
        return 0.0
    v = round(max(-8.0, min(8.0, SND_REF_DB - max(w))), 1)
    _MEAS[("rec", os.path.abspath(path), int(os.path.getmtime(path)))] = v
    return v


EVENT_DUCK_DB = 4.0  # событие-протяжка (скрип, звон, крик) прижимается под голосом слабее, чем ровный шум (толпа, дождь)


def is_eventful(src):
    """Скрип, звон, крик — а не ровный шум: по перепаду уровня в записи (кэш на файл)."""
    try:
        key = ("ev", os.path.abspath(src), int(os.path.getmtime(src)))
    except OSError:
        return False
    if key not in _MEAS:
        try:
            _MEAS[key] = bool(_eventful(envelope(src)))
        except Exception:
            _MEAS[key] = False
    return _MEAS[key]


def cue_duck(c, src=None):
    """Насколько прижать протяжённый звук, пока говорит диктор."""
    ev = c.get("ev")
    if ev is None and src:
        ev = is_eventful(src)
    return EVENT_DUCK_DB if ev else SOUND_DUCK_DB


SCENE_DB = 2.5  # акцент сцены: −1 / 0 / +1 → −2,5 / 0 / +2,5 дБ


VOICE_REF_LUFS = -16.0  # на этот уровень голоса рассчитаны громкости звуков и фона; у вашей озвучки он может быть другим


def voice_corr_db(vl):
    """Поправка громкости звуков и фона под настоящий уровень голоса (LUFS): голос тише эталона — звуки и фон тише на столько же."""
    try:
        return 0.0 if vl is None else max(-30.0, min(30.0, float(vl) - VOICE_REF_LUFS))
    except (TypeError, ValueError):
        return 0.0


def sc_threshold(vl):
    """Порог приглушения по голосу: у тихого голоса ниже, иначе фон не прижимался бы вовсе."""
    try:
        return 0.04 if vl is None else max(0.002, min(0.3, 10 ** ((float(vl) - 12.0) / 20.0)))
    except (TypeError, ValueError):
        return 0.04


ATM_UNDER_MUSIC = {"off": 0.0, "low": 0.08, "soft": 0.5, "keep": 1.0}  # громкость фона под музыкой: выключен / едва слышен (−22 дБ) / чуть тише (−6 дБ, по умолчанию) / как есть


def atm_music_expr(ranges, depth, r=2.0):
    """Выражение громкости фона по времени (для ffmpeg volume … eval=frame): на блоках музыки фон уходит к depth, плавно (r секунд на спад и подъём)."""
    terms = []
    for a, b in ranges or []:
        if b - a < 0.5:
            continue
        terms.append(f"(1-(1-{float(depth):.4f})*max(0,min(1,min((t-({a:.2f}-{r:.1f}))/{r:.1f},({b:.2f}+{r:.1f}-t)/{r:.1f}))))")
    return "*".join(terms[:40])


SOUND_DUCK_DB = 9.0  # насколько прижимаются протяжённые звуки по сюжету, пока говорит диктор


def atm_gain_db(vol, kind):
    """Громкость атмосферы: петли лежат на −30 LUFS, голос около −16; при 50 → −6 дБ (≈ −36 LUFS, голос на 20 дБ громче)."""
    v = max(0.0, min(100.0, float(vol)))
    if v <= 0:
        return -90.0
    g = -6.0 + (max(v, 10.0) - 50.0) * 0.2
    if v < 10.0:  # самый тихий край ползунка: плавный уход в тишину (по 3 дБ на пункт), а не обрыв из «слышно» сразу в «выключено»
        g -= (10.0 - v) * 3.0
    g = max(14.0 - ATM_MAX_BELOW, min(14.0 - ATM_MIN_BELOW, g))  # предохранитель: «тише голоса» от 10 до 40 дБ
    return g + float((amb_index().get(str(kind).split("~")[0]) or {}).get("gain", 0))


def migrate_levels(snd):
    """Один раз: сохранённые настройки со СТАРЫМИ уровнями фона по умолчанию (20 дБ, прижатие 6) переводятся на новые (16 и 4). Свои уровни не трогаем."""
    a = (snd or {}).get("atm") if isinstance(snd, dict) else None
    if not isinstance(a, dict):
        return snd
    try:
        if abs(float(a.get("vol", 50)) - 50.0) < 0.6:
            a["vol"] = ATM_VOL_DEF
            for sg in a.get("segs") or []:  # громкость участка хранится целиком (общая + поправка): сдвигаем на столько же
                if isinstance(sg, dict) and sg.get("vol") is not None:
                    sg["vol"] = max(0.0, min(100.0, float(sg["vol"]) + ATM_VOL_DEF - 50.0))
        if a.get("duck_db") is None or abs(float(a["duck_db"]) - 6.0) < 0.05:
            a["duck_db"] = ATM_DUCK_DEF
    except (TypeError, ValueError):
        pass
    return snd


def atmos_resolve(st, words, total, locate, gen=None, log=print):
    """Участки атмосферы + слова озвучки → [{"file","t0","dur","db","loop","fade","name"}]. gen(kind) → путь к петле или "" (Voicer), если вида нет в библиотеке."""
    a = settings(st)["atm"]
    if not settings(st)["on"] or not a["on"]:
        return []
    segs = [sg for sg in a["segs"] if sg["on"] and sg["kind"]]
    all_segs = [sg for sg in a["segs"] if sg["on"]]
    if not segs or not total:
        return []
    starts = []
    for sg in all_segs:
        t = None
        loc = locate(words, sg["from_text"]) if sg["from_text"] else None
        if loc:
            t = loc[0]
        elif sg.get("pos") is not None:
            t = sg["pos"] * total
        starts.append(0.0 if (t is None and not starts) else t)
    out = []
    for i, sg in enumerate(all_segs):
        if not sg["kind"]:
            continue
        t0 = starts[i]
        if t0 is None:
            log(f"атмосфера: начало участка «{sg['ru']}» не найдено — пропускаю")
            continue
        nxt = next((x for x in starts[i + 1:] if x is not None), total)
        t1 = min(total, nxt)
        if t1 - t0 < 3.0:
            continue
        f = amb_any(sg["kind"])
        if f and sg.get("trim"):  # участок использует только выбранную часть петли
            try:
                f = amb_trim(f, sg["trim"][0], sg["trim"][1])
            except Exception as e:
                log(f"атмосфера: обрезка «{sg['ru']}» не вышла ({str(e)[:100]}) — беру весь фон")
        if not f and gen:
            try:
                f = gen(sg["kind"]) or ""
            except Exception as e:
                log(f"атмосфера: «{sg['ru']}» не сделалась ({str(e)[:140]})")
        if not f:
            log(f"атмосфера: для «{sg['ru']}» нет файла — пропускаю")
            continue
        out.append({"file": f, "t0": round(t0, 2), "dur": round(t1 - t0, 2), "db": round(atm_gain_db(sg["vol"] if sg.get("vol") is not None else a["vol"], sg["kind"]), 1), "loop": True, "fade": 2.0, "name": sg["kind"], "duck": (a["duck_db"] if a.get("duck", True) else 0.0)})
    log(f"атмосфера: {len(out)} участк(а)")
    return out
