"""
quest.py — GMS SYSTEM
Auto Quest: lista e completa quests Discord via API de usuário.

Endpoints:
  GET  /quests/@me                 — lista quests
  POST /quests/{id}/enroll         — aceita a quest
  POST /quests/{id}/heartbeat      — progresso (PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM_ON_DESKTOP)
  POST /quests/{id}/video-progress — progresso (WATCH_VIDEO / WATCH_VIDEO_ON_MOBILE)
  POST /quests/{id}/claim-reward   — reivindica recompensa

NOTA: User-Agent DEVE incluir Electron para heartbeats funcionarem.
      Sem Electron no UA → 401 Unauthorized nos heartbeats.

Importado por bot.py:
    from quest import QuestSession, list_quests, _quest_label, _quest_type
"""

import asyncio
import base64
import hashlib
import random
import struct
import uuid
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v10"

# CRÍTICO: User-Agent deve incluir Electron para heartbeats de quest.
# Sem Electron no UA → 401 Unauthorized nos heartbeats.
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "discord/1.0.9150 Chrome/120.0.6099.291 "
    "Electron/28.2.10 Safari/537.36"
)

# Tasks que o bot consegue completar via API REST
SUPPORTED_TASKS = [
    "WATCH_VIDEO",
    "WATCH_VIDEO_ON_MOBILE",
    "PLAY_ACTIVITY",          # mini games Discord (Bobble League, etc.)
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
]

# Tasks que existem no Discord mas NÃO são suportadas via REST
# (apenas para diagnóstico)
UNSUPPORTED_TASKS = [
    "PLAY_ON_XBOX",
    "PLAY_ON_PLAYSTATION",
    "PLAY_ON_MOBILE",
]

HEARTBEAT_INTERVAL = 20   # segundos entre heartbeats
VIDEO_SPEED        = 10   # segundos de vídeo por tick


def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
        "X-Super-Properties": _super_properties(),
    }


def _super_properties() -> str:
    """X-Super-Properties base64 — identifica cliente como Discord desktop."""
    import json
    props = {
        "os": "Windows",
        "browser": "Discord Client",
        "device": "",
        "system_locale": "pt-BR",
        "browser_user_agent": UA,
        "browser_version": "28.2.10",
        "os_version": "10.0.19045",
        "referrer": "",
        "referring_domain": "",
        "referrer_current": "",
        "referring_domain_current": "",
        "release_channel": "stable",
        "client_build_number": 384820,
        "client_event_source": None,
    }
    return base64.b64encode(json.dumps(props).encode()).decode()


def _generate_fingerprint(user_id: str) -> str:
    """Fingerprint do executável — identifica o processo do jogo."""
    guid         = str(uuid.uuid4())
    machine_hash = hashlib.sha256((guid + user_id).encode()).digest()
    header_hash  = hashlib.sha256(("pe_header_"  + user_id).encode()).digest()
    section_hash = hashlib.sha256(("pe_section_" + user_id).encode()).digest()
    cert_hash    = hashlib.sha256(("pe_cert_"    + user_id).encode()).digest()

    buf = bytearray(146)
    buf[0] = 1
    buf[1] = 1
    struct.pack_into("<Q", buf,  2, 65432100)
    struct.pack_into("<I", buf, 10, 1690000000)
    struct.pack_into("<I", buf, 14, 0x02500000)
    buf[18:50]   = header_hash
    buf[50:82]   = machine_hash
    buf[82:114]  = section_hash
    buf[114:146] = cert_hash

    key = hashlib.sha256((user_id + "https://discord.com/careers").encode()).digest()
    for i in range(1, len(buf)):
        buf[i] ^= key[(i - 1) & 31]

    return base64.b64encode(bytes(buf)).decode()


# ── filtro de quests ──────────────────────────────────────────────────────────

