"""
P3.2 · BD-P: clúster MariaDB MAESTRO -> ESCLAVO con replicación nativa (binlog + GTID) y el modelo BANCA (instancia B).

  Server 1  MAESTRO  127.0.0.1:3310  cluster_nodes/bdp_maestro_3310   server_id=1  log_bin (ROW)
  Server 2  ESCLAVO  127.0.0.1:3311  cluster_nodes/bdp_esclavo_3311   server_id=2  read_only

Uso:
  python API/bdp_cluster.py instalar     crea las dos instancias (datadir, my.ini, contraseñas en API/.env) y las enciende
  python API/bdp_cluster.py encender     enciende las dos instancias si están apagadas
  python API/bdp_cluster.py replicar     crea el usuario de replicación y conecta el esclavo al maestro (GTID)
  python API/bdp_cluster.py banca        crea la BD `banca` (instancia B) en el maestro; llega sola al esclavo
"""

import os
import random
import secrets
import socket
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv

API = Path(__file__).resolve().parent
RAIZ = API.parent
ENV = API / ".env"
BIN = Path(r"C:\Program Files\MariaDB 12.3\bin")
NODOS = {
    "MAESTRO": {"puerto": 3310, "dir": RAIZ / "cluster_nodes" / "bdp_maestro_3310", "server_id": 1},
    "ESCLAVO": {"puerto": 3311, "dir": RAIZ / "cluster_nodes" / "bdp_esclavo_3311", "server_id": 2},
}
load_dotenv(ENV)


def _guardar_env(clave: str, valor: str) -> None:
    texto = ENV.read_text(encoding="utf-8") if ENV.exists() else ""
    if f"\n{clave}=" not in f"\n{texto}":
        with ENV.open("a", encoding="utf-8") as f:
            f.write(f"\n{clave}={valor}\n")
    os.environ[clave] = valor


def _clave(nombre: str) -> str:
    if not os.getenv(nombre):
        _guardar_env(nombre, secrets.token_urlsafe(18))
    return os.environ[nombre]


def conectar(nodo: str, database: str | None = None, usuario: str = "root", clave: str | None = None):
    return mysql.connector.connect(host="127.0.0.1", port=NODOS[nodo]["puerto"], user=usuario,
                                   password=clave if clave is not None else os.environ["BDP_ROOT_PASSWORD"],
                                   database=database, use_pure=True, autocommit=True, connection_timeout=5)


