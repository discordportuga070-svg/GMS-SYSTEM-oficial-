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
from spoofer import PlaytimeSpoofer, ActivitySpoofer

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BOT_TOKEN = os.environ.get("DISCORD_TOKEN")
if not BOT_TOKEN:
    sys.exit("Variável de ambiente DISCORD_TOKEN não definida.")

DATA_DIR    = os.environ.get("DATA_DIR", "data")
BANNER_URL  = os.environ.get("BANNER_URL")
BANNER_PATH = os.path.join(DATA_DIR, "banner.png")
# ID do cargo VIP que será dado a quem comprar Premium
VIP_ROLE_ID = int(os.environ.get("VIP_ROLE_ID", "0"))
# ID do canal onde abrir ticket de Premium
PREMIUM_CHANNEL_ID = int(os.environ.get("PREMIUM_CHANNEL_ID", "0"))
os.makedirs(DATA_DIR, exist_ok=True)

API = "https://discord.com/api/v10"
CDN = "https://cdn.discordapp.com"
UA  = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
FALLBACK_TYPE = {5: 0, 15: 0, 13: 2}

# Paleta
C_PURPLE  = 0x7C3AED   # roxo principal
C_GOLD    = 0xF59E0B   # dourado Premium
C_GREEN   = 0x10B981   # sucesso
C_RED     = 0xEF4444   # erro/perigo
C_DARK    = 0x1E1E2E   # fundo escuro

HOUSES = {
    1: ("Bravery",    0x9C84EF, 1 << 6),
    2: ("Brilliance", 0xF47B67, 1 << 7),
    3: ("Balance",    0x45DDC0, 1 << 8),
}

sessions    = {}   # {user_id: dict}
running     = set()
quests      = {}   # {user_id: QuestSession}
quest_lists = {}   # {user_id: list[dict]}
playtime    = {}   # {user_id: PlaytimeSpoofer}
activity    = {}   # {user_id: ActivitySpoofer}
auto_quest  = {}   # {user_id: asyncio.Task}  — modo automático Premium


# ══════════════════════════════════════════════════════════════════════════════
# Persistência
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


def is_premium(member: discord.Member) -> bool:
    if not VIP_ROLE_ID:
        return False
    return any(r.id == VIP_ROLE_ID for r in member.roles)


# ══════════════════════════════════════════════════════════════════════════════
# API wrapper
# ══════════════════════════════════════════════════════════════════════════════

class RateLimited(RuntimeError):
    pass


class Api:
    def __init__(self, token):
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

    async def data_uri(self, url):
        async with self.s.get(url) as r:
            if r.status != 200:
                return None
            raw  = await r.read()
            mime = r.headers.get("Content-Type", "image/png")
        return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


# ══════════════════════════════════════════════════════════════════════════════
# Clone logic (inalterado)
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
        p["topic"] = ch.get("topic")
        p["nsfw"]  = ch.get("nsfw", False)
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
            try: await api.call("PATCH", f"/guilds/{dst_id}/roles/{dst_id}", json={"permissions": r["permissions"]})
            except RuntimeError as e: errors.append(f"permissões @everyone: {e}")
    ordered = [r for r in sorted(roles, key=lambda r: r["position"]) if r["id"] != src_id and not r.get("managed")]
    for r in ordered:
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/roles",
                                 json={"name": r["name"], "permissions": r["permissions"],
                                       "color": r["color"], "hoist": r["hoist"], "mentionable": r["mentionable"]})
            role_map[r["id"]] = new["id"]
        except RuntimeError as e: errors.append(f"criar cargo {r['name']}: {e}")
    if role_map:
        positions = [{"id": role_map[r["id"]], "position": i + 1}
                     for i, r in enumerate(x for x in ordered if x["id"] in role_map)]
        try: await api.call("PATCH", f"/guilds/{dst_id}/roles", json=positions)
        except RuntimeError as e: errors.append(f"ordem cargos: {e}")
    return role_map


