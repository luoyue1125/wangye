import asyncio
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aiohttp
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

WORKER_API_BASE = os.environ.get("WORKER_API_BASE", "").strip().rstrip("/")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()

MAP_FILE = Path(__file__).with_name("ticket_map.json")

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


def normalize_order_key(raw: str, fallback_msg_id: int) -> str:
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9_-]", "", s)
    if s.startswith("order-") and len(s) > 6:
        return s[:32]
    if s.isdigit():
        return f"order-{s}"[:32]
    if s:
        return f"order-{s}"[:32]
    return f"order-{str(fallback_msg_id)[-4:]}"


def extract_fields(message: discord.Message) -> dict:
    data = {
        "game": "",
        "server": "",
        "kind": "",
        "schedule": "",
        "discord_user": "",
        "order_id": "",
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
            "订单号": "order_id",
        }
        for f in emb.fields:
            key = mapping.get(f.name.strip())
            if key:
                data[key] = f.value.strip()
    return data


def parse_user_id(raw: str) -> int | None:
    m = re.search(r"\b(\d{17,20})\b", raw or "")
    return int(m.group(1)) if m else None


def load_ticket_map() -> dict[int, str]:
    if not MAP_FILE.exists():
        return {}
    try:
        raw = json.loads(MAP_FILE.read_text(encoding="utf-8"))
        return {int(k): str(v) for k, v in raw.items()}
    except Exception:
        return {}


