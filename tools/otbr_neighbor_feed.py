#!/usr/bin/env python3
"""Export OpenThread neighbor diagnostics as a ThreadSense feed payload.

Runs on a host that can execute ``ot-ctl`` (OTBR host, Thread router, ...)
and converts ``ot-ctl neighbor table`` output into the JSON contract consumed
by the ThreadSense ``thread_neighbor_feed`` source::

    {"nodes": [{"ObserverId": "otbr-1",
                "NeighborTable": [{"ExtAddress": ..., "Age": ...,
                                   "AverageRssi": ..., "LastRssi": ...,
                                   "LinkQualityIn": ..., "LinkQualityOut": ...,
                                   "PathCost": ...}]}]}

When available, ``ot-ctl router table`` is queried as well and its per-router
link-quality/path-cost metrics are merged into the matching neighbor rows
(best effort; a missing or unsupported router table never breaks the feed).

Only real measurements are exported; rows without RSSI are kept only if they
still carry an age, and the feed parser drops rows without any measured value.
Neighbor MAC addresses are pseudonymized before they leave this host: the
``ExtAddress`` field carries ``sha256(observer_id:mac)`` so raw EUI-64 values
never appear in the feed payload.

Usage::

    # print one payload snapshot to stdout
    python3 otbr_neighbor_feed.py --observer-id otbr-1

    # serve fresh payloads over HTTP (default: all interfaces, port 8080)
    python3 otbr_neighbor_feed.py --observer-id otbr-1 --serve 8080
    # then in ThreadSense: source = Thread neighbor feed,
    # diagnostics_url = http://<this-host>:8080/feed.json

    # ot-ctl inside a container/remote host
    python3 otbr_neighbor_feed.py --observer-id otbr-1 \
        --otctl "docker exec otbr-posix ot-ctl"

    # offline / fixture mode
    python3 otbr_neighbor_feed.py --observer-id otbr-1 --table-file table.txt
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable


def _split_row(line: str) -> list[str] | None:
    line = line.strip()
    if not (line.startswith("|") and line.endswith("|")):
        return None
    return [cell.strip() for cell in line.split("|")[1:-1]]


def _is_separator(cells: list[str]) -> bool:
    return all(set(cell) <= {"-", "+", " "} for cell in cells)


def _num(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if not value or value in {"-", "n/a", "N/A"}:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _find_col(headers: list[str], *needles: str) -> int | None:
    for idx, header in enumerate(headers):
        lowered = header.lower()
        if all(needle in lowered for needle in needles):
            return idx
    return None


def _table_cells(text: str) -> tuple[list[str], list[list[str]]]:
    """Return (lowercased headers, data rows) of the first pipe table in text."""
    lines = text.splitlines()
    header_idx = next((i for i, line in enumerate(lines) if _split_row(line)), None)
    if header_idx is None:
        return [], []
    headers = [h.lower() for h in (_split_row(lines[header_idx]) or [])]
    rows = []
    for line in lines[header_idx + 1:]:
        cells = _split_row(line)
        if not cells or _is_separator(cells):
            continue
        if all(not cell or set(cell) <= {"-"} for cell in cells):
            continue
        rows.append(cells)
    return headers, rows


def _cell(cells: list[str], col: int | None) -> str | None:
    if col is None or col >= len(cells):
        return None
    value = cells[col]
    return value if value not in {"", "-"} else None


def parse_neighbor_table_output(text: str) -> list[dict[str, Any]]:
    """Parse ``ot-ctl neighbor table`` text into feed ``NeighborTable`` rows.

    Column detection is header-driven and tolerant to OpenThread version
    differences (``Avg RSSI``/``Average RSSI``, optional flag columns).
    """
    headers, table_rows = _table_cells(text)
    # "age" must match as a whole word: "Average RSSI" contains the substring
    # "age" and would otherwise be picked as the age column.
    col_age = next((i for i, h in enumerate(headers) if re.search(r"\bage\b", h)), None)
    col_avg = _find_col(headers, "avg", "rssi") or _find_col(headers, "average", "rssi")
    col_last = _find_col(headers, "last", "rssi")
    col_mac = _find_col(headers, "mac") or _find_col(headers, "extended")
    col_rloc = _find_col(headers, "rloc16") or _find_col(headers, "rloc")
    if col_age is None or (col_avg is None and col_last is None):
        return []

    rows: list[dict[str, Any]] = []
    for cells in table_rows:
        age = _num(_cell(cells, col_age))
        avg = _num(_cell(cells, col_avg))
        last = _num(_cell(cells, col_last))
        if avg is None and last is None:
            continue  # no measured RF value -> nothing real to export
        mac = _cell(cells, col_mac)
        rloc = _cell(cells, col_rloc)
        rows.append({
            "ExtAddress": mac or rloc or f"row-{len(rows)}",
            "Age": int(age) if age is not None else 0,
            "AverageRssi": avg,
            "LastRssi": last,
        })
    return rows


def parse_router_table_output(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``ot-ctl router table`` text into per-MAC link metrics.

    Returns ``{mac_key: {"LinkQualityIn": int, "LinkQualityOut": int,
    "PathCost": int}}`` for routers that report those columns. Children and
    non-router neighbors simply have no entry here.
    """
    headers, table_rows = _table_cells(text)
    col_mac = _find_col(headers, "mac") or _find_col(headers, "extended")
    col_lq_in = _find_col(headers, "lq", "in")
    col_lq_out = _find_col(headers, "lq", "out")
    col_cost = _find_col(headers, "path", "cost")
    if col_mac is None or (col_lq_in is None and col_lq_out is None and col_cost is None):
        return {}
    metrics: dict[str, dict[str, Any]] = {}
    for cells in table_rows:
        mac = _cell(cells, col_mac)
        if not mac:
            continue
        entry: dict[str, Any] = {}
        for key, col in (("LinkQualityIn", col_lq_in), ("LinkQualityOut", col_lq_out),
                         ("PathCost", col_cost)):
            value = _num(_cell(cells, col))
            if value is not None:
                entry[key] = int(value)
        if entry:
            metrics[_mac_key(mac)] = entry
    return metrics