async def clone_channels(api, src_id, dst_id, role_map, errors):
    chans  = sorted(await api.call("GET", f"/guilds/{src_id}/channels"), key=lambda c: c.get("position", 0))
    ch_map = {}
    for ch in chans:
        if ch["type"] != 4: continue
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/channels",
                                 json={"name": ch["name"], "type": 4, "position": ch.get("position", 0),
                                       "permission_overwrites": map_overwrites(ch, role_map, src_id, dst_id)})
            ch_map[ch["id"]] = new["id"]
        except RuntimeError as e: errors.append(f"criar categoria {ch['name']}: {e}")
    for ch in chans:
        if ch["type"] == 4: continue
        parent = ch_map.get(ch.get("parent_id"))
        ow     = map_overwrites(ch, role_map, src_id, dst_id)
        ctype  = ch["type"]
        try:
            new = await api.call("POST", f"/guilds/{dst_id}/channels", json=channel_payload(ch, ctype, parent, ow))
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
        if i % 5 == 1: await progress(f"Clonando emojis... {i}/{total}")
        ext = "gif" if e.get("animated") else "png"
        try: img = await api.data_uri(f"{CDN}/emojis/{e['id']}.{ext}")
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
        await progress("Limpando o destino...")
        await wipe(api, dst_id, errors)
        await progress("Clonando cargos...")
        role_map = await clone_roles(api, src_id, dst_id, errors)
        await progress("Clonando canais...")
        ch_map = await clone_channels(api, src_id, dst_id, role_map, errors)
        await progress("Aplicando configurações...")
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
# Visual helpers
# ══════════════════════════════════════════════════════════════════════════════

def read_banner():
    try:
        with open(BANNER_PATH, "rb") as f: return f.read()
    except OSError: return None


def with_banner(embed):
    data = read_banner()
    if data:
        embed.set_image(url="attachment://banner.png")
        return [discord.File(io.BytesIO(data), filename="banner.png")]
    if BANNER_URL:
        embed.set_image(url=BANNER_URL)
    return []


def _avatar_url():
    return bot.user.display_avatar.url if bot.user else None


def _embed(title: str, desc: str, color: int) -> discord.Embed:
    e = discord.Embed(description=desc, color=color)
    e.set_author(name=title, icon_url=_avatar_url())
    e.set_footer(text="Ghovy Tools • Use com responsabilidade")
    return e


# ══════════════════════════════════════════════════════════════════════════════
# Tela inicial — seleção de conta
# ══════════════════════════════════════════════════════════════════════════════

def account_embed(uid: int) -> discord.Embed:
    saved = load_token(uid)
    if saved:
        desc = (
            f"**Conta conectada:** {saved['name']}\n\n"
            f"Escolha uma conta para abrir as ferramentas."
        )
        color = C_GREEN
    else:
        desc = (
            "Escolha uma conta para abrir as ferramentas.\n\n"
            "> **Como pegar o token:** abra `discord.com` no navegador\n"
            "> pressione **F12** → aba **Network** → copie o `Authorization`"
        )
        color = C_DARK
    e = discord.Embed(title="Contas", description=desc, color=color)
    e.set_footer(text="Ghovy Tools")
    return e


