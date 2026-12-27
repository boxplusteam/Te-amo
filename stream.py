#!/usr/bin/env python3
"""Proxy /ace en RAM para AceStream en un solo puerto (sin transcodificación)."""
import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(ROOT, "logs")
LOG_FILE = os.path.join(LOGS, "ace.log")
PID_FILE = os.path.join(LOGS, "ace.pid")

DEFAULT_BASE = ""  # la URL se detecta sola en cada PC

ENGINE_HOST = os.environ.get("ACE_ENGINE_HOST", "127.0.0.1")
ENGINE_PORT = int(os.environ.get("ACE_ENGINE_PORT", "6878"))
ENGINE_ORIGIN = f"http://{ENGINE_HOST}:{ENGINE_PORT}"
ENGINE_URL = os.environ.get("ACE_ENGINE_URL", f"{ENGINE_ORIGIN}/webui/api/service?method=get_version")

HTTP_BIND = os.environ.get("ACE_HTTP_BIND", "0.0.0.0")
HTTP_PORT = int(os.environ.get("ACE_HTTP_PORT", "8080"))

PROXY_TIMEOUT = float(os.environ.get("ACE_PROXY_TIMEOUT", "60"))
PROXY_RETRIES = int(os.environ.get("ACE_PROXY_RETRIES", "2"))
GRACE_SECONDS = float(os.environ.get("ACE_GRACE_SECONDS", "12"))

ENGINE_MAX_CONCURRENCY = int(os.environ.get("ACE_ENGINE_MAX_CONCURRENCY", "6"))
M3U8_TTL = float(os.environ.get("ACE_M3U8_TTL", "1.5"))
SEG_TTL = float(os.environ.get("ACE_SEG_TTL", "8.0"))
CACHE_MAX_BYTES = int(os.environ.get("ACE_CACHE_MAX_BYTES", str(512 * 1024 * 1024)))
CACHE_MAX_ITEM_BYTES = int(os.environ.get("ACE_CACHE_MAX_ITEM_BYTES", str(4 * 1024 * 1024)))

ENGINE_SEM = threading.Semaphore(max(1, ENGINE_MAX_CONCURRENCY))

URI_RE = re.compile(r'URI="([^"]+)"')
TRANSCODE_PARAM_RE = re.compile(r"(?:^|&)transcode_[^=&]*=[^&]*")

STOP = threading.Event()
ACTIVE_BASE = DEFAULT_BASE
# Sin transcodificación por defecto (passthrough puro)
TRANSCODE = False

SESSION_LOCK = threading.Lock()
ACTIVE_SESSIONS: dict[str, dict] = {}
HAY_SESIONES = threading.Event()
LOG_LOCK = threading.Lock()
LOCK_HANDLE = None


