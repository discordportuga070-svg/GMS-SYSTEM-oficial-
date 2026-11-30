"""
quest.py — GMS SYSTEM
Auto Quest: lista, aceita e completa quests Discord via API de usuário.

Endpoints reais (API v10):
  GET  /quests/@me                        — lista quests disponíveis
  POST /quests/{id}/enroll                — aceita a quest
  POST /quests/{id}/heartbeat             — progresso (PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM_ON_DESKTOP)
  POST /quests/{id}/video-progress        — progresso (WATCH_VIDEO / WATCH_VIDEO_ON_MOBILE)

Importado por bot.py:
    from quest import QuestSession, list_quests
"""

import asyncio
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v10"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

HEARTBEAT_INTERVAL = 20   # segundos entre heartbeats de jogo
VIDEO_TICK_INTERVAL = 7   # segundos reais de espera por tick de vídeo
VIDEO_TICK_STEP     = 7   # segundos de vídeo simulados por tick (igual ao script original)

SUPPORTED_TASKS = [
    "WATCH_VIDEO",
    "WATCH_VIDEO_ON_MOBILE",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
]


async def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
    }


async def list_quests(token: str) -> list[dict]:
    """
    Retorna lista de quests ativas e não completadas.
    Filtra por task types suportados.
    """
    async with aiohttp.ClientSession(headers=await _headers(token)) as s:
        async with s.get(f"{API_BASE}/quests/@me") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            data = await r.json(content_type=None)
            if not isinstance(data, list):
                return []
            # filtra: enrolled + não completadas + task suportada
            out = []
            for q in data:
                us = q.get("userStatus") or {}
                cfg = q.get("config") or {}
                task_cfg = cfg.get("taskConfig") or cfg.get("taskConfigV2") or {}
                tasks = task_cfg.get("tasks") or {}
                has_supported = any(t in tasks for t in SUPPORTED_TASKS)
                if us.get("enrolledAt") and not us.get("completedAt") and has_supported:
                    out.append(q)
                elif not us.get("enrolledAt") and has_supported:
                    # ainda não aceita mas disponível
                    out.append(q)
            return out


def _get_task_info(q: dict) -> tuple[str, dict, Optional[str]]:
    """
    Retorna (task_name, task_data, application_id).
    task_name é um dos SUPPORTED_TASKS.
    """
    cfg = q.get("config") or {}
    task_cfg = cfg.get("taskConfig") or cfg.get("taskConfigV2") or {}
    tasks = task_cfg.get("tasks") or {}

    task_name = None
    for t in SUPPORTED_TASKS:
        if t in tasks:
            task_name = t
            break
    if not task_name:
        return "PLAY_ON_DESKTOP", {}, None

    task_data = tasks[task_name] or {}
    # application_id pode estar em vários lugares
    app_id = (
        cfg.get("application", {}).get("id")
        or task_data.get("applications", [{}])[0].get("id") if task_data.get("applications") else None
        or cfg.get("application_id")
        or task_data.get("application_id")
    )
    return task_name, task_data, str(app_id) if app_id else None


def _quest_label(q: dict) -> str:
    cfg = q.get("config") or {}
    name = (
        cfg.get("messages", {}).get("questName")
        or cfg.get("messages", {}).get("task_incomplete")
        or cfg.get("task_name")
        or q.get("id", "quest")
    )
    return str(name)


def _quest_type(q: dict) -> str:
    task_name, _, _ = _get_task_info(q)
    if "VIDEO" in task_name or "WATCH" in task_name:
        return "WATCH_VIDEO"
    if "STREAM" in task_name:
        return "STREAM"
    if "ACTIVITY" in task_name:
        return "PLAY_ACTIVITY"
    return "PLAY_ON_DESKTOP"


