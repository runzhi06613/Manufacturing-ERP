"""Run the ERP and supervise only children created by this release. One local-service instance per slot."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HOME = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "FactoryERPOps"
STATE = HOME / HERE.name
CLOSE = STATE / "close.beat"
HTTP = build_opener(ProxyHandler({}))


def configure():
    spec = importlib.util.spec_from_file_location("installed_config", ROOT/"start_windows.py")
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    settings = config.load_config()
    # Older Windows configurations predate portal-specific cookies. Let an
    # explicit site preference win, otherwise isolate logins in every slot.
    os.environ.setdefault("ERP_SEPARATE_WORKSPACE_SESSIONS", "1")
    os.environ.setdefault("DJANGO_MEDIA_ROOT", str(ROOT / "media"))
    os.environ["ERP_OPS_STATE"] = str(STATE)
    os.environ["ERP_CLOSE_BEAT"] = str(CLOSE)
    return settings


def write(path, value):
    tmp = path.with_name(path.name + "." + uuid4().hex)
    tmp.write_text(json.dumps(value, separators=(",",":")), encoding="utf8")
    for i in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i==4:
                raise
            time.sleep(.05)


def age(path):
    try:
        return time.time()-path.stat().st_mtime
    except OSError:
        return float("inf")


def probe(url, expected=b"ok", timeout=4):
    try:
        req = Request(url, headers={"X-Forwarded-Proto":"https","Cache-Control":"no-cache","User-Agent":"ERP-Readiness/1"})
        with HTTP.open(req, timeout=timeout) as res:
            return res.status == 200 and res.read(32).strip() == expected
    except HTTPError as error:
        # Endpoint is responsive but PostgreSQL is temporarily offline.
        if error.code == 503 and error.read(32).strip() == b"unavailable":
            return None
        return False
    except Exception:
        return False


def event(role, reason):
    path = STATE/"events.log"
    if path.exists() and path.stat().st_size > 1024*1024:
        path.replace(STATE/"events.old")
    with path.open("a",encoding="ascii") as f:
        print(int(time.time()),role,reason,file=f)


def service(role, slot):
    configure()
    if role == "close":
        from django.core.management import execute_from_command_line
        execute_from_command_line(["manage.py","close_shipped_orders","--watch"])
        return
    from config.wsgi import application
    from waitress import serve
    def wrapped(environ, start):
        def response(status, headers, exc_info=None):
            if environ["PATH_INFO"] in ("/health/", "/health/status/","/shop/login/","/shop/assistant/"):
                headers += [("X-ERP-Role",role),("X-ERP-Release",HERE.name)]
            return start(status,headers,exc_info)
        return application(environ,response)
    serve(wrapped,listen="127.0.0.1:"+str(slot[role]),threads=4 if role=="ai" else 10,
          trusted_proxy="127.0.0.1",trusted_proxy_headers={"x-forwarded-for","x-forwarded-proto"},
          max_request_body_size=24*1024*1024,channel_timeout=130,connection_limit=150 if role=="ai" else 350)


def launch(role):
    # Child inherits the parent's task/job. Never search by PID or kill unrelated Python processes.
    log = STATE/(role+".log")
    if log.exists() and log.stat().st_size > 2*1024*1024:
        log.replace(STATE/(role+".old"))
    with log.open("ab") as output:
        return subprocess.Popen([sys.executable,"-B","-X","utf8",str(HERE/"ops_runtime.py"),role],
            cwd=HERE,stdin=subprocess.DEVNULL,stdout=output,stderr=output)


def stop(child):
    if child.poll() is not None:
        return
    if os.name=="nt":
        # Python's Windows venv launcher starts a second python process.
        subprocess.run([str(Path(os.environ["SystemRoot"])/"System32"/"taskkill.exe"),
                        "/PID",str(child.pid),"/T","/F"],timeout=15,check=False,capture_output=True)
    else:
        child.kill()
    child.wait(timeout=12)


def record(results, now, active):
    # One sample per minute. Keep a bounded circular log and the first uninterrupted 72h evidence.
    stats = {"start":now,"last":now,"samples":0,"failed":0,"max_gap":0,"resets":0,"completed":False}
    path = STATE/"soak.json"
    if active:
        if path.is_file():
            stats = json.loads(path.read_text("utf8"))
        if not stats["completed"]:
            gap = now-stats["last"]
            if gap>100 or gap<0:
                event("sample","gap")
                stats.update(start=now,samples=0,failed=0,max_gap=0,resets=stats["resets"]+1)
                gap=0
            stats.update(last=now,samples=stats["samples"]+1,failed=stats["failed"]+int(not all(results.values())),
                         max_gap=max(stats["max_gap"],gap),completed=now-stats["start"]>=72*3600)
            write(path,stats)
    sample = {"time":now,**results,"soak":stats}
    write(STATE/"monitor.json", sample)
    if active:
        log=STATE/"samples.jsonl"
        if log.exists() and log.stat().st_size>8_000_000:
            log.replace(STATE/"samples.old")
        with log.open("a",encoding="ascii") as f:
            print(json.dumps(sample),file=f,flush=True)


def supervise(slot):
    STATE.mkdir(parents=True,exist_ok=True)
    # Bind this process tree to the lifespan of the guard, including Windows venv launchers.
    if os.name=="nt":
        from ctypes import WinDLL, byref, c_void_p, c_uint32, create_string_buffer, sizeof, WinError
        kernel=WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype=c_void_p
        job=c_void_p(kernel.CreateJobObjectW(None,None))
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (Windows x64), JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
        if not job or sizeof(c_void_p)!=8:
            raise RuntimeError("Expected 64-bit Windows job object")
        limits=create_string_buffer(144)
        c_uint32.from_buffer(limits,16).value=0x2000
        if not kernel.SetInformationJobObject(job,9,byref(limits),sizeof(limits)):
            raise WinError()
        if not kernel.AssignProcessToJobObject(job,c_void_p(-1)):
            raise WinError()
    children, since, failures = {}, {}, {}
    next_sample = 0
    try:
        while not (HERE/"retire.flag").exists():
            for role in ("web","ai","close"):
                if role not in children or children[role].poll() is not None:
                    if role in children:
                        event(role,"exited")
                    if role=="close":
                        CLOSE.unlink(missing_ok=True)
                    children[role]=launch(role)
                    event(role,"started")
                    since[role],failures[role]=time.monotonic(),0
            health = {role:probe(f"http://127.0.0.1:{slot[role]}/health/") for role in ("web","ai")}
            health["close"]=age(CLOSE)<105
            for role,result in health.items():
                # Do not recycle responsive servers repeatedly while the DB is unavailable.
                waiting = role=="close" and any(health[x] is None for x in ("web","ai"))
                if result is not False or waiting or time.monotonic()-since[role] < (115 if role=="close" else 20):
                    failures[role]=0
                    continue
                failures[role]+=1
                if failures[role]>=(2 if role=="close" else 4):
                    event(role,"unresponsive")
                    stop(children[role])
            if time.monotonic()>=next_sample or not (HERE/"active.flag").exists() or not (STATE/"soak.json").exists():
                active=(HERE/"active.flag").exists()
                next_sample=time.monotonic()+60
                checks={k:bool(v) for k,v in health.items()}
                checks["backup"]=age(HOME/"backup.ok")<27*3600 and not (HOME/"backup.error").exists()
                checks["restore"]=age(HOME/"restore.ok")<8*86400
                checks["site"]=bool(probe(os.environ["ERP_PUBLIC_HEALTH_URL"],timeout=7)) if active and os.environ.get("ERP_PUBLIC_HEALTH_URL") else True
                record(checks,int(time.time()),active)
            write(STATE/"guard.json", {"at":int(time.time()),"pid":os.getpid(),"health":health})
            time.sleep(6 if (HERE/"active.flag").exists() else 2)
    finally:
        for child in children.values():
            stop(child)


def main():
    role = sys.argv[1]
    slot=json.loads((HERE/"slot.json").read_text("utf8"))
    if role=="manage":
        configure()
        from django.core.management import execute_from_command_line
        execute_from_command_line(["manage.py",*sys.argv[2:]])
    elif role=="supervise":
        supervise(slot)
    elif role in ("backup","verify"):
        import ops_archive
        HOME.mkdir(parents=True,exist_ok=True)
        try:
            ops_archive.backup(configure(), force=role=="verify")
        except BaseException as error:
            import traceback
            (HOME/"backup.error").write_text(traceback.format_exc(),encoding="utf8")
            raise SystemExit(2) from None
        (HOME/"backup.error").unlink(missing_ok=True)
    elif role in ("web","ai","close"):
        service(role,slot)
    else:
        raise SystemExit(2)


if __name__=="__main__":
    main()
