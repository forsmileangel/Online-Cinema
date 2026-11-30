"""Travel mode: one TV listed and sent commands; with it off, devices and casting are as before."""
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from backend import cast, cast_devices, cast_session, db, dlna, main, travel
from backend.models import CastPlayIn

ROOM = "dlna:16808c4a-711b-43b0-b7d7-9a076dd4652f"
NEXT_DOOR = "dlna:0f6c1e1a-0000-4000-8000-000000000002"
CHROMECAST = "3b1f5c4e-9a0d-4f3e-8f43-6a2b1c0d9e77"
OTHER_CHROMECAST = "9d2e8a41-1c3b-4b5a-9e7f-0a1b2c3d4e5f"
NAME = "[TV] Samsung 7 Series (50)"  # Both rooms' TVs answer to this.


def renderer(uuid, host):
    return dlna.Renderer(uuid, NAME, host, f"http://{host}:9197/dmr/upnp/control/AVTransport1")


def chromecast(uuid, host, name="Room"):
    device = Mock(uuid=uuid, cast_info=SimpleNamespace(host=host, friendly_name=name, model_name="Chromecast"))
    device.socket_client.is_stopped = False
    return device


class TravelTestCase(unittest.TestCase):
    """A private settings database; discovery, ARP and sockets are mocks."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        db._init(self.conn)
        self.addCleanup(self.conn.close)
        self.library = Mock()
        self.library.get_chromecasts.return_value = ([], Mock())
        for target, name, value in ((db, "connect", Mock(return_value=self.conn)),
                                    (cast, "_casts", {}), (cast, "_active", {}), (cast, "_browsers", {}),
                                    (cast, "_cc", Mock(return_value=self.library)),
                                    (cast_devices, "learn_mac", Mock(return_value="")),
                                    (cast_session, "_sessions", {}),
                                    (dlna, "discover", Mock(side_effect=AssertionError("no SSDP")))):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        db._settings_changed()
        self.addCleanup(db._settings_changed)

    def travel(self, tv=ROOM):
        db.set_setting(travel.MODE, "1")
        db.set_setting(travel.TV, tv)

    def network(self, renderers=(), casts=()):
        dlna.discover.side_effect = None
        dlna.discover.return_value = list(renderers)
        self.library.get_chromecasts.return_value = (list(casts), Mock())

    def uuids(self, devices):
        return sorted(d["uuid"] for d in devices)


class ListTests(TravelTestCase):
    def setUp(self):
        super().setUp()
        self.room, self.next_door = renderer(ROOM, "192.168.1.10"), renderer(NEXT_DOOR, "192.168.1.11")
        self.cc, self.other_cc = chromecast(CHROMECAST, "192.168.1.20"), chromecast(OTHER_CHROMECAST, "192.168.1.21")
        self.network([self.room, self.next_door], [self.cc, self.other_cc])

    def test_off_lists_and_remembers_every_device_as_before(self):
        self.assertFalse(travel.enabled())
        devices = cast.discover(.01)
        self.assertEqual(self.uuids(devices), sorted([ROOM, NEXT_DOOR, CHROMECAST, OTHER_CHROMECAST]))
        self.assertEqual(sorted(cast_devices.records()), sorted([ROOM, NEXT_DOOR, CHROMECAST, OTHER_CHROMECAST]))
        self.assertEqual(sorted(cast._casts), sorted([ROOM, NEXT_DOOR, CHROMECAST, OTHER_CHROMECAST]))
        self.other_cc.socket_client.disconnect.assert_not_called()

    def test_on_lists_only_the_room_dlna_tv_of_two_with_one_name(self):
        self.travel(ROOM)
        devices = cast.discover(.01)
        self.assertEqual(self.uuids(devices), [ROOM])
        self.assertEqual(devices[0]["host"], "192.168.1.10")
        self.assertEqual(sorted(cast._casts), [ROOM])
        self.assertEqual(sorted(cast_devices.records()), [ROOM])  # Other rooms' TVs are not remembered.
        for other in (self.cc, self.other_cc):
            other.socket_client.disconnect.assert_called_once()  # Discovery objects released, never connected.
        self.assertEqual(cast._browsers, {})

    def test_on_lists_only_the_room_chromecast(self):
        self.travel(CHROMECAST)
        devices = cast.discover(.01)
        self.assertEqual(self.uuids(devices), [CHROMECAST])
        self.assertEqual(devices[0]["kind"], "chromecast")
        self.assertEqual(sorted(cast._casts), [CHROMECAST])
        self.cc.socket_client.disconnect.assert_not_called()
        self.other_cc.socket_client.disconnect.assert_called_once()

    def test_on_without_a_tv_lists_nothing(self):
        self.travel("")
        self.assertEqual(cast.discover(.01), [])
        self.assertEqual(cast._casts, {})

    def test_remembered_tvs_are_hidden_while_on_and_back_when_off(self):
        cast.discover(.01)  # At home: all four remembered.
        self.network()  # Nothing answers now; the remembered list is what is shown.
        self.travel(NEXT_DOOR)
        self.assertEqual(self.uuids(cast.discover(.01)), [NEXT_DOOR])
        db.set_setting(travel.TV, "")
        self.assertEqual(cast.discover(.01), [])
        db.set_setting(travel.MODE, "0")
        self.assertEqual(self.uuids(cast.discover(.01)), sorted([ROOM, NEXT_DOOR, CHROMECAST, OTHER_CHROMECAST]))

    def test_the_devices_api_lists_only_the_travel_tv(self):
        self.travel(ROOM)
        with patch.object(cast.lan, "ipv4_lan", return_value=["192.168.1.2"]):
            body = main.cast_devices()
        self.assertEqual(self.uuids(body["devices"]), [ROOM])
        db.set_setting(travel.MODE, "0")
        with patch.object(cast.lan, "ipv4_lan", return_value=["192.168.1.2"]):
            body = main.cast_devices()
        self.assertEqual(len(body["devices"]), 4)


class CommandTests(TravelTestCase):
    def setUp(self):
        super().setUp()
        self.room, self.next_door = renderer(ROOM, "192.168.1.10"), renderer(NEXT_DOOR, "192.168.1.11")
        for device in (self.room, self.next_door):
            cast._casts[device.uuid] = device
            for method in ("play", "control", "command", "status"):
                setattr(device, method, Mock(side_effect=AssertionError(f"{device.uuid} was sent {method}")))
        cast_devices.remember([dict(uuid=d.uuid, name=d.name, host=d.host, kind="dlna") for d in (self.room, self.next_door)])

    def assertRefused(self, call, *args, **kwargs):
        with self.assertRaises(travel.OtherTv) as caught:
            call(*args, **kwargs)
        self.assertIn("旅遊模式", str(caught.exception))
        return caught.exception

    def test_off_sends_commands_to_any_tv_as_before(self):
        self.assertEqual(cast._cast(NEXT_DOOR), (NEXT_DOOR, self.next_door))
        cast.select(NEXT_DOOR)
        self.assertEqual(cast.selected_uuid(), NEXT_DOOR)
        self.assertEqual(cast._cast(), (NEXT_DOOR, self.next_door))
        self.assertEqual(travel.visible([{"uuid": "x"}]), [{"uuid": "x"}])
        travel.check("anything")

    def test_on_refuses_every_command_for_another_tv_before_it_is_sent(self):
        self.travel(ROOM)
        db.set_setting("cast_uuid", NEXT_DOOR)  # Picked at home or in the last hotel.
        content = "http://192.168.1.2:6969/api/hls?u=x"
        self.assertRefused(cast.select, NEXT_DOOR)
        self.assertEqual(cast.selected_uuid(), NEXT_DOOR)
        for uuid in (NEXT_DOOR, ""):  # "" is the selected TV.
            with self.subTest(uuid=uuid):
                self.assertRefused(cast._cast, uuid)
                self.assertRefused(cast.play, content, "video/mp4", "T", 0, uuid)
                self.assertRefused(cast.control, "pause", None, uuid, content)
                self.assertRefused(cast.control, "volume", None, uuid, content, volume_level=.5)
                self.assertRefused(cast.status, uuid)
                self.assertRefused(cast.lan_media_origin, NEXT_DOOR)
        cast._active[NEXT_DOOR] = content + "&cast_session=abc-1"
        self.assertRefused(cast.reconnect, NEXT_DOOR, content + "&cast_session=abc-1", "abc", "T")

    def test_on_without_a_tv_refuses_all_and_says_how_to_pick_one(self):
        self.travel("")
        error = self.assertRefused(cast.select, ROOM)
        self.assertIn("還沒指定", str(error))
        self.assertRefused(cast._cast, ROOM)

    def test_on_sends_commands_to_the_travel_tv_as_before(self):
        self.travel(ROOM)
        cast.select(ROOM)
        self.assertEqual(cast.selected_uuid(), ROOM)
        self.assertEqual(cast._cast(), (ROOM, self.room))
        self.room.status = Mock(return_value=dict(uuid=ROOM, playing=True, paused=False, idle=False, buffering=False,
                                                  content_id="c", title="", current_time=1, duration=9, idle_reason=""))
        self.assertTrue(cast.status(ROOM)["playing"])

    def test_wake_refuses_another_tv_before_any_packet(self):
        self.travel(ROOM)
        with patch.object(cast_devices.socket, "socket") as sock, patch("ifaddr.get_adapters", return_value=[]):
            self.assertRefused(cast_devices.wake_and_wait, NEXT_DOOR, lambda: True)
            sock.assert_not_called()

    def test_wake_still_wakes_the_travel_tv(self):
        self.travel(ROOM)
        cast_devices.configure(ROOM, "10:20:30:40:50:60")
        dlna.discover.side_effect = None
        dlna.discover.return_value = [renderer(ROOM, "192.168.1.10")]
        with patch.object(cast_devices.socket, "socket") as sock, patch("ifaddr.get_adapters", return_value=[]), \
                patch.object(cast, "adopt") as adopt:
            cast_devices.wake_and_wait(ROOM, lambda: True, timeout=5)
        sock.return_value.__enter__.return_value.sendto.assert_called_once()
        self.assertEqual(adopt.call_args.args[0].uuid, ROOM)

    def test_the_play_api_refuses_another_tv(self):
        self.travel(ROOM)
        db.set_setting("lan_tv", "1")
        with patch.object(cast_session, "start") as start:
            with self.assertRaises(HTTPException) as caught:
                main.cast_play(CastPlayIn(managed=True, uuid=NEXT_DOOR, url="/api/hls?u=x"))
            self.assertEqual(caught.exception.status_code, 400)
            self.assertIn("旅遊模式", caught.exception.detail)
            start.assert_not_called()
            with patch.object(main, "assert_hls_url", side_effect=lambda url: url), \
                    patch.object(cast_session, "cancel") as cancel, self.assertRaises(HTTPException) as caught:
                main.cast_play(CastPlayIn(uuid=NEXT_DOOR, url="/api/hls?u=https%3A%2F%2Fcdn.example.com%2Fa.m3u8"))
            self.assertIn("旅遊模式", caught.exception.detail)
            cancel.assert_not_called()  # The other TV's running session is left alone.


class SessionTests(TravelTestCase):
    def setUp(self):
        super().setUp()
        self.thread = patch.object(cast_session.threading.Thread, "start")
        self.start = self.thread.start()
        self.addCleanup(self.thread.stop)

    def checkpoint(self, uuid):
        """A cast this server started before it restarted, as it is saved."""
        session = cast_session.PlaybackSession(dict(uuid=uuid, title="T"))
        snapshot = dict(session.get(), content_id=f"http://192.168.1.2:6969/api/hls?u=x&cast_session={session.id}-1",
                        phase="playing", playing=True)
        record = json.dumps({"body": session.body, "snapshot": snapshot, "episode_ids": [], "epoch": 1})
        db.set_setting("cast_session:" + uuid, record)
        return record

    def test_a_new_session_for_another_tv_is_refused_and_the_running_one_kept(self):
        self.travel(ROOM)
        running = cast_session.PlaybackSession(dict(uuid=NEXT_DOOR))
        cast_session._sessions[NEXT_DOOR] = running
        record = self.checkpoint(NEXT_DOOR)
        with self.assertRaises(travel.OtherTv):
            cast_session.start(dict(uuid=NEXT_DOOR, url="/api/hls?u=x"))
        self.assertIs(cast_session._sessions[NEXT_DOOR], running)
        self.assertFalse(running.cancelled.is_set())
        self.assertEqual(db.get_setting("cast_session:" + NEXT_DOOR), record)
        self.start.assert_not_called()

    def test_a_session_for_the_travel_tv_starts(self):
        self.travel(ROOM)
        self.assertEqual(cast_session.start(dict(uuid=ROOM, url="/api/hls?u=x"))["uuid"], ROOM)
        self.start.assert_called_once()

    def test_after_a_restart_another_tv_is_not_taken_back(self):
        self.travel(ROOM)
        record = self.checkpoint(NEXT_DOOR)
        with patch.object(cast, "reconnect") as reconnect:
            self.assertIsNone(cast_session.get(NEXT_DOOR))
            with self.assertRaises(ValueError):
                cast_session.control(NEXT_DOOR, "any", "pause")
            reconnect.assert_not_called()
        self.start.assert_not_called()
        self.assertNotIn(NEXT_DOOR, cast_session._sessions)
        self.assertEqual(db.get_setting("cast_session:" + NEXT_DOOR), record)  # Still there for when travel mode is off.

    def test_after_a_restart_the_travel_tv_is_taken_back(self):
        self.travel(ROOM)
        self.checkpoint(ROOM)
        self.assertEqual(cast_session.get(ROOM)["phase"], "reconnecting")
        self.start.assert_called_once()

    def test_off_takes_back_any_tv_as_before(self):
        self.checkpoint(NEXT_DOOR)
        self.assertEqual(cast_session.get(NEXT_DOOR)["phase"], "reconnecting")
        self.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
