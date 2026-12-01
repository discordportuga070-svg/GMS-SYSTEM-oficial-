"""
spoofer.py — GMS SYSTEM
Dois módulos de spoofing via analytics Discord.

1. PlaytimeSpoofer  — forja horas retroativamente via /science
2. ActivitySpoofer  — alterna "jogando X" a cada ~61s via /science

NOTA: endpoint /science usa v9 (confirmado), não v10.
      Campos obrigatórios: game_distributor, discord_window_state
      incluídos para corresponder ao payload real do cliente Discord.

Importado por bot.py:
    from spoofer import PlaytimeSpoofer, ActivitySpoofer
"""

import asyncio
import base64
import hashlib
import random
import struct
import time as _time
import uuid
from typing import Optional

import aiohttp

# /science usa v9
API_BASE    = "https://discord.com/api/v10"
SCIENCE_URL = "https://discord.com/api/v9/science"

# User-Agent com Electron — obrigatório para autenticação
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "discord/1.0.9150 Chrome/120.0.6099.291 "
    "Electron/28.2.10 Safari/537.36"
)


def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
        "X-Super-Properties": _super_properties(),
    }


def _super_properties() -> str:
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


# ── Catálogo de jogos ─────────────────────────────────────────────────────────

async def _load_catalog(token: str) -> list[dict]:
    """GET /applications/detectable — catálogo de jogos detectáveis."""
    async with aiohttp.ClientSession(headers=_headers(token)) as s:
        async with s.get(f"{API_BASE}/applications/detectable") as r:
            if r.status != 200:
                raise RuntimeError(f"Catálogo HTTP {r.status}")
            raw = await r.json(content_type=None)

    seen = set()
    out  = []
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
            # jogos sem executables: gera nome genérico
            win_exe = (
                item.get("name", "game")
                .replace("/", "").replace("\\", "").replace(":", "")
                .strip() + ".exe"
            )

        seen.add(item["id"])
        out.append({
            "id":   str(item["id"]),
            "name": item.get("name", "Unknown"),
            "exe":  win_exe,
        })
    return out


# ── Fingerprint ───────────────────────────────────────────────────────────────

def _generate_fingerprint(user_id: str) -> str:
    """SHA-256 XOR-obfuscado — fingerprint do executável."""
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


# ── Builders de evento ────────────────────────────────────────────────────────

def _build_heartbeat(game: dict, duration_ms: int, sid: str,
                     initial: bool, final: bool,
                     ts: int, seq: int, hb_id: str, sig: str) -> dict:
    return {
        "type": "running_game_heartbeat",
        "properties": {
            "client_track_timestamp":        ts,
            "client_heartbeat_session_id":   hb_id,
            "event_sequence_number":         seq,
            "game_id":                       game["id"],
            "game_name":                     game["name"],
            "game_metadata":                 None,
            "game_executable":               game["exe"],
            "game_distributor":              None,
            "game_distributor_game_id":      None,
            "game_detection_enabled":        True,
            "initial_heartbeat":             initial,
            "final_heartbeat":               final,
            "game_session_id":               sid,
            "duration_tracked_ms":           duration_ms,
            "discord_window_state":          None,
            "rtc_connection_id":             None,
            "media_session_id":              None,
            "launch_signature":              sig,
            "client_app_state":              "focused",
            "client_send_timestamp":         ts,
        },
    }


