"""Unified SQLite player identity, roster, scan, and statistics store."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import unicodedata
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

SCHEMA_VERSION = 14

GRENADE_STEPS = ("20:00", "20:25", "20:50", "21:20", "21:40")


def grenade_summary(stats: dict[str, Any], stage_count: int, *, final: bool = False):
    """Only adjacent measurements define a stage; endpoints define the total."""
    values = [stats.get(key) for key in GRENADE_STEPS[:stage_count + 1]]

    def difference(left, right):
        if left is None or right is None:
            return None
        delta = int(right) - int(left)
        return delta if delta >= 0 else None

    stages = [difference(a, b) for a, b in zip(values, values[1:])]
    measured = [value for value in values if value is not None]
    end = values[-1] if final else next((v for v in reversed(values[1:]) if v is not None), None)
    total = difference(values[0], end)
    if any(b < a for a, b in zip(measured, measured[1:])):
        total = None  # a reset of the lifetime counter invalidates the interval
    return stages, total


def validate_grenade_total(stages, total) -> None:
    known = [v for v in stages if v is not None]
    if len(known) == len(stages):
        if total != sum(known):
            raise ValueError("ИТОГ does not equal stage deltas")
    elif total is not None and total < sum(known):
        raise ValueError("ИТОГ is smaller than known stage deltas")


def parse_match_date(value: str) -> str:
    """Parse a KV date without relying on the system locale."""
    text = str(value or "").strip()
    for fmt in ("%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError("Укажите реальную дату: 19.08.26, 19.08.2026 или 2026-08-19")


def _match_date_from_timestamp(value: str) -> str | None:
    text = str(value or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.date().isoformat()


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS players(
 id INTEGER PRIMARY KEY,
 canonical_nick TEXT NOT NULL COLLATE NOCASE UNIQUE,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS discord_bindings(
 discord_id TEXT PRIMARY KEY,
 player_id INTEGER NOT NULL REFERENCES players(id),
 discord_name TEXT,
 discord_username TEXT,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS player_aliases(
 alias TEXT PRIMARY KEY COLLATE NOCASE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS player_guilds(
 player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
 guild_id INTEGER NOT NULL,
 PRIMARY KEY(player_id, guild_id)
);
CREATE TABLE IF NOT EXISTS fuzzy_exclusions(
 normalized_nick TEXT NOT NULL,
 guild_id INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(normalized_nick, guild_id)
);
CREATE TABLE IF NOT EXISTS grenade_stats(
 player_id INTEGER NOT NULL REFERENCES players(id),
 stat_key TEXT NOT NULL,
 value INTEGER NOT NULL,
 PRIMARY KEY(player_id, stat_key)
);
CREATE TABLE IF NOT EXISTS scans(
 id INTEGER PRIMARY KEY, stage INTEGER, map TEXT NOT NULL, guild_id INTEGER, channel_id INTEGER, user_id INTEGER NOT NULL, scanned_at TEXT NOT NULL, source_filename TEXT NOT NULL, content_fingerprint TEXT, match_date TEXT
);
CREATE TABLE IF NOT EXISTS scan_players(
 id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE, place INTEGER NOT NULL, nick TEXT NOT NULL, kills INTEGER NOT NULL, deaths INTEGER NOT NULL, assists INTEGER NOT NULL, score INTEGER, player_id INTEGER REFERENCES players(id)
);
CREATE INDEX IF NOT EXISTS idx_scan_players_nick ON scan_players(nick COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_scan_players_scan_id ON scan_players(scan_id);
CREATE TABLE IF NOT EXISTS voice_stats(
 source_key TEXT NOT NULL,
 discord_id TEXT NOT NULL,
 player_id INTEGER REFERENCES players(id),
 seconds REAL NOT NULL CHECK(seconds >= 0),
 session_date TEXT,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(source_key, discord_id)
);
CREATE INDEX IF NOT EXISTS idx_voice_stats_player_id ON voice_stats(player_id);
CREATE TABLE IF NOT EXISTS grenade_session_stats(
 source_key TEXT NOT NULL,
 player_id INTEGER NOT NULL REFERENCES players(id),
 stat_key TEXT NOT NULL,
 value INTEGER NOT NULL CHECK(value >= 0),
 match_date TEXT,
 guild_id INTEGER,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(source_key, player_id, stat_key)
);
CREATE INDEX IF NOT EXISTS idx_grenade_session_date ON grenade_session_stats(match_date, guild_id);
CREATE TABLE IF NOT EXISTS kv_daily_reports(
 id INTEGER PRIMARY KEY,
 match_date TEXT NOT NULL,
 guild_id INTEGER NOT NULL DEFAULT 0,
 source_path TEXT NOT NULL,
 source_sha256 TEXT NOT NULL,
 source_mtime_ns INTEGER,
 format_version INTEGER NOT NULL DEFAULT 1,
 stage_count INTEGER NOT NULL CHECK(stage_count IN (3,4)),
 generated_at_text TEXT,
 imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(source_path, guild_id)
);
CREATE TABLE IF NOT EXISTS kv_daily_players(
 report_id INTEGER NOT NULL REFERENCES kv_daily_reports(id) ON DELETE CASCADE,
 row_no INTEGER NOT NULL,
 player_id INTEGER REFERENCES players(id),
 raw_nick TEXT NOT NULL,
 discord_username TEXT,
 squad_label TEXT,
 voice_seconds INTEGER CHECK(voice_seconds IS NULL OR voice_seconds >= 0),
 attended INTEGER CHECK(attended IS NULL OR attended IN (0,1)),
 total_grenades INTEGER CHECK(total_grenades IS NULL OR total_grenades >= 0),
 PRIMARY KEY(report_id, row_no)
);
CREATE TABLE IF NOT EXISTS kv_daily_grenade_stages(
 report_id INTEGER NOT NULL,
 row_no INTEGER NOT NULL,
 stage_no INTEGER NOT NULL CHECK(stage_no BETWEEN 1 AND 4),
 grenades INTEGER CHECK(grenades IS NULL OR grenades >= 0),
 PRIMARY KEY(report_id, row_no, stage_no),
 FOREIGN KEY(report_id, row_no) REFERENCES kv_daily_players(report_id, row_no) ON DELETE CASCADE
);
-- Архив дней КВ: день скрыт из списков и статистики, данные остаются и возвращаются кнопкой в панели.
CREATE TABLE IF NOT EXISTS archived_days(
 match_date TEXT NOT NULL PRIMARY KEY,
 archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_kv_reports_date_guild ON kv_daily_reports(match_date, guild_id);
CREATE INDEX IF NOT EXISTS idx_kv_players_player ON kv_daily_players(player_id, report_id);

-- v10: DB-authoritative bot state. JSON is only an import/export format.
CREATE TABLE IF NOT EXISTS bot_guild_config(
 guild_id INTEGER PRIMARY KEY,
 log_channel_id INTEGER,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS guild_voice_channels(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 channel_id INTEGER NOT NULL,
 position INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(guild_id, channel_id), UNIQUE(guild_id, position)
);
CREATE TABLE IF NOT EXISTS guild_access_roles(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 role_id INTEGER NOT NULL,
 PRIMARY KEY(guild_id, role_id)
);
CREATE TABLE IF NOT EXISTS squad_names(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 squad_id INTEGER NOT NULL,
 name TEXT NOT NULL,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(guild_id, squad_id)
);
CREATE TABLE IF NOT EXISTS roster_memberships(
 id INTEGER PRIMARY KEY,
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 squad_id INTEGER,
 slot INTEGER,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 deactivated_at TEXT,
 UNIQUE(guild_id, player_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_roster_active_slot
 ON roster_memberships(guild_id, squad_id, slot)
 WHERE active=1 AND squad_id IS NOT NULL AND slot IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_roster_guild_active_squad
 ON roster_memberships(guild_id, active, squad_id, slot);
CREATE INDEX IF NOT EXISTS idx_roster_player ON roster_memberships(player_id);
-- v11: an explicit /remove is durable and cannot be undone by Excel refresh.
CREATE TABLE IF NOT EXISTS roster_removals(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 removed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 reason TEXT NOT NULL DEFAULT 'explicit_remove',
 PRIMARY KEY(guild_id, player_id)
);
CREATE INDEX IF NOT EXISTS idx_roster_removals_player ON roster_removals(player_id);
CREATE TABLE IF NOT EXISTS runtime_sessions(
 id INTEGER PRIMARY KEY,
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 session_date TEXT NOT NULL,
 grenade_date TEXT,
 active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1)),
 finished INTEGER NOT NULL DEFAULT 0 CHECK(finished IN (0,1)),
 last_grenade_step TEXT,
 skipped_grenade_steps_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(skipped_grenade_steps_json)),
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(guild_id, session_date)
);
CREATE INDEX IF NOT EXISTS idx_runtime_sessions_current
 ON runtime_sessions(guild_id, session_date DESC);
CREATE TABLE IF NOT EXISTS session_roster(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 discord_id TEXT,
 game_nick TEXT NOT NULL,
 squad_id INTEGER,
 slot INTEGER,
 squad_label TEXT,
 PRIMARY KEY(session_id, player_id)
);
CREATE TABLE IF NOT EXISTS attendance(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 came INTEGER NOT NULL DEFAULT 0 CHECK(came IN (0,1)),
 in_voice INTEGER NOT NULL DEFAULT 0 CHECK(in_voice IN (0,1)),
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(session_id, player_id)
);
CREATE TABLE IF NOT EXISTS discord_message_refs(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 ref_kind TEXT NOT NULL,
 channel_id INTEGER,
 message_id INTEGER,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(guild_id, ref_kind)
);
CREATE TABLE IF NOT EXISTS session_maps(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 position INTEGER NOT NULL CHECK(position >= 0),
 map_name TEXT NOT NULL,
 PRIMARY KEY(session_id, position)
);
CREATE TABLE IF NOT EXISTS absent_dm_deliveries(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 discord_id TEXT NOT NULL,
 player_id INTEGER REFERENCES players(id),
 status TEXT NOT NULL DEFAULT 'sent' CHECK(status IN ('sent','failed','missing')),
 delivered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 error_text TEXT,
 PRIMARY KEY(session_id, discord_id)
);
CREATE INDEX IF NOT EXISTS idx_absent_dm_player ON absent_dm_deliveries(player_id, session_id);
CREATE TABLE IF NOT EXISTS live_grenade_state(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 player_id INTEGER NOT NULL REFERENCES players(id),
 step_id TEXT NOT NULL,
 value INTEGER NOT NULL CHECK(value >= 0),
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(session_id, player_id, step_id)
);
CREATE INDEX IF NOT EXISTS idx_live_grenade_session_step ON live_grenade_state(session_id, step_id);
CREATE TABLE IF NOT EXISTS voice_checkpoints(
 session_id INTEGER NOT NULL REFERENCES runtime_sessions(id) ON DELETE CASCADE,
 discord_id TEXT NOT NULL,
 player_id INTEGER REFERENCES players(id),
 seconds REAL NOT NULL DEFAULT 0 CHECK(seconds >= 0),
 state_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(state_json)),
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(session_id, discord_id)
);
CREATE INDEX IF NOT EXISTS idx_voice_checkpoint_player ON voice_checkpoints(player_id, session_id);
-- v14: первый заход игрока в войс явки за день КВ. joined_at — ISO-время МСК
-- (2026-11-14T19:39:12+03:00). Пишет бот один раз за день, читает страница «Заход войс».
CREATE TABLE IF NOT EXISTS voice_join_times(
 guild_id INTEGER NOT NULL,
 match_date TEXT NOT NULL,
 player_id INTEGER NOT NULL REFERENCES players(id),
 joined_at TEXT NOT NULL,
 PRIMARY KEY(guild_id, match_date, player_id)
);
CREATE INDEX IF NOT EXISTS idx_voice_join_date ON voice_join_times(match_date);
CREATE INDEX IF NOT EXISTS idx_voice_join_player ON voice_join_times(player_id);
CREATE TABLE IF NOT EXISTS bot_kv_state(
 guild_id INTEGER NOT NULL REFERENCES bot_guild_config(guild_id) ON DELETE CASCADE,
 state_key TEXT NOT NULL,
 value_json TEXT NOT NULL CHECK(json_valid(value_json)),
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(guild_id, state_key)
);
"""


def _display_nick(value: str) -> str:
    """Preserve spelling while normalizing Unicode and insignificant whitespace."""
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).strip().split())


def _norm(value: str) -> str:
    return _display_nick(value).casefold()


def damerau_levenshtein(left: str, right: str) -> int:
    """Unicode-aware optimal-string-alignment edit distance."""
    left, right = _norm(left), _norm(right)
    rows = [[0] * (len(right) + 1) for _ in range(len(left) + 1)]
    for i in range(len(left) + 1):
        rows[i][0] = i
    for j in range(len(right) + 1):
        rows[0][j] = j
    for i in range(1, len(left) + 1):
        for j in range(1, len(right) + 1):
            rows[i][j] = min(
                rows[i - 1][j] + 1,
                rows[i][j - 1] + 1,
                rows[i - 1][j - 1] + (left[i - 1] != right[j - 1]),
            )
            if i > 1 and j > 1 and left[i - 1] == right[j - 2] and left[i - 2] == right[j - 1]:
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[-1][-1]


def _fuzzy_limit(normalized_nick: str) -> int:
    length = len(normalized_nick)
    if length < 5:
        return 0
    if length < 8:
        return 1
    return 2


_OCR_HOMOGLYPHS = str.maketrans({
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h",
    "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
    "ё": "e", "й": "u", "з": "3",
    "l": "i", "1": "i", "|": "i", "0": "o",
})


def _ocr_skeleton(value: str) -> str:
    return _norm(value).translate(_OCR_HOMOGLYPHS)


def same_character_nick(left: str, right: str) -> bool:
    """True, если два ника — один и тот же персонаж STALCRAFT (с поправкой на регистр и опечатки OCR),
    а не другой аккаунт / твинк."""
    a, b = _norm(left), _norm(right)
    if not a or not b:
        return False
    if a == b:
        return True
    limit = max(_fuzzy_limit(a), _fuzzy_limit(b))
    if limit and damerau_levenshtein(a, b) <= limit:
        return True
    sa, sb = _ocr_skeleton(a), _ocr_skeleton(b)
    if sa == sb:
        return True
    skel_limit = 3 if min(len(sa), len(sb)) >= 10 else limit
    return bool(skel_limit and damerau_levenshtein(sa, sb) <= skel_limit)


class PlayerMatch(NamedTuple):
    player_id: int | None
    method: str
    distance: int | None = None
    second_distance: int | None = None


def _is_fuzzy_excluded(con: sqlite3.Connection, nickname: str, guild_id: int | None) -> bool:
    key = _norm(nickname)
    gids = (0, int(guild_id)) if guild_id is not None else (0,)
    placeholders = ",".join("?" for _ in gids)
    return con.execute(
        f"SELECT 1 FROM fuzzy_exclusions WHERE normalized_nick=? AND guild_id IN ({placeholders})",
        (key, *gids),
    ).fetchone() is not None