def save_ticket_map(mapping: dict[int, str]) -> None:
    try:
        MAP_FILE.write_text(
            json.dumps({str(k): v for k, v in mapping.items()}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        print(f"[map] save error: {exc}")


class WangyeOrderBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.processed_ids: set[int] = set()
        self.channel_to_order: dict[int, str] = load_ticket_map()
        self.inflight_orders: set[str] = set()
        self._voice_task: asyncio.Task | None = None
        self._outbox_task: asyncio.Task | None = None
        self._http: aiohttp.ClientSession | None = None

    async def on_ready(self):
        print(f"Logged in as {self.user} ({self.user.id})")
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        if VOICE_CHANNEL_ID and (self._voice_task is None or self._voice_task.done()):
            self._voice_task = asyncio.create_task(self.voice_keepalive_loop())
        if WORKER_API_BASE and ADMIN_TOKEN and (self._outbox_task is None or self._outbox_task.done()):
            self._outbox_task = asyncio.create_task(self.web_outbox_loop())

    async def close(self):
        if self._http and not self._http.closed:
            await self._http.close()
        await super().close()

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

    async def web_outbox_loop(self):
        await self.wait_until_ready()
        headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        while not self.is_closed():
            try:
                guild = self.get_guild(GUILD_ID)
                if guild and self._http and not self._http.closed:
                    async with self._http.get(
                        f"{WORKER_API_BASE}/api/message",
                        params={"list": "1"},
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status != 200:
                            await asyncio.sleep(2.5)
                            continue
                        index_data = await resp.json()
                        pending_orders = [
                            str(o).strip().lower()
                            for o in (index_data.get("orders") or [])
                            if str(o).strip()
                        ]

                    order_to_ch = {order: ch_id for ch_id, order in self.channel_to_order.items()}
                    for ch in guild.text_channels:
                        if ch.category_id == CATEGORY_ID and ch.name.startswith("order-"):
                            order_to_ch.setdefault(ch.name, ch.id)

                    for order in pending_orders[:10]:
                        if order in self.inflight_orders:
                            continue
                        ch_id = order_to_ch.get(order)
                        if not ch_id:
                            continue
                        channel = guild.get_channel(ch_id)
                        if not isinstance(channel, discord.TextChannel):
                            continue

                        self.inflight_orders.add(order)
                        try:
                            async with self._http.get(
                                f"{WORKER_API_BASE}/api/message",
                                params={"order": order},
                                headers=headers,
                                timeout=aiohttp.ClientTimeout(total=6),
                            ) as resp:
                                if resp.status != 200:
                                    continue
                                data = await resp.json()
                                msgs = data.get("messages") or []
                                if not msgs:
                                    continue

                                for m in msgs:
                                    author = str(m.get("author") or "顾客")
                                    content = str(m.get("content") or "")
                                    await channel.send(f"**[网页·{author}]** {content}")

                                async with self._http.get(
                                    f"{WORKER_API_BASE}/api/message",
                                    params={"order": order, "ack": "1"},
                                    headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=6),
                                ):
                                    pass
                        finally:
                            self.inflight_orders.discard(order)
            except Exception as exc:
                print(f"[outbox] error: {exc}")
            await asyncio.sleep(2.5)

    async def sync_map_to_worker(self, order_key: str, channel_id: int, source_msg_id: int) -> None:
        if not WORKER_API_BASE or not ADMIN_TOKEN:
            return
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()

        payload = {
            "event": "map",
            "order": order_key,
            "channel_id": str(channel_id),
            "source_message_id": str(source_msg_id),
        }
        try:
            async with self._http.post(
                f"{WORKER_API_BASE}/api/reply",
                headers={
                    "Authorization": f"Bearer {ADMIN_TOKEN}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status >= 400:
                    detail = await resp.text()
                    print(f"[map-sync] status {resp.status}: {detail[:200]}")
        except Exception as exc:
            print(f"[map-sync] error: {exc}")

    async def sync_reply_to_worker(self, order_key: str, message: discord.Message) -> None:
        if not WORKER_API_BASE or not ADMIN_TOKEN:
            return
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()

        payload = {
            "order": order_key,
            "channel_id": str(message.channel.id),
            "id": str(message.id),
            "role": "staff",
            "author": message.author.display_name,
            "content": message.content[:1000],
            "ts": message.created_at.isoformat(),
        }
        try:
            async with self._http.post(
                f"{WORKER_API_BASE}/api/reply",
                headers={
                    "Authorization": f"Bearer {ADMIN_TOKEN}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status >= 400:
                    detail = await resp.text()
                    print(f"[reply-sync] failed {resp.status}: {detail[:200]}")
        except Exception as exc:
            print(f"[reply-sync] error: {exc}")

    async def on_message(self, message: discord.Message):
        if self.user and message.author.id == self.user.id:
            return

        order_key = self.channel_to_order.get(message.channel.id)
        if not order_key and isinstance(message.channel, discord.TextChannel):
            if message.channel.category_id == CATEGORY_ID and message.channel.name.startswith("order-"):
                order_key = message.channel.name
                self.channel_to_order[message.channel.id] = order_key
                save_ticket_map(self.channel_to_order)

        if order_key and not message.author.bot and message.content.strip():
            await self.sync_reply_to_worker(order_key, message)
            return

        if message.channel.id != INTAKE_CHANNEL_ID:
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

        mapped_order = normalize_order_key(info["order_id"], message.id)
        channel_name = mapped_order
        existing_names = {c.name for c in guild.text_channels}
        if channel_name in existing_names:
            channel_name = f"{mapped_order}-{str(message.id)[-2:]}"[:32]

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                overwrites=overwrites,
                reason=f"Wangye order {mapped_order} ({message.id})",
            )
        except discord.HTTPException as exc:
            await message.reply(f"自动建频道失败：`{exc}`", mention_author=False)
            return

        self.channel_to_order[ticket_channel.id] = mapped_order
        save_ticket_map(self.channel_to_order)
        await self.sync_map_to_worker(mapped_order, ticket_channel.id, message.id)

        summary = (
            "新网页报单已建频道\n"
            f"- 单号：{mapped_order}\n"
            f"- 游戏：{info['game'] or '未填'}\n"
            f"- 区服：{info['server'] or '未填'}\n"
            f"- 类型：{info['kind'] or '未填'}\n"
            f"- 时间段：{info['schedule'] or '未填'}\n"
            f"- 顾客 Discord：{info['discord_user'] or '未填'}\n"
            f"- 需求：{info['note'] or '无'}\n"
            "提示：网页与频道同步可能有 1–2 分钟延迟，请耐心等待接待回复。"
        )
        mention_text = customer_member.mention if customer_member else ""
        await ticket_channel.send(f"{mention_text}\n{summary}".strip())
        await message.reply(
            f"已创建工单频道：{ticket_channel.mention}（同步可能有 1–2 分钟延迟）",
            mention_author=False,
        )


if __name__ == "__main__":
    start_health_server()
    WangyeOrderBot().run(TOKEN)
