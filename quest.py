"""
quest.py — GMS SYSTEM
Auto Quest: lista e completa quests Discord via API de usuário.

Endpoints:
  GET  /quests/@me                 — lista quests
  POST /quests/{id}/enroll         — aceita a quest
  POST /quests/{id}/heartbeat      — progresso (PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM_ON_DESKTOP)
  POST /quests/{id}/video-progress — progresso (WATCH_VIDEO / WATCH_VIDEO_ON_MOBILE)

Importado por bot.py:
    from quest import QuestSession, list_quests, _quest_label, _quest_type
"""

import asyncio
import random
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v10"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Exatamente como game.txt
SUPPORTED_TASKS = [
    "WATCH_VIDEO",
    "WATCH_VIDEO_ON_MOBILE",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
]

HEARTBEAT_INTERVAL = 20   # segundos entre heartbeats
VIDEO_SPEED        = 7    # segundos de vídeo por tick (como game.txt)


def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
    }


# ── filtro exato de game.txt ──────────────────────────────────────────────────

def _task_config(q: dict) -> dict:
    """taskConfig ?? taskConfigV2 — igual ao game.txt"""
    cfg = q.get("config") or {}
    return cfg.get("taskConfig") or cfg.get("taskConfigV2") or {}


def _is_available(q: dict) -> bool:
    """
    Mostra a quest se nao completada, nao expirada, tem task suportada.
    enrolledAt NAO exigido — via REST as quests chegam sem ele ainda.
    O bot aceita (/enroll) na hora de executar.
    """
    import time
    us  = q.get("userStatus") or {}
    cfg = q.get("config") or {}

    if us.get("completedAt"):
        return False

    expires = cfg.get("expiresAt")
    if expires:
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if dt.timestamp() <= time.time():
                return False
        except Exception:
            pass

    task_cfg = _task_config(q)
    tasks    = task_cfg.get("tasks") or {}
    return any(t in tasks for t in SUPPORTED_TASKS)


def _get_task_info(q: dict) -> tuple[str, dict, Optional[str]]:
    """
    Retorna (taskName, taskData, applicationId) — igual ao game.txt.
    taskName = supportedTasks.find(x => taskConfig.tasks[x] != null)
    applicationId = quest.config.application?.id ?? taskData.applications?.[0]?.id
    """
    cfg      = q.get("config") or {}
    task_cfg = _task_config(q)
    tasks    = task_cfg.get("tasks") or {}

    task_name = None
    for t in SUPPORTED_TASKS:
        if tasks.get(t) is not None:
            task_name = t
            break
    if not task_name:
        return "PLAY_ON_DESKTOP", {}, None

    task_data  = tasks[task_name] or {}
    apps       = task_data.get("applications") or []
    app_id     = (
        (cfg.get("application") or {}).get("id")
        or (apps[0].get("id") if apps else None)
    )
    return task_name, task_data, str(app_id) if app_id else None


def _quest_label(q: dict) -> str:
    cfg = q.get("config") or {}
    return (
        cfg.get("messages", {}).get("questName")
        or cfg.get("messages", {}).get("task_incomplete")
        or cfg.get("task_name")
        or str(q.get("id", "quest"))
    )


def _quest_type(q: dict) -> str:
    task_name, _, _ = _get_task_info(q)
    if "VIDEO" in task_name or "WATCH" in task_name:
        return "WATCH_VIDEO"
    if "STREAM" in task_name:
        return "STREAM"
    if "ACTIVITY" in task_name:
        return "PLAY_ACTIVITY"
    return "PLAY_ON_DESKTOP"


# ── API ───────────────────────────────────────────────────────────────────────

async def list_quests(token: str) -> list[dict]:
    """
    Retorna quests disponíveis para a conta.
    Tenta /quests/@me; se vier vazio tenta /users/@me/quests.
    Mostra todas não-completadas com task suportada.
    """
    async with aiohttp.ClientSession(headers=_headers(token)) as s:
        # endpoint principal
        async with s.get(f"{API_BASE}/quests/@me") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido")
            if r.status == 200:
                data = await r.json(content_type=None)
                # API pode retornar lista direta ou {"quests": [...]}
                if isinstance(data, dict):
                    data = data.get("quests") or []
                if isinstance(data, list) and data:
                    return [q for q in data if _is_available(q)]

        # fallback: endpoint alternativo
        async with s.get(f"{API_BASE}/users/@me/quests") as r2:
            if r2.status == 200:
                data2 = await r2.json(content_type=None)
                if isinstance(data2, dict):
                    data2 = data2.get("quests") or []
                if isinstance(data2, list):
                    return [q for q in data2 if _is_available(q)]

    return []


