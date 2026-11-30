#!/usr/bin/env python
"""Travel mode (旅遊模式): cast only to this hotel room's TV, and let only that TV reach the server.

Run from either repository with its own Python (the port and the database are this repository's):

    .venv\\Scripts\\python.exe tools\\travel-mode.py scan          every cast device on the network, unfiltered
    .venv\\Scripts\\python.exe tools\\travel-mode.py on <uuid>     travel mode on, for this TV only
    .venv\\Scripts\\python.exe tools\\travel-mode.py off           travel mode off, lan_tv as it was before
    .venv\\Scripts\\python.exe tools\\travel-mode.py status        the settings and the firewall rule

scan only listens for devices; nothing here sends a TV a command. On Windows, `on` adds an inbound
block rule for this server's port from every IPv4 address except the TV's, and `off` removes it;
both ask for administrator rights (UAC). The server reads the settings when it starts.
Exit codes: 0 done, 1 the firewall rule is not as it should be, 2 nothing was changed.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import db, settings, travel  # noqa: E402

PORT = settings.PORT
RULE_NAME = f"{settings.APP_NAME}-TravelMode-TCP{PORT}"
RULE_DISPLAY = f"{settings.APP_NAME} travel mode: only the TV reaches TCP {PORT}"
LAST_IPV4 = ipaddress.IPv4Address(2 ** 32 - 1)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOWS = sys.platform == "win32"  # The firewall rule is a Windows one.
RESTART = ("提醒：要重啟伺服器（重啟背景常駐工作，或關閉後重開 start.bat）才會生效。"
           "伺服器啟動時才決定是否監聽區網，執行中的伺服器也不會讀到這裡改的設定。")


# ---- pure helpers (unit-tested) ----------------------------------------------------------------

def block_ranges(tv_ip: str) -> list[str]:
    """Every IPv4 address except the TV's, as firewall RemoteAddress entries ("a-b", or "a" alone)."""
    ip = ipaddress.IPv4Address(tv_ip)  # ValueError for anything but one IPv4 address
    ranges = []
    if ip > ipaddress.IPv4Address(0):
        ranges.append(_span(ipaddress.IPv4Address(0), ip - 1))
    if ip < LAST_IPV4:
        ranges.append(_span(ip + 1, LAST_IPV4))
    return ranges


def _span(first: ipaddress.IPv4Address, last: ipaddress.IPv4Address) -> str:
    return str(first) if first == last else f"{first}-{last}"


def address_span(entry: str) -> tuple[int, int]:
    """(first, last) of a firewall address entry: "a", "a-b", "a/prefix" or "a/mask"."""
    entry = entry.strip()
    if "-" in entry:
        first, last = entry.split("-", 1)
        return int(ipaddress.IPv4Address(first.strip())), int(ipaddress.IPv4Address(last.strip()))
    network = ipaddress.IPv4Network(entry, strict=False)
    return int(network.network_address), int(network.broadcast_address)


def covered(entries: list[str]) -> list[tuple[int, int]]:
    """The addresses a list of entries covers, as sorted, merged (first, last) runs: however Windows writes them."""
    runs: list[list[int]] = []
    for first, last in sorted(address_span(e) for e in entries):
        if runs and first <= runs[-1][1] + 1:
            runs[-1][1] = max(runs[-1][1], last)
        else:
            runs.append([first, last])
    return [(first, last) for first, last in runs]


def ps_quote(text: str) -> str:
    """A PowerShell single-quoted string literal (PowerShell also takes curly quotes as quotes)."""
    for quote in "'‘’‚‛":
        text = text.replace(quote, quote * 2)
    return "'" + text + "'"