def _task_config(q: dict) -> dict:
    """
    Retorna o bloco de task config — tenta todas as variações de chave
    que a API do Discord usa (snake_case e camelCase ambos ocorrem).
    """
    cfg = q.get("config") or {}
    return (
        cfg.get("task_config_v2")   # snake_case visto no debug real
        or cfg.get("taskConfigV2")  # camelCase (clientes antigos)
        or cfg.get("task_config")   # snake_case v1
        or cfg.get("taskConfig")    # camelCase v1
        or {}
    )


def _is_available(q: dict) -> bool:
    """
    Mostra a quest se nao completada, nao expirada, tem task suportada.
    enrolledAt NAO exigido — via REST as quests chegam sem ele ainda.
    """
    import time
    # API pode retornar userStatus ou user_status
    us  = q.get("userStatus") or q.get("user_status") or {}
    cfg = q.get("config") or {}

    # API retorna snake_case; aceita ambos por segurança
    if us.get("completed_at") or us.get("completedAt"):
        return False

    expires = cfg.get("expires_at") or cfg.get("expiresAt")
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


def _get_task_info(q: dict) -> tuple[str, dict, Optional[str], Optional[str]]:
    """
    Retorna (taskName, taskData, applicationId, exePath).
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
        return "PLAY_ON_DESKTOP", {}, None, None

    task_data = tasks[task_name] or {}
    apps      = task_data.get("applications") or []
    app_id    = (
        (cfg.get("application") or {}).get("id")
        or (apps[0].get("id") if apps else None)
    )

    # executable path do primeiro app disponível
    exe_path = None
    if apps:
        exes = apps[0].get("executables") or []
        for exe in exes:
            if exe.get("os") == "win32":
                exe_path = exe.get("name", "").strip()
                if exe_path:
                    break

    return task_name, task_data, str(app_id) if app_id else None, exe_path


def _quest_label(q: dict) -> str:
    cfg  = q.get("config") or {}
    msgs = cfg.get("messages") or {}
    return (
        msgs.get("quest_name")        # snake_case — visto no debug real
        or msgs.get("questName")      # camelCase legado
        or msgs.get("game_title")     # fallback
        or msgs.get("task_incomplete")
        or cfg.get("task_name")
        or (cfg.get("application") or {}).get("name")
        or str(q.get("id", "quest"))
    )


def _quest_type(q: dict) -> str:
    task_name, _, _, _ = _get_task_info(q)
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
    Tenta /quests/@me; se vier vazio tenta endpoint alternativo.
    """
    async with aiohttp.ClientSession(headers=_headers(token)) as s:
        # endpoint principal
        async with s.get(f"{API_BASE}/quests/@me") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido")
            if r.status == 200:
                data = await r.json(content_type=None)
                # API retorna {"quests": [...], "excluded_quests": [...]}
                if isinstance(data, dict):
                    quests = data.get("quests") or []
                    excluded = data.get("excluded_quests") or []
                    all_quests = quests + excluded
                elif isinstance(data, list):
                    all_quests = data
                else:
                    all_quests = []

                available = [q for q in all_quests if _is_available(q)]
                if available:
                    return available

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

        task_name, task_data, app_id, exe_path = _get_task_info(quest)
        self.task_name = task_name
        self.app_id    = app_id
        self.exe_path  = exe_path or f"game_{app_id or 'unknown'}.exe"

        # target em segundos
        target = task_data.get("target")
        self.duration = int(target) if target else 30

        # progresso já feito (API retorna user_status ou userStatus)
        us   = quest.get("userStatus") or quest.get("user_status") or {}
        prog = (us.get("progress") or {}).get(task_name) or {}
        self.done_s = int(prog.get("value") or 0)

        # fingerprint para heartbeats (gerado após termos o user_id)
        self._fingerprint: Optional[str] = None
        self._user_id: Optional[str] = None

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
                # busca user_id para fingerprint
                self.status = "buscando usuário..."
                await self._fetch_user_id(http)
                self.status = "fazendo enroll..."
                await self._enroll(http)
                self.status = "iniciando progresso..."
                if self.qtype == "WATCH_VIDEO":
                    await self._do_video(http)
                else:
                    await self._do_heartbeat(http)
                # tenta claim-reward após completar
                self.status = "reivindicando recompensa..."
                await self._claim(http)
                self.status   = "concluído ✅"
                self.progress = 1.0
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active = False

    # ── user_id + fingerprint ─────────────────────────────────────────────────

    async def _fetch_user_id(self, http):
        async with http.get(f"{API_BASE}/users/@me") as r:
            if r.status == 200:
                me = await r.json(content_type=None)
                self._user_id    = str(me.get("id", ""))
                self._fingerprint = _generate_fingerprint(self._user_id)

    # ── enroll ────────────────────────────────────────────────────────────────

    async def _enroll(self, http):
        self.status = "aceitando quest..."
        while True:
            async with http.post(
                f"{API_BASE}/quests/{self.qid}/enroll",
                json={"location": 11},
            ) as r:
                if r.status == 429:
                    d = await r.json(content_type=None)
                    await asyncio.sleep(float(d.get("retry_after", 2)) + 0.5)
                    continue
                break  # 200/204/400 (já enrolled) — ok

    # ── claim-reward ──────────────────────────────────────────────────────────

    async def _claim(self, http):
        try:
            async with http.post(
                f"{API_BASE}/quests/{self.qid}/claim-reward",
                json={"location": 4, "platform": "desktop"},
            ) as r:
                pass  # ignora resultado
        except Exception:
            pass

    # ── PLAY_ON_DESKTOP / PLAY_ACTIVITY / STREAM ──────────────────────────────

    async def _do_heartbeat(self, http):
        elapsed = self.done_s
        total   = self.duration

        # stream_key: APENAS PLAY_ACTIVITY usa "call:{app_id}:1"
        # PLAY_ON_DESKTOP e STREAM_ON_DESKTOP NÃO usam stream_key no heartbeat
        if self.qtype == "PLAY_ACTIVITY":
            stream_key = f"call:{self.app_id or '0'}:1"
        else:
            stream_key = None  # PLAY_ON_DESKTOP/STREAM: sem stream_key

        while elapsed < total and not self._stop.is_set():
            terminal = (elapsed + HEARTBEAT_INTERVAL) >= total

            # payload completo conforme docs
            payload: dict = {"terminal": terminal}
            if stream_key:
                payload["stream_key"] = stream_key
            if self.app_id:
                payload["application_id"] = self.app_id
            if self.exe_path:
                payload["executable_path"] = self.exe_path
            if self._fingerprint:
                payload["executable_fingerprint"] = self._fingerprint

            while True:
                async with http.post(
                    f"{API_BASE}/quests/{self.qid}/heartbeat",
                    json=payload,
                ) as r:
                    if r.status == 429:
                        d = await r.json(content_type=None)
                        await asyncio.sleep(float(d.get("retry_after", 2)) + 0.5)
                        continue
                    if r.status in (401, 403):
                        body = await r.text()
                        raise RuntimeError(f"Heartbeat recusado (HTTP {r.status}): {body[:200]}")
                    if r.status not in (200, 204):
                        body = await r.text()
                        raise RuntimeError(f"Heartbeat erro HTTP {r.status}: {body[:200]}")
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
        Lógica igual ao game.txt:
          speed=10, POST /video-progress com timestamp crescente
        """
        elapsed = float(self.done_s)
        total   = float(self.duration)

        while elapsed < total and not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=VIDEO_SPEED)
                break
            except asyncio.TimeoutError:
                pass

            elapsed = min(total, elapsed + VIDEO_SPEED + random.uniform(-1, 1))

            while True:
                async with http.post(
                    f"{API_BASE}/quests/{self.qid}/video-progress",
                    json={"timestamp": int(elapsed)},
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
                    json={"timestamp": int(total)},
                ) as r:
                    pass
            except Exception:
                pass
