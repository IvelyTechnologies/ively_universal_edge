"""Backend-only Dahua archive access."""

import asyncio
import hmac
import os
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent.unified.archive import ArchiveSearchError
from agent.unified.config import SourceConfigError, load_config
from agent.unified.credentials import CredentialError, load_credential
from agent.unified.dahua_archive import search_dahua_recordings

router = APIRouter(prefix="/archive/dahua")
_playback_lock = asyncio.Lock()


class ArchiveRange(BaseModel):
    path: str
    start_time: datetime
    end_time: datetime


def _check_token(authorization: str | None) -> None:
    token = os.environ.get("IVELY_ARCHIVE_TOKEN", "")
    if not token:
        raise HTTPException(503, "Recorder archive access is disabled")
    if not hmac.compare_digest(
        (authorization or "").encode(), f"Bearer {token}".encode()
    ):
        raise HTTPException(401, "Invalid recorder archive credentials")


def _source_and_duration(payload: ArchiveRange, limit: int) -> tuple[dict, float]:
    start, end = payload.start_time, payload.end_time
    if start.utcoffset() is None or end.utcoffset() is None:
        raise HTTPException(422, "Archive times must include a UTC offset")
    duration = end.timestamp() - start.timestamp()
    if not 1 <= duration <= limit:
        raise HTTPException(422, f"Archive range must be between 1 and {limit} seconds")
    try:
        config = load_config() or {}
    except (OSError, SourceConfigError) as exc:
        raise HTTPException(503, "Recorder configuration unavailable") from exc
    for source in config.get("sources", []):
        if (
            source["path"] == payload.path
            and source["type"] == "dvr"
            and source["dvr"].get("archive_timezone")
        ):
            return source, duration
    raise HTTPException(404, "Dahua archive is unavailable for this camera")


@router.post("/search")
def search(payload: ArchiveRange, authorization: str | None = Header(default=None)):
    _check_token(authorization)
    source, _ = _source_and_duration(payload, 86400)
    try:
        return {"clips": search_dahua_recordings(
            source, payload.start_time.isoformat(), payload.end_time.isoformat()
        )}
    except (ArchiveSearchError, CredentialError) as exc:
        raise HTTPException(502, "Recorder could not complete the archive search") from exc


def _playback_url(source: dict, payload: ArchiveRange) -> str:
    dvr = source["dvr"]
    username, password = load_credential(dvr["credential_id"])
    zone = ZoneInfo(dvr["archive_timezone"])
    query = urlencode({
        "channel": dvr["channel"],
        "starttime": payload.start_time.astimezone(zone).strftime("%Y_%m_%d_%H_%M_%S"),
        "endtime": payload.end_time.astimezone(zone).strftime("%Y_%m_%d_%H_%M_%S"),
    })
    return (
        f"rtsp://{quote(username, safe='')}:{quote(password, safe='')}"
        f"@{dvr['host']}:{dvr['port']}/cam/playback?{query}"
    )


async def _release(process) -> None:
    try:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            # Drain the pipe after killing so a paused reader cannot block reaping.
            await process.communicate()
    finally:
        _playback_lock.release()


@router.post("/play")
async def play(payload: ArchiveRange, authorization: str | None = Header(default=None)):
    _check_token(authorization)
    source, duration = _source_and_duration(payload, 300)
    if _playback_lock.locked():
        raise HTTPException(429, "Another recorder playback is in progress")
    await _playback_lock.acquire()
    process = None
    try:
        url = _playback_url(source, payload)
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
            "-timeout", "10000000", "-i", url, "-t", str(duration),
            "-map", "0:v:0", "-an", "-vf", "scale=640:-2,fps=15",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-threads", "2", "-g", "30",
            "-movflags", "+empty_moov+frag_keyframe+default_base_moof",
            "-f", "mp4", "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        first = await asyncio.wait_for(process.stdout.read(65536), timeout=20)
        if not first:
            raise HTTPException(502, "Recorder returned no playable video")
    except BaseException as exc:
        await asyncio.shield(_release(process))
        if isinstance(exc, (OSError, TimeoutError, CredentialError)):
            raise HTTPException(502, "Recorder playback could not start") from exc
        raise

    async def video():
        try:
            yield first
            while chunk := await asyncio.wait_for(process.stdout.read(65536), timeout=20):
                yield chunk
        finally:
            await asyncio.shield(_release(process))

    return StreamingResponse(video(), media_type="video/mp4", headers={"Cache-Control": "no-store"})