def match_player_in_connection(
    con: sqlite3.Connection, nickname: str, guild_id: int | None = None,
) -> PlayerMatch:
    """Resolve only against the curated roster; never learn from old OCR rows."""
    key = _norm(nickname)
    if not key:
        return PlayerMatch(None, "empty")
    exact = _identity_ids(con, nickname)
    if len(exact) == 1:
        return PlayerMatch(next(iter(exact)), "exact", 0)
    if len(exact) > 1:
        return PlayerMatch(None, "exact-conflict", 0)
    if _is_fuzzy_excluded(con, nickname, guild_id):
        return PlayerMatch(None, "excluded")
    limit = _fuzzy_limit(key)
    if limit == 0:
        return PlayerMatch(None, "too-short")

    params: tuple[Any, ...] = ()
    scope = ""
    if guild_id is not None:
        scope = " WHERE EXISTS (SELECT 1 FROM player_guilds pg WHERE pg.player_id=p.id AND pg.guild_id=?)"
        params = (int(guild_id),)
    names: dict[int, list[str]] = {}
    for row in con.execute(
        "SELECT p.id,p.canonical_nick FROM players p" + scope, params
    ):
        names.setdefault(int(row["id"]), []).append(str(row["canonical_nick"]))
    if names:
        placeholders = ",".join("?" for _ in names)
        for row in con.execute(
            f"SELECT player_id,alias FROM player_aliases WHERE player_id IN ({placeholders})",
            tuple(names),
        ):
            names[int(row["player_id"])].append(str(row["alias"]))
    ranked = sorted(
        (min(damerau_levenshtein(key, candidate) for candidate in candidates), pid)
        for pid, candidates in names.items()
    )
    if not ranked or ranked[0][0] > limit:
        return PlayerMatch(None, "no-close-candidate", ranked[0][0] if ranked else None)
    best_distance, best_id = ranked[0]
    second_distance = ranked[1][0] if len(ranked) > 1 else None
    # A two-edit gap is deliberate: distance 1 versus 2 is too risky for real close names.
    if second_distance is not None and second_distance < best_distance + 2:
        return PlayerMatch(None, "ambiguous", best_distance, second_distance)
    return PlayerMatch(best_id, "fuzzy", best_distance, second_distance)


def _identity_ids(con: sqlite3.Connection, nickname: str) -> set[int]:
    key = _norm(nickname)
    if not key:
        return set()
    ids: set[int] = set()
    for row in con.execute("SELECT id,canonical_nick FROM players"):
        if _norm(row["canonical_nick"]) == key:
            ids.add(int(row["id"]))
    for row in con.execute("SELECT alias,player_id FROM player_aliases"):
        if _norm(row["alias"]) == key:
            ids.add(int(row["player_id"]))
    return ids


