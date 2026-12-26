"""Tests for PolyVault 3D v2.3 main features: Bambu Lab LAN Bridge (MQTT+FTPS) & Live Parametric Code Editor."""

from __future__ import annotations

import json
import socket
import ssl
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from backend.printer_bridge import (
    _mqtt_encode_remaining_length,
    _mqtt_encode_str,
    _mqtt_read_packet,
    get_network_printer,
    list_network_printers,
    probe_network_printer,
    save_network_printer,
    upload_to_network_printer,
    validate_bambu_host,
)
from backend.server import create_server


def _api_json(base: str, path: str, *, method: str = "GET", payload: dict | None = None, token: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-PolyVault-Token"] = token
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_bambu_lan_config_ssrf_and_mqtt_probe(tmp_path: Path) -> None:
    cfg = tmp_path / "network_printers.json"

    # SSRF guards
    with pytest.raises(ValueError, match="link-local"):
        validate_bambu_host("169.254.169.254")
    with pytest.raises(ValueError, match="Boucle"):
        validate_bambu_host("127.0.0.1", mqtt_port=8765, forbidden_local_port=8765)

    # Local mock MQTT 3.1.1 broker on 127.0.0.1
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    mqtt_port = srv.getsockname()[1]

    def _broker() -> None:
        conn, _ = srv.accept()
        try:
            hdr, _ = _mqtt_read_packet(conn)
            assert (hdr & 0xF0) == 0x10  # CONNECT
            conn.sendall(bytes([0x20, 0x02, 0x00, 0x00]))  # CONNACK OK
            hdr2, _ = _mqtt_read_packet(conn)
            assert (hdr2 & 0xF0) == 0x80  # SUBSCRIBE
            conn.sendall(bytes([0x90, 0x03, 0x00, 0x01, 0x00]))  # SUBACK
            # Consume pushall PUBLISH request
            hdr3, _ = _mqtt_read_packet(conn)
            assert (hdr3 & 0xF0) == 0x30
            # Emit dual-nozzle Bambu H2D / X2D telemetry PUBLISH
            report = {
                "print": {
                    "gcode_state": "RUNNING",
                    "nozzle_temper": 215.4,
                    "nozzle_target_temper": 220.0,
                    "bed_temper": 60.2,
                    "bed_target_temper": 60.0,
                    "chamber_temper": 38.0,
                    "mc_percent": 42,
                    "mc_remaining_time": 27,
                    "subtask_name": "spine_pla_tpu.3mf",
                    "extruder": {"info": [{"temp": 215}, {"temp": 230}]},
                }
            }
            pub_body = _mqtt_encode_str("device/01P00TEST/report") + json.dumps(report).encode("utf-8")
            conn.sendall(bytes([0x30]) + _mqtt_encode_remaining_length(len(pub_body)) + pub_body)
            conn.settimeout(1.0)
            try:
                conn.recv(16)
            except OSError:
                pass
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=_broker, daemon=True)
    t.start()

    saved = save_network_printer(
        cfg,
        {
            "protocol": "bambu_lan",
            "name": "Bambu Lab H2D / X2D",
            "host": "127.0.0.1",
            "serial": "01P00TEST",
            "mqtt_port": mqtt_port,
            "api_key": "12345678",
        },
        forbidden_local_port=8765,
    )
    assert len(saved["printers"]) == 1
    p_masked = saved["printers"][0]
    assert p_masked["protocol"] == "bambu_lan"
    assert p_masked["api_key_masked"].startswith("••••")
    assert "12345678" not in json.dumps(list_network_printers(cfg, mask_secret=True))

    raw_p = get_network_printer(cfg, p_masked["id"])
    assert raw_p is not None

    # Pass-through TLS wrapper for deterministic loopback protocol test without external openssl
    with mock.patch.object(ssl.SSLContext, "wrap_socket", lambda self, sock, **kw: sock):
        st = probe_network_printer(raw_p, timeout=3.0)
    t.join(timeout=3.0)

    assert st["online"] is True
    assert st["protocol"] == "bambu_lan"
    assert st["print_state"] == "RUNNING"
    assert st["extruder_temp"] == 215.4
    assert st["extruder2_temp"] == 230.0
    assert st["bed_temp"] == 60.2
    assert st["chamber_temp"] == 38.0
    assert st["progress_pct"] == 42
    assert st["current_file"] == "spine_pla_tpu.3mf"


