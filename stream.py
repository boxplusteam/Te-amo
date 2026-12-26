#!/usr/bin/env python3
"""Ace Scan todo-en-uno: listas .m3u8 + proxy /ace y /webui en un solo puerto."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
LISTAS = os.path.join(ROOT, "listas")
LOGS = os.path.join(ROOT, "logs")
LOG_FILE = os.path.join(LOGS, "ace.log")
PID_FILE = os.path.join(LOGS, "ace.pid")

DEFAULT_CONFIG = "https://raw.githubusercontent.com/boxplusteam/boxplusteam.github.io/refs/heads/main/c.json"
DEFAULT_BASE = "https://parrot.tail3e60fc.ts.net"

ENGINE_HOST = os.environ.get("ACE_ENGINE_HOST", "127.0.0.1")
ENGINE_PORT = int(os.environ.get("ACE_ENGINE_PORT", "6878"))
ENGINE_ORIGIN = f"http://{ENGINE_HOST}:{ENGINE_PORT}"
ENGINE_URL = os.environ.get("ACE_ENGINE_URL", f"{ENGINE_ORIGIN}/webui/api/service?method=get_version")

HTTP_BIND = os.environ.get("ACE_HTTP_BIND", "0.0.0.0")
HTTP_PORT = int(os.environ.get("ACE_HTTP_PORT", "8080"))

ACE_HASH_RE = re.compile(
    r"(?:acestream://([a-f0-9]{40})"
    r"|https?://[^/\s:]+:\d+/ace/(?:getstream|manifest\.m3u8)\?id=([a-f0-9]{40})"
    r"|/ace/m/([a-f0-9]{40})/[^/\s]+\.m3u8)",
    re.IGNORECASE,
)
HOST_6878_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost|[^/\s:]+):6878", re.IGNORECASE)

STOP = False
ACTIVE_BASE = DEFAULT_BASE


def handle_sig(_signum, _frame):
    global STOP
    STOP = True


def log(nivel: str, msg: str) -> None:
    os.makedirs(LOGS, exist_ok=True)
    linea = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{nivel}] {msg}"
    print(linea, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def lock_path() -> str:
    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    return f"/tmp/ace_single_{uid}.lock"


def pid_vivo(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def leer_pid() -> int:
    try:
        return int(open(PID_FILE, encoding="utf-8").read().strip())
    except Exception:
        return 0


def es_este_script(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            partes = f.read().split(b"\0")
    except OSError:
        return False
    # Se reconoce por los argumentos, se llame como se llame el archivo
    return all(x in partes for x in (b"--foreground", b"--interval", b"--config")) and any(
        x.endswith(b".py") for x in partes
    )


def ip_local() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))
            return sk.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def arrancar_motor() -> None:
    """Arranca el motor solo si no responde y el puerto esta libre."""
    if check_motor():
        log("OK", f"Motor AceStream activo en {ENGINE_ORIGIN}")
        return
    try:
        socket.create_connection((ENGINE_HOST, ENGINE_PORT), timeout=1).close()
        log("WARN", f"El puerto {ENGINE_PORT} esta ocupado pero no responde como AceStream")
        return
    except OSError:
        pass
    if os.path.isdir("/snap/acestreamplayer"):
        cmd = ["snap", "run", "acestreamplayer.engine", "--client-console"]
    elif shutil.which("acestreamengine"):
        cmd = ["acestreamengine", "--client-console"]
    else:
        log("WARN", "No encuentro el motor AceStream; arrancalo a mano")
        return
    os.makedirs(LOGS, exist_ok=True)
    with open(os.path.join(LOGS, "motor.log"), "a") as salida:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=salida,
                         stderr=salida, start_new_session=True)
    log("INFO", "Arrancando motor AceStream (puede tardar 1 minuto)")
    for _ in range(90):
        if check_motor():
            log("OK", "Motor AceStream listo")
            return
        time.sleep(1)
    log("WARN", "El motor no responde, revisa logs/motor.log")


def daemonizar_si_hace_falta(args) -> None:
    if args.foreground or os.environ.get("ACE_BG_CHILD") == "1":
        return

    # Cierra cualquier instancia anterior, aunque ace.pid ya no apunte a ella
    for prev_pid in [int(d) for d in os.listdir("/proc") if d.isdigit()]:
        if prev_pid == os.getpid() or not es_este_script(prev_pid):
            continue
        log("INFO", f"Cerrando la instancia anterior (PID {prev_pid})")
        try:
            os.kill(prev_pid, signal.SIGTERM)
            for _ in range(50):
                if not es_este_script(prev_pid):
                    break
                time.sleep(0.2)
            else:
                os.kill(prev_pid, signal.SIGKILL)
                time.sleep(0.5)
        except OSError as e:
            log("WARN", f"No se pudo cerrar el PID {prev_pid}: {e}")

    os.makedirs(LOGS, exist_ok=True)
    env = os.environ.copy()
    env["ACE_BG_CHILD"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--foreground",
        "--interval",
        str(args.interval),
        "--config",
        args.config,
    ]
    if args.base:
        cmd.extend(["--base", args.base])
    if args.no_hls:
        cmd.append("--no-hls")

    log_fd = open(LOG_FILE, "a", encoding="utf-8")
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
    time.sleep(3)
    if proc.poll() is None:
        log("OK", f"ace.py iniciado en segundo plano (PID {proc.pid})")
        sys.exit(0)
    log("ERR", f"No se pudo arrancar, revisa {LOG_FILE}")
    sys.exit(1)


def http_get(url: str, timeout: int = 20):
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ace-scan/1.0", "Cache-Control": "no-cache"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception as e:
        log("WARN", f"{url}: {e}")
        return None


def parse_m3u(text: str):
    ch, pending = [], ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            pending = line.rsplit(",", 1)[1].strip() if "," in line else ""
        elif line.startswith("#") or not line:
            continue
        else:
            ch.append((pending, line))
            pending = ""
    return ch


def parse_json_pl(text: str):
    ch = []
    try:
        data = json.loads(text)
    except Exception:
        return ch
    items = data if isinstance(data, list) else data.get("channels", data.get("playlists", []))
    for i in items:
        if isinstance(i, dict):
            n = i.get("name") or i.get("title") or ""
            u = i.get("url") or i.get("stream_url") or ""
            if u:
                ch.append((n, u))
    return ch


def asegurar_tailscale(base_override: str) -> str:
    global ACTIVE_BASE
    env_base = (base_override or os.environ.get("ACE_BASE", "")).strip().rstrip("/")
    if env_base:
        ACTIVE_BASE = env_base
        return env_base

    dns = ""
    try:
        out = subprocess.check_output(
            ["tailscale", "status", "--json"],
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        data = json.loads(out.decode("utf-8", errors="replace"))
        self_node = data.get("Self", {})
        dns = (self_node.get("DNSName") or self_node.get("DnsName") or "").rstrip(".")
    except Exception:
        pass

    base = f"https://{dns}" if dns else DEFAULT_BASE
    ACTIVE_BASE = base

    try:
        f_out = subprocess.check_output(
            ["tailscale", "funnel", "status"],
            stderr=subprocess.DEVNULL,
            timeout=8,
        ).decode("utf-8", errors="replace")
        if f":{HTTP_PORT}" not in f_out:
            subprocess.run(
                ["tailscale", "funnel", "--bg", str(HTTP_PORT)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
    except Exception:
        pass

    return base


def check_motor() -> bool:
    try:
        with urllib.request.urlopen(ENGINE_URL, timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


def normalizar_url_canal(u: str, base: str, hls: bool) -> tuple[str, bool]:
    """Devuelve (url_limpia, es_ace)."""
    m = ACE_HASH_RE.search(u)
    if m:
        h = (m.group(1) or m.group(2) or m.group(3)).lower()
        ep = "manifest.m3u8" if hls else "getstream"
        return f"{base}/ace/{ep}?id={h}", True
    limpia = HOST_6878_RE.sub(base, u.strip())
    return limpia, False


def base_scan_collect(cfg: dict, base: str, hls: bool):
    ace_entries, normal_entries, evento_entries, todos_entries = [], [], [], []
    had_warnings = False

    for sec in ("listas_reproduccion", "agenda_eventos"):
        for item in cfg.get(sec, []):
            nombre = item.get("nombre", "")
            url = item.get("url", "")
            tipo = item.get("tipo", "m3u")
            if not url:
                continue
            raw = http_get(url)
            if not raw:
                had_warnings = True
                continue
            ch = parse_json_pl(raw) if tipo == "json" else parse_m3u(raw)
            for n, u in ch:
                title = (n or nombre or "Canal").strip()
                url_limpia, es_ace = normalizar_url_canal(u, base, hls)
                entry = (title, url_limpia)
                todos_entries.append(entry)
                if es_ace:
                    ace_entries.append(entry)
                else:
                    normal_entries.append(entry)
                if sec == "agenda_eventos":
                    evento_entries.append(entry)

    return ace_entries, normal_entries, evento_entries, todos_entries, had_warnings


def build_m3u(entries) -> str:
    seen = set()
    lines = ["#EXTM3U"]
    for title, url in entries:
        key = (title.strip(), url.strip())
        if key not in seen:
            seen.add(key)
            lines.append(f"#EXTINF:-1,{title}")
            lines.append(url)
    return "\n".join(lines) + "\n"


def guardar_atomico(nombre: str, contenido: str, had_warnings: bool) -> None:
    os.makedirs(LISTAS, exist_ok=True)
    destino = os.path.join(LISTAS, nombre)
    viejo = open(destino, encoding="utf-8").read() if os.path.exists(destino) else ""
    antes, nuevos = viejo.count("#EXTINF"), contenido.count("#EXTINF")

    if contenido == viejo:
        log("INFO", f"{nombre}: sin cambios ({antes})")
        return
    if antes and (nuevos == 0 or (had_warnings and nuevos < antes)):
        log("WARN", f"{nombre}: fallo parcial, se conserva anterior ({antes})")
        return
    if viejo:
        shutil.copy2(destino, destino + ".bak")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=LISTAS, delete=False) as tf:
        tf.write(contenido)
        tmp_name = tf.name
    os.replace(tmp_name, destino)
    log("OK", f"{nombre}: {antes} -> {nuevos}")


class ProxyListasHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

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

    def _base_peticion(self) -> str:
        """Los enlaces salen con la misma direccion por la que se pide la lista."""
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d+)?|\[[0-9a-fA-F:]+\](:\d+)?", host):
            return ACTIVE_BASE
        https = host.split(":")[0].endswith(".ts.net") or self.headers.get("X-Forwarded-Proto") == "https"
        return f"{'https' if https else 'http'}://{host}"

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def do_GET(self, head_only: bool = False):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = f"?{parsed.query}"

        # Listas .m3u8 (sin index.html ni ninguna otra pagina)
        nombre = path.lstrip("/")
        if nombre in NOMBRES_LISTAS:
            try:
                with open(os.path.join(LISTAS, nombre), "rb") as f:
                    cuerpo = f.read()
            except OSError:
                self._responder(503, b"Lista aun no generada\n", "text/plain", head_only)
                return
            cuerpo = cuerpo.replace(
                f"{ACTIVE_BASE}/ace/".encode(), f"{self._base_peticion()}/ace/".encode()
            )
            self._responder(200, cuerpo, "application/vnd.apple.mpegurl", head_only)
            return

        # Proxy hacia el motor AceStream
        if path.startswith(("/ace/", "/content/", "/hls/c/", "/hls/m/")) and ".." not in path:
            consulta = parsed.query
            if path == "/ace/manifest.m3u8" and TRANSCODE and "transcode_" not in consulta:
                consulta += "&transcode_audio=1"
            if path in ("/ace/manifest.m3u8", "/ace/getstream"):
                consulta = poner_pid(path, consulta)
            self._proxy(path + (f"?{consulta}" if consulta else ""), head_only)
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

    def _proxy(self, ruta: str, head_only: bool):
        # Las listas .m3u8 se piden al motor sin las cabeceras del reproductor (p. ej. Range)
        es_lista = ruta.split("?")[0].endswith(".m3u8")
        reenviar = () if es_lista else ("Range", "User-Agent")
        cabeceras = {h: self.headers[h] for h in reenviar if self.headers.get(h)}
        req = urllib.request.Request(ENGINE_ORIGIN + ruta, headers=cabeceras)
        try:
            r = urllib.request.urlopen(req, timeout=60)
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
                if "mpegurl" in tipo.lower() or ruta.split("?")[0].endswith(".m3u8"):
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
                    shutil.copyfileobj(r, self.wfile, 64 * 1024)
            except OSError:
                self.close_connection = True


TRANSCODE = os.environ.get("ACE_TRANSCODE", "1") != "0"


def poner_pid(path: str, consulta: str) -> str:
    """Un pid por emision para que el motor no pare una al abrir otra."""
    params = urllib.parse.parse_qs(consulta)
    if "pid" in params:
        return consulta
    if path.endswith(".m3u8"):
        # HLS: mismo pid por canal, asi las recargas y varios espectadores comparten sesion
        canal = (params.get("id") or params.get("infohash") or [""])[0].lower()
        pid = hashlib.sha1(canal.encode()).hexdigest()[:16]
    else:
        # getstream: cada conexion es independiente
        pid = uuid.uuid4().hex[:16]
    return f"{consulta}&pid={pid}"


def ruta_proxy(url: str, origen: str) -> str:
    """Convierte una URL del motor en una ruta relativa que pasa por este proxy."""
    p = urllib.parse.urlsplit(urllib.parse.urljoin(origen, url))
    if p.hostname not in ("127.0.0.1", "localhost", "0.0.0.0", ENGINE_HOST) and p.port != ENGINE_PORT:
        return url
    return p.path + (f"?{p.query}" if p.query else "")


def reescribir_hls(texto: str, origen: str) -> str:
    lineas = []
    for linea in texto.splitlines():
        linea = linea.strip()
        if linea.startswith("#"):
            linea = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{ruta_proxy(m.group(1), origen)}"', linea)
        elif linea:
            linea = ruta_proxy(linea, origen)
        lineas.append(linea)
    return "\n".join(lineas) + "\n"


NOMBRES_LISTAS = ("todos.m3u8", "ace.m3u8", "normales.m3u8", "eventos.m3u8")


def escanear(config_url: str, base: str, hls: bool) -> None:
    raw = http_get(config_url)
    if not raw:
        log("WARN", "No se pudo leer la configuracion; se conservan las listas anteriores")
        return
    cfg = json.loads(raw)
    ace, normales, eventos, todos, avisos = base_scan_collect(cfg, base, hls)
    for nombre, entradas in zip(NOMBRES_LISTAS, (todos, ace, normales, eventos)):
        guardar_atomico(nombre, build_m3u(entradas), avisos)


def main() -> None:
    ap = argparse.ArgumentParser(description="Listas .m3u8 + proxy AceStream")
    ap.add_argument("--foreground", action="store_true", help="no pasar a segundo plano")
    ap.add_argument("--interval", type=int, default=1800, help="segundos entre escaneos")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--base", default="", help="URL publica de los enlaces")
    ap.add_argument("--no-hls", action="store_true", help="usar getstream en vez de manifest.m3u8")
    args = ap.parse_args()

    daemonizar_si_hace_falta(args)

    cerrojo = open(lock_path(), "w")
    try:
        fcntl.flock(cerrojo, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("OK", "ace.py ya está en ejecución")
        return

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    ThreadingHTTPServer.request_queue_size = 128  # muchas peticiones a la vez
    try:
        servidor = ThreadingHTTPServer((HTTP_BIND, HTTP_PORT), ProxyListasHandler)
    except OSError as e:
        log("ERR", f"Puerto {HTTP_PORT} ocupado ({e}). Cierra aces.py u otro servidor")
        sys.exit(1)
    servidor.daemon_threads = True
    threading.Thread(target=servidor.serve_forever, daemon=True).start()

    base = asegurar_tailscale(args.base)
    arrancar_motor()
    for nombre in NOMBRES_LISTAS:
        log("OK", f"Local:     http://{ip_local()}:{HTTP_PORT}/{nombre}")
        log("OK", f"Tailscale: {base}/{nombre}")

    while not STOP:
        try:
            escanear(args.config, base, not args.no_hls)
        except Exception as e:
            log("ERR", f"Escaneo fallido: {e}")
        limite = time.time() + max(60, args.interval)
        while not STOP and time.time() < limite:
            time.sleep(1)

    servidor.shutdown()
    servidor.server_close()


if __name__ == "__main__":
    main()