def _merge_player(con: sqlite3.Connection, survivor: int, duplicate: int) -> None:
    """Merge a proven same-identity duplicate without multiplying statistics."""
    if survivor == duplicate:
        return
    con.execute("UPDATE discord_bindings SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("UPDATE scan_players SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("UPDATE voice_stats SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("UPDATE kv_daily_players SET player_id=? WHERE player_id=?", (survivor, duplicate))
    # заход в войс: при совпадении дня остаётся более раннее время
    for row in list(con.execute("SELECT guild_id,match_date,joined_at FROM voice_join_times WHERE player_id=?",
                                (duplicate,))):
        con.execute("""INSERT INTO voice_join_times(guild_id,match_date,player_id,joined_at) VALUES(?,?,?,?)
            ON CONFLICT(guild_id,match_date,player_id) DO UPDATE SET
            joined_at=MIN(voice_join_times.joined_at,excluded.joined_at)""",
            (row["guild_id"], row["match_date"], survivor, row["joined_at"]))
    con.execute("DELETE FROM voice_join_times WHERE player_id=?", (duplicate,))
    for row in con.execute("SELECT guild_id,removed_at,reason FROM roster_removals WHERE player_id=?", (duplicate,)):
        con.execute("""INSERT INTO roster_removals(guild_id,player_id,removed_at,reason)
            VALUES(?,?,?,?) ON CONFLICT(guild_id,player_id) DO UPDATE SET
            removed_at=MIN(roster_removals.removed_at,excluded.removed_at)""",
            (row["guild_id"], survivor, row["removed_at"], row["reason"]))
    con.execute("DELETE FROM roster_removals WHERE player_id=?", (duplicate,))
    for row in con.execute("SELECT stat_key,value FROM grenade_stats WHERE player_id=?", (duplicate,)):
        con.execute("""INSERT INTO grenade_stats(player_id,stat_key,value) VALUES(?,?,?)
                       ON CONFLICT(player_id,stat_key) DO UPDATE SET value=MAX(value,excluded.value)""",
                    (survivor, row["stat_key"], row["value"]))
    con.execute("DELETE FROM grenade_stats WHERE player_id=?", (duplicate,))
    for row in con.execute("SELECT guild_id FROM player_guilds WHERE player_id=?", (duplicate,)):
        con.execute("INSERT OR IGNORE INTO player_guilds(player_id,guild_id) VALUES(?,?)",
                    (survivor, row["guild_id"]))
    con.execute("DELETE FROM player_guilds WHERE player_id=?", (duplicate,))
    con.execute("UPDATE player_aliases SET player_id=? WHERE player_id=?", (survivor, duplicate))
    # шмот (таблицу создаёт админ-панель): записи оставшегося игрока главнее, недостающие слоты переезжают
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='player_gear'").fetchone():
        con.execute("UPDATE OR IGNORE player_gear SET player_id=? WHERE player_id=?", (survivor, duplicate))
        con.execute("DELETE FROM player_gear WHERE player_id=?", (duplicate,))
    con.execute("DELETE FROM players WHERE id=?", (duplicate,))


class NicknameConflict(ValueError):
    """The nickname belongs to an active roster member bound to a different Discord account."""

    def __init__(self, nickname: str, discord_id: str | int | None = None):
        super().__init__(f"nickname {nickname!r} belongs to another player")
        self.nickname = nickname
        self.discord_id = None if discord_id is None else str(discord_id)


def _merge_player_everywhere(con: sqlite3.Connection, survivor: int, duplicate: int,
                             *, final_nick: str | None = None) -> None:
    """Merge a duplicate identity including roster-board and live-session rows.

    ``_merge_player`` only moves statistics. A player created from the admin
    board also owns roster/live rows that would block deleting it (FOREIGN KEY),
    so those are carried over first and the old spelling stays resolvable.
    """
    if survivor == duplicate:
        return
    dup = con.execute("SELECT canonical_nick FROM players WHERE id=?", (duplicate,)).fetchone()
    if dup is None:
        return
    keep = con.execute("SELECT canonical_nick FROM players WHERE id=?", (survivor,)).fetchone()
    skip = {_norm(final_nick or "")}
    if keep is not None:
        skip.add(_norm(keep[0]))
    if _norm(dup[0]) not in skip:
        con.execute("INSERT OR IGNORE INTO player_aliases(alias,player_id) VALUES(?,?)", (dup[0], survivor))

    # Roster membership is unique per (guild, player): the survivor's own position
    # wins, the duplicate's position is used only when the survivor has none.
    for row in list(con.execute(
            "SELECT id,guild_id,squad_id,slot,active FROM roster_memberships WHERE player_id=?", (duplicate,))):
        mine = con.execute("SELECT id,squad_id,slot,active FROM roster_memberships WHERE guild_id=? AND player_id=?",
                           (row["guild_id"], survivor)).fetchone()
        dup_has_place = bool(row["active"]) and row["squad_id"] is not None and row["slot"] is not None
        if mine is None:
            con.execute("UPDATE roster_memberships SET player_id=? WHERE id=?", (survivor, row["id"]))
            continue
        mine_has_place = bool(mine["active"]) and mine["squad_id"] is not None and mine["slot"] is not None
        con.execute("DELETE FROM roster_memberships WHERE id=?", (row["id"],))
        if dup_has_place and not mine_has_place:
            con.execute("""UPDATE roster_memberships SET squad_id=?,slot=?,active=1,deactivated_at=NULL,
                updated_at=CURRENT_TIMESTAMP WHERE id=?""", (row["squad_id"], row["slot"], mine["id"]))

    con.execute("UPDATE OR IGNORE session_roster SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("DELETE FROM session_roster WHERE player_id=?", (duplicate,))
    for row in list(con.execute("SELECT session_id,came,in_voice FROM attendance WHERE player_id=?", (duplicate,))):
        con.execute("""INSERT INTO attendance(session_id,player_id,came,in_voice) VALUES(?,?,?,?)
            ON CONFLICT(session_id,player_id) DO UPDATE SET came=MAX(came,excluded.came),
            in_voice=MAX(in_voice,excluded.in_voice),updated_at=CURRENT_TIMESTAMP""",
            (row["session_id"], survivor, row["came"], row["in_voice"]))
    con.execute("DELETE FROM attendance WHERE player_id=?", (duplicate,))
    con.execute("UPDATE OR IGNORE live_grenade_state SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("DELETE FROM live_grenade_state WHERE player_id=?", (duplicate,))
    con.execute("UPDATE absent_dm_deliveries SET player_id=? WHERE player_id=?", (survivor, duplicate))
    con.execute("UPDATE voice_checkpoints SET player_id=? WHERE player_id=?", (survivor, duplicate))
    for row in list(con.execute("""SELECT source_key,stat_key,value,match_date,guild_id
            FROM grenade_session_stats WHERE player_id=?""", (duplicate,))):
        con.execute("""INSERT INTO grenade_session_stats(source_key,player_id,stat_key,value,match_date,guild_id)
            VALUES(?,?,?,?,?,?) ON CONFLICT(source_key,player_id,stat_key) DO UPDATE SET
            value=MAX(value,excluded.value)""",
            (row["source_key"], survivor, row["stat_key"], row["value"], row["match_date"], row["guild_id"]))
    con.execute("DELETE FROM grenade_session_stats WHERE player_id=?", (duplicate,))
    _merge_player(con, survivor, duplicate)


def _reconcile_unicode_identities(con: sqlite3.Connection) -> None:
    """Merge legacy players connected by equal Unicode-casefolded names/aliases."""
    parent: dict[int, int] = {}

    def find(value: int) -> int:
        parent.setdefault(value, value)
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: int, right: int) -> None:
        left, right = find(left), find(right)
        if left != right:
            parent[max(left, right)] = min(left, right)

    owners: dict[str, int] = {}
    identities = [(int(r["id"]), str(r["canonical_nick"]))
                  for r in con.execute("SELECT id,canonical_nick FROM players")]
    identities += [(int(r["player_id"]), str(r["alias"]))
                   for r in con.execute("SELECT player_id,alias FROM player_aliases")]
    for player_id, name in identities:
        key = _norm(name)
        if not key:
            continue
        if key in owners:
            union(owners[key], player_id)
        else:
            owners[key] = player_id
    groups: dict[int, list[int]] = {}
    for player_id in parent:
        groups.setdefault(find(player_id), []).append(player_id)
    for ids in groups.values():
        survivor = min(ids)
        for duplicate in sorted(ids):
            _merge_player_everywhere(con, survivor, duplicate)


def not_archived(column: str) -> str:
    """SQL-условие «этот день КВ не в архиве» (NULL-безопасно, колонка — например s.match_date)."""
    return f"NOT EXISTS (SELECT 1 FROM archived_days _arch WHERE _arch.match_date={column})"


# ---------------------------------------------------------------------------
# Кто «реально играл» в день КВ — по табу.
# Таб привязывается к дню уже после КВ, поэтому отчёт гранат/войса (kv_daily_*) всегда пишется
# на весь состав. Как только к дню привязан таб, в статистику этого дня идут только игроки с таба:
# остальных (не играли) в статистике нет — ни в днях, ни в гранатах, ни в войсе, ни в EFF.
# Их строки в базе остаются нетронутыми (это и есть «архив»): удалили/поправили таб, добавили
# игроку алиас — и он сразу возвращается. Дни без таба считаются как раньше, по всему отчёту.
# ---------------------------------------------------------------------------
def tab_nicks_by_day(con: sqlite3.Connection, match_date: str | None = None) -> dict[str, dict[int, list[str]]]:
    """match_date → {player_id: [ник на табе, ...]} для всех опознанных строк табов.

    Непривязанные строки (player_id IS NULL) резолвятся только если этот игрок ещё не присутствует
    в том же самом табе отдельной привязанной строкой (чтобы чужой человек на общем твинке не склеивался с мейном).
    """
    sql = """SELECT s.id AS scan_id, s.match_date AS day, sp.player_id AS pid, sp.nick AS nick
             FROM scan_players sp JOIN scans s ON s.id=sp.scan_id
             WHERE s.match_date IS NOT NULL"""
    params: tuple[Any, ...] = ()
    if match_date is not None:
        sql += " AND s.match_date=?"
        params = (match_date,)
    raw_rows = con.execute(sql, params).fetchall()
    bound_in_scan: dict[int, set[int]] = {}
    for row in raw_rows:
        if row["pid"] is not None:
            bound_in_scan.setdefault(int(row["scan_id"]), set()).add(int(row["pid"]))
    by_day: dict[str, dict[int, list[str]]] = {}
    resolved: dict[str, int | None] = {}
    has_players = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='players'"
    ).fetchone() is not None
    for row in raw_rows:
        pid = row["pid"]
        nick = str(row["nick"] or "")
        scan_id = int(row["scan_id"])
        if pid is None and has_players:
            if nick not in resolved:
                resolved[nick] = resolve_player_id_in_connection(con, nick)
            cand = resolved[nick]
            if cand is not None and cand not in bound_in_scan.get(scan_id, set()):
                pid = cand
                bound_in_scan.setdefault(scan_id, set()).add(int(pid))
        if pid is not None:
            nicks = by_day.setdefault(str(row["day"]), {}).setdefault(int(pid), [])
            if nick and nick not in nicks:
                nicks.append(nick)
    return by_day


def tab_roster_by_day(con: sqlite3.Connection, match_date: str | None = None) -> dict[str, set[int]]:
    """match_date → id игроков, найденных на табах этого дня (по одному дню, если дата задана).

    Строки таба без привязки (player_id IS NULL) сверяются по нику так же, как на странице дня
    в админ-панели. Дни, где ни один ник таба не опознан, в результат не попадают: такой «пустой»
    таб не должен скрывать весь состав.
    """
    return {day: set(players) for day, players in tab_nicks_by_day(con, match_date).items() if players}


def twink_unscanned_by_report_row(
    con: sqlite3.Connection,
    match_date: str | None = None,
    *,
    tab_nicks: dict[str, dict[int, list[str]]] | None = None,
) -> dict[tuple[int, int], list[str]]:
    """{(report_id, row_no): [ник_твинка_на_табе, ...]} для строк отчёта с total_grenades=0,
    где гранаты сканировались с мейна, а на табе дня игрок был только с другого аккаунта (твинка)."""
    kv_cols = {r[1] for r in con.execute("PRAGMA table_info(kv_daily_players)")}
    if not {"report_id", "row_no", "player_id", "raw_nick", "total_grenades"} <= kv_cols:
        return {}
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv_daily_reports'").fetchone() is None:
        return {}
    if tab_nicks is None:
        tab_nicks = tab_nicks_by_day(con, match_date)
    if not tab_nicks:
        return {}
    has_players = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='players'"
    ).fetchone() is not None
    join_players = "LEFT JOIN players p ON p.id=k.player_id" if has_players else ""
    canon_col = "p.canonical_nick" if has_players else "NULL"
    sql = f"""SELECT r.id AS report_id, r.match_date AS day, k.row_no AS row_no,
                     k.player_id AS pid, k.raw_nick AS raw_nick, {canon_col} AS canonical_nick
              FROM kv_daily_reports r
              JOIN kv_daily_players k ON k.report_id=r.id
              {join_players}
              WHERE k.total_grenades=0"""
    params: tuple[Any, ...] = ()
    if match_date is not None:
        sql += " AND r.match_date=?"
        params = (match_date,)
    out: dict[tuple[int, int], list[str]] = {}
    resolved: dict[str, int | None] = {}
    for row in con.execute(sql, params).fetchall():
        pid = row["pid"]
        raw_nick = str(row["raw_nick"] or "").strip()
        if pid is None and has_players and raw_nick:
            if raw_nick not in resolved:
                resolved[raw_nick] = resolve_player_id_in_connection(con, raw_nick)
            pid = resolved[raw_nick]
        if pid is None:
            continue
        nicks = tab_nicks.get(str(row["day"]), {}).get(int(pid))
        if not nicks:
            continue
        scanned = raw_nick or str(row["canonical_nick"] or "").strip()
        if not scanned:
            continue
        if not any(same_character_nick(scanned, tn) for tn in nicks):
            out[(int(row["report_id"]), int(row["row_no"]))] = list(nicks)
    return out


def prepare_tab_filter(con: sqlite3.Connection) -> None:
    """Заполнить на этом соединении временные таблицы kv_tab_roster и kv_twink_unscanned.

    Нужна перед любым SQL с played_filter() / effective_grenades_sql(); таблицы живут только на этом соединении.
    """
    by_day = tab_nicks_by_day(con)
    con.execute("CREATE TEMP TABLE IF NOT EXISTS kv_tab_roster("
                "match_date TEXT NOT NULL, player_id INTEGER NOT NULL, PRIMARY KEY(match_date, player_id))")
    con.execute("DELETE FROM kv_tab_roster")
    con.executemany(
        "INSERT INTO kv_tab_roster(match_date, player_id) VALUES(?,?)",
        [(day, pid) for day, ids in by_day.items() for pid in sorted(ids)],
    )
    twinks = twink_unscanned_by_report_row(con, tab_nicks=by_day)
    con.execute("CREATE TEMP TABLE IF NOT EXISTS kv_twink_unscanned("
                "report_id INTEGER NOT NULL, row_no INTEGER NOT NULL, PRIMARY KEY(report_id, row_no))")
    con.execute("DELETE FROM kv_twink_unscanned")
    if twinks:
        con.executemany(
            "INSERT INTO kv_twink_unscanned(report_id, row_no) VALUES(?,?)",
            sorted(twinks),
        )


def effective_grenades_sql(report_col: str, row_no_col: str, total_col: str) -> str:
    """SQL-выражение гранат: NULL («не отсканировано»), если в отчёте 0 с мейна, а на табе дня был твинк."""
    return (f"(CASE WHEN EXISTS (SELECT 1 FROM kv_twink_unscanned _tu "
            f"WHERE _tu.report_id={report_col} AND _tu.row_no={row_no_col}) "
            f"THEN NULL ELSE {total_col} END)")


def played_filter(date_col: str, player_col: str) -> str:
    """SQL-условие «игрок играл в этот день»: у дня нет таба или игрок есть на табе.

    Строки kv_daily_players без player_id при наличии таба считаются не игравшими.
    Требует prepare_tab_filter(con) на том же соединении.
    """
    return (f"(NOT EXISTS (SELECT 1 FROM kv_tab_roster _tr0 WHERE _tr0.match_date={date_col}) "
            f"OR EXISTS (SELECT 1 FROM kv_tab_roster _tr1 "
            f"WHERE _tr1.match_date={date_col} AND _tr1.player_id={player_col}))")


# ---------------------------------------------------------------------------
# Перепривязка строк табов к игрокам.
# Игрок у строки таба выбирается один раз — при загрузке скриншота (по нику). Если ник потом сменил
# владельца (старый игрок сел на другой ник, а старым ником стал играть новый человек), уже сохранённые
# табы остаются у прежнего игрока. Здесь — ручная перепривязка ОДНОГО дня (или одного таба):
#   · меняется только scan_players.player_id; цифры таба, отчёты, войс, составы не трогаются;
#   · ничего не сливается и не удаляется; другие дни не затрагиваются;
#   · меняются только однозначные совпадения ника (точный ник/алиас); нечёткие и неопознанные строки остаются;
#   · каждая смена пишется в журнал scan_relink_log, пачку можно откатить.
# ---------------------------------------------------------------------------
def _ensure_relink_log(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS scan_relink_log(
        id INTEGER PRIMARY KEY, batch TEXT NOT NULL, scan_player_id INTEGER NOT NULL,
        old_player_id INTEGER, new_player_id INTEGER NOT NULL,
        match_date TEXT NOT NULL, nick TEXT NOT NULL,
        created_at TEXT NOT NULL, undone_at TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_relink_log_batch ON scan_relink_log(batch)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_relink_log_day ON scan_relink_log(match_date)")


def _now_msk() -> str:
    return datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")


def plan_scan_relink(con: sqlite3.Connection, match_date: str, scan_id: int | None = None) -> dict[str, Any]:
    """Что изменится при перепривязке табов дня (или одного таба). Ничего не пишет.

    Ник строки сверяется с игроками ТОЧНО (основной ник или алиас, без нечёткого поиска):
      · один владелец            → строка идёт к нему;
      · основной ник у одного, а такой же алиас ещё у других → отдаём основному (conflict=True);
      · иначе (ника нет / владельцев несколько) → строка остаётся как есть.
    Результат: groups (одна группа = один ник «было → станет»), unchanged (уже верно), kept (оставлены).
    """
    day = parse_match_date(match_date)
    sql = """SELECT sp.id, sp.nick, sp.player_id FROM scan_players sp
             JOIN scans s ON s.id=sp.scan_id WHERE s.match_date=?"""
    params: list[Any] = [day]
    if scan_id is not None:
        sql += " AND s.id=?"
        params.append(int(scan_id))
    rows = con.execute(sql + " ORDER BY s.id, sp.place", tuple(params)).fetchall()

    names: dict[int, str] = {}
    canon: dict[str, set[int]] = {}
    alias: dict[str, set[int]] = {}
    for row in con.execute("SELECT id,canonical_nick FROM players"):
        names[int(row["id"])] = str(row["canonical_nick"])
        canon.setdefault(_norm(row["canonical_nick"]), set()).add(int(row["id"]))
    for row in con.execute("SELECT alias,player_id FROM player_aliases"):
        alias.setdefault(_norm(row["alias"]), set()).add(int(row["player_id"]))

    groups: dict[str, dict[str, Any]] = {}
    kept: dict[str, dict[str, Any]] = {}
    unchanged = 0
    for row in rows:
        key = _norm(str(row["nick"]))
        owners_c, owners_a = canon.get(key, set()), alias.get(key, set())
        owners = owners_c | owners_a
        conflict = False
        if len(owners) == 1:
            target: int | None = next(iter(owners))
        elif len(owners) > 1 and len(owners_c) == 1:
            target, conflict = next(iter(owners_c)), True
        else:
            target = None
        if target is None:
            k = kept.setdefault(key, {"nick": str(row["nick"]), "rows": 0,
                                      "reason": "ник принадлежит нескольким игрокам" if owners
                                                else "ника нет в базе"})
            k["rows"] += 1
            continue
        old = row["player_id"]
        if old is not None and int(old) == target:
            unchanged += 1
            continue
        gkey = f"{int(old) if old is not None else 0}-{target}-{hashlib.sha1(key.encode()).hexdigest()[:10]}"
        g = groups.setdefault(gkey, {
            "key": gkey, "nick": str(row["nick"]),
            "old_id": int(old) if old is not None else None,
            "old_nick": names.get(int(old)) if old is not None else None,
            "new_id": target, "new_nick": names.get(target, f"#{target}"),
            "conflict": conflict,
            "also": sorted(names.get(i, f"#{i}") for i in owners if i != target) if conflict else [],
            "rows": [],
        })
        g["rows"].append(int(row["id"]))
    return {"date": day, "scan_id": scan_id, "total": len(rows), "unchanged": unchanged,
            "groups": sorted(groups.values(), key=lambda g: (g["conflict"], g["nick"].casefold())),
            "kept": sorted(kept.values(), key=lambda k: k["nick"].casefold())}


def apply_scan_relink(db_path: Path | str, match_date: str, selected: set[str] | list[str],
                      scan_id: int | None = None) -> tuple[str, int]:
    """Применить выбранные группы плана (по их key). Возвращает (номер пачки, сколько строк перепривязано).

    План строится заново внутри транзакции, поэтому устаревшая страница предпросмотра ничего не испортит;
    строка меняется, только если она всё ещё привязана к тому же игроку, что и в плане.
    """
    chosen = {str(x) for x in selected}
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _ensure_relink_log(con)
            plan = plan_scan_relink(con, match_date, scan_id)
            batch = uuid.uuid4().hex[:12]
            at, moved = _now_msk(), 0
            for g in plan["groups"]:
                if g["key"] not in chosen:
                    continue
                for row_id in g["rows"]:
                    cur = con.execute("UPDATE scan_players SET player_id=? WHERE id=? AND player_id IS ?",
                                      (g["new_id"], row_id, g["old_id"]))
                    if cur.rowcount:
                        con.execute("""INSERT INTO scan_relink_log(batch,scan_player_id,old_player_id,new_player_id,
                                       match_date,nick,created_at) VALUES(?,?,?,?,?,?,?)""",
                                    (batch, row_id, g["old_id"], g["new_id"], plan["date"], g["nick"], at))
                        moved += 1
            con.commit()
            return (batch if moved else ""), moved
        except Exception:
            con.rollback()
            raise


def undo_scan_relink(db_path: Path | str, batch: str) -> tuple[int, int]:
    """Откатить пачку: (возвращено строк, пропущено). Пропускаются строки, которые с тех пор менялись или удалены."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _ensure_relink_log(con)
            restored = skipped = 0
            for row in con.execute("""SELECT id,scan_player_id,old_player_id,new_player_id FROM scan_relink_log
                                      WHERE batch=? AND undone_at IS NULL ORDER BY id""", (str(batch),)).fetchall():
                cur = con.execute("UPDATE scan_players SET player_id=? WHERE id=? AND player_id IS ?",
                                  (row["old_player_id"], row["scan_player_id"], row["new_player_id"]))
                restored += 1 if cur.rowcount else 0
                skipped += 0 if cur.rowcount else 1
            con.execute("UPDATE scan_relink_log SET undone_at=? WHERE batch=? AND undone_at IS NULL",
                        (_now_msk(), str(batch)))
            con.commit()
            return restored, skipped
        except Exception:
            con.rollback()
            raise


def relink_history(con: sqlite3.Connection, match_date: str, limit: int = 10) -> list[dict[str, Any]]:
    """Последние пачки перепривязки дня: batch, at, rows, nicks, undone."""
    _ensure_relink_log(con)
    return [dict(r) for r in con.execute(
        """SELECT batch, MIN(created_at) AS at, COUNT(*) AS rows,
                  GROUP_CONCAT(DISTINCT nick) AS nicks, MIN(undone_at IS NOT NULL) AS undone
           FROM scan_relink_log WHERE match_date=? GROUP BY batch ORDER BY MIN(id) DESC LIMIT ?""",
        (parse_match_date(match_date), int(limit)))]


def bind_scan_nick(db_path: Path | str, match_date: str, scan_player_id: int,
                   new_player_id: int) -> tuple[str, int, str]:
    """Ручная привязка ника с таба к игроку: строка `scan_player_id` и все строки этого дня с тем же ником.

    Нужна, когда человек играл под другим ником и бот его не опознал («не найден») или опознал не того:
    в составе он «chibrick», а на табе «Houfuku». Ник сверяется как в остальной панели (без учёта регистра).
    Привязываются все табы дня с таким ником, чтобы не повторять это для каждого этапа.

    Меняется только scan_players.player_id: цифры таба, отчёты, войс, составы и алиасы не трогаются.
    Смена пишется в scan_relink_log той же пачкой, что и обычная перепривязка, — её можно вернуть («↩ Вернуть»).

    Возвращает (пачка, сколько строк привязано, ошибка). При ошибке ничего не меняется:
      · "gone"   — строки (или дня) уже нет: страница устарела;
      · "player" — такого игрока нет;
      · "dup"    — в затронутом табе этот игрок уже есть отдельной строкой: его цифры задвоились бы.
    """
    day = parse_match_date(match_date)
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _ensure_relink_log(con)
            clicked = con.execute("""SELECT sp.id, sp.nick FROM scan_players sp JOIN scans s ON s.id=sp.scan_id
                                     WHERE sp.id=? AND s.match_date=?""", (int(scan_player_id), day)).fetchone()
            if clicked is None:
                con.rollback()
                return "", 0, "gone"
            if con.execute("SELECT 1 FROM players WHERE id=?", (int(new_player_id),)).fetchone() is None:
                con.rollback()
                return "", 0, "player"
            target = int(new_player_id)
            key = _norm(str(clicked["nick"]))
            day_rows = con.execute("""SELECT sp.id, sp.scan_id, sp.nick, sp.player_id FROM scan_players sp
                                      JOIN scans s ON s.id=sp.scan_id WHERE s.match_date=?""", (day,)).fetchall()
            same = [r for r in day_rows if _norm(str(r["nick"])) == key]
            same_ids = {int(r["id"]) for r in same}
            hit_scans = [int(r["scan_id"]) for r in same]
            dup = len(hit_scans) != len(set(hit_scans))        # один ник дважды в одном табе: не склеиваем
            for r in day_rows:
                if dup or int(r["id"]) in same_ids or int(r["scan_id"]) not in hit_scans:
                    continue
                owner = r["player_id"]
                if owner is None:                               # строка без привязки на странице дня опознаётся по нику
                    owner = resolve_player_id_in_connection(con, str(r["nick"]))
                dup = owner is not None and int(owner) == target
            if dup:
                con.rollback()
                return "", 0, "dup"
            batch, at, moved = uuid.uuid4().hex[:12], _now_msk(), 0
            for r in same:
                old = r["player_id"]
                if old is not None and int(old) == target:
                    continue
                cur = con.execute("UPDATE scan_players SET player_id=? WHERE id=? AND player_id IS ?",
                                  (target, r["id"], old))
                if cur.rowcount:
                    con.execute("""INSERT INTO scan_relink_log(batch,scan_player_id,old_player_id,new_player_id,
                                   match_date,nick,created_at) VALUES(?,?,?,?,?,?,?)""",
                                (batch, r["id"], old, target, day, str(r["nick"]), at))
                    moved += 1
            con.commit()
            return (batch if moved else ""), moved, ""
        except Exception:
            con.rollback()
            raise


def connect(db_path: Path | str) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=10000")
    return con


def ensure_schema(db_path: Path | str) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as con:
        con.executescript(SCHEMA)
        con.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_kv_daily_report_day_guild ON kv_daily_reports(match_date,guild_id);
            CREATE INDEX IF NOT EXISTS idx_kv_daily_players_player ON kv_daily_players(player_id,report_id);
            CREATE INDEX IF NOT EXISTS idx_kv_daily_stages_report_row ON kv_daily_grenade_stages(report_id,row_no,stage_no);
        """)
        con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        cols = {r[1] for r in con.execute("PRAGMA table_info(scan_players)")} if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_players'").fetchone() else set()
        if cols and "player_id" not in cols:
            con.execute("ALTER TABLE scan_players ADD COLUMN player_id INTEGER REFERENCES players(id)")
        daily_player_cols = {r[1] for r in con.execute("PRAGMA table_info(kv_daily_players)")}
        if "attended" not in daily_player_cols:
            con.execute("ALTER TABLE kv_daily_players ADD COLUMN attended INTEGER CHECK(attended IS NULL OR attended IN (0,1))")
        score_info = next((r for r in con.execute("PRAGMA table_info(scan_players)") if r[1] == "score"), None)
        if score_info is not None and int(score_info[3]) == 1:
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute("""CREATE TABLE scan_players_nullable(
                    id INTEGER PRIMARY KEY,
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    place INTEGER NOT NULL,
                    nick TEXT NOT NULL,
                    kills INTEGER NOT NULL,
                    deaths INTEGER NOT NULL,
                    assists INTEGER NOT NULL,
                    score INTEGER,
                    player_id INTEGER REFERENCES players(id)
                )""")
                con.execute("""INSERT INTO scan_players_nullable
                    (id,scan_id,place,nick,kills,deaths,assists,score,player_id)
                    SELECT id,scan_id,place,nick,kills,deaths,assists,score,player_id
                    FROM scan_players""")
                con.execute("DROP TABLE scan_players")
                con.execute("ALTER TABLE scan_players_nullable RENAME TO scan_players")
                con.commit()
            except Exception:
                con.rollback()
                raise
        scan_cols = {r[1] for r in con.execute("PRAGMA table_info(scans)")}
        if "content_fingerprint" not in scan_cols:
            con.execute("ALTER TABLE scans ADD COLUMN content_fingerprint TEXT")
        if "match_date" not in scan_cols:
            con.execute("ALTER TABLE scans ADD COLUMN match_date TEXT")
        stage_info = next((r for r in con.execute("PRAGMA table_info(scans)") if r[1] == "stage"), None)
        if stage_info is not None and int(stage_info[3]) == 1:
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute("""CREATE TABLE scans_nullable_stage(
                    id INTEGER PRIMARY KEY, stage INTEGER, map TEXT NOT NULL,
                    guild_id INTEGER, channel_id INTEGER, user_id INTEGER NOT NULL,
                    scanned_at TEXT NOT NULL, source_filename TEXT NOT NULL,
                    content_fingerprint TEXT, match_date TEXT
                )""")
                con.execute("""INSERT INTO scans_nullable_stage
                    SELECT id,stage,map,guild_id,channel_id,user_id,scanned_at,
                           source_filename,content_fingerprint,match_date FROM scans""")
                con.execute("DROP TABLE scans")
                con.execute("ALTER TABLE scans_nullable_stage RENAME TO scans")
                con.commit()
            except Exception:
                con.rollback()
                raise
            finally:
                con.execute("PRAGMA foreign_keys=ON")
        for row in con.execute("SELECT id,scanned_at FROM scans WHERE match_date IS NULL"):
            migrated_date = _match_date_from_timestamp(row["scanned_at"])
            if migrated_date:
                con.execute("UPDATE scans SET match_date=? WHERE id=?", (migrated_date, row["id"]))
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_scans_content_fingerprint ON scans(content_fingerprint) WHERE content_fingerprint IS NOT NULL")
        con.execute("CREATE INDEX IF NOT EXISTS idx_scans_match_date ON scans(match_date)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_scans_map ON scans(map)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_scans_scanned_at ON scans(scanned_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_scan_players_player_id ON scan_players(player_id)")
        _reconcile_unicode_identities(con)
        con.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))


