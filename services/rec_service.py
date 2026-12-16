#!/usr/bin/env python3
"""Explorador de grabaciones de QSO (puerto 5021).
El hotspot guarda un .ambe por transmision en /tmp/dmr_rec (servicio dmr-rec). Este servicio las copia a ~/dmr_rec,
las decodifica con mbelib (~/mbelib/libmbe.so) para escucharlas, las pasa a MP3 y las envia con la cuenta Gmail de mail_service."""
import array, ctypes, json, os, re, shutil, subprocess, threading, time, urllib.request, wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from flask import Flask, jsonify, request, send_file
import mail_service as ms

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~")
LOCAL = os.environ.get("REC_DIR", os.path.join(HOME, "dmr_rec"))
AMBE, WAV, MP3 = (os.path.join(LOCAL, d) for d in ("ambe", "wav", "mp3"))
ZIPD = os.path.join(LOCAL, "zip")
FAVS, BORR, IDS = (os.path.join(LOCAL, n) for n in ("favs.json", "borrados.json", "ids.json"))
REMOTO = "/tmp/dmr_rec"
SYNC_S, PURGA_DIAS, WAV_DIAS, MAX_MAIL = 120, 60, 3, 12 * 1024 * 1024
RE_F = re.compile(r"^(\d{8}T\d{6}Z)_(\d+)_(\d+)_ts([12])_(\d+)\.ambe$")
RE_MAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LOCK = threading.Lock()
app = Flask(__name__)
for _d in (AMBE, WAV, MP3, ZIPD):
    os.makedirs(_d, exist_ok=True)


@app.after_request
def cors(r):
    r.headers["Access-Control-Allow-Origin"] = "*"
    r.headers["Access-Control-Allow-Headers"] = "Content-Type"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return r


def leer_json(ruta, defecto):
    try:
        with open(ruta) as f:
            return json.load(f)
    except Exception:
        return defecto


def guardar_json(ruta, datos):
    tmp = ruta + ".tmp"
    with open(tmp, "w") as f:
        json.dump(datos, f)
    os.replace(tmp, ruta)


IDMAP = leer_json(IDS, {})


def valido(f):
    return bool(RE_F.match(str(f))) and os.path.exists(os.path.join(AMBE, f))


def ts_de(m):
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


# ---------- hotspot ----------
def hotspot():
    try:
        h = leer_json(os.path.join(BASE, "hotspots.json"), {})["hotspots"][0]
        return h.get("user") or "pi-star", h["ip"]
    except Exception:
        return "pi-star", ""


def sincronizar():
    u, ip = hotspot()
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "%s@%s" % (u, ip),
                        "systemctl is-active dmr-rec; ls -1 %s 2>/dev/null" % REMOTO],
                       capture_output=True, text=True, timeout=25)
    lineas = r.stdout.split()
    if not lineas:
        raise RuntimeError((r.stderr or "sin respuesta del hotspot").strip()[:150])
    activo, remotos = lineas[0], [x for x in lineas[1:] if RE_F.match(x)]
    borr = set(leer_json(BORR, []))
    nuevos = [x for x in remotos if x not in borr and not os.path.exists(os.path.join(AMBE, x))]
    copiados = 0
    for i in range(0, len(nuevos), 40):
        lote = nuevos[i:i + 40]
        subprocess.run(["scp", "-q", "-p"] + ["%s@%s:%s/%s" % (u, ip, REMOTO, x) for x in lote] + [AMBE + "/"],
                       capture_output=True, timeout=180)
        for x in lote:
            p = os.path.join(AMBE, x)
            if os.path.exists(p):
                if os.path.getsize(p) % 33:
                    os.remove(p)
                else:
                    copiados += 1
    return {"activo": activo, "en_hotspot": len(remotos), "nuevos": copiados}


def borrar_local(f):
    base = f[:-5]
    for p in (os.path.join(AMBE, f), os.path.join(WAV, base + ".wav"), os.path.join(MP3, base + ".mp3")):
        if os.path.exists(p):
            os.remove(p)


def purgar():
    favs, ahora = set(leer_json(FAVS, [])), time.time()
    for f in os.listdir(AMBE):
        m = RE_F.match(f)
        if m and f not in favs and ahora - ts_de(m) > PURGA_DIAS * 86400:
            borrar_local(f)
    for f in os.listdir(WAV):
        p = os.path.join(WAV, f)
        if ahora - os.path.getmtime(p) > WAV_DIAS * 86400:
            os.remove(p)