def test_bambu_lan_implicit_ftps_upload_and_pasv_rewrite(tmp_path: Path) -> None:
    part_3mf = tmp_path / "bracket_x2d.3mf"
    payload_bytes = b"PK\x03\x04FAKE_3MF_PAYLOAD_FOR_BAMBU_FTPS_TEST"
    part_3mf.write_bytes(payload_bytes)
    bad_stl = tmp_path / "raw.stl"
    bad_stl.write_bytes(b"solid test\nendsolid test\n")

    received: list[bytes] = []
    stor_paths: list[str] = []

    ctrl_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ctrl_srv.bind(("127.0.0.1", 0))
    ctrl_srv.listen(1)
    ftps_port = ctrl_srv.getsockname()[1]

    data_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    data_srv.bind(("127.0.0.1", 0))
    data_srv.listen(1)
    data_port = data_srv.getsockname()[1]

    def _ftps_server() -> None:
        conn, _ = ctrl_srv.accept()
        f = conn.makefile("r", encoding="latin-1")
        try:
            conn.sendall(b"220 Bambu LAN FTPS Ready\r\n")
            while True:
                line = f.readline()
                if not line:
                    break
                cmd = line.strip()
                upper = cmd.upper()
                if upper.startswith("USER "):
                    conn.sendall(b"331 Password required\r\n")
                elif upper.startswith("PASS "):
                    conn.sendall(b"230 Logged in\r\n")
                elif upper.startswith("PBSZ "):
                    conn.sendall(b"200 PBSZ=0\r\n")
                elif upper.startswith("PROT "):
                    conn.sendall(b"200 PROT P ok\r\n")
                elif upper.startswith("TYPE "):
                    conn.sendall(b"200 Type set\r\n")
                elif upper == "PASV":
                    # Intentionally return 0.0.0.0 like Bambu firmware to test PASV IP rewrite
                    p1, p2 = divmod(data_port, 256)
                    conn.sendall(f"227 Entering Passive Mode (0,0,0,0,{p1},{p2})\r\n".encode("ascii"))
                elif upper.startswith("STOR "):
                    stor_paths.append(cmd[5:].strip())
                    conn.sendall(b"150 Opening binary data connection\r\n")
                    dconn, _ = data_srv.accept()
                    buf = bytearray()
                    while True:
                        chunk = dconn.recv(4096)
                        if not chunk:
                            break
                        buf.extend(chunk)
                    dconn.close()
                    received.append(bytes(buf))
                    conn.sendall(b"226 Transfer complete\r\n")
                elif upper == "QUIT":
                    conn.sendall(b"221 Goodbye\r\n")
                    break
                else:
                    conn.sendall(b"200 OK\r\n")
        finally:
            f.close()
            conn.close()
            ctrl_srv.close()
            data_srv.close()

    t = threading.Thread(target=_ftps_server, daemon=True)
    t.start()

    printer = {
        "id": "prt_bambu",
        "name": "Bambu Lab X2D",
        "protocol": "bambu_lan",
        "host": "127.0.0.1",
        "ftps_port": ftps_port,
        "api_key": "87654321",
    }

    with pytest.raises(ValueError, match="bambu_format_required"):
        upload_to_network_printer(printer, bad_stl, bad_stl.name)

    with mock.patch.object(ssl.SSLContext, "wrap_socket", lambda self, sock, **kw: sock):
        res = upload_to_network_printer(printer, part_3mf, part_3mf.name, timeout=5.0)
    t.join(timeout=5.0)

    assert res["ok"] is True
    assert res["protocol"] == "bambu_lan"
    assert res["started"] is False
    assert stor_paths == ["/cache/bracket_x2d.3mf"]
    assert received == [payload_bytes]


def test_parametric_live_code_editor_preview_and_save(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    scad_file = models_dir / "custom_box.scad"
    initial_code = "width = 20;\nheight = 10;\ncube([width, width, height]);\n"
    scad_file.write_text(initial_code, encoding="utf-8")

    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server(host="127.0.0.1", port=0, data_dir=tmp_path / "data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    token = server.api_token
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    try:
        server.scanner.start_scan([str(models_dir)])
        if server.scanner._thread is not None:
            server.scanner._thread.join(timeout=15)
        code_q, listing = _api_json(base, "/api/models?limit=10", token=token)
        assert code_q == 200 and listing["total"] == 1
        mid = listing["items"][0]["id"]

        # 1. Read script source
        code_s, src_res = _api_json(base, f"/api/models/{mid}/parametric-source", token=token)
        assert code_s == 200
        assert src_res["editable"] is True
        assert "cube([width, width, height]);" in src_res["source_code"]

        # 2. Live unsaved 3D preview (double width -> 40x40x10 = 16 cm3) without touching disk
        draft_code = "width = 40;\nheight = 10;\ncube([width, width, height]);\n"
        code_p, prev_res = _api_json(
            base,
            f"/api/models/{mid}/parametric",
            method="POST",
            payload={"parameters": {}, "source_code": draft_code, "save_to_disk": False},
            token=token,
        )
        assert code_p == 200
        assert prev_res["ok"] is True
        assert prev_res["saved"] is False
        assert prev_res["volume_cm3"] == pytest.approx(16.0, abs=0.2)
        assert scad_file.read_text(encoding="utf-8") == initial_code

        # 3. Broken syntax must return 400 and never overwrite disk
        code_bad, bad_res = _api_json(
            base,
            f"/api/models/{mid}/parametric",
            method="POST",
            payload={"parameters": {}, "source_code": "cube([broken_syntax", "save_to_disk": True},
            token=token,
        )
        assert code_bad == 400
        assert bad_res["ok"] is False
        assert scad_file.read_text(encoding="utf-8") == initial_code

        # 4. Atomic save to disk + geometry update
        code_sv, sv_res = _api_json(
            base,
            f"/api/models/{mid}/parametric",
            method="POST",
            payload={"parameters": {}, "source_code": draft_code, "save_to_disk": True},
            token=token,
        )
        assert code_sv == 200
        assert sv_res["ok"] is True
        assert sv_res["saved"] is True
        assert scad_file.read_text(encoding="utf-8") == draft_code
        assert sv_res["model"]["volume_cm3"] == pytest.approx(16.0, abs=0.2)
    finally:
        server.shutdown()
        server.server_close()


def test_windows_exclusive_port_prevents_hijack(tmp_path: Path) -> None:
    """Verify a second local server cannot silently co-bind an occupied port via SO_REUSEADDR."""
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    srv1 = create_server(host="127.0.0.1", port=0, data_dir=tmp_path / "d1", frontend_dir=frontend_dir)
    port = srv1.server_address[1]
    try:
        with pytest.raises(OSError):
            srv2 = create_server(host="127.0.0.1", port=port, data_dir=tmp_path / "d2", frontend_dir=frontend_dir)
            srv2.server_close()
    finally:
        srv1.server_close()
