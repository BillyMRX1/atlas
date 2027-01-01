"""Runs the CLI with everything taken away that another system lacks. This is a SIMULATION on a Unix host: it shows that no
code path needs a missing module or call. It is not evidence that Atlas works on that system; tests/portable is, when run there.

usage: platform_simulation.py windows|linux <atlas arguments>"""
import importlib
import importlib.abc
import os
import pkgutil
import sys
import types

which = sys.argv[1]
# The standard library and the dependencies are loaded for the real host first.
import subprocess, asyncio, tempfile, multiprocessing, sqlite3, ssl, shutil, pathlib, signal, platform, sysconfig, uvicorn, mimetypes, webbrowser, yaml, jsonschema, croniter
import fastmcp, fastmcp.server, fastmcp.exceptions, fastmcp.experimental.transforms.code_mode, fastmcp.server.transforms.search, fastmcp.server.middleware, anyio, starlette.applications, starlette.responses, starlette.routing, pydantic_monty   # bound to this host first
from fastmcp.server import create_proxy; from mcp_types import TextContent; from fastmcp import FastMCP, Client; import fastmcp.client.transports
platform.platform(); ssl.SSLContext._load_windows_store_certs=lambda *a,**k: None; ssl.create_default_context=lambda *a,**k: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); sys.platform={"windows":"win32","linux":"linux"}[which]
if which=="windows":
    gone={"fcntl","pwd","grp","resource","termios","pty","tty","posix_ipc"}
    for m in gone: sys.modules.pop(m,None)
    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self,name,path=None,target=None):
            if name in gone: raise ModuleNotFoundError(name)
    sys.meta_path.insert(0,Block())
    fake=types.ModuleType("msvcrt"); fake.get_osfhandle=lambda fd:fd; sys.modules["msvcrt"]=fake
    for n in ("getuid","geteuid","getgid","killpg","fork","setsid","getpgid","fchmod","getloadavg","O_NOFOLLOW","O_CLOEXEC","O_DIRECTORY","sysconf","uname"):
        if hasattr(os,n): delattr(os,n)
    for n in ("SIGKILL","SIGHUP","SIGSTOP"): delattr(signal,n)
    shutil._winapi=types.SimpleNamespace(NeedCurrentDirectoryForExePath=lambda c: False)
    real=os.kill
    def nokill(pid,sig):
        raise AssertionError(f"os.kill({pid},{sig}) would end the process on Windows")
    os.kill=nokill
import atlas_core.platforms as p
if which=="windows":
    held={}
    def lock(fd,*,take,shared=False,blocking=True):
        st=os.fstat(fd); k=(st.st_dev,st.st_ino)
        if take:
            if k in held: raise BlockingIOError(11,"locked")
            held[k]=fd
        else: held.pop(k,None)
    p._windows_lock=lock; p.started=lambda pid:"1"; p.alive=lambda pid:True; p.processor=lambda:"ARM64"
    p.memory=lambda:{"total":None,"available":None}
import atlas_core
for m in pkgutil.walk_packages(atlas_core.__path__,"atlas_core."):
    importlib.import_module(m.name)
from atlas_core import cli
sys.argv=["atlas",*sys.argv[2:]]
sys.exit(cli.main())