def respaldar_meses():
    """Un .zip por mes (solo .ambe) en ZIPD, para los meses hasta (actual - 2). No borra nada."""
    try:
        import zipfile
        n = datetime.now(timezone.utc)
        y, m = n.year, n.month - 2
        if m < 1:
            m, y = m + 12, y - 1
        limite = "%04d%02d" % (y, m)
        meses = {}
        for f in os.listdir(AMBE):
            mm = RE_F.match(f)
            if mm and mm.group(1)[:6] <= limite:
                meses.setdefault(mm.group(1)[:6], []).append(f)
        for mes, archivos in sorted(meses.items()):
            destino = os.path.join(ZIPD, "%s-%s.zip" % (mes[:4], mes[4:]))
            if os.path.exists(destino):
                continue
            tmp = destino + ".tmp"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                for f in sorted(archivos):
                    z.write(os.path.join(AMBE, f), f)
            with zipfile.ZipFile(tmp) as z:
                if z.testzip() is not None:
                    os.remove(tmp)
                    print("rec: respaldo %s fallo la verificacion" % mes, flush=True)
                    continue
            os.replace(tmp, destino)
            print("rec: respaldo mensual %s (%d grabaciones)" % (destino, len(archivos)), flush=True)
    except Exception as e:
        print("rec: respaldo mensual fallo: %s" % e, flush=True)


def bucle():
    time.sleep(10)
    while True:
        try:
            sincronizar()
            purgar()
            respaldar_meses()
        except Exception as e:
            print("rec: sincronizacion fallo: %s" % e, flush=True)
        time.sleep(SYNC_S)


# ---------- indicativo a partir del DMR ID ----------
def clave_id(src):
    return src[:7] if len(src) == 9 else src


def resolver(ids):
    falta = list(dict.fromkeys(clave_id(i) for i in ids if clave_id(i) not in IDMAP))[:10]

    def uno(i):
        try:
            with urllib.request.urlopen("http://127.0.0.1:5012/api/radioid?q=%s" % i, timeout=8) as r:
                d = json.loads(r.read().decode())
            return i, (d.get("callsign") or "") if d.get("found") else ""
        except Exception:
            return i, None
    if falta:
        with ThreadPoolExecutor(5) as ex:
            for i, c in ex.map(uno, falta):
                if c is not None:
                    IDMAP[i] = c
        guardar_json(IDS, IDMAP)


# ---------- decodificacion AMBE+2 (mbelib), igual que ambe2mp3.py ----------
A = [0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 60, 64, 68, 1, 5, 9, 13, 17, 21]
B = [25, 29, 33, 37, 41, 45, 49, 53, 57, 61, 65, 69, 2, 6, 10, 14, 18, 22, 26, 30, 34, 38, 42]
C = [46, 50, 54, 58, 62, 66, 70, 3, 7, 11, 15, 19, 23, 27, 31, 35, 39, 43, 47, 51, 55, 59, 63, 67, 71]
_LIB = None


def cargar_lib():
    global _LIB
    if _LIB:
        return _LIB
    for r in (os.environ.get("MBELIB"), os.path.join(LOCAL, "libmbe.so"), HOME + "/mbelib/libmbe.so", HOME + "/mbelib/build/libmbe.so", BASE + "/libmbe.so"):
        if r and os.path.exists(r):
            lib = ctypes.CDLL(r)
            lib.mbe_initMbeParms.argtypes = [ctypes.c_void_p] * 3
            lib.mbe_processAmbe3600x2450Frame.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p,
                                                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                          ctypes.c_void_p, ctypes.c_int]
            _LIB = lib
            return lib
    raise RuntimeError("no encuentro libmbe.so (compila mbelib en ~/mbelib)")


class Decodificador:
    def __init__(self, lib):
        self.lib = lib
        self.cur, self.prev, self.enh = (ctypes.create_string_buffer(8192) for _ in range(3))
        lib.mbe_initMbeParms(self.cur, self.prev, self.enh)

    def trama(self, filas):
        fr = (ctypes.c_char * 96).from_buffer_copy(bytes(filas))
        out = (ctypes.c_short * 160)()
        e1, e2 = ctypes.c_int(0), ctypes.c_int(0)
        txt, d = ctypes.create_string_buffer(64), ctypes.create_string_buffer(49)
        self.lib.mbe_processAmbe3600x2450Frame(out, ctypes.byref(e1), ctypes.byref(e2), txt, fr, d,
                                               self.cur, self.prev, self.enh, 3)
        return list(out), e1.value, e2.value


