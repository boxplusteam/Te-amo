#!/usr/bin/env python3
"""Proxy /ace en RAM para AceStream en un solo puerto (sin transcodificación)."""
import argparse
import fcntl
import hashlib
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

DEFAULT_BASE = "https://parrot.tail3e60fc.ts.net"

ENGINE_HOST = os.environ.get("ACE_ENGINE_HOST", "127.0.0.1")
ENGINE_PORT = int(os.environ.get("ACE_ENGINE_PORT", "6878"))
ENGINE_ORIGIN = f"http://{ENGINE_HOST}:{ENGINE_PORT}"
ENGINE_URL = os.environ.get("ACE_ENGINE_URL", f"{ENGINE_ORIGIN}/webui/api/service?method=get_version")

HTTP_BIND = os.environ.get("ACE_HTTP_BIND", "0.0.0.0")
HTTP_PORT = int(os.environ.get("ACE_HTTP_PORT", "8080"))

PROXY_TIMEOUT = float(os.environ.get("ACE_PROXY_TIMEOUT", "60"))
PROXY_RETRIES = int(os.environ.get("ACE_PROXY_RETRIES", "2"))
GRACE_SECONDS = float(os.environ.get("ACE_GRACE_SECONDS", "12"))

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

    base = f"https://{dns}" if dns else DEFAULT_BASE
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
            try:
                with urllib.request.urlopen(url, timeout=2.5) as r:
                    r.read(128)
            except Exception:
                pass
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

    def do_GET(self, head_only: bool = False):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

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
        reenviar = () if es_lista else ("Range", "User-Agent")
        cabeceras = {h: self.headers[h] for h in reenviar if self.headers.get(h)}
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
                    self._responder(
                        r.status, texto.encode("utf-8"), "application/vnd.apple.mpegurl", head_only
                    )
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


def main() -> None:
    global LOCK_HANDLE
    ap = argparse.ArgumentParser(description="Proxy AceStream en RAM")
    ap.add_argument("--foreground", action="store_true", help="no pasar a segundo plano")
    ap.add_argument("--bind", default=HTTP_BIND, help="IP de escucha")
    ap.add_argument("--port", type=int, default=HTTP_PORT, help="puerto HTTP")
    ap.add_argument("--base", default="", help="URL publica de los enlaces")
    ap.add_argument("--kill-conflict", action="store_true", help="cerrar proceso externo que ocupe el puerto")
    args = ap.parse_args()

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
