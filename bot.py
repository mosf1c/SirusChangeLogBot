import os
import json
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from discord.ext import tasks

API_URL = "https://sirus.su/api/statistic/changelog"
POLL_SECONDS = 300
STATE_FILE = "state.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/121.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru,en;q=0.8",
}

STARTUP_MESSAGE = "SirusChangeLog started..."

def load_state() -> Dict:
    # initialized: был ли выполнен первый “снимок”
    # last_at: последний timestamp, который считается “прочитанным”
    # seen: защита от дублей при одинаковом timestamp
    if not os.path.exists(STATE_FILE):
        return {"initialized": False, "last_at": None, "seen": []}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_state(state: Dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def parse_dt(ts: str) -> Optional[datetime]:
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None

def make_eid(ts: str, msg: str) -> str:
    return f"{ts}::{msg}"

async def fetch_json(session: aiohttp.ClientSession, url: str) -> Tuple[Optional[Dict], Optional[str]]:
    try:
        async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            return await resp.json(), None
    except Exception as e:
        return None, str(e)

async def get_new_items(session: aiohttp.ClientSession, state: Dict) -> List[Dict]:
    """
    Берём первую страницу и вытаскиваем только то, что новее last_at.
    Этого обычно достаточно, потому что на 1 странице последние 50 записей.
    """
    last_at = state.get("last_at")
    last_dt = parse_dt(last_at) if last_at else None
    seen = set(state.get("seen", []))

    payload, err = await fetch_json(session, f"{API_URL}?page=1")
    if err:
        raise RuntimeError(err)

    data = payload.get("data") or []
    out: List[Dict] = []

    for it in data:
        msg = (it.get("message") or "").strip()
        ts = (it.get("at") or "").strip()
        if not msg or not ts:
            continue

        # API возвращает <br />, уберём
        msg = msg.replace("<br />", "").replace("<br/>", "").strip()

        dt = parse_dt(ts)
        eid = make_eid(ts, msg)

        if last_dt is None:
            # если last_dt нет, то этот режим не используется (мы инициализируемся отдельно)
            continue

        if dt and (dt > last_dt or (dt == last_dt and eid not in seen)):
            out.append({"at": ts, "message": msg, "eid": eid})

    # Публикуем в порядке старые -> новые
    out.sort(key=lambda x: (parse_dt(x["at"]) or datetime.min))
    return out

intents = discord.Intents.default()
client = discord.Client(intents=intents)

@client.event
async def on_ready():
    print(f"Logged in as {client.user} (id={client.user.id})")
    poll.start()

@tasks.loop(seconds=POLL_SECONDS)
async def poll():
    token = os.getenv("DISCORD_TOKEN", "").strip()
    channel_id_raw = os.getenv("DISCORD_CHANNEL_ID", "").strip()

    if not token or not channel_id_raw:
        print("ERROR: set DISCORD_TOKEN and DISCORD_CHANNEL_ID env vars.")
        return

    try:
        channel_id = int(channel_id_raw)
    except ValueError:
        print("ERROR: DISCORD_CHANNEL_ID must be integer.")
        return

    channel = client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(channel_id)
        except Exception as e:
            print(f"ERROR: cannot access channel {channel_id}: {e}")
            return

    state = load_state()

    async with aiohttp.ClientSession() as session:
        # ======== Первый запуск ========
        if not state.get("initialized"):
            payload, err = await fetch_json(session, f"{API_URL}?page=1")
            if err:
                print(f"Init error: {err}")
                return

            data = payload.get("data") or []
            if not data:
                print("Init: empty data")
                return

            newest_ts = (data[0].get("at") or "").strip()
            if not newest_ts:
                print("Init: no timestamp")
                return

            # Запомним все записи с newest_ts, чтобы на следующем тике не словить дубли
            seen = set(state.get("seen", []))
            for it in data:
                ts = (it.get("at") or "").strip()
                msg = (it.get("message") or "").strip()
                msg = msg.replace("<br />", "").replace("<br/>", "").strip()
                if ts == newest_ts and msg:
                    seen.add(make_eid(ts, msg))

            state["initialized"] = True
            state["last_at"] = newest_ts
            state["seen"] = list(seen)[-5000:]
            save_state(state)

            # Сообщение в Discord при первом старте
            await channel.send(STARTUP_MESSAGE)

            print(f"Initialized. last_at={newest_ts}. Startup message sent.")
            return

        # ======== Обычный режим ========
        try:
            new_items = await get_new_items(session, state)
        except Exception as e:
            print(f"Fetch error: {e}")
            return

    if not new_items:
        return

    # Отправка пачками (лимит Discord ~2000 символов)
    batch: List[str] = []
    batch_len = 0

    async def flush():
        nonlocal batch, batch_len
        if not batch:
            return
        await channel.send("\n".join(batch))
        batch = []
        batch_len = 0

    seen = set(state.get("seen", []))
    for it in new_items:
        line = f"**{it['at']}** — {it['message']}"
        if batch_len + len(line) + 1 > 1800:
            await flush()
        batch.append(line)
        batch_len += len(line) + 1
        seen.add(it["eid"])

    await flush()

    state["last_at"] = new_items[-1]["at"]
    state["seen"] = list(seen)[-5000:]
    save_state(state)

def main():
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_TOKEN env var")
    client.run(token)

if __name__ == "__main__":
    main()