def tramas(rafaga):
    t = [(rafaga[i >> 3] >> (7 - (i & 7))) & 1 for i in range(264)]
    return [t[0:72], t[72:108] + t[156:192], t[192:264]]


def filas(f, oa, ob):
    r = [[0] * 24 for _ in range(4)]
    for i in range(24):
        r[0][23 - i if oa == 0 else i] = f[A[i]]
    for i in range(23):
        r[1][22 - i if ob == 0 else i] = f[B[i]]
    for i in range(25):
        if i < 11:
            r[2][10 - i if ob == 0 else i] = f[C[i]]
        else:
            r[3][13 - (i - 11) if ob == 0 else (i - 11)] = f[C[i]]
    return [x for fila in r for x in fila]


def decodificar(lib, rafagas, oa, ob):
    dec, pcm, e2s, n = Decodificador(lib), array.array("h"), 0, 0
    for rf in rafagas:
        for f in tramas(rf):
            m, e1, e2 = dec.trama(filas(f, oa, ob))
            pcm.extend(m)
            e2s += e2
            n += 1
    return pcm, e2s / max(n, 1)


def asegurar_wav(f):
    wav = os.path.join(WAV, f[:-5] + ".wav")
    if os.path.exists(wav):
        return wav
    with LOCK:
        if os.path.exists(wav):
            return wav
        datos = open(os.path.join(AMBE, f), "rb").read()
        rafagas = [datos[i:i + 33] for i in range(0, len(datos) - 32, 33)]
        if not rafagas:
            raise ValueError("archivo vacío")
        lib = cargar_lib()
        mejor = None
        for oa in (0, 1):
            for ob in (0, 1):
                e = decodificar(lib, rafagas[:40], oa, ob)[1]
                if mejor is None or e < mejor[0]:
                    mejor = (e, oa, ob)
        pcm, _ = decodificar(lib, rafagas, mejor[1], mejor[2])
        pico = max((abs(x) for x in pcm), default=0)
        if pico > 0:
            g = 28000.0 / pico
            pcm = array.array("h", (int(max(-32768, min(32767, x * g))) for x in pcm))
        tmp = wav + ".tmp"
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(pcm.tobytes())
        os.replace(tmp, wav)
    return wav


def asegurar_mp3(f):
    out = os.path.join(MP3, f[:-5] + ".mp3")
    if os.path.exists(out):
        return out
    wav = asegurar_wav(f)
    if not shutil.which("ffmpeg"):
        raise RuntimeError("falta ffmpeg (sudo apt install ffmpeg)")
    tmp = out + ".tmp.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", wav, "-ar", "16000", "-ac", "1",
                    "-codec:a", "libmp3lame", "-b:a", "32k", tmp], check=True, timeout=90)
    os.replace(tmp, out)
    return out


# ---------- API ----------
@app.route("/api/rec/list")
def api_list():
    q = re.sub(r"[^A-Za-z0-9]", "", request.args.get("q", "")).upper()
    favs, items = set(leer_json(FAVS, [])), []
    for f in os.listdir(AMBE):
        m = RE_F.match(f)
        if m:
            items.append({"f": f, "ts": ts_de(m), "src": m.group(2), "tg": m.group(3), "slot": int(m.group(4)),
                          "dur": round(int(m.group(5)) * 0.06, 1), "fav": f in favs,
                          "mp3": os.path.exists(os.path.join(MP3, f[:-5] + ".mp3"))})
    def num(k):
        try:
            return float(request.args.get(k, ""))
        except ValueError:
            return None
    t0, t1, dmin, dmax = num("t0"), num("t1"), num("dmin"), num("dmax")
    if request.args.get("fav") == "1":
        items = [x for x in items if x["fav"]]
    if t0 is not None:
        items = [x for x in items if x["ts"] >= t0]
    if t1 is not None:
        items = [x for x in items if x["ts"] <= t1]
    if dmin is not None:
        items = [x for x in items if x["dur"] >= dmin]
    if dmax is not None:
        items = [x for x in items if x["dur"] <= dmax]
    items.sort(key=lambda x: -x["ts"])
    resolver([x["src"] for x in items])
    for x in items:
        x["call"] = IDMAP.get(clave_id(x["src"]), "")
    pend = len({clave_id(x["src"]) for x in items if clave_id(x["src"]) not in IDMAP})
    if q:
        items = [x for x in items if q in x["call"] or q in x["src"] or q == x["tg"]]
    claves = {"fecha": lambda x: x["ts"], "indicativo": lambda x: x["call"] or "~" + x["src"],
              "tg": lambda x: int(x["tg"]), "duracion": lambda x: x["dur"]}
    items.sort(key=claves.get(request.args.get("orden", "fecha"), claves["fecha"]),
               reverse=request.args.get("dir", "desc") != "asc")
    return jsonify({"items": items[:200], "total": len(items), "pendientes": pend})


