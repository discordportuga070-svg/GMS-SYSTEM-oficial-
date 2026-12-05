"""
bot.py — Ghovy Tools  (redesign completo)

Flow:
  /ferramentas  →  AccountView (adicionar / remover / entrar)
                →  após conta válida: HubView  (painel central bonito)
                →  botão de cada ferramenta abre o sub-painel

Apenas cargos com permissão admin veem os comandos.
"""

import asyncio
import base64
import io
import json
import os
import sys
from typing import Optional

import aiohttp
import discord
from discord import app_commands

from quest import QuestSession, list_quests, _quest_label, _quest_type

try:
    from spoofer import PlaytimeSpoofer, ActivitySpoofer
except ImportError:
    PlaytimeSpoofer = ActivitySpoofer = None   # opcional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ══════════════════════════════════════════════════════════════════════════════
# Config
# ══════════════════════════════════════════════════════════════════════════════

BOT_TOKEN = os.environ.get("DISCORD_TOKEN")
if not BOT_TOKEN:
    sys.exit("Variável DISCORD_TOKEN não definida.")

DATA_DIR           = os.environ.get("DATA_DIR", "data")
BANNER_URL         = os.environ.get("BANNER_URL", "")
BANNER_PATH        = os.path.join(DATA_DIR, "banner.png")
VIP_ROLE_ID        = int(os.environ.get("VIP_ROLE_ID", "0"))
PREMIUM_CHANNEL_ID = int(os.environ.get("PREMIUM_CHANNEL_ID", "0"))
os.makedirs(DATA_DIR, exist_ok=True)

API = "https://discord.com/api/v10"
CDN = "https://cdn.discordapp.com"
UA  = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

FALLBACK_TYPE = {5: 0, 15: 0, 13: 2}

# ── Paleta ────────────────────────────────────────────────────────────────────
C_PURPLE = 0x7C3AED
C_GOLD   = 0xF59E0B
C_GREEN  = 0x10B981
C_RED    = 0xEF4444
C_DARK   = 0x1E1E2E
C_BLUE   = 0x3B82F6

HOUSES = {
    1: ("Bravery",    0x9C84EF, 1 << 6),
    2: ("Brilliance", 0xF47B67, 1 << 7),
    3: ("Balance",    0x45DDC0, 1 << 8),
}

_QTYPE_ICON  = {"WATCH_VIDEO": "🎬", "STREAM": "📡", "PLAY_ACTIVITY": "🕹️", "PLAY_ON_DESKTOP": "🖥️"}
_QTYPE_LABEL = {"WATCH_VIDEO": "Assistir", "STREAM": "Stremar", "PLAY_ACTIVITY": "Atividade", "PLAY_ON_DESKTOP": "Jogar"}

# ── Estado global ─────────────────────────────────────────────────────────────
sessions    : dict = {}
running     : set  = set()
quests      : dict = {}
quest_lists : dict = {}
playtime    : dict = {}
activity    : dict = {}
auto_quest  : dict = {}

# ══════════════════════════════════════════════════════════════════════════════
# Persistência de tokens
# ══════════════════════════════════════════════════════════════════════════════

TOKENS_FILE = os.path.join(DATA_DIR, "tokens.json")


