import asyncio
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import discord
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = int(os.environ.get("GUILD_ID", "1575543369218658447"))
INTAKE_CHANNEL_ID = int(os.environ.get("INTAKE_CHANNEL_ID", "1586234040409792542"))
CATEGORY_ID = int(os.environ.get("CATEGORY_ID", "1575633502693494845"))

STAFF_ROLE_ID_RAW = os.environ.get("STAFF_ROLE_ID", "").strip()
STAFF_ROLE_ID = int(STAFF_ROLE_ID_RAW) if STAFF_ROLE_ID_RAW else None

VOICE_CHANNEL_ID_RAW = os.environ.get("VOICE_CHANNEL_ID", "").strip()
VOICE_CHANNEL_ID = int(VOICE_CHANNEL_ID_RAW) if VOICE_CHANNEL_ID_RAW else None

intents = discord.Intents.default()
intents.message_content = True
intents.members = True


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"[health] listening on 0.0.0.0:{port}")


def extract_fields(message: discord.Message) -> dict:
    data = {
        "game": "",
        "server": "",
        "kind": "",
        "schedule": "",
        "discord_user": "",
        "note": message.content.strip(),
    }
    if message.embeds:
        emb = message.embeds[0]
        if emb.description:
            data["note"] = emb.description.strip()
        mapping = {
            "游戏": "game",
            "区服": "server",
            "类型": "kind",
            "时间段": "schedule",
            "顾客 Discord": "discord_user",
        }
        for f in emb.fields:
            key = mapping.get(f.name.strip())
            if key:
                data[key] = f.value.strip()
    return data


def parse_user_id(raw: str) -> int | None:
    m = re.search(r"\b(\d{17,20})\b", raw or "")
    return int(m.group(1)) if m else None


class WangyeOrderBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.processed_ids: set[int] = set()
        self._voice_task: asyncio.Task | None = None

    async def on_ready(self):
        print(f"Logged in as {self.user} ({self.user.id})")
        if VOICE_CHANNEL_ID and (self._voice_task is None or self._voice_task.done()):
            self._voice_task = asyncio.create_task(self.voice_keepalive_loop())

    async def voice_keepalive_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                guild = self.get_guild(GUILD_ID)
                channel = guild.get_channel(VOICE_CHANNEL_ID) if guild else None
                if isinstance(channel, discord.VoiceChannel):
                    vc = guild.voice_client
                    if vc is None or not vc.is_connected():
                        await channel.connect(self_mute=True, self_deaf=True, reconnect=True)
                        print(f"[voice] connected to {channel.name} ({channel.id})")
                    elif vc.channel.id != channel.id:
                        await vc.move_to(channel)
                        print(f"[voice] moved to {channel.name} ({channel.id})")
            except Exception as exc:
                print(f"[voice] keepalive error: {exc}")
            await asyncio.sleep(20)

    async def on_message(self, message: discord.Message):
        if message.channel.id != INTAKE_CHANNEL_ID:
            return
        if message.author.id == self.user.id:
            return
        if message.id in self.processed_ids:
            return
        if not message.webhook_id and not message.embeds:
            return

        self.processed_ids.add(message.id)
        guild = self.get_guild(GUILD_ID)
        if guild is None:
            return

        category_obj = guild.get_channel(CATEGORY_ID)
        category = category_obj if isinstance(category_obj, discord.CategoryChannel) else None

        info = extract_fields(message)
        customer_id = parse_user_id(info["discord_user"])
        customer_member = guild.get_member(customer_id) if customer_id else None
        if customer_id and customer_member is None:
            try:
                customer_member = await guild.fetch_member(customer_id)
            except discord.HTTPException:
                customer_member = None

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
            ),
        }
        if STAFF_ROLE_ID:
            staff_role = guild.get_role(STAFF_ROLE_ID)
            if staff_role:
                overwrites[staff_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                )
        if customer_member:
            overwrites[customer_member] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
            )

        slug = re.sub(r"[^a-z0-9]+", "-", (info["game"] or "order").lower()).strip("-")[:12] or "order"
        channel_name = f"{slug}-{str(message.id)[-4:]}"

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                overwrites=overwrites,
                reason=f"Wangye order {message.id}",
            )
        except discord.HTTPException as exc:
            await message.reply(f"自动建频道失败：`{exc}`", mention_author=False)
            return

        summary = (
            "新网页报单已建频道\n"
            f"- 游戏：{info['game'] or '未填'}\n"
            f"- 区服：{info['server'] or '未填'}\n"
            f"- 类型：{info['kind'] or '未填'}\n"
            f"- 时间段：{info['schedule'] or '未填'}\n"
            f"- 顾客 Discord：{info['discord_user'] or '未填'}\n"
            f"- 需求：{info['note'] or '无'}"
        )
        mention_text = customer_member.mention if customer_member else ""
        await ticket_channel.send(f"{mention_text}\n{summary}".strip())
        await message.reply(f"已创建工单频道：{ticket_channel.mention}", mention_author=False)


if __name__ == "__main__":
    start_health_server()
    WangyeOrderBot().run(TOKEN)