@app.route("/api/rec/sync", methods=["POST"])
def api_sync():
    try:
        return jsonify(sincronizar())
    except Exception as e:
        return jsonify({"error": str(e)}), 502


@app.route("/api/rec/audio/<f>")
def api_audio(f):
    if not valido(f):
        return jsonify({"error": "no existe"}), 404
    try:
        return send_file(asegurar_wav(f), mimetype="audio/wav", conditional=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/rec/mp3/<f>")
def api_mp3(f):
    if not valido(f):
        return jsonify({"error": "no existe"}), 404
    try:
        return send_file(asegurar_mp3(f), mimetype="audio/mpeg", as_attachment=True, download_name=f[:-5] + ".mp3")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/rec/fav", methods=["POST"])
def api_fav():
    b = request.get_json(silent=True) or {}
    f = str(b.get("f", ""))
    if not valido(f):
        return jsonify({"error": "no existe"}), 404
    favs = set(leer_json(FAVS, []))
    if b.get("fav"):
        favs.add(f)
    else:
        favs.discard(f)
    guardar_json(FAVS, sorted(favs))
    return jsonify({"ok": True, "fav": f in favs})


@app.route("/api/rec/delete", methods=["POST"])
def api_delete():
    f = str((request.get_json(silent=True) or {}).get("f", ""))
    if not valido(f):
        return jsonify({"error": "no existe"}), 404
    borrar_local(f)
    guardar_json(BORR, sorted(set(leer_json(BORR, [])) | {f}))
    guardar_json(FAVS, sorted(set(leer_json(FAVS, [])) - {f}))
    return jsonify({"ok": True})


@app.route("/api/rec/send", methods=["POST"])
def api_send():
    b = request.get_json(silent=True) or {}
    f, to = str(b.get("f", "")), str(b.get("to", "")).strip()
    if not valido(f):
        return jsonify({"error": "grabación inválida"}), 400
    if not RE_MAIL.match(to) or len(to) > 120:
        return jsonify({"error": "correo de destino inválido"}), 400
    cfg = ms.leer_cfg()
    if not (cfg.get("address") and cfg.get("app_password")):
        return jsonify({"error": "Gmail sin configurar (Configuración → Gmail)"}), 400
    if ms.enviados_hoy() >= ms.DAILY_LIMIT:
        return jsonify({"error": "límite diario de correos alcanzado"}), 429
    try:
        mp3 = asegurar_mp3(f)
        if os.path.getsize(mp3) > MAX_MAIL:
            return jsonify({"error": "el MP3 es demasiado pesado para enviarlo por correo"}), 413
        m = RE_F.match(f)
        fecha = datetime.fromtimestamp(ts_de(m), timezone.utc).strftime("%d-%m-%Y %H:%M")
        op = cfg.get("op_call") or "radioaficionado"
        msg = EmailMessage()
        msg["From"] = formataddr((cfg.get("from_name") or op, cfg["address"]))
        msg["To"] = to
        msg["Subject"] = "Grabación de QSO del %s UTC - TG %s" % (fecha, m.group(3))
        msg.set_content("Hola,\n\nAdjunto la grabación del QSO del %s UTC (TG %s, %.1f s).\n\n73, %s"
                        % (fecha, m.group(3), int(m.group(5)) * 0.06, op))
        with open(mp3, "rb") as fh:
            msg.add_attachment(fh.read(), maintype="audio", subtype="mpeg", filename=f[:-5] + ".mp3")
        ms._enviar(msg, cfg)
    except Exception as e:
        return jsonify({"error": ms._err_texto(e)}), 502
    ms.sumar_envio()
    return jsonify({"ok": True})


# ---------- escucha en vivo ----------
# El hotspot (dmr_rec.py) reenvia cada paquete de voz AMBE al instante por 127.0.0.1:5031; aqui se leen por SSH
# (solo mientras alguien escucha), se decodifican con mbelib y se entregan al navegador como audio PCM por SSE.
import base64, queue, select, shlex, sys
from flask import Response

LIVE_PORT = 5031
REG = 45
_ORDEN = None
_RELAY = "python3 -c " + shlex.quote(
    "import socket, os, select\n"
    "s = socket.create_connection(('127.0.0.1', %d), 5)\n"
    "while True:\n"
    "    r = select.select([s, 0], [], [])[0]\n"
    "    if 0 in r and not os.read(0, 4096):\n"
    "        break\n"
    "    if s in r:\n"
    "        d = s.recv(4096)\n"
    "        if not d:\n"
    "            break\n"
    "        os.write(1, d)\n" % LIVE_PORT)


def _mejor_orden(lib, rafagas):
    mejor = None
    for oa in (0, 1):
        for ob in (0, 1):
            e = decodificar(lib, rafagas, oa, ob)[1]
            if mejor is None or e < mejor[0]:
                mejor = (e, oa, ob)
    return mejor[1], mejor[2]


def _orden_vivo(lib):
    """Orden de bits que usa tu hotspot, calculado con las grabaciones recientes (si no hay, se detecta por transmision)."""
    global _ORDEN
    if _ORDEN:
        return _ORDEN
    try:
        fs = sorted((f for f in os.listdir(AMBE) if RE_F.match(f) and int(RE_F.match(f).group(5)) >= 40), reverse=True)[:3]
    except OSError:
        fs = []
    if not fs:
        return None
    acum = {}
    for f in fs:
        with open(os.path.join(AMBE, f), "rb") as fh:
            datos = fh.read()
        raf = [datos[i:i + 33] for i in range(0, len(datos) - 32, 33)][:40]
        for oa in (0, 1):
            for ob in (0, 1):
                acum[(oa, ob)] = acum.get((oa, ob), 0) + decodificar(lib, raf, oa, ob)[1]
    _ORDEN = min(acum, key=acum.get)
    return _ORDEN


class _Flujo:
    def __init__(self, key, slot, src, dst):
        self.key, self.slot, self.src, self.dst = key, slot, src, dst
        self.ult, self.dec, self.orden, self.buf, self.pico = time.time(), None, None, [], 0.0

    def _iniciar(self, lib, orden):
        self.orden, self.dec = orden, Decodificador(lib)

    def _pcm(self, datos):
        oa, ob = self.orden
        pcm = array.array("h")
        for f in tramas(datos):
            pcm.extend(self.dec.trama(filas(f, oa, ob))[0])
        self.pico = max(max((abs(x) for x in pcm), default=0), self.pico * 0.995, 1500.0)
        g = min(12.0, 26000.0 / self.pico)
        out = array.array("h", (int(max(-32768, min(32767, x * g))) for x in pcm))
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()

    def voz(self, lib, datos):
        """Devuelve la lista de bloques PCM (bytes, 8 kHz mono 16 bit) listos para enviar."""
        self.ult = time.time()
        if self.dec is None:
            orden = _orden_vivo(lib)
            if orden:
                self._iniciar(lib, orden)
            else:                      # sin grabaciones de referencia: se detecta con los primeros 10 paquetes
                self.buf.append(datos)
                if len(self.buf) < 10:
                    return []
                self._iniciar(lib, _mejor_orden(lib, self.buf))
                pend, self.buf = self.buf, []
                return [self._pcm(x) for x in pend]
        return [self._pcm(datos)]


class _Vivo:
    def __init__(self):
        self.lock, self.subs, self.parar, self.hilo = threading.Lock(), [], threading.Event(), None
        self.conectado, self.error = False, ""

    def msg_estado(self):
        return {"t": "estado", "conectado": self.conectado, "error": self.error, "oyentes": len(self.subs)}

    def _pub(self, m):
        for q in list(self.subs):
            try:
                q.put_nowait(m)
            except queue.Full:
                pass

    def _estado(self, conectado, error=""):
        if (conectado, error) != (self.conectado, self.error):
            self.conectado, self.error = conectado, error
            self._pub(self.msg_estado())

    def suscribir(self):
        q = queue.Queue(300)
        with self.lock:
            self.subs.append(q)
            if self.hilo is None or not self.hilo.is_alive() or self.parar.is_set():
                self.parar = threading.Event()
                self.hilo = threading.Thread(target=self._bucle, args=(self.parar,), daemon=True)
                self.hilo.start()
        return q

    def desuscribir(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)
            if not self.subs:
                self.parar.set()

    def _bucle(self, parar):
        espera = 2
        while not parar.is_set():
            try:
                self._sesion(parar)
                espera = 2
            except Exception as e:
                self._estado(False, str(e)[:200])
            if parar.wait(espera):
                break
            espera = min(espera * 2, 15)
        self._estado(False, "")

    def _resolver(self, src):
        resolver([str(src)])
        c = IDMAP.get(clave_id(str(src)), "")
        if c:
            self._pub({"t": "call", "call": c})

    def _sesion(self, parar):
        lib = cargar_lib()
        _orden_vivo(lib)
        u, ip = hotspot()
        p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=10",
                              "-o", "ServerAliveCountMax=3", "%s@%s" % (u, ip), _RELAY],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        fd, buf, fl, hola = p.stdout.fileno(), b"", None, False
        try:
            while not parar.is_set():
                r = select.select([fd], [], [], 1.0)[0]
                if not r:
                    if fl and time.time() - fl.ult > 3:
                        self._pub({"t": "fin"})
                        fl = None
                    continue
                d = os.read(fd, 4096)
                if not d:
                    break
                buf += d
                while len(buf) >= REG:
                    reg, buf = buf[:REG], buf[REG:]
                    tipo, slot = reg[:1], reg[1]
                    src, dst = int.from_bytes(reg[2:5], "big"), int.from_bytes(reg[5:8], "big")
                    key = (reg[8:12], slot)
                    if tipo == b"H":
                        hola = True
                        self._estado(True, "")
                    elif tipo == b"V":
                        if fl is None or (fl.key != key and time.time() - fl.ult > 1.5):
                            if fl:
                                self._pub({"t": "fin"})
                            fl = _Flujo(key, slot, src, dst)
                            self._pub({"t": "ini", "src": src, "dst": dst, "slot": slot,
                                       "call": IDMAP.get(clave_id(str(src)), "")})
                            threading.Thread(target=self._resolver, args=(src,), daemon=True).start()
                        if fl.key == key:
                            for pcm in fl.voz(lib, reg[12:45]):
                                self._pub({"t": "a", "p": base64.b64encode(pcm).decode()})
                    elif tipo == b"E" and fl and fl.key == key:
                        self._pub({"t": "fin"})
                        fl = None
        finally:
            if fl:
                self._pub({"t": "fin"})
            for fn in (p.stdin.close, p.terminate):
                try:
                    fn()
                except Exception:
                    pass
            try:
                p.wait(3)
            except Exception:
                p.kill()
        if not parar.is_set():
            err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
            ult = (err.splitlines() or [""])[-1][:120]
            if "refused" in err.lower():
                raise RuntimeError("el grabador del hotspot no tiene el modo en vivo: actualiza dmr_rec.py en el hotspot")
            raise RuntimeError(("sin conexión con el hotspot: " + ult) if not hola else "se cortó la conexión con el hotspot, reintentando")


