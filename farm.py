"""
farm.py — GMS SYSTEM
Farm de badges via gateway + telemetria /science.

Roda no Fadehost (ou qualquer servidor), só precisa do token
de usuário da conta que vai receber as badges.

Importado por bot.py:
    from farm import Farm, load_games
"""

import asyncio
import json
import random
import struct
import time
import uuid
import zlib
from typing import Optional

import aiohttp

# ─── Jogos ───────────────────────────────────────────────────────────────────

_GAMES_RAW = [
    ("Counter-Strike 2",                356875057940791296),
    ("Dota 2",                          356875988589740042),
    ("Team Fortress 2",                 356876590342340608),
    ("Apex Legends",                    479516143861989376),
    ("Fortnite",                        432980957394370572),
    ("VALORANT",                        700136079562375199),
    ("Overwatch 2",                     356875221078245376),
    ("Minecraft",                       356875570916753438),
    ("Terraria",                        356943499456937984),
    ("Stardew Valley",                  356874607542689805),
    ("Rust",                            356943499456937985),
    ("DayZ",                            356943499456937986),
    ("ARK: Survival Ascended",          356943499456937987),
    ("Palworld",                        356943499456937988),
    ("PUBG: BATTLEGROUNDS",             356873622985506820),
    ("Grand Theft Auto V",              356875090912239616),
    ("Red Dead Redemption 2",           356943499456937989),
    ("Cyberpunk 2077",                  364469897670467586),
    ("The Witcher 3: Wild Hunt",        356943499456937990),
    ("Elden Ring",                      356943499456937991),
    ("Dark Souls III",                  356943499456937992),
    ("Baldur's Gate 3",                 823055785924313089),
    ("Diablo IV",                       356943499456937993),
    ("Path of Exile",                   384344384671989762),
    ("World of Warcraft",               356875762940379136),
    ("FINAL FANTASY XIV",               401518684763586560),
    ("Guild Wars 2",                    356943499456937994),
    ("Lost Ark",                        356943499456937995),
    ("Warframe",                        367827983903490050),
    ("Destiny 2",                       356875570916753439),
    ("Helldivers 2",                    356943499456937996),
    ("Deep Rock Galactic",              356943499456937997),
    ("War Thunder",                     356943499456937998),
    ("Tom Clancy's Rainbow Six Siege",  359360113028890636),
    ("Escape from Tarkov",              356943499456937999),
    ("Call of Duty",                    356943499456938000),
    ("Halo Infinite",                   356943499456938001),
    ("DOOM Eternal",                    356943499456938002),
    ("PAYDAY 2",                        356943499456938003),
    ("Ready or Not",                    356943499456938004),
    ("Garry's Mod",                     356943499456938005),
    ("Among Us",                        773336526917861400),
    ("Fall Guys",                       356874607542689806),
    ("Rocket League",                   356943499456937984),
    ("Forza Horizon 5",                 356943499456938006),
    ("Euro Truck Simulator 2",          356943499456938007),
    ("American Truck Simulator",        356943499456938008),
    ("BeamNG.drive",                    356943499456938009),
    ("Cities: Skylines II",             356943499456938010),
    ("Factorio",                        356943499456938011),
    ("Satisfactory",                    356943499456938012),
    ("RimWorld",                        356943499456938013),
    ("Frostpunk 2",                     356943499456938014),
    ("Sid Meier's Civilization VI",     356943499456938015),
    ("Age of Empires IV",               356943499456938016),
    ("Crusader Kings III",              356943499456938017),
    ("Europa Universalis IV",           356943499456938018),
    ("Hearts of Iron IV",               356943499456938019),
    ("Stellaris",                       356943499456938020),
    ("StarCraft II",                    356943499456938021),
    ("XCOM 2",                          356943499456938022),
    ("Hades II",                        356943499456938023),
    ("Dead Cells",                      356943499456938024),
    ("Hollow Knight",                   356943499456938025),
    ("Celeste",                         356943499456938026),
    ("Cuphead",                         356943499456938027),
    ("Vampire Survivors",               356943499456938028),
    ("Risk of Rain 2",                  356943499456938029),
    ("Slay the Spire",                  356943499456938030),
    ("Balatro",                         356943499456938031),
    ("Disco Elysium",                   356943499456938032),
    ("Resident Evil 4",                 356943499456938033),
    ("Silent Hill 2",                   356943499456938034),
    ("Dead Space",                      356943499456938035),
    ("Alan Wake 2",                     356943499456938036),
    ("God of War Ragnarök",             356943499456938037),
    ("Ghost of Tsushima",               356943499456938038),
    ("Assassin's Creed Shadows",        356943499456938039),
    ("Death Stranding",                 356943499456938040),
    ("No Man's Sky",                    356943499456938041),
    ("Subnautica",                      356943499456938042),
    ("Sea of Thieves",                  356943499456938043),
    ("Monster Hunter Wilds",            356943499456938044),
    ("Hogwarts Legacy",                 356943499456938045),
    ("Black Myth: Wukong",              356943499456938046),
]

