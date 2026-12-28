"""Run a script exactly as a user would, but with the USB connection pointed at the stand-in iPhone.

usage: python runner.py <port> <script.py> [script arguments...]
Only create_using_usbmux is replaced. The AfcService and the socket code are the real library's.
"""
import asyncio
import os
import runpy
import shutil
import sys

from pymobiledevice3 import exceptions, lockdown
from pymobiledevice3.service_connection import ServiceConnection

port, script, args = int(sys.argv[1]), sys.argv[2], sys.argv[3:]


class FakeLockdown:
    async def start_lockdown_service(self, name, include_escrow_bag=False):
        assert name.startswith("com.apple.afc"), name
        if os.environ.get("FAKE_LOCKED"):
            raise exceptions.PasswordRequiredError("locked")
        return await ServiceConnection.create_using_tcp("127.0.0.1", port, keep_alive=False)

    async def close(self):
        pass


async def fake_usbmux(*a, **k):
    if port == 0:
        raise exceptions.NoDeviceConnectedError()
    return FakeLockdown()


lockdown.create_using_usbmux = fake_usbmux

if os.environ.get("FAKE_FREE"):          # pretend the drive is nearly full
    real_usage = shutil.disk_usage
    shutil.disk_usage = lambda p: real_usage(p)._replace(free=int(os.environ["FAKE_FREE"]))

if os.environ.get("FAST_TIMEOUT"):       # shorten waiting for a phone that does not answer
    real_wait = asyncio.wait_for
    asyncio.wait_for = lambda aw, timeout: real_wait(aw, min(timeout, float(os.environ["FAST_TIMEOUT"])))

if os.environ.get("FAKE_DENY"):          # macOS privacy settings refuse to list this folder
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path) == os.environ["FAKE_DENY"]:
            raise PermissionError(1, "Operation not permitted", os.fspath(path))
        return real_scandir(path)
    os.scandir = scandir

if os.environ.get("FAKE_UNPLUG_AFTER"):  # the drive disappears right after this many finished files
    real_rename, left = os.rename, [int(os.environ["FAKE_UNPLUG_AFTER"])]

    def rename(a, b, **k):
        real_rename(a, b, **k)
        left[0] -= 1
        if left[0] == 0:
            real_rename(os.environ["FAKE_DRIVE"], os.environ["FAKE_DRIVE"] + "_unplugged")
    os.rename = rename

sys.argv = [script] + args
runpy.run_path(script, run_name="__main__")