# ── QuestSession ──────────────────────────────────────────────────────────────

class QuestSession:
    """
    Executa UMA quest específica.

    Estado público:
        status   : str
        progress : float (0.0–1.0)
        active   : bool
        label    : str
    """

    def __init__(self, token: str, quest: dict):
        self.token = token
        self.quest = quest
        self.qid   = quest.get("id") or quest.get("quest_id")
        self.label = _quest_label(quest)
        self.qtype = _quest_type(quest)

        task_name, task_data, app_id = _get_task_info(quest)
        self.task_name = task_name
        self.app_id    = app_id

        # secondsNeeded = taskData.target  (como game.txt)
        target = task_data.get("target")
        self.duration = int(target) if target else 30

        # secondsDone = quest.userStatus?.progress?.[taskName]?.value ?? 0
        us   = quest.get("userStatus") or {}
        prog = (us.get("progress") or {}).get(task_name) or {}
        self.done_s = int(prog.get("value") or 0)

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
        if "concluído" not in self.status:
            self.status = "parado"

    async def _run(self):
        try:
            async with aiohttp.ClientSession(headers=_headers(self.token)) as http:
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

    # ── enroll ────────────────────────────────────────────────────────────────

    async def _enroll(self, http):
        self.status = "aceitando quest..."
        while True:
            async with http.post(f"{API_BASE}/quests/{self.qid}/enroll",
                                 json={"location": 11}) as r:
                if r.status == 429:
                    d = await r.json(content_type=None)
                    await asyncio.sleep(float(d.get("retry_after", 2)) + 0.5)
                    continue
                break  # 200/204/400 (já enrolled) — ok

    # ── PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM ──────────────────────────────

    async def _do_heartbeat(self, http):
        elapsed = self.done_s
        total   = self.duration

        # stream_key: PLAY_ACTIVITY usa "call:{app_id}:1" (como game.txt)
        if self.qtype == "PLAY_ACTIVITY":
            stream_key = f"call:{self.app_id or '0'}:1"
        elif self.app_id:
            stream_key = f"play:{self.app_id}:0"
        else:
            stream_key = None

        while elapsed < total and not self._stop.is_set():
            terminal = (elapsed + HEARTBEAT_INTERVAL) >= total
            payload: dict = {"terminal": terminal}
            if stream_key:
                payload["stream_key"] = stream_key

            while True:
                async with http.post(f"{API_BASE}/quests/{self.qid}/heartbeat",
                                     json=payload) as r:
                    if r.status == 429:
                        d = await r.json(content_type=None)
                        await asyncio.sleep(float(d.get("retry_after", 2)) + 0.5)
                        continue
                    try:
                        body = await r.json(content_type=None)
                        val  = (body.get("progress") or {}).get(self.task_name, {}).get("value")
                        if val is not None:
                            elapsed = int(val)
                        else:
                            elapsed += HEARTBEAT_INTERVAL
                    except Exception:
                        elapsed += HEARTBEAT_INTERVAL
                    break

            self.progress = min(1.0, elapsed / total)
            self.status   = f"rodando {int(self.progress*100)}% ({elapsed}s/{total}s)"

            if not terminal:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=HEARTBEAT_INTERVAL)
                except asyncio.TimeoutError:
                    pass

    # ── WATCH_VIDEO ───────────────────────────────────────────────────────────

    async def _do_video(self, http):
        """
        Lógica 100% igual ao game.txt:
          speed=7, POST /video-progress com
          timestamp = min(secondsNeeded, timestamp + random())
        """
        elapsed = float(self.done_s)
        total   = float(self.duration)

        while elapsed < total and not self._stop.is_set():
            # aguarda speed segundos reais
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=VIDEO_SPEED)
                break
            except asyncio.TimeoutError:
                pass

            # timestamp = min(secondsNeeded, timestamp + random())  — game.txt
            elapsed = min(total, elapsed + random.random() * VIDEO_SPEED + 1)

            while True:
                async with http.post(
                    f"{API_BASE}/quests/{self.qid}/video-progress",
                    json={"timestamp": elapsed},
                ) as r:
                    if r.status == 429:
                        d = await r.json(content_type=None)
                        await asyncio.sleep(float(d.get("retry_after", 2)) + 0.5)
                        continue
                    break

            self.progress = min(1.0, elapsed / total)
            self.status   = f"vídeo {int(self.progress*100)}% ({int(elapsed)}s/{int(total)}s)"

        # garante timestamp final
        if not self._stop.is_set():
            try:
                async with http.post(
                    f"{API_BASE}/quests/{self.qid}/video-progress",
                    json={"timestamp": total},
                ) as r:
                    pass
            except Exception:
                pass
