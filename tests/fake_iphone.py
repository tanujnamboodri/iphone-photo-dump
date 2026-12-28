"""A stand-in iPhone for tests: serves a local folder over Apple's AFC wire protocol (TCP).

Written from the protocol itself (CFA6LPAA header, opcodes, status codes), not from the library,
so the script under test talks to it through the real pymobiledevice3 AfcService.
"""
import os
import socket
import socketserver
import struct
import threading
from pathlib import Path

MAGIC = b"CFA6LPAA"
STATUS, DATA, READ_DIR, GET_INFO, OPEN, OPEN_RES, READ, SEEK, CLOSE = 1, 2, 3, 10, 13, 14, 15, 17, 20
E_OK, E_READ, E_NOT_FOUND, E_IS_DIR, E_DENIED, E_UNSUPPORTED = 0, 4, 8, 9, 10, 15
NAMES = {READ_DIR: "READ_DIR", GET_INFO: "GET_INFO", OPEN: "OPEN", READ: "READ", SEEK: "SEEK", CLOSE: "CLOSE"}


class FakeIPhone:
    def __init__(self, media_root):
        self.root = Path(media_root)
        self.ops = []             # every operation the script asked for: (name, detail)
        self.reads = 0
        self.drop_after = None    # close the connection after this many READs (cable pulled)
        self.hang_after = None    # stop answering after this many READs
        self.deny = set()         # device paths that cannot be opened
        self.on_read = None       # callback(number_of_reads, device_path)
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                outer._serve(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # ---- protocol ----
    def _serve(self, sock):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        handles, next_handle = {}, 1

        def recv(n):
            buf = b""
            while len(buf) < n:
                part = sock.recv(n - len(buf))
                if not part:
                    raise ConnectionError
                buf += part
            return buf

        def reply(num, op, body=b""):
            sock.sendall(struct.pack("<8sQQQQ", MAGIC, 40 + len(body), 40 + len(body), num, op) + body)

        def status(num, code):
            reply(num, STATUS, struct.pack("<Q", code))

        def local(device_path):
            return self.root / device_path.lstrip("/")

        try:
            while True:
                magic, entire, _this, num, op = struct.unpack("<8sQQQQ", recv(40))
                assert magic == MAGIC
                body = recv(entire - 40)
                if op == READ_DIR:
                    path = body.rstrip(b"\0").decode()
                    self.ops.append(("READ_DIR", path))
                    p = local(path)
                    if not p.is_dir():
                        status(num, E_NOT_FOUND)
                        continue
                    reply(num, DATA, b"\0".join(n.encode() for n in [".", ".."] + os.listdir(p)) + b"\0")
                elif op == GET_INFO:
                    path = body.rstrip(b"\0").decode()
                    self.ops.append(("GET_INFO", path))
                    p = local(path)
                    if not p.exists():
                        status(num, E_NOT_FOUND)
                        continue
                    st = p.stat()
                    info = {"st_size": st.st_size, "st_blocks": st.st_blocks, "st_nlink": 1,
                            "st_ifmt": "S_IFDIR" if p.is_dir() else "S_IFREG",
                            "st_mtime": st.st_mtime_ns, "st_birthtime": st.st_mtime_ns}
                    reply(num, DATA, b"".join(f"{k}\0{v}\0".encode() for k, v in info.items()))
                elif op == OPEN:
                    mode, path = struct.unpack("<Q", body[:8])[0], body[8:].rstrip(b"\0").decode()
                    self.ops.append(("OPEN", (mode, path)))
                    p = local(path)
                    if path in self.deny:
                        status(num, E_DENIED)
                    elif not p.exists():
                        status(num, E_NOT_FOUND)
                    elif p.is_dir():
                        status(num, E_IS_DIR)
                    else:
                        handles[next_handle] = (open(p, "rb"), path)
                        reply(num, OPEN_RES, struct.pack("<Q", next_handle))
                        next_handle += 1
                elif op == READ:
                    handle, size = struct.unpack("<QQ", body)
                    fh, path = handles[handle]
                    self.reads += 1
                    self.ops.append(("READ", path))
                    if self.on_read:
                        self.on_read(self.reads, path)
                    if self.drop_after is not None and self.reads > self.drop_after:
                        sock.shutdown(socket.SHUT_RDWR)
                        return
                    if self.hang_after is not None and self.reads > self.hang_after:
                        threading.Event().wait(600)
                    reply(num, DATA, fh.read(size))
                elif op == SEEK:
                    handle, whence, offset = struct.unpack("<QQq", body)
                    self.ops.append(("SEEK", handles[handle][1]))
                    handles[handle][0].seek(offset, whence)
                    status(num, E_OK)
                elif op == CLOSE:
                    fh, path = handles.pop(struct.unpack("<Q", body)[0])
                    self.ops.append(("CLOSE", path))
                    fh.close()
                    status(num, E_OK)
                else:
                    self.ops.append((f"OTHER_{op}", None))   # anything that could change the phone
                    status(num, E_UNSUPPORTED)
        except (ConnectionError, OSError):
            pass
        finally:
            for fh, _ in handles.values():
                fh.close()

    def assert_read_only(self):
        other = {n for n, _ in self.ops} - set(NAMES.values())
        assert not other, f"the script sent operations that are not plain reads: {other}"
        assert all(d[0] == 1 for n, d in self.ops if n == "OPEN"), "a file was opened for writing"
