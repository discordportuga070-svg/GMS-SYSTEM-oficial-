"""
spoofer.py — GMS SYSTEM
Dois módulos de spoofing de atividade via API de usuário Discord.

1. PlaytimeSpoofer  — forja horas de jogo via endpoint /science (analytics)
2. ActivitySpoofer  — alterna o "jogando X" do perfil via FluxDispatcher HTTP equivalente
                      (usa PATCH /users/@me/settings + presença via gateway — mas como
                       selfbot sem gateway aqui, usamos o endpoint de presence update
                       disponível: POST /presences — ou o método mais confiável via
                       report de running game através do analytics heartbeat)

Importado por bot.py:
    from spoofer import PlaytimeSpoofer, ActivitySpoofer, load_game_catalog
"""

import asyncio
import base64
import hashlib
import os
import struct
import uuid
from typing import Optional

import aiohttp

API_BASE = "https://discord.com/api/v10"
CDN_GAMES = "https://cdn.discordapp.com/detectables/games.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _headers(token: str) -> dict:
    return {
        "Authorization": token,
        "User-Agent": UA,
        "Content-Type": "application/json",
        "X-Discord-Locale": "pt-BR",
    }


# ── Catalog ───────────────────────────────────────────────────────────────────

async def load_game_catalog(token: str) -> list[dict]:
    """
    Carrega catálogo de jogos detectáveis.
    Retorna lista de dicts com {id, name, exe}.
    """
    headers = _headers(token)
    async with aiohttp.ClientSession(headers=headers) as s:
        # tenta API primeiro
        try:
            async with s.get(f"{API_BASE}/applications/detectable") as r:
                if r.status == 200:
                    raw = await r.json(content_type=None)
                    return _parse_catalog(raw)
        except Exception:
            pass
        # fallback CDN público
        async with aiohttp.ClientSession() as s2:
            async with s2.get(CDN_GAMES) as r:
                raw = await r.json(content_type=None)
                return _parse_catalog(raw)


def _parse_catalog(raw: list) -> list[dict]:
    seen = set()
    out = []
    for item in raw:
        if not item or not item.get("id"):
            continue
        if item["id"] in seen:
            continue
        win_exe = None
        for exe in (item.get("executables") or []):
            if exe.get("os") == "win32":
                name = exe.get("name", "").replace(">", "").strip()
                if name:
                    win_exe = name
                    break
        if win_exe is None:
            # pula se tem executables mas nenhum win32
            if item.get("executables"):
                continue
            win_exe = item.get("name", "game").replace("/", "").replace("\\", "") + ".exe"
        seen.add(item["id"])
        out.append({"id": str(item["id"]), "name": item["name"], "exe": win_exe})
    return out


# ── Fingerprint (como no script original) ────────────────────────────────────

def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _generate_fingerprint(user_id: str) -> str:
    guid = str(uuid.uuid4())
    machine_hash = _sha256((guid + user_id).encode())
    header_hash  = _sha256(("pe_header_" + user_id).encode())
    section_hash = _sha256(("pe_section_" + user_id).encode())
    cert_hash    = _sha256(("pe_cert_" + user_id).encode())

    buf = bytearray(146)
    buf[0] = 1
    buf[1] = 1
    struct.pack_into("<Q", buf, 2, 65432100)
    struct.pack_into("<I", buf, 10, 1690000000)
    struct.pack_into("<I", buf, 14, 0x02500000)
    buf[18:50]   = header_hash
    buf[50:82]   = machine_hash
    buf[82:114]  = section_hash
    buf[114:146] = cert_hash

    key = _sha256((user_id + "https://discord.com/careers").encode())
    for i in range(1, len(buf)):
        buf[i] ^= key[(i - 1) & 31]

    return base64.b64encode(bytes(buf)).decode()


# ══════════════════════════════════════════════════════════════════════════════
# PlaytimeSpoofer — forja horas via /science
# ══════════════════════════════════════════════════════════════════════════════

