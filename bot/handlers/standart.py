import asyncio
import html
import os
import random
import re
import uuid

import shutil
import subprocess
import tempfile
from aiogram import F, Router, types
from aiogram.filters import Command
from dotenv import load_dotenv

from enums import Links
from handlers.downloader import Downloader

router = Router()

load_dotenv()
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))

# Limit concurrent downloads: bursts of parallel requests make Instagram/YouTube
# tarpit this IP (30s read timeouts) and pile up transcodes on a weak CPU.
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(2)

SUPPORTED_PREFIXES = tuple(Links.STANDART.value)
URL_RE = re.compile(r"https?://[^\s<>\"']+")


def find_supported_url(message: types.Message):
    """Filter: the first supported link anywhere in the text -> {"url": ...}."""
    for match in URL_RE.finditer(message.text or ""):
        url = match.group(0).rstrip(").,!?;:»")
        if url.startswith(SUPPORTED_PREFIXES):
            return {"url": url}
    return False


async def notify_admin(bot, text: str) -> None:
    if not ADMIN_CHAT_ID:
        return
    try:
        await bot.send_message(chat_id=ADMIN_CHAT_ID, text=text)
    except Exception:
        pass


async def safe_delete(msg) -> None:
    try:
        await msg.delete()
    except Exception:
        pass  # e.g. no delete rights in a group


def publish(user_id: int, filename: str) -> str:
    """Upload a too-large video to the dl host via scp and return its public URL.
    The file self-deletes on the host after the first full download."""
    base_url = os.getenv("DL_BASE_URL", "").rstrip("/")
    host = os.getenv("DL_SSH_HOST", "")
    user = os.getenv("DL_SSH_USER", "")
    remote_dir = os.getenv("DL_REMOTE_DIR", "")
    key = os.getenv("DL_SSH_KEY", "")

    ext = os.path.splitext(filename)[1] or ".mp4"
    remote_name = f"{uuid.uuid4().hex}{ext}"
    remote_path = f"{remote_dir}/{remote_name}"

    if host in ("", "localhost", "127.0.0.1"):
        # bot runs on the dl host itself — copy locally instead of scp
        shutil.copy(filename, remote_path)
        os.chmod(remote_path, 0o644)
    else:
        ssh_opts = ["-i", key, "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20"]
        subprocess.run(["scp", "-q", *ssh_opts, filename, f"{user}@{host}:{remote_path}"], check=True, timeout=1800)
        subprocess.run(["ssh", *ssh_opts, f"{user}@{host}", f"chmod 644 {remote_path}"], check=True, timeout=60)
    return f"{base_url}/{remote_name}"


def extract_audio(video_path: str) -> str:
    """Extract the audio track from a video as an mp3 for a separate audio message."""
    audio_path = os.path.splitext(video_path)[0] + ".mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-c:a", "libmp3lame", "-q:a", "2", audio_path],
        capture_output=True, timeout=600, check=True,
    )
    return audio_path


@router.message(F.text, find_supported_url)
async def handle_download(message: types.Message, url: str):
    # prepare
    await message.react([types.ReactionTypeEmoji(emoji="👀")])
    caption = f"<b><i><a href='https://t.me/NurVPN'>Nur VPN</a></i></b>"
    u = html.escape(url)
    msg = await message.answer(f"<code>{u}</code>\n\n⏳ Скоро начну загрузку…")

    tmpdir = tempfile.mkdtemp(prefix="ytdl_")
    downloader = Downloader(url, msg, tmpdir)
    success = False
    keep_status_message = False
    try:
        # download (throttled: at most 2 at once, so we don't burst the source)
        try:
            async with DOWNLOAD_SEMAPHORE:
                # Retry: Instagram/CDN intermittently returns empty/timeout on a
                # single request; a quick retry usually lands on a working moment.
                for _attempt in range(3):
                    try:
                        video_path, (width, height) = await downloader.run()
                        break
                    except Exception:
                        if _attempt == 2:
                            raise
                        await asyncio.sleep(2 * (_attempt + 1))
        except Exception as e:
            err = str(e)
            await notify_admin(message.bot, f"❗ <code>{u}</code>\n\n{html.escape(err)}")
            if "429" in err or "Too Many Requests" in err:
                await msg.edit_text(f"<code>{u}</code>\n\n⏳ Платформа временно ограничивает запросы. Попробуй через пару минут.")
            else:
                await msg.edit_text(f"<code>{u}</code>\n\n⚠️ Не получилось скачать. Частые причины: видео приватное или удалено, стоит ограничение 18+ или платформа временно его не отдаёт. Попробуй позже или пришли другую ссылку.")
            return

        # send
        try:
            await message.answer_video(types.FSInputFile(video_path), caption=caption, width=width, height=height)
        except Exception as e:
            # This message becomes the final download link (or upload error),
            # so cleanup must not delete it together with transient progress.
            keep_status_message = True
            await msg.edit_text(f"<code>{u}</code>\n\n📦 Видео больше 50 МБ — загружаю на файлообменник…")
            try:
                filebin_url = await asyncio.to_thread(publish, message.from_user.id, video_path)
                await msg.edit_text(f"{filebin_url}\n\n⚠️ Ссылка одноразовая и действует около 3 часов.\n\n{caption}")
                await notify_admin(message.bot, f"<code>{filebin_url}</code>")
            except Exception as e:
                await msg.edit_text("😔 Не удалось загрузить файл. Попробуй чуть позже.")

        # also send the audio track as a separate file (bonus — never fail the request on it)
        try:
            audio_path = await asyncio.to_thread(extract_audio, video_path)
            title = re.sub(r"\s*\[[^\]]+\]$", "", os.path.splitext(os.path.basename(audio_path))[0])[:64]
            await message.answer_audio(types.FSInputFile(audio_path), title=title, caption=caption)
        except Exception:
            pass

        # log
        await notify_admin(message.bot, f"✅ <code>{u}</code>")
        if message.text.strip() == url:  # only a bare link; keep messages with the user's own text
            await safe_delete(message)
        if not keep_status_message:
            await safe_delete(msg)
        success = True
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Promote my telegram channel (only after a successful run)
    if success and random.randint(1, 5) == 1:
        promo_msg = await message.answer("Бот бесплатный 🙌 Если он пригодился — подпишись на наш канал <b><a href='https://t.me/NurVPN'>@NurVPN</a></b>, это лучшая поддержка.\n\n<i>Сообщение исчезнет через 15 секунд</i>")
        await asyncio.sleep(15)
        await safe_delete(promo_msg)