class RamCache:
    """Caché corta en RAM con TTL y límite total de memoria."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max(0, max_bytes)
        self.lock = threading.Lock()
        self.bytes_used = 0
        self.items: dict[str, tuple[float, int, str, bytes]] = {}

    def get(self, key: str) -> tuple[int, str, bytes] | None:
        if self.max_bytes <= 0:
            return None
        now = time.monotonic()
        with self.lock:
            item = self.items.get(key)
            if not item:
                return None
            exp, status, ctype, data = item
            if exp <= now:
                self.bytes_used -= len(data)
                del self.items[key]
                return None
            return status, ctype, data

    def put(self, key: str, ttl: float, status: int, ctype: str, data: bytes) -> None:
        size = len(data)
        if ttl <= 0 or self.max_bytes <= 0 or size > CACHE_MAX_ITEM_BYTES or size > self.max_bytes:
            return
        exp = time.monotonic() + ttl
        with self.lock:
            old = self.items.pop(key, None)
            if old:
                self.bytes_used -= len(old[3])
            while self.items and self.bytes_used + size > self.max_bytes:
                oldest_key = min(self.items, key=lambda k: self.items[k][0])
                _, _, _, old_data = self.items.pop(oldest_key)
                self.bytes_used -= len(old_data)
            if self.bytes_used + size <= self.max_bytes:
                self.items[key] = (exp, status, ctype, data)
                self.bytes_used += size


RAM_CACHE = RamCache(CACHE_MAX_BYTES)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


def handle_sig(_signum, _frame):
    STOP.set()


def log(nivel: str, msg: str) -> None:
    linea = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{nivel}] {msg}"
    with LOG_LOCK:
        print(linea, flush=True)
        try:
            os.makedirs(LOGS, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(linea + "\n")
        except OSError:
            pass


def lock_path() -> str:
    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    return f"/tmp/ace_single_{uid}.lock"


def pid_existe(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmdline_de_pid(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            partes = [p.decode("utf-8", errors="replace") for p in f.read().split(b"\0") if p]
        return " ".join(partes)
    except OSError:
        return ""


def es_script_ace(pid: int) -> bool:
    cmd = cmdline_de_pid(pid)
    if not cmd:
        return False
    script_name = os.path.basename(os.path.abspath(__file__))
    return (script_name in cmd or "aces.py" in cmd) and "python" in cmd.lower()


def pids_en_puerto(port: int) -> list[int]:
    pids: set[int] = set()
    ss = shutil.which("ss")
    if ss:
        try:
            out = subprocess.check_output([ss, "-tlnp", f"sport = :{port}"], stderr=subprocess.DEVNULL, text=True)
            for m in re.finditer(r"pid=(\d+)", out):
                pid = int(m.group(1))
                if pid != os.getpid():
                    pids.add(pid)
        except Exception:
            pass
    if pids:
        return sorted(pids)

    fuser = shutil.which("fuser")
    if fuser:
        try:
            out = subprocess.check_output([fuser, f"{port}/tcp"], stderr=subprocess.DEVNULL, text=True)
            for tok in out.split():
                if tok.isdigit():
                    pid = int(tok)
                    if pid != os.getpid():
                        pids.add(pid)
        except Exception:
            pass
    return sorted(pids)


def puerto_libre(bind: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((bind, port))
            return True
    except OSError:
        return False


def matar_pid_limpio(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if not pid_existe(pid):
                return True
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.3)
        return not pid_existe(pid)
    except OSError:
        return not pid_existe(pid)


def liberar_puerto_si_procede(bind: str, port: int, kill_conflict: bool) -> bool:
    if puerto_libre(bind, port):
        return True

    pids = pids_en_puerto(port)
    for pid in pids:
        cmd = cmdline_de_pid(pid)
        if es_script_ace(pid) or kill_conflict:
            log("WARN", f"Liberando puerto {port} ocupado por PID {pid} ({cmd or 'proceso'})")
            matar_pid_limpio(pid)

    for _ in range(15):
        if puerto_libre(bind, port):
            return True
        time.sleep(0.2)

    pids = pids_en_puerto(port)
    if pids:
        detalles = ", ".join(f"{p} ({cmdline_de_pid(p) or 'sin cmdline'})" for p in pids)
        log("ERR", f"Puerto {port} sigue ocupado por: {detalles}")
    else:
        log("ERR", f"Puerto {port} ocupado (sin permiso para ver PID; prueba con sudo o --kill-conflict)")
    return False


def ip_local() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))
            return sk.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def check_motor() -> bool:
    try:
        with urllib.request.urlopen(ENGINE_URL, timeout=2.5) as r:
            return r.status == 200
    except Exception:
        return False


def preparar_conf_acestream() -> None:
    home = os.path.expanduser("~")
    ace_dir = os.path.join(home, "snap", "acestreamplayer", "18", ".ACEStream")
    bak_conf = os.path.join(home, "snap", "acestreamplayer", "18", ".ACEStream.bak", "acestream.conf")
    dst_conf = os.path.join(ace_dir, "acestream.conf")

    os.makedirs(ace_dir, exist_ok=True)
    if os.path.isfile(bak_conf):
        shutil.copy2(bak_conf, dst_conf)
        log("OK", f"Conf restaurada en {dst_conf}")
    else:
        log("WARN", f"No existe {bak_conf}; se continua con {ace_dir}")


def arrancar_motor() -> None:
    if check_motor():
        log("OK", f"Motor AceStream activo en {ENGINE_ORIGIN}")
        return
    try:
        with socket.create_connection((ENGINE_HOST, ENGINE_PORT), timeout=1):
            log("WARN", f"El puerto {ENGINE_PORT} esta ocupado pero no responde como AceStream")
            return
    except OSError:
        pass

    preparar_conf_acestream()

    if os.path.isdir("/snap/acestreamplayer"):
        cmd = ["snap", "run", "acestreamplayer.engine", "--client-console", "--bind-all", "--port", str(ENGINE_PORT)]
    elif shutil.which("acestreamplayer.engine"):
        cmd = ["acestreamplayer.engine", "--client-console", "--bind-all", "--port", str(ENGINE_PORT)]
    elif shutil.which("acestreamengine"):
        cmd = ["acestreamengine", "--client-console", "--bind-all", "--port", str(ENGINE_PORT)]
    else:
        log("WARN", "No encuentro el motor AceStream; arrancalo a mano")
        return

    os.makedirs(LOGS, exist_ok=True)
    motor_log = os.path.join(LOGS, "motor.log")
    with open(motor_log, "a", encoding="utf-8") as salida:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=salida,
            stderr=salida,
            start_new_session=True,
            close_fds=True,
        )
    log("INFO", "Arrancando motor AceStream (puede tardar 1 minuto)")
    for _ in range(90):
        if check_motor():
            log("OK", "Motor AceStream listo")
            return
        if STOP.wait(1):
            return
    log("WARN", "El motor no responde, revisa logs/motor.log")


def daemonizar_si_hace_falta(args) -> None:
    if args.foreground or os.environ.get("ACE_BG_CHILD") == "1":
        return

    if os.path.isfile(PID_FILE):
        try:
            old_pid = int(open(PID_FILE, encoding="utf-8").read().strip())
            if pid_existe(old_pid) and es_script_ace(old_pid):
                log("INFO", f"Cerrando instancia previa por PID file ({old_pid})")
                matar_pid_limpio(old_pid)
        except Exception:
            pass

    if os.path.isdir("/proc"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            prev_pid = int(entry)
            if prev_pid == os.getpid() or not es_script_ace(prev_pid):
                continue
            log("INFO", f"Cerrando instancia anterior (PID {prev_pid})")
            matar_pid_limpio(prev_pid)

    if not liberar_puerto_si_procede(args.bind, args.port, args.kill_conflict):
        log("ERR", f"No se pudo arrancar: puerto {args.port} ocupado")
        sys.exit(1)

    os.makedirs(LOGS, exist_ok=True)
    env = os.environ.copy()
    env["ACE_BG_CHILD"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["ACE_HTTP_BIND"] = args.bind
    env["ACE_HTTP_PORT"] = str(args.port)

    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--foreground",
        "--bind",
        args.bind,
        "--port",
        str(args.port),
    ]
    if args.base:
        cmd.extend(["--base", args.base])
    if args.kill_conflict:
        cmd.append("--kill-conflict")

    with open(LOG_FILE, "a", encoding="utf-8") as log_fd:
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_fd,
            start_new_session=True,
            close_fds=True,
        )
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(proc.pid))

    for _ in range(25):
        if proc.poll() is not None:
            break
        if not puerto_libre(args.bind, args.port):
            log("OK", f"ace.py iniciado en segundo plano (PID {proc.pid}, puerto {args.port})")
            sys.exit(0)
        time.sleep(0.2)

    if proc.poll() is None:
        log("OK", f"ace.py iniciado en segundo plano (PID {proc.pid})")
        sys.exit(0)
    log("ERR", f"No se pudo arrancar, revisa {LOG_FILE}")
    sys.exit(1)


def asegurar_tailscale(base_override: str, port: int) -> str:
    global ACTIVE_BASE
    env_base = (base_override or os.environ.get("ACE_BASE", "")).strip().rstrip("/")
    if env_base:
        ACTIVE_BASE = env_base
        return env_base

    dns = ""
    try:
        out = subprocess.check_output(["tailscale", "status", "--json"], stderr=subprocess.DEVNULL, timeout=10)
        data = json.loads(out.decode("utf-8", errors="replace"))
        self_node = data.get("Self", {})
        dns = (self_node.get("DNSName") or self_node.get("DnsName") or "").rstrip(".")
    except Exception:
        pass

    base = f"https://{dns}" if dns else f"http://{ip_local()}:{port}"
    ACTIVE_BASE = base

    try:
        f_out = subprocess.check_output(["tailscale", "funnel", "status"], stderr=subprocess.DEVNULL, timeout=8).decode(
            "utf-8", errors="replace"
        )
        if f":{port}" not in f_out:
            subprocess.run(
                ["tailscale", "funnel", "--bg", str(port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
    except Exception:
        pass

    return base


def clave_sesion(path: str, consulta: str) -> str:
    params = urllib.parse.parse_qs(consulta)
    canal = (params.get("id") or params.get("infohash") or [""])[0].lower()
    pid = (params.get("pid") or [""])[0]
    if canal:
        return f"{canal}:{pid}"
    m = re.search(r"/(?:c|m)/([^/]+)/", path)
    return m.group(1).lower() if m else path


def tocar_sesion(ruta: str, keepalive_url: str | None = None) -> None:
    path, _, consulta = ruta.partition("?")
    clave = clave_sesion(path, consulta)
    now = time.monotonic()
    with SESSION_LOCK:
        entry = ACTIVE_SESSIONS.get(clave)
        if entry is None:
            ACTIVE_SESSIONS[clave] = {
                "last_seen": now,
                "ruta": ruta,
                "keepalive_url": keepalive_url,
                "grace_started": None,
            }
        else:
            entry["last_seen"] = now
            entry["ruta"] = ruta
            if keepalive_url:
                entry["keepalive_url"] = keepalive_url
            entry["grace_started"] = None
        HAY_SESIONES.set()


def limpiar_sesiones_loop() -> None:
    while not STOP.is_set():
        HAY_SESIONES.wait()
        if STOP.is_set():
            break
        if STOP.wait(2):
            break
        now = time.monotonic()
        expiradas = []
        sondas = []
        with SESSION_LOCK:
            for clave, entry in list(ACTIVE_SESSIONS.items()):
                idle = now - entry["last_seen"]
                if idle <= GRACE_SECONDS:
                    if entry.get("keepalive_url"):
                        sondas.append((clave, entry["keepalive_url"]))
                else:
                    if entry["grace_started"] is None:
                        entry["grace_started"] = now
                    if now - entry["grace_started"] >= 2.0:
                        expiradas.append(clave)
            for clave in expiradas:
                ACTIVE_SESSIONS.pop(clave, None)
            if not ACTIVE_SESSIONS:
                HAY_SESIONES.clear()

        for _, url in sondas:
            if not ENGINE_SEM.acquire(timeout=0.5):
                continue
            try:
                with urllib.request.urlopen(url, timeout=2.0) as r:
                    r.read(128)
            except Exception:
                pass
            finally:
                ENGINE_SEM.release()
        for clave in expiradas:
            log("INFO", f"Sesion expirada tras gracia de {GRACE_SECONDS:.0f}s: {clave}")


def limpiar_transcode(consulta: str) -> str:
    if not consulta:
        return ""
    limpia = TRANSCODE_PARAM_RE.sub("", consulta)
    limpia = re.sub(r"&&+", "&", limpia).strip("&")
    return limpia


def poner_pid(path: str, consulta: str) -> str:
    params = urllib.parse.parse_qs(consulta)
    if "pid" in params:
        return consulta
    if path.endswith(".m3u8"):
        canal = (params.get("id") or params.get("infohash") or [""])[0].lower()
        pid = hashlib.sha1(canal.encode()).hexdigest()[:16]
    else:
        pid = uuid.uuid4().hex[:16]
    return f"{consulta}&pid={pid}" if consulta else f"pid={pid}"


def ruta_proxy(url: str, origen: str) -> str:
    p = urllib.parse.urlsplit(urllib.parse.urljoin(origen, url))
    if p.hostname not in ("127.0.0.1", "localhost", "0.0.0.0", ENGINE_HOST) and p.port != ENGINE_PORT:
        return url
    return p.path + (f"?{p.query}" if p.query else "")


def reescribir_hls(texto: str, origen: str) -> str:
    lineas = []
    for linea in texto.splitlines():
        linea = linea.strip()
        if linea.startswith("#"):
            if 'URI="' in linea:
                linea = URI_RE.sub(lambda m: f'URI="{ruta_proxy(m.group(1), origen)}"', linea)
        elif linea:
            linea = ruta_proxy(linea, origen)
        lineas.append(linea)
    return "\n".join(lineas) + "\n"


# ============================================================================
#  PANEL IPTV (añadido): mismo puerto, en /panel
# ============================================================================
CANALES_FILE = os.path.join(ROOT, "canales.json")
USUARIO_PANEL = "ACEXY"
ID_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])")
MAX_PRECARGA = 2

CANALES_LOCK = threading.Lock()
CONEXIONES_LOCK = threading.Lock()
CONEXIONES: dict[tuple, dict] = {}
PRECARGA: set[str] = set()
STATS = {"cpu": 0.0, "ram": 0.0, "ram_usada": 0.0, "ram_total": 0.0, "bajada": 0.0, "subida": 0.0}
URL_CACHE = {"t": 0.0, "url": "", "funnel": False}
CLAVE_PANEL = ""


def cargar_clave() -> str:
    global CLAVE_PANEL
    CLAVE_PANEL = os.environ.get("ACE_PANEL_PASSWORD", "").strip() or "ACESTREAMPROXY"
    return CLAVE_PANEL


def clave_lista() -> str:
    return hashlib.sha256(f"lista:{CLAVE_PANEL}".encode()).hexdigest()[:16]


def leer_canales() -> list[dict]:
    try:
        with open(CANALES_FILE, encoding="utf-8") as f:
            datos = json.load(f)
        return [c for c in datos if isinstance(c, dict) and ID_RE.fullmatch(str(c.get("id", "")))]
    except (OSError, ValueError, TypeError):
        return []


def guardar_canales(canales: list[dict]) -> None:
    tmp = CANALES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(canales, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CANALES_FILE)


def extraer_canales(texto: str, nombre_defecto: str = "") -> list[dict]:
    """Saca canales de un ID suelto, enlaces acestream:// o una lista M3U."""
    hallados, nombre = [], ""
    for linea in texto.splitlines():
        linea = linea.strip()
        if linea.startswith("#EXTINF"):
            sin_attr = re.sub(r'[\w-]+="[^"]*"', "", linea)
            nombre = sin_attr.partition(",")[2].strip()
            continue
        m = ID_RE.search(linea)
        if not m:
            if linea and not linea.startswith("#"):
                nombre = linea
            continue
        resto = linea[: m.start()].strip(" -|:;,\t")
        if "://" in resto or resto.endswith("="):
            resto = ""
        cid = m.group(0).lower()
        hallados.append({"id": cid, "nombre": (nombre_defecto or nombre or resto or f"Canal {cid[:8]}")[:120]})
        nombre = ""
    return hallados


