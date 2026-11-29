"""
quest.py — GMS SYSTEM
Auto Quest: lista, aceita e completa quests Discord via API de usuário.

Endpoints reais (API v10):
  GET  /quests/@me                        — lista quests disponíveis
  POST /quests/{id}/enroll                — aceita a quest
  POST /quests/{id}/heartbeat             — progresso (PLAY_ON_DESKTOP / mini-game)
  POST /quests/{id}/video-progress        — progresso (WATCH_VIDEO)

Importado por bot.py:
    from quest import QuestSession, list_quests
"""

import asyncio
import time
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v10"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Intervalo entre heartbeats de jogo (segundos)
HEARTBEAT_INTERVAL = 20
# Intervalo entre ticks de vídeo (segundos simulados por tick real)
VIDEO_TICK_INTERVAL = 2
VIDEO_TICK_STEP     = 5    # segundos de vídeo por tick


async def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
    }


async def list_quests(token: str) -> list[dict]:
    """
    Retorna lista de quests disponíveis (ativas + não completadas).
    Cada item tem: id, config (task_name, task_config), user_status.
    """
    async with aiohttp.ClientSession(headers=await _headers(token)) as s:
        async with s.get(f"{API_BASE}/quests/@me") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            data = await r.json(content_type=None)
            return data if isinstance(data, list) else []


def _quest_label(q: dict) -> str:
    cfg = q.get("config") or {}
    task = cfg.get("task_name", "")
    name = (
        cfg.get("messages", {}).get("task_incomplete")
        or cfg.get("config_version")
        or task
        or q.get("id", "quest")
    )
    return str(name)


def _quest_type(q: dict) -> str:
    """Detecta tipo: PLAY_ON_DESKTOP | WATCH_VIDEO | STREAM | desconhecido"""
    cfg = q.get("config") or {}
    task = cfg.get("task_name", "").upper()
    if "VIDEO" in task or "WATCH" in task:
        return "WATCH_VIDEO"
    if "STREAM" in task:
        return "STREAM"
    # padrão: heartbeat de jogo
    return "PLAY_ON_DESKTOP"


def _quest_duration(q: dict) -> int:
    """Duração necessária em segundos para completar a quest."""
    cfg = q.get("config") or {}
    task_cfg = cfg.get("task_config") or {}
    # campo comum: durations em ms
    ms = task_cfg.get("duration_ms") or task_cfg.get("video_duration_ms") or 0
    if ms:
        return max(1, int(ms) // 1000)
    # fallback: 30s suficiente para a maioria
    return 30


def _app_id(q: dict) -> Optional[str]:
    cfg = q.get("config") or {}
    aid = cfg.get("task_config", {}).get("application_id") or cfg.get("application_id")
    return str(aid) if aid else None


class QuestSession:
    """
    Executa UMA quest específica.

    Estado público lido por bot.py:
        status   : str   — "aguardando" | "rodando" | "concluído ✅" | "erro: ..."
        progress : float — 0.0 a 1.0
        active   : bool
    """

    def __init__(self, token: str, quest: dict):
        self.token  = token
        self.quest  = quest
        self.qid    = quest.get("id") or quest.get("quest_id")
        self.label  = _quest_label(quest)
        self.qtype  = _quest_type(quest)
        self.duration = _quest_duration(quest)
        self.app_id = _app_id(quest)

        self.status   = "aguardando"
        self.progress = 0.0
        self.active   = False
        self.error: Optional[str] = None

        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self.active = True
        self._task  = asyncio.create_task(self._run(), name=f"quest-{self.qid}")

    def stop(self):
        self._stop.set()
        self.active = False
        if self.status not in ("concluído ✅",):
            self.status = "parado"

    async def _run(self):
        try:
            async with aiohttp.ClientSession(headers=await _headers(self.token)) as http:
                await self._enroll(http)
                if self.qtype == "WATCH_VIDEO":
                    await self._do_video(http)
                else:
                    await self._do_heartbeat(http)
                self.status   = "concluído ✅"
                self.progress = 1.0
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active = False

    # ── Enroll ────────────────────────────────────────────────────────────────

    async def _enroll(self, http):
        self.status = "aceitando quest..."
        async with http.post(
            f"{API_BASE}/quests/{self.qid}/enroll",
            json={"location": 11},
        ) as r:
            if r.status == 429:
                data = await r.json(content_type=None)
                await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                return await self._enroll(http)
            # 200/204/400 (já enrolled) — ok, continua

    # ── PLAY_ON_DESKTOP / mini-game ───────────────────────────────────────────

    async def _do_heartbeat(self, http):
        elapsed = 0
        total   = self.duration
        self.status = f"rodando ({self.label})..."

        while elapsed < total and not self._stop.is_set():
            terminal = (elapsed + HEARTBEAT_INTERVAL) >= total
            payload: dict = {"terminal": terminal}
            if self.app_id:
                payload["stream_key"] = f"play:{self.app_id}:0"

            async with http.post(
                f"{API_BASE}/quests/{self.qid}/heartbeat",
                json=payload,
            ) as r:
                if r.status == 429:
                    data = await r.json(content_type=None)
                    await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                    continue

            elapsed          += HEARTBEAT_INTERVAL
            self.progress     = min(1.0, elapsed / total)
            pct               = int(self.progress * 100)
            self.status       = f"rodando {pct}% ({elapsed}s/{total}s)"

            if not terminal:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=HEARTBEAT_INTERVAL)
                except asyncio.TimeoutError:
                    pass

    # ── WATCH_VIDEO ───────────────────────────────────────────────────────────

    async def _do_video(self, http):
        elapsed = 0
        total   = self.duration
        self.status = f"assistindo vídeo ({self.label})..."

        while elapsed < total and not self._stop.is_set():
            elapsed = min(elapsed + VIDEO_TICK_STEP, total)

            async with http.post(
                f"{API_BASE}/quests/{self.qid}/video-progress",
                json={"timestamp": elapsed},
            ) as r:
                if r.status == 429:
                    data = await r.json(content_type=None)
                    await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                    elapsed -= VIDEO_TICK_STEP
                    continue

            self.progress  = min(1.0, elapsed / total)
            pct            = int(self.progress * 100)
            self.status    = f"vídeo {pct}% ({elapsed}s/{total}s)"

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=VIDEO_TICK_INTERVAL)
            except asyncio.TimeoutError:
                pass
        
