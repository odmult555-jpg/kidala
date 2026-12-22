# -*- coding: utf-8 -*-
"""
Кидальщик — Telegram-бот: берёт фото и видео из публичной папки MEGA,
срезает низ (вотермарка) и отправляет в Telegram-беседу.

Запуск:  python bot.py   (или через Docker, см. README.md)
Настройки берутся из переменных окружения / файла .env (см. .env.example).
Управление — кнопками в /menu.
"""
import os
import re
import sys
import json
import shutil
import asyncio
import logging
import tempfile
import threading
import time
import subprocess
import urllib.error
import urllib.request
import zipfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path

def _load_dotenv() -> None:
    """Читает .env рядом со скриптом (если он есть). Уже заданные переменные не перезаписывает."""
    f = Path(__file__).resolve().parent / ".env"
    if not f.is_file():
        return
    for line in f.read_text("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


_load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


TOKEN = _env("BOT_TOKEN") or _env("API_TOKEN")  # API_TOKEN подставляет Bothost
PROXY = _env("PROXY")            # нужен только если Telegram с хостинга недоступен напрямую
MEGA_USER = _env("MEGA_USER")    # необязательно: аккаунт MEGA (лимит трафика на аккаунт, а не на IP)
MEGA_PASS = _env("MEGA_PASS")
# Лимиты Telegram. Отключить их нельзя, бот просто не превышает их и не ловит штрафные паузы.
GROUP_LIMIT = 19           # сообщений за 60 с в группу/канал (каждый файл альбома — сообщение)
PRIVATE_DELAY = 1.0        # секунд на одно сообщение в личном чате
ALBUM_SIZE = 10            # файлов в альбоме (максимум Telegram — 10)
PREPARE_AHEAD = 6          # сколько файлов обрабатывать заранее, пока идёт отправка
# Лимит места на диске хостинга: скачали столько — отправили, удалили, качаем следующую порцию.
# Рядом лежат ещё обработанные копии, поэтому ставь не больше половины свободного места.
DISK_BUDGET = int(float(os.environ.get("DISK_BUDGET_MB", "300")) * 1024 * 1024)
WATCH_EVERY = 1.0          # как часто проверять занятое место при скачивании, сек
STATUS_EVERY = 20          # как часто обновлять сообщение с прогрессом, сек
CROP_REF_HEIGHT = 1280     # 70 px срезается на каждые 1280 px высоты (меняется в /menu)
TG_LIMIT_BYTES = 49_000_000  # лимит Bot API на файл — 50 МБ, берём с запасом
AUTO_STEPS = [0, 15, 60, 360, 1440]  # автосинхронизация, минуты (0 = выкл)

# Файлы, имена которых подходят под эти шаблоны (регулярные выражения), не отправляются
# (по умолчанию — рекламные «[⚡OPEN⚡]»). Список можно менять.
SKIP_PATTERNS = [r"\[.{0,4}OPEN.{0,4}\]"]

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(_env("DATA_DIR") or BASE_DIR / "kidalshchik_data")  # на хостинге смонтируй сюда volume
DOWNLOAD_DIR = DATA_DIR / "downloads"
TOOLS_DIR = DATA_DIR / "tools"
STATE_FILE = DATA_DIR / "sent.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
for _d in (DATA_DIR, DOWNLOAD_DIR, TOOLS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


from PIL import Image, ImageOps
from telegram import (ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaPhoto, InputMediaVideo, Update)
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("kidalshchik")
# без этого в окне каждые 10 с печатается запрос getUpdates вместе с токеном бота
logging.getLogger("httpx").setLevel(logging.WARNING)

sync_lock = asyncio.Lock()
cancel_event = asyncio.Event()


# ---------------------------------------------------------------- внешние программы
def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def find_ffmpeg() -> str:
    p = shutil.which("ffmpeg")
    if p:
        return p
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _find_local_megatools() -> list[str] | None:
    for exe in TOOLS_DIR.rglob("megadl.exe"):
        return [str(exe)]
    for exe in TOOLS_DIR.rglob("megatools.exe"):
        return [str(exe), "dl"]
    return None


def find_megatools() -> list[str]:
    """Возвращает команду для скачивания: ['megadl'] или ['megatools', 'dl']."""
    if shutil.which("megadl"):
        return [shutil.which("megadl")]
    if shutil.which("megatools"):
        return [shutil.which("megatools"), "dl"]
    local = _find_local_megatools()
    if local:
        return local
    if os.name != "nt":
        # на хостингах без Dockerfile программа обычно не установлена — пробуем поставить сами (нужен root)
        if shutil.which("apt-get") and hasattr(os, "geteuid") and os.geteuid() == 0:
            print("Устанавливаю megatools через apt…", flush=True)
            env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            for cmd in (["apt-get", "update", "-qq"], ["apt-get", "install", "-y", "-qq", "megatools"]):
                subprocess.run(cmd, env=env, check=False)
            if shutil.which("megadl"):
                return [shutil.which("megadl")]
            if shutil.which("megatools"):
                return [shutil.which("megatools"), "dl"]
        raise SystemExit("Не найден megatools. Установи: sudo apt install megatools  или  brew install megatools. "
                         "На хостинге используй сборку по Dockerfile из репозитория.")

    print("Скачиваю megatools…", flush=True)
    base = "https://xff.cz/megatools/builds/builds/"
    fallback = "megatools-1.11.5.20250706-win64.zip"
    name = fallback
    try:
        req = urllib.request.Request(base, headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        names = sorted(set(re.findall(r"megatools-[\d.]+-win64\.zip", html)))
        if names:
            name = names[-1]
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось получить список сборок megatools (%s), беру %s", e, fallback)
    zpath = TOOLS_DIR / name
    req = urllib.request.Request(base + name, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(zpath, "wb") as f:
        shutil.copyfileobj(r, f)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(TOOLS_DIR)
    zpath.unlink(missing_ok=True)
    local = _find_local_megatools()
    if not local:
        raise SystemExit(f"Не нашёл megatools в {TOOLS_DIR}. Скачай вручную с https://xff.cz/megatools")
    return local


FFMPEG = ""
MEGADL: list[str] = []
NET_PROXY = ""  # выбранный прокси ("" = напрямую)


def _reachable(proxy: str) -> bool:
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    try:
        urllib.request.build_opener(handler).open("https://api.telegram.org/", timeout=8)
        return True
    except urllib.error.HTTPError:
        return True  # сервер ответил — значит, доступен
    except Exception:  # noqa: BLE001
        return False


def detect_proxy() -> str | None:
    """Ищет рабочий путь до Telegram: напрямую, системный прокси, локальные порты VPN-клиентов."""
    forced = (os.environ.get("PROXY") or PROXY).strip()
    if forced:
        return forced
    cands = [""]
    sysp = urllib.request.getproxies()
    sp = sysp.get("https") or sysp.get("http")
    if sp:
        cands.append(sp if "://" in sp else "http://" + sp)
    # Hiddify 12334, v2rayN 10809, Clash 7890/7897, sing-box 2080, прочие
    cands += [f"http://127.0.0.1:{port}" for port in (12334, 10809, 7890, 7897, 2080, 20171, 8080)]
    for c in dict.fromkeys(cands):
        print(f"Проверяю доступ к Telegram: {c or 'напрямую'} …", flush=True)
        if _reachable(c):
            return c
    return None


# ---------------------------------------------------------------- настройки
S: dict = {
    "mega_url": "",
    "target_chat_id": None,
    "target_title": "",
    "report_chat_id": None,
    "crop_px": 70,
    "auto_minutes": 0,
    "admins": [],
}
if SETTINGS_FILE.exists():
    S.update(json.loads(SETTINGS_FILE.read_text("utf-8")))


def _apply_env_settings() -> None:
    """Переменные окружения задают значения по умолчанию; то, что поменяли в /menu, главнее."""
    if not S["mega_url"] and _env("MEGA_URL"):
        S["mega_url"] = _env("MEGA_URL")
    if S["target_chat_id"] is None and _env("TARGET_CHAT_ID"):
        S["target_chat_id"] = int(_env("TARGET_CHAT_ID"))
    if not S["auto_minutes"] and _env("AUTO_MINUTES"):
        S["auto_minutes"] = int(_env("AUTO_MINUTES"))
    if _env("CROP_PX") and not SETTINGS_FILE.exists():
        S["crop_px"] = int(_env("CROP_PX"))
    # ADMIN_IDS: id через запятую. Без них админом станет первый, кто напишет боту в личку.
    for x in _env("ADMIN_IDS").replace(";", ",").split(","):
        if x.strip().lstrip("-").isdigit() and int(x) not in S["admins"]:
            S["admins"].append(int(x))


_apply_env_settings()


def save_settings() -> None:
    SETTINGS_FILE.write_text(json.dumps(S, ensure_ascii=False, indent=1), "utf-8")


def crop_ratio() -> float:
    return S["crop_px"] / CROP_REF_HEIGHT


def load_state() -> set[str]:
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text("utf-8")))
    return set()


def save_state(sent: set[str]) -> None:
    STATE_FILE.write_text(json.dumps(sorted(sent), ensure_ascii=False, indent=1), "utf-8")


def file_key(path: Path) -> str:
    return f"{path.relative_to(DOWNLOAD_DIR).as_posix()}|{path.stat().st_size}"


# ---------------------------------------------------------------- MEGA
class MegaQuotaError(RuntimeError):
    """MEGA вернул 509: превышен лимит трафика для IP/аккаунта."""


def _is_temp(p: Path) -> bool:
    return "megatmp" in p.name.lower()  # недокачанные файлы megatools


def downloaded_bytes() -> int:
    total = 0
    for p in DOWNLOAD_DIR.rglob("*"):
        try:
            if p.is_file() and not _is_temp(p):
                total += p.stat().st_size
        except OSError:
            pass
    return total


def clean_temp() -> None:
    for p in DOWNLOAD_DIR.rglob("*"):
        if p.is_file() and _is_temp(p):
            p.unlink(missing_ok=True)


def make_placeholder(path: Path) -> None:
    """Освобождает место, но оставляет пустой файл с тем же именем:
    megatools видит его и второй раз эту картинку не качает."""
    try:
        open(path, "wb").close()
    except OSError as e:
        log.warning("Не удалось очистить %s: %s", path, e)


def download_mega_folder(url: str) -> bool:
    """True — вся папка пройдена; False — остановились из-за лимита диска (качать дальше после отправки)."""
    log.info("Скачиваю папку MEGA…")
    cmd = [*MEGADL]
    if NET_PROXY:
        cmd += ["--proxy", NET_PROXY]
    if MEGA_USER and MEGA_PASS:
        cmd += ["--username", MEGA_USER, "--password", MEGA_PASS]
    cmd += ["--no-progress", "--path", str(DOWNLOAD_DIR), url]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    over, stop = threading.Event(), threading.Event()

    def watch() -> None:
        while not stop.wait(WATCH_EVERY):
            if downloaded_bytes() >= DISK_BUDGET:
                over.set()
                proc.kill()
                return

    threading.Thread(target=watch, daemon=True).start()
    tail: list[str] = []
    errors: list[str] = []
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.strip()
            if not line:
                continue
            tail = (tail + [line])[-6:]
            if "ERROR" in line and len(errors) < 200:
                errors.append(line)
            if "509" in line or "over quota" in line.lower():
                proc.kill()  # megatools иначе ждёт 256+ секунд и пробует снова
                proc.wait()
                raise MegaQuotaError(
                    "MEGA: превышен лимит трафика (509 over quota). Лимит привязан к IP-адресу: "
                    "смени сервер или подожди несколько часов и нажми «Запустить». "
                    "Уже отправленное заново не качается.")
        proc.wait()
    finally:
        stop.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        clean_temp()
    if over.is_set():
        return False
    if proc.returncode != 0:
        # при повторном запуске megatools ругается на уже обработанные файлы — это не сбой
        real = [e for e in errors if "already exists" not in e.lower()]
        if real or not errors:
            raise RuntimeError("MEGA: " + (" | ".join((real or tail)[-3:]) or "ошибка скачивания"))
    return True


def name_key(path: Path) -> list:
    """Сортировка по названию, как в Проводнике: 2 раньше 10, регистр не важен.
    Сначала по папкам, внутри папки по имени файла."""
    rel = path.relative_to(DOWNLOAD_DIR)
    return [[(0, int(t), "") if t.isdecimal() else (1, 0, t)
             for t in re.split(r"(\d+)", part.casefold()) if t]
            for part in (*rel.parts[:-1], rel.stem, rel.suffix)]


def pending(sent: set[str]) -> list[Path]:
    """Скачанные и ещё не отправленные файлы (по названию).
    Всё лишнее (уже отправленное, рекламное, не фото/видео) тут же превращается в пустышку."""
    todo = []
    for p in DOWNLOAD_DIR.rglob("*"):
        if not p.is_file() or _is_temp(p) or p.stat().st_size == 0:
            continue
        if (p.suffix.lower() not in PHOTO_EXT | VIDEO_EXT
                or any(re.search(pat, p.name) for pat in SKIP_PATTERNS)
                or file_key(p) in sent):
            make_placeholder(p)
        else:
            todo.append(p)
    return sorted(todo, key=name_key)


# ---------------------------------------------------------------- обработка медиа
def crop_photo(src: Path, dst: Path) -> Path:
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        cut = round(h * crop_ratio())
        cropped = im.crop((0, 0, w, h - cut))
        if cropped.mode not in ("RGB", "L"):
            cropped = cropped.convert("RGB")
        cropped.save(dst, "JPEG", quality=95, subsampling=0)
    return dst


def probe_size(path: Path) -> tuple[int, int, float]:
    err = _run([FFMPEG, "-hide_banner", "-i", str(path)]).stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", err)
    if not m:
        raise RuntimeError("не удалось определить размер видео")
    return int(m[1]), int(m[2]), dur


def _ffmpeg(cmd: list[str]) -> None:
    res = _run(cmd)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg: {res.stderr.strip()[-400:]}")


def crop_video(src: Path, dst: Path) -> Path:
    # высота результата чётная (требование h264/yuv420p); поворот из метаданных ffmpeg применяет сам
    vf = f"crop=iw:trunc(round(ih*(1-{crop_ratio():.6f}))/2)*2:0:0"
    base = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vf", vf,
            "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p"]
    tail = ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]

    _ffmpeg(base + ["-crf", "20"] + tail)
    if dst.stat().st_size > TG_LIMIT_BYTES:
        # не влезает в 50 МБ — пережимаем под нужный битрейт
        _, _, dur = probe_size(dst)
        if dur <= 0:
            raise RuntimeError("видео больше 50 МБ, длительность неизвестна")
        vbr = int((TG_LIMIT_BYTES * 0.93 * 8 / dur) / 1000 - 128)  # кбит/с
        if vbr < 150:
            raise RuntimeError("видео слишком длинное, чтобы уместиться в 50 МБ")
        _ffmpeg(base + ["-b:v", f"{vbr}k", "-maxrate", f"{int(vbr * 1.4)}k",
                        "-bufsize", f"{vbr * 2}k"] + tail)
        if dst.stat().st_size > TG_LIMIT_BYTES:
            raise RuntimeError("не удалось ужать видео до 50 МБ")
    return dst


