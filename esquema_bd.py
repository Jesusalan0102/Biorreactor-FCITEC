"""esquema_bd.py - Columnas que el programa espera en las tablas y migración automática.

Sirve para bases creadas con versiones anteriores (sin rele7, sin las columnas de flujo, etc.):
agrega solo lo que falta, nunca borra ni cambia datos. Lo usan inicializar_bd.py y la app de escritorio.
"""

# tabla -> lista de (columna, definición SQL para ADD COLUMN)
COLUMNAS_ESPERADAS = {
    "datos_bioreactor": [
        ("temperatura", "FLOAT NULL"), ("ph", "FLOAT NULL"), ("od600", "FLOAT NULL"),
        ("rele1", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele2", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele3", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele4", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele5", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele6", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele7", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("bomba_ph_on", "TINYINT(1) NOT NULL DEFAULT 0"), ("bomba_iptg_on", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("bomba_cosecha_on", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("sistema_funcionando", "TINYINT(1) NOT NULL DEFAULT 1"),
        ("flujo_pulsos", "INT NOT NULL DEFAULT 0"), ("flujo_litros_acum", "FLOAT NOT NULL DEFAULT 0"),
        ("flujo_alerta", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("etapa", "VARCHAR(20) NULL"), ("dosis_naoh_ml", "FLOAT NULL"), ("od600_log", "FLOAT NULL"),
    ],
    "sistema_control": [
        ("emergencia", "TINYINT(1) NOT NULL DEFAULT 0"), ("comando_reanudar", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele1", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele2", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele3", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele4", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele5", "TINYINT(1) NOT NULL DEFAULT 0"), ("rele6", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("rele7", "TINYINT(1) NOT NULL DEFAULT 0"),
    ],
}


def migrar_esquema(conn):
    """Agrega las columnas que falten. Devuelve la lista de mensajes de lo que se hizo."""
    hechos = []
    with conn.cursor() as cur:
        for tabla, columnas in COLUMNAS_ESPERADAS.items():
            cur.execute("SHOW TABLES LIKE %s", (tabla,))
            if not cur.fetchone():
                continue                      # la tabla la crea schema_bd.sql
            for nombre, definicion in columnas:
                cur.execute(f"SHOW COLUMNS FROM `{tabla}` LIKE %s", (nombre,))
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE `{tabla}` ADD COLUMN `{nombre}` {definicion}")
                    hechos.append(f"columna {nombre} agregada a {tabla}")
    conn.commit()
    return hechos