class PlaytimeSpoofer:
    """
    Forja horas de jogo retroativamente via endpoint /science (analytics).

    Parâmetros:
        token        — token de usuário
        total_hours  — total de horas a forjar (distribuídas entre os jogos)
        titles       — quantos jogos usar do catálogo (máx)
        batch_size   — jogos por requisição
        delay_ms     — delay entre batches (ms)

    Estado público:
        status       — str descritivo
        progress     — 0.0 a 1.0
        active       — bool
        forged       — int (jogos processados)
        total        — int (jogos selecionados)
        logged_hours — float
    """

    def __init__(
        self,
        token: str,
        total_hours: float = 2000.0,
        titles: int = 100,
        batch_size: int = 25,
        delay_ms: int = 450,
    ):
        self.token       = token
        self.total_hours = total_hours
        self.titles      = titles
        self.batch_size  = batch_size
        self.delay_ms    = delay_ms

        self.status       = "aguardando"
        self.progress     = 0.0
        self.active       = False
        self.forged       = 0
        self.total        = 0
        self.logged_hours = 0.0
        self.error: Optional[str] = None

        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self.active = True
        self._task  = asyncio.create_task(self._run(), name="playtime-spoofer")

    def stop(self):
        self._stop.set()
        self.active = False
        if "concluído" not in self.status:
            self.status = "parado"

    async def _run(self):
        try:
            await self._execute()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active = False

    async def _execute(self):
        self.status = "carregando catálogo de jogos..."
        headers = _headers(self.token)

        async with aiohttp.ClientSession(headers=headers) as s:
            # busca user info + analytics token
            async with s.get(f"{API_BASE}/users/@me?with_analytics_token=true") as r:
                if r.status == 401:
                    raise RuntimeError("Token inválido")
                me = await r.json(content_type=None)

            analytics_token = me.get("analytics_token")
            user_id         = me.get("id", "")
            if not analytics_token:
                raise RuntimeError("analytics_token não disponível para esta conta")

            fingerprint = _generate_fingerprint(user_id)

            # catálogo
            catalog = await load_game_catalog(self.token)
            if not catalog:
                raise RuntimeError("Catálogo de jogos vazio")

            import random
            random.shuffle(catalog)
            selected = catalog[: min(self.titles, len(catalog))]
            self.total = len(selected)
            hours_per_game = self.total_hours / max(1, self.total)

            self.status = f"iniciando: {self.total} jogos · {self.total_hours:.0f}h"

            hb_session_id = str(uuid.uuid4())
            launch_sig    = str(uuid.uuid4())
            seq           = 0

            def build_heartbeat(game, duration_ms, sid, initial, final, ts):
                nonlocal seq
                seq += 1
                return {
                    "type": "running_game_heartbeat",
                    "properties": {
                        "client_track_timestamp": ts,
                        "client_heartbeat_session_id": hb_session_id,
                        "event_sequence_number": seq,
                        "game_id": game["id"],
                        "game_name": game["name"],
                        "game_metadata": None,
                        "game_executable": game["exe"],
                        "game_detection_enabled": True,
                        "initial_heartbeat": initial,
                        "final_heartbeat": final,
                        "game_session_id": sid,
                        "duration_tracked_ms": duration_ms,
                        "rtc_connection_id": None,
                        "media_session_id": None,
                        "launch_signature": launch_sig,
                        "client_app_state": "focused",
                        "client_send_timestamp": ts,
                    },
                }

            def build_launch(game, ts):
                nonlocal seq
                seq += 1
                return {
                    "type": "launch_game",
                    "properties": {
                        "client_track_timestamp": ts,
                        "client_heartbeat_session_id": hb_session_id,
                        "event_sequence_number": seq,
                        "game": game["name"],
                        "game_id": game["id"],
                        "verified": True,
                        "elevated": False,
                        "is_launcher": False,
                        "game_platform": "desktop",
                        "detection_method": "verified_game",
                        "is_overlay_enabled": False,
                        "is_overlay_game_enabled": True,
                        "is_overlay_game_source": "OOP_DEFAULT_DATABASE",
                        "fullscreen_type": "UNKNOWN",
                        "hardware_display_count": 1,
                        "overlay_method": "Disabled",
                        "activity_status_enabled": True,
                        "activity_status_shared_guilds": [],
                        "current_user_status": "online",
                        "game_detection_enabled": True,
                        "executable_path": game["exe"],
                        "voice_channel_id": None,
                        "voice_channel_type": None,
                        "voice_channel_bitrate": None,
                        "voice_channel_guild_id": None,
                        "hidden_by_distributor": False,
                        "game_metadata": None,
                        "executable_fingerprint": fingerprint,
                        "client_performance_cpu": None,
                        "client_performance_memory": None,
                        "cpu_core_count": None,
                        "accessibility_features": 0,
                        "rendered_locale": "pt-BR",
                        "launch_signature": launch_sig,
                        "client_rtc_state": None,
                        "client_app_state": "focused",
                        "client_send_timestamp": ts,
                    },
                }

            import time as _time
            total_batches = (self.total + self.batch_size - 1) // self.batch_size

            for i in range(total_batches):
                if self._stop.is_set():
                    break

                chunk = selected[i * self.batch_size : (i + 1) * self.batch_size]
                events = []
                chunk_hours = 0.0

                for game in chunk:
                    duration_ms = int(hours_per_game * 3600 * 1000)
                    now   = int(_time.time() * 1000)
                    start = now - duration_ms
                    sid   = str(uuid.uuid4())

                    events.append(build_heartbeat(game, 0, sid, True, False, start))
                    events.append(build_launch(game, now))
                    events.append(build_heartbeat(game, duration_ms, sid, False, True, now))
                    chunk_hours += hours_per_game

                # envia batch
                retries = 0
                while retries < 3:
                    async with s.post(
                        f"{API_BASE}/science",
                        json={"token": analytics_token, "events": events},
                    ) as r:
                        if r.status == 429:
                            data = await r.json(content_type=None)
                            wait = float(data.get("retry_after", 2)) + 0.5
                            await asyncio.sleep(wait)
                            retries += 1
                            continue
                        if r.status in (200, 204):
                            self.forged       += len(chunk)
                            self.logged_hours += chunk_hours
                        break

                self.progress = min(1.0, (i + 1) / total_batches)
                self.status   = (
                    f"batch {i+1}/{total_batches} · "
                    f"{self.forged} jogos · "
                    f"{self.logged_hours:.0f}h"
                )

                if not self._stop.is_set():
                    jitter = self.delay_ms / 1000 + (hash(str(i)) % 150 - 75) / 1000
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=max(0.1, jitter))
                    except asyncio.TimeoutError:
                        pass

            self.status   = f"concluído ✅ — {self.forged} jogos · {self.logged_hours:.0f}h forjadas"
            self.progress = 1.0

        self.active = False