def _load_tokens() -> dict:
    try:
        with open(TOKENS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_tokens(data: dict):
    try:
        with open(TOKENS_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def save_token(user_id: int, token: str, name: str):
    data = _load_tokens()
    data[str(user_id)] = {"token": token, "name": name}
    _save_tokens(data)


def load_token(user_id: int) -> Optional[dict]:
    return _load_tokens().get(str(user_id))


def delete_token(user_id: int):
    data = _load_tokens()
    data.pop(str(user_id), None)
    _save_tokens(data)


def is_premium(member) -> bool:
    if not VIP_ROLE_ID:
        return False
    if not isinstance(member, discord.Member):
        return False
    return any(r.id == VIP_ROLE_ID for r in member.roles)

# ══════════════════════════════════════════════════════════════════════════════
# API wrapper
# ══════════════════════════════════════════════════════════════════════════════

class RateLimited(RuntimeError):
    pass


class Api:
    def __init__(self, token: str):
        self.s = aiohttp.ClientSession(
            headers={"Authorization": token, "User-Agent": UA},
            timeout=aiohttp.ClientTimeout(total=60),
        )

    async def __aenter__(self): return self
    async def __aexit__(self, *_): await self.s.close()

    async def call(self, method, path, **kw):
        max_wait = kw.pop("max_wait", 60)
        while True:
            async with self.s.request(method, API + path, **kw) as r:
                if r.status == 429:
                    d = await r.json(content_type=None)
                    wait = float(d.get("retry_after", 1)) + 0.3
                    if wait > max_wait:
                        raise RateLimited(f"rate-limit ({int(wait)}s)")
                    await asyncio.sleep(wait)
                    continue
                await asyncio.sleep(0.35)
                if r.status == 204:
                    return None
                data = await r.json(content_type=None)
                if r.status >= 400:
                    msg = data.get("message") if isinstance(data, dict) else data
                    raise RuntimeError(f"{r.status} {msg}")
                return data

    async def data_uri(self, url: str) -> Optional[str]:
        async with self.s.get(url) as r:
            if r.status != 200:
                return None
            raw  = await r.read()
            mime = r.headers.get("Content-Type", "image/png")
        return f"data:{mime};base64,{base64.b64encode(raw).decode()}"

# ══════════════════════════════════════════════════════════════════════════════
# Clone logic
# ══════════════════════════════════════════════════════════════════════════════

def map_overwrites(ch, role_map, src_id, dst_id):
    out = []
    for o in ch.get("permission_overwrites", []):
        if o["type"] != 0:
            continue
        new_id = dst_id if o["id"] == src_id else role_map.get(o["id"])
        if new_id:
            out.append({"id": new_id, "type": 0, "allow": o["allow"], "deny": o["deny"]})
    return out


def channel_payload(ch, ctype, parent_id, overwrites):
    p = {
        "name": ch["name"], "type": ctype,
        "permission_overwrites": overwrites,
        "position": ch.get("position", 0),
    }
    if parent_id: p["parent_id"] = parent_id
    if ctype in (0, 5, 15):
        p["topic"]               = ch.get("topic")
        p["nsfw"]                = ch.get("nsfw", False)
        p["rate_limit_per_user"] = ch.get("rate_limit_per_user", 0)
    elif ctype in (2, 13):
        p["bitrate"] = min(ch.get("bitrate") or 64000, 96000)
        if ctype == 2: p["user_limit"] = ch.get("user_limit", 0)
    return p


async def wipe(api, dst_id, errors):
    for ch in await api.call("GET", f"/guilds/{dst_id}/channels"):
        try: await api.call("DELETE", f"/channels/{ch['id']}")
        except RuntimeError as e: errors.append(f"apagar canal {ch['name']}: {e}")
    for r in await api.call("GET", f"/guilds/{dst_id}/roles"):
        if r["id"] == dst_id or r.get("managed"): continue
        try: await api.call("DELETE", f"/guilds/{dst_id}/roles/{r['id']}")
        except RuntimeError as e: errors.append(f"apagar cargo {r['name']}: {e}")


async def clone_roles(api, src_id, dst_id, errors):
    roles    = await api.call("GET", f"/guilds/{src_id}/roles")
    role_map = {}
    for r in roles:
        if r["id"] == src_id:
            try: await api.call("PATCH", f"/guilds/{dst_id}/roles/{dst_id}",
                                json={"permissions": r["permissions"]})
            except RuntimeError as e: errors.append(f"permissões @everyone: {e}")
    ordered = [r for r in sorted(roles, key=lambda r: r["position"])
               if r["id"] != src_id and not r.get("managed")]
    for r in ordered:
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/roles",
                                 json={"name": r["name"], "permissions": r["permissions"],
                                       "color": r["color"], "hoist": r["hoist"],
                                       "mentionable": r["mentionable"]})
            role_map[r["id"]] = new["id"]
        except RuntimeError as e: errors.append(f"criar cargo {r['name']}: {e}")
    if role_map:
        positions = [{"id": role_map[r["id"]], "position": i + 1}
                     for i, r in enumerate(x for x in ordered if x["id"] in role_map)]
        try: await api.call("PATCH", f"/guilds/{dst_id}/roles", json=positions)
        except RuntimeError as e: errors.append(f"ordem cargos: {e}")
    return role_map


async def clone_channels(api, src_id, dst_id, role_map, errors):
    chans  = sorted(await api.call("GET", f"/guilds/{src_id}/channels"),
                    key=lambda c: c.get("position", 0))
    ch_map = {}
    for ch in chans:
        if ch["type"] != 4: continue
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/channels",
                                 json={"name": ch["name"], "type": 4,
                                       "position": ch.get("position", 0),
                                       "permission_overwrites": map_overwrites(ch, role_map, src_id, dst_id)})
            ch_map[ch["id"]] = new["id"]
        except RuntimeError as e: errors.append(f"criar categoria {ch['name']}: {e}")
    for ch in chans:
        if ch["type"] == 4: continue
        parent = ch_map.get(ch.get("parent_id"))
        ow     = map_overwrites(ch, role_map, src_id, dst_id)
        ctype  = ch["type"]
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/channels",
                                 json=channel_payload(ch, ctype, parent, ow))
        except RuntimeError as e:
            if ctype not in FALLBACK_TYPE:
                errors.append(f"criar canal {ch['name']}: {e}"); continue
            try:
                new = await api.call("POST", f"/guilds/{dst_id}/channels",
                                     json=channel_payload(ch, FALLBACK_TYPE[ctype], parent, ow))
                errors.append(f"canal {ch['name']} criado como tipo {FALLBACK_TYPE[ctype]}")
            except RuntimeError as e2:
                errors.append(f"criar canal {ch['name']}: {e2}"); continue
        ch_map[ch["id"]] = new["id"]
    return ch_map


async def clone_settings(api, src_id, dst_id, ch_map, errors):
    g = await api.call("GET", f"/guilds/{src_id}")
    payload = {
        "name": g["name"],
        "verification_level": g["verification_level"],
        "default_message_notifications": g["default_message_notifications"],
        "explicit_content_filter": g["explicit_content_filter"],
        "afk_timeout": g["afk_timeout"],
        "afk_channel_id": ch_map.get(g.get("afk_channel_id")),
        "system_channel_id": ch_map.get(g.get("system_channel_id")),
    }
    if g.get("icon"):
        icon = await api.data_uri(f"{CDN}/icons/{src_id}/{g['icon']}.png?size=1024")
        if icon: payload["icon"] = icon
    try: await api.call("PATCH", f"/guilds/{dst_id}", json=payload)
    except RuntimeError as e: errors.append(f"configurações: {e}")


async def clone_emojis(api, src_id, dst_id, errors, progress, existing=frozenset()):
    emojis = await api.call("GET", f"/guilds/{src_id}/emojis")
    total  = len(emojis)
    done = failures = 0
    for i, e in enumerate(emojis, 1):
        if e["name"] in existing: continue
        if i % 5 == 1: await progress(f"Clonando emojis… {i}/{total}")
        ext = "gif" if e.get("animated") else "png"
        try:   img = await api.data_uri(f"{CDN}/emojis/{e['id']}.{ext}")
        except Exception: img = None
        if not img: continue
        try:
            await api.call("POST", f"/guilds/{dst_id}/emojis",
                           json={"name": e["name"], "image": img}, max_wait=10)
            done += 1
        except RateLimited as ex:
            errors.append(f"emojis: parei em {done}/{total}, {ex}"); return done
        except RuntimeError as ex:
            errors.append(f"emoji {e['name']}: {ex}")
            failures += 1
            if failures >= 3:
                errors.append(f"emojis: parei em {done}/{total} após 3 falhas"); return done
    return done


async def run_clone(token, src_id, dst_id, progress):
    errors = []
    async with Api(token) as api:
        await progress("Limpando o destino…")
        await wipe(api, dst_id, errors)
        await progress("Clonando cargos…")
        role_map = await clone_roles(api, src_id, dst_id, errors)
        await progress("Clonando canais…")
        ch_map = await clone_channels(api, src_id, dst_id, role_map, errors)
        await progress("Aplicando configurações…")
        await clone_settings(api, src_id, dst_id, ch_map, errors)
        await clone_emojis(api, src_id, dst_id, errors, progress)
    return len(role_map), len(ch_map), errors


async def run_emojis(token, src_id, dst_id, progress):
    errors = []
    async with Api(token) as api:
        current  = await api.call("GET", f"/guilds/{dst_id}/emojis")
        existing = {e["name"] for e in current}
        done     = await clone_emojis(api, src_id, dst_id, errors, progress, existing)
    return done, errors

# ══════════════════════════════════════════════════════════════════════════════
# Helpers visuais
# ══════════════════════════════════════════════════════════════════════════════