# ---------------------------------------------------------------- отправка
_history: dict[int, deque] = {}  # chat_id -> время недавно отправленных сообщений
_next_slot: dict[int, float] = {}


async def pause(seconds: float) -> bool:
    """Ждёт; кнопка «Стоп» прерывает ожидание. False — если нажали «Стоп»."""
    try:
        await asyncio.wait_for(cancel_event.wait(), max(seconds, 0))
        return False
    except asyncio.TimeoutError:
        return True


async def wait_for_slot(chat_id: int, count: int) -> bool:
    """Ждёт, пока в лимите чата освободится место под count сообщений."""
    if chat_id > 0:  # личный чат
        ok = await pause(_next_slot.get(chat_id, 0) - time.monotonic())
        _next_slot[chat_id] = time.monotonic() + count * PRIVATE_DELAY
        return ok
    hist = _history.setdefault(chat_id, deque())
    while True:
        now = time.monotonic()
        while hist and now - hist[0] >= 60:
            hist.popleft()
        if len(hist) + count <= GROUP_LIMIT:
            hist.extend([now] * count)
            return not cancel_event.is_set()
        if not await pause(hist[len(hist) + count - GROUP_LIMIT - 1] + 60.5 - now):
            return False


def retry_seconds(e: RetryAfter) -> float:
    r = e.retry_after
    return (r.total_seconds() if hasattr(r, "total_seconds") else r) + 1


