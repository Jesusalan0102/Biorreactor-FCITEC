import customtkinter as ctk
import tkinter as tk
from tkinter import ttk
from PIL import Image
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
import serial
import serial.tools.list_ports
import functools
import queue
import threading
import time
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import sys
import pymysql
import bcrypt
from respaldo_local import RespaldoLocal
from esquema_bd import migrar_esquema
from control_limites import LimiteOnOff, ControlCalefactor, temperatura_valida, ph_valido
import json
import reporte_cultivo
from dotenv import load_dotenv

TZ_TIJUANA = ZoneInfo("America/Tijuana")
VERSION_APP = "2026-12-09 (prueba 24 h)"

def _carpeta_base():
    """Carpeta donde viven .env, parametros_proceso.json, isrgrootx1.pem y
    respaldo_bioreactor/. Con el ejecutable (PyInstaller) es la carpeta del
    .exe (en macOS, la que contiene la .app); en desarrollo, la del script."""
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        marca = ".app" + os.sep + "Contents" + os.sep + "MacOS"
        if marca in exe:
            return os.path.dirname(exe.split(".app" + os.sep + "Contents")[0] + ".app")
        return os.path.dirname(exe)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = _carpeta_base()


class _LogRotativo:
    """Sustituye stdout/stderr en el EJECUTABLE (--windowed no tiene consola, así que todo print()
    y todo traceback se perdía). Escribe en bioreactor.log junto al .exe, con hora en cada línea,
    y al pasar 'max_bytes' rota a .1 … .N (conserva toda una prueba larga sin llenar el disco)."""

    def __init__(self, ruta, max_bytes=20 * 1024 * 1024, copias=8):
        self.ruta, self.max_bytes, self.copias = ruta, max_bytes, copias
        self._lock = threading.Lock()
        self._inicio_linea = True
        self._f = None
        self._abrir()

    def _abrir(self):
        try:
            if os.path.exists(self.ruta) and os.path.getsize(self.ruta) >= self.max_bytes:
                for i in range(self.copias - 1, 0, -1):
                    if os.path.exists(f"{self.ruta}.{i}"):
                        os.replace(f"{self.ruta}.{i}", f"{self.ruta}.{i + 1}")
                os.replace(self.ruta, self.ruta + ".1")
        except OSError:
            pass
        self._f = open(self.ruta, "a", encoding="utf-8", errors="replace", buffering=1)
        self._n = self._f.tell()

    def write(self, texto):
        if not texto:
            return 0
        with self._lock:
            try:
                salida = []
                for parte in texto.splitlines(keepends=True):
                    if self._inicio_linea:
                        salida.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S "))
                    salida.append(parte)
                    self._inicio_linea = parte.endswith("\n")
                bloque = "".join(salida)
                self._f.write(bloque)
                self._n += len(bloque)
                if self._n >= self.max_bytes:
                    self._f.close()
                    self._abrir()
            except Exception:
                pass          # el registro nunca debe tumbar la app
        return len(texto)

    def flush(self):
        try:
            self._f.flush()
        except Exception:
            pass

    def isatty(self):
        return False


if getattr(sys, "frozen", False):
    try:
        sys.stdout = sys.stderr = _LogRotativo(os.path.join(BASE_DIR, "bioreactor.log"))
        print(f"=== Inicio de la aplicación · versión {VERSION_APP} ===")
    except Exception:
        pass
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)