class AccountView(discord.ui.View):
    def __init__(self, uid: int):
        super().__init__(timeout=300)
        self._uid = uid
        saved = load_token(uid)
        # ajusta label do primeiro botão se já tiver conta
        if saved:
            self.children[0].label = "Trocar Conta"
            self.children[0].style = discord.ButtonStyle.primary

    @discord.ui.button(label="Adicionar Conta", emoji="➕",
                       style=discord.ButtonStyle.success, row=0)
    async def add_account(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddAccountModal())

    @discord.ui.button(label="Remover Conta", emoji="🗑️",
                       style=discord.ButtonStyle.danger, row=1)
    async def remove_account(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        delete_token(uid)
        sessions.pop(uid, None)
        await interaction.response.edit_message(
            embed=account_embed(uid),
            view=AccountView(uid),
            attachments=[],
        )

    @discord.ui.button(label="Abrir Ferramentas  →", emoji="🛠️",
                       style=discord.ButtonStyle.secondary, row=2)
    async def open_tools(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid   = interaction.user.id
        saved = load_token(uid)
        if not saved:
            return await interaction.response.send_message(
                "❌ Adicione uma conta primeiro.", ephemeral=True)
        s = sessions.setdefault(uid, {})
        s.update({"token": saved["token"], "uid": uid, "name": saved["name"]})
        h_embed = hub_embed(interaction)
        await interaction.response.edit_message(
            embed=h_embed,
            view=HubView(interaction),
            attachments=with_banner(h_embed),
        )


class AddAccountModal(discord.ui.Modal, title="Adicionar Conta"):
    token = discord.ui.TextInput(
        label="Token da conta Discord",
        placeholder="Cole aqui seu token...",
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tk = self.token.value.strip().strip('"')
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
        # atualiza a mensagem original com a nova conta
        await interaction.followup.send(
            f"✅ Conta **{name}** conectada!", ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════════
# Hub central — menu de ferramentas
# ══════════════════════════════════════════════════════════════════════════════

def hub_embed(interaction: discord.Interaction) -> discord.Embed:
    uid  = interaction.user.id
    s    = sessions.get(uid) or {}
    name = s.get("name", "?")
    prem = is_premium(interaction.user) if isinstance(interaction.user, discord.Member) else False

    e = discord.Embed(
        title="O que você quer fazer?",
        description="Escolha uma área abaixo. Depois, selecione a ferramenta que deseja usar.",
        color=C_PURPLE,
    )
    e.add_field(name="📋  Servidores",  value="Clone servidores e emojis.",              inline=False)
    e.add_field(name="😀  Emojis",      value="Copie emojis entre servidores.",           inline=False)
    e.add_field(name="🏠  Perfil",      value="HypeSquad e personalização.",              inline=False)
    e.add_field(name="🎯  Quests",      value="Complete quests automaticamente.",         inline=False)
    e.add_field(name="⏱️  Playtime",    value="Forje horas de jogo.",                    inline=False)
    e.add_field(name="🎮  Activity",    value="Alterne o status jogando.",                inline=False)
    if prem:
        e.add_field(name="👑  Premium", value="Suas funções exclusivas estão ativas! ✅", inline=False)
    else:
        e.add_field(name="👑  Premium", value="Compre o premium do bot.",                inline=False)
    e.set_footer(text=f"Conta: {name}  •  Ghovy Tools")
    return e


class HubView(discord.ui.View):
    """
    7 botões 'Abrir' — um por ferramenta, igual à foto 3.
    Cada row tem 1 botão (empilhados verticalmente).
    """
    def __init__(self, interaction: discord.Interaction):
        super().__init__(timeout=1800)
        self._prem = is_premium(interaction.user) if isinstance(interaction.user, discord.Member) else False

    @discord.ui.button(label="Abrir", style=discord.ButtonStyle.success, row=0)
    async def servidores(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "cloner")

    @discord.ui.button(label="Abrir", style=discord.ButtonStyle.success, row=1)
    async def emojis_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "emojis")

    @discord.ui.button(label="Abrir", style=discord.ButtonStyle.success, row=2)
    async def perfil_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "hype")

    @discord.ui.button(label="Abrir", style=discord.ButtonStyle.success, row=3)
    async def quests_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "quest")

    @discord.ui.button(label="Abrir", style=discord.ButtonStyle.success, row=4)
    async def playtime_btn(self, interaction: discord.Interaction, _btn):
        await open_subpanel(interaction, "playtime")

    # Discord limita 5 rows — activity, premium e voltar ficam num select
    # para não exceder o limite
    @discord.ui.select(
        placeholder="Activity / Premium / Voltar…",
        options=[
            discord.SelectOption(label="🎮  Activity Spoofer", value="activity",
                                 description="Alterne o status jogando"),
            discord.SelectOption(label="👑  Premium",          value="premium",
                                 description="Compre o premium do bot"),
            discord.SelectOption(label="← Voltar",             value="voltar",
                                 description="Voltar para a tela de contas"),
        ],
        row=4,
    )
    async def extras(self, interaction: discord.Interaction, select: discord.ui.Select):
        val = select.values[0]
        if val == "voltar":
            uid = interaction.user.id
            return await interaction.response.edit_message(
                embed=account_embed(uid), view=AccountView(uid), attachments=[])
        prem = is_premium(interaction.user) if isinstance(interaction.user, discord.Member) else False
        if val == "premium" and prem:
            return await interaction.response.send_message(
                "✅ Você já é **Premium**! Aproveite as funções exclusivas.", ephemeral=True)
        await open_subpanel(interaction, val)


async def open_subpanel(interaction: discord.Interaction, kind: str):
    uid = interaction.user.id
    s   = sessions.get(uid)
    if not s:
        return await interaction.response.send_message(
            "❌ Sessão expirada. Clique em Ferramentas de novo.", ephemeral=True)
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
        return clone_panel_embed(s), PanelView(), with_banner(clone_panel_embed(s))
    if kind == "emojis":
        return emoji_panel_embed(s), EmojiView(), with_banner(emoji_panel_embed(s))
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
        return e, PlaytimeView(s), with_banner(e)
    if kind == "activity":
        e = activity_embed(s)
        return e, ActivityView(s), with_banner(e)
    if kind == "premium":
        e = premium_embed(interaction)
        return e, PremiumView(), with_banner(e)
    raise RuntimeError(f"painel desconhecido: {kind}")


# ══════════════════════════════════════════════════════════════════════════════
# Sub-painéis: embeds
# ══════════════════════════════════════════════════════════════════════════════

def clone_panel_embed(s: dict) -> discord.Embed:
    src = f"{s['src_name']} (`{s['src']}`)" if s.get("src") else "❌ não definido"
    dst = f"{s['dst_name']} (`{s['dst']}`)" if s.get("dst") else "❌ não definido"
    desc = (
        f"### 📋  Cloner de Servidor\n\n"
        f"**Conta:** {s.get('name','?')}\n"
        f"**Origem:** {src}\n"
        f"**Destino:** {dst}\n\n"
        f"> ⚠️ O destino será **apagado** antes de clonar.\n"
        f"> Apenas canais, cargos e visual são clonados."
    )
    return _embed("Cloner de Servidor", desc, C_PURPLE)


def emoji_panel_embed(s: dict) -> discord.Embed:
    src = f"{s['src_name']} (`{s['src']}`)" if s.get("src") else "❌ não definido"
    dst = f"{s['dst_name']} (`{s['dst']}`)" if s.get("dst") else "❌ não definido"
    desc = (
        f"### 😀  Cloner de Emojis\n\n"
        f"**Conta:** {s.get('name','?')}\n"
        f"**Origem:** {src}\n"
        f"**Destino:** {dst}\n\n"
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
        status_line = f"🟢 **Em execução:** {icon} {q.label} `{tname}`\n📊 {q.status} — **{pct}%**"
    elif q and q.error:
        status_line = f"🔴 **Erro:** {q.error[:80]}"
    elif q:
        qt    = _quest_type(q.quest)
        icon  = _QTYPE_ICON.get(qt, "🎯")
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
        desc += "\nClique numa quest abaixo para iniciar."
    else:
        desc += "**Nenhuma quest disponível no momento.**\nTente recarregar ou confira o Discord."

    return _embed("Auto Quest", desc, C_GREEN if (q and q.active) else C_PURPLE)


def playtime_embed(s: dict) -> discord.Embed:
    uid = s.get("uid")
    sp  = playtime.get(uid)
    if sp and sp.active:
        pct  = int(sp.progress * 100)
        body = f"🟢 **Rodando:** {sp.status}\n📊 **{pct}%** — {sp.forged}/{sp.total} jogos · {sp.logged_hours:.0f}h"
    elif sp:
        body = f"⚪ Último: {sp.status}"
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
    sp  = activity.get(uid)
    if sp and sp.active:
        body = f"🟢 **Rodando:** {sp.status}\n🔄 **{sp.count}** trocas realizadas"
    elif sp:
        body = f"⚪ {sp.status}"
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
        "‣ 🌀 **Cloner Avançado** — mais opções de clone\n"
        "‣ ⚡ **Prioridade** — sem filas, execução mais rápida\n"
        "‣ 🛡️ **Suporte direto** — atendimento exclusivo\n\n"
        "Clique em **Abrir Ticket** para falar com o dono e comprar o Premium.\n"
        "Após a confirmação, o cargo VIP será entregue automaticamente."
    )
    return _embed("Premium", desc, C_GOLD)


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
        s[self.key]            = sid
        s[self.key + "_name"]  = g["name"]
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

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="Origem", emoji="📤", style=discord.ButtonStyle.secondary, row=0)
    async def origem(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("src"))

    @discord.ui.button(label="Destino", emoji="📥", style=discord.ButtonStyle.secondary, row=0)
    async def destino(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("dst"))

    @discord.ui.button(label="Clonar Tudo", emoji="🚀", style=discord.ButtonStyle.danger, row=0)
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
        msg = await interaction.followup.send("🚀 Clonando...", ephemeral=True, wait=True)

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
            sessions.pop(uid, None)
        await progress(text[:1900])