def encode(script: str) -> str:
    """The -EncodedCommand form of a script: base64 of its UTF-16LE text."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _reporting(body: str, result: pathlib.Path) -> str:
    # The elevated window is hidden and its exit code is not passed back: it writes what happened.
    target = ps_quote(str(result))
    return ("$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            "try {\n" + body +
            f"  Set-Content -LiteralPath {target} -Value 'ok' -Encoding UTF8\n"
            "} catch {\n"
            f"  Set-Content -LiteralPath {target} -Value ('error: ' + $_.Exception.Message) -Encoding UTF8\n"
            "  exit 1\n"
            "}\n")


def create_script(tv_ip: str, result: pathlib.Path, name: str = RULE_NAME, port: int = PORT,
                  display: str = RULE_DISPLAY) -> str:
    """Replace the rule (the TV's address may have changed): block the port from all but the TV."""
    addresses = ",".join(ps_quote(r) for r in block_ranges(tv_ip))
    body = (f"  Get-NetFirewallRule -Name {ps_quote(name)} -ErrorAction SilentlyContinue | Remove-NetFirewallRule\n"
            f"  New-NetFirewallRule -Name {ps_quote(name)} -DisplayName {ps_quote(display)}"
            f" -Description {ps_quote(f'Travel mode: TCP {port} only from {tv_ip}')}"
            f" -Direction Inbound -Action Block -Protocol TCP -LocalPort {int(port)}"
            f" -RemoteAddress @({addresses}) -Profile Any -Enabled True | Out-Null\n")
    return _reporting(body, result)


def remove_script(result: pathlib.Path, name: str = RULE_NAME) -> str:
    body = f"  Get-NetFirewallRule -Name {ps_quote(name)} -ErrorAction SilentlyContinue | Remove-NetFirewallRule\n"
    return _reporting(body, result)


def query_script(name: str = RULE_NAME) -> str:
    """Read one rule without administrator rights; prints JSON, or nothing when there is no such rule."""
    # A missing rule leaves $? false, which would be the exit code: exit 0 says the query itself worked.
    return ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            "try {\n"
            f"  $rule = Get-NetFirewallRule -Name {ps_quote(name)} -ErrorAction SilentlyContinue\n"
            "  if ($rule) {\n"
            "    $ports = $rule | Get-NetFirewallPortFilter\n"
            "    $addresses = $rule | Get-NetFirewallAddressFilter\n"
            "    [pscustomobject]@{ name = [string]$rule.Name; display_name = [string]$rule.DisplayName;"
            " enabled = [string]$rule.Enabled; direction = [string]$rule.Direction; action = [string]$rule.Action;"
            " profile = [string]$rule.Profile; protocol = [string]$ports.Protocol;"
            " local_port = @($ports.LocalPort | ForEach-Object { [string]$_ });"
            " remote_address = @($addresses.RemoteAddress | ForEach-Object { [string]$_ }) } | ConvertTo-Json -Compress\n"
            "  }\n"
            "} catch {\n"
            "  [Console]::Error.WriteLine($_.Exception.Message)\n"
            "  exit 1\n"
            "}\n"
            "exit 0\n")


def elevated_command(script: str) -> list[str]:
    """Start an elevated, hidden PowerShell for the script; both levels go encoded, so no quote is split."""
    inner = ",".join(ps_quote(a) for a in ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                           "-EncodedCommand", encode(script)))
    # An encoded command reports errors on stderr as CLIXML: a refused UAC prompt is printed plainly instead.
    outer = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
             "$ErrorActionPreference = 'Stop'\n"
             "$ProgressPreference = 'SilentlyContinue'\n"
             "try {\n"
             f"  Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList {inner}\n"
             "} catch {\n"
             "  [Console]::Out.WriteLine($_.Exception.Message)\n"
             "  exit 1\n"
             "}\n"
             "exit 0\n")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encode(outer)]


def rule_matches(rule: dict | None, tv_ip: str, port: int = PORT) -> bool:
    """Whether a queried rule blocks this port from exactly every address except the TV's."""
    if not rule:
        return False
    try:
        blocked = covered(rule.get("remote_address", []))
        expected = covered(block_ranges(tv_ip))
    except ValueError:  # "Any", or anything else that is not an IPv4 entry.
        return False
    return (rule.get("action") == "Block" and rule.get("direction") == "Inbound" and rule.get("enabled") == "True"
            and str(rule.get("protocol", "")).upper() == "TCP" and rule.get("local_port") == [str(port)]
            and rule.get("profile") == "Any" and blocked == expected)


