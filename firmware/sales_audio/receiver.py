"""Receive bench-test audio on a trusted LAN and export PCM WAV files."""

import argparse
from getpass import getpass
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
import re
import secrets
import threading
import time
import wave

RATE = 16000
FRAME_BYTES = 640
FRAMES_PER_SLICE = 500
SLICE_BYTES = FRAME_BYTES * FRAMES_PER_SLICE
MAX_SLICES = 180
PREFIX = re.compile(r"/v1/audio/([a-f0-9]{12})/([a-f0-9]{24})/"
                    r"(?:slice/(\d{1,3})|finish/(\d{1,3})/(\d{1,5}))")
KEY = re.compile(r"[a-f0-9]{64}")


class AudioServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, output, key):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.key = key
        self.lock = threading.Lock()
        super().__init__(address, AudioHandler)

    def save_slice(self, session, seq, pcm):
        part = session / f"{seq:03d}.pcm"
        with self.lock:
            if part.exists():
                return 204 if part.read_bytes() == pcm else 409
            if session.with_suffix(".wav").exists():
                return 409
            session.mkdir(parents=True, exist_ok=True)
            pending = part.with_suffix(".tmp")
            pending.write_bytes(pcm)
            pending.replace(part)
        return 204

    def finish(self, session, count, frames):
        if not 1 <= count <= MAX_SLICES or not (count - 1) * FRAMES_PER_SLICE < frames <= count * FRAMES_PER_SLICE:
            return 400
        wav = session.with_suffix(".wav")
        with self.lock:
            parts = sorted(session.glob("*.pcm"))
            if len(parts) != count:
                return 409
            for i, part in enumerate(parts):
                required = SLICE_BYTES if i < count - 1 else (
                    frames - (count - 1) * FRAMES_PER_SLICE) * FRAME_BYTES
                if part.name != f"{i:03d}.pcm" or part.stat().st_size != required:
                    return 409
            if wav.exists():
                return 204
            pending = wav.with_suffix(".tmp")
            with wave.open(str(pending), "wb") as output:
                output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                for part in parts:
                    with part.open("rb") as pcm:
                        while block := pcm.read(64 * 1024):
                            output.writeframesraw(block)
            pending.replace(wav)
        print(f"SAVED {wav} ({frames / 50:.2f} s, {count} slices)", flush=True)
        return 204


class AudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def reply(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status != 204:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def read_slice(self):
        if (self.headers.get("Transfer-Encoding", "").lower() != "chunked"
                or self.headers.get("Content-Length") is not None):
            raise ValueError("expected chunked data")
        body = bytearray()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            raw_size = self.rfile.readline(16)
            if not re.fullmatch(rb"[0-9a-fA-F]{1,6}\r\n", raw_size):
                raise ValueError("invalid chunk header")
            size = int(raw_size, 16)
            if not size:
                if self.rfile.read(2) != b"\r\n" or not body or len(body) % FRAME_BYTES:
                    raise ValueError("invalid audio frame count")
                return bytes(body)
            if len(body) + size > SLICE_BYTES:
                raise ValueError("slice too large")
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("truncated chunk")
            body.extend(chunk)
        raise ValueError("slice timed out")

    def do_POST(self):
        key = self.headers.get("X-Device-Key", "")
        if not KEY.fullmatch(key) or not compare_digest(key, self.server.key):
            self.reply(403)
            return
        match = PREFIX.fullmatch(self.path)
        if not match:
            self.reply(404)
            return
        device, session_id, seq, count, frames = match.groups()
        session = self.server.output / device / session_id
        try:
            if seq is not None:
                if int(seq) >= MAX_SLICES:
                    self.reply(400)
                    return
                self.reply(self.server.save_slice(session, int(seq), self.read_slice()))
            elif self.headers.get("Content-Length") != "0" or self.headers.get("Transfer-Encoding") is not None:
                self.reply(400)
            else:
                self.reply(self.server.finish(session, int(count), int(frames)))
        except (ValueError, TimeoutError):
            self.reply(400)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OSError as error:
            self.log_error("storage error: %s", error)
            self.reply(500)

    def log_request(self, code="-", size="-"):
        if str(code) != "204":
            super().log_request(code, size)


def local_key(output, create=False):
    output = Path(output)
    file = output / "receiver.key"
    if create:
        output.mkdir(parents=True, exist_ok=True)
        try:
            with file.open("x", encoding="ascii") as handle:
                handle.write(secrets.token_hex(32) + "\n")
        except FileExistsError:
            pass
    key = file.read_text(encoding="ascii").strip()
    if not KEY.fullmatch(key):
        raise ValueError(f"Invalid receiver key in {file}")
    return key


def serial_connection(port):
    import serial
    connection = serial.Serial(baudrate=115200, timeout=0.25, write_timeout=2)
    connection.port = port
    connection.dtr = False
    connection.rts = False
    connection.open()
    return connection


def configure(args):
    host = f"{IPv4Address(args.ip)}:{args.port}"
    key = local_key(args.output)
    ssid = input("2.4 GHz Wi-Fi SSID: ").encode("utf-8")
    password = getpass("Wi-Fi password: ").encode("utf-8")
    if not 1 <= len(ssid) <= 32 or len(password) > 64:
        raise ValueError("SSID must be 1–32 bytes and password at most 64 bytes")
    payload = f"setup {host} {key} {ssid.hex()} {password.hex() or '-'}\n"
    with serial_connection(args.serial_port) as connection:
        connection.reset_input_buffer()
        connection.write(payload.encode("ascii"))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            line = connection.readline()
            if b"SETUP_OK" in line:
                print("Configuration saved. The badge will restart.")
                return
            if b"SETUP_ERROR" in line:
                raise ValueError("Badge rejected the configuration")
    raise ValueError("No acknowledgement from the badge")


def monitor(args):
    with serial_connection(args.serial_port) as connection:
        if args.command:
            connection.write((" ".join(args.command) + "\n").encode("ascii"))
        while True:
            line = connection.readline()
            if line:
                print(line.decode("utf-8", errors="replace").rstrip(), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    serve = actions.add_parser("serve")
    serve.add_argument("--bind", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--output", type=Path, default=Path("build/sales-audio-recordings"))
    setup = actions.add_parser("configure")
    setup.add_argument("serial_port")
    setup.add_argument("--ip", required=True, help="Receiver computer IPv4 address on the badge LAN")
    setup.add_argument("--port", type=int, default=8765)
    setup.add_argument("--output", type=Path, default=Path("build/sales-audio-recordings"))
    view = actions.add_parser("monitor")
    view.add_argument("serial_port")
    view.add_argument("command", nargs="*")
    args = parser.parse_args()
    try:
        if args.action == "serve":
            with AudioServer((args.bind, args.port), args.output, local_key(args.output, create=True)) as server:
                print(f"Listening on {args.bind}:{server.server_port}; saving under {args.output}",
                      flush=True)
                server.serve_forever()
        elif args.action == "configure":
            configure(args)
        else:
            monitor(args)
    except KeyboardInterrupt:
        pass
    except (OSError, ImportError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