def url_publica() -> tuple[str, bool]:
    """URL actual de Tailscale Funnel (se vuelve a leer cada 15 s por si cambia)."""
    if time.monotonic() - URL_CACHE["t"] < 15:
        return URL_CACHE["url"], URL_CACHE["funnel"]
    url, funnel = "", False
    try:
        out = subprocess.check_output(["tailscale", "funnel", "status", "--json"], stderr=subprocess.DEVNULL, timeout=8)
        datos = json.loads(out)
        configs = [datos] + list((datos.get("Foreground") or {}).values())
        for conf in configs:
            permitidos = conf.get("AllowFunnel") or {}
            for host, web in (conf.get("Web") or {}).items():
                for ruta, h in (web.get("Handlers") or {}).items():
                    destino = str(h.get("Proxy", "")).rstrip("/")
                    if ruta == "/" and destino.endswith(f":{HTTP_PORT}") and permitidos.get(host):
                        url = "https://" + host.removesuffix(":443")
                        funnel = True
    except Exception:
        pass
    if not url:
        try:
            out = subprocess.check_output(["tailscale", "status", "--json"], stderr=subprocess.DEVNULL, timeout=8)
            dns = (json.loads(out).get("Self", {}).get("DNSName") or "").rstrip(".")
            url = f"https://{dns}" if dns else ""
        except Exception:
            pass
    URL_CACHE.update(t=time.monotonic(), url=url, funnel=funnel)
    return url, funnel