def read_banner() -> Optional[bytes]:
    try:
        with open(BANNER_PATH, "rb") as f: return f.read()
    except OSError: return None


def with_banner(embed: discord.Embed) -> list:
    data = read_banner()
    if data:
        embed.set_image(url="attachment://banner.png")
        return [discord.File(io.BytesIO(data), filename="banner.png")]
    if BANNER_URL:
        embed.set_image(url=BANNER_URL)
    return []


def _avatar_url() -> Optional[str]:
    return bot.user.display_avatar.url if bot.user else None


def _embed(title: str, desc: str, color: int) -> discord.Embed:
    e = discord.Embed(description=desc, color=color)
    e.set_author(name=title, icon_url=_avatar_url())
    e.set_footer(text="Ghovy Tools")
    return e

# ══════════════════════════════════════════════════════════════════════════════
# TELA 1 — Conta  (AccountView)
# ══════════════════════════════════════════════════════════════════════════════

def account_embed(uid: int) -> discord.Embed:
    saved = load_token(uid)
    if saved:
        desc = (
            f"### ✅  Conta conectada\n\n"
            f"**{saved['name']}**\n\n"
            f"Clique em **Entrar** para abrir as ferramentas,\n"
            f"ou troque / remova a conta abaixo."
        )
        color = C_GREEN
    else:
        desc = (
            "### 🔑  Nenhuma conta conectada\n\n"
            "Adicione o token da sua conta Discord para começar.\n\n"
            "> **Como pegar o token:**\n"
            "> 1. Abra `discord.com` no navegador\n"
            "> 2. Pressione **F12** → aba **Network**\n"
            "> 3. Copie o valor de `Authorization` em qualquer requisição\n"
            "> 4. Cole aqui — sem espaços ou quebras de linha"
        )
        color = C_DARK

    e = discord.Embed(description=desc, color=color)
    e.set_author(name="⚙️  Ghovy Tools — Conta", icon_url=_avatar_url())
    e.set_footer(text="Ghovy Tools  •  Apenas você vê esta mensagem")
    return e