VIVO = _Vivo()


@app.route("/api/rec/live/stream")
def api_live_stream():
    q = VIVO.suscribir()

    def gen():
        try:
            yield "retry: 3000\n\n"
            yield "data: %s\n\n" % json.dumps(VIVO.msg_estado())
            while True:
                try:
                    m = q.get(timeout=10)
                except queue.Empty:
                    yield ": ka\n\n"
                    continue
                yield "data: %s\n\n" % json.dumps(m)
        finally:
            VIVO.desuscribir(q)
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/rec/live/estado")
def api_live_estado():
    return jsonify(VIVO.msg_estado())


_PAGINA_VIVO = r"""<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Escucha en vivo</title>
<style>body{font-family:system-ui,sans-serif;background:#0b0f1a;color:#dfe6f5;margin:0;padding:24px;max-width:520px}
button{font-size:18px;padding:10px 18px;border-radius:8px;border:0;background:#2b6cff;color:#fff;cursor:pointer}button.on{background:#c0392b}
#info{margin:18px 0;padding:14px;border-radius:10px;background:#141b2e;font-size:20px;min-height:28px}
.p{color:#8a97b5;font-size:14px}label{display:block;margin:12px 0}</style>
<h2>🔊 Escucha en vivo (prueba)</h2>
<button id="b">Escuchar</button> <span id="est" class="p">apagado</span>
<div id="info">—</div>
<label>Volumen <input id="v" type="range" min="0" max="1.5" step="0.05" value="1"></label>
<label>Colchón de audio <select id="j"><option value="0.2">0,2 s (menos retardo)</option><option value="0.35" selected>0,35 s</option><option value="0.6">0,6 s (más estable)</option></select></label>
<script>
var ctx=null,gn=null,es=null,t=0,b=document.getElementById('b'),est=document.getElementById('est'),info=document.getElementById('info');
function pcm(s){var x=atob(s),n=x.length>>1,f=new Float32Array(n);for(var i=0;i<n;i++){var v=x.charCodeAt(2*i)|(x.charCodeAt(2*i+1)<<8);if(v&32768)v-=65536;f[i]=v/32768;}return f;}
function play(f){var bf=ctx.createBuffer(1,f.length,8000);bf.copyToChannel(f,0);var s=ctx.createBufferSource();s.buffer=bf;s.connect(gn);var n=ctx.currentTime;if(t<n+0.02)t=n+parseFloat(document.getElementById('j').value);s.start(t);t+=bf.duration;}
document.getElementById('v').oninput=function(){if(gn)gn.gain.value=parseFloat(this.value);};
b.onclick=function(){
 if(es){es.close();es=null;b.textContent='Escuchar';b.className='';est.textContent='apagado';info.textContent='—';return;}
 ctx=ctx||new (window.AudioContext||window.webkitAudioContext)();ctx.resume();
 gn=gn||ctx.createGain();gn.gain.value=parseFloat(document.getElementById('v').value);gn.connect(ctx.destination);
 es=new EventSource('/api/rec/live/stream');b.textContent='Detener';b.className='on';est.textContent='conectando…';
 es.onmessage=function(e){var m=JSON.parse(e.data);
  if(m.t==='a')play(pcm(m.p));
  else if(m.t==='ini'){t=0;info.textContent='🔴 '+(m.call||m.src)+'  →  TG '+m.dst+'  (TS'+m.slot+')';}
  else if(m.t==='call'){info.textContent=info.textContent.replace(/🔴 \S+/,'🔴 '+m.call);}
  else if(m.t==='fin'){info.textContent='En espera';t=0;}
  else if(m.t==='estado'){est.textContent=m.error?('⚠ '+m.error):(m.conectado?'conectado al hotspot':'conectando…');if(m.conectado&&!m.error)info.textContent='En espera';}
 };
};
</script></html>"""


