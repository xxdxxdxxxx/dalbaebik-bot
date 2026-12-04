from __future__ import annotations
import ast
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot

class RuntimeLogicTests(unittest.TestCase):
    def test_schedule(self):
        thu=bot.MSK.localize(datetime(2026,9,17,12)); sun=bot.MSK.localize(datetime(2026,9,20,12))
        self.assertEqual(bot.kv_start(thu).strftime("%H:%M"),"19:30")
        self.assertEqual([t.strftime("%H:%M") for _,t,_ in bot.kv_grenade_steps(thu)],["20:00","20:25","20:50","21:15"])
        self.assertEqual(bot.kv_start(sun).strftime("%H:%M"),"18:30")
        self.assertEqual([t.strftime("%H:%M") for _,t,_ in bot.kv_grenade_steps(sun)],["19:00","19:25","19:50","20:15","20:40"])
    def test_setup_source(self):
        source=Path(bot.__file__).read_text(encoding="utf-8")
        tree=ast.parse(source)
        setup=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="cmd_setup")
        self.assertNotIn("match_date",{n.id for n in ast.walk(setup) if isinstance(n,ast.Name)})
class LateStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_late_fake_session(self):
        late=bot.MSK.localize(datetime(2026,9,17,22)); data=bot.default_db()
        with patch.object(bot,"now_msk",return_value=late): result=await bot.ensure_session_reset(data)
        self.assertFalse(result["kv_session_active"]); self.assertIsNone(result["session_date"])


class DaveAndPingRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_dave_silence_bypass_and_ciphertext_skip(self):
        if not getattr(bot, "VOICE_RECV_AVAILABLE", False) or getattr(bot, "_davey", None) is None:
            self.skipTest("voice_recv / davey unavailable")
        from discord.ext.voice_recv import opus as vr_opus
        from types import SimpleNamespace

        decrypt_calls = []

        class FakeSession:
            ready = True

            def can_passthrough(self, uid):
                return False

            def decrypt(self, uid, media_type, data):
                decrypt_calls.append((uid, bytes(data)))
                raise ValueError("Failed to decrypt: DecryptionFailed(InvalidHeader)")

        conn = SimpleNamespace(dave_session=FakeSession(), dave_protocol_version=1)
        decoder = SimpleNamespace(
            sink=SimpleNamespace(voice_client=SimpleNamespace(_connection=conn)),
            _cached_id=12345,
            _get_cached_member=lambda: None,
        )

        # 1. 3-byte Opus silence bypasses session.decrypt completely
        silence_pkt = SimpleNamespace(decrypted_data=bot.VOICE_SCAN_OPUS_SILENCE)
        _, _, res = vr_opus.PacketDecoder._dave_decrypt_inplace(decoder, silence_pkt)
        self.assertEqual(res, "opus_silence")
        self.assertEqual(decrypt_calls, [])

        # 2. Undecrypted DAVE frame (0xFAFA trailer) with unknown_sender skips libopus
        decoder._cached_id = None
        decoder._dave_decrypt_inplace = lambda pkt: vr_opus.PacketDecoder._dave_decrypt_inplace(decoder, pkt)
        dave_pkt = SimpleNamespace(decrypted_data=b"\x01\x02\x03\xfa\xfa")
        out = vr_opus.PacketDecoder._process_packet(decoder, dave_pkt)
        self.assertEqual(out.pcm, b"")

    async def test_dm_never_came_respects_global_and_user_ping_toggles(self):
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from tools import chats
        import player_store

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pings.sqlite3"
            player_store.ensure_schema(db_path)
            did_a, did_b, did_sub = "100000000000000011", "100000000000000012", "100000000000000013"
            fake_db = {
                "players": {
                    did_a: {"game_nick": "Alpha", "came": False, "squad": 1},
                    did_b: {"game_nick": "Bravo", "came": False, "squad": 2},
                    did_sub: {"game_nick": "Champ", "came": False, "squad": 99},
                },
                "absent_dm_sent": [],
            }
            sent_to = []

            async def fake_resolve(guild, uid):
                async def _send(msg):
                    sent_to.append((str(uid), msg))
                return SimpleNamespace(id=uid, mention=f"<@{uid}>", send=_send)

            with (
                patch.object(bot, "PLAYER_DB_PATH", str(db_path)),
                patch.object(bot, "load_db", side_effect=lambda: fake_db),
                patch.object(bot, "save_db", side_effect=lambda d: None),
                patch.object(bot, "resolve_user_for_dm", side_effect=fake_resolve),
                patch.object(bot.asyncio, "sleep", new=AsyncMock(return_value=None)),
            ):
                chats.set_global_ping_enabled(db_path, False)
                off_res = await bot.dm_never_came_players(None, fixed_text="Го на КВ")
                self.assertTrue(off_res["global_disabled"])
                self.assertEqual((off_res["ok"], off_res["never_came_total"], off_res["skip_subs"]), (0, 2, 1))
                self.assertEqual(sent_to, [])

                chats.set_global_ping_enabled(db_path, True)
                chats.set_user_ping_enabled(db_path, did_a, False)
                on_res = await bot.dm_never_came_players(None, force_resend=True, fixed_text="Го на КВ")
                self.assertFalse(on_res["global_disabled"])
                self.assertEqual((on_res["ok"], on_res["skip_muted"], on_res["skip_subs"]), (1, 1, 1))
                self.assertEqual([u for u, _ in sent_to], [did_b])


if __name__=="__main__": unittest.main()