class EmojiView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="Origem", emoji="📤", style=discord.ButtonStyle.secondary, row=0)
    async def origem(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("src", "emojis"))

    @discord.ui.button(label="Destino", emoji="📥", style=discord.ButtonStyle.secondary, row=0)
    async def destino(self, interaction: discord.Interaction, _btn):
        if interaction.user.id not in sessions:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.send_modal(IdModal("dst", "emojis"))

    @discord.ui.button(label="Copiar Emojis", emoji="✨", style=discord.ButtonStyle.primary, row=0)
    async def copiar(self, interaction: discord.Interaction, _btn):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s or not s.get("src") or not s.get("dst"):
            return await interaction.response.send_message("Defina origem e destino primeiro.", ephemeral=True)
        if uid in running:
            return await interaction.response.send_message("Já em andamento.", ephemeral=True)
        running.add(uid)
        await interaction.response.defer(ephemeral=True)
        msg = await interaction.followup.send("😀 Copiando emojis...", ephemeral=True, wait=True)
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

    @discord.ui.button(label="Bravery",    emoji="🟣", style=discord.ButtonStyle.primary,   row=0)
    async def bravery(self, i, _): await self._apply(i, 1)

    @discord.ui.button(label="Brilliance", emoji="🔴", style=discord.ButtonStyle.danger,    row=0)
    async def brilliance(self, i, _): await self._apply(i, 2)

    @discord.ui.button(label="Balance",    emoji="🟢", style=discord.ButtonStyle.success,   row=0)
    async def balance(self, i, _): await self._apply(i, 3)

    @discord.ui.button(label="Remover casa", emoji="🗑️", style=discord.ButtonStyle.secondary, row=1)
    async def remover(self, i, _): await self._apply(i, None)