@dataclass
class Item:
    src: Path
    out: Path
    kind: str  # "photo" | "video" | "document"
    extra: dict


def prepare(src: Path, tmp: Path, n: int) -> Item:
    """Обрезает файл и собирает всё нужное для отправки (работает в отдельном потоке)."""
    if src.suffix.lower() in PHOTO_EXT:
        out = crop_photo(src, tmp / f"{n}.jpg")
        with Image.open(out) as im:
            w, h = im.size
        if out.stat().st_size <= 10 * 1024 * 1024 and (w + h) <= 10000:
            return Item(src, out, "photo", {})
        return Item(src, out, "document", {"filename": src.stem + "_crop.jpg"})
    out = crop_video(src, tmp / f"{n}.mp4")
    w, h, dur = probe_size(out)
    return Item(src, out, "video", {"width": w, "height": h, "duration": int(dur),
                                    "supports_streaming": True})


async def send_batch(bot, chat_id: int, batch: list[Item]) -> bool:
    """Шлёт один файл или альбом. False — остановлено кнопкой."""
    while True:
        if not await wait_for_slot(chat_id, len(batch)):
            return False
        files = [open(it.out, "rb") for it in batch]  # заново при каждой попытке
        try:
            if len(batch) == 1:
                it = batch[0]
                method = {"photo": bot.send_photo, "video": bot.send_video,
                          "document": bot.send_document}[it.kind]
                await method(chat_id, files[0], read_timeout=300, **it.extra)
            else:
                media = [InputMediaPhoto(f) if it.kind == "photo" else InputMediaVideo(f, **it.extra)
                         for it, f in zip(batch, files)]
                await bot.send_media_group(chat_id, media, read_timeout=300)
            return True
        except RetryAfter as e:
            log.warning("Telegram просит подождать %s с", retry_seconds(e))
            if not await pause(retry_seconds(e)):
                return False
        finally:
            for f in files:
                f.close()