@app.route("/live")
def pagina_vivo():
    return Response(_PAGINA_VIVO, mimetype="text/html")


# ---------- instalacion del grabador (hotspot, decodificador, ffmpeg) ----------
import sys as _sys


def _dir_setup(nombre):
    for d in (os.path.join(os.path.dirname(os.path.abspath(__file__)), nombre),
              os.path.join(BASE, "services", nombre),
              os.path.join(getattr(_sys, "_MEIPASS", "") or "", "services", nombre)):
        if os.path.isdir(d):
            return d
    return None


def _ssh(cmd, t=60):
    u, ip = hotspot()
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "%s@%s" % (u, ip), cmd],
                          capture_output=True, text=True, timeout=t)


def _lib_info():
    for r in (os.environ.get("MBELIB"), os.path.join(LOCAL, "libmbe.so"), HOME + "/mbelib/libmbe.so",
              HOME + "/mbelib/build/libmbe.so", BASE + "/libmbe.so"):
        if r and os.path.exists(r):
            try:
                ctypes.CDLL(r)
                return r, None
            except OSError as e:
                return r, str(e)[:150]
    return None, None


def _compilador():
    return next((c for c in ("gcc", "cc", "clang") if shutil.which(c)), None)


@app.route("/api/rec/setup/status")
def api_setup_status():
    u, ip = hotspot()
    hs = {"host": "%s@%s" % (u, ip), "ssh": False}
    try:
        r = _ssh("echo A=$(systemctl is-active dmr-rec 2>&1); echo E=$(systemctl is-enabled dmr-rec 2>&1); "
                 "p=$(systemctl cat dmr-rec 2>/dev/null | grep '^ExecStart=' | awk '{print $NF}'); [ -n \"$p\" ] && [ -f \"$p\" ] && echo S=SI || echo S=NO; echo N=$(ls -1 /tmp/dmr_rec 2>/dev/null | wc -l)", 15)
        kv = dict(l.split("=", 1) for l in r.stdout.split() if "=" in l)
        if kv:
            hs.update(ssh=True, activo=kv.get("A", ""), habilitado=kv.get("E", ""), script=kv.get("S") == "SI",
                      grabaciones=int(kv["N"]) if kv.get("N", "").isdigit() else 0)
        else:
            hs["error"] = (r.stderr or "sin respuesta").strip()[:150]
    except Exception as e:
        hs["error"] = str(e)[:150]
    ruta, err = _lib_info()
    return jsonify({"hotspot": hs, "archivos": bool(_dir_setup("rec_hotspot")),
                    "decodificador": {"ok": bool(ruta) and not err, "ruta": ruta, "error": err,
                                      "compilador": _compilador(), "fuente": bool(_dir_setup("rec_mbelib")),
                                      "plataforma": _sys.platform},
                    "ffmpeg": bool(shutil.which("ffmpeg"))})