async def load_games() -> list[dict]:
    return [{"name": n, "id": i} for n, i in _GAMES_RAW]


# ─── Constantes ───────────────────────────────────────────────────────────────

GW_URL             = "wss://gateway.discord.gg/?v=10&encoding=json&compress=zlib-stream"
API_BASE           = "https://discord.com/api/v9"
UA                 = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
ROTATION_INTERVAL  = 25 * 60        # segundos por jogo (25 min)
HEARTBEAT_INTERVAL = 30             # segundos entre science heartbeats
HB_JITTER          = 0.9


# ─── Farm ─────────────────────────────────────────────────────────────────────

class Farm:
    """
    Faz farm das badges Game Variety e Game Time via:
      1. Gateway (op 3) — mostra o jogo no status da conta
      2. /science (running_game_heartbeat) — conta pras badges

    Parâmetros
    ----------
    token        : token de usuário Discord
    games        : lista de load_games()
    target_games : quantos jogos distintos farmar
    target_hours : quantas horas acumular
    mode         : "both" | "games" | "hours"
    """

    def __init__(
        self,
        token: str,
        games: list[dict],
        target_games: int = 100,
        target_hours: int = 5000,
        mode: str = "both",
    ):
        self.token        = token
        self.games        = list(games)
        self.target_games = target_games
        self.target_hours = target_hours
        self.mode         = mode

        # estado público (lido por bot.py)
        self.status:       str           = "parado"
        self.current:      Optional[str] = None
        self.seen:         set[str]      = set()
        self.hours_online: float         = 0.0
        self.error:        Optional[str] = None
        self.active:       bool          = False

        # interno
        self._task:        Optional[asyncio.Task] = None
        self._stop_event:  asyncio.Event          = asyncio.Event()
        self._game_index:  int                    = 0
        self._tick:        int                    = 0
        self._session_id:  str                    = str(uuid.uuid4())
        self._start_ts:    float                  = 0.0
        self._ws                                  = None
        self._seq:         Optional[int]          = None
        self._buffer:      bytearray              = bytearray()
        self._decomp                              = zlib.decompressobj()

    # ── API pública ───────────────────────────────────────────────────────────

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self.active = True
        self._task  = asyncio.create_task(self._run(), name=f"farm-{id(self)}")

    def stop(self):
        self._stop_event.set()
        self.active  = False
        self.status  = "parado"
        self.current = None

    # ── Loop principal ────────────────────────────────────────────────────────

    async def _run(self):
        random.shuffle(self.games)
        try:
            await self._connect_loop()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.error  = str(e)
            self.status = f"erro: {e}"
        finally:
            self.active  = False
            self.current = None

    async def _connect_loop(self):
        backoff = 5.0
        while not self._stop_event.is_set():
            if self._done():
                self.status = "concluído ✅"
                self.active = False
                return
            try:
                await self._session()
                backoff = 5.0
            except Exception as e:
                if self._stop_event.is_set():
                    return
                self.error  = f"reconectando em {int(backoff)}s ({e})"
                self.status = "reconectando"
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60)

    # ── Sessão WebSocket ──────────────────────────────────────────────────────

    async def _session(self):
        headers = {
            "User-Agent": UA,
            "Accept-Encoding": "gzip, deflate, br",
        }
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(GW_URL, headers=headers, heartbeat=None, max_msg_size=0) as ws:
                self._ws      = ws
                self._buffer  = bytearray()
                self._decomp  = zlib.decompressobj()
                self._seq     = None
                self._hb_task = None
                self._start_ts = time.monotonic()

                # inicia rotação e science em paralelo
                rotation_task = asyncio.create_task(self._rotation_loop())
                science_task  = asyncio.create_task(self._science_loop())
                try:
                    async for msg in ws:
                        if self._stop_event.is_set():
                            break
                        data = self._decode(msg)
                        if data:
                            await self._handle(data)
                finally:
                    rotation_task.cancel()
                    science_task.cancel()
                    if self._hb_task:
                        self._hb_task.cancel()

    # ── Decodificação ─────────────────────────────────────────────────────────

    def _decode(self, msg) -> Optional[dict]:
        import aiohttp as _aio
        if msg.type == _aio.WSMsgType.BINARY:
            self._buffer.extend(msg.data)
            if len(msg.data) < 4 or msg.data[-4:] != b"\x00\x00\xff\xff":
                return None
            raw = self._decomp.decompress(bytes(self._buffer))
            self._buffer = bytearray()
            return json.loads(raw)
        if msg.type == _aio.WSMsgType.TEXT:
            return json.loads(msg.data)
        return None

    # ── Handler gateway ───────────────────────────────────────────────────────

    async def _handle(self, data: dict):
        op = data.get("op")
        s  = data.get("s")
        t  = data.get("t")
        d  = data.get("d", {}) or {}

        if s is not None:
            self._seq = s

        if op == 10:    # Hello
            interval = d["heartbeat_interval"] / 1000
            self._hb_task = asyncio.create_task(self._heartbeat(interval))
            await self._identify()

        elif op == 1:   # Heartbeat request
            await self._send({"op": 1, "d": self._seq})

        elif op == 7:   # Reconnect
            await self._ws.close()

        elif op == 9:   # Invalid session
            await asyncio.sleep(random.uniform(1, 5))
            await self._identify()

        elif op == 0 and t == "READY":
            self.status = "conectado"
            self.error  = None

    # ── Heartbeat gateway ─────────────────────────────────────────────────────

    async def _heartbeat(self, interval: float):
        await asyncio.sleep(interval * HB_JITTER * random.random())
        while not self._stop_event.is_set():
            await self._send({"op": 1, "d": self._seq})
            await asyncio.sleep(interval)

    # ── Identify ──────────────────────────────────────────────────────────────

    async def _identify(self):
        await self._send({
            "op": 2,
            "d": {
                "token": self.token,
                "properties": {
                    "os":      "Windows",
                    "browser": "Discord Client",
                    "device":  "Discord Client",
                },
                "compress": True,
                "presence": {
                    "status":     "online",
                    "afk":        False,
                    "activities": [],
                    "since":      0,
                },
            },
        })

    # ── Presença (op 3) ───────────────────────────────────────────────────────

    async def _set_presence(self, game: dict):
        await self._send({
            "op": 3,
            "d": {
                "since":  0,
                "status": "online",
                "afk":    False,
                "activities": [{
                    "name":           game["name"],
                    "type":           0,
                    "application_id": str(game["id"]),
                    "timestamps":     {"start": int(time.time() * 1000)},
                }],
            },
        })

    async def _send(self, data: dict):
        if self._ws and not self._ws.closed:
            await self._ws.send_str(json.dumps(data))

    # ── Rotação de jogos ──────────────────────────────────────────────────────

    async def _rotation_loop(self):
        await asyncio.sleep(3)   # aguarda READY
        while not self._stop_event.is_set():
            if self._done():
                return

            self.hours_online = (time.monotonic() - self._start_ts) / 3600

            game = self.games[self._game_index % len(self.games)]
            self._game_index += 1
            self.current = game["name"]

            if self.mode != "hours":
                self.seen.add(game["name"])

            self.status = (
                f"farmando · {len(self.seen)}/{self.target_games} jogos "
                f"· {self.hours_online:.1f}/{self.target_hours}h"
            )

            try:
                await self._set_presence(game)
            except Exception:
                pass

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=ROTATION_INTERVAL)
            except asyncio.TimeoutError:
                pass

    # ── Science loop (/science heartbeats → conta pras badges) ───────────────

    async def _science_loop(self):
        """
        Envia running_game_heartbeat pro endpoint de telemetria do Discord
        a cada 30s — é o que realmente alimenta as badges Game Time e Game Variety.
        """
        await asyncio.sleep(5)   # aguarda primeiro jogo ser setado

        headers = {
            "Authorization":    self.token,
            "Content-Type":     "application/json",
            "User-Agent":       UA,
            "Origin":           "https://discord.com",
            "X-Discord-Locale": "pt-BR",
            "X-Super-Properties": self._super_props(),
        }

        async with aiohttp.ClientSession(headers=headers) as http:
            while not self._stop_event.is_set():
                if self._done():
                    return

                self._tick += 1
                game_name = self.current or (self.games[0]["name"] if self.games else "Minecraft")
                game_id   = next((g["id"] for g in self.games if g["name"] == game_name), None)

                payload = {
                    "events": [{
                        "type": "running_game_heartbeat",
                        "properties": {
                            "game_id":    str(game_id) if game_id else None,
                            "game_name":  game_name,
                            "session_id": self._session_id,
                            "tick":       self._tick,
                            "elapsed_ms": self._tick * HEARTBEAT_INTERVAL * 1000,
                            "timestamp":  self._iso_now(),
                        },
                    }],
                }

                try:
                    async with http.post(f"{API_BASE}/science", json=payload) as res:
                        if res.status == 429:
                            data  = await res.json(content_type=None)
                            wait  = float(data.get("retry_after", 2)) + 0.5
                            await asyncio.sleep(wait)
                            continue
                except Exception:
                    pass   # falha silenciosa, tenta no próximo tick

                # atualiza horas a partir dos ticks
                self.hours_online = (self._tick * HEARTBEAT_INTERVAL) / 3600

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=HEARTBEAT_INTERVAL)
                except asyncio.TimeoutError:
                    pass

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _super_props(self) -> str:
        import base64
        props = json.dumps({
            "os":               "Windows",
            "browser":          "Discord Client",
            "release_channel":  "stable",
            "client_version":   "1.0.9163",
            "os_version":       "10.0.22631",
            "system_locale":    "pt-BR",
        })
        return base64.b64encode(props.encode()).decode()

    def _iso_now(self) -> str:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()

    def _done(self) -> bool:
        if self.mode == "games":
            return len(self.seen) >= self.target_games
        if self.mode == "hours":
            return self.hours_online >= self.target_hours
        return len(self.seen) >= self.target_games and self.hours_online >= self.target_hours