# ---------------------------------------------------------------- интерфейс
STOP_KB = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Остановить", callback_data="stop")]])


def mask_url(url: str) -> str:
    return url.split("#")[0] + "#…" if "#" in url else url


def menu_text() -> str:
    auto = f"каждые {S['auto_minutes']} мин" if S["auto_minutes"] else "выкл"
    target = S.get("target_title") or (
        str(S["target_chat_id"]) if S["target_chat_id"] else "не задан (туда, где нажмёшь «Запустить»)")
    state = "идёт отправка…" if sync_lock.locked() else "ждёт"
    return (
        "🤖 Кидальщик: MEGA → Telegram\n\n"
        f"🔗 Папка: {mask_url(S['mega_url']) if S['mega_url'] else 'не задана'}\n"
        f"📍 Куда слать: {target}\n"
        f"✂️ Обрезка: {S['crop_px']} px на каждые {CROP_REF_HEIGHT} px высоты\n"
        f"⏱ Автосинхронизация: {auto}\n"
        f"📦 Уже отправлено: {len(load_state())}\n"
        f"Статус: {state}"
    )


def menu_kb() -> InlineKeyboardMarkup:
    auto = f"{S['auto_minutes']} мин" if S["auto_minutes"] else "выкл"
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("▶️ Запустить", callback_data="run"), b("⏹ Стоп", callback_data="stop")],
        [b("🔗 Ссылка MEGA", callback_data="link"), b("📍 Слать в этот чат", callback_data="here")],
        [b(f"✂️ Обрезка: {S['crop_px']} px", callback_data="crop"), b(f"⏱ Авто: {auto}", callback_data="auto")],
        [b("🔄 Обновить", callback_data="refresh"), b("🧹 Сбросить историю", callback_data="reset")],
    ])


