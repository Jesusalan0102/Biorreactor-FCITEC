"""
Control digital de límites del biorreactor (sin Tkinter, sin BD, sin serial).

Antes, superar el máximo de temperatura disparaba un PARO DE EMERGENCIA que
apagaba TODOS los relés (agitación, aireación, bombas...). Ahora un límite
excedido solo actúa sobre el actuador que lo causa, con control digital:

  · LimiteOnOff   → ON/OFF con histéresis (latch). Se activa al superar el
                    límite y se libera cuando el valor vuelve a
                    (límite - histéresis). Mientras está activo, el actuador
                    asociado queda inhibido; el resto del equipo sigue igual.
  · PIDDigital    → PID discreto con derivada sobre la medida y anti-windup.
  · ControlCalefactor
                  → decide el relé del calefactor. Modo 0 = ON/OFF con
                    histéresis (comportamiento de siempre); modo 1 = PID
                    digital con salida proporcional en el tiempo (el relé se
                    conmuta dentro de una ventana: duty = tiempo ON / ventana).

Todo el tiempo se recibe como argumento ('ahora', en segundos) para poder
simular y probar la lógica sin esperar tiempo real.
"""
import math


def _es_numero(x):
    return isinstance(x, (int, float)) and math.isfinite(x)


def temperatura_valida(t):
    """El firmware V2 manda 0.00 con el DS18B20 desconectado; un cultivo nunca está a ≤1 °C."""
    return _es_numero(t) and 1.0 < t < 100.0


def ph_valido(ph):
    """0.00 = sonda desconectada o fuera de rango en el firmware; 14 = saturación."""
    return _es_numero(ph) and 0.5 < ph < 13.5


class LimiteOnOff:
    """Latch ON/OFF con histéresis para un límite superior.

    evaluar() devuelve 'ACTIVADA' o 'LIBERADA' solo en el instante en que
    cambia el estado (para registrar un único evento por alarma), o None.
    Una lectura no numérica (NaN/None) no cambia el estado."""

    def __init__(self):
        self.activa = False

    def evaluar(self, valor, limite, histeresis, minimo=None):
        if not _es_numero(valor):
            return None
        # El rearme nunca queda por debajo del mínimo de control: así una
        # histéresis grande (o una banda angosta) no deja la alarma pegada.
        rearme = limite - max(histeresis, 0.0)
        if minimo is not None:
            rearme = max(rearme, minimo)
        rearme = min(rearme, limite)
        if not self.activa and valor > limite:
            self.activa = True
            return "ACTIVADA"
        if self.activa and valor <= rearme:
            self.activa = False
            return "LIBERADA"
        return None

    def reset(self):
        self.activa = False


class PIDDigital:
    """PID discreto. Salida normalizada 0..1 (fracción de potencia).

    · Derivada sobre la medida (no sobre el error): un cambio de setpoint no
      provoca un golpe de salida.
    · Anti-windup condicional: no integra mientras la salida está saturada
      empujando en la misma dirección, y el término integral se acota a 0..1.
    · Si el intervalo entre llamadas es absurdo (primera llamada, reloj
      retrocedió, o pasó más de 'dt_max' s) se omiten I y D en esa muestra
      en vez de acumular un salto enorme."""

    def __init__(self, dt_max=60.0):
        self.dt_max = dt_max
        self.reset()

    def reset(self):
        self.integral = 0.0
        self._t_ant = None
        self._medida_ant = None
        self.salida = 0.0

    def calcular(self, setpoint, medida, ahora, kp, ki, kd):
        if not (_es_numero(setpoint) and _es_numero(medida)):
            return self.salida
        error = setpoint - medida
        dt = None if self._t_ant is None else ahora - self._t_ant
        if dt is not None and not (0 < dt <= self.dt_max):
            dt = None

        p = kp * error
        d = 0.0
        integral_nueva = self.integral
        if dt is not None:
            if self._medida_ant is not None:
                d = -kd * (medida - self._medida_ant) / dt
            integral_nueva = self.integral + ki * error * dt

        integral_nueva = min(max(integral_nueva, 0.0), 1.0)
        sin_saturar = p + integral_nueva + d
        saturada_alta = sin_saturar > 1.0 and error > 0
        saturada_baja = sin_saturar < 0.0 and error < 0
        if not (saturada_alta or saturada_baja):
            self.integral = integral_nueva
        # (si hay saturación en la misma dirección, la integral se congela)

        self.salida = min(max(p + self.integral + d, 0.0), 1.0)
        self._t_ant = ahora
        self._medida_ant = medida
        return self.salida


class ControlCalefactor:
    """Decide el estado del relé del calefactor (relé 1).

    cfg: diccionario 'pid_temp' de la app (se lee en vivo, así los cambios
    del panel de parámetros aplican sin reiniciar):
        activo (0/1), setpoint, kp, ki, kd, ventana_s
    """

    MIN_ON_S = 2.0    # pulsos más cortos que esto no se mandan al relé
    MIN_OFF_S = 2.0   # huecos más cortos que esto se rellenan (ON continuo)

    def __init__(self, cfg):
        self.cfg = cfg
        self.pid = PIDDigital()
        self.inhibido = False      # lo fija el latch de sobre-temperatura
        self.duty = 0.0
        self._modo_ant = int(cfg.get('activo', 0))
        self._t0_ventana = None

    # ---- utilidades ----
    def reset(self):
        self.pid.reset()
        self.duty = 0.0
        self._t0_ventana = None

    def set_inhibido(self, valor):
        valor = bool(valor)
        if valor and not self.inhibido:
            self.reset()          # al inhibir se descarta la integral acumulada
        self.inhibido = valor

    @property
    def modo_pid(self):
        return int(self.cfg.get('activo', 0)) == 1

    # ---- decisión cada ciclo de control (~5 s) ----
    def decidir(self, temp, minimo, histeresis, rele_actual, ahora):
        """Devuelve True/False para el relé del calefactor."""
        modo = int(self.cfg.get('activo', 0))
        if modo != self._modo_ant:          # cambio de modo desde el panel
            self.reset()
            self._modo_ant = modo

        if self.inhibido:
            return False

        if not _es_numero(temp):
            return bool(rele_actual)        # sin lectura válida: no se cambia nada

        if modo == 1:
            self.duty = self.pid.calcular(
                self.cfg['setpoint'], temp, ahora,
                self.cfg['kp'], self.cfg['ki'], self.cfg['kd'])
            return self.estado_rele(ahora)

        # --- Modo 0: ON/OFF con histéresis (idéntico al control original) ---
        if temp < minimo:
            return True
        if temp > minimo + histeresis:
            return False
        return bool(rele_actual)

    # ---- salida proporcional en el tiempo (se llama también cada 200 ms) ----
    def estado_rele(self, ahora):
        if self.inhibido:
            return False
        ventana = max(float(self.cfg.get('ventana_s', 30.0)), 2 * self.MIN_ON_S)
        if self._t0_ventana is None or ahora - self._t0_ventana >= ventana:
            self._t0_ventana = ahora if self._t0_ventana is None else self._t0_ventana + \
                ventana * int((ahora - self._t0_ventana) // ventana)
        t_on = self.duty * ventana
        if t_on < self.MIN_ON_S:
            return False
        if ventana - t_on < self.MIN_OFF_S:
            return True
        return (ahora - self._t0_ventana) < t_on