# ── Quest ─────────────────────────────────────────────────────────────────────

_QTYPE_ICON = {
    "WATCH_VIDEO":     "📺",
    "PLAY_ON_DESKTOP": "🎮",
    "STREAM":          "📡",
    "PLAY_ACTIVITY":   "🕹️",
}

_QTYPE_LABEL = {
    "WATCH_VIDEO":     "Assistir Vídeo",
    "PLAY_ON_DESKTOP": "Jogar no PC",
    "STREAM":          "Fazer Stream",
    "PLAY_ACTIVITY":   "Mini Game",
}


class QuestView(discord.ui.View):
    def __init__(self, s: dict, quest_list: list, interaction: discord.Interaction):
        super().__init__(timeout=1800)
        self._s   = s
        self._interaction = interaction

        for i, q in enumerate(quest_list[:4]):
            qt    = _quest_type(q)
            icon  = _QTYPE_ICON.get(qt, "🎯")
            tname = _QTYPE_LABEL.get(qt, qt)
            label = f"{_quest_label(q)[:30]} [{tname}]"
            btn   = discord.ui.Button(
                label=label, emoji=icon,
                style=discord.ButtonStyle.primary, row=i // 2,
            )
            btn.callback = self._make_run(q)
            self.add_item(btn)

        btn_reload = discord.ui.Button(label="Recarregar", emoji="🔄",
                                       style=discord.ButtonStyle.secondary, row=2)
        btn_reload.callback = self._reload
        self.add_item(btn_reload)

        btn_stop = discord.ui.Button(label="Parar Quest", emoji="⏹️",
                                     style=discord.ButtonStyle.danger, row=2)
        btn_stop.callback = self._stop
        self.add_item(btn_stop)

    def _make_run(self, quest_data: dict):
        async def callback(interaction: discord.Interaction):
            uid = interaction.user.id
            s   = sessions.get(uid)
            if not s:
                return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
            cur = quests.get(uid)
            if cur and cur.active:
                return await interaction.response.send_message(
                    f"⚠️ Já rodando: **{cur.label}** — pare antes.", ephemeral=True)
            await interaction.response.defer()
            session = QuestSession(s["token"], quest_data)
            quests[uid] = session
            session.start()

            # aguarda até 10s para capturar erro inicial
            for _ in range(10):
                await asyncio.sleep(1)
                if session.error or not session.active:
                    break

            if session.error:
                return await interaction.followup.send(
                    f"❌ Erro na quest **{session.label}**:\n`{session.error}`",
                    ephemeral=True)

            ql    = quest_lists.get(uid, [])
            embed = quest_list_embed(s, ql)
            files = with_banner(embed)
            await interaction.edit_original_response(
                embed=embed, view=QuestView(s, ql, interaction), attachments=files)

            # updater de progresso a cada 15s
            async def _updater():
                try:
                    while session.active:
                        await asyncio.sleep(15)
                        if not session.active:
                            break
                        try:
                            ql2   = quest_lists.get(uid, [])
                            emb2  = quest_list_embed(s, ql2)
                            fils2 = with_banner(emb2)
                            await interaction.edit_original_response(
                                embed=emb2, view=QuestView(s, ql2, interaction), attachments=fils2)
                        except Exception:
                            break
                    # update final
                    await asyncio.sleep(1)
                    try:
                        ql3  = quest_lists.get(uid, [])
                        emb3 = quest_list_embed(s, ql3)
                        await interaction.edit_original_response(
                            embed=emb3, view=QuestView(s, ql3, interaction),
                            attachments=with_banner(emb3))
                    except Exception:
                        pass
                except asyncio.CancelledError:
                    pass
            asyncio.create_task(_updater(), name=f"quest-upd-{uid}")
        return callback

    async def _reload(self, interaction: discord.Interaction):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.defer()
        try:
            ql = await list_quests(s["token"])
            quest_lists[uid] = ql
        except Exception as e:
            return await interaction.followup.send(f"❌ Erro: {e}", ephemeral=True)
        embed = quest_list_embed(s, ql)
        files = with_banner(embed)
        await interaction.edit_original_response(
            embed=embed, view=QuestView(s, ql, interaction), attachments=files)

    async def _stop(self, interaction: discord.Interaction):
        uid = interaction.user.id
        s   = sessions.get(uid)
        if not s:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        await interaction.response.defer()
        q = quests.get(uid)
        if q:
            q.stop()
        ql    = quest_lists.get(uid, [])
        embed = quest_list_embed(s, ql)
        files = with_banner(embed)
        await interaction.edit_original_response(
            embed=embed, view=QuestView(s, ql, interaction), attachments=files)