async def edit(msg, text: str, markup=None) -> None:
    try:
        await msg.edit_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit failed: %s", e)


def is_admin(user_id: int) -> bool:
    return user_id in S["admins"]


# ---------------------------------------------------------------- синхронизация
async def run_sync(app: Application, report_chat: int, quiet: bool = False) -> None:
    """Цикл: скачали порцию (до DISK_BUDGET) → обрезали → отправили → удалили → следующая порция."""
    bot = app.bot
    chat_id = S["target_chat_id"] or report_chat
    cancel_event.clear()
    msg = None
    sent = load_state()
    fatal = asyncio.Event()
    ok, errors, cycle = 0, [], 0
    last_status = 0.0

    async def say(text: str, markup=None):
        nonlocal msg
        if msg is None:
            msg = await bot.send_message(report_chat, text, reply_markup=markup)
        else:
            await edit(msg, text, markup)

    async def progress(force: bool = False):
        """Прогресс не чаще STATUS_EVERY: эти сообщения тоже расходуют лимит Telegram."""
        nonlocal last_status
        if not force and time.monotonic() - last_status < STATUS_EVERY:
            return
        last_status = time.monotonic()
        try:
            await say(f"📤 Отправлено: {ok} · ⚠️ ошибок: {len(errors)} · порция {cycle}", STOP_KB)
        except TelegramError as e:  # статус не важен — из-за него отправка не прерывается
            log.warning("Не удалось обновить статус: %s", e)

    def mark(items: list[Item]):
        nonlocal ok
        for it in items:
            sent.add(file_key(it.src))
            it.out.unlink(missing_ok=True)
        save_state(sent)  # сначала запоминаем, потом чистим: при сбое дубль не уйдёт
        for it in items:
            make_placeholder(it.src)
        ok += len(items)

    def fail(items: list[Item], e) -> None:
        for it in items:
            errors.append(f"{it.src.name}: {e}")
            it.out.unlink(missing_ok=True)
            make_placeholder(it.src)  # не качаем и не пробуем снова, чтобы не зациклиться

    async def flush(batch: list[Item]):
        if not batch or cancel_event.is_set():
            return
        try:
            if await send_batch(bot, chat_id, batch):
                mark(batch)
        except (Forbidden, BadRequest) as e:
            low = str(e).lower()
            if isinstance(e, Forbidden) or "chat not found" in low or "not enough rights" in low \
                    or "have no rights" in low or "chat_write_forbidden" in low:
                # чат удалён или у бота нет прав: файлы не трогаем, останавливаемся
                errors.append(f"Не могу писать в чат {chat_id}: {e}. Открой /menu в нужном чате "
                              "и нажми «📍 Слать в этот чат».")
                fatal.set()
                cancel_event.set()
                return
            if len(batch) > 1:  # альбом не принят из-за какого-то файла — шлём по одному
                log.warning("Альбом не принят (%s), отправляю по одному", e)
                for it in batch:
                    await flush([it])
            else:
                fail(batch, e)
        except Exception as e:  # noqa: BLE001
            log.exception("Ошибка отправки")
            fail(batch, e)
        await progress()

    async def send_round(todo: list[Path]) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kidalshchik_"))
        queue: asyncio.Queue = asyncio.Queue(maxsize=PREPARE_AHEAD)

        async def producer():
            for n, src in enumerate(todo):
                if cancel_event.is_set():
                    break
                try:
                    await queue.put(await asyncio.to_thread(prepare, src, tmp, n))
                except Exception as e:  # noqa: BLE001
                    log.exception("Ошибка обработки %s", src)
                    errors.append(f"{src.name}: {e}")
                    make_placeholder(src)
            await queue.put(None)

        task = asyncio.create_task(producer())
        try:
            batch: list[Item] = []
            size = 0
            while not cancel_event.is_set():
                item = await queue.get()
                if item is None:
                    break
                if item.kind == "document":  # документы нельзя смешивать с фото и видео
                    await flush(batch)
                    await flush([item])
                    batch, size = [], 0
                    continue
                n = item.out.stat().st_size
                if batch and size + n > TG_LIMIT_BYTES:  # весь альбом тоже должен влезть в 50 МБ
                    await flush(batch)
                    batch, size = [], 0
                batch.append(item)
                size += n
                if len(batch) == ALBUM_SIZE:
                    await flush(batch)
                    batch, size = [], 0
            await flush(batch)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            shutil.rmtree(tmp, ignore_errors=True)

    stalled = 0
    while not cancel_event.is_set():
        cycle += 1
        if msg is not None or not quiet:
            await say("⬇️ Скачиваю " + ("папку из MEGA…" if cycle == 1 else "следующую порцию…"), STOP_KB)
        finished = False
        try:
            finished = await asyncio.to_thread(download_mega_folder, S["mega_url"])
        except RuntimeError as e:
            if not pending(sent):
                if quiet and isinstance(e, MegaQuotaError):
                    log.warning("%s", e)
                    if not ok and not errors:
                        return
                errors.append(str(e))
                break
            await say(f"⚠️ {e}\nОтправляю то, что уже скачано.", STOP_KB)
            finished = True  # дальше качать не будем
        todo = pending(sent)
        if todo:
            stalled = 0
            await progress(force=True)
            await send_round(todo)
        elif not finished:
            stalled += 1
            if stalled >= 2:
                errors.append("не удаётся скачать ничего нового (проверь DISK_BUDGET_MB: "
                              "лимит может быть меньше одного файла)")
                break
        if finished:
            break

    if not ok and not errors and not cancel_event.is_set():
        if not quiet:
            await say("✅ Новых файлов нет.")
        return
    head = "⏹ Остановлено." if cancel_event.is_set() and not fatal.is_set() else (
        "❌ Не отправилось." if fatal.is_set() else "✅ Готово.")
    text = f"{head} Отправлено: {ok}."
    if errors:
        text += f"\n⚠️ Ошибок: {len(errors)}\n" + "\n".join(errors[:8])
    for _ in range(3):
        try:
            await say(text[:4000])
            break
        except RetryAfter as e:
            await asyncio.sleep(retry_seconds(e))