def _leer_cpu() -> tuple[int, int]:
    with open("/proc/stat", encoding="ascii") as f:
        v = [int(x) for x in f.readline().split()[1:9]]
    return sum(v), v[3] + v[4]


def _leer_red() -> tuple[int, int]:
    rx = tx = 0
    with open("/proc/net/dev", encoding="ascii") as f:
        for linea in f.readlines()[2:]:
            nombre, _, datos = linea.partition(":")
            # Las interfaces virtuales contarían dos veces el mismo tráfico
            if nombre.strip().startswith(("lo", "tailscale", "docker", "veth", "br-", "virbr", "CloudflareWARP", "warp", "tun", "wg")):
                continue
            v = datos.split()
            rx += int(v[0])
            tx += int(v[8])
    return rx, tx


def estadisticas_loop() -> None:
    previo = None
    while not STOP.is_set():
        try:
            actual = (_leer_cpu(), _leer_red(), time.monotonic())
            with open("/proc/meminfo", encoding="ascii") as f:
                mem = {l.split(":")[0]: int(l.split()[1]) for l in f}
            total, libre = mem["MemTotal"], mem["MemAvailable"]
            STATS.update(ram=100 * (total - libre) / total, ram_usada=(total - libre) / 1048576, ram_total=total / 1048576)
            if previo:
                (t0, i0), (rx0, tx0), m0 = previo
                (t1, i1), (rx1, tx1), m1 = actual
                if t1 > t0:
                    STATS["cpu"] = 100 * (1 - (i1 - i0) / (t1 - t0))
                STATS["bajada"] = max(0, rx1 - rx0) * 8 / 1e6 / (m1 - m0)
                STATS["subida"] = max(0, tx1 - tx0) * 8 / 1e6 / (m1 - m0)
            previo = actual
        except (OSError, ValueError, KeyError, IndexError):
            pass
        STOP.wait(2)