def _escucha(puerto: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", puerto)) == 0


def _my_ini(nodo: str) -> Path:
    n = NODOS[nodo]
    datadir = n["dir"].as_posix()
    lineas = ["[mysqld]", f"datadir={datadir}", f"port={n['puerto']}", f"server_id={n['server_id']}",
              "bind-address=127.0.0.1", "character-set-server=utf8mb4", "collation-server=utf8mb4_unicode_ci"]
    if nodo == "MAESTRO":
        lineas += ["log_bin=bdp-binlog", "binlog_format=ROW", "gtid_strict_mode=1", "expire_logs_days=7"]
    else:
        lineas += ["relay_log=bdp-relay", "read_only=1", "log_slave_updates=1", "log_bin=bdp-binlog-esclavo"]
    lineas += ["[client]", f"port={n['puerto']}", f"plugin-dir={(BIN.parent / 'lib' / 'plugin').as_posix()}"]
    ini = n["dir"].parent / f"bdp_{nodo.lower()}.ini"
    ini.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    return ini


def encender() -> None:
    for nodo, n in NODOS.items():
        if _escucha(n["puerto"]):
            print(f"{nodo} ya escucha en :{n['puerto']}")
            continue
        ini = _my_ini(nodo)
        subprocess.Popen([str(BIN / "mariadbd.exe"), f"--defaults-file={ini}"], creationflags=0x08000000)  # sin ventana
        for _ in range(30):
            if _escucha(n["puerto"]):
                break
            time.sleep(1)
        print(f"{nodo} encendido en :{n['puerto']}: {_escucha(n['puerto'])}")


def instalar() -> None:
    clave_root = _clave("BDP_ROOT_PASSWORD")
    _clave("BDP_REPL_PASSWORD")
    for nodo, n in NODOS.items():
        if (n["dir"] / "mysql").exists():
            print(f"{nodo}: el datadir ya existe, no se reinstala")
            continue
        n["dir"].mkdir(parents=True, exist_ok=True)
        r = subprocess.run([str(BIN / "mariadb-install-db.exe"), f"--datadir={n['dir']}", f"--port={n['puerto']}",
                            f"--password={clave_root}"], capture_output=True, text=True)
        print(f"{nodo}: mariadb-install-db -> {r.returncode}")
        if r.returncode != 0:
            print(r.stdout[-800:], r.stderr[-800:])
            raise SystemExit(1)
    encender()


def replicar() -> None:
    clave_repl = os.environ["BDP_REPL_PASSWORD"]
    m = conectar("MAESTRO")
    cm = m.cursor()
    cm.execute("CREATE USER IF NOT EXISTS 'replicador'@'127.0.0.1' IDENTIFIED BY %s", (clave_repl,))
    cm.execute("GRANT REPLICATION SLAVE, REPLICATION CLIENT ON *.* TO 'replicador'@'127.0.0.1'")
    cm.execute("SELECT @@gtid_binlog_pos")
    print("posición GTID del maestro:", cm.fetchone()[0])
    m.close()
    e = conectar("ESCLAVO")
    ce = e.cursor()
    ce.execute("STOP SLAVE")
    ce.execute("CHANGE MASTER TO MASTER_HOST='127.0.0.1', MASTER_PORT=3310, MASTER_USER='replicador', "
               "MASTER_PASSWORD=%s, MASTER_USE_GTID=slave_pos, MASTER_CONNECT_RETRY=5", (clave_repl,))
    ce.execute("START SLAVE")
    time.sleep(3)
    ce.execute("SHOW SLAVE STATUS")
    fila = dict(zip([d[0] for d in ce.description], ce.fetchone()))
    print({k: fila[k] for k in ("Slave_IO_Running", "Slave_SQL_Running", "Master_Host", "Master_Port", "Using_Gtid",
                                "Seconds_Behind_Master", "Last_Error")})
    e.close()


# ------------------------------------------------------------------ modelo BANCA (instancia B)
DDL_BANCA = [
    "CREATE DATABASE IF NOT EXISTS banca CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci",
    "USE banca",
    """CREATE TABLE IF NOT EXISTS sucursales (
        id_sucursal INT PRIMARY KEY, nombre VARCHAR(60) NOT NULL, ciudad VARCHAR(30) NOT NULL, direccion VARCHAR(80))""",
    """CREATE TABLE IF NOT EXISTS clientes (
        id_cliente INT PRIMARY KEY, cedula CHAR(10) NOT NULL UNIQUE, nombres VARCHAR(60) NOT NULL, apellidos VARCHAR(60) NOT NULL,
        ciudad VARCHAR(30) NOT NULL, telefono VARCHAR(15), id_sucursal INT NOT NULL,
        CONSTRAINT fk_cli_suc FOREIGN KEY (id_sucursal) REFERENCES sucursales(id_sucursal))""",
    """CREATE TABLE IF NOT EXISTS cuentas (
        id_cuenta INT PRIMARY KEY, numero CHAR(12) NOT NULL UNIQUE, tipo ENUM('AHORROS','CORRIENTE') NOT NULL,
        saldo DECIMAL(14,2) NOT NULL DEFAULT 0 CHECK (saldo >= 0), fecha_apertura DATE NOT NULL, id_sucursal INT NOT NULL,
        CONSTRAINT fk_cta_suc FOREIGN KEY (id_sucursal) REFERENCES sucursales(id_sucursal))""",
    """CREATE TABLE IF NOT EXISTS prestamos (
        id_prestamo INT PRIMARY KEY, monto DECIMAL(14,2) NOT NULL, tasa DECIMAL(5,2) NOT NULL, plazo_meses INT NOT NULL,
        fecha DATE NOT NULL, estado ENUM('VIGENTE','CANCELADO','MORA') NOT NULL DEFAULT 'VIGENTE', id_sucursal INT NOT NULL,
        CONSTRAINT fk_pre_suc FOREIGN KEY (id_sucursal) REFERENCES sucursales(id_sucursal))""",
    """CREATE TABLE IF NOT EXISTS tiene (
        id_cliente INT NOT NULL, id_cuenta INT NOT NULL, PRIMARY KEY (id_cliente, id_cuenta),
        CONSTRAINT fk_tie_cli FOREIGN KEY (id_cliente) REFERENCES clientes(id_cliente),
        CONSTRAINT fk_tie_cta FOREIGN KEY (id_cuenta) REFERENCES cuentas(id_cuenta))""",
    """CREATE TABLE IF NOT EXISTS debe (
        id_cliente INT NOT NULL, id_prestamo INT NOT NULL, PRIMARY KEY (id_cliente, id_prestamo),
        CONSTRAINT fk_deb_cli FOREIGN KEY (id_cliente) REFERENCES clientes(id_cliente),
        CONSTRAINT fk_deb_pre FOREIGN KEY (id_prestamo) REFERENCES prestamos(id_prestamo))""",
    """CREATE TABLE IF NOT EXISTS movimientos (
        id_mov BIGINT AUTO_INCREMENT PRIMARY KEY, id_cuenta INT NOT NULL, tipo ENUM('DEPOSITO','RETIRO','TRANSFERENCIA') NOT NULL,
        monto DECIMAL(14,2) NOT NULL, fecha_hora DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, detalle VARCHAR(120),
        CONSTRAINT fk_mov_cta FOREIGN KEY (id_cuenta) REFERENCES cuentas(id_cuenta))""",
    """CREATE TABLE IF NOT EXISTS auditoria_saldos (
        id_aud BIGINT AUTO_INCREMENT PRIMARY KEY, id_cuenta INT NOT NULL, saldo_anterior DECIMAL(14,2), saldo_nuevo DECIMAL(14,2),
        usuario VARCHAR(80) NOT NULL, fecha_hora DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
]
CIUDADES = ["Quito", "Guayaquil", "Cuenca", "Ambato", "Loja", "Manta", "Machala", "Ibarra", "Riobamba", "Portoviejo"]
NOMBRES = ["Andrea", "Carlos", "Daniela", "Esteban", "Fernanda", "Gabriel", "Isabel", "Javier", "Karla", "Luis", "María",
           "Nicolás", "Paola", "Ricardo", "Sofía", "Tomás", "Valeria", "Xavier", "Ximena", "Diego"]
APELLIDOS = ["Andrade", "Benítez", "Castillo", "Duque", "Espinoza", "Flores", "García", "Herrera", "Jaramillo", "López",
             "Mora", "Naranjo", "Ortiz", "Paredes", "Quintero", "Ríos", "Salazar", "Torres", "Vásquez", "Zambrano"]


def banca(semilla: int = 32) -> None:
    """Instancia B del modelo BANCA: 100 sucursales, 1 000 clientes, 1 000 cuentas, 1 000 préstamos, 10 000 TIENE y 10 000 DEBE."""
    rnd = random.Random(semilla)
    m = conectar("MAESTRO")
    c = m.cursor()
    for s in DDL_BANCA:
        c.execute(s)
    c.execute("SELECT COUNT(*) FROM sucursales")
    if c.fetchone()[0]:
        print("La BD banca ya tiene datos: no se vuelve a cargar")
        m.close()
        return
    hoy = date(2026, 11, 1)
    sucursales = [(i, f"Sucursal {CIUDADES[i % 10]} {i:03d}", CIUDADES[i % 10], f"Av. Principal {i * 7}") for i in range(1, 101)]
    clientes = [(i, f"{rnd.randint(1, 24):02d}{rnd.randint(10_000_000, 99_999_999)}", rnd.choice(NOMBRES), f"{rnd.choice(APELLIDOS)} {rnd.choice(APELLIDOS)}",
                 rnd.choice(CIUDADES), f"09{rnd.randint(10_000_000, 99_999_999)}", rnd.randint(1, 100)) for i in range(1, 1001)]
    cuentas = [(i, f"22{i:010d}", rnd.choice(["AHORROS", "CORRIENTE"]), round(rnd.uniform(50, 25_000), 2),
                hoy - timedelta(days=rnd.randint(30, 3000)), rnd.randint(1, 100)) for i in range(1, 1001)]
    prestamos = [(i, round(rnd.uniform(1_000, 60_000), 2), round(rnd.uniform(8, 16), 2), rnd.choice([12, 24, 36, 48, 60]),
                  hoy - timedelta(days=rnd.randint(10, 1500)), rnd.choices(["VIGENTE", "CANCELADO", "MORA"], [80, 15, 5])[0],
                  rnd.randint(1, 100)) for i in range(1, 1001)]
    tiene, vistos = [], set()
    while len(tiene) < 10_000:
        par = (rnd.randint(1, 1000), rnd.randint(1, 1000))
        if par not in vistos:
            vistos.add(par)
            tiene.append(par)
    debe, vistos = [], set()
    while len(debe) < 10_000:
        par = (rnd.randint(1, 1000), rnd.randint(1, 1000))
        if par not in vistos:
            vistos.add(par)
            debe.append(par)
    c.execute("START TRANSACTION")
    c.executemany("INSERT INTO sucursales VALUES (%s,%s,%s,%s)", sucursales)
    c.executemany("INSERT INTO clientes VALUES (%s,%s,%s,%s,%s,%s,%s)", clientes)
    c.executemany("INSERT INTO cuentas VALUES (%s,%s,%s,%s,%s,%s)", cuentas)
    c.executemany("INSERT INTO prestamos VALUES (%s,%s,%s,%s,%s,%s,%s)", prestamos)
    c.executemany("INSERT INTO tiene VALUES (%s,%s)", tiene)
    c.executemany("INSERT INTO debe VALUES (%s,%s)", debe)
    c.execute("COMMIT")
    for t in ("sucursales", "clientes", "cuentas", "prestamos", "tiene", "debe"):
        c.execute(f"SELECT COUNT(*) FROM {t}")
        print(f"  {t}: {c.fetchone()[0]} filas")
    m.close()


if __name__ == "__main__":
    accion = sys.argv[1] if len(sys.argv) > 1 else ""
    {"instalar": instalar, "encender": encender, "replicar": replicar, "banca": banca}.get(accion, lambda: print(__doc__))()