@app.route("/api/rec/setup/hotspot", methods=["POST"])
def api_setup_hotspot():
    accion = str((request.get_json(silent=True) or {}).get("accion", ""))
    u, ip = hotspot()
    destino = "%s@%s" % (u, ip)
    RW = "ro=0; findmnt -no OPTIONS / | tr ',' '\\n' | grep -qx ro && ro=1; [ $ro = 1 ] && sudo mount -o remount,rw /; "
    RO = "; rc=$?; [ $ro = 1 ] && sudo mount -o remount,ro /; echo ACTIVO=$(systemctl is-active dmr-rec); exit $rc"
    try:
        if accion == "instalar":
            d = _dir_setup("rec_hotspot")
            if not d or not all(os.path.exists(os.path.join(d, f)) for f in ("dmr_rec.py", "dmr-rec.service")):
                return jsonify({"error": "faltan los archivos del grabador en este programa"}), 500
            r = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                                os.path.join(d, "dmr_rec.py"), os.path.join(d, "dmr-rec.service"), destino + ":/tmp/"],
                               capture_output=True, text=True, timeout=60)
            if r.returncode:
                return jsonify({"error": "no se pudo copiar al hotspot por SSH: " + (r.stderr or "sin respuesta").strip()[:150]}), 502
            cmd = (RW + "( set -e; sudo install -m 755 /tmp/dmr_rec.py /usr/local/sbin/dmr_rec.py; "
                   "sudo install -m 644 /tmp/dmr-rec.service /etc/systemd/system/dmr-rec.service; "
                   "sudo systemctl daemon-reload; sudo systemctl enable --now dmr-rec; sleep 2 ); "
                   "rm -f /tmp/dmr_rec.py /tmp/dmr-rec.service" + RO)
        elif accion == "quitar":
            cmd = (RW + "( set -e; sudo systemctl disable --now dmr-rec; "
                   "p=$(systemctl cat dmr-rec | grep '^ExecStart=' | awk '{print $NF}'); sudo rm -f /etc/systemd/system/dmr-rec.service /usr/local/sbin/dmr_rec.py; case \"$p\" in */dmr_rec.py) sudo rm -f \"$p\";; esac; "
                   "sudo systemctl daemon-reload ); rm -rf /tmp/dmr_rec" + RO)
        else:
            return jsonify({"error": "accion invalida"}), 400
        r = _ssh(cmd, 120)
    except Exception as e:
        return jsonify({"error": str(e)[:200]}), 502
    salida = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
    return jsonify({"ok": r.returncode == 0, "accion": accion, "salida": salida})