async def start_sync(app: Application, chat_id: int, quiet: bool = False) -> None:
    if not S["mega_url"]:
        await app.bot.send_message(chat_id, "Сначала задай ссылку: кнопка «🔗 Ссылка MEGA» в /menu.")
        return
    if sync_lock.locked():
        await app.bot.send_message(chat_id, "Синхронизация уже идёт.")
        return
    async with sync_lock:
        try:
            await run_sync(app, chat_id, quiet)
        except Exception as e:  # noqa: BLE001
            log.exception("sync failed")
            await app.bot.send_message(chat_id, f"❌ Ошибка: {e}")


async def auto_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    report = S["report_chat_id"] or S["target_chat_id"]
    if report:
        await start_sync(ctx.application, report, quiet=True)


def schedule_auto(app: Application) -> bool:
    jq = app.job_queue
    if jq is None:
        log.warning("Автосинхронизация недоступна (нет job-queue)")
        return False
    for job in jq.get_jobs_by_name("auto"):
        job.schedule_removal()
    if S["auto_minutes"]:
        jq.run_repeating(auto_job, interval=S["auto_minutes"] * 60, first=30, name="auto")
    return True


# ---------------------------------------------------------------- хендлеры
async def show_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user, chat = update.effective_user, update.effective_chat
    if not S["admins"] and chat.type == "private":
        S["admins"].append(user.id)  # первый, кто написал боту в личку, становится админом
        save_settings()
    if not is_admin(user.id):
        await update.message.reply_text("Нет доступа: бот настроен на другого администратора.")
        return
    if chat.type == "private":
        S["report_chat_id"] = chat.id
        save_settings()
    await update.message.reply_text(menu_text(), reply_markup=menu_kb())


