"""
quest.py — GMS SYSTEM
Auto Quest: busca e completa quests Discord automaticamente via API de usuário.

Importado por bot.py:
    from quest import Quest, fetch_quests
"""

import asyncio
import time
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v9"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Intervalo entre tentativas de completar quests (segundos)
POLL_INTERVAL = 60


async def fetch_quests(token: str) -> list[dict]:
    """
    Retorna lista de quests ativas da conta.
    Cada item tem: id, label, config, user_status (progress, completed_at, etc.)
    """
    headers = {
        "Authorization": token,
        "User-Agent": UA,
        "X-Discord-Locale": "pt-BR",
    }
    async with aiohttp.ClientSession(headers=headers) as s:
        async with s.get(f"{API_BASE}/users/@me/quests") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            data = await r.json(content_type=None)
            return data if isinstance(data, list) else []


class Quest:
    """
    Monitora e completa quests do usuário continuamente.

    Estado público lido por bot.py:
        status       : str   — "parado" | "rodando" | "erro: ..." | "concluído ✅"
        total        : int   — total de quests encontradas
        completed    : int   — quantas foram completadas nesta sessão
        active_quests: list  — lista de quests atuais (nome + status)
        error        : str?  — última mensagem de erro
        active       : bool
    """

    def __init__(self, token: str):
        self.token = token

        self.status        = "parado"
        self.total         = 0
        self.completed     = 0
        self.active_quests: list[dict] = []
        self.error: Optional[str] = None
        self.active        = False

        self._task: Optional[asyncio.Task] = None
        self._stop_event   = asyncio.Event()

    # ── API pública ───────────────────────────────────────────────────────────

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self.active = True
        self._task  = asyncio.create_task(self._run(), name=f"quest-{id(self)}")

    def stop(self):
        self._stop_event.set()
        self.active  = False
        self.status  = "parado"

    # ── Loop ──────────────────────────────────────────────────────────────────

    async def _run(self):
        try:
            await self._loop()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active = False

    async def _loop(self):
        headers = {
            "Authorization":    self.token,
            "User-Agent":       UA,
            "Content-Type":     "application/json",
            "X-Discord-Locale": "pt-BR",
        }
        async with aiohttp.ClientSession(headers=headers) as http:
            while not self._stop_event.is_set():
                self.status = "rodando"
                try:
                    quests = await self._get_quests(http)
                    self.total         = len(quests)
                    self.active_quests = self._summarize(quests)

                    for q in quests:
                        if self._stop_event.is_set():
                            return
                        await self._process(http, q)

                except Exception as e:
                    self.error  = str(e)
                    self.status = f"erro: {e}"

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=POLL_INTERVAL)
                except asyncio.TimeoutError:
                    pass

    async def _get_quests(self, http) -> list[dict]:
        async with http.get(f"{API_BASE}/users/@me/quests") as r:
            if r.status == 401:
                raise RuntimeError("Token inválido ou expirado")
            if r.status == 429:
                data = await r.json(content_type=None)
                await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                return await self._get_quests(http)
            if r.status != 200:
                raise RuntimeError(f"Quests HTTP {r.status}")
            data = await r.json(content_type=None)
            return data if isinstance(data, list) else []

    async def _process(self, http, quest: dict):
        qid    = quest.get("id") or quest.get("quest_id")
        status = quest.get("user_status") or {}
        config = quest.get("config") or {}

        # label amigável
        label  = (
            config.get("messages", {}).get("task_incomplete")
            or config.get("config_version")
            or qid
            or "quest"
        )

        # já completa?
        if status.get("completed_at"):
            return

        # aceitar quest se ainda não aceita
        if not status.get("enrolled_at"):
            await self._enroll(http, qid)
            await asyncio.sleep(1)

        # enviar action de progresso / completar
        await self._complete(http, qid, label)

    async def _enroll(self, http, quest_id):
        """Aceita (enrola) a quest."""
        async with http.put(f"{API_BASE}/quests/{quest_id}/enroll") as r:
            if r.status == 429:
                data = await r.json(content_type=None)
                await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                return await self._enroll(http, quest_id)
            # 200/204 = ok, outros ignoramos silenciosamente

    async def _complete(self, http, quest_id, label: str):
        """
        Tenta marcar a quest como completa via POST /users/@me/quests/{id}/actions
        com o payload padrão do cliente Discord.
        """
        payload = {
            "action": "PROGRESS",
            "metadata": {},
        }
        async with http.post(
            f"{API_BASE}/users/@me/quests/{quest_id}/actions",
            json=payload,
        ) as r:
            if r.status == 429:
                data = await r.json(content_type=None)
                await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                return await self._complete(http, quest_id, label)
            if r.status in (200, 204):
                self.completed += 1
                self.status     = f"completou: {label}"
                return
            # fallback: tenta CLAIM
            await self._claim(http, quest_id)

    async def _claim(self, http, quest_id):
        """Tenta endpoint de claim direto."""
        async with http.post(
            f"{API_BASE}/users/@me/quests/{quest_id}/claim",
            json={},
        ) as r:
            if r.status == 429:
                data = await r.json(content_type=None)
                await asyncio.sleep(float(data.get("retry_after", 2)) + 0.5)
                return await self._claim(http, quest_id)
            if r.status in (200, 204):
                self.completed += 1

    # ── Helper ────────────────────────────────────────────────────────────────

    @staticmethod
    def _summarize(quests: list[dict]) -> list[dict]:
        out = []
        for q in quests:
            config = q.get("config") or {}
            status = q.get("user_status") or {}
            label  = (
                config.get("messages", {}).get("task_incomplete")
                or config.get("config_version")
                or q.get("id")
                or "quest"
            )
            out.append({
                "label":    str(label),
                "done":     bool(status.get("completed_at")),
                "enrolled": bool(status.get("enrolled_at")),
            })
        return out
