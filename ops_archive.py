"""LocalService-private backups. Restore only into a disposable loopback cluster."""
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime, UTC

from ops_runtime import HOME, age, write


def run(command, **kwargs):
    # The Windows pg_ctl child can inherit a pipe indefinitely, even after the launcher exits.
    # Do not retain a redirected pipe in the scratch postmaster.
    result = subprocess.run(command, check=False, stderr=subprocess.DEVNULL,
                            timeout=kwargs.pop("timeout",1500), **kwargs)
    if result.returncode:
        raise RuntimeError(Path(command[0]).name + " failed: " + str(result.returncode))
    return result


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def restore(bin_dir, archive):
    import psycopg
    with tempfile.TemporaryDirectory(dir=HOME,prefix="verify-") as tmp:
        work=Path(tmp)
        data=work/"data"
        secret=secrets.token_urlsafe(28)
        pw=work/"init.pw"
        pw.write_text(secret+"\n",encoding="ascii")
        # The scratch server never shares a data directory, DB name, role or password with production.
        env={k:v for k,v in os.environ.items() if not k.startswith(("PG","POSTGRES_","DEEPSEEK_","DJANGO_"))}
        run([bin_dir/"initdb","-D",data,"-U","restore_check","-A","scram-sha-256","--pwfile",pw,
             "--encoding=UTF8","--no-locale"],env=env,stdout=subprocess.DEVNULL)
        pw.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        ctl=[bin_dir/"pg_ctl","-D",data,"-w","-t","45"]
        started=False
        try:
            run([*ctl,"-l",work/"verify.log","-o",f"-h 127.0.0.1 -p {port} -c shared_buffers=32MB -c max_connections=12","start"],
                env=env,stdout=subprocess.DEVNULL,timeout=60)
            started=True
            args=["-h","127.0.0.1","-p",str(port),"-U","restore_check","-d","postgres"]
            with archive.open("rb") as dump:
                run([bin_dir/"pg_restore",*args,"--exit-on-error","--no-owner","--no-privileges","--single-transaction"],
                    env={**env,"PGPASSWORD":secret,"PGCONNECT_TIMEOUT":"5"},stdin=dump,stdout=subprocess.DEVNULL)
            with psycopg.connect(host="127.0.0.1",port=port,user="restore_check",password=secret,dbname="postgres",connect_timeout=5) as db:
                for table in ("store_order","store_orderline","store_product","store_stockmovement","auth_user","django_migrations"):
                    db.execute("SELECT count(*) FROM "+table).fetchone()
                if not db.execute("SELECT EXISTS (SELECT 1 FROM django_migrations WHERE app='store')").fetchone()[0]:
                    raise ValueError("Missing store schema")
        finally:
            if started or (data/"postmaster.pid").exists():
                run([*ctl,"-m","fast","stop"],env=env,stdout=subprocess.DEVNULL,timeout=60)


def backup(config, force=False):
    root=HOME/"archives"
    root.mkdir(exist_ok=True)
    bin_dir=Path(config["POSTGRES_BIN"])
    media=Path(os.environ["DJANGO_MEDIA_ROOT"])
    if not media.is_dir() or HOME.resolve().is_relative_to(media.resolve()):
        raise ValueError("Unexpected media path")
    if shutil.disk_usage(root).free<5*1024**3:
        raise OSError("Low disk space")
    verify=force or age(HOME/"restore.ok")>=6*86400
    dest=root/datetime.now(UTC).strftime("erp-%Y%m%dT%H%M%S.%fZ")
    with tempfile.TemporaryDirectory(dir=root,prefix="pending-") as tmp:
        stage=Path(tmp)
        dump,photos=stage/"database.dump",stage/"media.tgz"
        with dump.open("wb") as output:
            run([bin_dir/"pg_dump","-h",config["POSTGRES_HOST"],"-p",config["POSTGRES_PORT"],"-U",config["POSTGRES_USER"],
                 "-d",config["POSTGRES_DB"],"-Fc","--no-owner","--no-privileges","--lock-wait-timeout=15000"],
                env={**os.environ,"PGPASSWORD":config["POSTGRES_PASSWORD"],"PGCONNECT_TIMEOUT":"8"},stdout=output)
        with dump.open("rb") as f:
            run([bin_dir/"pg_restore","--list"],stdin=f,stdout=subprocess.DEVNULL)
        with tarfile.open(photos,"w:gz",compresslevel=1) as archive:
            archive.add(media,arcname="media")
        hashes={p.name:digest(p) for p in (dump,photos)}
        (stage/"SHA256SUMS").write_text("".join(f"{v}  {k}\n" for k,v in hashes.items()),encoding="ascii")
        if verify:
            with tarfile.open(photos,"r:gz") as archive:
                for entry in archive:
                    if entry.isfile():
                        stream=archive.extractfile(entry)
                        while stream.read(1024**2):
                            pass
            restore(bin_dir,dump)
            for path in (dump,photos):
                if digest(path)!=hashes[path.name]:
                    raise ValueError("Archive verification failed")
            (stage/"restored.ok").touch()
        stage.rename(dest)
    write(HOME/"backup.ok",{"archive":dest.name,"at":int(time.time())})
    if verify:
        write(HOME/"restore.ok",{"archive":dest.name,"at":int(time.time())})
    # Only rotate our own completed archives. Keep 14 days plus the last two verified restores.
    folders=sorted((p for p in root.iterdir() if re.fullmatch(r"erp-\d{8}T\d{6}\.\d{6}Z",p.name)
                    and p.is_dir() and not p.is_symlink() and not p.is_junction() and (p/"SHA256SUMS").is_file()),reverse=True)
    protected=[p for p in folders if (p/"restored.ok").exists()][:2]
    for folder in folders[14:]:
        if age(folder)>14*86400 and folder not in protected:
            shutil.rmtree(folder)