def _build_launch(game: dict, ts: int, seq: int,
                  hb_id: str, sig: str, fingerprint: str) -> dict:
    return {
        "type": "launch_game",
        "properties": {
            "client_track_timestamp":        ts,
            "client_heartbeat_session_id":   hb_id,
            "event_sequence_number":         seq,
            "game":                          game["name"],
            "game_id":                       game["id"],
            "verified":                      True,
            "elevated":                      False,
            "is_launcher":                   False,
            "game_platform":                 "desktop",
            "detection_method":              "verified_game",
            "distributor":                   None,
            "is_overlay_enabled":            False,
            "is_overlay_game_enabled":       True,
            "is_overlay_game_source":        "OOP_DEFAULT_DATABASE",
            "fullscreen_type":               "UNKNOWN",
            "hardware_display_count":        1,
            "overlay_method":                "Disabled",
            "activity_status_enabled":       True,
            "activity_status_shared_guilds": [],
            "current_user_status":           "online",
            "game_detection_enabled":        True,
            "executable_path":               game["exe"],
            "voice_channel_id":              None,
            "voice_channel_type":            None,
            "voice_channel_bitrate":         None,
            "voice_channel_guild_id":        None,
            "hidden_by_distributor":         False,
            "game_metadata":                 None,
            "executable_fingerprint":        fingerprint,
            "client_performance_cpu":        None,
            "client_performance_memory":     None,
            "cpu_core_count":                None,
            "accessibility_features":        0,
            "rendered_locale":               "pt-BR",
            "launch_signature":              sig,
            "client_rtc_state":              None,
            "client_app_state":              "focused",
            "client_send_timestamp":         ts,
        },
    }


# ── POST /science com retry ───────────────────────────────────────────────────

async def _post_science(session: aiohttp.ClientSession,
                        analytics_token: str,
                        events: list,
                        retries: int = 5) -> bool:
    """POST para /api/v9/science com retry em 429. Retorna True se OK."""
    for _ in range(retries):
        try:
            async with session.post(
                SCIENCE_URL,
                json={"token": analytics_token, "events": events},
            ) as r:
                if r.status == 429:
                    try:
                        d    = await r.json(content_type=None)
                        wait = float(d.get("retry_after", 2)) + 0.5
                    except Exception:
                        wait = 2.5
                    await asyncio.sleep(wait)
                    continue
                return r.status in (200, 204, 201)
        except Exception:
            await asyncio.sleep(1)
    return False


# ══════════════════════════════════════════════════════════════════════════════
# PlaytimeSpoofer
# ══════════════════════════════════════════════════════════════════════════════

class PlaytimeSpoofer:
    """
    Forja horas de jogo retroativamente via POST /science.

    Fluxo:
      1. GET /users/@me?with_analytics_token=true  → analyticsToken + userId
      2. generateFingerprint(userId)
      3. GET /applications/detectable              → catálogo (N jogos aleatórios)
      4. Para cada jogo: triplet [heartbeat_inicial, launch_game, heartbeat_final]
      5. POST /science em batches de 25, delay 450ms, retry em 429
    """

    BATCH_SIZE = 25
    DELAY_S    = 0.45

    def __init__(self, token: str, total_hours: float = 2000.0, titles: int = 100):
        self.token       = token
        self.total_hours = total_hours
        self.titles      = titles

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
        self.status = "obtendo token analytics..."

        async with aiohttp.ClientSession(headers=_headers(self.token)) as s:
            # 1. analytics_token + user_id
            async with s.get(f"{API_BASE}/users/@me?with_analytics_token=true") as r:
                if r.status == 401:
                    raise RuntimeError("Token inválido")
                me = await r.json(content_type=None)

            analytics_token = me.get("analytics_token")
            user_id         = str(me.get("id", ""))
            if not analytics_token:
                raise RuntimeError("analytics_token não disponível (conta sem acesso)")

            # 2. fingerprint
            fingerprint = _generate_fingerprint(user_id)

            # 3. catálogo
            self.status = "carregando catálogo de jogos..."
            catalog = await _load_catalog(self.token)
            if not catalog:
                raise RuntimeError("Catálogo vazio")

            random.shuffle(catalog)
            selected       = catalog[: min(self.titles, len(catalog))]
            self.total     = len(selected)
            hours_per_game = self.total_hours / max(1, self.total)
            self.status    = f"iniciando: {self.total} jogos · {self.total_hours:.0f}h"

            hb_id = str(uuid.uuid4())
            sig   = str(uuid.uuid4())
            seq   = 0

            total_batches = (self.total + self.BATCH_SIZE - 1) // self.BATCH_SIZE

            for b_idx in range(total_batches):
                if self._stop.is_set():
                    break

                chunk  = selected[b_idx * self.BATCH_SIZE : (b_idx + 1) * self.BATCH_SIZE]
                events = []
                chunk_hours = 0.0

                for game in chunk:
                    duration_ms = int(hours_per_game * 3600 * 1000)
                    now         = int(_time.time() * 1000)
                    start_ts    = now - duration_ms
                    game_sid    = str(uuid.uuid4())

                    # triplet: heartbeat inicial → launch → heartbeat final
                    seq += 1
                    events.append(_build_heartbeat(
                        game, 0, game_sid, True, False, start_ts, seq, hb_id, sig))
                    seq += 1
                    events.append(_build_launch(
                        game, now, seq, hb_id, sig, fingerprint))
                    seq += 1
                    events.append(_build_heartbeat(
                        game, duration_ms, game_sid, False, True, now, seq, hb_id, sig))

                    chunk_hours += hours_per_game

                # POST /science
                ok = await _post_science(s, analytics_token, events)
                if ok:
                    self.forged       += len(chunk)
                    self.logged_hours += chunk_hours

                self.progress = min(1.0, (b_idx + 1) / total_batches)
                self.status   = (
                    f"batch {b_idx+1}/{total_batches} · "
                    f"{self.forged}/{self.total} jogos · "
                    f"{self.logged_hours:.0f}h"
                )

                # delay entre batches
                if not self._stop.is_set():
                    jitter = self.DELAY_S + random.uniform(-0.05, 0.05)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=max(0.1, jitter))
                    except asyncio.TimeoutError:
                        pass

        self.status   = f"concluído ✅ — {self.forged} jogos · {self.logged_hours:.0f}h"
        self.progress = 1.0
        self.active   = False