def _mac_key(value: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", value).lower()


def merge_router_metrics(rows: list[dict[str, Any]],
                         metrics: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach router-table metrics to neighbor rows with the same address."""
    if not metrics:
        return rows
    for row in rows:
        entry = metrics.get(_mac_key(str(row.get("ExtAddress") or "")))
        if entry:
            row.update(entry)
    return rows


def pseudonymize_rows(rows: list[dict[str, Any]], observer_id: str) -> list[dict[str, Any]]:
    """Replace raw neighbor addresses with a stable per-observer hash."""
    out = []
    for row in rows:
        ext = str(row.get("ExtAddress") or "")
        token = hashlib.sha256(f"{observer_id}:{ext}".encode("utf-8")).hexdigest()[:16]
        cloned = dict(row)
        cloned["ExtAddress"] = f"ot-{token}"
        out.append(cloned)
    return out


def build_feed_payload(rows: list[dict[str, Any]], observer_id: str) -> dict[str, Any]:
    return {"nodes": [{"ObserverId": observer_id,
                       "NeighborTable": pseudonymize_rows(rows, observer_id)}]}


def run_otctl(command: list[str], timeout: float = 10.0) -> str:
    proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def collect_rows(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.table_file:
        with open(args.table_file, "r", encoding="utf-8") as handle:
            rows = parse_neighbor_table_output(handle.read())
        if args.router_table_file:
            with open(args.router_table_file, "r", encoding="utf-8") as handle:
                merge_router_metrics(rows, parse_router_table_output(handle.read()))
        return rows
    rows = parse_neighbor_table_output(run_otctl(shlex.split(args.otctl)))
    if not args.no_router_table:
        try:
            router_text = run_otctl(shlex.split(args.otctl) + ["router", "table"])
            merge_router_metrics(rows, parse_router_table_output(router_text))
        except Exception as err:  # noqa: BLE001 - router table is best-effort enrichment
            sys.stderr.write(f"router table unavailable, continuing without it: {err}\n")
    return rows


def payload_factory(args: argparse.Namespace) -> Callable[[], dict[str, Any]]:
    def factory() -> dict[str, Any]:
        return build_feed_payload(collect_rows(args), args.observer_id)
    return factory


SERVICE_TYPE = "_threadsense._tcp.local."


def _local_ip() -> str:
    """Best-effort primary IPv4 address without sending traffic."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))  # TEST-NET-1, no packets sent
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def start_advertisement(observer_id: str, port: int):
    """Publish the feed as ``_threadsense._tcp`` so HA can auto-discover it.

    Prefers the ``zeroconf`` package (``pip install zeroconf``), falls back to
    ``avahi-publish-service`` when present. Returns a handle for cleanup or
    ``None`` when no advertiser is available.
    """
    instance = "threadsense-" + re.sub(r"[^a-z0-9-]", "-", observer_id.lower())
    try:
        import zeroconf  # type: ignore[import-not-found]
    except ImportError:
        zeroconf = None
    if zeroconf is not None:
        try:
            zc = zeroconf.Zeroconf()
            info = zeroconf.ServiceInfo(
                SERVICE_TYPE, f"{instance}.{SERVICE_TYPE}",
                addresses=[socket.inet_aton(_local_ip())], port=port,
                properties=b"path=/feed.json",
                server=f"{socket.gethostname()}.local.")
            zc.register_service(info)
            sys.stderr.write(f"advertising {instance}.{SERVICE_TYPE} on port {port}\n")
            return ("zeroconf", zc)
        except Exception as err:  # noqa: BLE001 - advertisement is optional
            sys.stderr.write(f"zeroconf advertisement failed: {err}\n")
    avahi = shutil.which("avahi-publish-service")
    if avahi:
        proc = subprocess.Popen([avahi, instance, "_threadsense._tcp", str(port)])
        sys.stderr.write(f"advertising via avahi: {instance} on port {port}\n")
        return ("avahi", proc)
    sys.stderr.write("no mDNS advertiser available "
                     "(pip install zeroconf or install avahi-daemon)\n")
    return None


def stop_advertisement(handle) -> None:
    if not handle:
        return
    kind, obj = handle
    try:
        if kind == "zeroconf":
            obj.close()
        else:
            obj.terminate()
    except Exception:  # noqa: BLE001
        pass


def serve(factory: Callable[[], dict[str, Any]], host: str, port: int,
          advertise_handle=None) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            if self.path.split("?", 1)[0] not in {"/", "/feed.json", "/health"}:
                self.send_error(404)
                return
            try:
                body = json.dumps(factory()).encode("utf-8")
            except Exception as err:  # noqa: BLE001 - report collector failure honestly
                body = json.dumps({"error": f"neighbor table unavailable: {err}"}).encode("utf-8")
                self.send_response(503)
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *log_args: Any) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % log_args))

    class _FeedHTTPServer(ThreadingHTTPServer):
        daemon_threads = True  # don't let a stuck client block shutdown

    server = _FeedHTTPServer((host, port), Handler)
    sys.stderr.write(f"serving ThreadSense feed on http://{host}:{port}/feed.json\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_advertisement(advertise_handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--observer-id", default="otbr",
                        help="stable observer id used as the feed node id (default: otbr)")
    parser.add_argument("--otctl", default="ot-ctl",
                        help="ot-ctl command, e.g. 'docker exec otbr-posix ot-ctl'")
    parser.add_argument("--table-file", help="parse a saved 'ot-ctl neighbor table' dump instead")
    parser.add_argument("--router-table-file",
                        help="parse a saved 'ot-ctl router table' dump for link metrics "
                             "(only with --table-file)")
    parser.add_argument("--no-router-table", action="store_true",
                        help="skip the best-effort 'ot-ctl router table' enrichment")
    parser.add_argument("--serve", type=int, metavar="PORT", help="serve feed JSON over HTTP")
    parser.add_argument("--host", default="0.0.0.0", help="bind address for --serve (default: 0.0.0.0)")
    parser.add_argument("--advertise", dest="advertise", action="store_true", default=True,
                        help="advertise the feed via mDNS for HA auto-discovery (default)")
    parser.add_argument("--no-advertise", dest="advertise", action="store_false",
                        help="disable mDNS advertisement")
    parser.add_argument("--once", action="store_true", help="print one payload and exit (default)")
    args = parser.parse_args(argv)

    factory = payload_factory(args)
    if args.serve:
        advertise_handle = start_advertisement(args.observer_id, args.serve) if args.advertise else None
        serve(factory, args.host, args.serve, advertise_handle)
        return 0
    print(json.dumps(factory(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