def allowed_address(rule: dict) -> str:
    """The one address a rule leaves open (its two ranges' gap), or '' when it is not that shape."""
    try:
        spans = covered(rule.get("remote_address", []))
    except ValueError:
        return ""
    last = int(LAST_IPV4)
    if len(spans) == 2 and spans[0][0] == 0 and spans[1][1] == last and spans[0][1] + 2 == spans[1][0]:
        return str(ipaddress.IPv4Address(spans[0][1] + 1))
    if spans == [(1, last)]:
        return "0.0.0.0"
    if spans == [(0, last - 1)]:
        return str(LAST_IPV4)
    return ""


def _listing(values) -> list[str]:
    if values is None:
        return []
    return [str(v) for v in values] if isinstance(values, list) else [str(values)]


# ---- devices ---------------------------------------------------------------------------------

def scan(timeout: float = 6) -> list[dict]:
    """Every DLNA renderer and Chromecast that answers discovery; travel mode does not filter this."""
    from backend import dlna
    found: list[dict] = []
    renderers: list = []
    failures: list[str] = []

    def find_renderers():
        try:
            renderers.extend(dlna.discover(min(timeout, 4)))
        except Exception as e:  # One kind failing still lists the other.
            failures.append(f"DLNA 搜尋失敗：{e}")

    worker = threading.Thread(target=find_renderers, name="travel-dlna", daemon=True)
    worker.start()
    try:
        # Discovery records only (mDNS); unlike get_chromecasts, nothing connects to the receivers.
        from pychromecast.discovery import discover_chromecasts
        infos, browser = discover_chromecasts(timeout=timeout)
        browser.stop_discovery()
        for info in infos:
            found.append({"uuid": str(info.uuid), "name": info.friendly_name or "", "host": info.host or "",
                          "kind": "chromecast", "model": info.model_name or ""})
    except Exception as e:
        failures.append(f"Chromecast 搜尋失敗：{e}")
    worker.join(timeout + 30)
    for renderer in renderers:
        found.append({"uuid": renderer.uuid, "name": renderer.name, "host": renderer.host, "kind": "dlna", "model": ""})
    for failure in failures:
        print(failure)
    return sorted(found, key=lambda d: (d["name"].lower(), d["host"], d["uuid"]))


def _label(device: dict) -> str:
    return "DLNA" if device.get("kind") == "dlna" else "Chromecast" + (f"（{device['model']}）" if device.get("model") else "")


def print_devices(devices: list[dict]) -> None:
    if not devices:
        print("區網上沒有找到投放裝置。請確認電視已開機、和這台電腦在同一個網路。")
        return
    current = db.get_setting(travel.TV, "") if travel.enabled() else ""
    print(f"找到 {len(devices)} 台投放裝置（掃描不受旅遊模式過濾）：")
    names: dict[str, int] = {}
    for device in devices:
        names[device["name"]] = names.get(device["name"], 0) + 1
    for device in devices:
        mark = "　← 目前旅遊模式指定的電視" if device["uuid"] == current else ""
        print(f"\n  {device['name'] or '（沒有名稱）'}{mark}")
        print(f"    IP：{device['host']}　類型：{_label(device)}")
        print(f"    uuid：{device['uuid']}")
    same = sorted(name for name, count in names.items() if count > 1)
    if same:
        print("\n注意：有同名的裝置（" + "、".join(same) + "），可能是別的房間的電視。"
              "請用 IP 或 uuid 分辨，例如關掉房間電視再掃描一次，看哪一台消失。")


# ---- firewall --------------------------------------------------------------------------------

def _result_path() -> pathlib.Path:
    return pathlib.Path(tempfile.gettempdir()) / f"travel-mode-{os.getpid()}-{time.time_ns()}.txt"