def _player_id(con: sqlite3.Connection, canonical_nick: str) -> int:
    nick = _display_nick(canonical_nick)
    if not nick:
        raise ValueError("empty canonical nickname")
    ids = _identity_ids(con, nick)
    if len(ids) > 1:
        raise ValueError("nickname conflicts with multiple existing players/aliases")
    if ids:
        return next(iter(ids))
    con.execute("INSERT INTO players(canonical_nick) VALUES(?)", (nick,))
    return int(con.execute("SELECT last_insert_rowid()").fetchone()[0])


def resolve_player_id_in_connection(
    con: sqlite3.Connection, nickname: str, guild_id: int | None = None,
) -> int | None:
    return match_player_in_connection(con, nickname, guild_id).player_id


def resolve_player_id(db_path: Path | str, nickname: str, guild_id: int | None = None) -> int | None:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        return resolve_player_id_in_connection(con, nickname, guild_id)


def upsert_binding(db_path: Path | str, discord_id: str | int, canonical_nick: str,
                   discord_name: str = "", discord_username: str = "",
                   guild_id: int | None = None) -> int:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        pid = _player_id(con, canonical_nick)
        con.execute("""INSERT INTO discord_bindings(discord_id,player_id,discord_name,discord_username)
                       VALUES(?,?,?,?)
                       ON CONFLICT(discord_id) DO UPDATE SET player_id=excluded.player_id,
                       discord_name=excluded.discord_name,discord_username=excluded.discord_username,
                       updated_at=CURRENT_TIMESTAMP""", (str(discord_id), pid, discord_name, discord_username))
        if guild_id is not None:
            con.execute("INSERT OR IGNORE INTO player_guilds(player_id,guild_id) VALUES(?,?)",
                        (pid, int(guild_id)))
        return pid


def add_alias(db_path: Path | str, canonical_nick: str, alias: str) -> int:
    canonical_nick, alias = _display_nick(canonical_nick), _display_nick(alias)
    if not canonical_nick or not alias:
        raise ValueError("canonical nickname and alias are required")
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        pid = _player_id(con, canonical_nick)
        owners = _identity_ids(con, alias)
        if owners and owners != {pid}:
            raise ValueError("alias is already owned by another player")
        if owners == {pid}:
            return pid
        con.execute("INSERT INTO player_aliases(alias,player_id) VALUES(?,?)", (alias, pid))
        return pid


def sync_grenade_history(db_path: Path | str, history: dict[str, Any]) -> int:
    ensure_schema(db_path)
    changed = 0
    with closing(connect(db_path)) as con:
        for nick, stats in (history or {}).items():
            if not isinstance(stats, dict):
                continue
            ids = _identity_ids(con, str(nick))
            pid = next(iter(ids)) if len(ids) == 1 else _player_id(con, str(nick))
            for key, value in stats.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                con.execute("""INSERT INTO grenade_stats(player_id,stat_key,value) VALUES(?,?,?)
                               ON CONFLICT(player_id,stat_key) DO UPDATE SET value=excluded.value""", (pid, str(key), int(value)))
                changed += 1
    return changed


class ScanSaveResult(NamedTuple):
    scan_id: int
    created: bool


def save_grenade_session(db_path: Path | str, history: dict[str, Any], match_date: str, source_key: str, guild_id: int | None = None) -> int:
    """Persist an idempotent, explicitly dated grenade session snapshot."""
    day = parse_match_date(match_date)
    if not source_key:
        raise ValueError("source_key is required")
    ensure_schema(db_path)
    written = 0
    with closing(connect(db_path)) as con:
        for nick, stats in (history or {}).items():
            if not isinstance(stats, dict):
                continue
            ids = _identity_ids(con, str(nick))
            pid = next(iter(ids)) if len(ids) == 1 else _player_id(con, str(nick))
            if guild_id is not None:
                con.execute("INSERT OR IGNORE INTO player_guilds(player_id,guild_id) VALUES(?,?)", (pid, int(guild_id)))
            for key, value in stats.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                    continue
                con.execute("""INSERT INTO grenade_session_stats(source_key,player_id,stat_key,value,match_date,guild_id)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(source_key,player_id,stat_key) DO UPDATE SET
                    value=excluded.value,match_date=excluded.match_date,guild_id=excluded.guild_id,updated_at=CURRENT_TIMESTAMP""",
                    (source_key, pid, str(key), int(value), day, guild_id))
                written += 1
    return written


def list_stats_dates(db_path: Path | str, guild_id: int | None = None) -> list[dict[str, Any]]:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        params: tuple[Any, ...] = () if guild_id is None else (int(guild_id),)
        sw = "match_date IS NOT NULL AND " + not_archived("scans.match_date") + (" AND guild_id=?" if guild_id is not None else "")
        gw = "match_date IS NOT NULL AND " + not_archived("grenade_session_stats.match_date") + (" AND guild_id=?" if guild_id is not None else "")
        vw = "v.session_date IS NOT NULL AND " + not_archived("v.session_date") + (" AND EXISTS (SELECT 1 FROM player_guilds pg WHERE pg.player_id=v.player_id AND pg.guild_id=?)" if guild_id is not None else "")
        dates: dict[str, dict[str, Any]] = {}
        for source, sql in (("tabs", f"SELECT match_date d,COUNT(DISTINCT id) n FROM scans WHERE {sw} GROUP BY match_date"), ("grenades", f"SELECT match_date d,COUNT(DISTINCT source_key) n FROM grenade_session_stats WHERE {gw} GROUP BY match_date"), ("voice", f"SELECT v.session_date d,COUNT(DISTINCT v.source_key) n FROM voice_stats v WHERE {vw} GROUP BY v.session_date")):
            for row in con.execute(sql, params):
                dates.setdefault(str(row["d"]), {"date": str(row["d"]), "tabs": 0, "grenades": 0, "voice": 0})[source] = int(row["n"])
        return [dates[key] for key in sorted(dates, reverse=True)]


def _short_scan_nick(value: Any, width: int = 18) -> str:
    """Compact a nickname without exposing anything beyond normalized scan data."""
    nick = _display_nick(str(value or "")) or "?"
    return nick if len(nick) <= width else nick[: width - 1] + "…"


def format_scan_private_report(
    rows: list[dict[str, Any]], *, match_date: str | None, map_name: str | None,
    save_result: ScanSaveResult, limit: int = 1900,
) -> list[str]:
    """Render a compact Discord-safe report and split it into fenced chunks."""
    if limit < 200:
        raise ValueError("report chunk limit is too small")
    status = "создан новый скан" if save_result.created else "обнаружен дубль"
    heading = (
        f"Скан #{save_result.scan_id}: {status}. Дата КВ: {match_date or '—'}; "
        f"карта: {map_name or '—'}; строк: {len(rows)}."
    )
    table_header = "Мес Ник                 K   D   A    Score"
    separator = "--- ------------------ --- --- --- --------"
    lines = [
        f"{int(row['place']):>3} {_short_scan_nick(row.get('nickname')):<18} "
        f"{int(row['kills']):>3} {int(row['deaths']):>3} "
        f"{int(row['assists']):>3} "
        f"{(str(int(row['score'])) if row.get('score') is not None else '—'):>8}"
        for row in rows
    ]
    chunks: list[str] = []
    current = heading + "\n```\n" + table_header + "\n" + separator
    for line in lines:
        candidate = current + "\n" + line + "\n```"
        if len(candidate) > limit and current != heading + "\n```\n" + table_header + "\n" + separator:
            chunks.append(current + "\n```")
            current = "Продолжение отчёта\n```\n" + table_header + "\n" + separator + "\n" + line
        else:
            current += "\n" + line
    chunks.append(current + "\n```")
    return chunks


def scan_content_fingerprint(
    rows: list[dict[str, Any]], *, match_date: str, map_name: str, guild_id: int | None,
    stage: int | None = None,
) -> str:
    """Hash semantic content; stage is intentionally ignored for new scans."""
    normalized_rows = sorted(
        (
            int(row["place"]), _norm(str(row["nickname"])), int(row["kills"]),
            int(row["deaths"]), int(row["assists"]),
            int(row["score"]) if row.get("score") is not None else None,
        )
        for row in rows
    )
    payload = {
        "version": 2,
        "guild_id": int(guild_id) if guild_id is not None else None,
        "match_date": parse_match_date(match_date),
        "map": _norm(map_name),
        "players": normalized_rows,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def save_scan_result(
    db_path: Path | str,
    rows: list[dict[str, Any]],
    *,
    match_date: str,
    map_name: str,
    guild_id: int | None,
    channel_id: int | None,
    user_id: int,
    scanned_at: str,
    source_filename: str,
) -> ScanSaveResult:
    """Atomically save one semantic scoreboard per guild and KV date."""
    normalized_date = parse_match_date(match_date)
    ensure_schema(db_path)
    fingerprint = scan_content_fingerprint(
        rows, match_date=normalized_date, map_name=map_name, guild_id=guild_id
    )
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            cursor = con.execute(
                """INSERT OR IGNORE INTO scans
                   (stage,map,guild_id,channel_id,user_id,scanned_at,source_filename,
                    content_fingerprint,match_date)
                   VALUES(NULL,?,?,?,?,?,?,?,?)""",
                (map_name, guild_id, channel_id, user_id, scanned_at,
                 source_filename, fingerprint, normalized_date),
            )
            if cursor.rowcount == 0:
                existing = con.execute(
                    "SELECT id FROM scans WHERE content_fingerprint=?", (fingerprint,)
                ).fetchone()
                if existing is None:
                    raise sqlite3.IntegrityError("scan fingerprint conflict without existing row")
                con.commit()
                return ScanSaveResult(int(existing[0]), False)
            scan_id = int(cursor.lastrowid)
            # Сначала привязываем точные основные ники, а затем алиасы/нечёткие только если этого игрока
            # ещё нет в этом же табе (один человек не играет одновременно с двух аккаунтов в одном бою).
            canon_by_norm = {
                _norm(str(r["canonical_nick"])): int(r["id"])
                for r in con.execute("SELECT id, canonical_nick FROM players")
            }
            resolved_pids: list[int | None] = [None] * len(rows)
            used_pids: set[int] = set()
            for idx, row in enumerate(rows):
                nick_str = str(row["nickname"]).strip()
                exact_pid = canon_by_norm.get(_norm(nick_str))
                if exact_pid is not None and exact_pid not in used_pids:
                    resolved_pids[idx] = exact_pid
                    used_pids.add(exact_pid)
            for idx, row in enumerate(rows):
                if resolved_pids[idx] is not None:
                    continue
                nick_str = str(row["nickname"]).strip()
                cand = resolve_player_id_in_connection(con, nick_str, guild_id)
                if cand is not None and cand not in used_pids:
                    resolved_pids[idx] = cand
                    used_pids.add(cand)
            con.executemany(
                """INSERT INTO scan_players
                   (scan_id,place,nick,kills,deaths,assists,score,player_id)
                   VALUES(?,?,?,?,?,?,?,?)""",
                [(
                    scan_id, int(row["place"]), str(row["nickname"]).strip(),
                    int(row["kills"]), int(row["deaths"]), int(row["assists"]),
                    int(row["score"]) if row.get("score") is not None else None,
                    resolved_pids[idx],
                ) for idx, row in enumerate(rows)],
            )
            con.commit()
            return ScanSaveResult(scan_id, True)
        except Exception:
            con.rollback()
            raise


def get_scan_for_guild(
    db_path: Path | str, scan_id: int, guild_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Return one complete scan only when it belongs to the requesting guild."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        scan = con.execute(
            """SELECT id,map,guild_id,scanned_at,source_filename,match_date
               FROM scans WHERE id=? AND guild_id=?""",
            (int(scan_id), int(guild_id)),
        ).fetchone()
        if scan is None:
            return None
        rows = con.execute(
            """SELECT place,nick AS nickname,kills,deaths,assists,score
               FROM scan_players WHERE scan_id=? ORDER BY place,id""",
            (int(scan_id),),
        ).fetchall()
        return dict(scan), [dict(row) for row in rows]


def list_scan_dates(db_path: Path | str, guild_id: int) -> list[dict[str, Any]]:
    """List dated scoreboard counts for one guild, newest first."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        return [dict(row) for row in con.execute(
            """SELECT match_date,COUNT(*) AS scan_count FROM scans
               WHERE guild_id=? AND match_date IS NOT NULL AND """ + not_archived("scans.match_date") + """
               GROUP BY match_date ORDER BY match_date DESC""",
            (int(guild_id),),
        )]


def link_scan_rows(db_path: Path | str) -> int:
    """Safely migrate unlinked rows; OCR spelling remains untouched and no aliases are learned."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_players'").fetchone()
        if not exists:
            return 0
        rows = con.execute(
            """SELECT sp.id,sp.scan_id,sp.nick,s.guild_id FROM scan_players sp
               JOIN scans s ON s.id=sp.scan_id WHERE sp.player_id IS NULL"""
        ).fetchall()
        linked = 0
        for row in rows:
            match = match_player_in_connection(con, str(row["nick"]), row["guild_id"])
            if match.player_id is not None:
                already = con.execute(
                    "SELECT 1 FROM scan_players WHERE scan_id=? AND player_id=? LIMIT 1",
                    (row["scan_id"], match.player_id),
                ).fetchone()
                if already is not None:
                    continue
                con.execute("UPDATE scan_players SET player_id=? WHERE id=?",
                            (match.player_id, row["id"]))
                linked += 1
        return linked