async def cmd_chatid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"chat_id: {update.effective_chat.id}")


async def cmd_sync(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if ctx.args:
        S["mega_url"] = ctx.args[0]
        save_settings()
    await start_sync(ctx.application, update.effective_chat.id)


async def cmd_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not ctx.args:
        await update.message.reply_text("Использование: /link https://mega.nz/folder/…")
        return
    S["mega_url"] = ctx.args[0]
    save_settings()
    await update.message.reply_text("🔗 Ссылка сохранена.", reply_markup=menu_kb())


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True)
        return
    action, chat = q.data, q.message.chat

    if action == "run":
        await q.answer("Запускаю")
        await start_sync(ctx.application, chat.id)
        return
    if action == "stop":
        cancel_event.set()
        await q.answer("Остановлю после текущей отправки")
        return
    if action == "link":
        await q.answer()
        ctx.user_data["await"] = "link"
        await ctx.bot.send_message(chat.id, "Пришли ссылку на папку MEGA (ответом на это сообщение).",
                                   reply_markup=ForceReply(selective=True))
        return
    if action == "crop":
        await q.answer()
        ctx.user_data["await"] = "crop"
        await ctx.bot.send_message(
            chat.id, f"Сколько пикселей срезать на каждые {CROP_REF_HEIGHT} px высоты? "
                     "Пришли число (ответом), например 70.",
            reply_markup=ForceReply(selective=True))
        return
    if action == "here":
        S["target_chat_id"] = chat.id
        S["target_title"] = chat.title or "этот личный чат"
        save_settings()
        await q.answer("Теперь шлю сюда")
    elif action == "auto":
        i = AUTO_STEPS.index(S["auto_minutes"]) if S["auto_minutes"] in AUTO_STEPS else 0
        S["auto_minutes"] = AUTO_STEPS[(i + 1) % len(AUTO_STEPS)]
        if chat.type == "private":
            S["report_chat_id"] = chat.id
        save_settings()
        if schedule_auto(ctx.application):
            await q.answer("Ок")
        else:
            S["auto_minutes"] = 0
            save_settings()
            await q.answer("Автосинхронизация недоступна", show_alert=True)
    elif action == "reset":
        if sync_lock.locked():
            await q.answer("Дождись окончания отправки или нажми «Стоп»", show_alert=True)
            return
        STATE_FILE.unlink(missing_ok=True)
        shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)  # вместе с «пустышками» — тогда всё скачается заново
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        await q.answer("История очищена")
    else:
        await q.answer("Обновлено")

    await edit(q.message, menu_text(), menu_kb())


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    text = update.message.text or ""
    waiting = ctx.user_data.pop("await", None)
    m = re.search(r"https?://mega\.nz/\S+", text)

    if m:  # ссылку можно просто прислать сообщением
        S["mega_url"] = m.group(0)
        save_settings()
        await update.message.reply_text("🔗 Ссылка сохранена.", reply_markup=menu_kb())
    elif waiting == "crop":
        try:
            px = int(text.strip())
            if not 0 <= px < CROP_REF_HEIGHT:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Нужно целое число от 0 до 1279.")
            ctx.user_data["await"] = "crop"
            return
        S["crop_px"] = px
        save_settings()
        await update.message.reply_text(f"✂️ Теперь срезаю {px} px на каждые {CROP_REF_HEIGHT}.",
                                        reply_markup=menu_kb())
    elif waiting == "link":
        await update.message.reply_text("Это не похоже на ссылку mega.nz. Нажми «🔗 Ссылка MEGA» и попробуй ещё раз.")


