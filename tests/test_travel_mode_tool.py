"""tools/travel-mode.py: address ranges, PowerShell commands and on/off, all without a network, UAC or firewall."""
import base64
import importlib.util
import io
import json
import pathlib
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend import db, dlna, settings, travel

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("travel_mode_tool", ROOT / "tools" / "travel-mode.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)
_SCAN = tool.scan  # The real scan, kept before ToolTestCase replaces it for every other test.

TV = dict(uuid="dlna:16808c4a-711b-43b0-b7d7-9a076dd4652f", name="[TV] Samsung 7 Series (50)",
          host="192.168.1.10", kind="dlna", model="")
NEIGHBOUR = dict(TV, uuid="dlna:0f6c1e1a-0000-4000-8000-000000000002", host="192.168.1.11")
CHROMECAST = dict(uuid="3b1f5c4e-9a0d-4f3e-8f43-6a2b1c0d9e77", name="Room Chromecast", host="192.168.1.20",
                  kind="chromecast", model="Chromecast")
ALL = 2 ** 32


def good_rule(tv_ip="192.168.1.10"):
    return dict(name=tool.RULE_NAME, display_name=tool.RULE_DISPLAY, enabled="True", direction="Inbound", action="Block",
                profile="Any", protocol="TCP", local_port=[str(settings.PORT)], remote_address=tool.block_ranges(tv_ip))


class RangeTests(unittest.TestCase):
    def test_every_address_but_the_tv_is_blocked(self):
        cases = {
            "192.168.1.10": ["0.0.0.0-192.168.1.9", "192.168.1.11-255.255.255.255"],
            "192.168.1.0": ["0.0.0.0-192.168.0.255", "192.168.1.1-255.255.255.255"],
            "10.0.0.255": ["0.0.0.0-10.0.0.254", "10.0.1.0-255.255.255.255"],
            "0.0.0.1": ["0.0.0.0", "0.0.0.2-255.255.255.255"],
            "255.255.255.254": ["0.0.0.0-255.255.255.253", "255.255.255.255"],
            "0.0.0.0": ["0.0.0.1-255.255.255.255"],
            "255.255.255.255": ["0.0.0.0-255.255.255.254"],
        }
        for ip, expected in cases.items():
            with self.subTest(ip=ip):
                self.assertEqual(tool.block_ranges(ip), expected)
                runs = tool.covered(expected)
                self.assertEqual(sum(last - first + 1 for first, last in runs), ALL - 1)
                self.assertEqual(tool.allowed_address({"remote_address": expected}), ip)

    def test_anything_but_one_ipv4_address_is_refused(self):
        for bad in ("", "fe80::1", "192.168.1", "192.168.1.300", "192.168.1.10-192.168.1.12", "192.168.1.0/24", " "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tool.block_ranges(bad)

    def test_rule_is_judged_by_the_addresses_it_covers_not_how_windows_writes_them(self):
        self.assertTrue(tool.rule_matches(good_rule(), "192.168.1.10"))
        rewritten = dict(good_rule(), remote_address=["0.0.0.0/1", "128.0.0.0-192.168.1.9", "192.168.1.11-255.255.255.255"])
        self.assertTrue(tool.rule_matches(rewritten, "192.168.1.10"))
        self.assertTrue(tool.rule_matches(good_rule("0.0.0.1"), "0.0.0.1"))
        self.assertEqual(tool.allowed_address(rewritten), "192.168.1.10")
        for wrong in (dict(good_rule(), action="Allow"), dict(good_rule(), remote_address=["Any"]),
                      dict(good_rule(), remote_address=[]), dict(good_rule(), local_port=["6971"]),
                      dict(good_rule(), enabled="False"), dict(good_rule(), direction="Outbound"),
                      dict(good_rule(), protocol="UDP"), dict(good_rule(), profile="Public"), None):
            with self.subTest(wrong=wrong):
                self.assertFalse(tool.rule_matches(wrong, "192.168.1.10"))
        self.assertFalse(tool.rule_matches(good_rule("192.168.1.10"), "192.168.1.12"))  # The TV moved (DHCP).
        self.assertEqual(tool.allowed_address({"remote_address": ["Any"]}), "")


class CommandStringTests(unittest.TestCase):
    result = pathlib.Path(r"C:\Temp\o'brien\result.txt")

    def test_names_are_fixed_per_site_and_carry_the_port(self):
        self.assertIn(str(settings.PORT), tool.RULE_NAME)
        self.assertIn(settings.APP_NAME, tool.RULE_NAME)
        self.assertEqual(tool.PORT, settings.PORT)

    def test_quotes_cannot_end_a_powershell_string(self):
        self.assertEqual(tool.ps_quote("o'brien"), "'o''brien'")
        self.assertEqual(tool.ps_quote("a\u2019b"), "'a\u2019\u2019b'")
        self.assertEqual(base64.b64decode(tool.encode("é 中")).decode("utf-16-le"), "é 中")

    def test_create_replaces_the_old_rule_and_blocks_all_but_the_tv(self):
        script = tool.create_script("192.168.1.10", self.result)
        name = tool.ps_quote(tool.RULE_NAME)
        self.assertLess(script.index(f"Get-NetFirewallRule -Name {name} -ErrorAction SilentlyContinue | Remove-NetFirewallRule"),
                        script.index(f"New-NetFirewallRule -Name {name}"))
        self.assertIn(f"-Direction Inbound -Action Block -Protocol TCP -LocalPort {settings.PORT}", script)
        self.assertIn("-RemoteAddress @('0.0.0.0-192.168.1.9','192.168.1.11-255.255.255.255') -Profile Any -Enabled True", script)
        self.assertIn("Set-Content -LiteralPath 'C:\\Temp\\o''brien\\result.txt' -Value 'ok'", script)
        self.assertIn("'error: ' + $_.Exception.Message", script)
        self.assertIn("-RemoteAddress @('0.0.0.0','0.0.0.2-255.255.255.255')", tool.create_script("0.0.0.1", self.result))
        with self.assertRaises(ValueError):
            tool.create_script("fe80::1", self.result)

    def test_remove_and_query_only_touch_this_rule(self):
        name = tool.ps_quote(tool.RULE_NAME)
        remove = tool.remove_script(self.result)
        self.assertIn(f"Get-NetFirewallRule -Name {name} -ErrorAction SilentlyContinue | Remove-NetFirewallRule", remove)
        self.assertNotIn("New-NetFirewallRule", remove)
        query = tool.query_script()
        self.assertIn(f"Get-NetFirewallRule -Name {name}", query)
        for verb in ("New-NetFirewallRule", "Remove-NetFirewallRule", "Set-NetFirewallRule", "RunAs"):
            self.assertNotIn(verb, query)
        self.assertTrue(query.rstrip().endswith("exit 0"))

    def test_elevation_passes_the_script_encoded_at_both_levels(self):
        script = tool.create_script("192.168.1.10", self.result)
        argv = tool.elevated_command(script)
        self.assertEqual(argv[0], "powershell.exe")
        self.assertEqual(argv[-2], "-EncodedCommand")
        self.assertFalse(any('"' in part or "'" in part for part in argv))  # Nothing a command line could split.
        outer = base64.b64decode(argv[-1]).decode("utf-16-le")
        self.assertIn("Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -WindowStyle Hidden", outer)
        inner = outer.split("'-EncodedCommand','", 1)[1].split("'", 1)[0]
        self.assertEqual(base64.b64decode(inner).decode("utf-16-le"), script)


class ToolTestCase(unittest.TestCase):
    """An in-memory settings database; any PowerShell call not mocked by the test fails it."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        db._init(self.conn)
        self.addCleanup(self.conn.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, name, value in ((db, "connect", Mock(return_value=self.conn)),
                                    (tool.subprocess, "run", Mock(side_effect=AssertionError("no real PowerShell"))),
                                    (tool, "scan", Mock(side_effect=AssertionError("no real network"))),
                                    (tool.tempfile, "gettempdir", Mock(return_value=self.tmp.name)),
                                    (tool, "WINDOWS", True)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        db._settings_changed()
        self.addCleanup(db._settings_changed)

    def settings(self):
        return {row["key"]: row["value"] for row in self.conn.execute("SELECT key, value FROM settings")}

    def run_quietly(self, fn, *args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            code = fn(*args, **kwargs)
        return code, out.getvalue()


class OnOffTests(ToolTestCase):
    def firewall(self, elevated=(True, ""), rules=None):
        rules = list(rules or [])
        run = patch.object(tool, "run_elevated", Mock(return_value=elevated))
        query = patch.object(tool, "query_rule", Mock(side_effect=lambda name=tool.RULE_NAME: rules.pop(0) if rules else None))
        mocks = run.start(), query.start()
        self.addCleanup(run.stop)
        self.addCleanup(query.stop)
        return mocks

    def test_a_tv_that_is_not_found_now_changes_nothing(self):
        db.set_setting("lan_tv", "0")
        run, _ = self.firewall()
        before = self.settings()
        code, out = self.run_quietly(tool.turn_on, "dlna:missing", devices=[TV, NEIGHBOUR, CHROMECAST])
        self.assertEqual(code, 2)
        self.assertIn("沒有改任何設定", out)
        self.assertEqual(self.settings(), before)
        run.assert_not_called()

    def test_on_scans_first_when_not_given_devices(self):
        db.set_setting("lan_tv", "0")
        self.firewall(rules=[good_rule(), good_rule()])
        tool.scan.side_effect = None
        tool.scan.return_value = [TV]
        code, _ = self.run_quietly(tool.turn_on, TV["uuid"])
        self.assertEqual(code, 0)
        tool.scan.assert_called_once_with()

    def test_on_sets_the_tv_opens_the_lan_and_blocks_everyone_else(self):
        db.set_setting("lan_tv", "0")
        run, _ = self.firewall(rules=[good_rule(), good_rule()])
        code, out = self.run_quietly(tool.turn_on, TV["uuid"], devices=[NEIGHBOUR, TV])
        self.assertEqual(code, 0)
        stored = self.settings()
        self.assertEqual((stored[travel.MODE], stored[travel.TV], stored["lan_tv"], stored[travel.SAVED_LAN]),
                         ("1", TV["uuid"], "1", "0"))
        script = run.call_args.args[0](pathlib.Path(self.tmp.name) / "r.txt")
        self.assertIn("-RemoteAddress @('0.0.0.0-192.168.1.9','192.168.1.11-255.255.255.255')", script)
        self.assertIn("防火牆規則已建立並確認", out)
        self.assertIn("只有 192.168.1.10 連得進來", out)
        self.assertIn("要重啟伺服器", out)

    def test_on_again_keeps_the_lan_setting_from_before_travel_mode(self):
        db.set_setting("lan_tv", "0")
        moved = dict(TV, host="192.168.1.30")
        self.firewall(rules=[good_rule(), good_rule(), good_rule("192.168.1.30"), good_rule("192.168.1.30")])
        self.assertEqual(self.run_quietly(tool.turn_on, TV["uuid"], devices=[TV])[0], 0)
        self.assertEqual(self.run_quietly(tool.turn_on, TV["uuid"], devices=[moved])[0], 0)
        self.assertEqual(self.settings()[travel.SAVED_LAN], "0")
        self.run_quietly(tool.turn_off)
        self.assertEqual(self.settings()["lan_tv"], "0")

    def test_off_puts_lan_tv_back_as_it_was(self):
        for before in ("1", "0", None):
            with self.subTest(before=before):
                self.conn.execute("DELETE FROM settings")
                db._settings_changed()
                if before is not None:
                    db.set_setting("lan_tv", before)
                self.firewall(rules=[good_rule(), good_rule()])
                self.run_quietly(tool.turn_on, TV["uuid"], devices=[TV])
                self.firewall(rules=[good_rule(), None])
                code, out = self.run_quietly(tool.turn_off)
                self.assertEqual(code, 0)
                stored = self.settings()
                self.assertEqual(stored.get("lan_tv"), before)
                self.assertEqual(stored[travel.MODE], "0")
                self.assertNotIn(travel.TV, stored)
                self.assertNotIn(travel.SAVED_LAN, stored)
                self.assertFalse(travel.enabled())
                self.assertIn("防火牆規則已移除並確認", out)

    def test_off_without_a_rule_needs_no_administrator(self):
        run, _ = self.firewall(rules=[None])
        db.set_setting("lan_tv", "1")
        code, out = self.run_quietly(tool.turn_off)
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertEqual(self.settings()["lan_tv"], "1")  # No record from before travel mode: left alone.
        self.assertIn("本來就不存在", out)

    def test_off_says_so_when_the_rule_stays(self):
        self.firewall(elevated=(False, "沒有取得系統管理員權限"), rules=[good_rule(), good_rule(), good_rule()])
        code, out = self.run_quietly(tool.turn_off)
        self.assertEqual(code, 1)
        self.assertIn("防火牆規則還在", out)

    def test_refused_uac_warns_and_keeps_travel_mode_on(self):
        db.set_setting("lan_tv", "0")
        tool.subprocess.run.side_effect = None
        tool.subprocess.run.return_value = subprocess.CompletedProcess(
            [], 1, stdout="The operation was canceled by the user.\r\n".encode(), stderr=b"")
        query = patch.object(tool, "query_rule", Mock(return_value=None))
        query.start()
        self.addCleanup(query.stop)
        code, out = self.run_quietly(tool.turn_on, TV["uuid"], devices=[TV])
        self.assertEqual(code, 1)
        self.assertIn("防火牆規則沒有建立，同網路的其他裝置連得到這個埠", out)
        self.assertIn("canceled by the user", out)
        stored = self.settings()
        self.assertEqual((stored[travel.MODE], stored[travel.TV], stored["lan_tv"]), ("1", TV["uuid"], "1"))
        argv = tool.subprocess.run.call_args.args[0]
        self.assertIn("RunAs", base64.b64decode(argv[-1]).decode("utf-16-le"))
        self.assertEqual(list(pathlib.Path(self.tmp.name).iterdir()), [])

    def test_a_rule_that_differs_is_not_reported_as_made(self):
        self.firewall(rules=[dict(good_rule(), action="Allow"), None])
        code, out = self.run_quietly(tool.turn_on, TV["uuid"], devices=[TV])
        self.assertEqual(code, 1)
        self.assertIn("防火牆規則沒有建立", out)
        self.assertIn("內容和預期不同", out)

    def test_a_tv_without_an_ipv4_address_changes_nothing(self):
        before = self.settings()
        code, out = self.run_quietly(tool.turn_on, TV["uuid"], devices=[dict(TV, host="fe80::1")])
        self.assertEqual(code, 2)
        self.assertEqual(self.settings(), before)

    def test_other_platforms_skip_the_firewall(self):
        with patch.object(tool, "WINDOWS", False):
            code, out = self.run_quietly(tool.turn_on, TV["uuid"], devices=[TV])
            self.assertEqual(code, 0)
            self.assertIn("略過防火牆", out)
            self.assertEqual(self.run_quietly(tool.turn_off)[0], 0)
        tool.subprocess.run.assert_not_called()


class ElevationTests(ToolTestCase):
    def result_written(self, text):
        path = pathlib.Path(self.tmp.name) / "result.txt"
        def run(argv, **_):
            if text is not None:
                path.write_text(text, encoding="utf-8-sig")
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        tool.subprocess.run.side_effect = run
        return path

    def test_the_elevated_script_reports_through_its_file(self):
        for written, expected in (("ok\n", (True, "")), ("error: Access is denied.", (False, "error: Access is denied."))):
            with self.subTest(written=written):
                path = self.result_written(written)
                with patch.object(tool, "_result_path", return_value=path):
                    self.assertEqual(tool.run_elevated(tool.remove_script), expected)
                self.assertFalse(path.exists())

    def test_no_report_means_no_administrator_rights(self):
        path = self.result_written(None)
        with patch.object(tool, "_result_path", return_value=path):
            ok, detail = tool.run_elevated(tool.remove_script)
        self.assertFalse(ok)
        self.assertIn("UAC", detail)

    def test_powershell_that_cannot_start_is_a_failure_not_a_crash(self):
        tool.subprocess.run.side_effect = FileNotFoundError("powershell.exe")
        ok, detail = tool.run_elevated(tool.remove_script)
        self.assertFalse(ok)
        self.assertIn("無法啟動 PowerShell", detail)

    def test_query_reads_the_rule_or_its_absence(self):
        one = json.dumps(dict(good_rule(), local_port=str(settings.PORT), remote_address="0.0.0.1-255.255.255.255"))
        for stdout, expected in ((b"", None), (b"\r\n", None),
                                 (one.encode(), dict(good_rule(), remote_address=["0.0.0.1-255.255.255.255"]))):
            with self.subTest(stdout=stdout):
                tool.subprocess.run.side_effect = None
                tool.subprocess.run.return_value = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
                self.assertEqual(tool.query_rule(), expected)
        argv = tool.subprocess.run.call_args.args[0]
        self.assertNotIn("RunAs", base64.b64decode(argv[-1]).decode("utf-16-le"))
        tool.subprocess.run.return_value = subprocess.CompletedProcess(
            [], 1, stdout=b"", stderr="#< CLIXML\r\nAccess denied\r\n".encode())
        with self.assertRaisesRegex(RuntimeError, "Access denied"):
            tool.query_rule()


class StatusAndScanTests(ToolTestCase):
    def test_status_shows_the_settings_and_the_rule(self):
        for key, value in ((travel.MODE, "1"), (travel.TV, TV["uuid"]), ("lan_tv", "1"), (travel.SAVED_LAN, "0"),
                           ("known_cast_devices", json.dumps({TV["uuid"]: TV}, ensure_ascii=False))):
            db.set_setting(key, value)
        with patch.object(tool, "query_rule", return_value=good_rule()):
            code, out = self.run_quietly(tool.print_status)
        self.assertEqual(code, 0)
        for text in ("旅遊模式：開啟", TV["uuid"], TV["name"], "lan_tv（允許區網連線與投放）：開啟", "開啟旅遊模式前的 lan_tv：0",
                     f"{tool.RULE_NAME}：存在", "動作 Block", "只有 192.168.1.10 連得進來"):
            self.assertIn(text, out)
        with patch.object(tool, "query_rule", return_value=None):
            self.assertIn("：不存在", self.run_quietly(tool.print_status)[1])
        with patch.object(tool, "query_rule", side_effect=RuntimeError("查詢防火牆規則失敗：x")):
            code, out = self.run_quietly(tool.print_status)
        self.assertEqual(code, 1)
        self.assertIn("無法確認", out)

    def test_scan_lists_every_device_even_in_travel_mode(self):
        db.set_setting(travel.MODE, "1")
        db.set_setting(travel.TV, TV["uuid"])
        renderers = [dlna.Renderer(d["uuid"], d["name"], d["host"], f"http://{d['host']}/control") for d in (NEIGHBOUR, TV)]
        info = SimpleNamespace(uuid=CHROMECAST["uuid"], friendly_name=CHROMECAST["name"], host=CHROMECAST["host"],
                               model_name="Chromecast")
        browser = Mock()
        with patch.object(dlna, "discover", return_value=renderers) as find, \
                patch("pychromecast.discovery.discover_chromecasts", return_value=([info], browser)):
            devices = _SCAN(timeout=0.01)  # The tool's own scan; ToolTestCase replaced tool.scan.
        self.assertEqual({d["uuid"] for d in devices}, {TV["uuid"], NEIGHBOUR["uuid"], CHROMECAST["uuid"]})
        self.assertEqual(next(d for d in devices if d["kind"] == "chromecast")["model"], "Chromecast")
        browser.stop_discovery.assert_called_once()
        find.assert_called_once()
        code, out = self.run_quietly(tool.print_devices, devices)
        self.assertIn("目前旅遊模式指定的電視", out)
        self.assertIn("同名的裝置", out)  # Two rooms' TVs with one name.

    def test_device_names_never_stop_a_big5_console(self):
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp950")
        with patch.object(tool.sys, "stdout", console), patch.object(tool.sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp950")):
            tool._console()
            tool.print_devices([dict(TV, name="\U0001f4fa 電視 \u00e9\u2665")])
            console.flush()
        self.assertIn("電視".encode("cp950"), raw.getvalue())


if __name__ == "__main__":
    unittest.main()
