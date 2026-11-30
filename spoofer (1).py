"""
spoofer.py — GMS SYSTEM
Dois módulos de spoofing via analytics Discord.

1. PlaytimeSpoofer  — forja horas retroativamente via /science (tempo_de_jogo.txt)
2. ActivitySpoofer  — alterna "jogando X" a cada ~61s via /science (variedades_de_jogos.txt)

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

API_BASE = "https://discord.com/api/v10"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _headers(token: str) -> dict:
    return {
        "Authorization":    token,
        "User-Agent":       UA,
        "Content-Type":     "application/json",
        "X-Discord-Locale": "pt-BR",
    }


# ── Catálogo de jogos ─────────────────────────────────────────────────────────

async def _load_catalog(token: str) -> list[dict]:
    """GET /applications/detectable — igual aos dois scripts de referência."""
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
            if item.get("executables"):
                continue
            win_exe = item.get("name", "game").replace("/", "").replace("\\", "") + ".exe"
        seen.add(item["id"])
        out.append({"id": str(item["id"]), "name": item["name"], "exe": win_exe})
    return out


# ── Fingerprint — 100% igual ao tempo_de_jogo.txt ────────────────────────────

def _generate_fingerprint(user_id: str) -> str:
    """
    SHA-256 XOR-obfuscado — idêntico ao generateFingerprint() do script original.
    """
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

def _build_heartbeat(game, duration_ms, sid, initial, final, ts, seq, hb_id, sig):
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
            "game_detection_enabled":        True,
            "initial_heartbeat":             initial,
            "final_heartbeat":               final,
            "game_session_id":               sid,
            "duration_tracked_ms":           duration_ms,
            "rtc_connection_id":             None,
            "media_session_id":              None,
            "launch_signature":              sig,
            "client_app_state":              "focused",
            "client_send_timestamp":         ts,
        },
    }


def _build_launch(game, ts, seq, hb_id, sig, fingerprint):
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


# ══════════════════════════════════════════════════════════════════════════════
# PlaytimeSpoofer — 100% baseado em tempo_de_jogo.txt
# ══════════════════════════════════════════════════════════════════════════════

class PlaytimeSpoofer:
    """
    Forja horas de jogo retroativamente via POST /science.

    Fluxo idêntico ao tempo_de_jogo.txt:
      1. GET /users/@me?with_analytics_token=true  → analyticsToken
      2. generateFingerprint(userId)
      3. GET /applications/detectable              → catálogo (100 jogos aleatórios)
      4. Para cada jogo: triplet [heartbeat inicial, launch_game, heartbeat final]
      5. POST /science em batches de 25, delay 450 ms, trata 429

    Estado público:
        status       : str
        progress     : float (0.0–1.0)
        active       : bool
        forged       : int   (jogos enviados)
        total        : int   (jogos selecionados)
        logged_hours : float
    """

    BATCH_SIZE = 25
    DELAY_MS   = 450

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
                raise RuntimeError("analytics_token não disponível para esta conta")

            # 2. fingerprint
            fingerprint = _generate_fingerprint(user_id)

            # 3. catálogo — pega 100 aleatórios (como tempo_de_jogo.txt)
            self.status = "carregando catálogo de jogos..."
            catalog = await _load_catalog(self.token)
            if not catalog:
                raise RuntimeError("Catálogo vazio")

            random.shuffle(catalog)
            selected       = catalog[: min(self.titles, len(catalog))]
            self.total     = len(selected)
            hours_per_game = self.total_hours / max(1, self.total)

            self.status = f"iniciando: {self.total} jogos · {self.total_hours:.0f}h"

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
                    # 4. triplet por jogo — idêntico ao script original
                    duration_ms = int(hours_per_game * 3600 * 1000)
                    now         = int(_time.time() * 1000)
                    start_ts    = now - duration_ms
                    game_sid    = str(uuid.uuid4())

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

                # 5. POST /science com retry em 429
                retries = 0
                while retries < 5:
                    async with s.post(
                        f"{API_BASE}/science",
                        json={"token": analytics_token, "events": events},
                    ) as r:
                        if r.status == 429:
                            d    = await r.json(content_type=None)
                            wait = float(d.get("retry_after", 2)) + 0.5
                            await asyncio.sleep(wait)
                            retries += 1
                            continue
                        if r.status in (200, 204):
                            self.forged       += len(chunk)
                            self.logged_hours += chunk_hours
                        break

                self.progress = min(1.0, (b_idx + 1) / total_batches)
                self.status   = (
                    f"batch {b_idx+1}/{total_batches} · "
                    f"{self.forged}/{self.total} jogos · "
                    f"{self.logged_hours:.0f}h"
                )

                # delay 450 ms entre batches (como tempo_de_jogo.txt)
                if not self._stop.is_set():
                    jitter = self.DELAY_MS / 1000 + random.uniform(-0.05, 0.05)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=max(0.1, jitter))
                    except asyncio.TimeoutError:
                        pass

        self.status   = f"concluído ✅ — {self.forged} jogos · {self.logged_hours:.0f}h"
        self.progress = 1.0
        self.active   = False


# ══════════════════════════════════════════════════════════════════════════════
# ActivitySpoofer — 100% baseado em variedades_de_jogos.txt
# ══════════════════════════════════════════════════════════════════════════════

class ActivitySpoofer:
    """
    Alterna "jogando X" a cada ~61s via analytics.

    Fluxo idêntico ao variedades_de_jogos.txt:
      1. GET /applications/detectable → pega 100 jogos aleatórios
      2. A cada ~61s: dispatch RUNNING_GAMES_CHANGE + LOCAL_ACTIVITY_UPDATE
         (aqui via POST /science: launch_game + running_game_heartbeat)

    Estado público:
        status  : str
        active  : bool
        current : str (nome do jogo atual)
        count   : int (quantas trocas)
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

        # catálogo — pega 100 aleatórios (como variedades_de_jogos.txt)
        catalog = await _load_catalog(self.token)
        if not catalog:
            raise RuntimeError("Catálogo vazio")

        random.shuffle(catalog)
        pool = catalog[:100]  # 100 jogos como no script original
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
                # cicla pelos 100 jogos, embaralha ao reiniciar
                if idx >= len(pool):
                    random.shuffle(pool)
                    idx = 0

                game     = pool[idx]
                idx     += 1
                now      = int(_time.time() * 1000)
                game_sid = str(uuid.uuid4())

                # dispatch RUNNING_GAMES_CHANGE + LOCAL_ACTIVITY_UPDATE
                # via analytics: launch_game + running_game_heartbeat
                seq += 1
                ev_launch = _build_launch(game, now, seq, hb_id, sig, fingerprint)
                seq += 1
                ev_hb     = _build_heartbeat(game, 0, game_sid, True, False, now, seq, hb_id, sig)

                try:
                    async with s.post(
                        f"{API_BASE}/science",
                        json={"token": analytics_token, "events": [ev_launch, ev_hb]},
                    ) as r:
                        if r.status == 429:
                            d    = await r.json(content_type=None)
                            wait = float(d.get("retry_after", 2)) + 0.5
                            await asyncio.sleep(wait)
                except Exception:
                    pass

                self.current = game["name"]
                self.count  += 1
                self.status  = f"jogando: **{game['name']}** ({self.count} trocas)"

                # ~61s entre trocas (como variedades_de_jogos.txt)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    pass

        self.status = "parado"
        self.active = False