async def post_init(app: Application) -> None:
    schedule_auto(app)
    await app.bot.set_my_commands([("menu", "Панель управления"), ("sync", "Запустить сейчас"),
                                   ("link", "Задать ссылку MEGA"), ("chatid", "ID этого чата")])


def main() -> None:
    global FFMPEG, MEGADL, NET_PROXY
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Укажи его в переменных окружения хостинга или в файле .env")
    FFMPEG = find_ffmpeg()
    MEGADL = find_megatools()
    log.info("ffmpeg: %s | megatools: %s", FFMPEG, " ".join(MEGADL))

    proxy = detect_proxy()
    if proxy is None:
        raise SystemExit("❌ api.telegram.org недоступен с этого сервера. "
                         "Если на хостинге Telegram заблокирован — задай переменную PROXY.")
    NET_PROXY = proxy
    log.info("Соединение с Telegram: %s", proxy or "напрямую")

    builder = (Application.builder().token(TOKEN).post_init(post_init)
               .connect_timeout(30).read_timeout(60).write_timeout(300).media_write_timeout(600).pool_timeout(30)
               .get_updates_connect_timeout(30).get_updates_read_timeout(60))
    if proxy:
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    app = builder.build()
    app.add_handler(CommandHandler(["start", "menu"], show_menu))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CommandHandler("link", cmd_link))
    app.add_handler(CommandHandler("sync", cmd_sync, block=False))
    app.add_handler(CallbackQueryHandler(on_button, block=False))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Кидальщик запущен. Напиши боту /start в Telegram.")
    app.run_polling()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