def run_elevated(script_for) -> tuple[bool, str]:
    """Run script_for(result_file) as administrator; (True, '') when it reported success."""
    result = _result_path()
    try:
        try:
            done = subprocess.run(elevated_command(script_for(result)), capture_output=True, timeout=180,
                                  creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"無法啟動 PowerShell：{e}"
        try:
            written = result.read_text("utf-8-sig").strip()
        except OSError:
            written = ""
    finally:
        try:
            result.unlink()
        except OSError:
            pass
    if written == "ok":
        return True, ""
    if written:
        return False, written
    detail = (done.stdout or b"").decode("utf-8-sig", "replace").strip().splitlines()
    return False, "沒有取得系統管理員權限（UAC 被拒絕或取消），或提升權限的 PowerShell 沒有執行" + (f"：{detail[-1]}" if detail else "")


def query_rule(name: str = RULE_NAME) -> dict | None:
    """The rule as Windows has it now (no administrator rights needed), or None when it does not exist."""
    done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-EncodedCommand", encode(query_script(name))],
                          capture_output=True, timeout=60, creationflags=NO_WINDOW)
    if done.returncode:
        lines = [line for line in (done.stderr or b"").decode("utf-8-sig", "replace").splitlines()
                 if line.strip() and not line.startswith(("#< CLIXML", "<Objs"))]
        raise RuntimeError(f"查詢防火牆規則失敗：{lines[-1].strip() if lines else done.returncode}")
    out = done.stdout.decode("utf-8-sig", "replace").strip()
    if not out:
        return None
    rule = json.loads(out)
    rule["local_port"] = _listing(rule.get("local_port"))
    rule["remote_address"] = _listing(rule.get("remote_address"))
    return rule


def _safe_query() -> tuple[dict | None, str]:
    try:
        return query_rule(), ""
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
        return None, str(e)


def add_rule(tv_ip: str) -> bool:
    if not WINDOWS:
        print("這不是 Windows：略過防火牆規則。請自行用系統防火牆限制只有電視能連到 TCP", PORT)
        return True
    print(f"建立防火牆規則 {RULE_NAME}：TCP {PORT} 只讓 {tv_ip} 連入（會跳出系統管理員權限確認）…")
    _, detail = run_elevated(lambda result: create_script(tv_ip, result))
    rule, problem = _safe_query()
    if rule_matches(rule, tv_ip):
        print(f"防火牆規則已建立並確認：TCP {PORT} 只有 {tv_ip} 連得進來。")
        return True
    print(f"警告：防火牆規則沒有建立，同網路的其他裝置連得到這個埠（TCP {PORT}）。")
    for reason in (detail, problem, "規則存在，但內容和預期不同" if rule and not detail else ""):
        if reason:
            print("　原因：" + reason)
    print("　旅遊模式的其他設定已經開啟。可以再執行一次 on，或用 off 關閉旅遊模式。")
    return False


def remove_rule() -> bool:
    if not WINDOWS:
        print("這不是 Windows：沒有防火牆規則要移除。")
        return True
    rule, problem = _safe_query()
    if rule is None and not problem:
        print(f"防火牆規則 {RULE_NAME} 本來就不存在。")
        return True
    print(f"移除防火牆規則 {RULE_NAME}（會跳出系統管理員權限確認）…")
    _, detail = run_elevated(remove_script)
    rule, problem = _safe_query()
    if rule is None and not problem:
        print("防火牆規則已移除並確認。")
        return True
    print(f"警告：防火牆規則還在（或無法確認），TCP {PORT} 仍然只有旅遊模式指定的電視連得進來。")
    for reason in (detail, problem):
        if reason:
            print("　原因：" + reason)
    print("　請再執行一次 off。")
    return False


# ---- commands --------------------------------------------------------------------------------

def _device_note(uuid: str) -> str:
    try:
        record = json.loads(db.get_setting("known_cast_devices", "{}")).get(uuid) or {}
    except (ValueError, AttributeError):
        record = {}
    parts = [str(record[key]) for key in ("name", "host") if record.get(key)]
    return f"（{'，'.join(parts)}）" if parts else ""


