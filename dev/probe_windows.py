"""Temporary: which ways to start a script work inside the Windows container."""
import json, os, secrets, shutil, subprocess, sys, tempfile
sys.path.insert(0, "core")
import atlas_core.cage as cage
root = os.environ["SystemRoot"]; cmd = root + r"\System32\cmd.exe"
area = os.path.realpath(tempfile.mkdtemp(prefix="probe-")); work = area + r"\work"; tools = area + r"\tools"
os.makedirs(work); os.makedirs(tools)
shutil.copy(shutil.which("node"), tools + r"\node.exe")
open(work + r"\t.cmd", "w").write("@echo off\r\necho x> in.txt\r\necho ran\r\nexit /b 0\r\n")
os.makedirs(tools + r"\m\dist")
open(tools + r"\m\package.json", "w").write('{"type":"module"}')
open(tools + r"\m\dist\b.js", "w").write("export const b='esm'")
open(tools + r"\m\dist\a.js", "w").write("import {b} from './b.js';import fs from 'node:fs';import {createRequire} from 'node:module';console.log(b,process.cwd());for(const f of ['realpathSync','statSync','lstatSync']){try{fs[f]('.');console.log(f,'ok')}catch(e){console.log(f,e.code,e.path)}};try{console.log(fs.realpathSync.native('.'))}catch(e){console.log('native',e.code)}")
open(work + r"\c.js", "w").write("console.log('cjs')")
node = tools + r"\node.exe"
for name, argv in {
    "cmd full": [cmd, "/d", "/q", "/c", work + r"\t.cmd"], "cmd relative": [cmd, "/d", "/q", "/c", "t.cmd"], "cmd dot": [cmd, "/d", "/q", "/c", r".\t.cmd"],
    "cmd type": [cmd, "/d", "/q", "/c", "type", "t.cmd"], "cmd write": [cmd, "/d", "/q", "/c", "echo", "y>", "y.txt"],
    "cmd curl": [root + r"\System32\curl.exe", "--version"],
    "node e": [node, "-e", "console.log(1)"], "node cjs": [node, work + r"\c.js"], "node esm": [node, tools + r"\m\dist\a.js"],
    "node cjs keep": [node, "--preserve-symlinks-main", "--preserve-symlinks", work + r"\c.js"],
    "node esm keep": [node, "--preserve-symlinks-main", "--preserve-symlinks", tools + r"\m\dist\a.js"],
    "node esm relative": [node, r"..\tools\m\dist\a.js"],
    "node esm url": [node, "--input-type=module", "-e", "await import(" + json.dumps("file:///" + (tools + r"\m\dist\a.js").replace("\\", "/")) + ")"],
}.items():
    d = area + r"\d.json"
    json.dump({"mark": "atlas.run." + secrets.token_hex(16), "area": area, "cwd": work, "read": [tools], "write": [work], "data": [], "model_port": None,
               "inside_port": None, "memory_mb": 2048, "processes": 32, "parent": None, "cpu_s": 60}, open(d, "w"))
    r = subprocess.run([sys._base_executable, "-I", cage.__file__, d, "--", *argv], capture_output=True, text=True, cwd=area, timeout=60)
    print("==", name, "->", r.returncode, "|", " / ".join(r.stdout.split("\n"))[:500], "|", " / ".join(r.stderr.split("\n"))[:700])