# ══════════════════════════════════════════════════════════════════════════════
# ActivitySpoofer — alterna "jogando X" via gateway presence
# Sem acesso ao gateway aqui, usamos o endpoint REST de presença:
# PATCH /users/@me/settings com custom_status OU
# a abordagem mais eficaz: reportar via analytics running_game_heartbeat
# continuamente (mesma técnica do script variedades_de_jogos, mas via HTTP)
# ══════════════════════════════════════════════════════════════════════════════

class ActivitySpoofer:
    """
    Alterna "jogando X" no perfil do Discord, trocando de jogo a cada `interval_s` segundos.
    Usa analytics heartbeat para registrar o jogo como ativo.

    Estado público:
        status      — str
        active      — bool
        current     — nome do jogo atual
        count       — quantas trocas foram feitas
    """

    def __init__(self, token: str, interval_s: int = 61):
        self.token      = token
        self.interval_s = interval_s

        self.status  = "aguardando"
        self.active  = False
        self.current = ""
        self.count   = 0
        self.error: Optional[str] = None

        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._catalog: list[dict] = []

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self.active = True
        self._task  = asyncio.create_task(self._run(), name="activity-spoofer")

    def stop(self):
        self._stop.set()
        self.active = False
        if "concluído" not in self.status:
            self.status = "parado"

    async def _run(self):
        try:
            await self._execute()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active = False

    async def _execute(self):
        import random
        import time as _time

        self.status = "carregando catálogo..."
        self._catalog = await load_game_catalog(self.token)
        if not self._catalog:
            raise RuntimeError("Catálogo vazio")

        random.shuffle(self._catalog)
        idx = 0

        hb_id  = str(uuid.uuid4())
        sig    = str(uuid.uuid4())
        seq    = 0

        headers = _headers(self.token)
        async with aiohttp.ClientSession(headers=headers) as s:
            # busca user id e analytics token
            async with s.get(f"{API_BASE}/users/@me?with_analytics_token=true") as r:
                me = await r.json(content_type=None)
            analytics_token = me.get("analytics_token")
            user_id         = me.get("id", "")
            fingerprint     = _generate_fingerprint(user_id)

            if not analytics_token:
                raise RuntimeError("analytics_token não disponível")

            while not self._stop.is_set():
                if idx >= len(self._catalog):
                    random.shuffle(self._catalog)
                    idx = 0

                game = self._catalog[idx]
                idx += 1

                now      = int(_time.time() * 1000)
                sid      = str(uuid.uuid4())
                seq     += 1

                # lança o jogo
                launch_event = {
                    "type": "launch_game",
                    "properties": {
                        "client_track_timestamp": now,
                        "client_heartbeat_session_id": hb_id,
                        "event_sequence_number": seq,
                        "game": game["name"],
                        "game_id": game["id"],
                        "verified": True,
                        "elevated": False,
                        "is_launcher": False,
                        "game_platform": "desktop",
                        "detection_method": "verified_game",
                        "is_overlay_enabled": False,
                        "is_overlay_game_enabled": True,
                        "is_overlay_game_source": "OOP_DEFAULT_DATABASE",
                        "fullscreen_type": "UNKNOWN",
                        "hardware_display_count": 1,
                        "overlay_method": "Disabled",
                        "activity_status_enabled": True,
                        "activity_status_shared_guilds": [],
                        "current_user_status": "online",
                        "game_detection_enabled": True,
                        "executable_path": game["exe"],
                        "voice_channel_id": None,
                        "voice_channel_type": None,
                        "voice_channel_bitrate": None,
                        "voice_channel_guild_id": None,
                        "hidden_by_distributor": False,
                        "game_metadata": None,
                        "executable_fingerprint": fingerprint,
                        "client_performance_cpu": None,
                        "client_performance_memory": None,
                        "cpu_core_count": None,
                        "accessibility_features": 0,
                        "rendered_locale": "pt-BR",
                        "launch_signature": sig,
                        "client_rtc_state": None,
                        "client_app_state": "focused",
                        "client_send_timestamp": now,
                    },
                }

                seq += 1
                hb_event = {
                    "type": "running_game_heartbeat",
                    "properties": {
                        "client_track_timestamp": now,
                        "client_heartbeat_session_id": hb_id,
                        "event_sequence_number": seq,
                        "game_id": game["id"],
                        "game_name": game["name"],
                        "game_metadata": None,
                        "game_executable": game["exe"],
                        "game_detection_enabled": True,
                        "initial_heartbeat": True,
                        "final_heartbeat": False,
                        "game_session_id": sid,
                        "duration_tracked_ms": 0,
                        "rtc_connection_id": None,
                        "media_session_id": None,
                        "launch_signature": sig,
                        "client_app_state": "focused",
                        "client_send_timestamp": now,
                    },
                }

                try:
                    async with s.post(
                        f"{API_BASE}/science",
                        json={"token": analytics_token, "events": [launch_event, hb_event]},
                    ) as r:
                        pass
                except Exception:
                    pass

                self.current = game["name"]
                self.count  += 1
                self.status  = f"jogando: **{game['name']}** ({self.count} trocas)"

                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    pass

        self.status = "parado"
