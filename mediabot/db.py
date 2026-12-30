import asyncio
import json
import secrets
import time
from dataclasses import asdict
from pathlib import Path

import aiosqlite

from .dialogue import Dialogue, MediaReference


SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, user TEXT NOT NULL, answer TEXT NOT NULL, at INTEGER NOT NULL,
    topic TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS turns_actor ON turns(actor, id);
CREATE TABLE IF NOT EXISTS series_context (
    actor TEXT PRIMARY KEY, title TEXT NOT NULL, year INTEGER
);
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, operation TEXT NOT NULL, args TEXT,
    title TEXT NOT NULL, phase INTEGER NOT NULL, expires INTEGER NOT NULL, result TEXT
);
CREATE INDEX IF NOT EXISTS proposals_actor ON proposals(actor, expires);
CREATE TABLE IF NOT EXISTS preferences (actor TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS search_context (actor TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS media_lists (actor TEXT PRIMARY KEY, data TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS dialogue (actor TEXT PRIMARY KEY, topic TEXT NOT NULL, mode TEXT NOT NULL, media TEXT);
CREATE TABLE IF NOT EXISTS snapshots (kind TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, category TEXT NOT NULL,
    message TEXT NOT NULL, at INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS digests (actor TEXT NOT NULL, period TEXT NOT NULL, PRIMARY KEY(actor, period));
CREATE TABLE IF NOT EXISTS tracking (
    actor TEXT NOT NULL, message_id INTEGER NOT NULL, data TEXT NOT NULL,
    stage TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(actor, message_id)
);
CREATE TABLE IF NOT EXISTS acquisition_jobs (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, message_id INTEGER, title TEXT NOT NULL,
    expires INTEGER NOT NULL, shown TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS acquisition_steps (
    job_id TEXT NOT NULL, position INTEGER NOT NULL, plan TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
    note TEXT NOT NULL DEFAULT '', started INTEGER, download_id TEXT, PRIMARY KEY(job_id, position)
);
"""
ACQUISITION_BATCH_OPERATIONS = {"guided_batch", "guided_list"}
ACQUISITION_OPERATIONS = ACQUISITION_BATCH_OPERATIONS | {"guided_download"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()

    async def __aenter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = await aiosqlite.connect(self.path, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;" + SCHEMA)
        try:
            await self.conn.execute("BEGIN IMMEDIATE")
            if not any(row["name"] == "retry_at" for row in await self.rows("PRAGMA table_info(outbox)")):
                await self.conn.execute("ALTER TABLE outbox ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0")
            if not any(row["name"] == "topic" for row in await self.rows("PRAGMA table_info(turns)")):
                await self.conn.execute("ALTER TABLE turns ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
            await self.conn.execute("CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(id) WHERE sent=0")
            await self.conn.commit()
        except BaseException:
            await self.conn.close()
            raise
        self.path.chmod(0o600)
        return self

    async def __aexit__(self, *_):
        await self.conn.close()

    async def rows(self, sql, args=()):
        async with self.conn.execute(sql, args) as cursor:
            return await cursor.fetchall()

    async def history(self, actor, topic=None):
        rows = await self.rows("""
            SELECT user,answer FROM turns WHERE actor=? AND (? IS NULL OR topic=?) ORDER BY id DESC LIMIT 8
        """, (actor, topic, topic))
        return [dict(row) for row in reversed(rows)]

    async def remember(self, actor, user, answer, *, topic=""):
        async with self.lock:
            await self.conn.execute("INSERT INTO turns(actor,user,answer,at,topic) VALUES (?,?,?,?,?)",
                                    (actor, user[:1400], answer[:2400], int(time.time()), topic))
            await self.conn.execute("""
                DELETE FROM turns WHERE actor=? AND id NOT IN
                (SELECT id FROM turns WHERE actor=? ORDER BY id DESC LIMIT 12)
            """, (actor, actor))

    async def reset(self, actor):
        async with self.lock:
            await self.clear_search_context(actor)
            await self.clear_media_list(actor)
            await self.conn.execute("DELETE FROM dialogue WHERE actor=?", (actor,))
            await self.conn.execute("DELETE FROM turns WHERE actor=?", (actor,))
            await self.conn.execute("DELETE FROM series_context WHERE actor=?", (actor,))
            await self.cancel(actor)

    async def last_series(self, actor):
        rows = await self.rows("SELECT title,year FROM series_context WHERE actor=?", (actor,))
        return dict(rows[0]) if rows else None

    async def remember_series(self, actor, series):
        await self.conn.execute("""
            INSERT INTO series_context(actor,title,year) VALUES (?,?,?)
            ON CONFLICT(actor) DO UPDATE SET title=excluded.title, year=excluded.year
        """, (actor, series["title"][:220], series.get("year")))

    async def propose(self, actor, operation, args, title, ttl):
        token = secrets.token_urlsafe(12)
        await self.conn.execute("INSERT INTO proposals VALUES (?,?,?,?,?,0,?,NULL)",
                                (token, actor, operation, encode(args), title, int(time.time()) + ttl))
        return token

    async def pending_confirmation(self, actor, token):
        rows = await self.rows("SELECT expires FROM proposals WHERE actor=? AND id=? AND phase=0 AND args IS NOT NULL",
                               (actor, token))
        return rows[0]["expires"] if rows else None

    async def confirm(self, actor, token, phase, message_id=None):
        async with aiosqlite.connect(self.path, isolation_level="IMMEDIATE") as conn:
            conn.row_factory = aiosqlite.Row
            now = int(time.time())
            async with conn.execute("""
                UPDATE proposals SET phase=CASE WHEN phase=0 AND json_extract(args,'$.delete_files')=1
                                            THEN 1 ELSE 2 END
                WHERE id=? AND actor=? AND phase=? AND expires>?
                RETURNING id,operation,args,title,phase
            """, (token, actor, phase, now)) as cursor:
                row = await cursor.fetchone()
            if row and row["phase"] == 2 and row["operation"] in ACQUISITION_OPERATIONS:
                data = json.loads(row["args"])
                plans = data["plans"] if row["operation"] in ACQUISITION_BATCH_OPERATIONS else [data]
                await conn.execute("""
                    INSERT INTO acquisition_jobs(id,actor,message_id,title,expires) VALUES (?,?,?,?,?)
                """, (token, actor, message_id, row["title"].partition("\n")[0][:220], now + 3 * 86400))
                await conn.executemany("INSERT INTO acquisition_steps(job_id,position,plan) VALUES (?,?,?)",
                                       [(token, position, encode(plan)) for position, plan in enumerate(plans)])
            await conn.commit()
        return dict(row) if row else None

    async def acquisition_steps(self, token):
        return [dict(row) for row in await self.rows("""
            SELECT * FROM acquisition_steps WHERE job_id=? ORDER BY position
        """, (token,))]

    async def update_acquisition_step(self, step, state, note="", *, download_id=None, started=None):
        await self.conn.execute("""
            UPDATE acquisition_steps SET state=?,note=?,download_id=COALESCE(?,download_id),
                                        started=COALESCE(?,started) WHERE job_id=? AND position=?
        """, (state, note[:320], download_id, started, step["job_id"], step["position"]))

    async def active_acquisitions(self):
        return [dict(row) for row in await self.rows("""
            SELECT job.*, proposal.operation FROM acquisition_jobs job LEFT JOIN proposals proposal ON proposal.id=job.id
            WHERE job.active=1 AND job.expires>? ORDER BY job.rowid LIMIT 48
        """, (int(time.time()),))]

    async def mark_acquisition_shown(self, job_id, text, done):
        await self.conn.execute("UPDATE acquisition_jobs SET shown=?,active=? WHERE id=?",
                                (text, int(not done), job_id))

    async def detach_acquisition_message(self, job_id):
        await self.conn.execute("UPDATE acquisition_jobs SET message_id=NULL WHERE id=?", (job_id,))

    async def finish_recovered_acquisition(self, job_id):
        await self.conn.execute("""
            UPDATE proposals SET phase=3,args=NULL,result='recovered'
            WHERE id=? AND phase=2 AND NOT EXISTS (
                SELECT 1 FROM acquisition_steps WHERE job_id=? AND state IN ('pending','sending')
            )
        """, (job_id, job_id))

    async def finish(self, token, result):
        await self.conn.execute("UPDATE proposals SET phase=3,args=NULL,result=? WHERE id=?", (result, token))

    async def cancel(self, actor, token=None):
        await self.conn.execute("""
            UPDATE proposals SET phase=4,args=NULL,result='cancelled'
            WHERE actor=? AND phase IN (0,1) AND (? IS NULL OR id=?)
        """, (actor, token, token))

    async def search_context(self, actor):
        rows = await self.rows("SELECT data FROM search_context WHERE actor=?", (actor,))
        return json.loads(rows[0]["data"]) if rows else None

    async def save_search_context(self, actor, context):
        await self.conn.execute("""
            INSERT INTO search_context VALUES (?,?) ON CONFLICT(actor) DO UPDATE SET data=excluded.data
        """, (actor, encode(context)))

    async def clear_search_context(self, actor):
        await self.conn.execute("DELETE FROM search_context WHERE actor=?", (actor,))

    async def media_list(self, actor):
        rows = await self.rows("SELECT data FROM media_lists WHERE actor=? AND expires>?", (actor, int(time.time())))
        return rows[0]["data"] if rows else None

    async def save_media_list(self, actor, data, expires):
        await self.conn.execute("""
            INSERT INTO media_lists VALUES (?,?,?) ON CONFLICT(actor) DO UPDATE SET data=excluded.data,expires=excluded.expires
        """, (actor, encode(data), expires))

    async def clear_media_list(self, actor):
        await self.conn.execute("DELETE FROM media_lists WHERE actor=?", (actor,))

    async def dialogue(self, actor):
        rows = await self.rows("SELECT topic,mode,media FROM dialogue WHERE actor=?", (actor,))
        if rows:
            row = rows[0]
            return Dialogue(row["topic"], row["mode"], MediaReference(**json.loads(row["media"])) if row["media"] else None)

    async def start_dialogue(self, actor, mode, *, topic=None, media=None):
        topic = topic or secrets.token_urlsafe(8)
        await self.conn.execute("""
            INSERT INTO dialogue VALUES (?,?,?,?)
            ON CONFLICT(actor) DO UPDATE SET topic=excluded.topic, mode=excluded.mode, media=excluded.media
        """, (actor, topic, mode, encode(asdict(media)) if media else None))
        return Dialogue(topic, mode, media)

    async def set_dialogue_media(self, actor, topic, media):
        await self.conn.execute("UPDATE dialogue SET media=? WHERE actor=? AND topic=?",
                                (encode(asdict(media)), actor, topic))

    async def preferences(self, actor):
        rows = await self.rows("SELECT data FROM preferences WHERE actor=?", (actor,))
        return json.loads(rows[0]["data"]) if rows else {}

    async def update_preferences(self, actor, changes):
        async with self.lock:
            prefs = {**await self.preferences(actor), **changes}
            await self.conn.execute("""
                INSERT INTO preferences VALUES (?,?) ON CONFLICT(actor) DO UPDATE SET data=excluded.data
            """, (actor, encode(prefs)))
            return prefs

    async def snapshot(self, kind):
        rows = await self.rows("SELECT data FROM snapshots WHERE kind=?", (kind,))
        return json.loads(rows[0]["data"]) if rows else None

    async def clear_snapshots(self, kinds):
        await self.conn.executemany("DELETE FROM snapshots WHERE kind=?", [(kind,) for kind in kinds])

    async def record_events(self, kind, current, messages):
        async with aiosqlite.connect(self.path, isolation_level="IMMEDIATE") as conn:
            await conn.execute("""
                INSERT INTO snapshots VALUES (?,?) ON CONFLICT(kind) DO UPDATE SET data=excluded.data
            """, (kind, encode(current)))
            await conn.executemany("INSERT INTO outbox(actor,category,message,at) VALUES (?,?,?,?)",
                                   [(actor, tag, msg, int(time.time())) for actor, tag, msg in messages])
            await conn.commit()

    async def digest(self, actor, period, message):
        async with aiosqlite.connect(self.path, isolation_level="IMMEDIATE") as conn:
            async with conn.execute("INSERT OR IGNORE INTO digests VALUES (?,?) RETURNING period",
                                    (actor, period)) as cursor:
                row = await cursor.fetchone()
            if row:
                await conn.execute("INSERT INTO outbox(actor,category,message,at) VALUES (?,?,?,?)",
                                   (actor, "summary", message, int(time.time())))
            await conn.commit()

    async def enqueue(self, actor, tag, message):
        async with self.lock:
            await self.conn.execute("INSERT INTO outbox(actor,category,message,at) VALUES (?,?,?,?)",
                                    (actor, tag, message, int(time.time())))

    async def pending_events(self, now):
        return await self.rows("SELECT * FROM outbox WHERE sent=0 AND retry_at<=? ORDER BY id LIMIT 250", (now,))

    async def finish_event(self, event_id):
        await self.conn.execute("UPDATE outbox SET sent=1 WHERE id=?", (event_id,))

    async def defer_event(self, event_id, after):
        await self.conn.execute("UPDATE outbox SET retry_at=? WHERE id=? AND sent=0", (after, event_id))

    async def track(self, actor, message_id, data):
        await self.conn.execute("INSERT OR REPLACE INTO tracking VALUES (?,?,?,'',?)",
                                (actor, message_id, encode(data), int(time.time()) + 3 * 86400))

    async def update_track(self, actor, message_id, stage, done):
        if done:
            await self.conn.execute("DELETE FROM tracking WHERE actor=? AND message_id=?", (actor, message_id))
        else:
            await self.conn.execute("UPDATE tracking SET stage=? WHERE actor=? AND message_id=?",
                                    (stage, actor, message_id))

    async def cleanup(self):
        now = int(time.time())
        async with self.lock:
            for sql, cutoff in (
                ("DELETE FROM media_lists WHERE expires<?", now),
                ("DELETE FROM acquisition_steps WHERE job_id IN (SELECT id FROM acquisition_jobs WHERE expires<?)", now),
                ("DELETE FROM acquisition_jobs WHERE expires<?", now),
                ("UPDATE proposals SET args=NULL WHERE expires<? AND args IS NOT NULL", now),
                ("DELETE FROM proposals WHERE expires<?", now - 30 * 86400),
                ("DELETE FROM turns WHERE at<?", now - 30 * 86400),
                ("DELETE FROM tracking WHERE expires<?", now),
                ("DELETE FROM outbox WHERE at<?", now - 14 * 86400),
            ):
                await self.conn.execute(sql, (cutoff,))
            await self.conn.execute("DELETE FROM digests WHERE substr(period,1,10)<date('now','-90 days')")
