"""Local Zoekt worker. Only permission-scoped text crosses an anonymous pipe."""
import atexit
from collections import Counter
import json
import logging
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
from time import monotonic
from unicodedata import normalize

from .catalog_search import PRODUCT_SCRIPT

SCRIPT = {**PRODUCT_SCRIPT, **str.maketrans({
    "“": '"', "”": '"',
    "賣": "卖", "號": "号", "規": "规", "體": "体", "組": "组", "長": "长",
    "寬": "宽", "數": "数", "顏": "颜", "馬": "马", "藥": "药", "貓": "猫",
    "餃": "饺", "碼": "码", "鋼": "钢", "雙": "双", "單": "单", "隻": "只",
    "飲": "饮", "風": "风", "棗": "枣", "盤": "盘", "麥": "麦", "燈": "灯",
    "熱": "热", "帶": "带", "襪": "袜", "貨": "货", "乾": "干", "箇": "个",
    "貝": "贝", "雞": "鸡", "鮭": "鲑", "蝦": "虾", "養": "养", "鮑": "鲍",
})}
_SPACE = re.compile(r"[^\S\n]+")
_WORD = re.compile(r'(?:[^\s":]+:)?"[^"\n]*"(?=\s|$)|\S+')
_LOG = logging.getLogger(__name__)
_LIMIT = 8 * 1024 * 1024
_TIMEOUT = 1.0


def normalize_text(text):
    value = normalize("NFKC", text or "").casefold().translate(SCRIPT)
    # NFKC turns the double prime inch sign into two prime characters.
    value = value.replace("′′", '"')
    return _SPACE.sub(" ", value.replace("\x00", " ")).strip()


def query_terms(query):
    text = normalize_text(query)
    terms = []
    for match in _WORD.finditer(text):
        token = match.group()
        # A lone quote in a dimension (12") is a literal inch mark.
        if token.endswith('"') and token.count('"') == 2 and (token.startswith('"') or ':"' in token):
            token = token.replace('"', '').strip()
        if token and token not in terms:
            terms.append(token)
    return terms or ([text] if text else [])


def _executable():
    configured = os.environ.get("ERP_ZOEKT_BIN")
    if configured is not None:
        return Path(configured) if configured and Path(configured).is_absolute() else None
    return Path(__file__).resolve().parent.parent / "bin" / ("erp-zoekt.exe" if os.name == "nt" else "erp-zoekt")


class _Pipe:
    """Serialize frames per process. A busy engine never stalls other web threads."""
    def __init__(self):
        self.lock = Lock()
        self.child = self.path = None
        self.retry_after = 0

    def close(self):
        child, self.child = self.child, None
        if child is None:
            return
        try:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=.25)
        except (OSError, subprocess.TimeoutExpired):
            pass
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except OSError:
                pass

    @staticmethod
    def _start(path):
        # No credentials, database settings, command interpolation or public listener.
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "TEMP", "TMP") if key in os.environ}
        env.update(GOMAXPROCS="2", GOMEMLIMIT="192MiB")
        return subprocess.Popen(
            [str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def search(self, docs, terms):
        path = _executable()
        if not path or not path.is_file() or len(terms) > 12 or len(docs) > 12000:
            return None
        if any(len(doc.encode()) > 4096 for doc in docs):
            return None
        if not self.lock.acquire(timeout=.025):
            return None
        try:
            if self.path == path and monotonic() < self.retry_after:
                return None
            frame = json.dumps({"docs": docs, "terms": terms}, ensure_ascii=False, separators=(",", ":")).encode()+b"\n"
            if len(frame) > _LIMIT:
                return None
            if self.path != path or self.child is None or self.child.poll() is not None:
                self.close()
                self.path = path
                self.child = self._start(path)
            proc = self.child
            replies = []

            def exchange():
                try:
                    remaining = memoryview(frame)
                    while remaining:
                        written = proc.stdin.write(remaining)
                        if not written:
                            return
                        remaining = remaining[written:]
                    # No read beyond one reply. The lock permits only one outstanding request.
                    output = bytearray()
                    while len(output) < 128 * 1024:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            return
                        output.extend(chunk)
                        if b"\n" in chunk:
                            replies.append(json.loads(output))
                            return
                except (OSError, ValueError, RecursionError):
                    return

            io = Thread(target=exchange, name="erp-zoekt-io", daemon=True)
            io.start()
            io.join(_TIMEOUT)
            if io.is_alive() or not replies or not isinstance(replies[0], dict):
                raise ValueError("missing reply")
            hits = replies[0].get("hits")
            if (not isinstance(hits, list) or len(hits) > len(docs)
                    or any(type(i) is not int or i < 0 or i >= len(docs) for i in hits)):
                raise ValueError("invalid reply")
            return set(hits)
        except (OSError, ValueError, RuntimeError):
            self.close()
            self.retry_after = monotonic() + 15
            _LOG.warning("Local Zoekt search unavailable. Using literal matching for this request.")
            return None
        finally:
            self.lock.release()


_worker = _Pipe()
atexit.register(_worker.close)
_counts = Counter(zoekt=0, fallback=0)
_count_lock = Lock()


def search_stats():
    with _count_lock:
        return dict(_counts)


def matching_indices(docs, terms):
    """Literal AND semantics. Newlines separate fields and cannot match a quoted space."""
    terms = [normalize_text(term) for term in terms if term]
    if not docs or not terms or not all(terms):
        return set()
    docs = [normalize_text(doc) for doc in docs]
    hits = _worker.search(docs, terms)
    with _count_lock:
        _counts["zoekt" if hits is not None else "fallback"] += 1
    if hits is None:
        return {i for i, doc in enumerate(docs) if all(term in doc for term in terms)}
    return hits