def print_status() -> int:
    on = travel.enabled()
    tv = db.get_setting(travel.TV, "")
    lan_tv = db.get_setting("lan_tv", "")
    print(f"旅遊模式：{'開啟' if on else '關閉'}")
    print(f"指定的電視：{tv + _device_note(tv) if tv else '（沒有）'}")
    print(f"lan_tv（允許區網連線與投放）：{'開啟' if lan_tv == '1' else '關閉'}（設定值 {lan_tv or '空的'}）")
    saved = db.get_setting(travel.SAVED_LAN, None)
    if saved is not None:
        print(f"開啟旅遊模式前的 lan_tv：{saved or '空的'}（關閉時還原）")
    print(f"本站埠號：TCP {PORT}")
    if not WINDOWS:
        print("防火牆規則：這不是 Windows，沒有使用")
        return 0
    rule, problem = _safe_query()
    if problem:
        print(f"防火牆規則 {RULE_NAME}：無法確認（{problem}）")
        return 1
    if rule is None:
        print(f"防火牆規則 {RULE_NAME}：不存在")
        return 0
    print(f"防火牆規則 {RULE_NAME}：存在")
    print(f"　動作 {rule.get('action')}、方向 {rule.get('direction')}、通訊協定 {rule.get('protocol')}、"
          f"本機埠 {','.join(rule['local_port'])}、設定檔 {rule.get('profile')}、啟用 {rule.get('enabled')}")
    print("　封鎖的來源位址：" + "、".join(rule["remote_address"]))
    gap = allowed_address(rule)
    if gap:
        print(f"　只有 {gap} 連得進來（本機 127.0.0.1 不受影響）")
    return 0


def turn_on(uuid: str, devices: list[dict] | None = None) -> int:
    print("掃描區網上的投放裝置…")
    devices = scan() if devices is None else devices
    device = next((d for d in devices if d["uuid"] == uuid), None)
    if device is None:
        print(f"錯誤：現在找不到 uuid 為 {uuid} 的電視，沒有改任何設定。")
        print("請確認電視已開機，再用 scan 看目前找得到的裝置與 uuid。")
        return 2
    try:
        block_ranges(device["host"])
    except ValueError:
        print(f"錯誤：這台電視的位址 {device['host']!r} 不是 IPv4，沒有改任何設定。")
        return 2
    if not travel.enabled():
        # Saved once: running `on` again (another TV, a new address) must not save lan_tv's travel value.
        db.set_setting(travel.SAVED_LAN, db.get_setting("lan_tv", ""))
    db.set_setting(travel.TV, uuid)
    db.set_setting(travel.MODE, "1")
    db.set_setting("lan_tv", "1")
    print(f"旅遊模式已開啟：只列出、只投放到「{device['name']}」（{device['host']}，{_label(device)}）。")
    firewall = add_rule(device["host"])
    print()
    print_status()
    print("\n" + RESTART)
    return 0 if firewall else 1


def turn_off() -> int:
    saved = db.get_setting(travel.SAVED_LAN, None)
    db.set_setting(travel.MODE, "0")
    db.delete_setting(travel.TV)
    if saved is None:
        print("沒有開啟旅遊模式前的 lan_tv 記錄，lan_tv 維持原狀。")
    else:
        if saved:
            db.set_setting("lan_tv", saved)
        else:
            db.delete_setting("lan_tv")  # It had no value before travel mode.
        db.delete_setting(travel.SAVED_LAN)
    print("旅遊模式已關閉，投放裝置清單恢復原狀。")
    firewall = remove_rule()
    print()
    print_status()
    print("\n" + RESTART)
    return 0 if firewall else 1


def _console() -> None:
    # A Big5 (cp950) console cannot show every device name; a name must never stop the tool.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str]) -> int:
    _console()
    parser = argparse.ArgumentParser(prog="travel-mode.py", description="旅遊模式：只投放到旅館房間的電視，也只讓那台電視連到伺服器。")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", help="列出區網上所有投放裝置（不受旅遊模式過濾，只做探索）")
    on = commands.add_parser("on", help="開啟旅遊模式，只允許這一台電視")
    on.add_argument("uuid", help="scan 列出的 uuid")
    commands.add_parser("off", help="關閉旅遊模式，還原 lan_tv，移除防火牆規則")
    commands.add_parser("status", help="目前的旅遊模式設定與防火牆規則")
    args = parser.parse_args(argv)
    if args.command == "scan":
        print_devices(scan())
        return 0
    if args.command == "on":
        return turn_on(args.uuid.strip())
    if args.command == "off":
        return turn_off()
    return print_status()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