def sync_voice_snapshot(db_path: Path | str, totals: dict[str, Any], source_key: str,
                        session_date: str | None = None) -> int:
    """Replace one session snapshot; exact Discord bindings are the only identity link."""
    if not source_key:
        raise ValueError("source_key is required")
    ensure_schema(db_path)
    written = 0
    with closing(connect(db_path)) as con:
        for discord_id, value in (totals or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            seconds = float(value)
            if seconds < 0:
                continue
            did = str(discord_id)
            binding = con.execute(
                "SELECT player_id FROM discord_bindings WHERE discord_id=?", (did,)
            ).fetchone()
            player_id = int(binding[0]) if binding else None
            con.execute("""INSERT INTO voice_stats(source_key,discord_id,player_id,seconds,session_date)
                           VALUES(?,?,?,?,?)
                           ON CONFLICT(source_key,discord_id) DO UPDATE SET
                           player_id=excluded.player_id,seconds=excluded.seconds,
                           session_date=excluded.session_date,updated_at=CURRENT_TIMESTAMP""",
                        (source_key, did, player_id, seconds, session_date))
            written += 1
    return written


def record_voice_joins(db_path: Path | str, guild_id: int, match_date: str,
                       joins: dict[str | int, str]) -> int:
    """Запомнить первый заход в войс за день КВ: {discord_id: ISO-время МСК}.

    Повтор безопасен: время записывается один раз за (день, игрок) и больше не меняется
    (повторные заходы, рестарт бота и тики обновления его не перетирают).
    Discord-аккаунты без привязки к игроку пропускаются. Возвращает число НОВЫХ записей.
    """
    day = parse_match_date(match_date)
    clean = {str(did): str(at).strip() for did, at in (joins or {}).items() if str(at or "").strip()}
    if not clean:
        return 0
    ensure_schema(db_path)
    written = 0
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            for did, joined_at in clean.items():
                binding = con.execute(
                    "SELECT player_id FROM discord_bindings WHERE discord_id=?", (did,)
                ).fetchone()
                if binding is None:
                    continue
                cur = con.execute(
                    """INSERT OR IGNORE INTO voice_join_times(guild_id,match_date,player_id,joined_at)
                       VALUES(?,?,?,?)""", (int(guild_id), day, int(binding[0]), joined_at))
                written += max(cur.rowcount, 0)
            con.commit()
        except Exception:
            con.rollback()
            raise
    return written


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# Stable public schema returned by migration/reconciliation status dictionaries.
# Keep every key present even while upgrading an older/partially-created database.
STATUS_COUNT_TABLES = (
    "players", "discord_bindings", "player_aliases", "player_guilds",
    "roster_memberships", "roster_removals", "runtime_sessions", "session_roster", "attendance", "discord_message_refs",
    "session_maps", "absent_dm_deliveries", "live_grenade_state", "voice_checkpoints",
    "bot_kv_state", "grenade_stats", "grenade_session_stats", "voice_stats",
    "scans", "scan_players", "kv_daily_reports", "kv_daily_players",
    "kv_daily_grenade_stages",
)


def _table_counts(con: sqlite3.Connection) -> dict[str, int]:
    existing = {str(row[0]) for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    return {
        name: (int(con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
               if name in existing else 0)
        for name in STATUS_COUNT_TABLES
    }


def _runtime_guild_id(con: sqlite3.Connection, preferred: int | None = None) -> int:
    if preferred:
        return int(preferred)
    row = con.execute(
        "SELECT guild_id FROM bot_guild_config ORDER BY (guild_id=0), guild_id LIMIT 1"
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _roster_base(players: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(did): {
            "nick": str(record.get("game_nick") or ""),
            "squad": record.get("squad"),
            "slot": record.get("slot"),
        }
        for did, record in (players or {}).items()
    }


def load_bot_snapshot(db_path: Path | str, guild_id: int | None = None) -> dict[str, Any]:
    """Build the legacy-shaped runtime object exclusively from normalized SQLite state."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        gid = _runtime_guild_id(con, guild_id)
        cfg_row = con.execute(
            "SELECT log_channel_id FROM bot_guild_config WHERE guild_id=?", (gid,)
        ).fetchone()
        config = {
            "guild_id": gid or None,
            "log_channel_id": cfg_row[0] if cfg_row else None,
            "voice_channel_ids": [int(r[0]) for r in con.execute(
                "SELECT channel_id FROM guild_voice_channels WHERE guild_id=? ORDER BY position", (gid,)
            )],
            "access_role_ids": [int(r[0]) for r in con.execute(
                "SELECT role_id FROM guild_access_roles WHERE guild_id=? ORDER BY role_id", (gid,)
            )],
        }
        players: dict[str, dict[str, Any]] = {}
        player_to_did: dict[int, str] = {}
        for row in con.execute("""SELECT r.player_id,r.squad_id,r.slot,p.canonical_nick,
                d.discord_id,d.discord_name,d.discord_username
            FROM roster_memberships r JOIN players p ON p.id=r.player_id
            LEFT JOIN discord_bindings d ON d.player_id=p.id
            WHERE r.guild_id=? AND r.active=1
            ORDER BY r.squad_id,r.slot,p.canonical_nick""", (gid,)):
            if row["discord_id"] is None:
                continue
            did = str(row["discord_id"])
            player_to_did[int(row["player_id"])] = did
            players[did] = {
                "discord_name": row["discord_name"] or "",
                "discord_username": row["discord_username"] or "",
                "game_nick": row["canonical_nick"],
                "came": False, "in_voice": False,
                "squad": row["squad_id"], "slot": row["slot"],
            }
        data: dict[str, Any] = {
            "players": players,
            # What the roster looked like when this snapshot was taken. On save only
            # the differences from it are written, so a snapshot that stayed in
            # memory for a few seconds cannot overwrite edits made in the admin board.
            "_roster_base": _roster_base(players),
            "message_ids": {"online": None, "grenades": None},
            "session_date": None, "grenade_date": None,
            "grenade_history": {}, "voice_speak_seconds": {},
            "skipped_grenade_steps": [], "last_grenade_step": None,
            "kv_finished": False, "kv_session_active": False,
            "absent_dm_sent": [],
            "squad_names": {str(r[0]): str(r[1]) for r in con.execute(
                "SELECT squad_id,name FROM squad_names WHERE guild_id=? ORDER BY squad_id", (gid,)
            )},
            "kv_maps": {"date": None, "maps": []},
            "config": config,
        }
        for row in con.execute(
            "SELECT ref_kind,message_id FROM discord_message_refs WHERE guild_id=?", (gid,)
        ):
            data["message_ids"][str(row[0])] = row[1]
        session = con.execute(
            "SELECT * FROM runtime_sessions WHERE guild_id=? ORDER BY session_date DESC,id DESC LIMIT 1", (gid,)
        ).fetchone()
        if session is None:
            return data
        sid = int(session["id"])
        day = str(session["session_date"])
        data.update({
            "session_date": day, "grenade_date": session["grenade_date"],
            "kv_session_active": bool(session["active"]), "kv_finished": bool(session["finished"]),
            "last_grenade_step": session["last_grenade_step"],
            "skipped_grenade_steps": json.loads(session["skipped_grenade_steps_json"]),
        })
        for row in con.execute("SELECT player_id,came,in_voice FROM attendance WHERE session_id=?", (sid,)):
            did = player_to_did.get(int(row["player_id"]))
            if did in players:
                players[did]["came"] = bool(row["came"])
                players[did]["in_voice"] = bool(row["in_voice"])
        maps = [str(r[0]) for r in con.execute(
            "SELECT map_name FROM session_maps WHERE session_id=? ORDER BY position", (sid,)
        )]
        data["kv_maps"] = {"date": day if maps else None, "maps": maps}
        data["absent_dm_sent"] = [str(r[0]) for r in con.execute(
            "SELECT discord_id FROM absent_dm_deliveries WHERE session_id=? ORDER BY discord_id", (sid,)
        )]
        data["voice_speak_seconds"] = {str(r[0]): float(r[1]) for r in con.execute(
            "SELECT discord_id,seconds FROM voice_checkpoints WHERE session_id=?", (sid,)
        )}
        for row in con.execute("""SELECT g.player_id,g.step_id,g.value,p.canonical_nick
            FROM live_grenade_state g JOIN players p ON p.id=g.player_id WHERE g.session_id=?""", (sid,)):
            data["grenade_history"].setdefault(str(row["canonical_nick"]), {})[str(row["step_id"])] = int(row["value"])
        # Closed sessions have no resumable rows. Hydrate the compatibility view
        # from their deterministic historical snapshots without reopening state.
        if bool(session["finished"]):
            source = f"runtime-kv:{gid}:{day}"
            if not data["voice_speak_seconds"]:
                data["voice_speak_seconds"] = {str(r[0]): float(r[1]) for r in con.execute(
                    "SELECT discord_id,seconds FROM voice_stats WHERE source_key=?", (source,)
                )}
            if not data["grenade_history"]:
                for row in con.execute("""SELECT h.stat_key,h.value,p.canonical_nick
                    FROM grenade_session_stats h JOIN players p ON p.id=h.player_id
                    WHERE h.source_key=?""", (source,)):
                    data["grenade_history"].setdefault(str(row["canonical_nick"]), {})[
                        str(row["stat_key"])
                    ] = int(row["value"])
        return data


def _ensure_final_daily_report(con: sqlite3.Connection, session_id: int) -> None:
    """Publish once inside the finalization transaction; retain later manual edits."""
    session = con.execute("SELECT * FROM runtime_sessions WHERE id=?", (session_id,)).fetchone()
    gid, day = int(session["guild_id"]), str(session["session_date"])
    if con.execute("SELECT 1 FROM kv_daily_reports WHERE guild_id=? AND match_date=?", (gid, day)).fetchone():
        return
    source = f"runtime-kv:{gid}:{day}"
    stage_count = 4 if datetime.fromisoformat(day).weekday() == 6 else 3
    history: dict[int, dict[str, int]] = {}
    for row in con.execute("SELECT player_id,stat_key,value FROM grenade_session_stats WHERE source_key=?", (source,)):
        history.setdefault(int(row["player_id"]), {})[row["stat_key"]] = row["value"]
    voice = {int(r[0]): float(r[1]) for r in con.execute(
        "SELECT player_id,SUM(seconds) FROM voice_stats WHERE source_key=? AND player_id IS NOT NULL GROUP BY player_id",
        (source,))}
    roster = {int(r["player_id"]): dict(r) for r in con.execute(
        "SELECT * FROM session_roster WHERE session_id=?", (session_id,))}
    attendance = {int(r["player_id"]): bool(r["came"]) for r in con.execute(
        "SELECT player_id,came FROM attendance WHERE session_id=?", (session_id,))}
    ids = set(history) | set(voice) | set(roster) | set(attendance)
    rows = []
    for pid in sorted(ids):
        nick = con.execute("SELECT canonical_nick FROM players WHERE id=?", (pid,)).fetchone()[0]
        member = roster.get(pid, {})
        stages, total = grenade_summary(history.get(pid, {}), stage_count, final=True)
        rows.append((pid, member.get("game_nick", nick), member.get("squad_label"),
                     None if pid not in voice else int(voice[pid] + 0.5),
                     None if pid not in attendance else int(attendance[pid]), stages, total))
    digest = hashlib.sha256(_json_text(rows).encode("utf-8")).hexdigest()
    rid = con.execute("""INSERT INTO kv_daily_reports
        (match_date,guild_id,source_path,source_sha256,stage_count,format_version)
        VALUES(?,?,?,?,?,2)""", (day, gid, f"runtime:{gid}:{day}", digest, stage_count)).lastrowid
    for row_no, (pid, nick, label, seconds, attended, stages, total) in enumerate(rows, 1):
        con.execute("""INSERT INTO kv_daily_players
            (report_id,row_no,player_id,raw_nick,squad_label,voice_seconds,attended,total_grenades)
            VALUES(?,?,?,?,?,?,?,?)""", (rid, row_no, pid, nick, label, seconds, attended, total))
        con.executemany("""INSERT INTO kv_daily_grenade_stages
            (report_id,row_no,stage_no,grenades) VALUES(?,?,?,?)""",
            [(rid, row_no, i, value) for i, value in enumerate(stages, 1)])
    # Если это полный состав (>=20 чел.), табов нет и за вечер почти никто не кидал гранат (<10 человек с >=5 гренами),
    # значит реального КВ не было (выходной / перерыв) — сразу кладём день в архив (при желании возвращается в 1 клик).
    if len(rows) >= 20:
        active_throwers = sum(1 for *_, total in rows if (total or 0) >= 5)
        has_scans = con.execute("SELECT 1 FROM scans WHERE match_date=? LIMIT 1", (day,)).fetchone() is not None
        if active_throwers < 10 and not has_scans:
            con.execute("""CREATE TABLE IF NOT EXISTS archived_days(
                match_date TEXT PRIMARY KEY, archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            con.execute("INSERT OR IGNORE INTO archived_days(match_date) VALUES(?)", (day,))


def recover_daily_reports(db_path: Path | str) -> int:
    """Recover missing reports after older non-atomic finalizations, not existing edits."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            missing = list(con.execute("""SELECT id FROM runtime_sessions s WHERE finished=1
                AND NOT EXISTS (SELECT 1 FROM kv_daily_reports r
                    WHERE r.guild_id=s.guild_id AND r.match_date=s.session_date)"""))
            for row in missing:
                _ensure_final_daily_report(con, int(row[0]))
            con.commit()
            return len(missing)
        except Exception:
            con.rollback()
            raise


def _merge_roster_changes(con: sqlite3.Connection, gid: int, players: dict[str, Any],
                          current: dict[str, int], base: dict[str, Any]) -> None:
    """Three-way merge of the bot's roster snapshot with the live database.

    ``base`` is what the snapshot looked like when it was loaded, ``players`` is
    what the bot holds now and the database is what is stored right now (admin
    board edits included). Only what the bot itself changed is written.
    """
    # Removed by the bot (e.g. /remove): in the base, gone from the snapshot.
    for did in base:
        if did in players:
            continue
        row = con.execute("SELECT player_id FROM discord_bindings WHERE discord_id=?", (str(did),)).fetchone()
        if row is not None:
            con.execute("""UPDATE roster_memberships SET active=0,
                deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
                WHERE guild_id=? AND player_id=?""", (gid, int(row[0])))
    for did, pid in current.items():
        record = players[did]
        position = (record.get("squad"), record.get("slot"))
        before = base.get(did)
        stored = con.execute(
            "SELECT squad_id,slot,active FROM roster_memberships WHERE guild_id=? AND player_id=?",
            (gid, pid)).fetchone()
        untouched = before is not None and (before.get("squad"), before.get("slot")) == position
        has_place = stored is not None and stored["squad_id"] is not None and stored["slot"] is not None
        if stored is not None and (untouched or (position == (None, None) and stored["active"] and has_place)):
            # The bot did not move this player: the database (admin board) decides.
            if stored["active"]:
                record["squad"], record["slot"] = stored["squad_id"], stored["slot"]
            continue
        if position[0] is not None and position[1] is not None:
            con.execute("""UPDATE roster_memberships SET active=0,
                deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
                WHERE guild_id=? AND squad_id=? AND slot=? AND active=1 AND player_id<>?""",
                (gid, position[0], position[1], pid))
        con.execute("""INSERT INTO roster_memberships(guild_id,player_id,squad_id,slot,active,deactivated_at)
            VALUES(?,?,?,?,1,NULL) ON CONFLICT(guild_id,player_id) DO UPDATE SET
            squad_id=excluded.squad_id,slot=excluded.slot,active=1,deactivated_at=NULL,
            updated_at=CURRENT_TIMESTAMP""", (gid, pid, position[0], position[1]))


def _claim_nick_owners(con: sqlite3.Connection, gid: int, nick: str, discord_id: str | int,
                       player_id: int | None = None) -> list[int]:
    """Free ``nick`` for ``discord_id`` and return the players that already own it.

    A nickname is blocked only while its owner is an *active* roster member
    (``roster_memberships.active=1`` in ``gid``) bound to another Discord account;
    that raises ``NicknameConflict`` and nothing is changed. Every other owner
    (removed from the roster, never in it, or unbound) loses its old Discord
    bindings and its ``roster_removals`` tombstone here, so the caller can reuse
    or merge it with ``_merge_player_everywhere`` without giving one player two
    Discord accounts. ``player_id`` is the claimant's own player (if it has one)
    and is never treated as an owner.
    """
    did = str(discord_id)
    owners = sorted(_identity_ids(con, nick) - ({int(player_id)} if player_id is not None else set()))
    for owner in owners:
        bound = [str(row[0]) for row in con.execute(
            """SELECT discord_id FROM discord_bindings WHERE player_id=? AND discord_id<>?
               ORDER BY updated_at DESC,discord_id""", (owner, did))]
        if not bound:
            continue
        active = con.execute(
            "SELECT 1 FROM roster_memberships WHERE guild_id=? AND player_id=? AND active=1",
            (gid, owner)).fetchone()
        if active is not None:
            raise NicknameConflict(nick, bound[0])
    for owner in owners:
        con.execute("DELETE FROM discord_bindings WHERE player_id=? AND discord_id<>?", (owner, did))
        con.execute("DELETE FROM roster_removals WHERE guild_id=? AND player_id=?", (gid, owner))
    return owners


def _promote_nick(con: sqlite3.Connection, player_id: int, nick: str) -> None:
    """Make ``nick`` the player's canonical nickname; the previous one stays as an alias."""
    row = con.execute("SELECT canonical_nick FROM players WHERE id=?", (player_id,)).fetchone()
    if row is None:
        return
    old_nick = str(row[0])
    # The nickname becomes canonical, so a spare alias with the same spelling is redundant.
    for alias_row in list(con.execute("SELECT alias FROM player_aliases WHERE player_id=?", (player_id,))):
        if _norm(alias_row[0]) == _norm(nick):
            con.execute("DELETE FROM player_aliases WHERE alias=?", (alias_row[0],))
    if old_nick == nick:
        return
    con.execute("UPDATE players SET canonical_nick=? WHERE id=?", (nick, player_id))
    if _norm(old_nick) != _norm(nick):
        # Keep the previous spelling/name resolvable for old scans and imported reports.
        con.execute("INSERT OR IGNORE INTO player_aliases(alias,player_id) VALUES(?,?)", (old_nick, player_id))


def save_bot_snapshot(db_path: Path | str, data: dict[str, Any], guild_id: int | None = None) -> int:
    """Transactionally persist the legacy-shaped runtime object to SQLite only."""
    ensure_schema(db_path)
    cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
    gid = int(guild_id or cfg.get("guild_id") or 0)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("""INSERT INTO bot_guild_config(guild_id,log_channel_id) VALUES(?,?)
                ON CONFLICT(guild_id) DO UPDATE SET log_channel_id=excluded.log_channel_id,
                updated_at=CURRENT_TIMESTAMP""", (gid, cfg.get("log_channel_id")))
            con.execute("DELETE FROM guild_voice_channels WHERE guild_id=?", (gid,))
            con.executemany("INSERT INTO guild_voice_channels(guild_id,channel_id,position) VALUES(?,?,?)",
                [(gid, int(cid), pos) for pos, cid in enumerate(dict.fromkeys(cfg.get("voice_channel_ids") or []))])
            con.execute("DELETE FROM guild_access_roles WHERE guild_id=?", (gid,))
            con.executemany("INSERT INTO guild_access_roles(guild_id,role_id) VALUES(?,?)",
                [(gid, int(rid)) for rid in dict.fromkeys(cfg.get("access_role_ids") or [])])

            base_raw = data.get("_roster_base")
            base = base_raw if isinstance(base_raw, dict) else None
            players_now = data.get("players") or {}
            current: dict[str, int] = {}
            for did, record in players_now.items():
                nick = str(record.get("game_nick") or "").strip()
                if not nick:
                    continue
                did = str(did)
                base_rec = base.get(did) if base is not None else None
                binding = con.execute(
                    "SELECT player_id FROM discord_bindings WHERE discord_id=?", (did,)
                ).fetchone()
                if binding is None:
                    # Nobody is bound to this Discord account yet. A nickname that already
                    # exists (canonical or spare) is reused, unless an active member of the
                    # roster holds it; stale bindings of its former owner are dropped first.
                    owners = _claim_nick_owners(con, gid, nick, did)
                    if owners:
                        pid = owners[0]
                        for other in owners[1:]:
                            _merge_player_everywhere(con, pid, other, final_nick=nick)
                        current_row = con.execute("SELECT canonical_nick FROM players WHERE id=?", (pid,)).fetchone()
                        if current_row is not None and _norm(current_row[0]) != _norm(nick):
                            _promote_nick(con, pid, nick)   # it was a spare nickname
                    else:
                        pid = _player_id(con, nick)
                else:
                    # A Discord binding is the stable identity. A roster nickname edit
                    # renames that player instead of creating a second identity.
                    pid = int(binding[0])
                    nick_untouched = base_rec is not None and _norm(base_rec.get("nick") or "") == _norm(nick)
                    if not nick_untouched:
                        # The same nickname may already exist as a player nobody bound
                        # to Discord (typed on the admin board, seen in a scan, an old
                        # alias) or as one who left the roster. That is the same person:
                        # merge instead of failing. Only an active roster member bound to
                        # another Discord account keeps the nickname (NicknameConflict).
                        for other in _claim_nick_owners(con, gid, nick, did, pid):
                            _merge_player_everywhere(con, pid, other, final_nick=nick)
                        _promote_nick(con, pid, nick)
                current[did] = pid
                con.execute("""INSERT INTO discord_bindings(discord_id,player_id,discord_name,discord_username)
                    VALUES(?,?,?,?) ON CONFLICT(discord_id) DO UPDATE SET player_id=excluded.player_id,
                    discord_name=excluded.discord_name,discord_username=excluded.discord_username,
                    updated_at=CURRENT_TIMESTAMP""", (did, pid, str(record.get("discord_name") or ""),
                    str(record.get("discord_username") or "")))
                con.execute("INSERT OR IGNORE INTO player_guilds(player_id,guild_id) VALUES(?,?)", (pid, gid))
            if base is None:
                # No base snapshot (hand-built data): the object is the whole truth.
                # Deactivate first so slot swaps and removals cannot violate the partial unique index.
                con.execute("""UPDATE roster_memberships SET active=0,
                    deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
                    WHERE guild_id=?""", (gid,))
                for did, pid in current.items():
                    record = players_now[did]
                    con.execute("""INSERT INTO roster_memberships(guild_id,player_id,squad_id,slot,active,deactivated_at)
                        VALUES(?,?,?,?,1,NULL) ON CONFLICT(guild_id,player_id) DO UPDATE SET
                        squad_id=excluded.squad_id,slot=excluded.slot,active=1,deactivated_at=NULL,
                        updated_at=CURRENT_TIMESTAMP""", (gid, pid, record.get("squad"), record.get("slot")))
            else:
                _merge_roster_changes(con, gid, players_now, current, base)
                data["_roster_base"] = _roster_base(players_now)

            con.execute("DELETE FROM squad_names WHERE guild_id=?", (gid,))
            con.executemany("INSERT INTO squad_names(guild_id,squad_id,name) VALUES(?,?,?)",
                [(gid, int(k), str(v)) for k, v in (data.get("squad_names") or {}).items()])
            con.execute("DELETE FROM discord_message_refs WHERE guild_id=?", (gid,))
            con.executemany("INSERT INTO discord_message_refs(guild_id,ref_kind,message_id) VALUES(?,?,?)",
                [(gid, str(k), v) for k, v in (data.get("message_ids") or {}).items()])

            day_raw = data.get("session_date") or data.get("grenade_date")
            if day_raw:
                day = parse_match_date(str(day_raw))
                con.execute("""INSERT INTO runtime_sessions
                    (guild_id,session_date,grenade_date,active,finished,last_grenade_step,skipped_grenade_steps_json)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(guild_id,session_date) DO UPDATE SET
                    grenade_date=excluded.grenade_date,active=excluded.active,finished=excluded.finished,
                    last_grenade_step=excluded.last_grenade_step,
                    skipped_grenade_steps_json=excluded.skipped_grenade_steps_json,updated_at=CURRENT_TIMESTAMP""",
                    (gid, day, data.get("grenade_date"), int(bool(data.get("kv_session_active"))),
                     int(bool(data.get("kv_finished"))), data.get("last_grenade_step"),
                     _json_text(data.get("skipped_grenade_steps") or [])))
                sid = int(con.execute("SELECT id FROM runtime_sessions WHERE guild_id=? AND session_date=?",
                                      (gid, day)).fetchone()[0])
                if data.get("kv_session_active") and not data.get("kv_finished"):
                    for did, pid in current.items():
                        member = data["players"][did]
                        squad = member.get("squad")
                        label = ("Без отряда" if squad is None else "Чемпионы" if squad == 99
                                 else f"Отряд {squad}")
                        name = (data.get("squad_names") or {}).get(str(squad))
                        if name and name != label:
                            label += f" · {name}"
                        con.execute("""INSERT OR IGNORE INTO session_roster
                            (session_id,player_id,discord_id,game_nick,squad_id,slot,squad_label)
                            VALUES(?,?,?,?,?,?,?)""",
                            (sid, pid, did, member["game_nick"], squad, member.get("slot"), label))
                # The tables below are rewritten from the runtime snapshot, which only knows the
                # active roster. Players who left it (/remove, unbound) are still part of this
                # day's history: keep their attendance and the owner of their voice time.
                current_pids = set(current.values())
                kept_attendance = [(sid, int(r[0]), int(r[1]), int(r[2])) for r in con.execute(
                    "SELECT player_id,came,in_voice FROM attendance WHERE session_id=?", (sid,))
                    if int(r[0]) not in current_pids]
                voice_owner = {str(r[0]): int(r[1]) for r in con.execute(
                    "SELECT discord_id,player_id FROM voice_checkpoints WHERE session_id=? AND player_id IS NOT NULL",
                    (sid,))}
                for table in ("attendance", "session_maps", "absent_dm_deliveries", "live_grenade_state", "voice_checkpoints"):
                    con.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
                con.executemany("INSERT INTO attendance(session_id,player_id,came,in_voice) VALUES(?,?,?,?)",
                    [(sid, current[did], int(bool(rec.get("came"))), int(bool(rec.get("in_voice"))))
                     for did, rec in (data.get("players") or {}).items() if did in current] + kept_attendance)
                maps = data.get("kv_maps") or {}
                con.executemany("INSERT INTO session_maps(session_id,position,map_name) VALUES(?,?,?)",
                    [(sid, pos, str(name)) for pos, name in enumerate(maps.get("maps") or [])])
                con.executemany("INSERT INTO absent_dm_deliveries(session_id,discord_id,player_id) VALUES(?,?,?)",
                    [(sid, str(did), current.get(str(did))) for did in dict.fromkeys(data.get("absent_dm_sent") or [])])
                con.executemany("INSERT INTO voice_checkpoints(session_id,discord_id,player_id,seconds) VALUES(?,?,?,?)",
                    [(sid, str(did), current.get(str(did), voice_owner.get(str(did))), float(value)) for did, value in
                     (data.get("voice_speak_seconds") or {}).items() if not isinstance(value, bool) and isinstance(value, (int, float)) and value >= 0])
                grenade_rows = []
                for nick, values in (data.get("grenade_history") or {}).items():
                    if not isinstance(values, dict):
                        continue
                    ids = _identity_ids(con, str(nick))
                    if len(ids) != 1:
                        continue
                    pid = next(iter(ids))
                    for step, value in values.items():
                        if not isinstance(value, bool) and isinstance(value, (int, float)) and value >= 0:
                            grenade_rows.append((sid, pid, str(step), int(value)))
                con.executemany("INSERT INTO live_grenade_state(session_id,player_id,step_id,value) VALUES(?,?,?,?)", grenade_rows)

                # Final cutover is one transaction: publish immutable historical
                # snapshots, close the session, and remove resumable checkpoints.
                # Empty live tables on a repeated save mean it was already finalized;
                # do not replace the historical rows with an empty snapshot.
                if bool(data.get("kv_finished")):
                    grenade_count = int(con.execute(
                        "SELECT COUNT(*) FROM live_grenade_state WHERE session_id=?", (sid,)
                    ).fetchone()[0])
                    voice_count = int(con.execute(
                        "SELECT COUNT(*) FROM voice_checkpoints WHERE session_id=?", (sid,)
                    ).fetchone()[0])
                    grenade_source = f"runtime-kv:{gid}:{day}"
                    voice_source = f"runtime-kv:{gid}:{day}"
                    if grenade_count:
                        con.execute("DELETE FROM grenade_session_stats WHERE source_key=?", (grenade_source,))
                        con.execute("""INSERT INTO grenade_session_stats
                            (source_key,player_id,stat_key,value,match_date,guild_id)
                            SELECT ?,player_id,step_id,value,?,? FROM live_grenade_state
                            WHERE session_id=?""", (grenade_source, day, gid, sid))
                    if voice_count:
                        con.execute("DELETE FROM voice_stats WHERE source_key=?", (voice_source,))
                        con.execute("""INSERT INTO voice_stats
                            (source_key,discord_id,player_id,seconds,session_date)
                            SELECT ?,discord_id,player_id,seconds,? FROM voice_checkpoints
                            WHERE session_id=?""", (voice_source, day, sid))
                    _ensure_final_daily_report(con, sid)
                    con.execute("UPDATE runtime_sessions SET active=0 WHERE id=?", (sid,))
                    con.execute("DELETE FROM live_grenade_state WHERE session_id=?", (sid,))
                    con.execute("DELETE FROM voice_checkpoints WHERE session_id=?", (sid,))
            con.commit()
            return gid
        except Exception:
            con.rollback()
            raise


def upsert_guild_config(db_path: Path | str, guild_id: int, *,
                        log_channel_id: int | None = None,
                        voice_channel_ids: list[int] | None = None,
                        access_role_ids: list[int] | None = None) -> None:
    ensure_schema(db_path)
    gid = int(guild_id)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("""INSERT INTO bot_guild_config(guild_id,log_channel_id) VALUES(?,?)
                ON CONFLICT(guild_id) DO UPDATE SET log_channel_id=excluded.log_channel_id,
                updated_at=CURRENT_TIMESTAMP""", (gid, log_channel_id))
            if voice_channel_ids is not None:
                con.execute("DELETE FROM guild_voice_channels WHERE guild_id=?", (gid,))
                con.executemany("INSERT INTO guild_voice_channels(guild_id,channel_id,position) VALUES(?,?,?)",
                                [(gid, int(cid), pos) for pos, cid in enumerate(dict.fromkeys(voice_channel_ids))])
            if access_role_ids is not None:
                con.execute("DELETE FROM guild_access_roles WHERE guild_id=?", (gid,))
                con.executemany("INSERT INTO guild_access_roles(guild_id,role_id) VALUES(?,?)",
                                [(gid, int(rid)) for rid in dict.fromkeys(access_role_ids)])
            con.commit()
        except Exception:
            con.rollback()
            raise


def get_guild_config(db_path: Path | str, guild_id: int) -> dict[str, Any] | None:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        row = con.execute("SELECT guild_id,log_channel_id FROM bot_guild_config WHERE guild_id=?",
                          (int(guild_id),)).fetchone()
        if row is None:
            return None
        return {"guild_id": int(row["guild_id"]), "log_channel_id": row["log_channel_id"],
                "voice_channel_ids": [int(r[0]) for r in con.execute(
                    "SELECT channel_id FROM guild_voice_channels WHERE guild_id=? ORDER BY position", (int(guild_id),))],
                "access_role_ids": [int(r[0]) for r in con.execute(
                    "SELECT role_id FROM guild_access_roles WHERE guild_id=? ORDER BY role_id", (int(guild_id),))]}


def upsert_roster_member(db_path: Path | str, guild_id: int, player_id: int, *,
                         squad_id: int | None = None, slot: int | None = None,
                         active: bool = True) -> None:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        con.execute("""INSERT INTO roster_memberships(guild_id,player_id,squad_id,slot,active,deactivated_at)
            VALUES(?,?,?,?,?,CASE WHEN ? THEN NULL ELSE CURRENT_TIMESTAMP END)
            ON CONFLICT(guild_id,player_id) DO UPDATE SET squad_id=excluded.squad_id,
            slot=excluded.slot,active=excluded.active,deactivated_at=excluded.deactivated_at,
            updated_at=CURRENT_TIMESTAMP""",
            (int(guild_id), int(player_id), squad_id, slot, int(active), int(active)))


def deactivate_roster_member(db_path: Path | str, guild_id: int, player_id: int) -> bool:
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        cur = con.execute("""UPDATE roster_memberships SET active=0,
            deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
            WHERE guild_id=? AND player_id=? AND active=1""", (int(guild_id), int(player_id)))
        return cur.rowcount > 0


def mark_roster_removed(db_path: Path | str, guild_id: int, *,
                        player_id: int | None = None,
                        discord_id: str | int | None = None) -> int:
    """Persist an explicit full-roster removal while retaining identity/history."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        if player_id is None and discord_id is not None:
            row = con.execute("SELECT player_id FROM discord_bindings WHERE discord_id=?",
                              (str(discord_id),)).fetchone()
            player_id = int(row[0]) if row else None
        if player_id is None:
            raise ValueError("player not found for roster removal")
        gid, pid = int(guild_id), int(player_id)
        con.execute("INSERT OR IGNORE INTO bot_guild_config(guild_id) VALUES(?)", (gid,))
        con.execute("""INSERT INTO roster_removals(guild_id,player_id) VALUES(?,?)
            ON CONFLICT(guild_id,player_id) DO UPDATE SET
            removed_at=CURRENT_TIMESTAMP,reason='explicit_remove'""", (gid, pid))
        con.execute("""UPDATE roster_memberships SET active=0,
            deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
            WHERE guild_id=? AND player_id=?""", (gid, pid))
        return pid


def restore_roster_member(db_path: Path | str, guild_id: int, *,
                          player_id: int | None = None,
                          discord_id: str | int | None = None) -> bool:
    """Clear an explicit-removal tombstone; the caller then activates membership."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        if player_id is None and discord_id is not None:
            row = con.execute("SELECT player_id FROM discord_bindings WHERE discord_id=?",
                              (str(discord_id),)).fetchone()
            player_id = int(row[0]) if row else None
        if player_id is None:
            return False
        cur = con.execute("DELETE FROM roster_removals WHERE guild_id=? AND player_id=?",
                          (int(guild_id), int(player_id)))
        return cur.rowcount > 0


class UnbindResult(NamedTuple):
    """Outcome of ``unbind_discord_everywhere`` / ``unbind_nick_everywhere``.

    ``status`` is ``"removed"`` (player taken out of the roster, all Discord
    bindings dropped), ``"alias_removed"`` (only a spare nickname was deleted,
    the player stays) or ``"not_found"`` (nothing matched, nothing was written).
    ``nick`` is the player's canonical nickname, ``discord_ids`` the Discord
    accounts that were unbound, ``alias`` the deleted spare nickname.
    """

    status: str
    player_id: int | None = None
    nick: str | None = None
    discord_ids: tuple[str, ...] = ()
    alias: str | None = None
    was_active: bool = False


def _unbind_player(con: sqlite3.Connection, gid: int, player_id: int,
                   first_discord_id: str | None = None) -> tuple[list[str], bool] | None:
    """Take one player out of the roster and drop every Discord binding it has.

    History, aliases and scans stay. Returns ``(unbound discord ids, was active)`` or
    ``None`` when there was nothing to do (not in the active roster, no binding).
    """
    was_active = con.execute(
        "SELECT 1 FROM roster_memberships WHERE guild_id=? AND player_id=? AND active=1",
        (gid, player_id)).fetchone() is not None
    ids = [str(row[0]) for row in con.execute(
        "SELECT discord_id FROM discord_bindings WHERE player_id=? ORDER BY discord_id", (player_id,))]
    if not was_active and not ids:
        return None
    if first_discord_id is not None and first_discord_id in ids:
        ids.remove(first_discord_id)
        ids.insert(0, first_discord_id)
    con.execute("INSERT OR IGNORE INTO bot_guild_config(guild_id) VALUES(?)", (gid,))
    con.execute("""INSERT INTO roster_removals(guild_id,player_id) VALUES(?,?)
        ON CONFLICT(guild_id,player_id) DO UPDATE SET
        removed_at=CURRENT_TIMESTAMP,reason='explicit_remove'""", (gid, player_id))
    con.execute("""UPDATE roster_memberships SET active=0,
        deactivated_at=COALESCE(deactivated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP
        WHERE guild_id=? AND player_id=?""", (gid, player_id))
    con.execute("DELETE FROM discord_bindings WHERE player_id=?", (player_id,))
    return ids, was_active


def unbind_discord_everywhere(db_path: Path | str, guild_id: int, discord_id: str | int) -> UnbindResult:
    """Explicit /remove by Discord account, over the whole database, in one transaction.

    Works for an account that is not in the active roster too. The player is taken
    out of the roster (``active=0`` plus a ``roster_removals`` record) and ALL of its
    Discord bindings are deleted, so its nickname is free for a new /add. Identity,
    history, aliases and scans are kept.
    """
    ensure_schema(db_path)
    did = str(discord_id)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT player_id FROM discord_bindings WHERE discord_id=?", (did,)).fetchone()
            if row is None:
                con.commit()
                return UnbindResult("not_found")
            pid = int(row[0])
            done = _unbind_player(con, int(guild_id), pid, did)
            nick_row = con.execute("SELECT canonical_nick FROM players WHERE id=?", (pid,)).fetchone()
            con.commit()
            ids, was_active = done if done is not None else ([], False)
            return UnbindResult("removed", pid, str(nick_row[0]) if nick_row else None,
                                tuple(ids), None, was_active)
        except Exception:
            con.rollback()
            raise


def unbind_nick_everywhere(db_path: Path | str, guild_id: int, nick: str) -> UnbindResult:
    """Explicit /remove by nickname (case-insensitive), over the whole database, in one transaction.

    A canonical nickname behaves like ``unbind_discord_everywhere`` (roster removal plus
    every Discord binding of that player, including a player nobody bound to Discord).
    A spare nickname (``player_aliases``) is simply deleted and the player stays in the
    roster. Identity, history and scans are kept either way.
    """
    ensure_schema(db_path)
    key = _norm(nick)
    if not key:
        return UnbindResult("not_found")
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            gid = int(guild_id)
            owners = [(int(r["id"]), str(r["canonical_nick"])) for r in con.execute(
                "SELECT id,canonical_nick FROM players ORDER BY id") if _norm(r["canonical_nick"]) == key]
            if owners:
                ids: list[str] = []
                first: tuple[int, str] | None = None
                was_active = False
                for pid, canonical in owners:
                    done = _unbind_player(con, gid, pid)
                    if done is None:
                        continue
                    first = first or (pid, canonical)
                    ids.extend(i for i in done[0] if i not in ids)
                    was_active = was_active or done[1]
                con.commit()
                if first is None:
                    return UnbindResult("not_found")
                return UnbindResult("removed", first[0], first[1], tuple(ids), None, was_active)
            spare = [(str(r["alias"]), int(r["player_id"])) for r in con.execute(
                "SELECT alias,player_id FROM player_aliases ORDER BY player_id,alias") if _norm(r["alias"]) == key]
            if not spare:
                con.commit()
                return UnbindResult("not_found")
            for alias, _pid in spare:
                con.execute("DELETE FROM player_aliases WHERE alias=?", (alias,))
            alias, pid = spare[0]
            owner = con.execute("SELECT canonical_nick FROM players WHERE id=?", (pid,)).fetchone()
            con.commit()
            return UnbindResult("alias_removed", pid, str(owner[0]) if owner else None, (), alias, False)
        except Exception:
            con.rollback()
            raise


def removed_roster_identities(db_path: Path | str, guild_id: int) -> dict[str, set[str]]:
    """Return normalized nicknames and Discord IDs blocked from source imports."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        rows = list(con.execute("""SELECT p.canonical_nick,d.discord_id
            FROM roster_removals x JOIN players p ON p.id=x.player_id
            LEFT JOIN discord_bindings d ON d.player_id=x.player_id
            WHERE x.guild_id=?""", (int(guild_id),)))
        return {
            "nicks": {_norm(str(r["canonical_nick"])) for r in rows},
            "discord_ids": {str(r["discord_id"]) for r in rows if r["discord_id"] is not None},
        }


def list_roster(db_path: Path | str, guild_id: int, *, include_inactive: bool = False) -> list[dict[str, Any]]:
    ensure_schema(db_path)
    where = "r.guild_id=?" + ("" if include_inactive else " AND r.active=1")
    with closing(connect(db_path)) as con:
        return [dict(row) for row in con.execute(f"""SELECT r.*,p.canonical_nick,
            d.discord_id,d.discord_name,d.discord_username FROM roster_memberships r
            JOIN players p ON p.id=r.player_id LEFT JOIN discord_bindings d ON d.player_id=p.id
            WHERE {where} ORDER BY r.active DESC,r.squad_id,r.slot,p.canonical_nick""", (int(guild_id),))]


def save_runtime_session(db_path: Path | str, guild_id: int, state: dict[str, Any]) -> int:
    """Atomically upsert session flags and its normalized attendance/maps/live checkpoints."""
    ensure_schema(db_path)
    day = parse_match_date(str(state["session_date"]))
    gid = int(guild_id)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("INSERT OR IGNORE INTO bot_guild_config(guild_id) VALUES(?)", (gid,))
            con.execute("""INSERT INTO runtime_sessions
                (guild_id,session_date,grenade_date,active,finished,last_grenade_step,skipped_grenade_steps_json)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(guild_id,session_date) DO UPDATE SET
                grenade_date=excluded.grenade_date,active=excluded.active,finished=excluded.finished,
                last_grenade_step=excluded.last_grenade_step,
                skipped_grenade_steps_json=excluded.skipped_grenade_steps_json,updated_at=CURRENT_TIMESTAMP""",
                (gid, day, state.get("grenade_date"), int(bool(state.get("active"))),
                 int(bool(state.get("finished"))), state.get("last_grenade_step"),
                 _json_text(state.get("skipped_grenade_steps") or [])))
            sid = int(con.execute("SELECT id FROM runtime_sessions WHERE guild_id=? AND session_date=?",
                                  (gid, day)).fetchone()[0])
            if "attendance" in state:
                con.execute("DELETE FROM attendance WHERE session_id=?", (sid,))
                con.executemany("INSERT INTO attendance(session_id,player_id,came,in_voice) VALUES(?,?,?,?)",
                    [(sid, int(pid), int(bool(v.get("came"))), int(bool(v.get("in_voice"))))
                     for pid, v in (state.get("attendance") or {}).items()])
            if "maps" in state:
                con.execute("DELETE FROM session_maps WHERE session_id=?", (sid,))
                con.executemany("INSERT INTO session_maps(session_id,position,map_name) VALUES(?,?,?)",
                                [(sid, i, str(name)) for i, name in enumerate(state.get("maps") or [])])
            if "grenades" in state:
                con.execute("DELETE FROM live_grenade_state WHERE session_id=?", (sid,))
                con.executemany("INSERT INTO live_grenade_state(session_id,player_id,step_id,value) VALUES(?,?,?,?)",
                    [(sid, int(pid), str(step), int(value)) for pid, values in (state.get("grenades") or {}).items()
                     for step, value in values.items()])
            if "voice" in state:
                con.execute("DELETE FROM voice_checkpoints WHERE session_id=?", (sid,))
                con.executemany("""INSERT INTO voice_checkpoints
                    (session_id,discord_id,player_id,seconds,state_json) VALUES(?,?,?,?,?)""",
                    [(sid, str(did), value.get("player_id"), float(value.get("seconds", 0)),
                      _json_text(value.get("state") or {})) for did, value in (state.get("voice") or {}).items()])
            con.commit()
            return sid
        except Exception:
            con.rollback()
            raise


def load_runtime_session(db_path: Path | str, guild_id: int, session_date: str) -> dict[str, Any] | None:
    ensure_schema(db_path)
    day = parse_match_date(session_date)
    with closing(connect(db_path)) as con:
        row = con.execute("SELECT * FROM runtime_sessions WHERE guild_id=? AND session_date=?",
                          (int(guild_id), day)).fetchone()
        if row is None:
            return None
        sid = int(row["id"])
        return {"id": sid, "session_date": row["session_date"], "grenade_date": row["grenade_date"],
                "active": bool(row["active"]), "finished": bool(row["finished"]),
                "last_grenade_step": row["last_grenade_step"],
                "skipped_grenade_steps": json.loads(row["skipped_grenade_steps_json"]),
                "attendance": {str(r["player_id"]): {"came": bool(r["came"]), "in_voice": bool(r["in_voice"])}
                    for r in con.execute("SELECT * FROM attendance WHERE session_id=?", (sid,))},
                "maps": [str(r[0]) for r in con.execute(
                    "SELECT map_name FROM session_maps WHERE session_id=? ORDER BY position", (sid,))],
                "grenades": _load_nested(con, "live_grenade_state", sid),
                "voice": {str(r["discord_id"]): {"player_id": r["player_id"], "seconds": r["seconds"],
                    "state": json.loads(r["state_json"])} for r in con.execute(
                    "SELECT * FROM voice_checkpoints WHERE session_id=?", (sid,))}}


def _load_nested(con: sqlite3.Connection, table: str, session_id: int) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for row in con.execute(f"SELECT player_id,step_id,value FROM {table} WHERE session_id=?", (session_id,)):
        out.setdefault(str(row["player_id"]), {})[str(row["step_id"])] = int(row["value"])
    return out


def finalize_runtime_session(db_path: Path | str, guild_id: int, session_date: str) -> dict[str, int]:
    """Atomically publish final live checkpoints and close the runtime session.

    Repeating this operation is safe: historical rows use deterministic source keys,
    and an already finalized/cleared session is a no-op.
    """
    ensure_schema(db_path)
    gid, day = int(guild_id), parse_match_date(session_date)
    grenade_source = f"runtime-kv:{gid}:{day}"
    voice_source = f"runtime-kv:{gid}:{day}"
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            session = con.execute(
                "SELECT id,finished FROM runtime_sessions WHERE guild_id=? AND session_date=?",
                (gid, day),
            ).fetchone()
            if session is None:
                raise ValueError(f"runtime session not found: {gid}/{day}")
            sid = int(session["id"])
            grenade_count = int(con.execute(
                "SELECT COUNT(*) FROM live_grenade_state WHERE session_id=?", (sid,)
            ).fetchone()[0])
            voice_count = int(con.execute(
                "SELECT COUNT(*) FROM voice_checkpoints WHERE session_id=?", (sid,)
            ).fetchone()[0])
            if not grenade_count and not voice_count and bool(session["finished"]):
                _ensure_final_daily_report(con, sid)
                con.commit()
                return {"grenades": 0, "voice": 0}

            con.execute("DELETE FROM grenade_session_stats WHERE source_key=?", (grenade_source,))
            con.execute("""INSERT INTO grenade_session_stats
                (source_key,player_id,stat_key,value,match_date,guild_id)
                SELECT ?,player_id,step_id,value,?,? FROM live_grenade_state
                WHERE session_id=?""", (grenade_source, day, gid, sid))
            con.execute("DELETE FROM voice_stats WHERE source_key=?", (voice_source,))
            con.execute("""INSERT INTO voice_stats
                (source_key,discord_id,player_id,seconds,session_date)
                SELECT ?,discord_id,player_id,seconds,? FROM voice_checkpoints
                WHERE session_id=?""", (voice_source, day, sid))
            _ensure_final_daily_report(con, sid)
            con.execute("""UPDATE runtime_sessions SET active=0,finished=1,
                updated_at=CURRENT_TIMESTAMP WHERE id=?""", (sid,))
            con.execute("DELETE FROM live_grenade_state WHERE session_id=?", (sid,))
            con.execute("DELETE FROM voice_checkpoints WHERE session_id=?", (sid,))
            con.commit()
            return {"grenades": grenade_count, "voice": voice_count}
        except Exception:
            con.rollback()
            raise


def reconciliation_status(db_path: Path | str) -> dict[str, Any]:
    """Return SQLite integrity and row counts for operational diagnostics."""
    ensure_schema(db_path)
    with closing(connect(db_path)) as con:
        return {
            "schema_version": int(con.execute("PRAGMA user_version").fetchone()[0]),
            "integrity": str(con.execute("PRAGMA integrity_check").fetchone()[0]),
            "foreign_key_violations": [tuple(r) for r in con.execute("PRAGMA foreign_key_check")],
            "counts": _table_counts(con),
        }


def export_snapshot(db_path: Path | str, guild_id: int, session_date: str | None = None) -> dict[str, Any]:
    """Compatibility snapshot for a later bot.py cutover; does not write players.json."""
    cfg = get_guild_config(db_path, guild_id) or {"guild_id": int(guild_id), "log_channel_id": None,
                                                   "voice_channel_ids": [], "access_role_ids": []}
    roster = list_roster(db_path, guild_id)
    result: dict[str, Any] = {"config": cfg, "players": {}}
    for row in roster:
        if row.get("discord_id") is not None:
            result["players"][str(row["discord_id"])] = {
                "game_nick": row["canonical_nick"], "discord_name": row.get("discord_name") or "",
                "discord_username": row.get("discord_username") or "", "squad": row.get("squad_id"),
                "slot": row.get("slot"), "came": False, "in_voice": False}
    if session_date:
        result["session"] = load_runtime_session(db_path, guild_id, session_date)
    return result


def parse_kv_daily_report(path: Path | str) -> dict[str, Any]:
    """Parse a generated scans/itogi report without inventing missing values.

    Stage columns are deltas (not cumulative snapshots): the generator subtracts
    consecutive gre-thr lifetime snapshots and writes their sum as ИТОГ.
    """
    source = Path(path)
    raw = source.read_bytes()
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    if not lines:
        raise ValueError(f"empty KV report: {source}")
    date_match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", lines[0].strip())
    if not date_match:
        raise ValueError(f"missing report date: {source}")
    match_date = parse_match_date(date_match.group(1))
    header_index = next((i for i, line in enumerate(lines) if "ИТОГ" in line), None)
    if header_index is None:
        raise ValueError(f"missing ИТОГ header: {source}")
    header = lines[header_index]
    stage_count = 4 if re.search(r"\bIV\b", header) else 3
    has_voice = "ВРЕМЯ" in header
    current_squad: str | None = None
    rows: list[dict[str, Any]] = []
    cell = r"(?:—|-|\d+)"
    row_re = re.compile(
        rf"^(?P<name>.+?)\s+(?P<values>{cell}(?:\s+{cell}){{{stage_count}}})"
        + (r"\s+(?P<voice>\d+:\d{2}|—|-)" if has_voice else "") + r"\s*$"
    )
    for line_no, line in enumerate(lines[header_index + 1:], start=header_index + 2):
        stripped = line.strip()
        if not stripped or set(stripped) <= {"-"}:
            continue
        if stripped.endswith(":"):
            current_squad = stripped[:-1]
            continue
        match = row_re.match(line)
        if not match:
            raise ValueError(f"unrecognized player row {source}:{line_no}: {line!r}")
        name_field = match.group("name").strip()
        username = None
        name_match = re.match(r"^(.*)\(([^()]*)\)$", name_field)
        if name_match:
            name_field = name_match.group(1).strip()
            username = name_match.group(2).strip() or None
        tokens = match.group("values").split()
        values = [None if token in ("—", "-") else int(token) for token in tokens]
        stages, total = values[:-1], values[-1]
        validate_grenade_total(stages, total)
        voice_seconds = None
        if has_voice and match.group("voice") not in ("—", "-"):
            minutes, seconds = map(int, match.group("voice").split(":"))
            if seconds >= 60:
                raise ValueError(f"invalid voice duration at {source}:{line_no}")
            voice_seconds = minutes * 60 + seconds
        rows.append({"row_no": len(rows) + 1, "raw_nick": name_field,
                     "discord_username": username, "squad_label": current_squad,
                     "stages": stages, "total_grenades": total,
                     "voice_seconds": voice_seconds})
    if not rows:
        raise ValueError(f"report has no player rows: {source}")
    return {"match_date": match_date, "stage_count": stage_count,
            "generated_at_text": lines[0].strip(), "source_path": str(source.resolve()),
            "source_sha256": hashlib.sha256(raw).hexdigest(),
            "source_mtime_ns": source.stat().st_mtime_ns, "rows": rows}


def import_kv_daily_report(db_path: Path | str, report_path: Path | str,
                           guild_id: int | None = None) -> dict[str, Any]:
    """Transactionally insert or replace one source report (corrections replace rows)."""
    parsed = parse_kv_daily_report(report_path)
    ensure_schema(db_path)
    scope_guild = int(guild_id or 0)
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            old = con.execute("SELECT id,source_sha256 FROM kv_daily_reports WHERE source_path=? AND guild_id=?",
                              (parsed["source_path"], scope_guild)).fetchone()
            if old and old["source_sha256"] == parsed["source_sha256"]:
                con.commit()
                return {"report_id": int(old["id"]), "status": "unchanged", "rows": len(parsed["rows"])}
            if old:
                report_id = int(old["id"])
                con.execute("DELETE FROM kv_daily_players WHERE report_id=?", (report_id,))
                con.execute("""UPDATE kv_daily_reports SET match_date=?,source_sha256=?,source_mtime_ns=?,
                    stage_count=?,generated_at_text=?,imported_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (parsed["match_date"], parsed["source_sha256"], parsed["source_mtime_ns"],
                     parsed["stage_count"], parsed["generated_at_text"], report_id))
                status = "corrected"
            else:
                report_id = int(con.execute("""INSERT INTO kv_daily_reports
                    (match_date,guild_id,source_path,source_sha256,source_mtime_ns,stage_count,generated_at_text)
                    VALUES(?,?,?,?,?,?,?)""", (parsed["match_date"], scope_guild, parsed["source_path"],
                    parsed["source_sha256"], parsed["source_mtime_ns"], parsed["stage_count"],
                    parsed["generated_at_text"])).lastrowid)
                status = "created"
            unresolved = 0
            for row in parsed["rows"]:
                match = match_player_in_connection(con, row["raw_nick"], guild_id)
                player_id = match.player_id if match.method == "exact" else None
                if player_id is None and row["discord_username"]:
                    binding = con.execute("SELECT player_id FROM discord_bindings WHERE discord_username=? COLLATE NOCASE",
                                          (row["discord_username"],)).fetchall()
                    if len(binding) == 1:
                        player_id = int(binding[0][0])
                unresolved += player_id is None
                con.execute("""INSERT INTO kv_daily_players
                    (report_id,row_no,player_id,raw_nick,discord_username,squad_label,voice_seconds,total_grenades)
                    VALUES(?,?,?,?,?,?,?,?)""", (report_id, row["row_no"], player_id, row["raw_nick"],
                    row["discord_username"], row["squad_label"], row["voice_seconds"], row["total_grenades"]))
                con.executemany("INSERT INTO kv_daily_grenade_stages(report_id,row_no,stage_no,grenades) VALUES(?,?,?,?)",
                                [(report_id, row["row_no"], i, value) for i, value in enumerate(row["stages"], 1)])
            con.commit()
            return {"report_id": report_id, "status": status, "rows": len(parsed["rows"]),
                    "unresolved": unresolved, "sha256": parsed["source_sha256"]}
        except Exception:
            con.rollback()
            raise


def import_kv_daily_reports(db_path: Path | str, reports_dir: Path | str,
                            guild_id: int | None = None, backup: bool = True) -> list[dict[str, Any]]:
    """Explicit offline entry point. Backup occurs before the first DB mutation."""
    db = Path(db_path)
    paths = sorted(Path(reports_dir).glob("*_итог.txt"))
    parsed = [parse_kv_daily_report(path) for path in paths]  # fail before backup/write
    if backup and db.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(db, db.with_name(f"{db.name}.{stamp}.kv-import.bak"))
    results = []
    for item, path in zip(parsed, paths):
        del item  # parsing above is the all-files validation gate
        results.append(import_kv_daily_report(db, path, guild_id))
    return results


def collect_stats_samples(
    db_path: Path | str,
    completed_logs_dir: Path | str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    guild_id: int | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper; completed txt reports are derived artifacts only."""
    del completed_logs_dir
    return collect_kv_daily_stats(
        db_path, date_from=date_from, date_to=date_to, guild_id=guild_id
    )


def list_kv_daily_dates(db_path, guild_id=None):
    ensure_schema(db_path)
    sql = "SELECT DISTINCT match_date FROM kv_daily_reports WHERE " + not_archived("kv_daily_reports.match_date")
    params: list[Any] = []
    if guild_id is not None:
        sql += " AND guild_id=?"
        params.append(int(guild_id))
    sql += " ORDER BY match_date DESC"
    with closing(connect(db_path)) as con:
        return [str(row[0]) for row in con.execute(sql, params)]


def save_kv_daily_report(
    db_path,
    match_date,
    guild_id,
    rows,
    stage_count,
    source_key=None,
    generated_at_text=None,
):
    day = parse_match_date(match_date)
    stage_count = int(stage_count)
    if stage_count not in (3, 4):
        raise ValueError("stage_count must be 3 or 4")
    normalized_rows = []
    for row in rows:
        nick = str(row.get("raw_nick") or row.get("nick") or "").strip()
        if not nick:
            continue
        stages = list(row.get("stages") or [])
        if len(stages) != stage_count:
            raise ValueError(f"{nick}: expected {stage_count} stages, got {len(stages)}")
        clean_stages = [None if value is None else max(0, int(value)) for value in stages]
        known = [value for value in clean_stages if value is not None]
        total = row.get("total_grenades")
        clean_total = None if total is None else max(0, int(total))
        validate_grenade_total(clean_stages, clean_total)
        voice = row.get("voice_seconds")
        attended = row.get("attended")
        if attended is not None:
            attended = int(bool(attended))
        normalized_rows.append(
            {
                "player_id": row.get("player_id"),
                "raw_nick": nick,
                "discord_username": row.get("discord_username"),
                "squad_label": row.get("squad_label"),
                "stages": clean_stages,
                "total_grenades": clean_total,
                "voice_seconds": None if voice is None else max(0, int(round(float(voice)))),
                "attended": attended,
            }
        )
    ensure_schema(db_path)
    payload = json.dumps(normalized_rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    source = source_key or f"runtime:{int(guild_id)}:{day}"
    with closing(connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            old = con.execute(
                "SELECT id FROM kv_daily_reports WHERE match_date=? AND guild_id=?",
                (day, int(guild_id)),
            ).fetchone()
            if old:
                con.execute("DELETE FROM kv_daily_reports WHERE id=?", (int(old[0]),))
            report_id = int(
                con.execute(
                    """INSERT INTO kv_daily_reports
                    (match_date,guild_id,source_path,source_sha256,format_version,stage_count,generated_at_text)
                    VALUES(?,?,?,?,1,?,?)""",
                    (day, int(guild_id), source, digest, stage_count, generated_at_text),
                ).lastrowid
            )
            stage_rows = 0
            for row_no, row in enumerate(normalized_rows, 1):
                player_id = row["player_id"]
                if player_id is None:
                    match = match_player_in_connection(con, row["raw_nick"], int(guild_id))
                    player_id = match.player_id if match.method == "exact" else None
                con.execute(
                    """INSERT INTO kv_daily_players
                    (report_id,row_no,player_id,raw_nick,discord_username,squad_label,voice_seconds,attended,total_grenades)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        report_id, row_no, player_id, row["raw_nick"],
                        row["discord_username"], row["squad_label"],
                        row["voice_seconds"], row["attended"], row["total_grenades"],
                    ),
                )
                for stage_no, value in enumerate(row["stages"], 1):
                    con.execute(
                        """INSERT INTO kv_daily_grenade_stages
                        (report_id,row_no,stage_no,grenades) VALUES(?,?,?,?)""",
                        (report_id, row_no, stage_no, value),
                    )
                    stage_rows += 1
            con.commit()
        except Exception:
            con.rollback()
            raise
    return {"report_id": report_id, "players": len(normalized_rows), "stages": stage_rows}


def collect_kv_daily_stats(db_path, date_from=None, date_to=None, guild_id=None):
    ensure_schema(db_path)
    start = parse_match_date(date_from) if date_from else None
    end = parse_match_date(date_to) if date_to else None
    if start and not end:
        end = start
    if end and not start:
        start = end
    if start and end and start > end:
        raise ValueError("Дата «с» не может быть позже даты «по»")
    samples: dict[int, dict[str, list[float]]] = {}
    completed_dates: set[str] = set()
    historical: dict[int, dict[str, Any]] = {}

    def add(player_id, metric, value):
        if player_id is None or value is None:
            return
        pair = samples.setdefault(int(player_id), {}).setdefault(metric, [0.0, 0.0])
        pair[0] += float(value)
        pair[1] += 1.0

    with closing(connect(db_path)) as con:
        bindings = {
            str(row["discord_id"]): int(row["player_id"])
            for row in con.execute("SELECT discord_id,player_id FROM discord_bindings")
        }
        scan_filters: list[str] = [not_archived("s.match_date")]
        scan_params: list[Any] = []
        if start:
            scan_filters.append("s.match_date>=?")
            scan_params.append(start)
        if end:
            scan_filters.append("s.match_date<=?")
            scan_params.append(end)
        if guild_id is not None:
            scan_filters.append("s.guild_id=?")
            scan_params.append(int(guild_id))
        scan_where = " WHERE " + " AND ".join(scan_filters) if scan_filters else ""
        scan_sql = """SELECT sp.player_id,sp.nick,sp.kills,sp.deaths,sp.assists,sp.score
                      FROM scan_players sp JOIN scans s ON s.id=sp.scan_id""" + scan_where
        for row in con.execute(scan_sql, scan_params):
            player_id = row["player_id"]
            if player_id is None:
                player_id = resolve_player_id_in_connection(con, str(row["nick"]), guild_id)
            add(player_id, "kills", row["kills"])
            add(player_id, "deaths", row["deaths"])
            add(player_id, "assists", row["assists"])
            add(player_id, "score", row["score"])

        report_filters: list[str] = [not_archived("r.match_date")]
        report_params: list[Any] = []
        if start:
            report_filters.append("r.match_date>=?")
            report_params.append(start)
        if end:
            report_filters.append("r.match_date<=?")
            report_params.append(end)
        if guild_id is not None:
            report_filters.append("r.guild_id=?")
            report_params.append(int(guild_id))
        report_where = " WHERE " + " AND ".join(report_filters) if report_filters else ""
        # день с табом: гранаты и войс считаются только у игроков с таба (см. tab_roster_by_day)
        prepare_tab_filter(con)
        eff_g = effective_grenades_sql("p.report_id", "p.row_no", "p.total_grenades")
        report_sql = (f"SELECT r.match_date,p.player_id,p.raw_nick,p.squad_label,{eff_g} AS total_grenades,p.voice_seconds,"
                      f"CASE WHEN {played_filter('r.match_date', 'p.player_id')} THEN 1 ELSE 0 END AS played "
                      """FROM kv_daily_reports r
                        JOIN kv_daily_players p ON p.report_id=r.id""" + report_where + " ORDER BY r.match_date,r.id")
        for row in con.execute(report_sql, report_params):
            completed_dates.add(str(row["match_date"]))
            if not row["played"]:
                continue
            add(row["player_id"], "grenades", row["total_grenades"])
            add(row["player_id"], "voice_seconds", row["voice_seconds"])
            if row["player_id"] is not None:
                label = row["squad_label"] or "Отряд неизвестен"
                squad_match = re.match(r"Отряд (\d+)\b", label)
                squad = int(squad_match[1]) if squad_match else (99 if label.startswith("Чемпионы") else None)
                historical[int(row["player_id"])] = {
                    "player_id": int(row["player_id"]), "game_nick": row["raw_nick"],
                    "squad": squad, "slot": None, "squad_label": label,
                }
        if start:
            for row in con.execute("SELECT id,canonical_nick FROM players"):
                if int(row["id"]) in samples:
                    historical.setdefault(int(row["id"]), {
                        "player_id": int(row["id"]), "game_nick": row["canonical_nick"],
                        "squad": None, "slot": None, "squad_label": "Отряд неизвестен",
                    })
            scope = " AND s.guild_id=?" if guild_id is not None else ""
            params = [start, end] + ([int(guild_id)] if guild_id is not None else [])
            for row in con.execute("""SELECT sr.* FROM session_roster sr
                    JOIN runtime_sessions s ON s.id=sr.session_id
                    WHERE s.session_date>=? AND s.session_date<=? AND """ + not_archived("s.session_date") + scope + " ORDER BY s.session_date,s.id", params):
                historical[int(row["player_id"])] = {
                    "player_id": int(row["player_id"]), "game_nick": row["game_nick"],
                    "squad": row["squad_id"], "slot": row["slot"], "squad_label": row["squad_label"],
                }
    return {
        "samples": samples,
        "bindings": bindings,
        "completed_dates": completed_dates,
        "date_from": start,
        "date_to": end,
        "historical_roster": list(historical.values()) if start else None,
    }