def precarga_loop() -> None:
    """Mantiene calientes los canales marcados para que abran antes."""
    def pedir(cid: str) -> None:
        consulta = poner_pid("/ace/manifest.m3u8", f"id={cid}")
        ruta = "/ace/manifest.m3u8?" + consulta
        if not ENGINE_SEM.acquire(timeout=2.0):
            return
        try:
            with urllib.request.urlopen(ENGINE_ORIGIN + ruta, timeout=15) as r:
                r.read()
        except Exception:
            pass
        finally:
            ENGINE_SEM.release()

    hilos: dict[str, threading.Thread] = {}
    while not STOP.wait(4):
        for cid in list(PRECARGA):
            if cid not in hilos or not hilos[cid].is_alive():
                hilos[cid] = threading.Thread(target=pedir, args=(cid,), daemon=True)
                hilos[cid].start()


def reiniciar_pc() -> tuple[bool, str]:
    error = "No encuentro systemctl"
    for cmd in (["systemctl", "reboot", "--no-ask-password"], ["sudo", "-n", "systemctl", "reboot"]):
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                return True, "Reiniciando el PC..."
            error = (r.stderr or r.stdout).strip() or f"código {r.returncode}"
        except (OSError, subprocess.TimeoutExpired) as e:
            error = str(e)
    return False, f"Sin permiso para reiniciar: {error}"


def panel_autorizado(h: BaseHTTPRequestHandler) -> bool:
    cabecera = h.headers.get("Authorization", "")
    if cabecera.startswith("Basic "):
        try:
            usuario, _, clave = base64.b64decode(cabecera[6:]).decode("utf-8").partition(":")
            if usuario == USUARIO_PANEL and hmac.compare_digest(clave.encode(), CLAVE_PANEL.encode()):
                return True
        except ValueError:
            pass
        time.sleep(1.5)  # frena los intentos de adivinar la clave
    return False


def panel_responder(h, estado: int, cuerpo: bytes, tipo: str, head_only=False, extra=()) -> None:
    # Sin CORS a propósito: otras webs no deben poder leer el panel
    try:
        h.send_response(estado)
        h.send_header("Content-Type", tipo)
        h.send_header("Content-Length", str(len(cuerpo)))
        h.send_header("Cache-Control", "no-store")
        for k, v in extra:
            h.send_header(k, v)
        h.end_headers()
        if not head_only:
            h.wfile.write(cuerpo)
    except (BrokenPipeError, ConnectionResetError):
        h.close_connection = True


def panel_json(h, datos: dict, estado: int = 200) -> None:
    panel_responder(h, estado, json.dumps(datos).encode("utf-8"), "application/json; charset=utf-8")


def registrar_conexion(h, parsed) -> None:
    ip, via = h.client_address[0], "Red local"
    reenviada = h.headers.get("X-Forwarded-For", "")
    if ip == "127.0.0.1":
        via = "Este PC"
        if reenviada:  # Funnel entra por el propio PC y manda aquí la IP real
            ip, via = reenviada.split(",")[0].strip()[:45], "Tailscale"
    app = (h.headers.get("User-Agent") or "Desconocida")[:80]
    params = urllib.parse.parse_qs(parsed.query)
    canal = (params.get("id") or params.get("infohash") or [""])[0].lower()[:40]
    ahora = time.monotonic()
    with CONEXIONES_LOCK:
        c = CONEXIONES.setdefault((ip, app), {"ip": ip, "app": app, "canal": "", "inicio": ahora, "abiertas": 0})
        c.update(via=via, visto=ahora)
        if canal:
            c["canal"] = canal
        c["abiertas"] += 1
    h._conexion = (ip, app)


def fin_conexion(h) -> None:
    llave = getattr(h, "_conexion", None)
    if llave is None:
        return
    h._conexion = None
    with CONEXIONES_LOCK:
        c = CONEXIONES.get(llave)
        if c:
            c["abiertas"] -= 1
            c["visto"] = time.monotonic()


def listar_conexiones() -> list[dict]:
    ahora = time.monotonic()
    nombres = {c["id"]: c.get("nombre", "") for c in leer_canales()}
    with CONEXIONES_LOCK:
        for llave, c in list(CONEXIONES.items()):
            if c["abiertas"] <= 0 and ahora - c["visto"] > 30:
                del CONEXIONES[llave]
        return [{"ip": c["ip"], "via": c["via"], "app": c["app"],
                 "canal": nombres.get(c["canal"]) or c["canal"],
                 "segundos": int(ahora - c["inicio"])} for c in CONEXIONES.values()]