@app.route("/api/rec/setup/decodificador", methods=["POST"])
def api_setup_decoder():
    global _LIB
    if _sys.platform.startswith("win"):
        return jsonify({"error": "En Windows el decodificador no se puede preparar automaticamente (no hay compilador). "
                                 "Las grabaciones se pueden usar desde Linux o macOS."}), 400
    src = _dir_setup("rec_mbelib")
    if not src:
        return jsonify({"error": "este programa no trae el codigo de mbelib"}), 500
    cc = _compilador()
    if not cc:
        return jsonify({"error": "falta un compilador de C. Linux: sudo apt install build-essential · macOS: xcode-select --install"}), 400
    import glob
    fuentes = sorted(f for f in glob.glob(os.path.join(src, "*.c")) if "test" not in os.path.basename(f).lower())
    out = os.path.join(LOCAL, "libmbe.so")
    tmp = out + ".tmp"
    try:
        r = subprocess.run([cc, "-shared", "-fPIC", "-O2", "-I", src, "-o", tmp] + fuentes + ["-lm"],
                           capture_output=True, text=True, timeout=180)
    except Exception as e:
        return jsonify({"error": str(e)[:200]}), 500
    if r.returncode:
        return jsonify({"error": "fallo la compilacion: " + (r.stderr or "")[-300:]}), 500
    os.replace(tmp, out)
    _LIB = None
    ruta, err = _lib_info()
    return jsonify({"ok": not err, "ruta": ruta, "error": err})



if __name__ == "__main__":
    threading.Thread(target=bucle, daemon=True).start()
    app.run(host="0.0.0.0", port=5021, threaded=True)