# Configuración base de datos (Clever Cloud) - se cargan desde variables de
# entorno / archivo .env, NUNCA hardcodeadas en el código fuente.
DB_HOST = os.environ.get("DB_HOST", "")
DB_USER = os.environ.get("DB_USER", "")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
DB_NAME = os.environ.get("DB_NAME", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
CLAVE_MAESTRA = os.environ.get("CLAVE_MAESTRA", "")

if not all([DB_HOST, DB_USER, DB_PASSWORD, DB_NAME, CLAVE_MAESTRA]):
    print("[ADVERTENCIA] Faltan variables de entorno de base de datos o CLAVE_MAESTRA. "
          "Crea un archivo .env junto a este script (ver .env.example).")

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# --- Paleta unificada con el SCADA web (misma identidad visual) ---
COLOR_FONDO = "#0d1b2a"
COLOR_FONDO_GRAD = "#142d5a"
COLOR_PANEL = "#0f3460"
COLOR_TARJETA = "#16233a"
COLOR_AZUL = "#1A73E8"
COLOR_AZUL_HOVER = "#1557B0"
COLOR_AZUL_OSCURO = "#0D47A1"
COLOR_VERDE = "#2ECC71"
COLOR_VERDE_HOVER = "#27ae60"
COLOR_ROJO = "#E74C3C"
COLOR_ROJO_HOVER = "#c0392b"
COLOR_AMARILLO = "#F4B400"
COLOR_TEXTO = "#EAF2FB"
COLOR_TEXTO_SUAVE = "#9fc0e8"
FUENTE = "Segoe UI"

# --- Paleta "industrial" para el Dashboard de control (look de HMI/SCADA físico) ---
COLOR_ACERO = "#15181f"          # panel principal, como chasis metálico
COLOR_ACERO_CLARO = "#1f2430"    # paneles secundarios / tarjetas de instrumento
COLOR_ACERO_BORDE = "#3a4152"    # bordes tipo remache/metal
COLOR_AMARILLO_PELIGRO = "#FFC107"
COLOR_NEGRO_PELIGRO = "#111111"
COLOR_LED_ON = "#39FF14"         # verde neón encendido
COLOR_LED_OFF = "#454b58"        # gris apagado
COLOR_LED_ALERTA = "#FF3B30"
COLOR_LED_ALERTA_OFF = "#5a2a26"
COLOR_DIGITAL_FONDO = "#050705"
COLOR_DIGITAL_TEXTO = "#39FF14"
FUENTE_DIGITAL = "Consolas"


PARAMS_ARCHIVO = os.path.join(BASE_DIR, "parametros_proceso.json")
CULTIVO_ARCHIVO = os.path.join(BASE_DIR, "cultivo_actual.json")   # hitos del cultivo en curso (sobrevive a reinicios)
CARPETA_REPORTES = os.path.join(BASE_DIR, "reportes")             # aquí quedan los reportes .xlsx y .pdf

# (pestaña, grupo, etiqueta, unidad, ruta dentro de DashboardApp, mínimo, máximo, entero)
ESQUEMA_PARAMETROS = [
    ("Dosificación", "NaOH · bomba de pH", "Volumen por pulso", "mL", "ph_dosificacion.volumen_base_ml", 0.01, 20, False),
    ("Dosificación", "NaOH · bomba de pH", "Espera entre pulsos", "s", "ph_dosificacion.espera_entre_dosis_s", 1, 3600, False),
    ("Dosificación", "NaOH · bomba de pH", "Espera de feedback tras cada pulso", "s", "ph_dosificacion.espera_feedback_s", 1, 300, False),
    ("Dosificación", "NaOH · bomba de pH", "Pulsos seguidos para duplicar el volumen", "pulsos", "ph_dosificacion.dosis_para_duplicar", 1, 100, True),
    ("Dosificación", "NaOH · bomba de pH", "Volumen máximo por pulso (tope de la duplicación)", "mL", "ph_dosificacion.volumen_max_ml", 0.01, 50, False),
    ("Dosificación", "NaOH · bomba de pH", "Caudal de la bomba", "mL/s", "ph_dosificacion.flujo_bomba_ml_s", 0.001, 50, False),
    ("Dosificación", "IPTG · bomba de inducción", "Volumen por pulso", "mL", "iptg_dosificacion.volumen_pulso_ml", 0.01, 20, False),
    ("Dosificación", "IPTG · bomba de inducción", "Número de pulsos", "pulsos", "iptg_dosificacion.num_pulsos", 1, 20, True),
    ("Dosificación", "IPTG · bomba de inducción", "Espera de feedback tras cada pulso", "s", "iptg_dosificacion.espera_feedback_s", 1, 300, False),
    ("Dosificación", "IPTG · bomba de inducción", "Caudal de la bomba", "mL/s", "iptg_dosificacion.flujo_bomba_ml_s", 0.001, 50, False),
    ("Dosificación", "IPTG · bomba de inducción", "Volumen de cultivo (para la concentración)", "mL", "iptg_dosificacion.volumen_cultivo_ml", 10, 20000, False),
    ("Dosificación", "IPTG · bomba de inducción", "Concentración del stock de IPTG", "mM", "iptg_dosificacion.concentracion_stock_mM", 1, 5000, False),
    ("Dosificación", "Cosecha", "Volumen a cosechar", "mL", "cosecha_dosificacion.volumen_cultivo_ml", 10, 20000, False),
    ("Dosificación", "Cosecha", "Caudal de la bomba", "mL/s", "cosecha_dosificacion.flujo_bomba_ml_s", 0.001, 50, False),
    ("Dosificación", "OD · bomba de muestreo (relé 7)", "Muestreo automático (1 = sí, 0 = no)", "0/1", "od_bomba.activa", 0, 1, True),
    ("Dosificación", "OD · bomba de muestreo (relé 7)", "Cada cuántos segundos se muestrea", "s", "od_bomba.intervalo_s", 5, 3600, False),
    ("Dosificación", "OD · bomba de muestreo (relé 7)", "Duración de cada muestreo", "s", "od_bomba.duracion_s", 1, 600, False),
    ("Dosificación", "OD · bomba de muestreo (relé 7)", "Caudal de la bomba", "mL/s", "od_bomba.flujo_bomba_ml_s", 0.01, 200, False),
    ("Control", "Temperatura", "Mínimo (enciende el calefactor)", "°C", "rango_control.temperatura.min", 0, 60, False),
    ("Control", "Temperatura", "Máximo (alarma: apaga solo el calefactor)", "°C", "rango_control.temperatura.max", 0, 80, False),
    ("Control", "Temperatura", "Histéresis", "°C", "histeresis.temperatura", 0.05, 10, False),
    ("Control", "Temperatura", "Rearme de la alarma (se libera a máximo − este valor)", "°C", "alarma_cfg.temperatura_hist", 0.05, 10, False),
    ("Control", "Calefactor", "Modo (0 = ON/OFF con histéresis, 1 = PID digital)", "0/1", "pid_temp.activo", 0, 1, True),
    ("Control", "Calefactor", "PID: temperatura objetivo", "°C", "pid_temp.setpoint", 0, 60, False),
    ("Control", "Calefactor", "PID: Kp", "1/°C", "pid_temp.kp", 0, 100, False),
    ("Control", "Calefactor", "PID: Ki", "1/(°C·s)", "pid_temp.ki", 0, 10, False),
    ("Control", "Calefactor", "PID: Kd", "s/°C", "pid_temp.kd", 0, 1000, False),
    ("Control", "Calefactor", "PID: ventana de la salida (ciclo del relé)", "s", "pid_temp.ventana_s", 4, 300, False),
    ("Control", "pH", "Mínimo (dosifica NaOH si baja de aquí)", "pH", "rango_control.ph.min", 0, 14, False),
    ("Control", "pH", "Máximo (alarma: bloquea la bomba de NaOH)", "pH", "rango_control.ph.max", 0, 14, False),
    ("Control", "pH", "Histéresis", "pH", "histeresis.ph", 0.01, 3, False),
    ("Control", "pH", "Rearme de la alarma (se libera a máximo − este valor)", "pH", "alarma_cfg.ph_hist", 0.01, 3, False),
    ("Control", "OD600", "Umbral de inducción", "OD600", "rango_control.od600_induccion", 0.01, 20, False),
    ("Control", "OD600", "Umbral de cosecha", "OD600", "rango_control.od600_cosecha", 0.01, 20, False),
    ("Control", "OD600", "Lecturas consecutivas requeridas", "lecturas", "LECTURAS_CONSECUTIVAS_OD", 1, 100, True),
    ("Flujo", "Sensor de flujo (FL1)", "Pulsos por litro (factor K)", "pulsos/L", "flujo_cfg.pulsos_por_litro", 1, 1000000, False),
    ("Flujo", "Sensor de flujo (FL1)", "Caudal mínimo del sensor (etiqueta)", "L/min", "flujo_cfg.rango_min_lpm", 0.01, 10, False),
    ("Flujo", "Sensor de flujo (FL1)", "Pulsos para dar el sensor por validado", "pulsos", "flujo_cfg.min_pulsos_validacion", 5, 1000, True),
    ("Flujo", "Sensor de flujo (FL1)", "Tolerancia de la verificación", "%", "flujo_cfg.tolerancia_pct", 5, 90, False),
    ("Flujo", "Sensor de flujo (FL1)", "Pulsos esperados mínimos para verificar", "pulsos", "flujo_cfg.min_pulsos_verif", 1, 1000, True),
]

BOMBAS_DOSIFICACION = {2: ("NaOH (pH)", "ph_dosificacion", "bomba_ph"),
                       3: ("IPTG", "iptg_dosificacion", "bomba_iptg"),
                       4: ("Cosecha", "cosecha_dosificacion", "bomba_cosecha"),
                       7: ("OD", "od_bomba", "bomba_od")}


def _con_candado_bd(func):
    """Decorador: todo acceso a la conexión de BD compartida (self.db_conn) pasa por self.db_lock.
    Sin esto, el hilo serial, los hilos de BD y la ventana de calibración usaban la MISMA conexión a la
    vez y PyMySQL fallaba con 'Packet sequence number wrong' / 'read of closed file'."""
    @functools.wraps(func)
    def envuelto(self, *args, **kwargs):
        with self.db_lock:
            return func(self, *args, **kwargs)
    return envuelto


class ModalBase(ctk.CTkToplevel):
    """Base para reemplazar messagebox/simpledialog con algo que combine
    con el resto de la app (tarjeta oscura redondeada, sin chrome de Windows)."""
    def __init__(self, parent, titulo):
        super().__init__(parent)
        self.title("")
        self.configure(fg_color=COLOR_FONDO)
        self.overrideredirect(True)  # sin barra de título nativa de Windows
        self.attributes("-topmost", True)
        self.resizable(False, False)
        self.result = None

        self.card = ctk.CTkFrame(self, fg_color=COLOR_TARJETA, corner_radius=20,
                                  border_width=2, border_color=COLOR_AZUL)
        self.card.pack(padx=2, pady=2, fill="both", expand=True)

        ctk.CTkLabel(self.card, text=titulo, font=(FUENTE, 17, "bold"),
                     text_color=COLOR_TEXTO).pack(pady=(22, 4), padx=30)

        self.bind("<Escape>", lambda e: self._cerrar())

    def _centrar(self, ancho=380, alto=220):
        self.update_idletasks()
        parent = self.master
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        x = px + (pw - ancho) // 2
        y = py + (ph - alto) // 2
        self.geometry(f"{ancho}x{alto}+{x}+{y}")

    def _cerrar(self):
        self.grab_release()
        self.destroy()


class ModalMensaje(ModalBase):
    """Reemplaza messagebox.showinfo / showerror / showwarning."""
    COLORES = {"info": COLOR_AZUL, "exito": COLOR_VERDE, "error": COLOR_ROJO, "aviso": COLOR_AMARILLO}
    ICONOS = {"info": "ℹ", "exito": "✓", "error": "✕", "aviso": "⚠"}

    def __init__(self, parent, titulo, mensaje, tipo="info", bloquear=True):
        super().__init__(parent, "")
        color = self.COLORES.get(tipo, COLOR_AZUL)
        self.card.configure(border_color=color)

        ctk.CTkLabel(self.card, text=self.ICONOS.get(tipo, "ℹ"), font=(FUENTE, 30, "bold"),
                     text_color=color).pack(pady=(18, 0))
        ctk.CTkLabel(self.card, text=titulo, font=(FUENTE, 16, "bold"),
                     text_color=COLOR_TEXTO).pack(pady=(6, 4), padx=30)
        ctk.CTkLabel(self.card, text=mensaje, font=(FUENTE, 13), text_color=COLOR_TEXTO_SUAVE,
                     wraplength=320, justify="center").pack(pady=(0, 18), padx=30)
        ctk.CTkButton(self.card, text="Aceptar", fg_color=color, hover_color=color,
                      corner_radius=12, width=140, command=self._cerrar).pack(pady=(0, 22))

        self._centrar(380, 240)
        if bloquear:
            self.grab_set()
            self.wait_window()


class ModalConfirmar(ModalBase):
    """Reemplaza messagebox.askyesno."""
    def __init__(self, parent, titulo, mensaje):
        super().__init__(parent, "")
        self.card.configure(border_color=COLOR_ROJO)

        ctk.CTkLabel(self.card, text="⚠", font=(FUENTE, 30, "bold"),
                     text_color=COLOR_ROJO).pack(pady=(18, 0))
        ctk.CTkLabel(self.card, text=titulo, font=(FUENTE, 16, "bold"),
                     text_color=COLOR_TEXTO).pack(pady=(6, 4), padx=30)
        ctk.CTkLabel(self.card, text=mensaje, font=(FUENTE, 13), text_color=COLOR_TEXTO_SUAVE,
                     wraplength=320, justify="center").pack(pady=(0, 18), padx=30)

        botones = ctk.CTkFrame(self.card, fg_color="transparent")
        botones.pack(pady=(0, 22))
        ctk.CTkButton(botones, text="Cancelar", fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      corner_radius=12, width=110, command=self._no).pack(side="left", padx=8)
        ctk.CTkButton(botones, text="Confirmar", fg_color=COLOR_ROJO, hover_color=COLOR_ROJO_HOVER,
                      corner_radius=12, width=110, command=self._si).pack(side="left", padx=8)

        self._centrar(380, 260)
        self.grab_set()
        self.wait_window()

    def _si(self):
        self.result = True
        self._cerrar()

    def _no(self):
        self.result = False
        self._cerrar()


class ModalTexto(ModalBase):
    """Reemplaza simpledialog.askstring."""
    def __init__(self, parent, titulo, mensaje, show=None):
        super().__init__(parent, "")
        self.card.configure(border_color=COLOR_AZUL)

        ctk.CTkLabel(self.card, text=titulo, font=(FUENTE, 16, "bold"),
                     text_color=COLOR_TEXTO).pack(pady=(20, 4), padx=30)
        ctk.CTkLabel(self.card, text=mensaje, font=(FUENTE, 12), text_color=COLOR_TEXTO_SUAVE,
                     wraplength=320, justify="center").pack(pady=(0, 10), padx=30)

        self.entry = ctk.CTkEntry(self.card, width=280, height=42, corner_radius=12,
                                   fg_color=COLOR_FONDO, border_color=COLOR_AZUL,
                                   font=(FUENTE, 14), show=show or "")
        self.entry.pack(pady=(0, 18))
        self.entry.bind("<Return>", lambda e: self._ok())

        botones = ctk.CTkFrame(self.card, fg_color="transparent")
        botones.pack(pady=(0, 22))
        ctk.CTkButton(botones, text="Cancelar", fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      corner_radius=12, width=110, command=self._cancelar).pack(side="left", padx=8)
        ctk.CTkButton(botones, text="Aceptar", fg_color=COLOR_AZUL, hover_color=COLOR_AZUL_HOVER,
                      corner_radius=12, width=110, command=self._ok).pack(side="left", padx=8)

        self._centrar(380, 280)
        self.entry.focus()
        self.grab_set()
        self.wait_window()

    def _ok(self):
        self.result = self.entry.get()
        self._cerrar()

    def _cancelar(self):
        self.result = None
        self._cerrar()


def mostrar_info(parent, titulo, mensaje):
    ModalMensaje(parent, titulo, mensaje, tipo="info")


def mostrar_exito(parent, titulo, mensaje):
    ModalMensaje(parent, titulo, mensaje, tipo="exito")


def mostrar_error(parent, titulo, mensaje):
    ModalMensaje(parent, titulo, mensaje, tipo="error")


def mostrar_aviso(parent, titulo, mensaje):
    ModalMensaje(parent, titulo, mensaje, tipo="aviso")


def mostrar_aviso_sin_bloqueo(parent, titulo, mensaje):
    """Para avisos automáticos (equipo sin operador): no detiene el ciclo de control ni impide
    pulsar PARO EMERGENCIA. Reemplaza al aviso anterior del mismo tipo para no apilar ventanas."""
    avisos = parent.__dict__.setdefault("_avisos_abiertos", {})
    previo = avisos.get(titulo)
    if previo is not None and previo.winfo_exists():
        previo.destroy()
    avisos[titulo] = ModalMensaje(parent, titulo, mensaje, tipo="aviso", bloquear=False)


def confirmar(parent, titulo, mensaje):
    return bool(ModalConfirmar(parent, titulo, mensaje).result)


def pedir_texto(parent, titulo, mensaje, show=None):
    return ModalTexto(parent, titulo, mensaje, show=show).result


def estilizar_treeview_oscuro():
    """ttk.Treeview no sigue el tema de CustomTkinter por defecto y se ve
    con estilo Windows clásico; lo forzamos a la paleta oscura del SCADA."""
    estilo = ttk.Style()
    estilo.theme_use("clam")
    estilo.configure(
        "Oscuro.Treeview",
        background=COLOR_TARJETA,
        fieldbackground=COLOR_TARJETA,
        foreground=COLOR_TEXTO,
        rowheight=32,
        borderwidth=0,
        font=(FUENTE, 12),
    )
    estilo.configure(
        "Oscuro.Treeview.Heading",
        background=COLOR_PANEL,
        foreground=COLOR_TEXTO_SUAVE,
        borderwidth=0,
        font=(FUENTE, 12, "bold"),
    )
    estilo.map(
        "Oscuro.Treeview",
        background=[("selected", COLOR_AZUL)],
        foreground=[("selected", "white")],
    )
    estilo.layout("Oscuro.Treeview", [("Oscuro.Treeview.treearea", {"sticky": "nswe"})])


def verificar_password(pwd_ingresada, pwd_guardada):
    """Verifica con bcrypt; si la columna aún no está migrada (texto plano), compara directo."""
    try:
        return bcrypt.checkpw(pwd_ingresada.encode("utf-8"), pwd_guardada.encode("utf-8"))
    except (ValueError, AttributeError):
        return pwd_ingresada == pwd_guardada


def _ssl_kwargs():
    """SSL opcional para proveedores que lo exigen (Aiven, TiDB Cloud, etc.).
    DB_SSL_CA=ruta/al/ca.pem  → verifica el certificado del servidor.
    DB_SSL=true               → conexión cifrada sin CA propia."""
    ca = os.getenv("DB_SSL_CA")
    if ca:
        if not os.path.isabs(ca):   # ruta relativa: se busca junto a este archivo (p. ej. isrgrootx1.pem)
            ca = os.path.join(BASE_DIR, ca)
        return {"ssl_ca": ca}
    if os.getenv("DB_SSL", "").strip().lower() in ("1", "true", "yes", "si", "sí"):
        return {"ssl_verify_cert": True}
    return {}


def conectar_db():
    try:
        conn = pymysql.connect(
            host=DB_HOST,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            port=DB_PORT,
            connect_timeout=8,
            read_timeout=15,    # sin esto, un corte de red a media consulta la dejaba colgada
            write_timeout=15,
            autocommit=True,    # cada SELECT ve el estado actual (órdenes del SCADA web)
            **_ssl_kwargs()
        )
        print("¡CONEXIÓN ÉXITO con PyMySQL!")
        return conn
    except Exception as e:
        print("ERROR en PyMySQL:", str(e))
        return None


def asegurar_tabla_calibracion():
    """Crea la tabla de calibración si no existe. La BD es la fuente de
    verdad de la calibración; el Arduino solo aplica lo último que se le
    envía (ver sincronizar_calibracion_inicial)."""
    conn = conectar_db()
    if not conn:
        print("[BD] No se pudo verificar/crear tabla calibracion_sensores")
        return
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS calibracion_sensores (
                id INT AUTO_INCREMENT PRIMARY KEY,
                sensor VARCHAR(20) NOT NULL,
                slope FLOAT NOT NULL,
                intercept FLOAT NOT NULL,
                fecha_calibracion DATETIME NOT NULL,
                usuario_id INT NULL,
                notas VARCHAR(255) NULL
            )
        """)
        conn.commit()
    except Exception as e:
        print(f"[ERROR BD] No se pudo crear tabla calibracion_sensores: {e}")
    finally:
        conn.close()


class LoginApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Control Bioreactor")
        self.configure(fg_color=COLOR_FONDO)
        self.update_idletasks()
        w = self.winfo_screenwidth()
        h = self.winfo_screenheight()
        self.geometry(f"{w}x{h}+0+0")

        estilizar_treeview_oscuro()

        # Fondo con gradiente simulado (canvas), igual que el login web
        self.fondo = tk.Canvas(self, highlightthickness=0, bd=0)
        self.fondo.place(x=0, y=0, relwidth=1, relheight=1)
        self._pintar_gradiente()
        self.bind("<Configure>", lambda e: self._pintar_gradiente())

        # --- Tarjeta central ---
        self.tarjeta = ctk.CTkFrame(self, fg_color=COLOR_TARJETA, corner_radius=28,
                                     border_width=2, border_color=COLOR_AZUL, width=460)
        self.tarjeta.place(relx=0.5, rely=0.5, anchor="center")

        try:
            logo_pil = Image.open(os.path.join(BASE_DIR, "logo.png"))
            logo_pil = logo_pil.resize((260, 150))
            self.logo = ctk.CTkImage(light_image=logo_pil, dark_image=logo_pil, size=(260, 150))
            ctk.CTkLabel(self.tarjeta, image=self.logo, text="").pack(pady=(28, 4))
        except Exception as e:
            print(f"No se pudo cargar logo: {e}")
            ctk.CTkLabel(self.tarjeta, text="🧪 BIOREACTOR", font=(FUENTE, 26, "bold"),
                         text_color=COLOR_AZUL).pack(pady=(36, 4))

        ctk.CTkLabel(self.tarjeta, text="CONTROL FÍSICO", font=(FUENTE, 22, "bold"),
                     text_color=COLOR_TEXTO).pack(pady=(0, 22))

        tabview = ctk.CTkTabview(
            self.tarjeta, width=380, height=300, corner_radius=18,
            fg_color=COLOR_FONDO, segmented_button_fg_color=COLOR_PANEL,
            segmented_button_selected_color=COLOR_AZUL,
            segmented_button_selected_hover_color=COLOR_AZUL_HOVER,
            segmented_button_unselected_color=COLOR_PANEL,
            text_color=COLOR_TEXTO,
        )
        tabview.pack(padx=30, pady=(0, 30))

        tab_login = tabview.add("Iniciar Sesión")
        tab_admin = tabview.add("Administrar")

        # --- Tab login ---
        ctk.CTkLabel(tab_login, text="USUARIO", font=(FUENTE, 11, "bold"),
                     text_color=COLOR_TEXTO_SUAVE, anchor="w").pack(fill="x", padx=6, pady=(18, 2))
        self.username_entry = ctk.CTkEntry(tab_login, width=320, height=42, corner_radius=12,
                                            fg_color=COLOR_TARJETA, border_color=COLOR_AZUL,
                                            font=(FUENTE, 14))
        self.username_entry.pack(padx=6)

        ctk.CTkLabel(tab_login, text="CONTRASEÑA", font=(FUENTE, 11, "bold"),
                     text_color=COLOR_TEXTO_SUAVE, anchor="w").pack(fill="x", padx=6, pady=(16, 2))
        self.password_entry = ctk.CTkEntry(tab_login, width=320, height=42, corner_radius=12,
                                            fg_color=COLOR_TARJETA, border_color=COLOR_AZUL,
                                            font=(FUENTE, 14), show="•")
        self.password_entry.pack(padx=6)
        self.password_entry.bind("<Return>", lambda e: self.verificar_login())

        ctk.CTkButton(tab_login, text="INICIAR SESIÓN", height=46, corner_radius=14,
                      fg_color=COLOR_AZUL, hover_color=COLOR_AZUL_HOVER,
                      font=(FUENTE, 14, "bold"), command=self.verificar_login).pack(pady=28, padx=6, fill="x")

        # --- Tab admin ---
        ctk.CTkLabel(tab_admin, text="CLAVE MAESTRA", font=(FUENTE, 11, "bold"),
                     text_color=COLOR_TEXTO_SUAVE, anchor="w").pack(fill="x", padx=6, pady=(18, 2))
        self.clave_entry = ctk.CTkEntry(tab_admin, width=320, height=42, corner_radius=12,
                                         fg_color=COLOR_TARJETA, border_color=COLOR_AZUL,
                                         font=(FUENTE, 14), show="•")
        self.clave_entry.pack(padx=6)
        self.clave_entry.bind("<Return>", lambda e: self.activar_admin())

        ctk.CTkButton(tab_admin, text="ACTIVAR ADMINISTRACIÓN", height=46, corner_radius=14,
                      fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      font=(FUENTE, 14, "bold"), command=self.activar_admin).pack(pady=28, padx=6, fill="x")

        # --- Panel de administración (fuera del tabview, pantalla completa cuando se activa) ---
        self.admin_frame = ctk.CTkFrame(self, fg_color=COLOR_TARJETA, corner_radius=24,
                                         border_width=2, border_color=COLOR_AZUL)

    def _pintar_gradiente(self):
        """Dibuja un degradado vertical azul-oscuro → azul-noche, igual al fondo web."""
        self.fondo.delete("grad")
        alto = max(self.winfo_height(), 1)
        ancho = max(self.winfo_width(), 1)
        pasos = 60
        c1 = (0x0a, 0x14, 0x20)
        c2 = (0x14, 0x2d, 0x5a)
        for i in range(pasos):
            t = i / pasos
            r = int(c1[0] + (c2[0] - c1[0]) * t)
            g = int(c1[1] + (c2[1] - c1[1]) * t)
            b = int(c1[2] + (c2[2] - c1[2]) * t)
            color = f"#{r:02x}{g:02x}{b:02x}"
            y0 = int(alto * i / pasos)
            y1 = int(alto * (i + 1) / pasos)
            self.fondo.create_rectangle(0, y0, ancho, y1, fill=color, outline=color, tags="grad")
        self.fondo.tag_lower("grad")

    def activar_admin(self):
        if not CLAVE_MAESTRA:
            mostrar_error(self, "Acceso denegado",
                          "No hay clave maestra configurada (variable CLAVE_MAESTRA en .env).")
        elif self.clave_entry.get() == CLAVE_MAESTRA:
            self.tarjeta.place_forget()
            self.admin_frame.place(relx=0.5, rely=0.5, anchor="center",
                                    relwidth=0.7, relheight=0.8)
            self.listar_usuarios()
        else:
            mostrar_error(self, "Acceso denegado", "Clave maestra incorrecta")

    def cerrar_admin(self):
        self.admin_frame.place_forget()
        self.clave_entry.delete(0, "end")
        self.tarjeta.place(relx=0.5, rely=0.5, anchor="center")

    def listar_usuarios(self):
        # Limpiar contenido previo del frame
        for widget in self.admin_frame.winfo_children():
            widget.destroy()

        # --- Encabezado con título y botón de cerrar ---
        encabezado = ctk.CTkFrame(self.admin_frame, fg_color="transparent")
        encabezado.pack(fill="x", padx=24, pady=(20, 10))
        ctk.CTkLabel(encabezado, text="ADMINISTRAR USUARIOS", font=(FUENTE, 18, "bold"),
                     text_color=COLOR_TEXTO).pack(side="left")
        ctk.CTkButton(encabezado, text="✕ Cerrar", width=90, height=32, corner_radius=10,
                      fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      command=self.cerrar_admin).pack(side="right")

        conn = conectar_db()
        if not conn:
            ctk.CTkLabel(self.admin_frame, text="No se pudo conectar a la base de datos",
                         text_color=COLOR_ROJO).pack(pady=10)
            return

        try:
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute("SELECT id, username FROM usuarios ORDER BY username")
            usuarios = cursor.fetchall()
        except Exception as e:
            ctk.CTkLabel(self.admin_frame, text=f"Error al consultar usuarios: {e}",
                         text_color=COLOR_ROJO).pack(pady=10)
            return
        finally:
            conn.close()

        # --- Tabla de usuarios (estilo oscuro) ---
        contenedor_tabla = ctk.CTkFrame(self.admin_frame, fg_color=COLOR_FONDO, corner_radius=14)
        contenedor_tabla.pack(fill="both", expand=True, padx=24, pady=(0, 12))

        tree = ttk.Treeview(contenedor_tabla, columns=("id", "username"), show="headings",
                             height=10, style="Oscuro.Treeview")
        tree.heading("id", text="ID")
        tree.heading("username", text="USUARIO")
        tree.column("id", width=70, anchor="center")
        tree.column("username", width=280, anchor="w")
        tree.pack(fill="both", expand=True, padx=10, pady=10)

        for u in usuarios:
            tree.insert("", "end", values=(u["id"], u["username"]))

        self.tree_usuarios = tree

        # --- Botonera de acciones ---
        botonera = ctk.CTkFrame(self.admin_frame, fg_color="transparent")
        botonera.pack(fill="x", padx=24, pady=(0, 22))

        ctk.CTkButton(
            botonera, text="＋  Agregar usuario", height=40, corner_radius=12,
            fg_color=COLOR_VERDE, hover_color=COLOR_VERDE_HOVER, font=(FUENTE, 13, "bold"),
            command=self.agregar_usuario
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            botonera, text="🔑  Cambiar contraseña", height=40, corner_radius=12,
            fg_color=COLOR_AZUL, hover_color=COLOR_AZUL_HOVER, font=(FUENTE, 13, "bold"),
            command=self.cambiar_password_usuario
        ).pack(side="left", padx=8)

        ctk.CTkButton(
            botonera, text="🗑  Eliminar usuario", height=40, corner_radius=12,
            fg_color=COLOR_ROJO, hover_color=COLOR_ROJO_HOVER, font=(FUENTE, 13, "bold"),
            command=self.eliminar_usuario
        ).pack(side="left", padx=8)

        ctk.CTkButton(
            botonera, text="↻  Refrescar", height=40, corner_radius=12,
            fg_color=COLOR_PANEL, hover_color="#1c3a66", font=(FUENTE, 13, "bold"),
            command=self.listar_usuarios
        ).pack(side="left", padx=8)

    def _usuario_seleccionado(self):
        """Devuelve (id, username) del usuario seleccionado en el Treeview, o None si no hay selección."""
        seleccion = self.tree_usuarios.selection()
        if not seleccion:
            mostrar_aviso(self, "Aviso", "Selecciona un usuario de la lista primero.")
            return None
        valores = self.tree_usuarios.item(seleccion[0], "values")
        return int(valores[0]), valores[1]

    def agregar_usuario(self):
        nuevo_user = pedir_texto(self, "Agregar usuario", "Nombre de usuario:")
        if not nuevo_user or not nuevo_user.strip():
            return
        nuevo_user = nuevo_user.strip()

        nueva_pwd = pedir_texto(self, "Agregar usuario", f"Contraseña para '{nuevo_user}':", show="•")
        if not nueva_pwd:
            return

        conn = conectar_db()
        if not conn:
            mostrar_error(self, "Error", "No se pudo conectar a la base de datos")
            return
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM usuarios WHERE username=%s", (nuevo_user,))
            if cursor.fetchone():
                mostrar_error(self, "Error", "Ese nombre de usuario ya existe")
                return
            hash_pwd = bcrypt.hashpw(nueva_pwd.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
            cursor.execute(
                "INSERT INTO usuarios (username, password) VALUES (%s, %s)", (nuevo_user, hash_pwd)
            )
            conn.commit()
            mostrar_exito(self, "Éxito", f"Usuario '{nuevo_user}' creado correctamente")
        except Exception as e:
            mostrar_error(self, "Error", f"No se pudo crear el usuario: {e}")
        finally:
            conn.close()

        self.listar_usuarios()

    def cambiar_password_usuario(self):
        seleccionado = self._usuario_seleccionado()
        if not seleccionado:
            return
        user_id, username = seleccionado

        nueva_pwd = pedir_texto(self, "Cambiar contraseña", f"Nueva contraseña para '{username}':", show="•")
        if not nueva_pwd:
            return
        confirmar_pwd = pedir_texto(self, "Cambiar contraseña", "Confirma la nueva contraseña:", show="•")
        if nueva_pwd != confirmar_pwd:
            mostrar_error(self, "Error", "Las contraseñas no coinciden")
            return

        conn = conectar_db()
        if not conn:
            mostrar_error(self, "Error", "No se pudo conectar a la base de datos")
            return
        try:
            cursor = conn.cursor()
            hash_pwd = bcrypt.hashpw(nueva_pwd.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
            cursor.execute("UPDATE usuarios SET password=%s WHERE id=%s", (hash_pwd, user_id))
            conn.commit()
            mostrar_exito(self, "Éxito", f"Contraseña de '{username}' actualizada")
        except Exception as e:
            mostrar_error(self, "Error", f"No se pudo actualizar la contraseña: {e}")
        finally:
            conn.close()

    def eliminar_usuario(self):
        seleccionado = self._usuario_seleccionado()
        if not seleccionado:
            return
        user_id, username = seleccionado

        if not confirmar(
            self, "Confirmar eliminación",
            f"¿Seguro que quieres eliminar al usuario '{username}'? Esta acción no se puede deshacer."
        ):
            return

        conn = conectar_db()
        if not conn:
            mostrar_error(self, "Error", "No se pudo conectar a la base de datos")
            return
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM usuarios WHERE id=%s", (user_id,))
            conn.commit()
            mostrar_exito(self, "Éxito", f"Usuario '{username}' eliminado")
        except Exception as e:
            mostrar_error(self, "Error", f"No se pudo eliminar el usuario: {e}")
        finally:
            conn.close()

        self.listar_usuarios()

    def verificar_login(self):
        user = self.username_entry.get().strip()
        pwd = self.password_entry.get().strip()

        print(f"Usuario ingresado: '{user}'")   # la contraseña nunca se imprime

        acceso_concedido = False
        self.usuario_id = None

        # Con CLAVE_MAESTRA vacía (variable de entorno ausente) NO se permite el acceso
        # maestro: antes "admin" + contraseña vacía entraba sin credenciales.
        if CLAVE_MAESTRA and user == "admin" and pwd == CLAVE_MAESTRA:
            print("Acceso forzado con clave maestra → abriendo Dashboard")
            acceso_concedido = True
            self.usuario_id = 0
        else:
            conn = conectar_db()
            if conn:
                try:
                    cursor = conn.cursor(pymysql.cursors.DictCursor)
                    print("Conexión DB OK, ejecutando query...")
                    cursor.execute("SELECT * FROM usuarios WHERE username=%s", (user,))
                    result = cursor.fetchone()
                    if result and verificar_password(pwd, result['password']):
                        print("Usuario encontrado en DB → abriendo Dashboard")
                        self.usuario_id = result['id']
                        acceso_concedido = True
                    else:
                        mostrar_error(self, "Error", "Credenciales incorrectas")
                except Exception as e:
                    mostrar_error(self, "Error DB", f"Error en consulta: {e}")
                finally:
                    conn.close()
            else:
                mostrar_error(self, "Error", "No se pudo conectar a la base de datos")

        if acceso_concedido:
            # Login y dashboard son UNA sola aplicación: el login se borra y se DESTRUYE (no se
            # oculta), así la contraseña no queda en una ventana escondida y al cerrar el
            # dashboard el programa termina por completo. Antes se hacía withdraw() y al cerrar
            # el dashboard reaparecía el login con el usuario y la contraseña aún escritos.
            print("Creando Dashboard...")
            usuario_id = self.usuario_id
            self.password_entry.delete(0, "end")
            self.username_entry.delete(0, "end")
            self.clave_entry.delete(0, "end")
            self.update_idletasks()
            dashboard = DashboardApp(usuario_id=usuario_id)

            print("Forzando foco y traer al frente el dashboard...")
            dashboard.lift()
            dashboard.focus_force()
            dashboard.update()

            # NO llamar a self.quit(): detendría el mainloop. Al destruir el login, el mainloop
            # sigue vivo mientras exista el dashboard (DashboardApp.protocol → on_closing ya
            # está registrado en su __init__) y termina solo cuando este se cierra.
            print("Cerrando ventana de login...")
            self.destroy()
            # Al destruir la ventana de login, Tkinter se queda SIN ventana "por defecto" y cualquier
            # fuente, variable o ventana emergente creada sin indicar su raíz falla con "Too early to
            # use font: no default root window". El dashboard pasa a ser la ventana por defecto.
            tk._default_root = dashboard


class LedIndicador(ctk.CTkFrame):
    """LED circular con halo de brillo (reemplaza los textos '● Arranque' planos
    por algo que realmente se vea como un indicador de tablero industrial)."""

    def __init__(self, master, etiqueta, color_on=COLOR_LED_ON, color_off=COLOR_LED_OFF, **kwargs):
        super().__init__(master, fg_color="transparent", **kwargs)
        self.color_on = color_on
        self.color_off = color_off

        self.canvas = tk.Canvas(self, width=26, height=26, bg=COLOR_ACERO, highlightthickness=0)
        self.canvas.pack(side="left", padx=(0, 6))
        self.halo = self.canvas.create_oval(2, 2, 24, 24, fill=self.color_off, outline="")
        self.nucleo = self.canvas.create_oval(7, 7, 19, 19, fill="#0a0a0a", outline="")

        ctk.CTkLabel(self, text=etiqueta, font=(FUENTE, 12, "bold"),
                     text_color=COLOR_TEXTO_SUAVE).pack(side="left")

    def set_estado(self, encendido):
        color = self.color_on if encendido else self.color_off
        self.canvas.itemconfig(self.halo, fill=color)


class PIDDiagram(ctk.CTkFrame):
    """Diagrama P&ID del biorreactor: mismo layout que usa el SCADA web
    (web/templates/pid_svg.html) pero dibujado en un Canvas de Tkinter,
    con textura de plano técnico y animación de flujo en las líneas activas.

    El canvas ahora es responsivo: al redimensionar la ventana, todos los
    elementos dibujados se escalan proporcionalmente (canvas.scale) en vez
    de quedarse fijos a 500x450, para que no se vea "cortado" en pantallas
    grandes o ventanas maximizadas."""

    ANCHO, ALTO = 500, 450

    def __init__(self, master, **kwargs):
        super().__init__(master, fg_color=COLOR_ACERO_CLARO, corner_radius=18,
                          border_width=2, border_color=COLOR_ACERO_BORDE, **kwargs)

        ctk.CTkLabel(self, text="DIAGRAMA P&ID · BIORREACTOR", font=(FUENTE, 13, "bold"),
                     text_color=COLOR_TEXTO_SUAVE).pack(pady=(14, 6))

        self.canvas = tk.Canvas(self, width=self.ANCHO, height=self.ALTO,
                                 bg=COLOR_ACERO_CLARO, highlightthickness=0)
        self.canvas.pack(padx=14, pady=(0, 14), fill="both", expand=True)

        self._dibujar_grid()
        self._dibujar_esquema()
        self._fase = 0
        self._animando = True
        self._after_id_animar = None

        # Tamaño de referencia contra el que se calculan los factores de
        # escala cuando el canvas cambia de tamaño.
        self._tam_referencia = (self.ANCHO, self.ALTO)
        self.canvas.bind("<Configure>", self._on_resize)

        self._animar()

    def _on_resize(self, event):
        nuevo_ancho, nuevo_alto = event.width, event.height
        if nuevo_ancho < 50 or nuevo_alto < 50:
            return
        viejo_ancho, viejo_alto = self._tam_referencia
        if viejo_ancho <= 0 or viejo_alto <= 0:
            return
        sx = nuevo_ancho / viejo_ancho
        sy = nuevo_alto / viejo_alto
        # Evita reescalados innecesarios por eventos de Configure repetidos
        # con el mismo tamaño (p. ej. al hacer pack inicial).
        if abs(sx - 1.0) < 0.01 and abs(sy - 1.0) < 0.01:
            return
        self.canvas.scale("all", 0, 0, sx, sy)
        self._tam_referencia = (nuevo_ancho, nuevo_alto)

    def _dibujar_grid(self):
        for x in range(0, self.ANCHO, 25):
            self.canvas.create_line(x, 0, x, self.ALTO, fill="#262c3a")
        for y in range(0, self.ALTO, 25):
            self.canvas.create_line(0, y, self.ANCHO, y, fill="#262c3a")

    def _dibujar_esquema(self):
        c = self.canvas
        off = COLOR_LED_OFF

        # Tanque del biorreactor
        c.create_rectangle(180, 140, 320, 370, outline="#ffffff", width=2, fill="#16324a")
        c.create_rectangle(187, 230, 313, 360, outline="", fill="#2A9D8F", stipple="gray50")
        c.create_text(250, 160, text="BIORREACTOR\nTK-101", fill="#ffffff",
                      font=(FUENTE, 10, "bold"), justify="center")

        # Eje del agitador
        self.eje = c.create_line(250, 140, 250, 340, fill=off, width=3)

        # Agitador (relé 5)
        self.motor = c.create_rectangle(227, 112, 273, 140, outline="#ffffff", fill=off, width=1.5)
        c.create_text(250, 100, text="M2 AGITADOR", fill=COLOR_TEXTO_SUAVE, font=(FUENTE, 9, "bold"))

        # Calefacción HT1 (relé 1)
        self.heater = c.create_rectangle(180, 385, 320, 415, outline="#ffffff", fill=off, width=1.5)
        c.create_text(250, 430, text="HT1 CALEFACCIÓN", fill=COLOR_TEXTO_SUAVE, font=(FUENTE, 9, "bold"))

        # Bomba pH / NaOH (relé 2)
        self.bomba_ph = c.create_oval(30, 140, 80, 190, outline="#ffffff", fill=off, width=1.5)
        c.create_text(55, 165, text="⟳", fill="#ffffff", font=(FUENTE, 16))
        c.create_text(55, 205, text="P-102\nBOMBA pH (NaOH)", fill=COLOR_TEXTO_SUAVE,
                      font=(FUENTE, 8, "bold"), justify="center")
        self.linea_ph = c.create_line(80, 165, 180, 180, fill=off, width=2)

        # Bomba IPTG (relé 3)
        self.bomba_iptg = c.create_oval(30, 255, 80, 305, outline="#ffffff", fill=off, width=1.5)
        c.create_text(55, 280, text="⟳", fill="#ffffff", font=(FUENTE, 16))
        c.create_text(55, 320, text="P-103\nBOMBA IPTG", fill=COLOR_TEXTO_SUAVE,
                      font=(FUENTE, 8, "bold"), justify="center")
        self.linea_iptg = c.create_line(80, 280, 180, 270, fill=off, width=2)

        # Aireación / air pump (relé 6)
        self.bomba_aire = c.create_oval(420, 140, 470, 190, outline="#ffffff", fill=off, width=1.5)
        c.create_text(445, 165, text="⟳", fill="#ffffff", font=(FUENTE, 16))
        c.create_text(445, 205, text="P-104\nAIR PUMP (O2)", fill=COLOR_TEXTO_SUAVE,
                      font=(FUENTE, 8, "bold"), justify="center")
        self.linea_aire = c.create_line(420, 165, 320, 180, fill=off, width=2)

        # Bomba de cosecha (relé 4)
        self.bomba_cosecha = c.create_oval(420, 255, 470, 305, outline="#ffffff", fill=off, width=1.5)
        c.create_text(445, 280, text="⟳", fill="#ffffff", font=(FUENTE, 16))
        c.create_text(445, 320, text="P-105\nBOMBA COSECHA", fill=COLOR_TEXTO_SUAVE,
                      font=(FUENTE, 8, "bold"), justify="center")
        self.linea_cosecha_a = c.create_line(320, 270, 420, 280, fill=off, width=2)
        self.linea_cosecha_b = c.create_line(445, 305, 475, 330, fill=off, width=2)
        c.create_oval(457, 330, 493, 366, outline="#ffffff", fill="#2c3e50", width=1.5)
        c.create_text(475, 378, text="V-101", fill=COLOR_TEXTO_SUAVE, font=(FUENTE, 8, "bold"))

        # Bomba de OD (relé 7): toma muestra del tanque y la pasa por el módulo óptico; el sensor
        # de flujo FL1 va en esta línea (como en la Figura 2 del paper).
        self.bomba_od = c.create_oval(420, 35, 470, 85, outline="#ffffff", fill=off, width=1.5)
        c.create_text(445, 60, text="⟳", fill="#ffffff", font=(FUENTE, 16))
        c.create_text(445, 100, text="P-106\nBOMBA OD", fill=COLOR_TEXTO_SUAVE,
                      font=(FUENTE, 8, "bold"), justify="center")
        self.linea_od = c.create_line(420, 60, 320, 150, fill=off, width=2)

        # ── Instrumentos (sensores): pH, OD600, temperatura y flujo ──────────────────────────
        # Notación ISA: AIT = analizador/transmisor, TIT = temperatura, FIT = flujo.
        # El OD600 se mide con LED 600 nm + fototransistor; la bomba de OD (P-106) renueva la muestra.
        sensor_fill = "#1b2433"
        txt = COLOR_TEXTO_SUAVE

        def instrumento(cx, cy, letra, tag):
            c.create_oval(cx - 13, cy - 13, cx + 13, cy + 13, outline="#ffffff", fill=sensor_fill, width=1.5)
            c.create_text(cx, cy, text=letra, fill="#ffffff", font=(FUENTE, 8, "bold"))
            valor = c.create_text(cx, cy + 25, text="--", fill=COLOR_LED_ON, font=(FUENTE, 9, "bold"))
            c.create_text(cx, cy + 38, text=tag, fill=txt, font=(FUENTE, 7, "bold"))
            return valor

        # pH (AIT-101): sonda sumergida, entra por la pared izquierda
        c.create_line(133, 232, 180, 232, fill="#8fa3bb", width=1.5, dash=(4, 3))
        c.create_line(180, 232, 208, 232, 208, 318, fill="#8fa3bb", width=2)
        c.create_oval(204, 318, 212, 326, outline="#ffffff", fill="#e9c46a")
        self.val_ph = instrumento(120, 232, "pH", "AIT-101 pH")

        # Temperatura (TIT-101): sonda DS18B20 sumergida, entra por la pared izquierda (abajo)
        c.create_line(133, 345, 180, 345, fill="#8fa3bb", width=1.5, dash=(4, 3))
        c.create_line(180, 345, 215, 345, fill="#8fa3bb", width=2)
        c.create_oval(211, 341, 219, 349, outline="#ffffff", fill="#e76f51")
        self.val_temp = instrumento(120, 345, "T", "TIT-101 TEMP")

        # OD600 (AIT-102): sensor óptico sumergido (LED 600 nm + fototransistor), pared derecha
        c.create_line(307, 215, 320, 215, 352, 215, fill="#8fa3bb", width=1.5, dash=(4, 3))
        c.create_rectangle(280, 207, 288, 223, outline="#ffffff", fill="#f4a261")   # LED
        c.create_rectangle(298, 207, 306, 223, outline="#ffffff", fill="#a8dadc")   # fototransistor
        c.create_line(288, 215, 298, 215, fill="#f4a261", width=1, dash=(2, 2))
        self.val_od = instrumento(365, 215, "OD", "AIT-102 OD600")

        # Flujo (FIT-101 / FL1): DIGITEN FL-S402B en línea con la bomba de OD
        self.bola_flujo = c.create_oval(357, 92, 383, 118, outline="#ffffff", fill=sensor_fill, width=1.5)
        c.create_text(370, 105, text="F", fill="#ffffff", font=(FUENTE, 8, "bold"))
        self.val_flujo = c.create_text(370, 130, text="--", fill=COLOR_LED_ON, font=(FUENTE, 9, "bold"))
        c.create_text(370, 143, text="FIT-101 FLUJO", fill=txt, font=(FUENTE, 7, "bold"))

        self._lineas_animables = [self.linea_ph, self.linea_iptg, self.linea_aire, self.linea_od,
                                   self.linea_cosecha_a, self.linea_cosecha_b, self.eje]

    def actualizar_estado(self, rele_estados: dict):
        c = self.canvas
        on, off = COLOR_LED_ON, COLOR_LED_OFF

        c.itemconfig(self.motor, fill=on if rele_estados.get(5) else off)
        c.itemconfig(self.eje, fill=on if rele_estados.get(5) else off)
        c.itemconfig(self.heater, fill=COLOR_AMARILLO_PELIGRO if rele_estados.get(1) else off)

        c.itemconfig(self.bomba_ph, fill=on if rele_estados.get(2) else off)
        c.itemconfig(self.linea_ph, fill=on if rele_estados.get(2) else off)

        c.itemconfig(self.bomba_iptg, fill=on if rele_estados.get(3) else off)
        c.itemconfig(self.linea_iptg, fill=on if rele_estados.get(3) else off)

        c.itemconfig(self.bomba_aire, fill=on if rele_estados.get(6) else off)
        c.itemconfig(self.linea_aire, fill=on if rele_estados.get(6) else off)

        c.itemconfig(self.bomba_od, fill=on if rele_estados.get(7) else off)
        c.itemconfig(self.linea_od, fill=on if rele_estados.get(7) else off)

        cosecha_on = rele_estados.get(4)
        c.itemconfig(self.bomba_cosecha, fill=on if cosecha_on else off)
        c.itemconfig(self.linea_cosecha_a, fill=on if cosecha_on else off)
        c.itemconfig(self.linea_cosecha_b, fill=on if cosecha_on else off)

    def actualizar_lecturas(self, temp=None, ph=None, od600=None, flujo_alerta=False, litros=None):
        """Valores en vivo junto a cada instrumento. El de flujo se pone en rojo si hay una
        bomba encendida sin flujo detectado."""
        c = self.canvas
        if temp is not None:
            c.itemconfig(self.val_temp, text=f"{temp:.1f} °C")
        if ph is not None:
            c.itemconfig(self.val_ph, text=f"{ph:.2f}")
        if od600 is not None:
            c.itemconfig(self.val_od, text=f"{od600:.3f}")
        c.itemconfig(self.val_flujo, text=("SIN FLUJO" if flujo_alerta else
                                           (f"{litros * 1000:.1f} mL" if litros is not None else "--")),
                     fill=COLOR_LED_ALERTA if flujo_alerta else COLOR_LED_ON)
        c.itemconfig(self.bola_flujo, outline=COLOR_LED_ALERTA if flujo_alerta else "#ffffff")

    def detener(self):
        """Detiene la animación y cancela el after() pendiente (llamar al
        cerrar el Dashboard). Sin esto, Tcl intenta ejecutar un callback
        "<id>_animar" sobre un widget ya destruido y lanza
        'invalid command name ..._animar' al cerrar la ventana."""
        self._animando = False
        if self._after_id_animar is not None:
            try:
                self.after_cancel(self._after_id_animar)
            except Exception:
                pass
            self._after_id_animar = None

    def _animar(self):
        """Flujo animado (línea punteada en movimiento) en las tuberías activas."""
        if not self._animando or not self.winfo_exists():
            return
        self._fase = (self._fase + 1) % 20
        for linea in self._lineas_animables:
            if self.canvas.itemcget(linea, "fill") == COLOR_LED_ON:
                self.canvas.itemconfig(linea, dash=(6, 4), dashoffset=self._fase)
            else:
                self.canvas.itemconfig(linea, dash=())
        self._after_id_animar = self.after(120, self._animar)


class DashboardApp(ctk.CTk):
    _caffeinate = None      # proceso 'caffeinate' (macOS); False si no se pudo lanzar

    def __init__(self, usuario_id=None):
        super().__init__()
        tk._default_root = self      # ver LoginApp.verificar_login: sin esto fallan fuentes/avisos tras cerrar el login
        self.usuario_id = usuario_id
        self.title("Dashboard BIOREACTOR")
        self.update_idletasks()
        w = self.winfo_screenwidth()
        h = self.winfo_screenheight()
        self.geometry(f"{w}x{h}+0+0")
        self.minsize(1100, 700)
        self.protocol("WM_DELETE_WINDOW", self.on_closing)

        self.serial = None
        self.puerto_var = tk.StringVar()
        self.etapa = "READY"
        self.emergencia = False
        self.pausado = False
        # Etapa del cultivo justo antes de un paro de emergencia, para poder
        # restaurarla al reanudar (ver paro_emergencia/reanudar). Sin esto,
        # reanudar() reseteaba siempre a READY y se perdía el progreso de
        # un cultivo que ya estaba en GROWING/INDUCED/HARVEST.
        self.etapa_antes_emergencia = None
        # Instante (time.time()) del último paro/reanudación ejecutado en esta PC. Sirve para
        # ignorar una lectura vieja de la BD que llegue justo después (ver _procesar_estado_control).
        self._ts_cambio_emergencia = 0.0

        # Conexión persistente a BD: se abre una sola vez y se reutiliza con
        # ping(reconnect=True) en vez de abrir/cerrar una conexión nueva en
        # cada operación (evita el error 2013 "Lost connection" por exceso
        # de aperturas de socket y reduce carga en el servidor).
        self.db_conn = None
        self._ts_fallo_bd = 0.0            # último intento de conexión fallido
        self._tareas_bd = set()            # tareas periódicas en curso (no se apilan)
        # self.db_conn se comparte entre varios hilos en segundo plano (ver
        # _en_hilo_bd más abajo): sin este lock, dos operaciones de BD
        # podrían pisarse la conexión al mismo tiempo (p. ej. el chequeo de
        # emergencia cada 3s y el guardado de lecturas cada 5s).
        self.db_lock = threading.RLock()   # reentrante: _en_hilo_bd lo toma y las funciones de BD también

        # Ids de los after() periódicos, para poder cancelarlos limpiamente
        # al cerrar el Dashboard (ver on_closing).
        self._cola_gui = queue.Queue()   # callbacks que los hilos de BD dejan para el hilo principal
        self._after_ids = {}

        self.rele_estados = {1: False, 2: False, 3: False, 4: False, 5: False, 6: False, 7: False}
        # Bomba de OD (relé 7): durante el cultivo hace pasar muestra por el módulo óptico (sensor
        # OD600 + sensor de flujo FL1) cada 'intervalo_s' durante 'duracion_s'. Caudal: CALIBRAR.
        self.bomba_od = False
        self.od_bomba = {'activa': 1, 'intervalo_s': 60, 'duracion_s': 10, 'flujo_bomba_ml_s': 5.0}
        self._od_estado = {'bombeando': False, 'inicio': None, 'proximo': None}
        self.bomba_ph = False
        self.bomba_iptg = False
        self.bomba_cosecha = False

        # Relés de bombas de dosificación que el firmware vigila con el
        # sensor de flujo (ver chequearFlujoBombas en codigotesisV3.ino).
        # Debe coincidir exactamente con RELES_DOSIFICACION del firmware:
        # 2 = pH/NaOH, 3 = IPTG, 4 = cosecha.
        self.RELES_DOSIFICACION = {2: "pH/NaOH", 3: "IPTG", 4: "Cosecha"}

        self.datos = {
            "tiempo": [],
            "temperatura": [],
            "ph": [],
            "od600": []
        }

        self.ultimos_datos = None
        self.datos_lock = threading.Lock()

        # --- Estado de calibración de sensores ---
        self.raw_lock = threading.Lock()
        self.ultimo_raw = None  # (v_ph, v_od, timestamp)
        self.calibracion_actual = {
            'ph': {'slope': None, 'intercept': None},
            'od': {'slope': None, 'intercept': None},
            'temp': {'offset': None},
        }
        self.ultimo_blank_od = None  # (od_v0, timestamp) reportado por el Arduino tras OD:BLANK / CALGET
        self.ventana_calibracion = None

        # --- Estado del sensor de flujo (FL1) ---
        self.flujo_lock = threading.Lock()
        self.flujo_pulsos = 0
        self.flujo_litros_acum = 0.0
        # num_rele -> timestamp de la última advertencia WARNING:BOMBA_SIN_FLUJO
        # recibida del firmware. Presente en el dict = alerta activa.
        self.alertas_flujo = {}
        # Relés para los que ya se mostró el aviso emergente (evita
        # mostrar el mismo modal repetidamente mientras la alerta sigue
        # activa); se limpia cuando el relé se apaga.
        self.alertas_flujo_avisadas = set()

        self.rango_control = {
            'temperatura': {'min': 36.5, 'max': 37.5},
            'ph': {'min': 6.8, 'max': 7.2},
            'od600_induccion': 0.7,
            'od600_cosecha': 2.0
        }
        self.histeresis = {'temperatura': 0.5, 'ph': 0.2}

        # --- Control de límites (ver control_limites.py) ---
        # Superar un máximo YA NO dispara el paro de emergencia (que apagaba todo): activa una
        # alarma ON/OFF con histéresis que solo inhibe el actuador asociado (calefactor / bomba de
        # NaOH). El rearme ocurre a (máximo − 'rearme'). El resto del equipo sigue funcionando.
        self.alarma_cfg = {'temperatura_hist': 0.5, 'ph_hist': 0.2}
        # Calefactor: modo 0 = ON/OFF con histéresis (comportamiento de siempre, por defecto);
        # modo 1 = PID digital con salida proporcional en el tiempo. Ganancias de PARTIDA: hay que
        # sintonizarlas con el equipo real (primero con agua) antes de usarlas en un cultivo.
        # 'ventana_s' = ciclo del relé: con relé MECÁNICO conviene una ventana larga (menos desgaste);
        # con SSR puede ser corta. 60 s ≈ 1 400 ciclos/día a potencia media.
        self.pid_temp = {'activo': 0, 'setpoint': 36.75, 'kp': 0.5, 'ki': 0.002, 'kd': 0.0,
                         'ventana_s': 60.0}
        self.limite_temp = LimiteOnOff()
        self.limite_ph = LimiteOnOff()
        self.ctrl_calefactor = ControlCalefactor(self.pid_temp)
        self._falla_temp = False     # sensor de temperatura desconectado / lectura imposible
        self._falla_ph = False       # sonda de pH desconectada / lectura imposible

        # Paper (Marinescu & Popescu 2018): para decisiones irreversibles (inducir con IPTG,
        # cosechar) deben cumplirse N lecturas CONSECUTIVAS por encima del umbral; así un pico
        # de ruido del sensor no dispara la inducción o la cosecha. Se cuenta a la velocidad
        # de la telemetría (1 lectura/s), no a la del ciclo de control (5 s).
        self.LECTURAS_CONSECUTIVAS_OD = 10
        self._od_consec = {'induccion': 0, 'cosecha': 0}

        # ---------------------------------------------------------------
        # Parámetros de proceso alineados al paper de referencia
        # (Marinescu & Popescu, 2018, "Open-Source bioreactor controller
        # for bacterial protein expression", PeerJ Preprints):
        #
        #  - Dosificación de pH (OH Pump): en vez de un simple ON/OFF por
        #    histéresis, el paper dosifica pulsos de volumen fijo de NaOH
        #    con una espera entre pulsos (~60s) y, si el pH sigue bajo el
        #    mínimo tras N pulsos seguidos sin recuperarse, DUPLICA el
        #    volumen del pulso (respuesta adaptativa a alta demanda).
        #  - IPTG: se dosifica una sola vez (bolo), calculando el tiempo
        #    de bombeo necesario para llegar a la concentración final
        #    deseada en el cultivo, NO se deja la bomba encendida todo el
        #    tramo de inducción.
        #  - Cosecha: la bomba corre un tiempo calculado a partir del
        #    volumen de cultivo y el flujo de la bomba, y se apaga sola al
        #    terminar (etapa "DONE"), en vez de quedar encendida para
        #    siempre.
        #
        # IMPORTANTE: los flujo_bomba_ml_s de abajo son valores de partida
        # tomados como referencia del paper (unidades convertidas a mL/s);
        # DEBEN calibrarse con el flujo real de cada bomba física para que
        # los tiempos/volúmenes calculados sean correctos. Sin calibrar,
        # el comportamiento sigue siendo funcional (las bombas se siguen
        # encendiendo/apagando en el momento correcto), pero el volumen
        # exacto dosificado y registrado en BD puede no ser preciso.
        # ---------------------------------------------------------------
        self.ph_dosificacion = {
            'volumen_base_ml': 0.5,        # OH_DROP_VOLUME inicial (mL)
            'flujo_bomba_ml_s': 0.438,      # OH_FLOW de referencia del paper (438 µL/s) -- CALIBRAR
            'espera_entre_dosis_s': 60,      # OH_ON_OFF_MILISEC del paper (1 min)
            'dosis_para_duplicar': 10,       # tras 10 dosis seguidas sin recuperar el pH, se duplica
            'volumen_max_ml': 4.0,           # tope del pulso: sin él la duplicación no tenía límite
                                             # (sonda derivada o depósito vacío -> cientos de mL de NaOH)
            'espera_feedback_s': 10,         # tras cada pulso: 10 s de espera y lectura de sensores
        }
        self._ph_estado = {
            'volumen_actual_ml': self.ph_dosificacion['volumen_base_ml'],
            'dosis_consecutivas': 0,
            'bombeando': False,
            'inicio_bombeo': None,
            'ultimo_fin_bombeo': None,
            'total_naoh_ml': 0.0,
            'feedback_hasta': None,          # fin de la ventana de espera de 10 s
            'sensores_antes': None,          # (temp, ph, od600) al iniciar el pulso
            'bloqueado': False,              # True: el pH no responde ni con el pulso máximo
        }

        self.iptg_dosificacion = {
            'volumen_cultivo_ml': 500,       # volumen de cultivo en el biorreactor (paper: 0.5 L)
            'concentracion_stock_mM': 1000,   # concentración del stock de IPTG (típico 1 M) -- AJUSTAR
            'concentracion_final_mM': 1,      # concentración final deseada (paper: 1 mM)
            'flujo_bomba_ml_s': 0.417,        # flujo de la bomba de IPTG -- CALIBRAR
            'volumen_pulso_ml': 1.0,          # cada pulso de IPTG inyecta 1 mL
            'num_pulsos': 1,                  # pulsos de 1 mL por inducción (1 pulso = 1 mL en total)
            'espera_feedback_s': 10,          # tras cada pulso: 10 s de espera y lectura de sensores
        }
        self._iptg_estado = {
            'bombeando': False,
            'inicio_bombeo': None,
            'duracion_s': None,
            'completado': False,
            'pausado_desde': None,  # timestamp si un paro de emergencia interrumpió el bolo
            'pulsos_hechos': 0,
            'total_ml': 0.0,        # mL de IPTG inyectados en el lote
            'espera_hasta': None,   # fin de la ventana de espera de 10 s
            'sensores_antes': None, # (temp, ph, od600) al iniciar el pulso
        }

        self.cosecha_dosificacion = {
            'volumen_cultivo_ml': 500,        # mismo volumen de cultivo
            'flujo_bomba_ml_s': 0.417,        # flujo de la bomba de cosecha -- CALIBRAR
        }
        self._cosecha_estado = {
            'inicio_bombeo': None,
            'duracion_s': None,
            'pausado_desde': None,  # timestamp si un paro de emergencia interrumpió la cosecha
        }

        # --- Sensor de flujo como instrumento de medición y diagnóstico ---
        self.flujo_cfg = {
            # DIGITEN FL-S402B: F(Hz) = 23 · Q(L/min)  →  23 · 60 = 1380 pulsos por litro.
            # Es el valor de la etiqueta: calibrar con probeta (pestaña Bombas y flujo).
            'pulsos_por_litro': 1380.0,
            'rango_min_lpm': 0.3,        # caudal mínimo del sensor según su etiqueta (0.3–10 L/min)
            'tolerancia_pct': 25,        # desviación aceptada entre mL esperados y medidos
            'min_pulsos_verif': 5,       # pulsos esperados mínimos para un veredicto de VOLUMEN
            'min_pulsos_validacion': 20, # pulsos mínimos en una prueba para dar el sensor por VALIDADO
            'sensor_validado': False,    # True solo si una prueba demostró que responde al caudal real
            'bombas_con_sensor': [7],    # relés cuya línea pasa por el sensor: bomba de OD
        }
        self._flow_cbs = []              # cola de (timestamp, callback) de peticiones FLOW
        self._flujo_medicion = {}        # relé -> {'ini': pulsos al iniciar, 'esperado_ml': mL}
        self._flujo_verif = {n: self._verif_vacia() for n in BOMBAS_DOSIFICACION}
        self._prueba_bomba = None        # prueba de bomba en curso (ver iniciar_prueba_bomba)
        self._avisos_pendientes = []     # (relé, texto) que el hilo serial deja para mostrar en la GUI
        self._ultima_telemetria_ts = None
        # --- Resistencia a fallas para pruebas de 24 h ---
        self.respaldo = RespaldoLocal(os.path.join(BASE_DIR, "respaldo_bioreactor"))          # cola CSV si la BD no responde
        self._cultivo = self._cultivo_cargar()   # registro del cultivo (inicio, hitos de etapa) para el reporte
        self._reporte_en_curso = False
        self._puerto_reconexion = None           # último COM usado (para reconectar solo)
        self._reconexion_id = None
        self._serial_perdido = False             # True mientras el COM está caído
        self._sin_datos_avisado = False          # evento 'sin telemetría' ya registrado
        self.EDAD_MAX_TELEMETRIA = 15            # s: más viejo que esto ya no es 'en vivo'
        self._evitar_suspension()
        self.ventana_parametros = None
        self.cargar_parametros()

        self.is_running = True

        self.construir_ui()

        # Iniciar chequeo BD y actualización GUI
        self._drenar_cola_gui()
        self._en_hilo_bd(self._asegurar_esquema_bd)   # agrega columnas que falten (bases antiguas)
        self.chequear_emergencia_periodico()
        self.actualizar_gui_periodica()
        self._vigilar_bombas()

    def construir_ui(self):
        self.configure(fg_color=COLOR_ACERO)

        # ============ BARRA SUPERIOR: panel de instrumentos ============
        top = ctk.CTkFrame(self, height=150, fg_color=COLOR_ACERO_CLARO, corner_radius=0,
                            border_width=0)
        top.pack(fill="x", padx=0, pady=0)

        left = ctk.CTkFrame(top, fg_color="transparent")
        left.pack(side="left", padx=24, pady=14)

        leds = ctk.CTkFrame(left, fg_color=COLOR_ACERO, corner_radius=12)
        leds.pack(pady=(0, 10), ipadx=10, ipady=8)

        self.lbl_arranque = LedIndicador(leds, "ARRANQUE")
        self.lbl_arranque.pack(side="left", padx=10)

        self.lbl_falla = LedIndicador(leds, "FALLA", color_on=COLOR_LED_ALERTA)
        self.lbl_falla.pack(side="left", padx=10)

        self.lbl_emergencia = LedIndicador(leds, "EMERGENCIA", color_on=COLOR_LED_ALERTA)
        self.lbl_emergencia.pack(side="left", padx=10)

        # Se enciende mientras un límite (temperatura/pH) está excedido: el equipo NO se apaga,
        # solo se inhibe el actuador asociado (ver controlar_actuadores_con_datos).
        self.lbl_alarma = LedIndicador(leds, "ALARMA", color_on=COLOR_AMARILLO_PELIGRO)
        self.lbl_alarma.pack(side="left", padx=10)

        # Se enciende (rojo) cuando hay al menos una alerta activa de
        # "bomba sin flujo" (ver WARNING:BOMBA_SIN_FLUJO en hilo_lectura).
        self.lbl_flujo = LedIndicador(leds, "FLUJO", color_on=COLOR_LED_ALERTA)
        self.lbl_flujo.pack(side="left", padx=10)

        # Display tipo "panel digital" para la última lectura
        display = ctk.CTkFrame(left, fg_color=COLOR_DIGITAL_FONDO, corner_radius=10,
                                border_width=1, border_color=COLOR_ACERO_BORDE)
        display.pack(fill="x")
        self.lbl_ultimo = ctk.CTkLabel(display, text="T=--.- °C   pH=--.--   OD600=-.---",
                                       font=(FUENTE_DIGITAL, 16, "bold"),
                                       text_color=COLOR_DIGITAL_TEXTO)
        self.lbl_ultimo.pack(padx=14, pady=8)

        # Segunda línea del panel digital: estado del sensor de flujo
        # (volumen acumulado desde que arrancó el Arduino). Se actualiza
        # con el polling periódico de FLOW en actualizar_gui_periodica.
        self.lbl_flujo_info = ctk.CTkLabel(display, text="Flujo: --- pulsos (---.- mL acum)",
                                           font=(FUENTE_DIGITAL, 12), text_color=COLOR_TEXTO_SUAVE)
        self.lbl_flujo_info.pack(padx=14, pady=(0, 8))

        center = ctk.CTkFrame(top, fg_color="transparent")
        center.pack(side="left", expand=True, padx=40)

        puerto_frame = ctk.CTkFrame(center, fg_color=COLOR_ACERO, corner_radius=12)
        puerto_frame.pack(pady=8, ipadx=8, ipady=6)

        ctk.CTkLabel(puerto_frame, text="PUERTO SERIAL", font=(FUENTE, 11, "bold"),
                     text_color=COLOR_TEXTO_SUAVE).pack(side="left", padx=(10, 6))
        self.puerto_combo = ttk.Combobox(puerto_frame, textvariable=self.puerto_var, state="readonly", width=10)
        self.puerto_combo.pack(side="left", padx=5)
        self.refrescar_puertos()

        self.btn_conectar = ctk.CTkButton(puerto_frame, text="Conectar", width=100, corner_radius=10,
                                          fg_color=COLOR_VERDE, hover_color=COLOR_VERDE_HOVER,
                                          command=self.conectar)
        self.btn_conectar.pack(side="left", padx=5)

        self.btn_desconectar = ctk.CTkButton(puerto_frame, text="Desconectar", width=100, corner_radius=10,
                                            fg_color=COLOR_ACERO_BORDE, hover_color="#4a5266",
                                            command=self.desconectar, state="disabled")
        self.btn_desconectar.pack(side="left", padx=5)

        self.lbl_etapa = ctk.CTkLabel(center, text="ETAPA: READY", font=(FUENTE, 20, "bold"),
                                      text_color=COLOR_AMARILLO_PELIGRO)
        self.lbl_etapa.pack(pady=(10, 0))

        right = ctk.CTkFrame(top, fg_color="transparent")
        right.pack(side="right", padx=24)

        # Franja de peligro (rayas amarillo/negro) alrededor del botón de paro
        franja = ctk.CTkFrame(right, fg_color=COLOR_AMARILLO_PELIGRO, corner_radius=12)
        franja.pack(pady=(0, 6))
        franja_interior = ctk.CTkFrame(franja, fg_color=COLOR_NEGRO_PELIGRO, corner_radius=9)
        franja_interior.pack(padx=3, pady=3)
        self.btn_emerg = ctk.CTkButton(franja_interior, text="⏻ PARO EMERGENCIA", fg_color="#d32f2f",
                                      hover_color="#b71c1c", width=170, height=42, corner_radius=8,
                                      font=(FUENTE, 13, "bold"), command=self.paro_emergencia)
        self.btn_emerg.pack(padx=4, pady=4)

        botonera_right = ctk.CTkFrame(right, fg_color="transparent")
        botonera_right.pack()

        self.btn_reanudar = ctk.CTkButton(botonera_right, text="Reanudar", fg_color=COLOR_VERDE,
                                         hover_color=COLOR_VERDE_HOVER, width=140, corner_radius=10,
                                         command=self.reanudar, state="disabled")
        self.btn_reanudar.pack(pady=4)

        self.btn_iniciar_cultivo = ctk.CTkButton(botonera_right, text="Iniciar Cultivo", fg_color=COLOR_AZUL,
                                                hover_color=COLOR_AZUL_HOVER, width=140, corner_radius=10,
                                                command=self.iniciar_cultivo, state="disabled")
        self.btn_iniciar_cultivo.pack(pady=4)

        self.btn_calibracion = ctk.CTkButton(botonera_right, text="Calibración de Sensores", fg_color="#7b1fa2",
                                            hover_color="#6a1b9a", width=140, corner_radius=10,
                                            command=self.abrir_calibracion, state="disabled")
        self.btn_calibracion.pack(pady=4)

        self.btn_consultar_flujo = ctk.CTkButton(botonera_right, text="Consultar Flujo", fg_color=COLOR_PANEL,
                                                 hover_color="#1c3a66", width=140, corner_radius=10,
                                                 command=self.consultar_flujo, state="disabled")
        self.btn_consultar_flujo.pack(pady=4)

        self.btn_parametros = ctk.CTkButton(botonera_right, text="Parámetros y Diagnóstico", fg_color="#00796b",
                                            hover_color="#00695c", width=140, corner_radius=10,
                                            command=self.abrir_parametros)
        self.btn_parametros.pack(pady=4)

        self.btn_reporte = ctk.CTkButton(botonera_right, text="Generar Reporte", fg_color="#455a64",
                                         hover_color="#37474f", width=140, corner_radius=10,
                                         command=self._dialogo_reporte)
        self.btn_reporte.pack(pady=4)

        self.lbl_reles = ctk.CTkLabel(top, text="Relés: --- | Bombas: ---", font=(FUENTE_DIGITAL, 11),
                                      text_color=COLOR_TEXTO_SUAVE)
        self.lbl_reles.pack(anchor="center", pady=(0, 6))

        # ============ CUERPO: P&ID (izquierda) + tendencias (derecha) ============
        cuerpo = ctk.CTkFrame(self, fg_color=COLOR_ACERO, corner_radius=0)
        cuerpo.pack(fill="both", expand=True, padx=10, pady=(10, 0))

        # El P&ID conserva un ancho mínimo fijo (para que el esquema no se
        # deforme demasiado) pero ahora sí crece en altura con la ventana,
        # y su propio canvas se reescala internamente (ver PIDDiagram).
        self.pid = PIDDiagram(cuerpo, width=460)
        self.pid.pack(side="left", fill="y", padx=(0, 10))
        self.pid.pack_propagate(False)

        graph_frame = ctk.CTkFrame(cuerpo, fg_color=COLOR_ACERO_CLARO, corner_radius=18,
                                    border_width=2, border_color=COLOR_ACERO_BORDE)
        graph_frame.pack(side="left", fill="both", expand=True)

        plt.style.use("dark_background")
        self.fig, (self.ax_temp, self.ax_ph, self.ax_od) = plt.subplots(3, 1, figsize=(14, 10), sharex=True)
        self.fig.patch.set_facecolor(COLOR_ACERO_CLARO)
        for ax in (self.ax_temp, self.ax_ph, self.ax_od):
            ax.set_facecolor(COLOR_ACERO)
        self.canvas = FigureCanvasTkAgg(self.fig, master=graph_frame)
        # fill="both" + expand=True hace que el widget de Tk (y por lo tanto
        # la figura de matplotlib vía su resize_event) crezca junto con la
        # ventana en vez de quedarse recortado al tamaño inicial.
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=10, pady=10)

        self.ax_temp.set_title("Temperatura (°C)", color=COLOR_TEXTO_SUAVE)
        self.ax_ph.set_title("pH", color=COLOR_TEXTO_SUAVE)
        self.ax_od.set_title("OD600", color=COLOR_TEXTO_SUAVE)

        self.ax_temp.set_ylim(30, 45)
        self.ax_ph.set_ylim(5.0, 9.0)
        self.ax_od.set_ylim(0.0, 3.5)

        self.ax_temp.grid(True, color=COLOR_ACERO_BORDE, alpha=0.4)
        self.ax_ph.grid(True, color=COLOR_ACERO_BORDE, alpha=0.4)
        self.ax_od.grid(True, color=COLOR_ACERO_BORDE, alpha=0.4)

        # ============ BARRA DE ESTADO INFERIOR ============
        status_bar = ctk.CTkFrame(self, fg_color=COLOR_ACERO_CLARO, corner_radius=0, height=32)
        status_bar.pack(fill="x", side="bottom")

        self.lbl_conexion_bd = ctk.CTkLabel(status_bar, text="●  BD: conectando...", font=(FUENTE, 11),
                                            text_color=COLOR_AMARILLO_PELIGRO)
        self.lbl_conexion_bd.pack(side="left", padx=16, pady=4)

        self.lbl_reloj = ctk.CTkLabel(status_bar, text="--:--:--", font=(FUENTE_DIGITAL, 11),
                                      text_color=COLOR_TEXTO_SUAVE)
        self.lbl_reloj.pack(side="right", padx=16, pady=4)

        self._tick_reloj()

    def _tick_reloj(self):
        """Reloj de la barra de estado con hora de Tijuana (referencia visual constante,
        útil para saber de un vistazo si la app sigue viva)."""
        if not self.is_running or not self.winfo_exists():
            return
        ahora = datetime.now(TZ_TIJUANA).strftime("%H:%M:%S")
        self.lbl_reloj.configure(text=ahora)
        self._after_ids['reloj'] = self.after(1000, self._tick_reloj)

    def refrescar_puertos(self):
        puertos = [p.device for p in serial.tools.list_ports.comports()]
        self.puerto_combo['values'] = puertos
        if puertos:
            self.puerto_combo.current(0)
            self.puerto_var.set(puertos[0])

    def conectar(self, silencioso=False):
        """silencioso=True: reconexión automática (sin ventanas emergentes)."""
        if self.serial and self.serial.is_open:
            if not silencioso:
                mostrar_info(self, "Info", "Ya está conectado")
            return

        puerto = self.puerto_var.get()
        if not puerto:
            if not silencioso:
                mostrar_aviso(self, "Puerto", "Selecciona un puerto")
            return

        try:
            self.serial = serial.Serial(puerto, 9600, timeout=1, write_timeout=2)
            time.sleep(2)
            self._puerto_reconexion = puerto
            if self._reconexion_id is not None:
                try:
                    self.after_cancel(self._reconexion_id)
                except Exception:
                    pass
                self._reconexion_id = None
            if self._serial_perdido:
                self._serial_perdido = False
                self._sin_datos_avisado = False
                self._en_hilo_bd(self.registrar_evento_bd, f"Serial {puerto} reconectado: el registro continúa")

            self.btn_conectar.configure(state="disabled")
            self.btn_desconectar.configure(state="normal")
            self.btn_iniciar_cultivo.configure(state="normal")
            self.btn_calibracion.configure(state="normal")
            self.btn_consultar_flujo.configure(state="normal")

            self.lbl_etapa.configure(text="ETAPA: CONECTADO")
            self.lbl_ultimo.configure(text="T=--.- °C   pH=--.--   OD600=-.--- (conectando...)")

            self.lbl_arranque.set_estado(True)

            self.lbl_falla.set_estado(False)
            threading.Thread(target=self.hilo_lectura, args=(self.serial,), daemon=True).start()

            # Dar tiempo al Arduino a reiniciar (bootloader) antes de sincronizar calibración
            self.after(2500, self.sincronizar_calibracion_inicial)

            if not silencioso:
                mostrar_info(self, "Éxito", f"Conectado a {puerto}")

        except Exception as e:
            self.serial = None
            if silencioso:
                print(f"[RECONEXIÓN] {puerto} aún no disponible: {e}")
            else:
                self.lbl_falla.set_estado(True)
                mostrar_error(self, "Error", f"Fallo al conectar:\n{e}")

    def desconectar(self, manual=True):
        if manual:
            # El usuario pidió desconectar: no reconectar solo.
            self._puerto_reconexion = None
            self._serial_perdido = False
            if self._reconexion_id is not None:
                try:
                    self.after_cancel(self._reconexion_id)
                except Exception:
                    pass
                self._reconexion_id = None
        if self.serial and self.serial.is_open:
            try:
                self.serial.close()
            except Exception as e:
                print(f"[SERIAL] Error al cerrar el puerto: {e}")
        self.serial = None

        self.btn_conectar.configure(state="normal")
        self.btn_desconectar.configure(state="disabled")
        self.btn_iniciar_cultivo.configure(state="disabled")
        self.btn_calibracion.configure(state="disabled")
        self.btn_consultar_flujo.configure(state="disabled")
        self.lbl_etapa.configure(text="ETAPA: DESCONECTADO")
        self.lbl_ultimo.configure(text="T=--.- °C   pH=--.--   OD600=-.---")
        self.lbl_flujo_info.configure(text="Flujo: --- pulsos (---.- mL acum)")
        self.lbl_flujo.set_estado(False)
        with self.flujo_lock:
            self.alertas_flujo.clear()
            self.alertas_flujo_avisadas.clear()

        self.lbl_arranque.set_estado(False)

        if self.ventana_calibracion is not None and self.ventana_calibracion.winfo_exists():
            self.ventana_calibracion.destroy()

    def hilo_lectura(self, puerto_serie):
        """Lee la conexión 'puerto_serie' mientras siga siendo la vigente (self.serial)."""
        print("Hilo de lectura iniciado - esperando datos...")
        try:
            puerto_serie.reset_input_buffer()
            puerto_serie.reset_output_buffer()
            print("[BUFFER LIMPIO AL INICIO]")
        except Exception as e:
            print(f"[SERIAL] No se pudo limpiar el buffer: {e}")

        while self.serial is puerto_serie and puerto_serie.is_open and self.is_running:
            try:
                if puerto_serie.in_waiting > 0:
                    linea_original = puerto_serie.readline().decode('ascii', errors='ignore').strip()
                    print(f"[RAW recibido] {linea_original}")

                    # OJO: este filtro de frases (con espacios) debe evaluarse
                    # ANTES de quitar espacios. Antes se quitaban los espacios
                    # primero y luego se buscaba "Rangos seguridad"/"FUERA
                    # RANGO" (con espacio) en el resultado -- esas frases
                    # jamás podían coincidir. Ahora mismo el firmware actual
                    # tampoco emite esos mensajes, pero se deja el orden
                    # correcto por si se reintroducen.
                    if (not any(c.isdigit() for c in linea_original)
                            or "Bioreactor iniciado" in linea_original
                            or "Formato:" in linea_original
                            or "Comandos:" in linea_original
                            or "Rangos seguridad" in linea_original
                            or "FUERA RANGO" in linea_original):
                        print("[IGNORADO - línea de texto/setup o mensaje de error]")
                        continue

                    linea = linea_original.replace(" ", "")  # Quitar espacios para el parseo numérico

                    # --- Respuestas del subsistema de calibración ---
                    if linea.startswith("RAW:PH:"):
                        try:
                            resto = linea[len("RAW:PH:"):]
                            ph_parte, od_parte = resto.split(",OD:")
                            v_ph = float(ph_parte)
                            v_od = float(od_parte)
                            with self.raw_lock:
                                self.ultimo_raw = (v_ph, v_od, time.time())
                            print(f"[RAW] pH={v_ph:.4f}V OD={v_od:.4f}V")
                        except Exception as e:
                            print(f"[ERROR PARSEO RAW] {e}")
                        continue

                    if linea.startswith("CAL:PH:"):
                        try:
                            s, i = linea[len("CAL:PH:"):].split(",")
                            self.calibracion_actual['ph'] = {'slope': float(s), 'intercept': float(i)}
                            print(f"[CAL] pH slope={s} intercept={i}")
                        except Exception as e:
                            print(f"[ERROR PARSEO CAL:PH] {e}")
                        continue

                    if linea.startswith("CAL:OD:"):
                        try:
                            s, i = linea[len("CAL:OD:"):].split(",")
                            self.calibracion_actual['od'] = {'slope': float(s), 'intercept': float(i)}
                            print(f"[CAL] OD slope={s} intercept={i}")
                        except Exception as e:
                            print(f"[ERROR PARSEO CAL:OD] {e}")
                        continue

                    if linea.startswith("BLANKOD:") or linea.startswith("OK:BLANKOD:"):
                        try:
                            valor = linea.split("BLANKOD:")[-1]
                            v0 = float(valor)
                            with self.raw_lock:
                                self.ultimo_blank_od = (v0, time.time())
                            print(f"[CAL] Blanco OD (od_v0) = {v0:.4f} V")
                        except Exception as e:
                            print(f"[ERROR PARSEO BLANKOD] {e}")
                        continue

                    if linea.startswith("CAL:TEMP:"):
                        try:
                            offset = float(linea[len("CAL:TEMP:"):])
                            self.calibracion_actual['temp'] = {'offset': offset}
                            print(f"[CAL] Temp offset={offset}")
                        except Exception as e:
                            print(f"[ERROR PARSEO CAL:TEMP] {e}")
                        continue

                    if linea.startswith("WARNING:BOMBA_SIN_FLUJO:RELE:"):
                        try:
                            num = int(linea.split("RELE:")[-1])
                            # Con un solo sensor, el firmware ve 'sin pulsos' en las bombas de las
                            # líneas que NO pasan por él (p. ej. la cosecha, que dura minutos): eso
                            # no es una falla. Y si el sensor no está validado a este caudal, tampoco.
                            if num in self.flujo_cfg['bombas_con_sensor'] and self.flujo_cfg['sensor_validado']:
                                with self.flujo_lock:
                                    self.alertas_flujo[num] = time.time()
                                print(f"[FLUJO][ADVERTENCIA] Bomba en relé {num} sin flujo detectado")
                            else:
                                print(f"[FLUJO][info] Aviso del firmware ignorado para el relé {num} "
                                      "(sin sensor en esa línea o sensor no validado)")
                        except Exception as e:
                            print(f"[ERROR PARSEO WARNING FLUJO] {e}")
                        continue

                    if linea.startswith("FLOW:PULSOS:"):
                        try:
                            resto = linea[len("FLOW:PULSOS:"):]
                            pulsos_parte, litros_parte = resto.split(",LITROS_ACUM:")
                            pulsos_n = int(pulsos_parte)
                            cb = None
                            with self.flujo_lock:
                                self.flujo_pulsos = pulsos_n
                                # Litros con el factor K calibrado en la app (el del firmware es fijo).
                                self.flujo_litros_acum = pulsos_n / max(self.flujo_cfg['pulsos_por_litro'], 1e-9)
                                ahora_f = time.time()
                                while self._flow_cbs and ahora_f - self._flow_cbs[0][0] > 3.0:
                                    self._flow_cbs.pop(0)   # respuesta que nunca llegó
                                if self._flow_cbs:
                                    cb = self._flow_cbs.pop(0)[1]
                            if cb:
                                cb(pulsos_n)
                            print(f"[FLUJO] {pulsos_parte} pulsos")
                        except Exception as e:
                            print(f"[ERROR PARSEO FLOW] {e}")
                        continue

                    if linea.startswith("OK:CAL") or linea.startswith("ERROR"):
                        print(f"[RESPUESTA CAL] {linea}")
                        continue

                    if ',' in linea and len(linea.split(',')) == 3:
                        partes = linea.split(',')
                        if all(p.replace('.', '', 1).replace('-', '', 1).isdigit() for p in partes):
                            try:
                                temp = float(partes[0])
                                ph = float(partes[1])
                                od600 = float(partes[2])

                                print(f"[DATOS PARSEADOS] T: {temp:.2f} | pH: {ph:.2f} | OD600: {od600:.3f}")

                                with self.datos_lock:
                                    self.ultimos_datos = (temp, ph, od600)
                                    self._ultima_telemetria_ts = time.time()
                                    self.datos["tiempo"].append(datetime.now())
                                    self.datos["temperatura"].append(temp)
                                    self.datos["ph"].append(ph)
                                    self.datos["od600"].append(od600)
                                    self._contar_od_consecutivas(od600)

                                    if len(self.datos["tiempo"]) > 200:
                                        for k in self.datos:
                                            self.datos[k] = self.datos[k][-200:]

                            except ValueError as ve:
                                print(f"[ERROR PARSEO] {ve}")
                        else:
                            print("[FORMATO NO NUMÉRICO]")
                    else:
                        print("[LÍNEA NO VÁLIDA - no tiene 3 partes]")
            except Exception as e:
                print(f"[ERROR GRAVE EN LECTURA] {e}")
                # Antes, al salir de este bucle (cable desconectado, puerto
                # cerrado por el SO, etc.) self.serial quedaba con una
                # referencia a un objeto muerto y la GUI seguía mostrando
                # "conectado": los botones no se reseteaban y no había forma
                # limpia de reconectar sin reiniciar toda la app. Ahora se
                # agenda la limpieza en el hilo principal (aquí no es seguro
                # tocar widgets de Tkinter, este es un hilo secundario).
                self._avisar_serial_caido(puerto_serie)
                break
            time.sleep(0.05)

    def _avisar_serial_caido(self, puerto_serie):
        """Seguro desde cualquier hilo: deja el aviso en la cola que vacía el hilo principal.
        NO usar self.after() desde el hilo serial: lanza 'main thread is not in main loop' y la
        reconexión automática nunca llegaba a ejecutarse."""
        if self.is_running:
            self._cola_gui.put((self._manejar_desconexion_inesperada, puerto_serie))

    def _escribir_serial(self, datos):
        """Escribe al Arduino sin propagar errores: un USB desconectado no debe romper el control."""
        puerto_serie = self.serial
        if not (puerto_serie and puerto_serie.is_open):
            return False
        try:
            puerto_serie.write(datos)
            return True
        except Exception as e:
            print(f"[SERIAL] Error al escribir: {e}")
            self._avisar_serial_caido(puerto_serie)
            return False

    def _manejar_desconexion_inesperada(self, puerto_serie=None):
        """Corre en el hilo principal (agendado desde hilo_lectura). Limpia la
        conexión SIN ventana emergente (la prueba corre sin nadie enfrente),
        deja constancia en la tabla 'eventos' (visible en el SCADA) y empieza
        a reintentar el mismo COM cada 5 s hasta que vuelva."""
        if not self.winfo_exists():
            return
        # Si self.serial ya es None fue una desconexión manual: nada que hacer. Si es otro
        # objeto, el aviso es de una conexión anterior ya reemplazada.
        if self.serial is None or (puerto_serie is not None and puerto_serie is not self.serial):
            return
        puerto = self._puerto_reconexion or self.puerto_var.get()
        self.desconectar(manual=False)
        self._puerto_reconexion = puerto
        self._serial_perdido = True
        self.lbl_falla.set_estado(True)
        self.lbl_etapa.configure(text="ETAPA: SERIAL PERDIDO - reconectando...")
        self._en_hilo_bd(self.registrar_evento_bd,
                         f"Serial {puerto} perdido: sin telemetría. Reintentando cada 5 s "
                         "(el Arduino apaga los relés a los 10 s sin comandos)")
        if self._reconexion_id is None:
            self._reconexion_id = self.after(5000, self._reconexion_auto)

    def _reconexion_auto(self):
        self._reconexion_id = None
        if not self.is_running or self.serial is not None or not self._puerto_reconexion:
            return
        try:
            puertos = [p.device for p in serial.tools.list_ports.comports()]
            if self._puerto_reconexion in puertos:
                self.puerto_var.set(self._puerto_reconexion)
                self.conectar(silencioso=True)
        except Exception as e:
            print(f"[RECONEXIÓN] Error: {e}")
        if self.serial is None and self.is_running:
            self._reconexion_id = self.after(5000, self._reconexion_auto)

    def _evitar_suspension(self):
        """Impide que el equipo se suspenda Y que la pantalla se apague mientras la app corre:
        Windows con SetThreadExecutionState (sistema + pantalla; se reafirma cada minuto por si
        otro programa lo limpia) y macOS con 'caffeinate -d -i' atado al proceso. Sin efecto en
        otros SO."""
        try:
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        except Exception:
            pass
        if sys.platform == "darwin" and getattr(self, "_caffeinate", None) is None:
            try:
                import subprocess
                self._caffeinate = subprocess.Popen(["caffeinate", "-d", "-i", "-w", str(os.getpid())])
            except Exception:
                self._caffeinate = False
        if getattr(self, "is_running", True):
            try:
                self.after(60000, self._evitar_suspension)
            except Exception:
                pass

    def _telemetria_fresca(self):
        ts = self._ultima_telemetria_ts
        return ts is not None and (time.time() - ts) <= self.EDAD_MAX_TELEMETRIA

    def actualizar_gui_periodica(self):
        """Ciclo principal (cada 5 s). Se reprograma SIEMPRE, aunque un ciclo falle."""
        if not self.is_running:
            return
        try:
            self._ciclo_gui()
        except Exception:
            import traceback
            print("[CICLO] Error en el ciclo de control (se reintenta en 5 s):")
            traceback.print_exc()
        finally:
            if self.is_running:
                self._after_ids['gui'] = self.after(5000, self.actualizar_gui_periodica)

    def _ciclo_gui(self):
        with self.datos_lock:
            if self.ultimos_datos and self._telemetria_fresca():
                temp, ph, od600 = self.ultimos_datos
                if self._sin_datos_avisado:
                    self._sin_datos_avisado = False
                    self._en_hilo_bd(self.registrar_evento_bd, "Telemetría restablecida")
                self.controlar_actuadores_con_datos(temp, ph, od600)
                self.actualizar_grafica()
                self.lbl_ultimo.configure(text=f"T={temp:.1f} °C   pH={ph:.2f}   OD600={od600:.3f}")
                self.lbl_falla.set_estado(self._falla_temp or self._falla_ph)

                self._lanzar_guardado(temp, ph, od600)
            elif self.ultimos_datos:
                # Dato viejo (COM caído o Arduino colgado): NO se usa para
                # controlar ni se guarda como si fuera en vivo. El SCADA lo
                # verá OFFLINE, que es la verdad.
                edad = time.time() - (self._ultima_telemetria_ts or time.time())
                self.lbl_ultimo.configure(text=f"SIN DATOS NUEVOS hace {edad:.0f} s (último: "
                                               f"T={self.ultimos_datos[0]:.1f} pH={self.ultimos_datos[1]:.2f})")
                self.lbl_falla.set_estado(True)
                # Sin lecturas no se puede controlar la temperatura: calefactor APAGADO. Antes se
                # quedaba en su último estado (el sondeo FLOW mantiene vivo el watchdog).
                self.ctrl_calefactor.reset()
                if self.rele_estados[1]:
                    print("[SEGURIDAD] Sin telemetría: se apaga el calefactor")
                    self.rele_estados[1] = False
                self._enviar_estado_reles()
                if not self._sin_datos_avisado and not self._serial_perdido:
                    self._sin_datos_avisado = True
                    self._en_hilo_bd(self.registrar_evento_bd,
                                     f"Sin telemetría del Arduino desde hace {edad:.0f} s (COM abierto)")
            else:
                print("Aún no hay datos nuevos para graficar...")

        # El P&ID se refresca siempre, haya o no datos nuevos del Arduino,
        # para reflejar de inmediato cambios manuales (paro/reanudar/cultivo).
        self.pid.actualizar_estado(self.rele_estados)

        # --- Sensor de flujo: monitoreo (LED + volumen acumulado) y
        # control (limpieza de alertas de relés ya apagados, aviso
        # emergente una sola vez por alerta nueva) ---
        with self.flujo_lock:
            # Una alerta solo tiene sentido mientras el relé que la generó
            # sigue encendido; si Python ya lo apagó (o el firmware lo
            # apagó por watchdog/paro), se limpia sola en vez de quedar
            # pegada indefinidamente.
            for num in list(self.alertas_flujo.keys()):
                if not self.rele_estados.get(num, False):
                    self.alertas_flujo.pop(num, None)
                    self.alertas_flujo_avisadas.discard(num)

            hay_alerta_activa = bool(self.alertas_flujo)
            pulsos = self.flujo_pulsos
            litros = self.flujo_litros_acum
            nuevas_alertas = [n for n in self.alertas_flujo if n not in self.alertas_flujo_avisadas]
            for n in nuevas_alertas:
                self.alertas_flujo_avisadas.add(n)

        self.lbl_flujo.set_estado(hay_alerta_activa)
        probs = [BOMBAS_DOSIFICACION[n][0] for n, v in self._flujo_verif.items()
                 if v['veredicto'] in ('SIN FLUJO', 'FUERA DE TOLERANCIA')]
        extra = f"  ⚠ verificar: {', '.join(probs)}" if probs else ""
        self.lbl_flujo_info.configure(text=f"Flujo: {pulsos} pulsos ({litros * 1000:.1f} mL acum){extra}")
        while self._avisos_pendientes:
            _num, _txt = self._avisos_pendientes.pop(0)
            mostrar_aviso_sin_bloqueo(self, "Verificación de dosificación", _txt)
        with self.datos_lock:
            ud = self.ultimos_datos
        self.pid.actualizar_lecturas(
            temp=ud[0] if ud else None, ph=ud[1] if ud else None, od600=ud[2] if ud else None,
            flujo_alerta=hay_alerta_activa, litros=litros)

        for num in nuevas_alertas:
            nombre_bomba = self.RELES_DOSIFICACION.get(num, f"Relé {num}")
            mensaje_alerta = (
                f"Sin flujo detectado en bomba de {nombre_bomba} (relé {num}) "
                "después de varios segundos encendida"
            )
            mostrar_aviso_sin_bloqueo(
                self, "Bomba sin flujo",
                f"No se detectó flujo en la bomba de {nombre_bomba} (relé {num}) después de "
                "varios segundos encendida.\n\nRevisa que la manguera no esté doblada, que el "
                "reservorio no esté vacío, y que la bomba no esté atascada."
            )
            self._en_hilo_bd(self.registrar_evento_bd, mensaje_alerta)

        # Polling: pide el estado de flujo actualizado para el próximo
        # ciclo (respuesta asíncrona, la procesa hilo_lectura). Mismo
        # patrón que el resto de la telemetría periódica.
        if self.serial and self.serial.is_open:
            self.solicitar_flujo()

    def get_db_conn(self):
        """Devuelve una conexión persistente y viva a la BD, reconectando
        automáticamente si el servidor la cerró (evita el error 2013 'Lost
        connection' y el churn de abrir/cerrar un socket por cada operación)."""
        if self.db_conn is not None:
            try:
                self.db_conn.ping(reconnect=False)
                return self.db_conn
            except Exception as e:
                print(f"[BD] Conexión perdida, reconectando: {e}")
                self.db_conn = None
        # Tras un fallo se espera 10 s: sin esto cada tarea gastaba su propio intento de 8 s.
        if time.time() - self._ts_fallo_bd < 10:
            return None
        try:
            self.db_conn = conectar_db()
        except Exception as e:
            print(f"[BD] No se pudo reconectar: {e}")
            self.db_conn = None
        if self.db_conn is None:
            self._ts_fallo_bd = time.time()
        return self.db_conn

    def _en_hilo_bd(self, func, *args, callback=None, clave=None, **kwargs):
        """Ejecuta func(*args, **kwargs) en un hilo aparte, protegido con
        self.db_lock, para que una BD lenta o caída (Clever Cloud, corte de
        red, etc.) nunca congele la GUI del control físico -- antes todas
        las operaciones de MySQL corrían síncronas dentro de callbacks de
        Tkinter (.after()), y con connect_timeout=30 en conectar_db() un
        problema de red podía dejar la ventana de control (incluido el
        botón de PARO EMERGENCIA) sin responder hasta 30s, de forma
        repetida cada 3-5s.

        Si se pasa 'callback', su resultado se agenda con self.after(0, ...)
        para que corra en el hilo principal -- ahí sí es seguro tocar
        widgets de Tkinter. func() en sí NO debe tocar widgets directamente
        porque corre en un hilo secundario. Con 'clave', no se lanza otra tarea
        igual mientras la anterior no termine."""
        if clave is not None:
            if clave in self._tareas_bd:
                return
            self._tareas_bd.add(clave)

        def _tarea():
            resultado = None
            try:
                with self.db_lock:
                    resultado = func(*args, **kwargs)
            except Exception as e:
                print(f"[BD hilo] Error ejecutando {getattr(func, '__name__', func)}: {e}")
            finally:
                self._tareas_bd.discard(clave)
            if callback is not None and self.is_running:
                # NO se llama self.after() desde este hilo: DashboardApp es una segunda raíz de Tk
                # (creada dentro del mainloop de LoginApp) y Tkinter lanza "main thread is not in main
                # loop" al hacerlo. En su lugar se deja el resultado en una cola que el hilo principal
                # vacía cada 100 ms (ver _drenar_cola_gui).
                self._cola_gui.put((callback, resultado))
        threading.Thread(target=_tarea, daemon=True).start()

    def _drenar_cola_gui(self):
        """Corre en el hilo principal: ejecuta los callbacks que dejaron los hilos de BD."""
        if not self.is_running:
            return
        try:
            while True:
                callback, resultado = self._cola_gui.get_nowait()
                try:
                    callback(resultado)
                except Exception as e:
                    print(f"[GUI] Error en callback de BD: {e}")
        except queue.Empty:
            pass
        self._after_ids['cola_gui'] = self.after(100, self._drenar_cola_gui)

    def _asegurar_esquema_bd(self):
        """Corre en un hilo de BD al abrir el dashboard: si la base viene de una versión anterior,
        agrega las columnas que falten (rele7, flujo_*, etc.) para que el guardado no falle."""
        conn = self.get_db_conn()
        if not conn:
            return
        try:
            for mensaje in migrar_esquema(conn):
                print(f"[BD] Migración automática: {mensaje}")
        except Exception as e:
            print(f"[BD] No se pudo verificar el esquema: {e}")

    def _lanzar_guardado(self, temp, ph, od600):
        """Un solo guardado a la vez. Si el anterior sigue ocupado (BD lenta o caída), la lectura va
        directo al CSV con su hora real, en vez de apilar un hilo más."""
        fecha = datetime.now(TZ_TIJUANA).strftime("%Y-%m-%d %H:%M:%S")
        if "guardar" in self._tareas_bd:
            self._respaldar_lectura(temp, ph, od600, fecha)
            return
        self._en_hilo_bd(self.guardar_en_bd, temp, ph, od600, fecha,
                         callback=self._actualizar_led_bd, clave="guardar")

    @_con_candado_bd
    def guardar_en_bd(self, temp, ph, od600, fecha=None):
        """Inserta una lectura en datos_bioreactor. NO debe tocar widgets de
        Tkinter: se ejecuta en un hilo aparte (ver _en_hilo_bd). Devuelve un
        string de estado ('sin_conexion' | 'ok' | 'error') que el llamador
        usa para actualizar el LED de BD desde el hilo principal."""
        conn = self.get_db_conn()
        if not conn:
            print("[BD] No se pudo conectar para guardar -> respaldo local")
            self._respaldar_lectura(temp, ph, od600, fecha)
            return "sin_conexion"

        try:
            cursor = conn.cursor()
            query = """
            INSERT INTO datos_bioreactor (
                fecha_hora,
                temperatura, ph, od600,
                rele1, rele2, rele3, rele4, rele5, rele6, rele7,
                bomba_ph_on, bomba_iptg_on, bomba_cosecha_on,
                sistema_funcionando,
                flujo_pulsos, flujo_litros_acum, flujo_alerta
            ) VALUES (
                %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s,
                %s, %s, %s
            )
            """
            # Se manda la hora de Tijuana explícita (naive) para que coincida
            # con lo que espera web/db.py al calcular ONLINE/OFFLINE. Si se
            # deja que MySQL use su DEFAULT CURRENT_TIMESTAMP (normalmente
            # UTC en Clever Cloud), el dashboard web queda marcado OFFLINE
            # aunque sí lleguen datos nuevos.
            fecha_hora_tijuana = fecha or datetime.now(TZ_TIJUANA).strftime("%Y-%m-%d %H:%M:%S")

            # Snapshot del estado de flujo bajo su propio lock (lo llena
            # hilo_lectura de forma asíncrona -- ver WARNING:BOMBA_SIN_FLUJO
            # y FLOW:PULSOS en ese método). Así el dashboard web puede
            # mostrar lo mismo que ya ves en el LED "FLUJO" del escritorio.
            with self.flujo_lock:
                flujo_pulsos_snap = self.flujo_pulsos
                flujo_litros_snap = self.flujo_litros_acum
                flujo_alerta_snap = 1 if self.alertas_flujo else 0

            valores = (
                fecha_hora_tijuana,
                temp, ph, od600,
                int(self.rele_estados.get(1, 0)),
                int(self.rele_estados.get(2, 0)),
                int(self.rele_estados.get(3, 0)),
                int(self.rele_estados.get(4, 0)),
                int(self.rele_estados.get(5, 0)),
                int(self.rele_estados.get(6, 0)),
                int(self.rele_estados.get(7, 0)),
                int(self.bomba_ph),
                int(self.bomba_iptg),
                int(self.bomba_cosecha),
                0 if self.emergencia else 1,
                flujo_pulsos_snap, flujo_litros_snap, flujo_alerta_snap
            )
            print(f"[BD] Ejecutando INSERT con valores: {valores}")
            try:
                cursor.execute(query, valores)
            except pymysql.MySQLError as e:
                # Base creada con la versión anterior (6 relés): se guarda sin la columna rele7.
                if not (e.args and e.args[0] == 1054 and "rele7" in str(e)):
                    raise
                print("[BD] Aviso: datos_bioreactor no tiene la columna rele7; se guarda sin ella. "
                      "Ejecuta inicializar_bd.py para agregarla.")
                query_old = query.replace("rele6, rele7,", "rele6,").replace(
                    "%s, %s, %s, %s, %s, %s, %s,", "%s, %s, %s, %s, %s, %s,", 1)
                cursor.execute(query_old, valores[:10] + valores[11:])
            conn.commit()
            print(f"[BD] Guardado OK - filas afectadas: {cursor.rowcount}")
            if self.respaldo.pendientes:
                self.respaldo.reintentar_pendientes(self.get_db_conn)
            return "ok"
        except Exception as e:
            print(f"[ERROR BD Guardado] Tipo: {type(e).__name__}")
            print(f"[ERROR BD Guardado] Mensaje: {str(e)}")
            import traceback
            traceback.print_exc()
            # Se invalida la conexión para forzar una reconexión limpia en el
            # próximo ciclo, en vez de seguir usando un socket ya roto.
            self.db_conn = None
            self._respaldar_lectura(temp, ph, od600, fecha)
            return "error"

    def _respaldar_lectura(self, temp, ph, od600, fecha=None):
        """Guarda la lectura en el CSV local (se sube sola cuando la BD vuelva)."""
        try:
            with self.flujo_lock:
                fp, fl = self.flujo_pulsos, self.flujo_litros_acum
                fa = 1 if self.alertas_flujo else 0
            fila = {
                "fecha_hora": fecha or datetime.now(TZ_TIJUANA).strftime("%Y-%m-%d %H:%M:%S"),
                "temperatura": temp, "ph": ph, "od600": od600,
                "bomba_ph_on": int(self.bomba_ph), "bomba_iptg_on": int(self.bomba_iptg),
                "bomba_cosecha_on": int(self.bomba_cosecha),
                "sistema_funcionando": 0 if self.emergencia else 1,
                "flujo_pulsos": fp, "flujo_litros_acum": fl, "flujo_alerta": fa,
            }
            for n in range(1, 8):
                fila[f"rele{n}"] = int(self.rele_estados.get(n, 0))
            self.respaldo.guardar_lectura(fila)
        except Exception as e:
            print(f"[Respaldo] No se pudo escribir el CSV local: {e}")

    def _actualizar_led_bd(self, status):
        """Callback de guardar_en_bd() (ver _en_hilo_bd): esta sí corre en
        el hilo principal de Tkinter, así que es segura para tocar el
        label."""
        if not self.winfo_exists():
            return
        if status == "ok":
            self.lbl_conexion_bd.configure(text="●  BD: conectada", text_color=COLOR_LED_ON)
        elif status == "sin_conexion":
            self.lbl_conexion_bd.configure(text="●  BD: sin conexión", text_color=COLOR_LED_ALERTA)
        elif status == "error":
            self.lbl_conexion_bd.configure(text="●  BD: error al guardar", text_color=COLOR_LED_ALERTA)

    def controlar_actuadores_con_datos(self, temp, ph, od600):
        # --- Límites de temperatura / pH: control digital ON/OFF con histéresis ---
        # Antes, superar el máximo de temperatura disparaba un PARO DE EMERGENCIA que apagaba
        # TODO el equipo (agitación, aireación, bombas) y obligaba a reanudar a mano, y como la
        # temperatura seguía alta el paro se volvía a disparar al reanudar. Ahora el límite
        # excedido solo inhibe el actuador asociado (calefactor / bomba de NaOH) hasta que el valor
        # vuelve a (máximo − rearme); el resto del equipo sigue funcionando. Se evalúa también en
        # emergencia para que el LED y el historial reflejen la realidad.
        self._revisar_sensores(temp, ph)
        self._evaluar_limites(temp, ph)

        if self.emergencia or self.pausado:
            return

        # Calefactor: ON/OFF con histéresis (modo 0, como siempre) o PID digital (modo 1). Si la
        # alarma de temperatura está activa, el calefactor queda apagado en ambos modos.
        self.rele_estados[1] = self.ctrl_calefactor.decidir(
            temp, self.rango_control['temperatura']['min'], self.histeresis['temperatura'],
            self.rele_estados[1], time.time())

        if self._falla_temp:
            self.rele_estados[1] = False

        # Durante la cosecha el nivel baja y al terminar el vaso queda vacío: el calefactor no debe
        # encenderse (antes seguía regulando a 36.5 °C con el vaso vacío y sin agitación).
        if self.etapa in ("HARVEST", "DONE"):
            self.rele_estados[1] = False
            self.ctrl_calefactor.reset()

        if not self._falla_ph:
            self._gestionar_ph_dosificacion(ph)

        if self.etapa == "GROWING" and self._od_consec['induccion'] >= self.LECTURAS_CONSECUTIVAS_OD:
            self.etapa = "INDUCED"
            self._hito("INDUCED")
            self._iniciar_dosis_iptg()

        if self.etapa == "INDUCED":
            self._gestionar_iptg_dosificacion()
            if self._od_consec['cosecha'] >= self.LECTURAS_CONSECUTIVAS_OD:
                self.etapa = "HARVEST"
                self._hito("HARVEST")
                self._iniciar_cosecha()

        if self.etapa == "HARVEST":
            self._gestionar_cosecha_dosificacion()

        if self.etapa in ["GROWING", "INDUCED", "HARVEST"]:
            self.rele_estados[5] = True
            self.rele_estados[6] = True
        else:
            self.rele_estados[5] = False
            self.rele_estados[6] = False

        # Las bombas también son relés 2/3/4: se guardan en el mismo dict
        # para que exista una sola fuente de verdad y un solo envío por ciclo
        # (antes se mandaban los 6 relés y luego se repetían 2/3/4, dos
        # veces por ciclo, sin necesidad).
        self.rele_estados[2] = self.bomba_ph
        self.rele_estados[3] = self.bomba_iptg
        self.rele_estados[4] = self.bomba_cosecha
        self.rele_estados[7] = self.bomba_od

        self.lbl_etapa.configure(text=f"ETAPA: {self.etapa}{self._sufijo_alarmas()}")
        self.lbl_reles.configure(
            text=f"Relés: {self.rele_estados} | Bombas: pH={self.bomba_ph}, IPTG={self.bomba_iptg}, "
                 f"Cosecha={self.bomba_cosecha}, OD={self.bomba_od} | NaOH total: {self._ph_estado['total_naoh_ml']:.2f} mL"
                 f" | IPTG total: {self._iptg_estado['total_ml']:.2f} mL"
        )

        self._enviar_estado_reles()

    def _revisar_sensores(self, temp, ph):
        """El firmware V2 manda 0.00 cuando un sensor está desconectado. Sin este filtro, 0 °C
        dejaba el calefactor encendido sin límite y pH 0 dosificaba NaOH una y otra vez."""
        falla_t = not temperatura_valida(temp)
        if falla_t != self._falla_temp:
            self._falla_temp = falla_t
            self._alarma_evento(f"FALLA: sensor de temperatura (lectura {temp:.2f}) - calefactor apagado"
                                if falla_t else f"Sensor de temperatura restablecido ({temp:.1f} °C)")
        falla_p = not ph_valido(ph)
        if falla_p != self._falla_ph:
            self._falla_ph = falla_p
            self._alarma_evento(f"FALLA: sensor de pH (lectura {ph:.2f}) - dosificación de NaOH bloqueada"
                                if falla_p else f"Sensor de pH restablecido ({ph:.2f})")

    def _evaluar_limites(self, temp, ph):
        """Actualiza los latches ON/OFF de temperatura y pH, registra UN solo evento por alarma
        (activación y liberación) y aplica la acción sobre el actuador asociado. No abre ventanas
        emergentes: nada aquí puede bloquear el ciclo de control ni la cola de la BD."""
        rc = self.rango_control
        t_max = rc['temperatura']['max']
        # Con el sensor en falla no se evalúa (un 0.00 liberaría una alarma de sobre-temperatura).
        ev = self.limite_temp.evaluar(None if self._falla_temp else temp, t_max, self.alarma_cfg['temperatura_hist'],
                                      minimo=rc['temperatura']['min'])
        if ev == "ACTIVADA":
            self._alarma_evento(f"ALARMA: temperatura alta ({temp:.1f} °C > {t_max} °C) - calefactor "
                                "apagado; el resto del equipo sigue funcionando")
        elif ev == "LIBERADA":
            self._alarma_evento(f"Alarma de temperatura liberada ({temp:.1f} °C) - calefactor habilitado de nuevo")
        self.ctrl_calefactor.set_inhibido(self.limite_temp.activa or self._falla_temp)

        p_max = rc['ph']['max']
        ev = self.limite_ph.evaluar(None if self._falla_ph else ph, p_max, self.alarma_cfg['ph_hist'], minimo=rc['ph']['min'])
        if ev == "ACTIVADA":
            self._alarma_evento(f"ALARMA: pH alto ({ph:.2f} > {p_max}) - bomba de NaOH bloqueada "
                                "(no hay dosificación de ácido automática)")
        elif ev == "LIBERADA":
            self._alarma_evento(f"Alarma de pH liberada ({ph:.2f}) - dosificación de NaOH habilitada de nuevo")
        if (self.limite_ph.activa or self._falla_ph) and not self.emergencia:
            self._abortar_pulso_ph_por_alarma()

        self.lbl_alarma.set_estado(self.limite_temp.activa or self.limite_ph.activa
                                   or self._falla_temp or self._falla_ph or self._ph_estado['bloqueado'])

    def _alarma_evento(self, mensaje):
        print(f"[ALARMA] {mensaje}")
        self._en_hilo_bd(self.registrar_evento_bd, mensaje)

    def _sufijo_alarmas(self):
        activas = []
        if self.limite_temp.activa:
            activas.append("TEMP ALTA")
        if self.limite_ph.activa:
            activas.append("pH ALTO")
        if self._falla_temp:
            activas.append("FALLA SENSOR TEMP")
        if self._falla_ph:
            activas.append("FALLA SENSOR pH")
        if self._ph_estado['bloqueado']:
            activas.append("NaOH DETENIDA (pH no responde)")
        return ("  ⚠ " + " · ".join(activas)) if activas else ""

    def _abortar_pulso_ph_por_alarma(self):
        """Con pH alto, un pulso de NaOH en curso se corta en el acto (ON/OFF). El volumen ya
        dosificado se suma al total; la medición del sensor de flujo de ese pulso se descarta para
        no dar un falso 'fuera de tolerancia'."""
        estado = self._ph_estado
        if not estado['bombeando']:
            return
        ahora = time.time()
        cfg = self.ph_dosificacion
        vol = min(estado['volumen_actual_ml'],
                  max(0.0, (ahora - estado['inicio_bombeo']) * cfg['flujo_bomba_ml_s']))
        self.bomba_ph = False
        estado['bombeando'] = False
        estado['ultimo_fin_bombeo'] = ahora
        estado['total_naoh_ml'] += vol
        estado['feedback_hasta'] = None
        self._flujo_medicion.pop(2, None)
        self.rele_estados[2] = False
        print(f"[pH] Pulso de NaOH cortado por alarma o falla de pH ({vol:.2f} mL dosificados)")
        self._enviar_estado_reles()

    def _contar_od_consecutivas(self, od600):
        """Cuenta lecturas seguidas por encima de los umbrales de inducción/cosecha (se
        reinicia a 0 con cualquier lectura por debajo). Se llama desde hilo_lectura."""
        c = self._od_consec
        c['induccion'] = c['induccion'] + 1 if od600 >= self.rango_control['od600_induccion'] else 0
        c['cosecha'] = c['cosecha'] + 1 if od600 >= self.rango_control['od600_cosecha'] else 0

    def _vigilar_bombas(self):
        """Apaga las bombas de dosificación EN SU MOMENTO. El ciclo de control corre cada 5 s,
        pero los pulsos de NaOH/IPTG duran ~1 s: si el apagado solo se revisara en ese ciclo, la
        bomba seguiría encendida hasta 5 s (≈4 veces el volumen calculado). Esta vigilancia
        corre cada 200 ms y manda el OFF inmediatamente."""
        if not self.is_running:
            return
        try:
            self._vigilar_prueba_bomba()
            if not (self.emergencia or self.pausado):
                antes = (self.bomba_ph, self.bomba_iptg, self.bomba_cosecha, self.bomba_od)
                self._gestionar_od_bomba()
                self._finalizar_pulso_ph()
                self._revisar_feedback_ph()
                self._gestionar_iptg_dosificacion()
                if self.etapa == "HARVEST":
                    self._gestionar_cosecha_dosificacion()
                if (self.bomba_ph, self.bomba_iptg, self.bomba_cosecha, self.bomba_od) != antes:
                    self.rele_estados[2] = self.bomba_ph
                    self.rele_estados[3] = self.bomba_iptg
                    self.rele_estados[4] = self.bomba_cosecha
                    self.rele_estados[7] = self.bomba_od
                    self._enviar_estado_reles()
                # Calefactor en modo PID: la salida es proporcional en el tiempo (el relé se conmuta
                # dentro de una ventana), así que su ON/OFF se aplica aquí, no solo cada 5 s. Solo con
                # telemetría fresca: con datos viejos no se manda nada y el watchdog del Arduino
                # (10 s sin comandos) sigue siendo el respaldo de seguridad.
                if self.ctrl_calefactor.modo_pid and self._telemetria_fresca():
                    nuevo_calef = self.ctrl_calefactor.estado_rele(time.time())
                    if nuevo_calef != self.rele_estados.get(1, False):
                        self.rele_estados[1] = nuevo_calef
                        self._enviar_estado_reles()
        except Exception as e:
            print(f"[BOMBAS] Error en vigilancia de bombas: {e}")
        finally:
            if self.is_running:
                self._after_ids['bombas'] = self.after(200, self._vigilar_bombas)

    def _finalizar_pulso_ph(self):
        """Si hay un pulso de NaOH en curso y ya cumplió su duración, lo termina. Devuelve True
        si la bomba sigue bombeando."""
        estado = self._ph_estado
        if not estado['bombeando']:
            return False
        cfg = self.ph_dosificacion
        ahora = time.time()
        duracion = estado['volumen_actual_ml'] / cfg['flujo_bomba_ml_s']
        if ahora - estado['inicio_bombeo'] < duracion:
            return True
        self.bomba_ph = False
        estado['bombeando'] = False
        estado['ultimo_fin_bombeo'] = ahora
        estado['total_naoh_ml'] += estado['volumen_actual_ml']
        estado['dosis_consecutivas'] += 1
        estado['feedback_hasta'] = ahora + cfg['espera_feedback_s']
        print(f"[pH] Pulso de NaOH completado: {estado['volumen_actual_ml']:.2f} mL "
              f"(total acumulado: {estado['total_naoh_ml']:.2f} mL)")
        if estado['dosis_consecutivas'] >= cfg['dosis_para_duplicar']:
            tope = max(cfg['volumen_max_ml'], cfg['volumen_base_ml'])
            estado['dosis_consecutivas'] = 0
            if estado['volumen_actual_ml'] >= tope:
                # Ya se dosificó el pulso máximo varias veces y el pH sigue bajo: la sonda está
                # derivada o el depósito de NaOH está vacío. Se detiene para no seguir inyectando.
                estado['bloqueado'] = True
                self._alarma_evento(
                    f"ALARMA: el pH no responde a la dosificación ({estado['total_naoh_ml']:.1f} mL de NaOH "
                    "en total) - dosificación detenida; revisa la sonda de pH y el depósito de NaOH")
            else:
                estado['volumen_actual_ml'] = min(estado['volumen_actual_ml'] * 2, tope)
                print(f"[pH] pH no se recuperó tras {cfg['dosis_para_duplicar']} pulsos seguidos "
                      f"→ se duplica el volumen del próximo pulso a {estado['volumen_actual_ml']:.2f} mL")
        return False

    def _gestionar_ph_dosificacion(self, ph):
        """Dosificación de base (NaOH) por pulsos, con volumen que se
        duplica si el pH no se recupera tras varios pulsos seguidos --
        mismo algoritmo adaptativo descrito en el paper de referencia
        (sección pH). No usa bloqueo (time.sleep); se apoya en
        timestamps, igual que el resto del control no-bloqueante."""
        estado = self._ph_estado
        ahora = time.time()
        cfg = self.ph_dosificacion

        if estado['bombeando']:
            self._finalizar_pulso_ph()
            return  # mientras bombea, no se evalúa nada más este ciclo

        if ph >= self.rango_control['ph']['min'] + self.histeresis['ph']:
            # pH recuperado: se reinicia el conteo y el volumen del pulso
            # vuelve al valor base para el próximo evento de acidificación.
            if estado['dosis_consecutivas'] > 0 or estado['volumen_actual_ml'] != cfg['volumen_base_ml']:
                print("[pH] pH recuperado, reiniciando dosificación adaptativa")
            estado['dosis_consecutivas'] = 0
            estado['volumen_actual_ml'] = cfg['volumen_base_ml']
            if estado['bloqueado']:
                estado['bloqueado'] = False
                self._alarma_evento(f"Dosificación de NaOH rehabilitada (pH recuperado: {ph:.2f})")
            return

        if estado['bloqueado']:
            return

        if ph < self.rango_control['ph']['min']:
            # Nunca se dosifica antes de que termine la ventana de feedback de 10 s.
            espera_min = max(cfg['espera_entre_dosis_s'], cfg['espera_feedback_s'])
            espera_cumplida = (
                estado['ultimo_fin_bombeo'] is None
                or (ahora - estado['ultimo_fin_bombeo']) >= espera_min
            )
            if espera_cumplida:
                self.bomba_ph = True
                estado['bombeando'] = True
                estado['inicio_bombeo'] = ahora
                estado['sensores_antes'] = self.ultimos_datos
                self._flujo_inicio(2, estado['volumen_actual_ml'])
                print(f"[pH] pH bajo ({ph:.2f}) → iniciando pulso de {estado['volumen_actual_ml']:.2f} mL de NaOH")

    def _iniciar_dosis_iptg(self):
        """Arranca la inducción con IPTG: 'num_pulsos' pulsos de 'volumen_pulso_ml' (1 mL).
        Duración de cada pulso = volumen_pulso / flujo de la bomba. Entre pulsos, y tras el
        último, se espera 'espera_feedback_s' (10 s) y se registra la respuesta de los sensores."""
        cfg = self.iptg_dosificacion
        estado = self._iptg_estado
        estado['pulsos_hechos'] = 0
        estado['total_ml'] = 0.0
        estado['completado'] = False
        estado['espera_hasta'] = None
        total_ml = cfg['volumen_pulso_ml'] * cfg['num_pulsos']
        conc_mM = total_ml * cfg['concentracion_stock_mM'] / cfg['volumen_cultivo_ml']
        mensaje = (
            f"Inducción iniciada: {cfg['num_pulsos']} pulso(s) de {cfg['volumen_pulso_ml']:.2f} mL de IPTG "
            f"({total_ml:.2f} mL en total, ≈{conc_mM:.2f} mM en {cfg['volumen_cultivo_ml']} mL)"
        )
        print(f"[IPTG] {mensaje}")
        self._en_hilo_bd(self.registrar_evento_bd, mensaje)
        self._iniciar_pulso_iptg()

    def _iniciar_pulso_iptg(self):
        cfg = self.iptg_dosificacion
        estado = self._iptg_estado
        estado['duracion_s'] = cfg['volumen_pulso_ml'] / cfg['flujo_bomba_ml_s']
        estado['inicio_bombeo'] = time.time()
        estado['bombeando'] = True
        estado['sensores_antes'] = self.ultimos_datos
        self._flujo_inicio(3, cfg['volumen_pulso_ml'])
        self.bomba_iptg = True
        print(f"[IPTG] Pulso {estado['pulsos_hechos'] + 1}/{cfg['num_pulsos']}: "
              f"{cfg['volumen_pulso_ml']:.2f} mL ({estado['duracion_s']:.2f} s de bombeo)")

    def _gestionar_iptg_dosificacion(self):
        """Apaga la bomba de IPTG al cumplirse cada pulso, espera 10 s y registra el feedback de
        los sensores; luego lanza el siguiente pulso o da por completada la inducción."""
        estado = self._iptg_estado
        cfg = self.iptg_dosificacion
        ahora = time.time()
        if estado['bombeando']:
            if ahora - estado['inicio_bombeo'] < estado['duracion_s']:
                return
            self.bomba_iptg = False
            estado['bombeando'] = False
            estado['pulsos_hechos'] += 1
            estado['total_ml'] += cfg['volumen_pulso_ml']
            estado['espera_hasta'] = ahora + cfg['espera_feedback_s']
            msg = (f"Pulso de IPTG {estado['pulsos_hechos']}/{cfg['num_pulsos']} completado: "
                   f"{cfg['volumen_pulso_ml']:.2f} mL (total {estado['total_ml']:.2f} mL)")
            print(f"[IPTG] {msg}")
            self._en_hilo_bd(self.registrar_evento_bd, msg)
            return
        if estado['espera_hasta'] is not None and ahora >= estado['espera_hasta']:
            estado['espera_hasta'] = None
            self._registrar_feedback("IPTG", estado['sensores_antes'], cfg['espera_feedback_s'])
            self._flujo_fin(3)
            if estado['pulsos_hechos'] >= cfg['num_pulsos']:
                estado['completado'] = True
                self._en_hilo_bd(self.registrar_evento_bd,
                                 f"Dosis de IPTG completada ({estado['total_ml']:.2f} mL en total)")
            else:
                self._iniciar_pulso_iptg()

    def _revisar_feedback_ph(self):
        """Tras un pulso de NaOH espera 10 s y registra cómo respondió el pH."""
        estado = self._ph_estado
        if estado['feedback_hasta'] is not None and time.time() >= estado['feedback_hasta']:
            estado['feedback_hasta'] = None
            self._registrar_feedback("NaOH", estado['sensores_antes'],
                                     self.ph_dosificacion['espera_feedback_s'])
            self._flujo_fin(2)

    def _registrar_feedback(self, nombre, antes, espera_s):
        """Compara las lecturas (temp, pH, OD600) del inicio del pulso contra las actuales."""
        ahora_d = self.ultimos_datos
        if not antes or not ahora_d:
            msg = f"Feedback {nombre} (+{espera_s}s): sin lecturas de sensores disponibles"
        else:
            t0, p0, o0 = antes
            t1, p1, o1 = ahora_d
            msg = (f"Feedback {nombre} (+{espera_s}s): pH {p0:.2f}→{p1:.2f} ({p1 - p0:+.2f}), "
                   f"OD600 {o0:.3f}→{o1:.3f} ({o1 - o0:+.3f}), T {t0:.1f}→{t1:.1f} °C")
        print(f"[FEEDBACK] {msg}")
        self._en_hilo_bd(self.registrar_evento_bd, msg)

    def _gestionar_od_bomba(self):
        """Ciclo de la bomba de OD: en GROWING/INDUCED enciende 'duracion_s' cada 'intervalo_s' (el
        primer muestreo es inmediato). El sensor de flujo, que está en esta línea, verifica cada
        muestreo con el volumen esperado = duración × caudal. Corre cada 200 ms."""
        cfg = self.od_bomba
        est = self._od_estado
        ahora = time.time()
        if est['bombeando']:
            if ahora - est['inicio'] >= cfg['duracion_s'] or not cfg['activa']:
                self.bomba_od = False
                est['bombeando'] = False
                est['proximo'] = ahora + cfg['intervalo_s']
                self.rele_estados[7] = False
                self._enviar_estado_reles()          # el OFF llega antes que la petición de pulsos
                self._flujo_fin(7)
            return
        if not cfg['activa'] or self.etapa not in ("GROWING", "INDUCED"):
            est['proximo'] = None
            return
        if self._prueba_bomba and not self._prueba_bomba['terminada']:
            return                                   # no pisar una prueba de calibración
        if est['proximo'] is None:
            est['proximo'] = ahora
        if ahora >= est['proximo']:
            est['bombeando'] = True
            est['inicio'] = ahora
            self._flujo_inicio(7, cfg['duracion_s'] * cfg['flujo_bomba_ml_s'])
            self.bomba_od = True

    def _iniciar_cosecha(self):
        """Calcula el tiempo de bombeo de cosecha a partir del volumen de
        cultivo y el flujo de la bomba (igual que HARVEST_MINUTES en el
        paper) y arranca la bomba de cosecha."""
        cfg = self.cosecha_dosificacion
        duracion_s = cfg['volumen_cultivo_ml'] / cfg['flujo_bomba_ml_s']
        self._cosecha_estado['inicio_bombeo'] = time.time()
        self._cosecha_estado['duracion_s'] = duracion_s
        self._flujo_inicio(4, cfg['volumen_cultivo_ml'])
        self.bomba_cosecha = True
        mensaje = f"Cosecha iniciada: {duracion_s/60:.1f} min de bombeo estimados"
        print(f"[Cosecha] {mensaje}")
        self._en_hilo_bd(self.registrar_evento_bd, mensaje)

    def _gestionar_cosecha_dosificacion(self):
        """Apaga la bomba de cosecha sola cuando se cumple el tiempo
        calculado y pasa la etapa a DONE -- antes la bomba de cosecha se
        quedaba encendida para siempre tras alcanzar el OD de cosecha."""
        estado = self._cosecha_estado
        if estado['inicio_bombeo'] is None:
            return
        if time.time() - estado['inicio_bombeo'] >= estado['duracion_s']:
            self.bomba_cosecha = False
            self._flujo_fin(4)
            self.etapa = "DONE"
            self._hito("DONE")
            print("[Cosecha] Cosecha completada, bomba apagada. Etapa → DONE")
            self.generar_reporte_cultivo(auto=True)
            self._en_hilo_bd(self.registrar_evento_bd, "Cosecha completada - cultivo listo (etapa DONE)")

    def _enviar_estado_reles(self):
        """Envía el estado de los 7 relés al Arduino en un solo paso."""
        if not (self.serial and self.serial.is_open):
            return
        for num in range(1, 8):
            estado = self.rele_estados.get(num, False)
            if not self._escribir_serial(f"RELE:{num},{'ON' if estado else 'OFF'}\n".encode()):
                break

    def actualizar_grafica(self):
        try:
            self.ax_temp.clear()
            self.ax_ph.clear()
            self.ax_od.clear()

            if self.datos["tiempo"]:
                t = list(range(len(self.datos["tiempo"])))

                self.ax_temp.plot(t, self.datos["temperatura"], 'r-', label="Temp (°C)")
                self.ax_temp.legend()
                self.ax_temp.grid(True)

                self.ax_ph.plot(t, self.datos["ph"], 'g-', label="pH")
                self.ax_ph.legend()
                self.ax_ph.grid(True)

                self.ax_od.plot(t, self.datos["od600"], 'b-', label="OD600")
                self.ax_od.legend()
                self.ax_od.grid(True)

                # Techo dinámico: antes estaba fijo en 3.5, así que si el
                # OD600 real se acercaba/superaba ese valor la curva se veía
                # "cortada" (igual que pasó con la calibración corrupta que
                # saturaba el cálculo exactamente en 3.5). Con esto la
                # gráfica siempre deja margen por arriba del máximo real.
                od_max = max(self.datos["od600"], default=0.0)
                techo_od = max(3.5, od_max * 1.15)
                self.ax_od.set_ylim(0.0, techo_od)

                print(f"Gráfica actualizada con {len(t)} puntos de datos")
            else:
                print("No hay datos aún para graficar")

            self.fig.tight_layout()
            self.canvas.draw()
        except Exception as e:
            print(f"ERROR al actualizar gráfica: {str(e)}")

    def iniciar_cultivo(self):
        if self.etapa == "READY":
            self.etapa = "GROWING"
            self._cultivo_nuevo()
            self._en_hilo_bd(self.registrar_evento_bd, "Cultivo iniciado (etapa GROWING)")
            self.lbl_etapa.configure(text="ETAPA: GROWING")
            # Reset de los trackers de dosificación por si esta ventana ya
            # corrió un cultivo anterior en la misma sesión (sin esto, un
            # segundo cultivo heredaría el volumen de pulso de pH ya
            # duplicado, el total de NaOH acumulado, o un bolo de
            # IPTG/cosecha marcado como "completado" del cultivo previo).
            self._ph_estado.update({
                'volumen_actual_ml': self.ph_dosificacion['volumen_base_ml'],
                'dosis_consecutivas': 0,
                'bombeando': False,
                'inicio_bombeo': None,
                'ultimo_fin_bombeo': None,
                'total_naoh_ml': 0.0,
                'feedback_hasta': None,
                'sensores_antes': None,
                'bloqueado': False,
            })
            self._iptg_estado.update({
                'bombeando': False, 'inicio_bombeo': None,
                'duracion_s': None, 'completado': False, 'pausado_desde': None,
                'pulsos_hechos': 0, 'total_ml': 0.0,
                'espera_hasta': None, 'sensores_antes': None,
            })
            self._cosecha_estado.update({
                'inicio_bombeo': None, 'duracion_s': None, 'pausado_desde': None,
            })
            self._od_consec = {'induccion': 0, 'cosecha': 0}
            self._flujo_medicion.clear()
            self._flujo_verif = {n: self._verif_vacia() for n in BOMBAS_DOSIFICACION}
            self._od_estado.update({'bombeando': False, 'inicio': None, 'proximo': None})
            mostrar_info(self, "Cultivo", "Cultivo iniciado - agitación y aeración activadas (relés 5 y 6 ON)")

    # ------------------------------------------------------------------ Reporte del cultivo (Excel + PDF)
    def _cultivo_cargar(self):
        """Lee cultivo_actual.json (si existe) para poder generar el reporte aunque la app se haya reiniciado."""
        try:
            with open(CULTIVO_ARCHIVO, encoding="utf-8") as f:
                datos = json.load(f)
            if isinstance(datos, dict) and datos.get("inicio") and isinstance(datos.get("hitos"), list):
                return datos
        except Exception:
            pass
        return None

    def _cultivo_guardar(self):
        try:
            tmp = CULTIVO_ARCHIVO + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._cultivo, f, indent=1, ensure_ascii=False, default=str)
            os.replace(tmp, CULTIVO_ARCHIVO)
        except Exception as e:
            print(f"[REPORTE] No se pudo guardar {CULTIVO_ARCHIVO}: {e}")

    @staticmethod
    def _ahora_iso():
        return datetime.now(TZ_TIJUANA).strftime("%Y-%m-%d %H:%M:%S")

    def _parametros_actuales(self):
        parametros = {ruta: self._get_param(ruta) for _, _, _, _, ruta, *_ in ESQUEMA_PARAMETROS}
        parametros['flujo_cfg.bombas_con_sensor'] = list(self.flujo_cfg['bombas_con_sensor'])
        return parametros

    def _cultivo_nuevo(self):
        """Empieza el registro de un cultivo nuevo (al pulsar Iniciar Cultivo)."""
        parametros = self._parametros_actuales()
        ahora = self._ahora_iso()
        self._cultivo = {"inicio": ahora, "fin": None, "hitos": [[ahora, "GROWING"]], "version": VERSION_APP,
                         "usuario": self.usuario_id, "parametros": parametros}
        self._cultivo_guardar()

    def _hito(self, etapa):
        """Anota un cambio de etapa del cultivo en curso (no hace nada si todavía no se inició uno)."""
        if not self._cultivo:
            return
        ahora = self._ahora_iso()
        self._cultivo["hitos"].append([ahora, etapa])
        if etapa == "DONE" and not self._cultivo.get("fin"):
            self._cultivo["fin"] = ahora
        self._cultivo_guardar()

    def _dialogo_reporte(self):
        """Ventana para elegir qué periodo abarca el reporte (el cultivo actual, últimas 24/48 h o un rango)."""
        if getattr(self, "_win_reporte", None) is not None:
            try:
                if self._win_reporte.winfo_exists():
                    self._win_reporte.lift()
                    return
            except Exception:
                pass
        win = ctk.CTkToplevel(self)
        self._win_reporte = win
        win.title("Generar reporte")
        win.geometry("460x420")
        win.resizable(False, False)
        win.after(200, lambda: (win.lift(), win.focus_force()))
        ctk.CTkLabel(win, text="¿Qué periodo quieres en el reporte?", font=ctk.CTkFont(size=15, weight="bold")
                     ).pack(pady=(16, 8))
        opcion = tk.StringVar(master=win, value="actual" if self._cultivo else "24h")
        marco = ctk.CTkFrame(win, fg_color="transparent")
        marco.pack(padx=24, fill="x")
        rb_actual = ctk.CTkRadioButton(marco, text="Cultivo actual (desde el último 'Iniciar Cultivo')",
                                       variable=opcion, value="actual")
        rb_actual.pack(anchor="w", pady=4)
        if not self._cultivo:
            rb_actual.configure(state="disabled")
        ctk.CTkRadioButton(marco, text="Últimas 24 horas", variable=opcion, value="24h").pack(anchor="w", pady=4)
        ctk.CTkRadioButton(marco, text="Últimas 48 horas", variable=opcion, value="48h").pack(anchor="w", pady=4)
        ctk.CTkRadioButton(marco, text="Periodo personalizado:", variable=opcion, value="rango").pack(anchor="w", pady=4)
        ahora = datetime.now(TZ_TIJUANA).replace(tzinfo=None)
        fila = ctk.CTkFrame(marco, fg_color="transparent")
        fila.pack(anchor="w", padx=26)
        ctk.CTkLabel(fila, text="Desde").grid(row=0, column=0, padx=4, pady=2, sticky="w")
        e_desde = ctk.CTkEntry(fila, width=170)
        e_desde.grid(row=0, column=1, pady=2)
        e_desde.insert(0, (ahora - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M"))
        ctk.CTkLabel(fila, text="Hasta").grid(row=1, column=0, padx=4, pady=2, sticky="w")
        e_hasta = ctk.CTkEntry(fila, width=170)
        e_hasta.grid(row=1, column=1, pady=2)
        e_hasta.insert(0, ahora.strftime("%Y-%m-%d %H:%M"))
        ctk.CTkLabel(win, text="Formato: AAAA-MM-DD HH:MM (hora de Tijuana)", text_color="#9aa7b5"
                     ).pack(pady=(4, 0))
        lbl_err = ctk.CTkLabel(win, text="", text_color="#ff6b6b", wraplength=400)
        lbl_err.pack(pady=4)

        def generar():
            op = opcion.get()
            ahora2 = datetime.now(TZ_TIJUANA).replace(tzinfo=None)
            try:
                if op == "actual":
                    desde = hasta = None
                elif op in ("24h", "48h"):
                    desde, hasta = ahora2 - timedelta(hours=int(op[:2])), ahora2
                else:
                    desde = datetime.strptime(e_desde.get().strip(), "%Y-%m-%d %H:%M")
                    hasta = datetime.strptime(e_hasta.get().strip(), "%Y-%m-%d %H:%M")
                    if hasta <= desde:
                        raise ValueError("'Hasta' debe ser posterior a 'Desde'.")
            except ValueError as e:
                lbl_err.configure(text=f"Revisa las fechas: {e}")
                return
            win.destroy()
            self.generar_reporte_cultivo(auto=False, desde=desde, hasta=hasta)

        botones = ctk.CTkFrame(win, fg_color="transparent")
        botones.pack(pady=10)
        ctk.CTkButton(botones, text="Generar", width=130, command=generar).pack(side="left", padx=8)
        ctk.CTkButton(botones, text="Cancelar", width=110, fg_color="#455a64", hover_color="#37474f",
                      command=win.destroy).pack(side="left", padx=8)

    def generar_reporte_cultivo(self, auto=False, desde=None, hasta=None):
        """Genera el reporte (Excel + PDF) del cultivo registrado. auto=True: al terminar la cosecha, sin ventanas
        que bloqueen. Todo el trabajo pesado va en un hilo aparte con su propia conexión a la BD."""
        if self._reporte_en_curso:
            if not auto:
                mostrar_aviso_sin_bloqueo(self, "Reporte", "Ya se está generando un reporte; espera el aviso de término.")
            return
        if desde is None and not self._cultivo:
            if not auto:
                mostrar_info(self, "Reporte", "Todavía no hay un cultivo registrado.\n\n"
                             "Elige 'Últimas 24 horas' o un periodo personalizado para sacar el reporte "
                             "de datos que ya estén guardados.")
            return
        self._reporte_en_curso = True
        instantanea = json.loads(json.dumps(self._cultivo or {}, default=str))
        if desde is not None:
            # Reporte de un periodo: las etapas se reconstruyen con los eventos guardados en la BD
            fmt = "%Y-%m-%d %H:%M:%S"
            instantanea["rango"] = True
            instantanea["inicio"] = desde.strftime(fmt)
            instantanea["fin"] = (hasta or datetime.now(TZ_TIJUANA).replace(tzinfo=None)).strftime(fmt)
            instantanea["hitos"] = [h for h in instantanea.get("hitos", [])
                                    if instantanea["inicio"] <= h[0] <= instantanea["fin"]]
            if not instantanea.get("parametros"):
                instantanea["parametros"] = self._parametros_actuales()
        threading.Thread(target=self._reporte_hilo, args=(instantanea, auto), daemon=True).start()
        if not auto:
            mostrar_aviso_sin_bloqueo(self, "Reporte", "Generando el reporte (Excel y PDF)...\n"
                                      "Con 24 h de datos puede tardar hasta un minuto. Te aviso al terminar.")

    def _reporte_hilo(self, c, auto):
        resultado, error = None, None
        try:
            if auto:
                time.sleep(20)   # deja que las últimas lecturas lleguen a la BD
            inicio = datetime.strptime(c["inicio"], "%Y-%m-%d %H:%M:%S")
            fin = (datetime.strptime(c["fin"], "%Y-%m-%d %H:%M:%S") if c.get("fin")
                   else datetime.now(TZ_TIJUANA).replace(tzinfo=None))
            lecturas, eventos, calibraciones, bd_ok = [], [], [], False
            conn = conectar_db()          # conexión propia: no se mete en la cola de la BD de la app
            if conn:
                try:
                    cur = conn.cursor(pymysql.cursors.DictCursor)
                    cur.execute(
                        "SELECT fecha_hora, temperatura, ph, od600, rele1, rele2, rele3, rele4, rele5, rele6, "
                        "rele7, flujo_litros_acum FROM datos_bioreactor WHERE fecha_hora BETWEEN %s AND %s "
                        "ORDER BY fecha_hora", (inicio, fin))
                    while True:
                        lote = cur.fetchmany(5000)
                        if not lote:
                            break
                        lecturas.extend(lote)
                    cur.execute("SELECT hora, descripcion FROM eventos WHERE hora BETWEEN %s AND %s ORDER BY hora",
                                (inicio, fin))
                    eventos = [(r["hora"], r["descripcion"]) for r in cur.fetchall()]
                    try:
                        cur.execute("SELECT sensor, slope, intercept, fecha_calibracion, notas FROM "
                                    "calibracion_sensores WHERE fecha_calibracion <= %s "
                                    "ORDER BY fecha_calibracion DESC LIMIT 30", (fin,))
                        calibraciones = cur.fetchall()
                    except Exception as e:
                        print(f"[REPORTE] Sin calibraciones: {e}")
                    bd_ok = True
                except Exception as e:
                    print(f"[REPORTE] Error leyendo la BD: {e}")
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
            # Lecturas que todavía están en el respaldo local (la BD estuvo caída): se unen a las de la BD
            try:
                with self.respaldo._lock:
                    pendientes = self.respaldo._leer()
                ini_s, fin_s = inicio.strftime("%Y-%m-%d %H:%M:%S"), fin.strftime("%Y-%m-%d %H:%M:%S")
                lecturas.extend(f for f in pendientes if ini_s <= str(f.get("fecha_hora", "")) <= fin_s)
            except Exception as e:
                print(f"[REPORTE] No se pudo leer el respaldo local: {e}")
            if not lecturas:
                raise RuntimeError("No hay lecturas guardadas en ese periodo (¿se conectó el Arduino y llegó a la BD?).")
            hitos = [(datetime.strptime(t, "%Y-%m-%d %H:%M:%S"), e) for t, e in c.get("hitos", [])]
            if c.get("rango"):
                claves = (("Cultivo iniciado", "GROWING"), ("Inducción iniciada", "INDUCED"),
                          ("Cosecha iniciada", "HARVEST"), ("Cosecha completada", "DONE"))
                for t, d in eventos:
                    for texto, etapa in claves:
                        if str(d).startswith(texto) and not any(
                                e == etapa and abs((h - t).total_seconds()) < 120 for h, e in hitos):
                            hitos.append((t, etapa))
                hitos.sort(key=lambda x: x[0])
                if not any(e == "GROWING" for _, e in hitos):
                    # sin evento de inicio (cultivo anterior a esta versión): se toma desde la primera lectura
                    primera = min((_f["fecha_hora"] if isinstance(_f["fecha_hora"], datetime)
                                   else datetime.strptime(str(_f["fecha_hora"]), "%Y-%m-%d %H:%M:%S"))
                                  for _f in lecturas)
                    hitos.insert(0, (primera, "GROWING"))
            meta = {"inicio": inicio, "fin": fin, "version": c.get("version", VERSION_APP) if not c.get("rango") else VERSION_APP,
                    "usuario": c.get("usuario"),
                    "fuente": "Base de datos" if bd_ok else "Respaldo local (la BD no respondió)",
                    "fuente_incompleta": not bd_ok}
            resultado = reporte_cultivo.generar_reporte(CARPETA_REPORTES, meta, lecturas, eventos, calibraciones,
                                                        c.get("parametros", {}), hitos)
        except Exception as e:
            import traceback
            traceback.print_exc()
            error = str(e)
        self._cola_gui.put((self._reporte_terminado, (resultado, error, auto)))

    def _reporte_terminado(self, datos):
        resultado, error, auto = datos
        self._reporte_en_curso = False
        if error:
            print(f"[REPORTE] Falló: {error}")
            mostrar_aviso_sin_bloqueo(self, "Reporte", f"No se pudo generar el reporte:\n{error}")
            return
        print(f"[REPORTE] Generado: {resultado['xlsx']} y {resultado['pdf']}")
        self._en_hilo_bd(self.registrar_evento_bd, "Reporte generado: " + os.path.basename(resultado["pdf"]))
        mostrar_aviso_sin_bloqueo(self, "Reporte listo", "Reporte del cultivo generado en la carpeta:\n"
                                  f"{CARPETA_REPORTES}\n\n{os.path.basename(resultado['xlsx'])}\n"
                                  f"{os.path.basename(resultado['pdf'])}")
        if not auto and sys.platform == "win32":
            try:
                os.startfile(CARPETA_REPORTES)
            except Exception:
                pass

    def paro_emergencia(self, silencioso=False):
        """Apaga TODO. 'silencioso=True' (órdenes que llegan de la BD/SCADA web) no abre ventana
        emergente: la ventana es modal (wait_window) y, abierta dentro del procesamiento de la cola
        de la BD, congelaba esa cola -> la orden de reanudar desde la web no se ejecutaba hasta que
        alguien pulsara 'Aceptar' en la PC. El botón local conserva su aviso de siempre."""
        print("Ejecutando paro de emergencia...")
        self._ts_cambio_emergencia = time.time()
        self.ctrl_calefactor.reset()
        # Solo se sobrescribe la etapa recordada si no veníamos ya de una
        # emergencia (evita que una segunda llamada a paro_emergencia
        # mientras ya estamos en "EMERGENCIA" borre el valor guardado con
        # "EMERGENCIA" mismo).
        if self.etapa != "EMERGENCIA":
            self.etapa_antes_emergencia = self.etapa
        self.emergencia = True
        self.etapa = "EMERGENCIA"
        self._hito("EMERGENCIA")
        self.lbl_emergencia.set_estado(True)

        # Reflejar el apagado también en el estado interno, para que
        # reanudar() y la siguiente lectura de GUI partan de un estado
        # coherente (antes solo se apagaba en el Arduino, no en Python).
        for num in self.rele_estados:
            self.rele_estados[num] = False
        self.bomba_ph = False
        self.bomba_iptg = False
        self.bomba_cosecha = False
        self.bomba_od = False
        self._od_estado.update({'bombeando': False, 'inicio': None, 'proximo': None})

        # Pausar dosificaciones de bolo en curso (IPTG/cosecha) en vez de
        # dejar correr su cronómetro interno durante la emergencia -- sin
        # esto, al reanudar se habría contado el tiempo en pausa como si
        # se hubiera estado bombeando, dando por completada una dosis que
        # en realidad nunca se terminó de aplicar. Un pulso de pH en
        # curso simplemente se cancela (son pulsos de pocos segundos, se
        # reintenta solo en el próximo ciclo, bajo riesgo).
        self._ph_estado['bombeando'] = False
        self._flujo_medicion.clear()
        if self._iptg_estado['bombeando'] and self._iptg_estado['pausado_desde'] is None:
            self._iptg_estado['pausado_desde'] = time.time()
        if self._cosecha_estado['inicio_bombeo'] is not None and self._cosecha_estado['pausado_desde'] is None:
            self._cosecha_estado['pausado_desde'] = time.time()

        if self.serial:
            self._enviar_estado_reles()
            print("Comandos OFF enviados al Arduino")
        self._en_hilo_bd(self.actualizar_emergencia_bd, 1)
        self.btn_reanudar.configure(state="normal")
        self.lbl_etapa.configure(text="ETAPA: EMERGENCIA")
        if silencioso:
            self._en_hilo_bd(self.registrar_evento_bd,
                             "PARO DE EMERGENCIA ejecutado en el equipo (orden remota): todos los relés OFF")
        else:
            mostrar_aviso(self, "EMERGENCIA", "Paro de emergencia activado - todos los relés OFF")

    def reanudar(self, silencioso=False):
        """Reanuda tras un paro. 'silencioso=True' para órdenes remotas (ver paro_emergencia)."""
        print("Ejecutando reanudación completa...")
        self._ts_cambio_emergencia = time.time()
        self.ctrl_calefactor.reset()
        self.emergencia = False
        # Se restaura la etapa en la que estaba el cultivo antes del paro
        # (GROWING/INDUCED/HARVEST/READY), en vez de forzar siempre READY.
        # Antes, forzar READY hacía que el siguiente ciclo de
        # controlar_actuadores_con_datos() (a los 5s) volviera a apagar
        # agitador/aireación, porque ese método apaga los relés 5 y 6 salvo
        # que la etapa esté en {GROWING, INDUCED, HARVEST} -- y además se
        # perdía el progreso del cultivo (inducción/cosecha ya alcanzadas).
        self.etapa = self.etapa_antes_emergencia or "READY"
        self._hito(self.etapa)
        self.etapa_antes_emergencia = None
        self.pausado = False
        self.lbl_emergencia.set_estado(False)

        # Reactivar sistemas esenciales solo si corresponde a la etapa
        # restaurada (si volvemos a READY, agitador/aireación deben quedar
        # apagados hasta que se presione "Iniciar Cultivo" de nuevo).
        if self.etapa in ("GROWING", "INDUCED", "HARVEST"):
            self.rele_estados[5] = True   # agitador siempre ON en cultivo
            self.rele_estados[6] = True   # aireación siempre ON en cultivo
        else:
            self.rele_estados[5] = False
            self.rele_estados[6] = False

        # Reactivar calefacción si temperatura está baja
        if self.ultimos_datos:
            temp, ph, od600 = self.ultimos_datos
            if temp < self.rango_control['temperatura']['min'] and not self.ctrl_calefactor.inhibido:
                self.rele_estados[1] = True
                print("Reactivando calefacción por temperatura baja")

        # Reactivar dosis de IPTG/cosecha que quedaron a mitad de bolo al
        # entrar en emergencia: se corre el inicio_bombeo hacia adelante
        # por el tiempo que estuvo en pausa, así el tiempo restante de
        # bombeo se calcula correctamente (ni se pierde progreso ni se
        # cuenta el tiempo pausado como si se hubiera estado bombeando).
        ahora = time.time()
        if self._iptg_estado['bombeando'] and self._iptg_estado['pausado_desde']:
            pausa = ahora - self._iptg_estado['pausado_desde']
            self._iptg_estado['inicio_bombeo'] += pausa
            self._iptg_estado['pausado_desde'] = None
            self.bomba_iptg = True
            print(f"[IPTG] Reanudando bolo interrumpido (pausado {pausa:.1f}s)")
        if self._cosecha_estado['inicio_bombeo'] is not None and self._cosecha_estado['pausado_desde']:
            pausa = ahora - self._cosecha_estado['pausado_desde']
            self._cosecha_estado['inicio_bombeo'] += pausa
            self._cosecha_estado['pausado_desde'] = None
            self.bomba_cosecha = True
            print(f"[Cosecha] Reanudando bombeo interrumpido (pausado {pausa:.1f}s)")

        # Las bombas también viven en rele_estados (ver controlar_actuadores_con_datos)
        self.rele_estados[2] = self.bomba_ph
        self.rele_estados[3] = self.bomba_iptg
        self.rele_estados[4] = self.bomba_cosecha
        self.rele_estados[7] = self.bomba_od

        if self.serial and self.serial.is_open:
            print("Enviando comandos de reanudación al Arduino...")
            self._enviar_estado_reles()
            print("Comandos de reanudación enviados")
        else:
            print("No hay conexión serial abierta para reanudar")

        self.lbl_etapa.configure(text=f"ETAPA: {self.etapa}")
        self._en_hilo_bd(self.actualizar_emergencia_bd, 0)
        self.btn_reanudar.configure(state="disabled")
        if silencioso:
            self._en_hilo_bd(self.registrar_evento_bd,
                             f"SISTEMA REANUDADO en el equipo (orden remota) - etapa restaurada a {self.etapa}")
        else:
            mostrar_info(self, "Sistema", f"Sistema reanudado completamente - etapa restaurada a {self.etapa}")

    @_con_candado_bd
    def actualizar_emergencia_bd(self, estado):
        conn = self.get_db_conn()
        if conn:
            try:
                cursor = conn.cursor()
                # comando_reanudar se limpia en el mismo UPDATE: una orden vieja de "reanudar" que
                # quedara en la BD reanudaría sola el siguiente paro.
                sql = "UPDATE sistema_control SET emergencia = %s, comando_reanudar = 0 WHERE id = 1"
                cursor.execute(sql, (estado,))
                conn.commit()
                print(f"BD actualizada: emergencia = {estado}")
            except Exception as e:
                print(f"Error actualizando emergencia en BD: {e}")
                self.db_conn = None

    @_con_candado_bd
    def registrar_evento_bd(self, mensaje):
        """Escribe en la tabla 'eventos' -- la misma que usa monitoreoV2.py
        (obtener_eventos) para el historial del SCADA web -- de modo que
        una alerta de flujo detectada aquí en el escritorio también quede
        visible para quien esté viendo el dashboard remoto."""
        conn = self.get_db_conn()
        if not conn:
            print("[BD] No se pudo conectar para registrar evento")
            return False
        try:
            cursor = conn.cursor()
            fecha_hora_tijuana = datetime.now(TZ_TIJUANA).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO eventos (hora, descripcion) VALUES (%s, %s)",
                (fecha_hora_tijuana, mensaje)
            )
            conn.commit()
            return True
        except Exception as e:
            print(f"[ERROR BD] No se pudo registrar evento: {e}")
            self.db_conn = None
            return False

    def chequear_emergencia_periodico(self):
        """Antes esta función hacía la consulta a MySQL directo en el hilo
        de la GUI cada 3s; si la BD se ponía lenta o caía, el DASHBOARD
        completo (incluido el botón de PARO EMERGENCIA local) se quedaba
        congelado hasta por 30s (connect_timeout de conectar_db). Ahora la
        consulta corre en un hilo aparte y solo el resultado se procesa en
        el hilo principal (ver _procesar_estado_control), que es donde sí
        es seguro llamar paro_emergencia()/reanudar() porque tocan widgets."""
        if not self.is_running:
            return

        self._en_hilo_bd(self._consultar_estado_control, callback=self._procesar_estado_control,
                         clave="control")

        if self.is_running:
            self._after_ids['emergencia'] = self.after(3000, self.chequear_emergencia_periodico)

    @_con_candado_bd
    def _consultar_estado_control(self):
        """Corre en un hilo aparte (ver _en_hilo_bd). No debe tocar widgets
        ni cambiar self.emergencia directamente -- solo lee y devuelve."""
        print("Chequeando BD para emergencia/reanudar (cada 3s)...")
        conn = self.get_db_conn()
        if not conn:
            print("No se pudo conectar a BD para chequeo")
            return None
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT emergencia, comando_reanudar FROM sistema_control WHERE id = 1")
            return cursor.fetchone()
        except Exception as e:
            print(f"Error al chequear BD: {e}")
            self.db_conn = None
            return None

    # Segundos tras un paro/reanudación local durante los que se ignora una lectura de BD que diga
    # "emergencia=1": puede ser una consulta hecha ANTES de que la BD se actualizara.
    GRACIA_CAMBIO_EMERGENCIA_S = 8

    def _procesar_estado_control(self, result):
        """Callback ejecutado en el hilo principal de Tkinter (ver _en_hilo_bd) con el resultado
        de _consultar_estado_control. Estado de la BD: (emergencia, comando_reanudar).

        La orden de reanudar se evalúa PRIMERO y siempre se limpia:
          · con paro activo en esta PC  -> se reanuda;
          · sin paro activo (bandera vieja, o la app se reinició con emergencia=1 en la BD) -> no hay
            nada que reanudar, se deja la BD en 'sin emergencia' y se borra la bandera para que no
            reanude sola el próximo paro."""
        if not result or not self.winfo_exists():
            return
        emerg, cmd_reanudar = result
        print(f"Estado BD → emergencia: {emerg}, comando_reanudar: {cmd_reanudar}")
        if cmd_reanudar == 1:
            if self.emergencia:
                print("→ Detectado comando reanudar → ejecutando reanudación")
                self.reanudar(silencioso=True)
            else:
                print("→ Comando reanudar sin paro activo en esta PC → se limpia")
                if emerg == 1:
                    self._en_hilo_bd(self.actualizar_emergencia_bd, 0)
            self._en_hilo_bd(self._resetear_comando_reanudar)
            return
        if emerg == 1 and not self.emergencia:
            if time.time() - self._ts_cambio_emergencia < self.GRACIA_CAMBIO_EMERGENCIA_S:
                print("→ Lectura de emergencia posiblemente vieja (reanudación reciente): se ignora esta vez")
                return
            print("→ Detectado emergencia en BD → paro local")
            self.paro_emergencia(silencioso=True)

    @_con_candado_bd
    def _resetear_comando_reanudar(self):
        """Corre en un hilo aparte: limpia la bandera comando_reanudar en
        BD tras procesar una reanudación remota."""
        conn = self.get_db_conn()
        if not conn:
            return
        try:
            cursor = conn.cursor()
            cursor.execute("UPDATE sistema_control SET comando_reanudar = 0 WHERE id = 1")
            conn.commit()
            print("Flag reanudar reseteado en BD")
        except Exception as e:
            print(f"Error al resetear comando_reanudar: {e}")
            self.db_conn = None

    # ---------------- Calibración de sensores ----------------

    def enviar_comando(self, texto):
        """Envía una línea de texto al Arduino por serial, si hay conexión abierta."""
        return self._escribir_serial(f"{texto}\n".encode())

    def solicitar_raw(self):
        self.enviar_comando("RAW")

    def solicitar_calibracion_actual(self):
        self.enviar_comando("CALGET")

    def solicitar_flujo(self):
        self.solicitar_pulsos(None)

    def solicitar_pulsos(self, callback=None):
        """Pide el contador de pulsos del sensor de flujo. Las respuestas llegan en orden, así
        que cada petición deja en la cola su callback (o None); hilo_lectura lo ejecuta con el
        conteo cuando llega 'FLOW:PULSOS:n'. El callback corre en el hilo serial: sin tocar Tk."""
        if not (self.serial and self.serial.is_open):
            return False
        with self.flujo_lock:
            self._flow_cbs.append((time.time(), callback))
        self.enviar_comando("FLOW")
        return True

    def consultar_flujo(self):
        """Botón de control manual: pide el estado del sensor de flujo
        de inmediato en vez de esperar al próximo ciclo de polling
        automático (ver actualizar_gui_periodica)."""
        if not (self.serial and self.serial.is_open):
            mostrar_aviso(self, "Flujo", "Conecta primero el Arduino")
            return
        self.solicitar_flujo()

    @_con_candado_bd
    def obtener_ultima_calibracion_bd(self, sensor):
        """Devuelve {'slope':..., 'intercept':...} con la calibración más
        reciente guardada para ese sensor, o None si nunca se ha calibrado."""
        conn = self.get_db_conn()
        if not conn:
            return None
        try:
            cursor = conn.cursor(pymysql.cursors.DictCursor)
            cursor.execute(
                "SELECT slope, intercept FROM calibracion_sensores "
                "WHERE sensor=%s ORDER BY fecha_calibracion DESC LIMIT 1",
                (sensor,)
            )
            return cursor.fetchone()
        except Exception as e:
            print(f"[ERROR BD calibración] {e}")
            self.db_conn = None
            return None

    @_con_candado_bd
    def guardar_calibracion_bd(self, sensor, slope, intercept, notas=""):
        conn = self.get_db_conn()
        if not conn:
            print("[BD] No se pudo conectar para guardar calibración")
            return False
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO calibracion_sensores "
                "(sensor, slope, intercept, fecha_calibracion, usuario_id, notas) "
                "VALUES (%s, %s, %s, NOW(), %s, %s)",
                (sensor, slope, intercept, self.usuario_id, notas)
            )
            conn.commit()
            print(f"[BD] Calibración guardada: {sensor} slope={slope} intercept={intercept}")
            return True
        except Exception as e:
            print(f"[ERROR BD] No se pudo guardar calibración de {sensor}: {e}")
            self.db_conn = None
            return False

    def sincronizar_calibracion_inicial(self):
        """Al conectar: la BD es la fuente de verdad. Si hay calibración
        guardada para un sensor, se le manda al Arduino (sobreescribe su
        EEPROM). Si nunca se ha calibrado nada, se deja lo que el Arduino
        ya trae (valores por defecto o su última EEPROM)."""
        if not (self.serial and self.serial.is_open):
            return
        puerto_serie = self.serial

        def consultar():      # hilo de BD: una BD lenta no debe detener el control
            return {s: self.obtener_ultima_calibracion_bd(s) for s in ('ph', 'od', 'temp')}

        self._en_hilo_bd(consultar, callback=lambda cal: self._enviar_calibracion(puerto_serie, cal))

    def _enviar_calibracion(self, puerto_serie, cal):
        if cal is None or self.serial is not puerto_serie:
            return
        cal_ph = cal['ph']
        if cal_ph:
            self.enviar_comando(f"CAL:PH:{cal_ph['slope']:.6f},{cal_ph['intercept']:.6f}")
            print("[CAL] pH sincronizado desde BD hacia Arduino")

        cal_od = cal['od']
        if cal_od:
            # El modelo actual de OD600 (Beer-Lambert) SIEMPRE debe traer
            # intercept=0.0 -- si la fila más reciente en la BD trae un
            # intercept distinto, es casi seguro una calibración vieja de
            # cuando el modelo era una recta lineal simple. Aplicarla a
            # ciegas satura el cálculo del Arduino y deja el OD600 pegado
            # en el techo de la gráfica (3.5). Se avisa en consola en vez
            # de aplicarla en silencio.
            if abs(cal_od.get('intercept', 0.0)) > 1e-6:
                print(
                    f"[CAL][ADVERTENCIA] Calibración de OD600 en BD tiene intercept="
                    f"{cal_od['intercept']} (debería ser 0.0). Parece una calibración "
                    "obsoleta previa al modelo Beer-Lambert. Revisa/limpia la tabla "
                    "calibracion_sensores (ver limpiar_calibracion_od.sql) antes de confiar "
                    "en esta sincronización."
                )
            self.enviar_comando(f"CAL:OD:{cal_od['slope']:.6f},{cal_od['intercept']:.6f}")
            print("[CAL] OD600 sincronizado desde BD hacia Arduino")

        cal_temp = cal['temp']
        if cal_temp:
            self.enviar_comando(f"CAL:TEMP:{cal_temp['intercept']:.6f}")
            print("[CAL] Temperatura sincronizada desde BD hacia Arduino")

        # Pedir confirmación de lo que quedó cargado en el Arduino
        self.after(500, self.solicitar_calibracion_actual)

    # ================= Parámetros de proceso (editables desde el panel) =================
    def _get_param(self, ruta):
        partes = ruta.split('.')
        obj = getattr(self, partes[0])
        for p in partes[1:]:
            obj = obj[p]
        return obj

    def _set_param(self, ruta, valor):
        partes = ruta.split('.')
        if len(partes) == 1:
            setattr(self, partes[0], valor)
            return
        obj = getattr(self, partes[0])
        for p in partes[1:-1]:
            obj = obj[p]
        obj[partes[-1]] = valor

    def validar_parametros(self, valores):
        """Devuelve un texto de error o None. Revisa rangos y coherencia entre parámetros."""
        v = {r: valores.get(r, self._get_param(r)) for _, _, _, _, r, *_ in ESQUEMA_PARAMETROS}
        if v['rango_control.temperatura.min'] >= v['rango_control.temperatura.max']:
            return "La temperatura mínima debe ser menor que la máxima."
        if v['rango_control.ph.min'] >= v['rango_control.ph.max']:
            return "El pH mínimo debe ser menor que el máximo."
        if v['rango_control.od600_induccion'] >= v['rango_control.od600_cosecha']:
            return "El umbral de inducción debe ser menor que el de cosecha."
        # Comprobaciones de los parámetros nuevos: solo si vienen en 'valores' (el panel los manda
        # siempre; un parametros_proceso.json anterior no los trae y no debe invalidarse por ellos).
        if 'pid_temp.setpoint' in valores and not (
                v['rango_control.temperatura.min'] <= v['pid_temp.setpoint'] < v['rango_control.temperatura.max']):
            return "La temperatura objetivo del PID debe estar entre el mínimo y el máximo de temperatura."
        return None

    def aplicar_parametros(self, valores, bombas_con_sensor=None, registrar=True):
        cambios = []
        for ruta, nuevo in valores.items():
            anterior = self._get_param(ruta)
            if anterior != nuevo:
                cambios.append(f"{ruta.split('.')[-1]} {anterior}→{nuevo}")
            self._set_param(ruta, nuevo)
        if bombas_con_sensor is not None and sorted(bombas_con_sensor) != sorted(self.flujo_cfg['bombas_con_sensor']):
            cambios.append(f"bombas_con_sensor {self.flujo_cfg['bombas_con_sensor']}→{sorted(bombas_con_sensor)}")
            self.flujo_cfg['bombas_con_sensor'] = sorted(bombas_con_sensor)
        # El volumen vigente del pulso de NaOH sigue al valor base mientras no se haya duplicado.
        est = self._ph_estado
        if not est['bombeando'] and est['dosis_consecutivas'] == 0:
            est['volumen_actual_ml'] = self.ph_dosificacion['volumen_base_ml']
        self.guardar_parametros()
        if cambios and registrar:
            self._en_hilo_bd(self.registrar_evento_bd, ("Parámetros modificados: " + "; ".join(cambios))[:250])
        return cambios

    def guardar_parametros(self):
        datos = {ruta: self._get_param(ruta) for _, _, _, _, ruta, *_ in ESQUEMA_PARAMETROS}
        datos['flujo_cfg.bombas_con_sensor'] = list(self.flujo_cfg['bombas_con_sensor'])
        datos['flujo_cfg.sensor_validado'] = bool(self.flujo_cfg['sensor_validado'])
        try:
            import json
            with open(PARAMS_ARCHIVO, "w", encoding="utf-8") as f:
                json.dump(datos, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[PARAMS] No se pudo guardar {PARAMS_ARCHIVO}: {e}")

    def cargar_parametros(self):
        """Carga parametros_proceso.json (si existe) sobre los valores por defecto del código."""
        import json
        if not os.path.exists(PARAMS_ARCHIVO):
            return
        try:
            with open(PARAMS_ARCHIVO, encoding="utf-8") as f:
                datos = json.load(f)
        except Exception as e:
            print(f"[PARAMS] No se pudo leer {PARAMS_ARCHIVO}: {e}")
            return
        cargados = {}
        for _, _, _, _, ruta, minimo, maximo, entero in ESQUEMA_PARAMETROS:
            if ruta in datos:
                try:
                    val = int(datos[ruta]) if entero else float(datos[ruta])
                    if minimo <= val <= maximo:
                        cargados[ruta] = val
                except (TypeError, ValueError):
                    pass
        if self.validar_parametros(cargados) is None:
            for ruta, val in cargados.items():
                self._set_param(ruta, val)
        bombas = datos.get('flujo_cfg.bombas_con_sensor')
        if isinstance(bombas, list):
            self.flujo_cfg['bombas_con_sensor'] = [b for b in bombas if b in BOMBAS_DOSIFICACION]
        self.flujo_cfg['sensor_validado'] = bool(datos.get('flujo_cfg.sensor_validado', False))
        self._ph_estado['volumen_actual_ml'] = self.ph_dosificacion['volumen_base_ml']
        print(f"[PARAMS] Parámetros cargados de {PARAMS_ARCHIVO}")

    # ================= Medición de volumen con el sensor de flujo =================
    @staticmethod
    def _verif_vacia():
        return {'esperado_ml_acum': 0.0, 'pulsos_acum': 0, 'veredicto': 'SIN DATOS',
                'ultimo_esperado_ml': None, 'ultimo_medido_ml': None, 'detalle': ''}

    def _flujo_inicio(self, num, esperado_ml):
        """Al arrancar un pulso: guarda el conteo de pulsos del sensor (si esa línea tiene sensor).
        Se llama ANTES de enviar el relé ON, así el FLOW llega al Arduino antes que el arranque."""
        if num not in self.flujo_cfg['bombas_con_sensor']:
            return
        med = {'ini': None, 'esperado_ml': esperado_ml}
        self._flujo_medicion[num] = med
        if not self.solicitar_pulsos(lambda n, m=med: m.__setitem__('ini', n)):
            self._flujo_medicion.pop(num, None)

    def _flujo_fin(self, num):
        if num in self._flujo_medicion:
            self.solicitar_pulsos(lambda n, k=num: self._evaluar_flujo(k, n))

    def _evaluar_flujo(self, num, pulsos_fin):
        """Compara lo dosificado contra lo que contó el sensor. Con 1.38 pulsos/mL un pulso de 1 mL
        solo da 1-2 pulsos (±0.7 mL), así que hay DOS niveles de veredicto:
          · VOLUMEN (OK / FUERA DE TOLERANCIA / SIN FLUJO): cuando los pulsos esperados acumulados
            llegan a 'min_pulsos_verif'.
          · PRESENCIA (FLUJO DETECTADO / SIN FLUJO): por cada dosis, solo si el sensor está
            VALIDADO (una prueba demostró que cuenta pulsos a este caudal). Sin validar, no se
            alarma: un sensor que no gira a caudal bajo daría cero pulsos con la bomba sana."""
        med = self._flujo_medicion.pop(num, None)
        if not med or med['ini'] is None:
            return
        cfg = self.flujo_cfg
        k_ml = cfg['pulsos_por_litro'] / 1000.0          # pulsos por mL
        delta = max(0, pulsos_fin - med['ini'])
        v = self._flujo_verif[num]
        v['esperado_ml_acum'] += med['esperado_ml']
        v['pulsos_acum'] += delta
        v['ultimo_esperado_ml'] = med['esperado_ml']
        v['ultimo_medido_ml'] = delta / k_ml
        nombre = BOMBAS_DOSIFICACION[num][0]
        esperados_dosis = med['esperado_ml'] * k_ml
        resolucion = 1.0 / k_ml
        problema = False
        if v['esperado_ml_acum'] * k_ml >= cfg['min_pulsos_verif']:
            medido = v['pulsos_acum'] / k_ml
            esperado = v['esperado_ml_acum']
            desv = (medido - esperado) / esperado * 100
            if v['pulsos_acum'] == 0:
                v['veredicto'] = 'SIN FLUJO'
            elif abs(desv) <= cfg['tolerancia_pct']:
                v['veredicto'] = 'OK'
            else:
                v['veredicto'] = 'FUERA DE TOLERANCIA'
            v['detalle'] = f"esperado {esperado:.2f} mL, medido {medido:.2f} mL ({desv:+.0f}%)"
            v['esperado_ml_acum'] = 0.0
            v['pulsos_acum'] = 0
            problema = v['veredicto'] != 'OK'
        elif cfg['sensor_validado'] and esperados_dosis >= 1.0:
            if delta == 0:
                v['veredicto'] = 'SIN FLUJO'
                v['detalle'] = f"0 pulsos (esperados ≈ {esperados_dosis:.1f})"
                v['esperado_ml_acum'] = 0.0
                v['pulsos_acum'] = 0
                problema = True
            else:
                v['veredicto'] = 'FLUJO DETECTADO'
                v['detalle'] = (f"{delta} pulsos ≈ {delta / k_ml:.1f} mL (±{resolucion:.1f} mL; resolución "
                                "insuficiente para validar el volumen exacto)")
        else:
            v['veredicto'] = 'ACUMULANDO'
            razon = "" if cfg['sensor_validado'] else " · sensor SIN VALIDAR"
            v['detalle'] = (f"{v['pulsos_acum']} pulsos, se necesitan ≥{cfg['min_pulsos_verif']} esperados "
                            f"(resolución {k_ml:.2f} pulsos/mL){razon}")
        msg = f"Verificación de flujo {nombre}: {v['veredicto']} - {v['detalle']}"
        print(f"[FLUJO] {msg}")
        self._en_hilo_bd(self.registrar_evento_bd, msg)
        if problema and cfg['sensor_validado']:
            self._avisos_pendientes.append((num, (
                f"La verificación de la bomba de {nombre} dio '{v['veredicto']}': {v['detalle']}.\n\n"
                "Revisa que el reservorio no esté vacío, que la manguera no esté doblada o con aire "
                "y que la bomba gire. Si la dosis no llegó al cultivo, la inducción puede haber fallado.")))

    # ================= Prueba de bombas (calibración de caudal) =================
    def iniciar_prueba_bomba(self, num, segundos):
        """Enciende una bomba 'segundos' con el cultivo detenido. Devuelve un texto de error o None."""
        if not (self.serial and self.serial.is_open):
            return "Conecta primero el Arduino."
        if self.emergencia or self.pausado:
            return "Hay un paro de emergencia activo."
        if self.etapa not in ("READY", "DONE"):
            return "Solo se puede probar una bomba con el cultivo detenido (etapa READY o DONE)."
        if self._prueba_bomba and not self._prueba_bomba['terminada']:
            return "Ya hay una prueba en curso."
        prueba = {'num': num, 'segundos': segundos, 'fin': time.time() + segundos, 'ini': None,
                  'pulsos': None, 'terminada': False, 'cancelada': False, 'apagada_en': None}
        self._prueba_bomba = prueba
        self.solicitar_pulsos(lambda n, p=prueba: p.__setitem__('ini', n))
        setattr(self, BOMBAS_DOSIFICACION[num][2], True)
        self.rele_estados[num] = True
        self._enviar_estado_reles()
        return None

    def _vigilar_prueba_bomba(self):
        p = self._prueba_bomba
        if not p or p['terminada']:
            return
        ahora = time.time()
        if self.emergencia or self.pausado:
            p['terminada'] = p['cancelada'] = True
            return
        if p['fin'] is not None and ahora >= p['fin']:
            p['fin'] = None
            p['apagada_en'] = ahora
            setattr(self, BOMBAS_DOSIFICACION[p['num']][2], False)
            self.rele_estados[p['num']] = False
            self._enviar_estado_reles()

            def cb_fin(n, pr=p):
                if pr['ini'] is not None:
                    pr['pulsos'] = max(0, n - pr['ini'])
                pr['terminada'] = True
            # 1.5 s después para contar los pulsos que aún caen tras apagar la bomba
            self.after(1500, lambda: self.solicitar_pulsos(cb_fin))
        elif p['apagada_en'] is not None and ahora - p['apagada_en'] > 6:
            p['terminada'] = True   # el sensor no respondió

    # ================= Diagnóstico del equipo =================
    def diagnostico_equipo(self):
        """Lista de (nombre, texto, nivel) con nivel 'ok' | 'aviso' | 'error'."""
        filas = []
        conectado = bool(self.serial and self.serial.is_open)
        filas.append(("Conexión serial", "Arduino conectado" if conectado else "Desconectado",
                      "ok" if conectado else "error"))
        ts = self._ultima_telemetria_ts
        if ts is None:
            filas.append(("Telemetría", "Aún no llega ninguna lectura", "error" if conectado else "aviso"))
        else:
            edad = time.time() - ts
            filas.append(("Telemetría", f"Última lectura hace {edad:.0f} s",
                          "ok" if edad < 3 else ("aviso" if edad < 10 else "error")))
        ud = self.ultimos_datos
        if ud:
            temp, ph, od = ud
            for nombre, valor, lo, hi, fmt in (("Temperatura", temp, 0, 100, f"{temp:.1f} °C"),
                                               ("pH", ph, 0, 14, f"{ph:.2f}"),
                                               ("OD600", od, -0.2, 6, f"{od:.3f}")):
                ok = lo <= valor <= hi
                filas.append((nombre, fmt if ok else f"{fmt} · fuera de rango físico (¿sensor desconectado?)",
                              "ok" if ok else "error"))
        with self.flujo_lock:
            pulsos = self.flujo_pulsos
            alertas = list(self.alertas_flujo.keys())
        k_ml = self.flujo_cfg['pulsos_por_litro'] / 1000.0
        validado = self.flujo_cfg['sensor_validado']
        filas.append(("Sensor de flujo", f"{pulsos} pulsos acumulados · K = {self.flujo_cfg['pulsos_por_litro']:.0f} pulsos/L "
                      f"({k_ml:.2f} pulsos/mL, ±{1 / k_ml:.2f} mL por pulso)", "ok"))
        filas.append(("Validación del sensor",
                      "VALIDADO: contó pulsos a este caudal en la prueba" if validado else
                      "SIN VALIDAR: haz una prueba de 60 s de la bomba de IPTG en Calibración → Bombas y flujo; "
                      "mientras tanto no genera alarmas",
                      "ok" if validado else "aviso"))
        for n_s in self.flujo_cfg['bombas_con_sensor']:
            nom_s, cfg_s, _ = BOMBAS_DOSIFICACION[n_s]
            lpm = getattr(self, cfg_s)['flujo_bomba_ml_s'] * 60 / 1000.0
            minimo = self.flujo_cfg['rango_min_lpm']
            if lpm < minimo:
                filas.append(("Caudal vs. sensor",
                              f"La bomba de {nom_s} mueve {lpm:.3f} L/min, por debajo del mínimo del sensor "
                              f"({minimo} L/min): las lecturas pueden ser poco confiables", "aviso"))
        if alertas:
            nombres = ", ".join(BOMBAS_DOSIFICACION.get(n, (f"relé {n}",))[0] for n in alertas)
            filas.append(("Alarma de flujo", f"Bomba sin flujo: {nombres}", "error"))
        totales = {2: f"{self._ph_estado['total_naoh_ml']:.2f} mL dosificados",
                   3: f"{self._iptg_estado['total_ml']:.2f} mL dosificados", 4: "", 7: ""}
        for num, (nombre, _, attr) in BOMBAS_DOSIFICACION.items():
            partes = ["ENCENDIDA" if getattr(self, attr) else "apagada"]
            if totales.get(num):
                partes.append(totales[num])
            if num in self.flujo_cfg['bombas_con_sensor']:
                v = self._flujo_verif[num]
                nivel = {'OK': 'ok', 'ACUMULANDO': 'ok', 'SIN DATOS': 'aviso'}.get(v['veredicto'], 'error')
                partes.append(f"verificación: {v['veredicto']}" + (f" ({v['detalle']})" if v['detalle'] else ""))
            else:
                nivel = "aviso"
                partes.append("sin sensor de flujo en esta línea (no verificable)")
            filas.append((f"Bomba {nombre}", " · ".join(partes), nivel))
        filas.append(("Calefactor", "ENCENDIDO" if self.rele_estados.get(1) else "apagado", "ok"))
        return filas

    def abrir_parametros(self, pestana=None):
        if self.ventana_parametros is not None and self.ventana_parametros.winfo_exists():
            self.ventana_parametros.lift()
            self.ventana_parametros.focus_force()
            return
        self.ventana_parametros = ParametrosWindow(self, pestana)

    def abrir_calibracion(self):
        if not (self.serial and self.serial.is_open):
            mostrar_aviso(self, "Calibración", "Conecta primero el Arduino")
            return
        if self.ventana_calibracion is not None and self.ventana_calibracion.winfo_exists():
            self.ventana_calibracion.lift()
            self.ventana_calibracion.focus_force()
            return
        self.ventana_calibracion = CalibracionWindow(self)

    def on_closing(self):
        """Limpieza completa al cerrar el Dashboard: cancela los after()
        periódicos, detiene la animación del P&ID, cierra el puerto serial
        y la conexión a BD, destruye la ventana y detiene el mainloop: el
        login se destruye al iniciar sesión, así que el dashboard es la última
        ventana y cerrarlo termina todo el programa."""
        if not self.is_running:
            # Ya se está cerrando (evita doble ejecución si el usuario
            # dispara el cierre dos veces, ej. click rápido doble en la X).
            return

        print("Cerrando Dashboard - limpiando recursos...")
        self.is_running = False

        for nombre, after_id in self._after_ids.items():
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        self._after_ids = {}

        if hasattr(self, "pid"):
            try:
                self.pid.detener()
            except Exception:
                pass

        if self.serial and self.serial.is_open:
            try:
                self.serial.close()
            except Exception:
                pass
            self.serial = None

        if self.db_conn:
            try:
                self.db_conn.close()
            except Exception:
                pass
            self.db_conn = None

        if self.ventana_calibracion is not None and self.ventana_calibracion.winfo_exists():
            try:
                self.ventana_calibracion.destroy()
            except Exception:
                pass

        try:
            self.destroy()
        except Exception:
            pass
        # El login ya se destruyó al iniciar sesión, así que esta era la última ventana: se
        # detiene el mainloop para que el programa termine del todo (antes quedaba el login
        # escondido con la contraseña escrita, y el proceso no terminaba).
        try:
            self.quit()
        except Exception:
            pass


class CalibracionWindow(ctk.CTkToplevel):
    """Wizard de calibración de 2 puntos para pH y OD600, y de offset para
    temperatura. Lee voltaje crudo del Arduino (comando RAW), promedia
    varias muestras, calcula pendiente/intercepto y aplica + guarda.

    La ventana ahora se dimensiona como proporción de la pantalla (en vez
    de un tamaño fijo 620x560 que en pantallas grandes se veía chica y
    en pantallas chicas se veía cortada), es redimensionable, tiene un
    tamaño mínimo razonable y queda centrada sobre el Dashboard."""

    MUESTRAS_POR_PUNTO = 6
    INTERVALO_MUESTRA_MS = 400

    def __init__(self, app: "DashboardApp"):
        super().__init__(app)
        self.app = app
        self.title("Calibración de Sensores")

        ancho_pantalla = self.winfo_screenwidth()
        alto_pantalla = self.winfo_screenheight()
        ancho = min(760, max(620, int(ancho_pantalla * 0.45)))
        alto = min(760, max(600, int(alto_pantalla * 0.75)))
        x = (ancho_pantalla - ancho) // 2
        y = (alto_pantalla - alto) // 2
        self.geometry(f"{ancho}x{alto}+{x}+{y}")
        self.minsize(600, 560)
        self.resizable(True, True)
        self.transient(app)

        self.punto_ph = {1: None, 2: None}   # voltaje promedio capturado
        self.od_v0_capturado = None          # voltaje "blanco" (OD:BLANK) recién leído
        self.punto_od2 = None                # voltaje promedio del punto de OD600 conocido

        tabview = ctk.CTkTabview(self)
        tabview.pack(expand=True, fill="both", padx=15, pady=15)

        self.tab_ph = tabview.add("pH")
        self.tab_od = tabview.add("OD600 (Turbidez)")
        self.tab_temp = tabview.add("Temperatura")
        self.tab_bombas = tabview.add("Bombas y flujo")
        self._pruebas_ui = {}

        self._construir_tab_ph()
        self._construir_tab_od()
        self._construir_tab_temp()
        self._construir_tab_bombas()

        # Refrescar la calibración vigente en el Arduino al abrir
        self.app.solicitar_calibracion_actual()
        self.after(600, self._mostrar_calibracion_vigente)

    # ---------- pH ----------
    def _construir_tab_ph(self):
        t = self.tab_ph
        ctk.CTkLabel(t, text="Calibración de pH (2 puntos)", font=(FUENTE, 16, "bold")).pack(pady=(10, 5))
        ctk.CTkLabel(
            t, justify="left",
            text="1) Sumerge el sensor en el buffer del Punto 1, espera a que se estabilice\n"
                 "   y presiona 'Leer'. 2) Repite con el buffer del Punto 2 (ej. 7.0 y 4.0)."
        ).pack(pady=(0, 10))

        self.lbl_cal_ph_vigente = ctk.CTkLabel(t, text="Calibración vigente en Arduino: ---")
        self.lbl_cal_ph_vigente.pack(pady=(0, 10))

        f1 = ctk.CTkFrame(t)
        f1.pack(pady=6, fill="x", padx=20)
        ctk.CTkLabel(f1, text="Punto 1 - valor de buffer (pH):").pack(side="left", padx=5)
        self.entry_ph1 = ctk.CTkEntry(f1, width=80)
        self.entry_ph1.insert(0, "7.00")
        self.entry_ph1.pack(side="left", padx=5)
        self.btn_ph1 = ctk.CTkButton(f1, text="Leer voltaje", command=lambda: self._iniciar_lectura_punto('ph', 1))
        self.btn_ph1.pack(side="left", padx=10)
        self.lbl_ph1 = ctk.CTkLabel(f1, text="Voltaje: ---")
        self.lbl_ph1.pack(side="left", padx=5)

        f2 = ctk.CTkFrame(t)
        f2.pack(pady=6, fill="x", padx=20)
        ctk.CTkLabel(f2, text="Punto 2 - valor de buffer (pH):").pack(side="left", padx=5)
        self.entry_ph2 = ctk.CTkEntry(f2, width=80)
        self.entry_ph2.insert(0, "4.00")
        self.entry_ph2.pack(side="left", padx=5)
        self.btn_ph2 = ctk.CTkButton(f2, text="Leer voltaje", command=lambda: self._iniciar_lectura_punto('ph', 2))
        self.btn_ph2.pack(side="left", padx=10)
        self.lbl_ph2 = ctk.CTkLabel(f2, text="Voltaje: ---")
        self.lbl_ph2.pack(side="left", padx=5)

        self.lbl_ph_resultado = ctk.CTkLabel(t, text="")
        self.lbl_ph_resultado.pack(pady=10)

        self.btn_ph_aplicar = ctk.CTkButton(
            t, text="Calcular y Aplicar Calibración de pH", fg_color="#388e3c", hover_color="#2e7d32",
            command=self._aplicar_calibracion_ph
        )
        self.btn_ph_aplicar.pack(pady=10)

    # ---------- OD600 ----------
    def _construir_tab_od(self):
        t = self.tab_od
        ctk.CTkLabel(t, text="Calibración de Turbidez / OD600 (Beer-Lambert)", font=(FUENTE, 16, "bold")).pack(pady=(10, 5))
        ctk.CTkLabel(
            t, justify="left",
            text="El Arduino calcula OD600 = slope * (-log10(V / V_blanco)) + intercept.\n"
                 "1) Con el sensor en medio de cultivo SIN inóculo, presiona 'Capturar blanco'.\n"
                 "2) Con una muestra de OD600 conocido (espectrofotómetro), lee su voltaje\n"
                 "   e indica el valor conocido para calcular la pendiente."
        ).pack(pady=(0, 10))

        self.lbl_cal_od_vigente = ctk.CTkLabel(t, text="Calibración vigente en Arduino: ---")
        self.lbl_cal_od_vigente.pack(pady=(0, 10))

        f1 = ctk.CTkFrame(t)
        f1.pack(pady=6, fill="x", padx=20)
        ctk.CTkLabel(f1, text="Punto 1 - Blanco (sin inóculo):").pack(side="left", padx=5)
        self.btn_od_blank = ctk.CTkButton(f1, text="Capturar blanco (OD:BLANK)",
                                           command=self._capturar_blanco_od)
        self.btn_od_blank.pack(side="left", padx=10)
        self.lbl_od_blank = ctk.CTkLabel(f1, text="V_blanco: ---")
        self.lbl_od_blank.pack(side="left", padx=5)

        f2 = ctk.CTkFrame(t)
        f2.pack(pady=6, fill="x", padx=20)
        ctk.CTkLabel(f2, text="Punto 2 - OD600 conocido (muestra):").pack(side="left", padx=5)
        self.entry_od2 = ctk.CTkEntry(f2, width=80)
        self.entry_od2.insert(0, "1.00")
        self.entry_od2.pack(side="left", padx=5)
        self.btn_od2 = ctk.CTkButton(f2, text="Leer voltaje", command=self._leer_punto_od2)
        self.btn_od2.pack(side="left", padx=10)
        self.lbl_od2 = ctk.CTkLabel(f2, text="Voltaje: ---")
        self.lbl_od2.pack(side="left", padx=5)

        self.lbl_od_resultado = ctk.CTkLabel(t, text="")
        self.lbl_od_resultado.pack(pady=10)

        self.btn_od_aplicar = ctk.CTkButton(
            t, text="Calcular y Aplicar Calibración de OD600", fg_color="#388e3c", hover_color="#2e7d32",
            command=self._aplicar_calibracion_od
        )
        self.btn_od_aplicar.pack(pady=10)

    # ---------- Temperatura ----------
    def _construir_tab_temp(self):
        t = self.tab_temp
        ctk.CTkLabel(t, text="Calibración de Temperatura (offset)", font=(FUENTE, 16, "bold")).pack(pady=(10, 5))
        ctk.CTkLabel(
            t, justify="left",
            text="Coloca un termómetro de referencia junto al DS18B20, espera a que\n"
                 "ambas lecturas se estabilicen e ingresa la temperatura de referencia."
        ).pack(pady=(0, 10))

        self.lbl_cal_temp_vigente = ctk.CTkLabel(t, text="Offset vigente en Arduino: ---")
        self.lbl_cal_temp_vigente.pack(pady=(0, 10))

        self.lbl_temp_actual = ctk.CTkLabel(t, text="Lectura actual del sensor: ---")
        self.lbl_temp_actual.pack(pady=5)

        f1 = ctk.CTkFrame(t)
        f1.pack(pady=10)
        ctk.CTkLabel(f1, text="Temperatura de referencia (°C):").pack(side="left", padx=5)
        self.entry_temp_ref = ctk.CTkEntry(f1, width=80)
        self.entry_temp_ref.pack(side="left", padx=5)

        self.btn_temp_aplicar = ctk.CTkButton(
            t, text="Calcular y Aplicar Offset de Temperatura", fg_color="#388e3c", hover_color="#2e7d32",
            command=self._aplicar_calibracion_temp
        )
        self.btn_temp_aplicar.pack(pady=15)

        self._refrescar_temp_actual()

    def _refrescar_temp_actual(self):
        if not self.winfo_exists():
            return
        with self.app.datos_lock:
            if self.app.ultimos_datos:
                temp = self.app.ultimos_datos[0]
                self.lbl_temp_actual.configure(text=f"Lectura actual del sensor: {temp:.2f} °C")
        self.after(1000, self._refrescar_temp_actual)

    # ---------- Lectura de voltaje crudo (promedio de N muestras) ----------
    def _iniciar_lectura_punto(self, tipo, punto):
        botones = {
            ('ph', 1): self.btn_ph1, ('ph', 2): self.btn_ph2,
        }
        labels = {
            ('ph', 1): self.lbl_ph1, ('ph', 2): self.lbl_ph2,
        }
        botones[(tipo, punto)].configure(state="disabled")
        labels[(tipo, punto)].configure(text="Leyendo...")
        self._muestras_actuales = []
        self._colectar_muestra(tipo, punto, self.MUESTRAS_POR_PUNTO)

    def _colectar_muestra(self, tipo, punto, restantes):
        self.app.solicitar_raw()
        self.after(self.INTERVALO_MUESTRA_MS, lambda: self._revisar_muestra(tipo, punto, restantes))

    def _revisar_muestra(self, tipo, punto, restantes):
        with self.app.raw_lock:
            raw = self.app.ultimo_raw
        if raw:
            v_ph, v_od, ts = raw
            if time.time() - ts < 1.5:  # dato fresco
                valor = v_ph if tipo == 'ph' else v_od
                self._muestras_actuales.append(valor)

        if restantes > 1:
            self._colectar_muestra(tipo, punto, restantes - 1)
        else:
            self._finalizar_lectura_punto(tipo, punto)

    def _finalizar_lectura_punto(self, tipo, punto):
        botones = {
            ('ph', 1): self.btn_ph1, ('ph', 2): self.btn_ph2,
        }
        labels = {
            ('ph', 1): self.lbl_ph1, ('ph', 2): self.lbl_ph2,
        }
        botones[(tipo, punto)].configure(state="normal")

        if not self._muestras_actuales:
            labels[(tipo, punto)].configure(text="Voltaje: SIN DATOS")
            mostrar_aviso(self, "Calibración", "No se recibió respuesta del Arduino. Verifica la conexión.")
            return

        promedio = sum(self._muestras_actuales) / len(self._muestras_actuales)
        labels[(tipo, punto)].configure(text=f"Voltaje: {promedio:.4f} V")

        if tipo == 'ph':
            self.punto_ph[punto] = promedio

    # ---------- OD600: captura de blanco y punto de muestra ----------
    def _capturar_blanco_od(self):
        """Pide al Arduino que capture V0 físicamente (comando OD:BLANK), en
        vez de tomar un voltaje 'blanco' y meterlo en una recta lineal como
        si fuera pH. od_v0 vive en el Arduino/EEPROM; aquí solo esperamos
        la confirmación para reflejarla en la UI."""
        self.btn_od_blank.configure(state="disabled")
        self.lbl_od_blank.configure(text="Capturando...")
        with self.app.raw_lock:
            self.app.ultimo_blank_od = None
        self.app.enviar_comando("OD:BLANK")
        self.after(700, self._revisar_blanco_od)

    def _revisar_blanco_od(self):
        self.btn_od_blank.configure(state="normal")
        with self.app.raw_lock:
            blank = self.app.ultimo_blank_od
        if not blank:
            self.lbl_od_blank.configure(text="V_blanco: SIN RESPUESTA")
            mostrar_aviso(self, "Calibración OD600", "No se recibió confirmación del blanco. Verifica la conexión.")
            return
        v0, ts = blank
        self.od_v0_capturado = v0
        self.lbl_od_blank.configure(text=f"V_blanco: {v0:.4f} V")

    def _leer_punto_od2(self):
        if self.od_v0_capturado is None:
            mostrar_aviso(self, "Calibración OD600", "Primero captura el blanco (Punto 1).")
            return
        self.btn_od2.configure(state="disabled")
        self.lbl_od2.configure(text="Leyendo...")
        self._muestras_od2 = []
        self._colectar_muestra_od2(self.MUESTRAS_POR_PUNTO)

    def _colectar_muestra_od2(self, restantes):
        self.app.solicitar_raw()
        self.after(self.INTERVALO_MUESTRA_MS, lambda: self._revisar_muestra_od2(restantes))

    def _revisar_muestra_od2(self, restantes):
        with self.app.raw_lock:
            raw = self.app.ultimo_raw
        if raw:
            v_ph, v_od, ts = raw
            if time.time() - ts < 1.5:
                self._muestras_od2.append(v_od)

        if restantes > 1:
            self._colectar_muestra_od2(restantes - 1)
        else:
            self.btn_od2.configure(state="normal")
            if not self._muestras_od2:
                self.lbl_od2.configure(text="Voltaje: SIN DATOS")
                mostrar_aviso(self, "Calibración OD600", "No se recibió respuesta del Arduino. Verifica la conexión.")
                return
            self.punto_od2 = sum(self._muestras_od2) / len(self._muestras_od2)
            self.lbl_od2.configure(text=f"Voltaje: {self.punto_od2:.4f} V")

    # ---------- Cálculo y aplicación ----------
    def _calcular_recta(self, v1, y1, v2, y2):
        if v1 == v2:
            return None
        slope = (y2 - y1) / (v2 - v1)
        intercept = y1 - slope * v1
        return slope, intercept

    # Separación mínima de voltaje considerada "señal real" (por debajo de
    # esto, el ADC de 10 bits (~4.9 mV/cuenta) solo está viendo ruido y
    # cualquier pendiente calculada será inestable/sin sentido).
    VOLTAJE_MIN_SEPARACION = 0.05

    # Un |slope| mayor a esto es prácticamente imposible en un circuito
    # real, tanto para pH (ADC 0-5V mapeado a pH 0-14: slope típico de
    # orden bajo, ±2 a ±10) como para OD600 (modelo Beer-Lambert). Un
    # slope disparado significa que los dos puntos de calibración eran
    # casi indistinguibles entre sí (voltajes casi idénticos en pH, o
    # razón V/V_blanco casi 1 en OD600), y produce una lectura siempre
    # recortada en un extremo (0/14 en pH, el techo de seguridad en
    # OD600) sin ningún error visible. Esto fue justo lo que causó que
    # ambos sensores se quedaran "pegados". Mismo umbral que usa el
    # firmware para rechazar CAL:PH/CAL:OD (ver SLOPE_SOSPECHOSO en
    # codigotesisV3.ino) -- se bloquea aquí también, sin opción de
    # forzarlo, porque el Arduino lo rechazaría de todas formas.
    SLOPE_SOSPECHOSO = 50.0

    def _aplicar_calibracion_ph(self):
        if self.punto_ph[1] is None or self.punto_ph[2] is None:
            mostrar_aviso(self, "Calibración pH", "Lee ambos puntos antes de calcular.")
            return

        if abs(self.punto_ph[1] - self.punto_ph[2]) < self.VOLTAJE_MIN_SEPARACION:
            mostrar_error(
                self, "Calibración pH",
                f"Los dos voltajes leídos son casi idénticos "
                f"({self.punto_ph[1]:.4f} V vs {self.punto_ph[2]:.4f} V, diferencia < "
                f"{self.VOLTAJE_MIN_SEPARACION*1000:.0f} mV).\n\n"
                "Con esa diferencia el cálculo solo ajusta ruido del ADC y produce una "
                "pendiente inestable. Verifica que el sensor esté realmente en el buffer "
                "correcto (o que no esté desconectado/flotando) antes de continuar."
            )
            return
        try:
            y1 = float(self.entry_ph1.get())
            y2 = float(self.entry_ph2.get())
        except ValueError:
            mostrar_error(self, "Calibración pH", "Los valores de buffer deben ser numéricos.")
            return

        recta = self._calcular_recta(self.punto_ph[1], y1, self.punto_ph[2], y2)
        if recta is None:
            mostrar_error(self, "Calibración pH", "Los dos voltajes leídos son iguales, no se puede calcular la recta.")
            return
        slope, intercept = recta

        if abs(slope) > self.SLOPE_SOSPECHOSO:
            # Bloqueo duro, sin opción de "aplicar de todas formas": el
            # firmware ahora rechaza este mismo umbral en CAL:PH (ver
            # codigotesisV3.ino, SLOPE_SOSPECHOSO), así que dejar que la
            # app diga "aplicado correctamente" aquí sería engañoso -- el
            # Arduino lo rechazaría en silencio y la calibración anterior
            # seguiría vigente sin que el usuario se entere.
            mostrar_error(
                self, "Slope de pH inusualmente grande",
                f"El slope calculado es {slope:.2f} (voltajes: {self.punto_ph[1]:.4f} V vs "
                f"{self.punto_ph[2]:.4f} V para buffers {y1}/{y2}).\n\n"
                "Un slope tan grande normalmente significa que los dos voltajes leídos son "
                "casi idénticos (a veces por una sola cuenta del ADC), y esto va a dejar el "
                "pH siempre pegado en 0 o en 14 sin importar la lectura real del sensor. El "
                "Arduino rechazaría este valor de todas formas.\n\n"
                "Verifica que el sensor esté realmente sumergido en cada buffer, que se haya "
                "enjuagado entre uno y otro, y que la lectura se haya estabilizado antes de "
                "presionar 'Leer'. Luego vuelve a leer ambos puntos e intenta de nuevo."
            )
            return

        self.lbl_ph_resultado.configure(text=f"slope={slope:.6f}  intercept={intercept:.6f}")

        if not self.app.enviar_comando(f"CAL:PH:{slope:.6f},{intercept:.6f}"):
            mostrar_error(self, "Calibración pH", "No se pudo enviar al Arduino (¿sigue conectado?).")
            return

        ok = self.app.guardar_calibracion_bd('ph', slope, intercept, notas=f"buffers {y1}/{y2}")
        if ok:
            mostrar_info(self, "Calibración pH", "Calibración de pH aplicada y guardada correctamente.")
        else:
            mostrar_aviso(self, "Calibración pH", "Se aplicó en el Arduino, pero no se pudo guardar en la BD.")

        self.after(500, self._mostrar_calibracion_vigente)

    def _aplicar_calibracion_od(self):
        """OD600 en el firmware se calcula con el modelo de Beer-Lambert:
            OD600 = od_slope * ( -log10(V / od_v0) ) + od_intercept
        NO como una recta lineal V->OD (ese era el bug: el wizard anterior
        ajustaba una recta v->OD igual que pH, pero el Arduino nunca
        consume esa recta así, y además nunca recibía el comando OD:BLANK,
        por lo que od_v0 se quedaba en 0 y OD600 siempre salía 0.000).

        Aquí: el Punto 1 (blanco) define od_v0 directamente en el Arduino
        (ver _capturar_blanco_od). El Punto 2 (muestra de OD600 conocido)
        se usa para resolver la pendiente, fijando intercept=0 -- que es lo
        físicamente correcto: en V=V0 (blanco), -log10(1)=0, así que
        OD600 debe dar 0 en el blanco.
        """
        import math

        if self.od_v0_capturado is None:
            mostrar_aviso(self, "Calibración OD600", "Captura primero el blanco (Punto 1).")
            return
        if self.punto_od2 is None:
            mostrar_aviso(self, "Calibración OD600", "Lee el voltaje del Punto 2 antes de calcular.")
            return

        v0 = self.od_v0_capturado
        v2 = self.punto_od2

        if abs(v2 - v0) < self.VOLTAJE_MIN_SEPARACION:
            mostrar_error(
                self, "Calibración OD600",
                f"El voltaje de la muestra ({v2:.4f} V) es casi idéntico al blanco "
                f"({v0:.4f} V); la diferencia es menor a {self.VOLTAJE_MIN_SEPARACION*1000:.0f} mV.\n\n"
                "Eso es ruido del ADC, no una señal real de turbidez: revisa que la muestra "
                "realmente tenga biomasa y que el sensor óptico esté bien alineado/limpio "
                "antes de calibrar."
            )
            return

        try:
            od2_conocido = float(self.entry_od2.get())
        except ValueError:
            mostrar_error(self, "Calibración OD600", "El valor de OD600 de la muestra debe ser numérico.")
            return

        if od2_conocido <= 0:
            mostrar_error(self, "Calibración OD600", "El OD600 conocido del Punto 2 debe ser mayor que 0.")
            return

        ratio = v2 / v0
        if ratio <= 0:
            mostrar_error(self, "Calibración OD600", "Voltaje inválido para calcular el logaritmo (¿sensor desconectado?).")
            return

        log_ratio = -math.log10(ratio)
        if abs(log_ratio) < 1e-3:
            mostrar_error(self, "Calibración OD600", "La razón V/V_blanco es prácticamente 1; no hay señal suficiente para calibrar.")
            return

        slope = od2_conocido / log_ratio
        intercept = 0.0

        # Igual que con pH: la separación de voltaje NO es suficiente para
        # detectar una calibración inestable, porque el modelo es
        # logarítmico. Dos voltajes que pasan el filtro de separación
        # mínima (VOLTAJE_MIN_SEPARACION) aún pueden dar una razón V/V0
        # muy cercana a 1 si V_blanco es grande, produciendo un slope
        # disparado que satura el OD600 en el techo de seguridad del
        # firmware (esto fue justo lo que causó que la gráfica se quedara
        # pegada en el techo otra vez).
        #
        # Bloqueo duro, sin opción de "aplicar de todas formas": el
        # firmware ahora rechaza este mismo umbral en CAL:OD (ver
        # codigotesisV3.ino, SLOPE_SOSPECHOSO), así que forzarlo aquí
        # solo terminaría en un rechazo silencioso del lado del Arduino.
        if abs(slope) > self.SLOPE_SOSPECHOSO:
            mostrar_error(
                self, "Slope de OD600 inusualmente grande",
                f"El slope calculado es {slope:.2f} (V_blanco={v0:.4f} V, muestra={v2:.4f} V, "
                f"OD600 conocido={od2_conocido}).\n\n"
                "Un slope tan grande normalmente significa que la razón V/V_blanco es casi 1, "
                "es decir que el sensor casi no detectó diferencia de turbidez entre el blanco "
                "y la muestra. Esto va a dejar el OD600 pegado en el techo de seguridad del "
                "firmware sin importar la lectura real. El Arduino rechazaría este valor de "
                "todas formas.\n\n"
                "Verifica que la muestra realmente tenga biomasa suficiente y que el sensor "
                "óptico esté limpio y bien alineado. Luego captura el blanco de nuevo e "
                "intenta la calibración otra vez."
            )
            return

        self.lbl_od_resultado.configure(
            text=f"V_blanco={v0:.4f}V  slope={slope:.6f}  intercept={intercept:.6f}"
        )

        # 1) Blanco ya fue enviado al Arduino con OD:BLANK (queda en EEPROM).
        # 2) Ahora enviamos slope/intercept.
        if not self.app.enviar_comando(f"CAL:OD:{slope:.6f},{intercept:.6f}"):
            mostrar_error(self, "Calibración OD600", "No se pudo enviar al Arduino (¿sigue conectado?).")
            return

        ok = self.app.guardar_calibracion_bd(
            'od', slope, intercept,
            notas=f"V_blanco={v0:.4f}V, punto2 OD={od2_conocido} @ {v2:.4f}V"
        )
        if ok:
            mostrar_info(self, "Calibración OD600", "Calibración de OD600 aplicada y guardada correctamente.")
        else:
            mostrar_aviso(self, "Calibración OD600", "Se aplicó en el Arduino, pero no se pudo guardar en la BD.")

        self.after(500, self._mostrar_calibracion_vigente)

    # Un offset de temperatura mayor a esto casi siempre indica un problema
    # de hardware (sensor flotando/mal contacto/dirección ROM incorrecta)
    # y no una desviación real de fábrica del DS18B20 (que suele ser <1°C).
    OFFSET_TEMP_SOSPECHOSO = 10.0

    def _aplicar_calibracion_temp(self):
        with self.app.datos_lock:
            actual = self.app.ultimos_datos[0] if self.app.ultimos_datos else None
        if actual is None:
            mostrar_aviso(self, "Calibración Temperatura", "Aún no hay lectura de temperatura del sensor.")
            return
        try:
            referencia = float(self.entry_temp_ref.get())
        except ValueError:
            mostrar_error(self, "Calibración Temperatura", "Ingresa la temperatura de referencia (numérica).")
            return

        # El offset ya incluido en 'actual' se retira antes de calcular el nuevo,
        # para no acumular offsets sobre offsets.
        offset_previo = self.app.calibracion_actual.get('temp', {}).get('offset') or 0.0
        lectura_sin_offset = actual - offset_previo
        nuevo_offset = referencia - lectura_sin_offset

        if abs(nuevo_offset) > self.OFFSET_TEMP_SOSPECHOSO:
            if not confirmar(
                self, "Offset inusualmente grande",
                f"El offset calculado es {nuevo_offset:.2f} °C (referencia={referencia:.2f} °C, "
                f"lectura cruda del sensor≈{lectura_sin_offset:.2f} °C).\n\n"
                "Un DS18B20 real casi nunca se desvía más de 1-2°C de fábrica. Un offset así "
                "de grande normalmente indica un problema de hardware (mal contacto, dirección "
                "ROM equivocada, cable suelto) más que una calibración legítima.\n\n"
                "¿Quieres aplicarlo de todas formas?"
            ):
                return

        if not self.app.enviar_comando(f"CAL:TEMP:{nuevo_offset:.4f}"):
            mostrar_error(self, "Calibración Temperatura", "No se pudo enviar al Arduino (¿sigue conectado?).")
            return

        # Se guarda con slope=1.0 fijo (no se usa) para mantener el esquema uniforme de la tabla
        ok = self.app.guardar_calibracion_bd('temp', 1.0, nuevo_offset, notas=f"ref={referencia}")
        if ok:
            mostrar_info(self, "Calibración Temperatura", f"Offset aplicado: {nuevo_offset:.4f} °C")
        else:
            mostrar_aviso(self, "Calibración Temperatura", "Se aplicó en el Arduino, pero no se pudo guardar en la BD.")

        self.after(500, self._mostrar_calibracion_vigente)

    # ---------- Bombas y sensor de flujo ----------
    def _construir_tab_bombas(self):
        t = self.tab_bombas
        ctk.CTkLabel(t, text="Calibración de bombas y sensor de flujo", font=(FUENTE, 16, "bold")).pack(pady=(8, 2))
        ctk.CTkLabel(
            t, justify="left",
            text="Con agua y el cultivo detenido: pon la manguera de salida en una probeta, elige el tiempo y\n"
                 "presiona 'Probar'. Escribe los mL que cayeron en la probeta y aplica el caudal. En la línea que\n"
                 "tiene el sensor de flujo, 'Calibrar K' ajusta los pulsos por litro con ese mismo volumen."
        ).pack(pady=(0, 6))
        self.lbl_resolucion = ctk.CTkLabel(t, text="", text_color=COLOR_TEXTO_SUAVE)
        self.lbl_resolucion.pack(pady=(0, 6))
        cont = ctk.CTkScrollableFrame(t)
        cont.pack(fill="both", expand=True, padx=6, pady=4)
        for num, (nombre, cfg_attr, _) in BOMBAS_DOSIFICACION.items():
            fr = ctk.CTkFrame(cont)
            fr.pack(fill="x", pady=6, padx=4)
            ui = {}
            ui['titulo'] = ctk.CTkLabel(fr, text="", font=(FUENTE, 14, "bold"))
            ui['titulo'].pack(anchor="w", padx=10, pady=(8, 2))
            f1 = ctk.CTkFrame(fr, fg_color="transparent")
            f1.pack(fill="x", padx=10, pady=2)
            ctk.CTkLabel(f1, text="Tiempo de prueba (s):").pack(side="left")
            ui['seg'] = ctk.CTkEntry(f1, width=70)
            if num in self.app.flujo_cfg['bombas_con_sensor']:
                # segundos para que el sensor cuente ≈25 pulsos (precisión ≈ ±4%), entre 10 y 120 s
                k_ml0 = self.app.flujo_cfg['pulsos_por_litro'] / 1000.0
                caudal0 = max(getattr(self.app, cfg_attr)['flujo_bomba_ml_s'], 1e-6)
                ui['seg'].insert(0, f"{min(120, max(10, round(25 / (caudal0 * k_ml0)))):d}")
            else:
                ui['seg'].insert(0, "10")
            ui['seg'].pack(side="left", padx=6)
            ui['btn_probar'] = ctk.CTkButton(f1, text="▶ Probar bomba", width=130,
                                             command=lambda n=num: self._probar_bomba(n))
            ui['btn_probar'].pack(side="left", padx=6)
            ui['lbl_estado'] = ctk.CTkLabel(f1, text="")
            ui['lbl_estado'].pack(side="left", padx=6)
            f2 = ctk.CTkFrame(fr, fg_color="transparent")
            f2.pack(fill="x", padx=10, pady=2)
            ctk.CTkLabel(f2, text="Volumen en probeta (mL):").pack(side="left")
            ui['probeta'] = ctk.CTkEntry(f2, width=80)
            ui['probeta'].pack(side="left", padx=6)
            ui['lbl_sensor'] = ctk.CTkLabel(f2, text="Sensor de flujo: ---")
            ui['lbl_sensor'].pack(side="left", padx=10)
            f3 = ctk.CTkFrame(fr, fg_color="transparent")
            f3.pack(fill="x", padx=10, pady=(2, 8))
            ui['btn_caudal'] = ctk.CTkButton(f3, text="Aplicar caudal", width=130, fg_color=COLOR_VERDE,
                                             hover_color=COLOR_VERDE_HOVER,
                                             command=lambda n=num: self._aplicar_caudal(n))
            ui['btn_caudal'].pack(side="left")
            ui['btn_k'] = ctk.CTkButton(f3, text="Calibrar K del sensor", width=160, fg_color="#7b1fa2",
                                        hover_color="#6a1b9a", command=lambda n=num: self._calibrar_k(n))
            ui['btn_k'].pack(side="left", padx=8)
            ui['lbl_res'] = ctk.CTkLabel(f3, text="")
            ui['lbl_res'].pack(side="left", padx=8)
            self._pruebas_ui[num] = ui
        self._refrescar_tab_bombas()

    def _refrescar_tab_bombas(self):
        cfg = self.app.flujo_cfg
        k_ml = cfg['pulsos_por_litro'] / 1000.0
        vol_pulso = self.app.iptg_dosificacion['volumen_pulso_ml']
        self.lbl_resolucion.configure(
            text=f"Sensor de flujo: K = {cfg['pulsos_por_litro']:.0f} pulsos/L = {k_ml:.2f} pulsos/mL  "
                 f"(un pulso de {vol_pulso:g} mL ≈ {vol_pulso * k_ml:.1f} pulsos)")
        for num, (nombre, cfg_attr, _) in BOMBAS_DOSIFICACION.items():
            ui = self._pruebas_ui[num]
            caudal = getattr(self.app, cfg_attr)['flujo_bomba_ml_s']
            con_sensor = num in cfg['bombas_con_sensor']
            ui['titulo'].configure(text=f"{nombre} · caudal actual {caudal:.3f} mL/s"
                                        + ("  ·  con sensor de flujo" if con_sensor else ""))
            if con_sensor:
                ui['btn_k'].pack(side="left", padx=8, before=ui['lbl_res'])
            else:
                ui['btn_k'].pack_forget()

    def _probar_bomba(self, num):
        ui = self._pruebas_ui[num]
        try:
            seg = float(ui['seg'].get().replace(",", "."))
            if not 1 <= seg <= 120:
                raise ValueError
        except ValueError:
            mostrar_error(self, "Prueba de bomba", "El tiempo debe estar entre 1 y 120 segundos.")
            return
        error = self.app.iniciar_prueba_bomba(num, seg)
        if error:
            mostrar_aviso(self, "Prueba de bomba", error)
            return
        ui['btn_probar'].configure(state="disabled")
        ui['lbl_res'].configure(text="")
        self._seguir_prueba(num)

    def _seguir_prueba(self, num):
        if not self.winfo_exists():
            return
        ui = self._pruebas_ui[num]
        p = self.app._prueba_bomba
        if not p or p['num'] != num:
            ui['btn_probar'].configure(state="normal")
            return
        if not p['terminada']:
            restante = max(0, (p['fin'] or time.time()) - time.time())
            ui['lbl_estado'].configure(text=f"Bombeando… {restante:.0f} s" if p['fin'] else "Contando pulsos…")
            self.after(300, lambda: self._seguir_prueba(num))
            return
        ui['btn_probar'].configure(state="normal")
        if p['cancelada']:
            ui['lbl_estado'].configure(text="Prueba cancelada")
            return
        ui['lbl_estado'].configure(text="Prueba terminada")
        if num in self.app.flujo_cfg['bombas_con_sensor'] and p['pulsos'] is not None:
            k_ml = self.app.flujo_cfg['pulsos_por_litro'] / 1000.0
            cfg = self.app.flujo_cfg
            ml = p['pulsos'] / k_ml
            if p['pulsos'] >= cfg['min_pulsos_validacion']:
                cfg['sensor_validado'] = True
                precision = 100.0 / p['pulsos']
                ui['lbl_sensor'].configure(
                    text=f"Sensor: {p['pulsos']} pulsos ≈ {ml:.2f} mL (±{precision:.0f}%) → "
                         f"{ml / p['segundos']:.3f} mL/s")
                ui['lbl_res'].configure(text="Sensor VALIDADO ✓")
            else:
                cfg['sensor_validado'] = False
                esperados = getattr(self.app, BOMBAS_DOSIFICACION[num][1])['flujo_bomba_ml_s'] * p['segundos'] * k_ml
                ui['lbl_sensor'].configure(text=f"Sensor: {p['pulsos']} pulsos (esperados ≈ {esperados:.0f})")
                ui['lbl_res'].configure(
                    text=f"Sensor NO validado: contó < {cfg['min_pulsos_validacion']} pulsos")
            self.app.guardar_parametros()
        else:
            ui['lbl_sensor'].configure(text="Sensor de flujo: sin sensor en esta línea")

    def _volumen_de_prueba(self, num):
        """mL de la prueba: el de la probeta si se escribió; si no, el del sensor de flujo."""
        ui = self._pruebas_ui[num]
        p = self.app._prueba_bomba
        if not p or p['num'] != num or not p['terminada'] or p['cancelada']:
            return None, None, "Primero corre una prueba de esta bomba."
        texto = ui['probeta'].get().strip().replace(",", ".")
        if texto:
            try:
                return float(texto), p, None
            except ValueError:
                return None, None, "El volumen de la probeta no es un número."
        if num in self.app.flujo_cfg['bombas_con_sensor'] and p['pulsos']:
            return p['pulsos'] / (self.app.flujo_cfg['pulsos_por_litro'] / 1000.0), p, None
        return None, None, "Escribe los mL de la probeta (esta línea no tiene sensor de flujo o no contó pulsos)."

    def _aplicar_caudal(self, num):
        vol, p, err = self._volumen_de_prueba(num)
        if err or not vol or vol <= 0:
            mostrar_error(self, "Calibración de bomba", err or "El volumen debe ser mayor que cero.")
            return
        caudal = vol / p['segundos']
        nombre, cfg_attr, _ = BOMBAS_DOSIFICACION[num]
        anterior = getattr(self.app, cfg_attr)['flujo_bomba_ml_s']
        getattr(self.app, cfg_attr)['flujo_bomba_ml_s'] = caudal
        self.app.guardar_parametros()
        self.app._en_hilo_bd(self.app.registrar_evento_bd,
                             f"Calibración de bomba {nombre}: {anterior:.3f} → {caudal:.3f} mL/s "
                             f"({vol:.2f} mL en {p['segundos']:.0f} s)")
        self._pruebas_ui[num]['lbl_res'].configure(text=f"Caudal aplicado: {caudal:.3f} mL/s")
        self._refrescar_tab_bombas()

    def _calibrar_k(self, num):
        ui = self._pruebas_ui[num]
        p = self.app._prueba_bomba
        texto = ui['probeta'].get().strip().replace(",", ".")
        try:
            vol = float(texto)
        except ValueError:
            vol = None
        if not p or p['num'] != num or not p['terminada'] or p['cancelada'] or p['pulsos'] is None:
            mostrar_error(self, "Calibrar K", "Primero corre una prueba de esta bomba con el sensor conectado.")
            return
        if not vol or vol <= 0 or p['pulsos'] <= 0:
            mostrar_error(self, "Calibrar K",
                          "Escribe los mL de la probeta y verifica que el sensor haya contado pulsos "
                          f"(contó {p['pulsos']}).")
            return
        k = p['pulsos'] / vol * 1000.0
        anterior = self.app.flujo_cfg['pulsos_por_litro']
        self.app.flujo_cfg['pulsos_por_litro'] = k
        self.app.guardar_parametros()
        self.app._en_hilo_bd(self.app.registrar_evento_bd,
                             f"Calibración del sensor de flujo: K {anterior:.0f} → {k:.0f} pulsos/L "
                             f"({p['pulsos']} pulsos con {vol:.2f} mL)")
        ui['lbl_res'].configure(text=f"K = {k:.0f} pulsos/L")
        self._refrescar_tab_bombas()

    def _mostrar_calibracion_vigente(self):
        if not self.winfo_exists():
            return
        cal = self.app.calibracion_actual
        ph = cal.get('ph', {})
        od = cal.get('od', {})
        temp = cal.get('temp', {})

        if ph.get('slope') is not None:
            self.lbl_cal_ph_vigente.configure(
                text=f"Calibración vigente en Arduino: slope={ph['slope']:.6f}  intercept={ph['intercept']:.6f}")
        if od.get('slope') is not None:
            self.lbl_cal_od_vigente.configure(
                text=f"Calibración vigente en Arduino: slope={od['slope']:.6f}  intercept={od['intercept']:.6f}")
        if temp.get('offset') is not None:
            self.lbl_cal_temp_vigente.configure(
                text=f"Offset vigente en Arduino: {temp['offset']:.4f} °C")


class ParametrosWindow(ctk.CTkToplevel):
    """Panel para editar todos los parámetros de dosificación, control y sensor de flujo, y
    ver el diagnóstico del equipo. Los cambios se aplican al instante y se guardan en
    parametros_proceso.json (se cargan solos al abrir la app)."""

    COLORES_NIVEL = {"ok": COLOR_VERDE, "aviso": COLOR_AMARILLO, "error": COLOR_ROJO}
    ICONOS_NIVEL = {"ok": "●", "aviso": "▲", "error": "✕"}

    def __init__(self, app, pestana=None):
        super().__init__(app)
        self.app = app
        self.title("Parámetros de proceso y diagnóstico")
        ancho_p, alto_p = self.winfo_screenwidth(), self.winfo_screenheight()
        ancho = min(900, max(700, int(ancho_p * 0.5)))
        alto = min(820, max(620, int(alto_p * 0.8)))
        self.geometry(f"{ancho}x{alto}+{(ancho_p - ancho) // 2}+{(alto_p - alto) // 2}")
        self.minsize(640, 560)
        self.transient(app)
        self.entradas = {}
        self.vars_bombas = {}

        self.tabs = ctk.CTkTabview(self)
        self.tabs.pack(fill="both", expand=True, padx=14, pady=(14, 6))
        pestanas = []
        for p, *_ in ESQUEMA_PARAMETROS:
            if p not in pestanas:
                pestanas.append(p)
        for p in pestanas:
            self._construir_pestana(self.tabs.add(p), p)
        self.tab_diag = self.tabs.add("Diagnóstico")
        self.diag_frame = ctk.CTkScrollableFrame(self.tab_diag)
        self.diag_frame.pack(fill="both", expand=True)
        if pestana:
            self.tabs.set(pestana)

        barra = ctk.CTkFrame(self, fg_color="transparent")
        barra.pack(fill="x", padx=14, pady=(0, 12))
        ctk.CTkButton(barra, text="Guardar y aplicar", fg_color=COLOR_VERDE, hover_color=COLOR_VERDE_HOVER,
                      command=self.guardar).pack(side="left", padx=(0, 8))
        ctk.CTkButton(barra, text="Descartar cambios", fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      command=self.recargar).pack(side="left", padx=8)
        ctk.CTkButton(barra, text="Cerrar", fg_color=COLOR_PANEL, hover_color="#1c3a66",
                      command=self.destroy).pack(side="right")
        self.recargar()
        self._refrescar_diagnostico()

    def _construir_pestana(self, tab, nombre_pestana):
        marco = ctk.CTkScrollableFrame(tab)
        marco.pack(fill="both", expand=True)
        grupo_actual = None
        fila = 0
        for p, grupo, etiqueta, unidad, ruta, minimo, maximo, entero in ESQUEMA_PARAMETROS:
            if p != nombre_pestana:
                continue
            if grupo != grupo_actual:
                grupo_actual = grupo
                ctk.CTkLabel(marco, text=grupo, font=(FUENTE, 14, "bold"), text_color=COLOR_AZUL
                             ).grid(row=fila, column=0, columnspan=4, sticky="w", padx=6, pady=(12, 4))
                fila += 1
            ctk.CTkLabel(marco, text=etiqueta, anchor="w").grid(row=fila, column=0, sticky="w", padx=(18, 8), pady=3)
            e = ctk.CTkEntry(marco, width=100)
            e.grid(row=fila, column=1, padx=4, pady=3)
            ctk.CTkLabel(marco, text=unidad, width=60, anchor="w").grid(row=fila, column=2, sticky="w")
            ctk.CTkLabel(marco, text=f"({minimo:g} – {maximo:,.0f})" if maximo >= 1000 else f"({minimo:g} – {maximo:g})", text_color=COLOR_TEXTO_SUAVE
                         ).grid(row=fila, column=3, sticky="w", padx=6)
            self.entradas[ruta] = e
            fila += 1
        if nombre_pestana == "Flujo":
            ctk.CTkLabel(marco, text="Líneas que pasan por el sensor de flujo", font=(FUENTE, 14, "bold"),
                         text_color=COLOR_AZUL).grid(row=fila, column=0, columnspan=4, sticky="w", padx=6, pady=(14, 4))
            fila += 1
            for num, (nombre, _, _) in BOMBAS_DOSIFICACION.items():
                var = tk.BooleanVar(value=False)
                ctk.CTkCheckBox(marco, text=f"Bomba {nombre}", variable=var
                                ).grid(row=fila, column=0, columnspan=3, sticky="w", padx=18, pady=3)
                self.vars_bombas[num] = var
                fila += 1
            ctk.CTkLabel(
                marco, justify="left", text_color=COLOR_TEXTO_SUAVE,
                text="Marca solo las líneas por donde físicamente pasa el sensor. Un solo sensor mide una línea:\n"
                     "las demás bombas se muestran como 'no verificables' en el diagnóstico."
            ).grid(row=fila, column=0, columnspan=4, sticky="w", padx=18, pady=(6, 0))

    def recargar(self):
        for ruta, e in self.entradas.items():
            e.delete(0, "end")
            e.insert(0, f"{self.app._get_param(ruta):g}")
        for num, var in self.vars_bombas.items():
            var.set(num in self.app.flujo_cfg['bombas_con_sensor'])

    def guardar(self):
        valores, errores = {}, []
        for _, _, etiqueta, _, ruta, minimo, maximo, entero in ESQUEMA_PARAMETROS:
            texto = self.entradas[ruta].get().strip().replace(",", ".")
            try:
                val = float(texto)
                if entero:
                    if val != int(val):
                        raise ValueError
                    val = int(val)
            except ValueError:
                errores.append(f"'{etiqueta}': valor no válido")
                continue
            if not minimo <= val <= maximo:
                errores.append(f"'{etiqueta}': debe estar entre {minimo:g} y {maximo:g}")
                continue
            valores[ruta] = val
        if not errores:
            cruzado = self.app.validar_parametros(valores)
            if cruzado:
                errores.append(cruzado)
        if errores:
            mostrar_error(self, "Parámetros no válidos", "\n".join(errores[:6]))
            return
        bombas = [n for n, v in self.vars_bombas.items() if v.get()]
        cambios = self.app.aplicar_parametros(valores, bombas)
        if self.app.ventana_calibracion is not None and self.app.ventana_calibracion.winfo_exists():
            self.app.ventana_calibracion._refrescar_tab_bombas()
        mostrar_exito(self, "Parámetros", f"{len(cambios)} cambio(s) aplicados y guardados." if cambios
                      else "No había cambios que aplicar.")

    def _refrescar_diagnostico(self):
        if not self.winfo_exists():
            return
        try:
            for w in self.diag_frame.winfo_children():
                w.destroy()
            filas = self.app.diagnostico_equipo()
            peor = "error" if any(n == "error" for _, _, n in filas) else (
                "aviso" if any(n == "aviso" for _, _, n in filas) else "ok")
            titulo = {"ok": "EQUIPO FUNCIONANDO CORRECTAMENTE", "aviso": "EQUIPO OK CON AVISOS",
                      "error": "HAY PROBLEMAS EN EL EQUIPO"}[peor]
            ctk.CTkLabel(self.diag_frame, text=f"{self.ICONOS_NIVEL[peor]}  {titulo}",
                         font=(FUENTE, 16, "bold"), text_color=self.COLORES_NIVEL[peor]
                         ).pack(anchor="w", padx=8, pady=(6, 10))
            for nombre, texto, nivel in filas:
                f = ctk.CTkFrame(self.diag_frame, fg_color="transparent")
                f.pack(fill="x", padx=8, pady=2)
                ctk.CTkLabel(f, text=self.ICONOS_NIVEL[nivel], text_color=self.COLORES_NIVEL[nivel],
                             width=24).pack(side="left")
                ctk.CTkLabel(f, text=nombre, width=150, anchor="w", font=(FUENTE, 12, "bold")).pack(side="left")
                ctk.CTkLabel(f, text=texto, anchor="w", justify="left", wraplength=520).pack(side="left", padx=6)
        except Exception as e:
            print(f"[DIAGNÓSTICO] {e}")
        self.after(1000, self._refrescar_diagnostico)


def _ya_hay_otra_instancia():
    """True si ya hay otra copia de la app abierta (Windows). Dos copias se pelearían por el puerto COM y
    mandarían órdenes contradictorias a los relés; típico cuando el acceso directo de inicio y el .bat abren cada uno una."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        global _MUTEX_UNICA_INSTANCIA
        _MUTEX_UNICA_INSTANCIA = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\BioreactorFCITEC_instancia_unica")
        return ctypes.windll.kernel32.GetLastError() == 183   # ERROR_ALREADY_EXISTS
    except Exception:
        return False


if __name__ == "__main__":
    if _ya_hay_otra_instancia():
        print("[INICIO] Ya hay otra copia del Bioreactor abierta: esta se cierra (código 3).")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, "El Bioreactor ya está abierto en este equipo.\n\nBusca su ventana en la barra de tareas. "
                "No abras una segunda copia: se pelearían por el Arduino.", "Bioreactor FCITEC", 0x40)
        except Exception:
            pass
        sys.exit(3)
    asegurar_tabla_calibracion()
    app = LoginApp()
    app.mainloop()