def panel_get(h, parsed, head_only: bool) -> bool:
    path = parsed.path
    if path.startswith(("/ace/", "/content/", "/hls/c/", "/hls/m/")) and ".." not in path:
        registrar_conexion(h, parsed)
    if path == "/lista.m3u":
        dada = urllib.parse.parse_qs(parsed.query).get("clave", [""])[0]
        if not hmac.compare_digest(dada.encode(), clave_lista().encode()):
            panel_responder(h, 403, b"Clave incorrecta\n", "text/plain", head_only)
            return True
        host = h.headers.get("Host", "")
        if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", host):
            host = f"127.0.0.1:{HTTP_PORT}"
        nombre_host = host.rsplit(":", 1)[0]
        esquema = "https" if nombre_host.endswith(".ts.net") or h.headers.get("X-Forwarded-Proto") == "https" else "http"
        lineas = ["#EXTM3U"]
        for c in leer_canales():
            nombre = " ".join(str(c.get("nombre", "")).split())
            lineas += [f"#EXTINF:-1,{nombre}", f"{esquema}://{host}/ace/manifest.m3u8?id={c['id']}"]
        panel_responder(h, 200, ("\n".join(lineas) + "\n").encode("utf-8"), "audio/x-mpegurl; charset=utf-8", head_only)
        return True
    if path not in ("/", "/panel", "/api/estado"):
        return False
    if not panel_autorizado(h):
        panel_responder(h, 401, b"Clave requerida\n", "text/plain", head_only,
                        [("WWW-Authenticate", 'Basic realm="Panel IPTV", charset="UTF-8"')])
        return True
    if path != "/api/estado":
        panel_responder(h, 200, PANEL_HTML.encode("utf-8"), "text/html; charset=utf-8", head_only)
        return True
    url, funnel = url_publica()
    with SESSION_LOCK:
        sesiones = len(ACTIVE_SESSIONS)
    panel_responder(h, 200, json.dumps({
        **STATS,
        "motor": check_motor(),
        "sesiones": sesiones,
        "conexiones": listar_conexiones(),
        "url": url,
        "funnel": funnel,
        "local": f"http://{ip_local()}:{HTTP_PORT}",
        "clave_lista": clave_lista(),
        "canales": leer_canales(),
        "precarga": sorted(PRECARGA),
    }).encode("utf-8"), "application/json; charset=utf-8", head_only)
    return True


def panel_post(h) -> None:
    h.close_connection = True
    path = urllib.parse.urlsplit(h.path).path
    if not panel_autorizado(h):
        panel_json(h, {"ok": False, "msg": "No autorizado"}, 401)
        return
    if h.headers.get("X-Panel") != "1":
        panel_json(h, {"ok": False, "msg": "Petición rechazada"}, 403)
        return
    try:
        largo = int(h.headers.get("Content-Length", "0"))
        if not 0 <= largo <= 1_000_000:
            raise ValueError
        datos = json.loads(h.rfile.read(largo) or b"{}")
        if not isinstance(datos, dict):
            raise ValueError
    except (ValueError, OSError):
        panel_json(h, {"ok": False, "msg": "Datos no válidos (máx. 1 MB)"}, 400)
        return

    cid = str(datos.get("id", "")).lower()
    try:
        if path == "/api/anadir":
            nuevos = extraer_canales(str(datos.get("texto", "")), str(datos.get("nombre", "")).strip())
            with CANALES_LOCK:
                canales = leer_canales()
                vistos = {c["id"] for c in canales}
                total = 0
                for c in nuevos:
                    if c["id"] not in vistos:
                        vistos.add(c["id"])
                        canales.append(c)
                        total += 1
                guardar_canales(canales)
            panel_json(h, {"ok": bool(nuevos), "msg": f"{total} canales añadidos" if nuevos else "No encuentro ningún ID de 40 caracteres"})
        elif path == "/api/quitar":
            with CANALES_LOCK:
                guardar_canales([c for c in leer_canales() if c["id"] != cid])
            PRECARGA.discard(cid)
            panel_json(h, {"ok": True, "msg": "Canal quitado"})
        elif path == "/api/precarga" and ID_RE.fullmatch(cid):
            if cid in PRECARGA:
                PRECARGA.discard(cid)
                panel_json(h, {"ok": True, "msg": "Precarga desactivada"})
            elif len(PRECARGA) >= MAX_PRECARGA:
                panel_json(h, {"ok": False, "msg": f"Máximo {MAX_PRECARGA} canales en precarga"})
            else:
                PRECARGA.add(cid)
                panel_json(h, {"ok": True, "msg": "Precarga activada"})
        elif path == "/api/reiniciar":
            log("WARN", "Reinicio del PC pedido desde el panel")
            ok, msg = reiniciar_pc()
            log("OK" if ok else "ERR", msg)
            panel_json(h, {"ok": ok, "msg": msg})
        else:
            panel_json(h, {"ok": False, "msg": "No encontrado"}, 404)
    except OSError as e:
        log("ERR", f"Panel: {e}")
        panel_json(h, {"ok": False, "msg": f"Error: {e}"}, 500)