class AccountView(discord.ui.View):
    def __init__(self, uid: int):
        super().__init__(timeout=300)
        self._uid = uid
        saved = load_token(uid)
        # se já tiver conta: "Trocar" em vez de "Adicionar"
        if saved:
            self.children[0].label = "🔄  Trocar Conta"
            self.children[0].style = discord.ButtonStyle.secondary

    @discord.ui.button(label="➕  Adicionar Conta",
                       style=discord.ButtonStyle.success, row=0)
    async def add_account(self, interaction: discord.Interaction, _btn):
        await interaction.response.send_modal(AddAccountModal(self._uid))

    @discord.ui.button(label="🗑️  Remover Conta",
                       style=discord.ButtonStyle.danger, row=1)
    async def remove_account(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        delete_token(uid)
        sessions.pop(uid, None)
        await interaction.response.edit_message(
            embed=account_embed(uid), view=AccountView(uid), attachments=[])

    @discord.ui.button(label="🛠️  Entrar nas Ferramentas",
                       style=discord.ButtonStyle.primary, row=2)
    async def open_tools(self, interaction: discord.Interaction, _btn):
        uid   = interaction.user.id
        saved = load_token(uid)
        if not saved:
            return await interaction.response.send_message(
                "❌ Adicione uma conta primeiro.", ephemeral=True)
        s = sessions.setdefault(uid, {})
        s.update({"token": saved["token"], "uid": uid, "name": saved["name"]})
        h_embed = hub_embed(interaction)
        await interaction.response.edit_message(
            embed=h_embed, view=HubView(interaction), attachments=with_banner(h_embed))

# ══════════════════════════════════════════════════════════════════════════════
# Modal — adicionar conta
# ══════════════════════════════════════════════════════════════════════════════

class AddAccountModal(discord.ui.Modal, title="✦ Adicionar Conta Discord"):
    token_input = discord.ui.TextInput(
        label="Token da conta Discord",
        placeholder="Cole seu token aqui…",
        max_length=200,
        style=discord.TextStyle.short,
    )

    def __init__(self, uid: int):
        super().__init__()
        self._uid = uid

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tk = self.token_input.value.strip().strip('"')

        # valida o token
        try:
            async with Api(tk) as api:
                me = await api.call("GET", "/users/@me")
        except Exception:
            return await interaction.followup.send(
                "❌ **Token inválido.**\n\n"
                "Verifique se copiou o token corretamente:\n"
                "• Abra o Discord no **navegador** (discord.com)\n"
                "• Pressione **F12** → aba **Network**\n"
                "• Procure por `Authorization` em qualquer requisição\n"
                "• Cole o valor **sem espaços ou quebras de linha**",
                ephemeral=True,
            )

        uid  = interaction.user.id
        name = me.get("global_name") or me.get("username", "?")
        save_token(uid, tk, name)
        s = sessions.setdefault(uid, {})
        s.update({"token": tk, "uid": uid, "name": name})

        # atualiza a mensagem original e abre o hub direto
        h_embed = hub_embed(interaction)
        await interaction.edit_original_response(
            embed=h_embed, view=HubView(interaction), attachments=with_banner(h_embed))

# ══════════════════════════════════════════════════════════════════════════════
# TELA 2 — Hub central  (HubView)
# ══════════════════════════════════════════════════════════════════════════════

def hub_embed(interaction: discord.Interaction) -> discord.Embed:
    uid  = interaction.user.id
    s    = sessions.get(uid) or {}
    name = s.get("name", "?")
    prem = is_premium(interaction.user)

    crown = "👑  Premium **ATIVO** ✅" if prem else "👑  Premium — desbloquear"

    desc = (
        f"### 🛠️  Bem-vindo, **{name}**!\n\n"
        "Escolha uma ferramenta abaixo para começar.\n\n"
        f"{'─' * 32}\n"
        f"📋  **Cloner**  —  Clone servidores inteiros\n"
        f"😀  **Emojis**  —  Copie emojis entre servidores\n"
        f"🏠  **HypeSquad**  —  Troque sua casa HypeSquad\n"
        f"🎯  **Quests**  —  Complete quests automaticamente\n"
        f"⏱️  **Playtime**  —  Forje horas de jogo\n"
        f"🎮  **Activity**  —  Alterne status de jogo\n"
        f"{crown}\n"
        f"{'─' * 32}"
    )

    e = discord.Embed(description=desc, color=C_GOLD if prem else C_PURPLE)
    e.set_author(name="Ghovy Tools", icon_url=_avatar_url())
    e.set_footer(text=f"Conta: {name}  •  Ghovy Tools")
    return e


class HubView(discord.ui.View):
    """
    Hub com botões bonitos — sem a linha colorida lateral.
    Discord tem limite de 5 rows × 5 botões = 25 componentes.
    Layout: 2 botões por row, último row com 1 (Voltar à conta).
    """
    def __init__(self, interaction: discord.Interaction):
        super().__init__(timeout=1800)
        self._prem = is_premium(interaction.user)

    # ── Row 0 ─────────────────────────────────────────────────────────────────
    @discord.ui.button(label="📋  Cloner", style=discord.ButtonStyle.primary, row=0)
    async def cloner_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "cloner")

    @discord.ui.button(label="😀  Emojis", style=discord.ButtonStyle.primary, row=0)
    async def emojis_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "emojis")

    # ── Row 1 ─────────────────────────────────────────────────────────────────
    @discord.ui.button(label="🏠  HypeSquad", style=discord.ButtonStyle.secondary, row=1)
    async def hype_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "hype")

    @discord.ui.button(label="🎯  Quests", style=discord.ButtonStyle.secondary, row=1)
    async def quests_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "quest")

    # ── Row 2 ─────────────────────────────────────────────────────────────────
    @discord.ui.button(label="⏱️  Playtime", style=discord.ButtonStyle.secondary, row=2)
    async def playtime_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "playtime")

    @discord.ui.button(label="🎮  Activity", style=discord.ButtonStyle.secondary, row=2)
    async def activity_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "activity")

    # ── Row 3 ─────────────────────────────────────────────────────────────────
    @discord.ui.button(label="👑  Premium", style=discord.ButtonStyle.success, row=3)
    async def premium_btn(self, interaction: discord.Interaction, _btn):
        if self._prem:
            return await interaction.response.send_message(
                "✅ Você já é **Premium**! Aproveite as funções exclusivas.",
                ephemeral=True,
            )
        await open_subpanel(interaction, "premium")

    # ── Row 4 ─────────────────────────────────────────────────────────────────
    @discord.ui.button(label="← Trocar Conta", style=discord.ButtonStyle.danger, row=4)
    async def back_btn(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        await interaction.response.edit_message(
            embed=account_embed(uid), view=AccountView(uid), attachments=[])

# ══════════════════════════════════════════════════════════════════════════════
# Roteador de sub-painéis
# ══════════════════════════════════════════════════════════════════════════════

async def open_subpanel(interaction: discord.Interaction, kind: str):
    uid = interaction.user.id
    s   = sessions.get(uid)
    if not s:
        return await interaction.response.send_message(
            "❌ Sessão expirada. Clique em **Ferramentas** de novo.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)

    if kind == "quest":
        try:
            ql = await list_quests(s["token"])
            quest_lists[uid] = ql
        except Exception:
            quest_lists.setdefault(uid, [])

    try:
        embed, view, files = await build_subpanel(kind, s, interaction)
    except RuntimeError as e:
        return await interaction.followup.send(f"❌ Erro: {e}", ephemeral=True)
    await interaction.followup.send(embed=embed, view=view, files=files, ephemeral=True)


async def build_subpanel(kind: str, s: dict, interaction: discord.Interaction):
    if kind == "cloner":
        e = clone_panel_embed(s)
        return e, PanelView(), with_banner(e)
    if kind == "emojis":
        e = emoji_panel_embed(s)
        return e, EmojiView(), with_banner(e)
    if kind == "hype":
        async with Api(s["token"]) as api:
            me = await api.call("GET", "/users/@me")
        e = hype_panel_embed(me)
        return e, HypeView(), with_banner(e)
    if kind == "quest":
        ql = quest_lists.get(s.get("uid"), [])
        e  = quest_list_embed(s, ql)
        return e, QuestView(s, ql, interaction), with_banner(e)
    if kind == "playtime":
        e = playtime_embed(s)
        return e, PlaytimeView(s) if PlaytimeSpoofer else _no_spoofer_view(), with_banner(e)
    if kind == "activity":
        e = activity_embed(s)
        return e, ActivityView(s) if ActivitySpoofer else _no_spoofer_view(), with_banner(e)
    if kind == "premium":
        e = premium_embed(interaction)
        return e, PremiumView(), with_banner(e)
    raise RuntimeError(f"painel desconhecido: {kind}")


def _no_spoofer_view():
    v = discord.ui.View(timeout=60)
    return v

# ══════════════════════════════════════════════════════════════════════════════
# Embeds dos sub-painéis
# ══════════════════════════════════════════════════════════════════════════════

def clone_panel_embed(s: dict) -> discord.Embed:
    src = f"**{s['src_name']}** (`{s['src']}`)" if s.get("src") else "❌ não definido"
    dst = f"**{s['dst_name']}** (`{s['dst']}`)" if s.get("dst") else "❌ não definido"
    desc = (
        f"### 📋  Cloner de Servidor\n\n"
        f"**Conta:** {s.get('name','?')}\n\n"
        f"📤 **Origem:** {src}\n"
        f"📥 **Destino:** {dst}\n\n"
        f"> ⚠️  O destino será **apagado** antes de clonar.\n"
        f"> Canais, cargos e visual são copiados."
    )
    return _embed("Cloner de Servidor", desc, C_PURPLE)


def emoji_panel_embed(s: dict) -> discord.Embed:
    src = f"**{s['src_name']}** (`{s['src']}`)" if s.get("src") else "❌ não definido"
    dst = f"**{s['dst_name']}** (`{s['dst']}`)" if s.get("dst") else "❌ não definido"
    desc = (
        f"### 😀  Cloner de Emojis\n\n"
        f"**Conta:** {s.get('name','?')}\n\n"
        f"📤 **Origem:** {src}\n"
        f"📥 **Destino:** {dst}\n\n"
        f"> Pula emojis com nomes que já existem no destino.\n"
        f"> Respeita o limite de slots do servidor."
    )
    return _embed("Cloner de Emojis", desc, C_PURPLE)


def hype_panel_embed(me: dict) -> discord.Embed:
    flags = me.get("public_flags", 0)
    hid   = next((h for h, (_, _, bit) in HOUSES.items() if flags & bit), None)
    hname = HOUSES[hid][0] if hid else "Nenhuma"
    color = HOUSES[hid][1] if hid else C_PURPLE
    desc = (
        f"### 🏠  HypeSquad\n\n"
        f"**Conta:** {me.get('username','?')}\n"
        f"**Casa atual:** {hname}\n\n"
        f"Escolha uma casa abaixo ou remova a atual."
    )
    return _embed("HypeSquad", desc, color)


def quest_list_embed(s: dict, quest_list: list) -> discord.Embed:
    uid = s.get("uid")
    q   = quests.get(uid)
    pct = int(q.progress * 100) if q else 0

    if q and q.active:
        qt    = _quest_type(q.quest)
        icon  = _QTYPE_ICON.get(qt, "🎯")
        tname = _QTYPE_LABEL.get(qt, qt)
        status_line = (
            f"🟢 **Em execução:** {icon} {q.label} `{tname}`\n"
            f"📊 {q.status} — **{pct}%**"
        )
    elif q and q.error:
        status_line = f"🔴 **Erro:** {q.error[:80]}"
    elif q:
        qt   = _quest_type(q.quest)
        icon = _QTYPE_ICON.get(qt, "🎯")
        status_line = f"⚪ **Última:** {icon} {q.label} — {q.status}"
    else:
        status_line = "⚪ Nenhuma quest em andamento"

    desc = f"### 🎯  Auto Quest\n\n**Conta:** {s.get('name','?')}\n{status_line}\n\n"

    if quest_list:
        desc += f"**{len(quest_list)} quest(s) disponível(eis):**\n"
        for qd in quest_list[:4]:
            us      = qd.get("user_status") or qd.get("userStatus") or {}
            enrolled = us.get("enrolled_at") or us.get("enrolledAt")
            tag     = "✅ aceita" if enrolled else "🔵 disponível"
            qt      = _quest_type(qd)
            icon    = _QTYPE_ICON.get(qt, "🎯")
            tname   = _QTYPE_LABEL.get(qt, qt)
            desc   += f"{icon} **{_quest_label(qd)[:40]}** `{tname}` — {tag}\n"
        desc += "\nClique em uma quest abaixo para iniciar."
    else:
        desc += "**Nenhuma quest disponível no momento.**"

    return _embed("Auto Quest", desc, C_GREEN if (q and q.active) else C_PURPLE)


def playtime_embed(s: dict) -> discord.Embed:
    uid = s.get("uid")
    sp  = playtime.get(uid) if PlaytimeSpoofer else None
    if sp and sp.active:
        pct  = int(sp.progress * 100)
        body = f"🟢 **Rodando:** {sp.status}\n📊 **{pct}%** — {sp.forged}/{sp.total} jogos · {sp.logged_hours:.0f}h"
    elif sp:
        body = f"⚪ Último: {sp.status}"
    elif not PlaytimeSpoofer:
        body = "⚠️ Módulo spoofer não carregado."
    else:
        body = "⚪ Parado"
    desc = (
        f"### ⏱️  Playtime Spoofer\n\n"
        f"**Conta:** {s.get('name','?')}\n"
        f"{body}\n\n"
        f"Forja horas de jogo retroativamente via analytics Discord."
    )
    return _embed("Playtime Spoofer", desc, C_GREEN if (sp and sp.active) else C_PURPLE)


def activity_embed(s: dict) -> discord.Embed:
    uid = s.get("uid")
    sp  = activity.get(uid) if ActivitySpoofer else None
    if sp and sp.active:
        body = f"🟢 **Rodando:** {sp.status}\n🔄 **{sp.count}** trocas realizadas"
    elif sp:
        body = f"⚪ {sp.status}"
    elif not ActivitySpoofer:
        body = "⚠️ Módulo spoofer não carregado."
    else:
        body = "⚪ Parado"
    desc = (
        f"### 🎮  Activity Spoofer\n\n"
        f"**Conta:** {s.get('name','?')}\n"
        f"{body}\n\n"
        f"Alterna o status 'jogando X' do seu perfil a cada ~1 minuto."
    )
    return _embed("Activity Spoofer", desc, C_GREEN if (sp and sp.active) else C_PURPLE)


def premium_embed(interaction: discord.Interaction) -> discord.Embed:
    desc = (
        "### 👑  Premium — Ghovy Tools\n\n"
        "Desbloqueie funções exclusivas:\n\n"
        "‣ 🤖 **Auto Quest Automático** — bot completa quests sozinho, sem você clicar\n"
        "‣ 🌀 **Cloner Avançado** — mais opções de clone e emojis\n"
        "‣ ⚡ **Execução prioritária** — sem filas\n"
        "‣ 🛡️ **Suporte exclusivo** — atendimento direto\n\n"
        "Clique em **Abrir Ticket** abaixo para falar com o dono.\n"
        "Após confirmação, o cargo **VIP** será entregue."
    )
    return _embed("👑  Premium", desc, C_GOLD)

# ══════════════════════════════════════════════════════════════════════════════
# Modais
# ══════════════════════════════════════════════════════════════════════════════

class IdModal(discord.ui.Modal):
    sid = discord.ui.TextInput(label="ID do servidor", max_length=25)

    def __init__(self, key: str, kind: str = "cloner"):
        super().__init__(title="Servidor de origem" if key == "src" else "Servidor de destino")
        self.key  = key
        self.kind = kind

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        s = sessions.get(interaction.user.id)
        if not s:
            return await interaction.followup.send("Sessão expirada.", ephemeral=True)
        sid = self.sid.value.strip()
        if not sid.isdigit():
            return await interaction.followup.send("ID inválido.", ephemeral=True)
        try:
            async with Api(s["token"]) as api:
                g = await api.call("GET", f"/guilds/{sid}")
        except RuntimeError as e:
            return await interaction.followup.send(f"Não consegui acessar: {e}", ephemeral=True)
        s[self.key]           = sid
        s[self.key + "_name"] = g["name"]
        if self.kind == "emojis":
            embed = emoji_panel_embed(s)
            view  = EmojiView()
        else:
            embed = clone_panel_embed(s)
            view  = PanelView()
        files = with_banner(embed)
        await interaction.edit_original_response(embed=embed, view=view, attachments=files)

# ══════════════════════════════════════════════════════════════════════════════
# Views dos sub-painéis
# ══════════════════════════════════════════════════════════════════════════════

# ── Cloner ───────────────────────────────────────────────────────────────────

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="📤  Origem",      style=discord.ButtonStyle.secondary, row=0)
    async def origem(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("src"))

    @discord.ui.button(label="📥  Destino",     style=discord.ButtonStyle.secondary, row=0)
    async def destino(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("dst"))

    @discord.ui.button(label="🚀  Clonar Tudo", style=discord.ButtonStyle.danger,    row=1)
    async def clonar(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s or not s.get("token"):
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        if not s.get("src") or not s.get("dst"):
            return await interaction.response.send_message("Defina origem e destino primeiro.", ephemeral=True)
        if s["src"] == s["dst"]:
            return await interaction.response.send_message("Origem e destino são iguais.", ephemeral=True)
        if uid in running:
            return await interaction.response.send_message("Já tem um clone em andamento.", ephemeral=True)
        running.add(uid)
        await interaction.response.defer(ephemeral=True)
        msg = await interaction.followup.send("🚀 Clonando…", ephemeral=True, wait=True)

        async def progress(text):
            try: await msg.edit(content=text)
            except discord.HTTPException: pass

        try:
            roles, chans, errors = await asyncio.wait_for(
                run_clone(s["token"], s["src"], s["dst"], progress), timeout=1800)
            text = f"✅ Clone concluído: **{roles}** cargos · **{chans}** canais."
            if errors: text += f"\n⚠️ {len(errors)} avisos:\n" + "\n".join(errors[:8])
        except asyncio.TimeoutError:
            text = "⏱️ Timeout após 30 min."
        except Exception as e:
            text = f"❌ Erro: {e}"
        finally:
            running.discard(uid)
        await progress(text[:1900])


# ── Emojis ────────────────────────────────────────────────────────────────────

class EmojiView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="📤  Origem",         style=discord.ButtonStyle.secondary, row=0)
    async def origem(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("src", "emojis"))

    @discord.ui.button(label="📥  Destino",        style=discord.ButtonStyle.secondary, row=0)
    async def destino(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("dst", "emojis"))

    @discord.ui.button(label="✨  Copiar Emojis", style=discord.ButtonStyle.primary,   row=1)
    async def copiar(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s or not s.get("src") or not s.get("dst"):
            return await interaction.response.send_message("Defina origem e destino primeiro.", ephemeral=True)
        if uid in running:
            return await interaction.response.send_message("Já em andamento.", ephemeral=True)
        running.add(uid)
        await interaction.response.defer(ephemeral=True)
        msg = await interaction.followup.send("😀 Copiando emojis…", ephemeral=True, wait=True)

        async def progress(text):
            try: await msg.edit(content=text)
            except discord.HTTPException: pass

        try:
            done, errors = await asyncio.wait_for(
                run_emojis(s["token"], s["src"], s["dst"], progress), timeout=1800)
            text = f"✅ **{done}** emojis copiados."
            if errors: text += f"\n⚠️ {len(errors)} avisos:\n" + "\n".join(errors[:8])
        except asyncio.TimeoutError:
            text = "⏱️ Timeout após 30 min."
        except Exception as e:
            text = f"❌ Erro: {e}"
        finally:
            running.discard(uid)
        await progress(text[:1900])


# ── HypeSquad ─────────────────────────────────────────────────────────────────

class HypeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=1800)

    async def _apply(self, interaction: discord.Interaction, house):
        s = sessions.get(interaction.user.id)
        if not s:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.defer()
        try:
            async with Api(s["token"]) as api:
                if house:
                    await api.call("POST", "/hypesquad/online", json={"house_id": house})
                else:
                    await api.call("DELETE", "/hypesquad/online")
                me = await api.call("GET", "/users/@me")
        except RuntimeError as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        embed = hype_panel_embed(me)
        files = with_banner(embed)
        await interaction.edit_original_response(embed=embed, view=HypeView(), attachments=files)

    @discord.ui.button(label="🛡️  Bravery",    style=discord.ButtonStyle.primary,   row=0)
    async def bravery(self, i, _): await self._apply(i, 1)

    @discord.ui.button(label="🔥  Brilliance", style=discord.ButtonStyle.danger,    row=0)
    async def brilliance(self, i, _): await self._apply(i, 2)

    @discord.ui.button(label="⚖️  Balance",    style=discord.ButtonStyle.success,   row=1)
    async def balance(self, i, _): await self._apply(i, 3)

    @discord.ui.button(label="🗑️  Remover",    style=discord.ButtonStyle.secondary, row=1)
    async def remove(self, i, _): await self._apply(i, None)


# ── Quest ─────────────────────────────────────────────────────────────────────

class QuestView(discord.ui.View):
    def __init__(self, s: dict, quest_list: list, interaction: discord.Interaction):
        super().__init__(timeout=1800)
        self._s   = s
        self._ql  = quest_list
        self._prem = is_premium(interaction.user)

        # select dinâmico com as quests disponíveis
        opts = []
        for i, q in enumerate(quest_list[:23]):
            qt    = _quest_type(q)
            icon  = _QTYPE_ICON.get(qt, "🎯")
            label = f"{icon}  {_quest_label(q)[:40]}"
            opts.append(discord.SelectOption(label=label, value=str(i)))
        if opts:
            sel = discord.ui.Select(
                placeholder="Selecione uma quest para iniciar…",
                options=opts, row=0,
            )
            sel.callback = self._on_select
            self.add_item(sel)

    async def _reload(self, interaction: discord.Interaction):
        s  = self._s
        ql = self._ql
        embed = quest_list_embed(s, ql)
        files = with_banner(embed)
        try:
            await interaction.edit_original_response(
                embed=embed, view=QuestView(s, ql, interaction), attachments=files)
        except Exception:
            pass

    async def _on_select(self, interaction: discord.Interaction):
        idx = int(interaction.data["values"][0])
        q   = self._ql[idx]
        uid = interaction.user.id
        s   = self._s

        cur = quests.get(uid)
        if cur and cur.active:
            return await interaction.response.send_message(
                "❌ Já tem uma quest rodando. Pare-a antes de iniciar outra.", ephemeral=True)

        session = QuestSession(s["token"], q)
        quests[uid] = session
        session.start()
        await interaction.response.defer()
        await self._reload(interaction)

    @discord.ui.button(label="⏹️  Parar",     style=discord.ButtonStyle.danger,     row=1)
    async def stop_btn(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        q   = quests.get(uid)
        if q: q.stop()
        await interaction.response.defer()
        await self._reload(interaction)

    @discord.ui.button(label="🔄  Atualizar", style=discord.ButtonStyle.secondary,  row=1)
    async def refresh_btn(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = self._s
        try:
            ql = await list_quests(s["token"])
            quest_lists[uid] = ql
            self._ql = ql
        except Exception:
            pass
        await interaction.response.defer()
        await self._reload(interaction)

    # ── Quest automático (Premium) ─────────────────────────────────────────────
    @discord.ui.button(label="🤖  Auto Quest  [Premium]", style=discord.ButtonStyle.success, row=2)
    async def auto_btn(self, interaction: discord.Interaction, _btn):
        if not self._prem:
            return await interaction.response.send_message(
                "👑 Função exclusiva **Premium**.\nClique em **Premium** no hub para assinar.",
                ephemeral=True)
        uid = interaction.user.id
        s   = self._s
        if uid in auto_quest:
            # desligar
            task = auto_quest.pop(uid)
            task.cancel()
            q = quests.get(uid)
            if q: q.stop()
            return await interaction.response.send_message(
                "⏹️ **Auto Quest desativado.**", ephemeral=True)
        # ligar
        task = asyncio.create_task(_auto_quest_loop(uid, s["token"]), name=f"aq-{uid}")
        auto_quest[uid] = task
        await interaction.response.send_message(
            "🤖 **Auto Quest ativado!** Completando quests automaticamente.", ephemeral=True)


# ── Playtime ─────────────────────────────────────────────────────────────────

class PlaytimeView(discord.ui.View):
    def __init__(self, s: dict):
        super().__init__(timeout=1800)
        self._s = s

    async def _reload(self, interaction: discord.Interaction):
        s = sessions.get(interaction.user.id) or self._s
        e = playtime_embed(s)
        f = with_banner(e)
        await interaction.edit_original_response(embed=e, view=PlaytimeView(s), attachments=f)

    @discord.ui.button(label="🚀  2 000h · 100 jogos", style=discord.ButtonStyle.success,   row=0)
    async def start_sm(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s: return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        if (sp := playtime.get(uid)) and sp.active:
            return await interaction.response.send_message("Já está rodando.", ephemeral=True)
        await interaction.response.defer()
        sp = PlaytimeSpoofer(s["token"], total_hours=2000, titles=100)
        playtime[uid] = sp
        sp.start()
        await self._reload(interaction)

    @discord.ui.button(label="⚡  5 000h · 200 jogos", style=discord.ButtonStyle.primary,   row=0)
    async def start_lg(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s: return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        if (sp := playtime.get(uid)) and sp.active:
            return await interaction.response.send_message("Já está rodando.", ephemeral=True)
        await interaction.response.defer()
        sp = PlaytimeSpoofer(s["token"], total_hours=5000, titles=200)
        playtime[uid] = sp
        sp.start()
        await self._reload(interaction)

    @discord.ui.button(label="⏹️  Parar",     style=discord.ButtonStyle.danger,     row=1)
    async def stop(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        if sp := playtime.pop(interaction.user.id, None):
            sp.stop()
        await self._reload(interaction)

    @discord.ui.button(label="🔄  Atualizar", style=discord.ButtonStyle.secondary,  row=1)
    async def refresh(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        await self._reload(interaction)


# ── Activity ─────────────────────────────────────────────────────────────────

class ActivityView(discord.ui.View):
    def __init__(self, s: dict):
        super().__init__(timeout=1800)
        self._s = s

    async def _reload(self, interaction: discord.Interaction):
        s = sessions.get(interaction.user.id) or self._s
        e = activity_embed(s)
        f = with_banner(e)
        await interaction.edit_original_response(embed=e, view=ActivityView(s), attachments=f)

    @discord.ui.button(label="🎮  Iniciar  (troca a cada 1 min)", style=discord.ButtonStyle.success, row=0)
    async def start(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s: return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        if (sp := activity.get(uid)) and sp.active:
            return await interaction.response.send_message("Já está rodando.", ephemeral=True)
        await interaction.response.defer()
        sp = ActivitySpoofer(s["token"], interval_s=61)
        activity[uid] = sp
        sp.start()
        await self._reload(interaction)

    @discord.ui.button(label="⏹️  Parar",     style=discord.ButtonStyle.danger,    row=0)
    async def stop(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        if sp := activity.pop(interaction.user.id, None):
            sp.stop()
        await self._reload(interaction)

    @discord.ui.button(label="🔄  Atualizar", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        await self._reload(interaction)


# ── Premium ───────────────────────────────────────────────────────────────────

class PremiumView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="🎫  Abrir Ticket de Compra", style=discord.ButtonStyle.success, row=0)
    async def open_ticket(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer(ephemeral=True)
        channel = interaction.guild.get_channel(PREMIUM_CHANNEL_ID) if PREMIUM_CHANNEL_ID else None
        user    = interaction.user

        if channel and isinstance(channel, discord.TextChannel):
            try:
                thread = await channel.create_thread(
                    name=f"premium-{user.name}",
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                )
                await thread.add_user(user)
                await thread.send(
                    f"👋 Olá {user.mention}!\n\n"
                    f"Você abriu um ticket para comprar o **👑 Premium** do Ghovy Tools.\n"
                    f"O dono entrará em contato em breve.\n\n"
                    f"**Vantagens do Premium:**\n"
                    f"‣ 🤖 Auto Quest Automático\n"
                    f"‣ 🌀 Cloner Avançado\n"
                    f"‣ ⚡ Execução prioritária\n"
                    f"‣ 🛡️ Suporte exclusivo"
                )
                return await interaction.followup.send(
                    f"✅ Ticket criado! Acesse: {thread.mention}", ephemeral=True)
            except Exception:
                pass

        # fallback: DM para o dono do bot
        try:
            app   = await bot.application_info()
            owner = app.owner
            await owner.send(
                f"🎫 **Novo interesse em Premium!**\n"
                f"Usuário: {user} (`{user.id}`)\n"
                f"Servidor: {interaction.guild} (`{interaction.guild_id}`)"
            )
            await interaction.followup.send(
                "✅ Sua solicitação foi enviada! O dono entrará em contato em breve.",
                ephemeral=True,
            )
        except Exception:
            await interaction.followup.send(
                "⚠️ Configure o canal com `/config_premium` ou entre em contato com o dono.",
                ephemeral=True,
            )

# ══════════════════════════════════════════════════════════════════════════════
# Auto Quest loop (Premium)
# ══════════════════════════════════════════════════════════════════════════════

async def _auto_quest_loop(uid: int, token: str):
    while True:
        try:
            ql = await list_quests(token)
            quest_lists[uid] = ql
            for q in ql:
                us = q.get("user_status") or q.get("userStatus") or {}
                if us.get("completed_at") or us.get("completedAt"):
                    continue
                cur = quests.get(uid)
                if cur and cur.active:
                    await asyncio.sleep(10)
                    continue
                s = sessions.get(uid)
                if not s:
                    return
                session = QuestSession(token, q)
                quests[uid] = session
                session.start()
                while session.active:
                    await asyncio.sleep(5)
            await asyncio.sleep(600)
        except asyncio.CancelledError:
            return
        except Exception:
            await asyncio.sleep(60)

# ══════════════════════════════════════════════════════════════════════════════
# Bot + Comandos
# ══════════════════════════════════════════════════════════════════════════════

class GhovyBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()

    async def on_ready(self):
        print(f"Online como {self.user} ({self.user.id})", flush=True)
        await self.change_presence(activity=discord.Game(name="Ghovy Tools 🛠️"))


bot = GhovyBot()


# ── /ferramentas ──────────────────────────────────────────────────────────────

@bot.tree.command(name="ferramentas", description="Abre o painel de ferramentas Ghovy")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def ferramentas(interaction: discord.Interaction):
    uid   = interaction.user.id
    embed = account_embed(uid)
    files = with_banner(embed)
    await interaction.response.send_message(
        embed=embed, view=AccountView(uid), files=files, ephemeral=True)


# ── /painel — publica botão público ──────────────────────────────────────────

@bot.tree.command(name="painel", description="Publica o painel público de entrada do bot")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def painel(interaction: discord.Interaction):
    desc = (
        "### 🛠️  Ghovy Tools\n\n"
        "Personalize seu perfil, gerencie servidores e "
        "complete quests — tudo em um só lugar.\n\n"
        "**Como começar:**\n"
        "1. Clique em **Ferramentas** abaixo\n"
        "2. Adicione sua conta Discord\n"
        "3. Escolha a ferramenta que quer usar"
    )
    embed = discord.Embed(description=desc, color=C_PURPLE)
    embed.set_author(name="Ghovy Tools", icon_url=_avatar_url())
    embed.set_footer(text="Ghovy Tools")
    files = with_banner(embed)

    view = discord.ui.View(timeout=None)
    btn  = discord.ui.Button(
        label="🛠️  Ferramentas", style=discord.ButtonStyle.primary,
        custom_id="ghovy:open_tools",
    )

    async def _open(inter: discord.Interaction):
        uid   = inter.user.id
        emb   = account_embed(uid)
        fils  = with_banner(emb)
        await inter.response.send_message(
            embed=emb, view=AccountView(uid), files=fils, ephemeral=True)

    btn.callback = _open
    view.add_item(btn)
    await interaction.response.send_message(embed=embed, view=view, files=files)


# ── /banner ───────────────────────────────────────────────────────────────────

@bot.tree.command(name="banner", description="Define ou remove o banner dos painéis")
@app_commands.describe(imagem="Imagem do banner (vazio para remover)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def banner_cmd(interaction: discord.Interaction,
                     imagem: Optional[discord.Attachment] = None):
    if imagem is None:
        try: os.remove(BANNER_PATH)
        except OSError: pass
        return await interaction.response.send_message("🗑️ Banner removido.", ephemeral=True)
    if not (imagem.content_type or "").startswith("image/"):
        return await interaction.response.send_message("Envie uma imagem.", ephemeral=True)
    if imagem.size > 8 * 1024 * 1024:
        return await interaction.response.send_message("Imagem grande demais (máx 8 MB).", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    with open(BANNER_PATH, "wb") as f:
        f.write(await imagem.read())
    await interaction.followup.send("✅ Banner salvo! Use `/painel` para publicar.", ephemeral=True)


# ── /config_premium ───────────────────────────────────────────────────────────

@bot.tree.command(name="config_premium",
                  description="Configura canal de ticket Premium e cargo VIP")
@app_commands.describe(canal="Canal onde os tickets serão criados",
                       cargo="Cargo que representa o Premium")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def config_premium(interaction: discord.Interaction,
                         canal: discord.TextChannel,
                         cargo: discord.Role):
    global VIP_ROLE_ID, PREMIUM_CHANNEL_ID
    VIP_ROLE_ID        = cargo.id
    PREMIUM_CHANNEL_ID = canal.id
    await interaction.response.send_message(
        f"✅ Configurado!\n"
        f"**Canal de ticket:** {canal.mention}\n"
        f"**Cargo VIP:** {cargo.mention}",
        ephemeral=True,
    )


# ── /debug_quests ─────────────────────────────────────────────────────────────

@bot.tree.command(name="debug_quests", description="[DEBUG] Diagnóstico completo de quests")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def debug_quests(interaction: discord.Interaction):
    s = sessions.get(interaction.user.id)
    if not s or not s.get("token"):
        return await interaction.response.send_message(
            "Nenhum token configurado. Abra `/ferramentas` primeiro.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)

    from quest import _headers as _qh, API_BASE as _QAPI, _is_available, _task_config

    token = s["token"]
    msgs  = []

    async with aiohttp.ClientSession(headers=_qh(token)) as sess:
        async with sess.get(f"{_QAPI}/quests/@me") as r:
            msgs.append(f"**HTTP {r.status}** — /quests/@me")
            if r.status != 200:
                msgs.append(await r.text())
                return await interaction.followup.send("\n".join(msgs), ephemeral=True)
            data = await r.json(content_type=None)

    all_q = (data.get("quests") or []) + (data.get("excluded_quests") or []) \
            if isinstance(data, dict) else (data or [])
    msgs.append(f"**Total:** {len(all_q)}")

    for q in all_q:
        cfg   = q.get("config") or {}
        us    = q.get("user_status") or q.get("userStatus") or {}
        name  = (cfg.get("messages") or {}).get("quest_name") or q.get("id")
        exp   = cfg.get("expires_at") or "sem data"
        comp  = us.get("completed_at") or ""
        enr   = us.get("enrolled_at") or ""
        tc    = _task_config(q)
        tasks = list((tc.get("tasks") or {}).keys())
        avail = _is_available(q)
        msgs.append(
            f"\n**{name}**\n"
            f"> expires: `{exp}`  completed: `{comp or 'não'}`  enrolled: `{enr or 'não'}`\n"
            f"> tasks: `{tasks}`  disponível: `{avail}`\n"
            f"> userStatus: `{json.dumps(us)[:150]}`"
        )

    out    = "\n".join(msgs)
    chunks = [out[i:i+1900] for i in range(0, len(out), 1900)]
    for chunk in chunks[:4]:
        await interaction.followup.send(chunk, ephemeral=True)


if __name__ == "__main__":
    bot.run(BOT_TOKEN)