# ── Playtime ──────────────────────────────────────────────────────────────────

class PlaytimeView(discord.ui.View):
    def __init__(self, s: dict):
        super().__init__(timeout=1800)
        self._s = s

    async def _reload(self, interaction: discord.Interaction):
        s = sessions.get(interaction.user.id)
        if not s:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        embed = playtime_embed(s)
        files = with_banner(embed)
        await interaction.edit_original_response(embed=embed, view=PlaytimeView(s), attachments=files)

    @discord.ui.button(label="Iniciar  2 000h · 100 jogos", emoji="🚀",
                       style=discord.ButtonStyle.success, row=0)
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

    @discord.ui.button(label="5 000h · 200 jogos", emoji="⚡",
                       style=discord.ButtonStyle.primary, row=0)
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

    @discord.ui.button(label="Parar", emoji="⏹️", style=discord.ButtonStyle.danger, row=1)
    async def stop(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        if sp := playtime.pop(interaction.user.id, None):
            sp.stop()
        await self._reload(interaction)

    @discord.ui.button(label="Atualizar", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        await self._reload(interaction)


# ── Activity ──────────────────────────────────────────────────────────────────

class ActivityView(discord.ui.View):
    def __init__(self, s: dict):
        super().__init__(timeout=1800)
        self._s = s

    async def _reload(self, interaction: discord.Interaction):
        s = sessions.get(interaction.user.id)
        if not s:
            return await interaction.response.send_message("Sessão expirada.", ephemeral=True)
        embed = activity_embed(s)
        files = with_banner(embed)
        await interaction.edit_original_response(embed=embed, view=ActivityView(s), attachments=files)

    @discord.ui.button(label="Iniciar  (troca a cada 1 min)", emoji="🎮",
                       style=discord.ButtonStyle.success, row=0)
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

    @discord.ui.button(label="Parar", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop(self, interaction: discord.Interaction, _btn):
        await interaction.response.defer()
        if sp := activity.pop(interaction.user.id, None):
            sp.stop()
        await self._reload(interaction)

    @discord.ui.button(label="Atualizar", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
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
        # cria thread de ticket no canal configurado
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
                await interaction.followup.send(
                    f"✅ Ticket criado! Acesse: {thread.mention}", ephemeral=True)
                return
            except Exception:
                pass

        # fallback: DM para o dono (bot owner)
        app   = await bot.application_info()
        owner = app.owner
        try:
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
                "⚠️ Configure o canal de ticket com `/config_premium` ou entre em contato com o dono.",
                ephemeral=True,
            )


# ══════════════════════════════════════════════════════════════════════════════
# Auto Quest Automático (Premium)
# ══════════════════════════════════════════════════════════════════════════════

async def _auto_quest_loop(uid: int, token: str):
    """Roda quests disponíveis automaticamente, sem interação do usuário."""
    while True:
        try:
            ql = await list_quests(token)
            quest_lists[uid] = ql
            for q in ql:
                us = q.get("user_status") or q.get("userStatus") or {}
                if us.get("completed_at") or us.get("completedAt"):
                    continue
                # não inicia se já tem quest ativa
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
                # aguarda conclusão
                while session.active:
                    await asyncio.sleep(5)
            # aguarda 10 min antes de checar de novo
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


# ── /ferramentas — comando principal ──────────────────────────────────────────

@bot.tree.command(name="ferramentas", description="Abre o painel de ferramentas Ghovy")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def ferramentas(interaction: discord.Interaction):
    uid   = interaction.user.id
    embed = account_embed(uid)
    files = with_banner(embed)
    await interaction.response.send_message(
        embed=embed, view=AccountView(uid), files=files, ephemeral=True)


# ── /painel — publica painel público (admin) ──────────────────────────────────

@bot.tree.command(name="painel", description="Publica uma mensagem de entrada do bot neste canal")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def painel(interaction: discord.Interaction):
    desc = (
        "Personalize seu perfil, organize servidores "
        "e explore atividades em um só lugar.\n\n"
        "**Como começar:**\n"
        "1. Clique em **Ferramentas** abaixo\n"
        "2. Adicione sua conta Discord\n"
        "3. Escolha a ferramenta que quer usar"
    )
    embed = discord.Embed(title="🛠️  Ghovy Tools", description=desc, color=C_PURPLE)
    embed.set_footer(text="Ghovy Tools • Use com responsabilidade")
    files = with_banner(embed)

    # botão público que abre o painel privado
    view = discord.ui.View(timeout=None)
    btn  = discord.ui.Button(label="Ferramentas", emoji="🛠️",
                              style=discord.ButtonStyle.primary,
                              custom_id="ghovy:open_tools")
    async def _open(inter: discord.Interaction):
        uid   = inter.user.id
        emb   = account_embed(uid)
        fils  = with_banner(emb)
        await inter.response.send_message(embed=emb, view=AccountView(uid), files=fils, ephemeral=True)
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


# ── /auto_quest — Premium only ────────────────────────────────────────────────

@bot.tree.command(name="auto_quest",
                  description="[PREMIUM] Liga/desliga o Auto Quest automático")
@app_commands.describe(acao="ligar ou desligar")
@app_commands.choices(acao=[
    app_commands.Choice(name="Ligar",   value="on"),
    app_commands.Choice(name="Desligar", value="off"),
])
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def auto_quest_cmd(interaction: discord.Interaction,
                         acao: app_commands.Choice[str]):
    uid    = interaction.user.id
    member = interaction.user

    if not is_premium(member):
        return await interaction.response.send_message(
            "👑 Esta função é exclusiva para membros **Premium**.\nUse `/ferramentas` → Premium para assinar.",
            ephemeral=True)

    s = sessions.get(uid)
    if not s:
        saved = load_token(uid)
        if not saved:
            return await interaction.response.send_message(
                "❌ Configure sua conta primeiro com `/ferramentas`.", ephemeral=True)
        sessions[uid] = {"token": saved["token"], "uid": uid, "name": saved["name"]}
        s = sessions[uid]

    if acao.value == "on":
        if uid in auto_quest:
            return await interaction.response.send_message("🤖 Auto Quest já está ativo.", ephemeral=True)
        task = asyncio.create_task(_auto_quest_loop(uid, s["token"]), name=f"aq-{uid}")
        auto_quest[uid] = task
        await interaction.response.send_message(
            "🤖 **Auto Quest ativado!** O bot completará quests automaticamente.", ephemeral=True)
    else:
        task = auto_quest.pop(uid, None)
        if task:
            task.cancel()
        q = quests.get(uid)
        if q: q.stop()
        await interaction.response.send_message("⏹️ Auto Quest desativado.", ephemeral=True)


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

    import json as _json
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
        cfg  = q.get("config") or {}
        us   = q.get("user_status") or q.get("userStatus") or {}
        name = (cfg.get("messages") or {}).get("quest_name") or q.get("id")
        exp  = cfg.get("expires_at") or "sem data"
        comp = us.get("completed_at") or ""
        enr  = us.get("enrolled_at") or ""
        tc   = _task_config(q)
        tasks = list((tc.get("tasks") or {}).keys())
        avail = _is_available(q)
        msgs.append(
            f"\n**{name}**\n"
            f"> expires: `{exp}`  completed: `{comp or 'não'}`  enrolled: `{enr or 'não'}`\n"
            f"> tasks: `{tasks}`  disponível: `{avail}`\n"
            f"> userStatus: `{_json.dumps(us)[:150]}`"
        )

    out    = "\n".join(msgs)
    chunks = [out[i:i+1900] for i in range(0, len(out), 1900)]
    for chunk in chunks[:4]:
        await interaction.followup.send(chunk, ephemeral=True)


if __name__ == "__main__":
    bot.run(BOT_TOKEN)