def _quest_duration(q: dict) -> int:
    """Duração necessária em segundos."""
    _, task_data, _ = _get_task_info(q)
    # campo target é o valor em segundos (como no script game.txt)
    target = task_data.get("target")
    if target:
        return int(target)
    # fallback: campos em ms
    ms = task_data.get("duration_ms") or task_data.get("video_duration_ms") or 0
    if ms:
        return max(1, int(ms) // 1000)
    return 30


def _quest_progress(q: dict) -> int:
    """Progresso já feito em segundos."""
    task_name, _, _ = _get_task_info(q)
    us = q.get("userStatus") or {}
    prog = us.get("progress") or {}
    return int((prog.get(task_name) or {}).get("value") or 0)


def _app_id(q: dict) -> Optional[str]:
    _, _, app_id = _get_task_info(q)
    return app_id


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
        self.done_s   = _quest_progress(quest)   # já completado
        self.app_id = _app_id(quest)

        self.status   = "aguardando"
        self.progress = min(1.0, self.done_s / max(1, self.duration))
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

    # ── PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM ──────────────────────────────

    async def _do_heartbeat(self, http):
        elapsed = self.done_s
        total   = self.duration
        self.status = f"rodando ({self.label})..."

        # stream_key: para PLAY_ACTIVITY usa "call:{channel}:1"
        # para PLAY_ON_DESKTOP usa "play:{app_id}:0"
        if self.qtype == "PLAY_ACTIVITY":
            stream_key = f"play:{self.app_id or '0'}:1"
        elif self.app_id:
            stream_key = f"play:{self.app_id}:0"
        else:
            stream_key = None

        while elapsed < total and not self._stop.is_set():
            terminal = (elapsed + HEARTBEAT_INTERVAL) >= total
            payload: dict = {"terminal": terminal}
            if stream_key:
                payload["stream_key"] = stream_key

            async with http.post(
                f"{API_BASE}/quests/{self.qid}/heartbeat",
                json=payload,
            ) as r:
                if r.status == 429:
                    data = await r.json(content_type=None)
                    await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                    continue
                # atualiza progresso pela resposta se possível
                try:
                    body = await r.json(content_type=None)
                    task_name, _, _ = _get_task_info(self.quest)
                    prog = (body.get("progress") or {}).get(task_name, {}).get("value")
                    if prog is not None:
                        elapsed = int(prog)
                except Exception:
                    elapsed += HEARTBEAT_INTERVAL

            self.progress = min(1.0, elapsed / total)
            pct           = int(self.progress * 100)
            self.status   = f"rodando {pct}% ({elapsed}s/{total}s)"

            if not terminal:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=HEARTBEAT_INTERVAL)
                except asyncio.TimeoutError:
                    pass

    # ── WATCH_VIDEO ───────────────────────────────────────────────────────────

    async def _do_video(self, http):
        elapsed   = self.done_s
        total     = self.duration
        completed = False
        self.status = f"assistindo vídeo ({self.label})..."

        while elapsed < total and not self._stop.is_set():
            remaining = min(VIDEO_TICK_STEP, total - elapsed)

            # espera o tempo real antes de reportar
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=remaining)
                break  # stop foi setado
            except asyncio.TimeoutError:
                pass

            elapsed = min(elapsed + VIDEO_TICK_STEP, total)

            async with http.post(
                f"{API_BASE}/quests/{self.qid}/video-progress",
                json={"timestamp": elapsed + 0.1},
            ) as r:
                if r.status == 429:
                    data = await r.json(content_type=None)
                    await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                    elapsed -= VIDEO_TICK_STEP
                    continue
                try:
                    body = await r.json(content_type=None)
                    if body.get("completed_at"):
                        completed = True
                except Exception:
                    pass

            self.progress = min(1.0, elapsed / total)
            pct           = int(self.progress * 100)
            self.status   = f"vídeo {pct}% ({elapsed}s/{total}s)"

        # garante o timestamp final
        if not completed and not self._stop.is_set():
            try:
                async with http.post(
                    f"{API_BASE}/quests/{self.qid}/video-progress",
                    json={"timestamp": total},
                ) as r:
                    pass
            except Exception:
                pass