PANEL_HTML = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel IPTV</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#fff;color:#000;font:15px system-ui,sans-serif}
header{background:#000;color:#ffd400;padding:14px;border-bottom:6px solid #ffd400}
h1{max-width:900px;margin:auto;font-size:21px}h2{font-size:16px;margin:0 0 10px}
main{max-width:900px;margin:auto;padding:14px;display:grid;gap:12px}
section,.stats div{border:2px solid #000;border-radius:12px;padding:14px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px}
.stats small{display:block}.stats b{font-size:22px}
button{background:#ffd400;color:#000;border:2px solid #000;border-radius:8px;padding:9px 14px;cursor:pointer;font:inherit;font-weight:600}
button.negro{background:#000;color:#ffd400}
.fila{display:flex;flex-wrap:wrap;gap:8px}
code{overflow-wrap:anywhere;background:#ffd400;padding:1px 5px;border-radius:4px}
.con{border-top:1px solid #000;padding:10px 0;overflow-wrap:anywhere}
#msg{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);background:#000;color:#ffd400;padding:10px 16px;border-radius:8px;display:none;max-width:92%}
</style></head><body>
<header><h1>Panel IPTV</h1></header><main>
<div class="stats">
<div><small>Motor AceStream</small><b id="motor">...</b></div>
<div><small>CPU</small><b id="cpu">...</b></div>
<div><small>RAM</small><b id="ram">...</b><small id="ramgb"></small></div>
<div><small>Bajada Mbps</small><b id="bajada">...</b></div>
<div><small>Subida Mbps</small><b id="subida">...</b></div>
<div><small>Conexiones</small><b id="total">...</b></div>
</div>
<section><h2>Conexiones activas</h2><div id="lista"></div></section>
<section><h2>Servidor</h2>
<p>Tailscale: <code id="url">...</code><br><small id="funnel"></small></p>
<p>Red local: <code id="local">...</code></p>
<div class="fila"><button id="cUrl">Copiar URL</button><button class="negro" id="reiniciar">Reiniciar PC</button></div>
</section>
</main><div id="msg"></div>
<script>
const $=i=>document.getElementById(i);
let E={};
function aviso(t){$('msg').textContent=t;$('msg').style.display='block';clearTimeout(aviso.t);aviso.t=setTimeout(()=>$('msg').style.display='none',4000)}
function copiar(t){
 if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(t).then(()=>aviso('Copiado'),()=>prompt('Copia:',t));
 else prompt('Copia:',t)}
function pintar(){
 const l=$('lista');l.textContent='';
 for(const c of E.conexiones){
  const d=document.createElement('div'),a=document.createElement('b'),b=document.createElement('div'),p=document.createElement('small');
  d.className='con';a.textContent=c.ip+' · '+c.via;
  b.textContent='Canal: '+(c.canal||'sin identificar')+' · '+Math.floor(c.segundos/60)+' min '+c.segundos%60+' s';
  p.textContent=c.app;d.append(a,b,p);l.append(d)}
 if(!E.conexiones.length)l.textContent='Nadie conectado.'}
async function estado(){
 try{const r=await fetch('/api/estado',{cache:'no-store'});if(!r.ok)return;E=await r.json()}
 catch(e){$('motor').textContent='Sin conexión';return}
 $('motor').textContent=E.motor?'Activo':'Caído';
 $('cpu').textContent=E.cpu.toFixed(0)+' %';$('ram').textContent=E.ram.toFixed(0)+' %';
 $('ramgb').textContent=E.ram_usada.toFixed(1)+' de '+E.ram_total.toFixed(1)+' GB';
 $('bajada').textContent=E.bajada.toFixed(1);$('subida').textContent=E.subida.toFixed(1);
 $('total').textContent=E.conexiones.length;
 $('url').textContent=E.url||'No detectada';$('local').textContent=E.local;
 $('funnel').textContent=E.funnel?'Funnel activo':'Funnel no detectado para este puerto';
 pintar()}
$('cUrl').onclick=()=>copiar(E.url||E.local);
$('reiniciar').onclick=async()=>{
 if(!confirm('¿Reiniciar el PC ahora? Se cortará todo.'))return;
 try{const r=await fetch('/api/reiniciar',{method:'POST',headers:{'X-Panel':'1'},body:'{}'});aviso((await r.json()).msg)}
 catch(e){aviso('Sin conexión con el servidor')}};
(async function bucle(){await estado();setTimeout(bucle,3000)})();
</script></body></html>
"""


class ProxyAceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, format, *args):
        return

    def _send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        finally:
            fin_conexion(self)

    def do_POST(self):
        panel_post(self)

    def do_GET(self, head_only: bool = False):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if panel_get(self, parsed, head_only):
            return

        if path == "/health":
            estado = 200 if check_motor() else 503
            cuerpo = b"ok\n" if estado == 200 else b"motor_down\n"
            self._responder(estado, cuerpo, "text/plain", head_only)
            return

        if path.startswith(("/ace/", "/content/", "/hls/c/", "/hls/m/")) and ".." not in path:
            consulta = limpiar_transcode(parsed.query)
            if path in ("/ace/manifest.m3u8", "/ace/getstream"):
                consulta = poner_pid(path, consulta)
            ruta = path + (f"?{consulta}" if consulta else "")
            keepalive = ENGINE_ORIGIN + ruta if path == "/ace/manifest.m3u8" else None
            tocar_sesion(ruta, keepalive_url=keepalive)
            self._proxy(ruta, head_only)
            return

        self._responder(404, b"No encontrado\n", "text/plain", head_only)

    def _responder(self, estado: int, cuerpo: bytes, tipo: str, head_only: bool):
        try:
            self.send_response(estado)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self._send_cors()
            self.end_headers()
            if not head_only:
                self.wfile.write(cuerpo)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _abrir_motor_con_reintentos(self, ruta: str, cabeceras: dict, es_lista: bool):
        ultimo_err = None
        retries = 1 if es_lista else PROXY_RETRIES
        timeout = 12.0 if es_lista else PROXY_TIMEOUT
        for intento in range(1, retries + 1):
            req = urllib.request.Request(ENGINE_ORIGIN + ruta, headers=cabeceras)
            try:
                return urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code in (502, 503, 504) and intento < retries:
                    ultimo_err = e
                    time.sleep(0.5 * intento)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as e:
                ultimo_err = e
                if intento < retries:
                    time.sleep(0.5 * intento)
                    continue
                raise ultimo_err

    def _proxy(self, ruta: str, head_only: bool):
        es_lista = ruta.split("?")[0].endswith(".m3u8")
        tiene_range = bool(self.headers.get("Range"))
        cache_key = ruta if not tiene_range else None

        if cache_key:
            hit = RAM_CACHE.get(cache_key)
            if hit is not None:
                status, tipo, cuerpo = hit
                self._responder(status, cuerpo, tipo, head_only)
                return

        reenviar = () if es_lista else ("Range", "User-Agent")
        cabeceras = {h: self.headers[h] for h in reenviar if self.headers.get(h)}

        sem_timeout = 2.0 if es_lista else 8.0
        if not ENGINE_SEM.acquire(timeout=sem_timeout):
            self._responder(503, b"Motor ocupado (limite de concurrencia)\n", "text/plain", head_only)
            return

        try:
            try:
                r = self._abrir_motor_con_reintentos(ruta, cabeceras, es_lista)
            except urllib.error.HTTPError as e:
                detalle = e.read(500)
                log("WARN", f"motor {ruta}: {e.code} {detalle!r}")
                self._responder(e.code, detalle or b"Error del motor\n", "text/plain", head_only)
                return
            except Exception as e:
                log("WARN", f"motor {ruta}: {e}")
                self._responder(503, b"El motor AceStream no responde\n", "text/plain", head_only)
                return

            with r:
                tipo = r.headers.get("Content-Type", "application/octet-stream")
                try:
                    if "mpegurl" in tipo.lower() or es_lista:
                        texto = r.read().decode("utf-8", errors="replace")
                        texto = reescribir_hls(texto, r.geturl())
                        cuerpo = texto.encode("utf-8")
                        if cache_key and not head_only and r.status == 200:
                            RAM_CACHE.put(cache_key, M3U8_TTL, r.status, "application/vnd.apple.mpegurl", cuerpo)
                        self._responder(r.status, cuerpo, "application/vnd.apple.mpegurl", head_only)
                        return

                    cl_hdr = r.headers.get("Content-Length")
                    cl_val = int(cl_hdr) if (cl_hdr and cl_hdr.isdigit()) else None
                    puede_cachear = (
                        cache_key is not None
                        and not head_only
                        and r.status == 200
                        and (cl_val is None or cl_val <= CACHE_MAX_ITEM_BYTES)
                    )

                    if puede_cachear:
                        buf = bytearray()
                        excedido = False
                        while bloque := r.read1(128 * 1024):
                            buf.extend(bloque)
                            if len(buf) > CACHE_MAX_ITEM_BYTES:
                                excedido = True
                                break
                        if not excedido:
                            datos = bytes(buf)
                            RAM_CACHE.put(cache_key, SEG_TTL, r.status, tipo, datos)
                            self._responder(r.status, datos, tipo, False)
                            return

                        self.close_connection = True
                        self.send_response(r.status)
                        self.send_header("Content-Type", tipo)
                        self.send_header("Connection", "close")
                        self._send_cors()
                        self.end_headers()
                        self.wfile.write(buf)
                        while bloque := r.read1(128 * 1024):
                            self.wfile.write(bloque)
                        return

                    self.close_connection = True
                    self.send_response(r.status)
                    self.send_header("Content-Type", tipo)
                    for h in ("Content-Length", "Content-Range", "Accept-Ranges"):
                        if r.headers.get(h):
                            self.send_header(h, r.headers[h])
                    self.send_header("Connection", "close")
                    self._send_cors()
                    self.end_headers()
                    if not head_only:
                        while bloque := r.read1(128 * 1024):
                            self.wfile.write(bloque)
                except (OSError, HTTPException):
                    self.close_connection = True
        finally:
            ENGINE_SEM.release()


def main() -> None:
    global LOCK_HANDLE
    ap = argparse.ArgumentParser(description="Proxy AceStream en RAM")
    ap.add_argument("--foreground", action="store_true", help="no pasar a segundo plano")
    ap.add_argument("--bind", default=HTTP_BIND, help="IP de escucha")
    ap.add_argument("--port", type=int, default=HTTP_PORT, help="puerto HTTP")
    ap.add_argument("--base", default="", help="URL publica de los enlaces")
    ap.add_argument("--kill-conflict", action="store_true", help="cerrar proceso externo que ocupe el puerto")
    args = ap.parse_args()

    globals()["HTTP_PORT"] = args.port
    clave = cargar_clave()
    if os.environ.get("ACE_BG_CHILD") != "1":
        print(f"Panel:       http://{ip_local()}:{args.port}/panel", flush=True)
        print(f"Usuario: {USUARIO_PANEL}  Clave: {clave}", flush=True)

    daemonizar_si_hace_falta(args)

    LOCK_HANDLE = open(lock_path(), "w", encoding="utf-8")
    try:
        fcntl.flock(LOCK_HANDLE, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("OK", "ace.py ya está en ejecución")
        return

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    if not liberar_puerto_si_procede(args.bind, args.port, args.kill_conflict):
        sys.exit(1)

    try:
        servidor = ReusableThreadingHTTPServer((args.bind, args.port), ProxyAceHandler)
    except OSError as e:
        log("ERR", f"Puerto {args.port} ocupado ({e}). Cierra aces.py u otro servidor")
        sys.exit(1)

    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    threading.Thread(target=limpiar_sesiones_loop, daemon=True).start()
    threading.Thread(target=estadisticas_loop, daemon=True).start()
    threading.Thread(target=precarga_loop, daemon=True).start()

    base = asegurar_tailscale(args.base, args.port)
    arrancar_motor()
    ip = ip_local()
    log("OK", f"Local:     http://{ip}:{args.port}/ace/manifest.m3u8?id=<HASH>")
    log("OK", f"Tailscale: {base}/ace/manifest.m3u8?id=<HASH>")
    log("OK", f"Health:    http://{ip}:{args.port}/health")

    while not STOP.is_set():
        STOP.wait(60)

    servidor.shutdown()
    servidor.server_close()
    try:
        LOCK_HANDLE.close()
    except OSError:
        pass


if __name__ == "__main__":
    main()