# ══════════════════════════════════════════════════════════════════════════════
# ActivitySpoofer
# ══════════════════════════════════════════════════════════════════════════════

class ActivitySpoofer:
    """
    Alterna "jogando X" a cada ~61s via /science.

    Fluxo:
      1. GET /applications/detectable → pool de 100 jogos
      2. GET /users/@me?with_analytics_token=true → analytics_token
      3. A cada ~61s: POST /science com [launch_game, running_game_heartbeat]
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
        self.status = "carregando catálogo..."

        catalog = await _load_catalog(self.token)
        if not catalog:
            raise RuntimeError("Catálogo vazio")

        random.shuffle(catalog)
        pool = catalog[:100]
        idx  = 0

        async with aiohttp.ClientSession(headers=_headers(self.token)) as s:
            # analytics_token + fingerprint
            async with s.get(f"{API_BASE}/users/@me?with_analytics_token=true") as r:
                if r.status == 401:
                    raise RuntimeError("Token inválido")
                me = await r.json(content_type=None)

            analytics_token = me.get("analytics_token")
            user_id         = str(me.get("id", ""))
            if not analytics_token:
                raise RuntimeError("analytics_token não disponível")

            fingerprint = _generate_fingerprint(user_id)
            hb_id       = str(uuid.uuid4())
            sig         = str(uuid.uuid4())
            seq         = 0

            while not self._stop.is_set():
                if idx >= len(pool):
                    random.shuffle(pool)
                    idx = 0

                game     = pool[idx]
                idx     += 1
                now      = int(_time.time() * 1000)
                game_sid = str(uuid.uuid4())

                seq += 1
                ev_launch = _build_launch(game, now, seq, hb_id, sig, fingerprint)
                seq += 1
                ev_hb     = _build_heartbeat(
                    game, 0, game_sid, True, False, now, seq, hb_id, sig)

                await _post_science(s, analytics_token, [ev_launch, ev_hb])

                self.current = game["name"]
                self.count  += 1
                self.status  = f"jogando: **{game['name']}** ({self.count} trocas)"

                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    pass

        self.status = "parado"
        self.active = False
