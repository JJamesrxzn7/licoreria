"""
P3.3 · BD-D: el modelo COMERCIAL como base de datos DISTRIBUIDA sobre los nodos del clúster La Cava.

Fragmentación (el diccionario de distribución queda en la tabla `catalogo_distribucion` del nodo PRINCIPAL):
  HORIZONTAL por ciudad    CLIENTES, PROVEEDORES, EMPLEADOS  ->  Quito · Guayaquil · Cuenca · Ambato
  HORIZONTAL por categoría PRODUCTOS                         ->  ALIMENTOS (Quito) · ROPA (Guayaquil)
                                                                 MEDICINA (Cuenca) · ELECTRODOMESTICOS (Ambato)
  VERTICAL de EMPLEADOS    datos de seguridad de TODOS los empleados, un grupo de atributos por nodo:
                           iris del ojo (Quito) · huella digital (Guayaquil) · redes sociales (Cuenca) · preguntas clave (Ambato)

Nodos:
  GUAYAQUIL  PRINCIPAL   MariaDB    127.0.0.1:3307       base bdd_comercial
  CUENCA     ALTERNO A   PostgreSQL 127.0.0.1:5432       base lacava_cuenca, esquema bdd
  AMBATO     ALTERNO B   MariaDB    127.0.0.1:3309       base bdd_comercial
  QUITO      ALTERNO C   MariaDB    100.77.220.102:3307  base bdd_comercial (PC de escritorio por Tailscale)

Cada fragmento tiene un CHECK con su predicado: el motor rechaza una fila que no le pertenece.

    python API/bdd_comercial.py construir     crea esquema, triggers, vistas, roles y carga la instancia B en los nodos disponibles
"""

import os
import random
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import mysql.connector
import psycopg
from dotenv import load_dotenv

API = Path(__file__).resolve().parent
load_dotenv(API / ".env")
sys.path.insert(0, str(API))

CIUDAD_NODO = {"Quito": "QUITO", "Guayaquil": "GUAYAQUIL", "Cuenca": "CUENCA", "Ambato": "AMBATO"}
CATEGORIA_NODO = {"ALIMENTOS": "QUITO", "ROPA": "GUAYAQUIL", "MEDICINA": "CUENCA", "ELECTRODOMESTICOS": "AMBATO"}
NODO_CIUDAD = {v: k for k, v in CIUDAD_NODO.items()}
NODO_CATEGORIA = {v: k for k, v in CATEGORIA_NODO.items()}
VERTICAL = {  # nodo -> (tabla, columnas y tipos, descripción)
    "QUITO": ("emp_iris", "iris_hash CHAR(64) NOT NULL, ojo VARCHAR(10) NOT NULL", "Iris del ojo"),
    "GUAYAQUIL": ("emp_huella", "huella_hash CHAR(64) NOT NULL, dedo VARCHAR(20) NOT NULL", "Huella digital"),
    "CUENCA": ("emp_redes", "facebook VARCHAR(80), instagram VARCHAR(80), linkedin VARCHAR(120)", "Redes sociales"),
    "AMBATO": ("emp_preguntas", "pregunta VARCHAR(120) NOT NULL, respuesta_hash CHAR(64) NOT NULL", "Preguntas y respuestas clave"),
}
NODOS = {
    "GUAYAQUIL": {"rol": "PRINCIPAL", "motor": "mariadb", "host": "127.0.0.1", "puerto": 3307, "base": "bdd_comercial",
                  "clave_env": "MARIADB_PASSWORD"},
    "CUENCA": {"rol": "ALTERNO A", "motor": "postgresql", "host": "127.0.0.1", "puerto": 5432, "base": "lacava_cuenca", "esquema": "bdd"},
    "AMBATO": {"rol": "ALTERNO B", "motor": "mariadb", "host": "127.0.0.1", "puerto": 3309, "base": "bdd_comercial",
               "clave_env": "BD5_GUAYAQUIL_DWH_PASSWORD"},
    "QUITO": {"rol": "ALTERNO C", "motor": "mariadb", "host": os.getenv("IP_TS_QUITO", "100.77.220.102"), "puerto": 3307,
              "base": "bdd_comercial", "clave_env": "BD1_QUITO_PASSWORD"},
}
TABLAS_H = ("clientes", "proveedores", "empleados", "productos")


def _pg_clave() -> str:
    return os.getenv("PGPASSWORD") or os.environ["PG_PASS"]


def conectar(nodo: str, base: bool = True, usuario: str | None = None, clave: str | None = None):
    n = NODOS[nodo]
    if n["motor"] == "postgresql":
        conn = psycopg.connect(host=n["host"], port=n["puerto"], dbname=n["base"], user=usuario or "postgres",
                               password=clave if clave is not None else _pg_clave(), autocommit=True, connect_timeout=5)
        if base:
            conn.execute("SET search_path TO bdd, public")
        return conn
    return mysql.connector.connect(host=n["host"], port=n["puerto"], user=usuario or "root",
                                   password=clave if clave is not None else os.environ[n["clave_env"]],
                                   database=n["base"] if base else None, use_pure=True, autocommit=True, connection_timeout=5)


def disponible(nodo: str) -> bool:
    try:
        c = conectar(nodo, base=False)
        c.close()
        return True
    except Exception:
        return False


@contextmanager
def cursor(nodo: str):
    conn = conectar(nodo)
    try:
        yield conn.cursor()
    finally:
        conn.close()


def sql_nodo(nodo: str, sql: str) -> str:
    """Las sentencias se escriben con %s; PostgreSQL usa el esquema bdd por search_path."""
    return sql


# ------------------------------------------------------------------ esquema por nodo
def ddl(nodo: str) -> list[str]:
    pg = NODOS[nodo]["motor"] == "postgresql"
    ciudad, categoria = NODO_CIUDAD[nodo], NODO_CATEGORIA[nodo]
    vt, vcols, _ = VERTICAL[nodo]
    ts = "TIMESTAMP NOT NULL DEFAULT now()" if pg else "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"
    auto = "BIGSERIAL PRIMARY KEY" if pg else "BIGINT AUTO_INCREMENT PRIMARY KEY"
    dec = "NUMERIC(12,2)" if pg else "DECIMAL(12,2)"
    s = []
    if pg:
        s.append("CREATE SCHEMA IF NOT EXISTS bdd")
    else:
        s.append("CREATE DATABASE IF NOT EXISTS bdd_comercial CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    s += [
        f"""CREATE TABLE IF NOT EXISTS clientes (id_cliente INT PRIMARY KEY, cedula CHAR(10) NOT NULL, nombre VARCHAR(80) NOT NULL,
            ciudad VARCHAR(20) NOT NULL CHECK (ciudad = '{ciudad}'), telefono VARCHAR(15), email VARCHAR(80))""",
        f"""CREATE TABLE IF NOT EXISTS proveedores (id_proveedor INT PRIMARY KEY, ruc CHAR(13) NOT NULL, razon_social VARCHAR(80) NOT NULL,
            ciudad VARCHAR(20) NOT NULL CHECK (ciudad = '{ciudad}'), telefono VARCHAR(15))""",
        f"""CREATE TABLE IF NOT EXISTS empleados (id_empleado INT PRIMARY KEY, cedula CHAR(10) NOT NULL, nombres VARCHAR(60) NOT NULL,
            apellidos VARCHAR(60) NOT NULL, cargo VARCHAR(40) NOT NULL, sueldo {dec} NOT NULL,
            ciudad VARCHAR(20) NOT NULL CHECK (ciudad = '{ciudad}'))""",
        f"""CREATE TABLE IF NOT EXISTS productos (id_producto INT PRIMARY KEY, nombre VARCHAR(80) NOT NULL,
            categoria VARCHAR(20) NOT NULL CHECK (categoria = '{categoria}'), precio {dec} NOT NULL, stock INT NOT NULL)""",
        f"CREATE TABLE IF NOT EXISTS {vt} (id_empleado INT PRIMARY KEY, {vcols}, registrado {ts})",
        f"""CREATE TABLE IF NOT EXISTS bitacora (id_bitacora {auto}, tabla VARCHAR(30) NOT NULL, accion VARCHAR(10) NOT NULL,
            id_registro INT NOT NULL, usuario VARCHAR(80) NOT NULL, fecha_hora {ts})""",
    ]
    vista = (f"CREATE OR REPLACE VIEW v_empleados_seguridad AS SELECT e.id_empleado, e.nombres, e.apellidos, e.cargo, e.ciudad, "
             f"{'v.' + vcols.split()[0]} AS dato_seguridad FROM empleados e JOIN {vt} v ON v.id_empleado = e.id_empleado")
    s.append(vista)
    if pg:
        s.append("""CREATE OR REPLACE FUNCTION bdd.fn_bitacora_clientes() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              INSERT INTO bdd.bitacora (tabla, accion, id_registro, usuario)
              VALUES ('clientes', TG_OP, COALESCE(NEW.id_cliente, OLD.id_cliente), current_user);
              RETURN NULL;
            END $$""")
        s.append("DROP TRIGGER IF EXISTS trg_bitacora_clientes ON bdd.clientes")
        s.append("CREATE TRIGGER trg_bitacora_clientes AFTER INSERT OR UPDATE OR DELETE ON bdd.clientes "
                 "FOR EACH ROW EXECUTE FUNCTION bdd.fn_bitacora_clientes()")
    else:
        for ev, ref in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            s.append(f"CREATE OR REPLACE TRIGGER trg_bitacora_clientes_{ev.lower()} AFTER {ev} ON clientes FOR EACH ROW "
                     f"INSERT INTO bitacora (tabla, accion, id_registro, usuario) VALUES ('clientes', '{ev}', {ref}.id_cliente, CURRENT_USER())")
    return s


def roles(nodo: str, clave: str) -> list[tuple[str, tuple]]:
    if NODOS[nodo]["motor"] == "postgresql":
        return [
            ("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rol_bdd_consulta') THEN CREATE ROLE rol_bdd_consulta NOLOGIN; END IF; END $$", ()),
            ("GRANT USAGE ON SCHEMA bdd TO rol_bdd_consulta", ()),
            ("GRANT SELECT ON ALL TABLES IN SCHEMA bdd TO rol_bdd_consulta", ()),
            ("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bdd_analista') THEN CREATE ROLE bdd_analista LOGIN; END IF; END $$", ()),
            (f"ALTER ROLE bdd_analista PASSWORD '{clave}'", ()),
            ("GRANT rol_bdd_consulta TO bdd_analista", ()),
        ]
    return [
        ("CREATE ROLE IF NOT EXISTS rol_bdd_consulta", ()),
        ("GRANT SELECT ON bdd_comercial.* TO rol_bdd_consulta", ()),
        ("CREATE USER IF NOT EXISTS 'bdd_analista'@'%' IDENTIFIED BY %s", (clave,)),
        ("GRANT rol_bdd_consulta TO 'bdd_analista'@'%'", ()),
        ("SET DEFAULT ROLE rol_bdd_consulta FOR 'bdd_analista'@'%'", ()),
        # MariaDB trae usuarios anónimos ''@'localhost' que tienen prioridad sobre '%': se crea también la cuenta local
        ("CREATE USER IF NOT EXISTS 'bdd_analista'@'localhost' IDENTIFIED BY %s", (clave,)),
        ("GRANT rol_bdd_consulta TO 'bdd_analista'@'localhost'", ()),
        ("SET DEFAULT ROLE rol_bdd_consulta FOR 'bdd_analista'@'localhost'", ()),
    ]


def clave_analista() -> str:
    if not os.getenv("BDD_ANALISTA_PASSWORD"):
        with (API / ".env").open("a", encoding="utf-8") as f:
            v = secrets.token_urlsafe(14)
            f.write(f"\nBDD_ANALISTA_PASSWORD={v}\n")
        os.environ["BDD_ANALISTA_PASSWORD"] = v
    return os.environ["BDD_ANALISTA_PASSWORD"]


# ------------------------------------------------------------------ coordinador (enrutamiento)
def nodo_de(tabla: str, fila: dict[str, Any]) -> str:
    if tabla == "productos":
        return CATEGORIA_NODO[fila["categoria"]]
    return CIUDAD_NODO[fila["ciudad"]]


def insertar(tabla: str, fila: dict[str, Any]) -> str:
    nodo = nodo_de(tabla, fila)
    cols = ", ".join(fila)
    with cursor(nodo) as c:
        c.execute(f"INSERT INTO {tabla} ({cols}) VALUES ({', '.join(['%s'] * len(fila))})", tuple(fila.values()))
    return nodo


def localizar(tabla: str, pk: str, valor: int, nodos=None) -> str | None:
    """Sin un índice global, se pregunta a cada nodo disponible (la PK es única en toda la relación)."""
    for nodo in nodos or NODOS:
        if not disponible(nodo):
            continue
        with cursor(nodo) as c:
            c.execute(f"SELECT 1 FROM {tabla} WHERE {pk} = %s", (valor,))
            if c.fetchone():
                return nodo
    return None


def seleccionar_global(sql_local: str, params: tuple = ()) -> tuple[list[str], list[tuple], dict[str, str]]:
    """Ejecuta la misma consulta en cada nodo y une los resultados (UNION ALL distribuido) agregando el nodo de origen."""
    filas, estado, cols = [], {}, []
    for nodo in NODOS:
        try:
            with cursor(nodo) as c:
                t0 = time.perf_counter()
                c.execute(sql_local, params)
                cols = ["nodo"] + [d[0] for d in c.description]
                filas += [(nodo,) + tuple(f) for f in c.fetchall()]
                estado[nodo] = f"OK {round((time.perf_counter() - t0) * 1000, 1)} ms"
        except Exception as exc:
            estado[nodo] = f"NO DISPONIBLE ({type(exc).__name__})"
    return cols, filas, estado


# ------------------------------------------------------------------ datos (instancia B)
NOMBRES = ["Andrea", "Carlos", "Daniela", "Esteban", "Fernanda", "Gabriel", "Isabel", "Javier", "Karla", "Luis", "María", "Nicolás",
           "Paola", "Ricardo", "Sofía", "Tomás", "Valeria", "Xavier", "Ximena", "Diego"]
APELLIDOS = ["Andrade", "Benítez", "Castillo", "Duque", "Espinoza", "Flores", "García", "Herrera", "Jaramillo", "López", "Mora",
             "Naranjo", "Ortiz", "Paredes", "Quintero", "Ríos", "Salazar", "Torres", "Vásquez", "Zambrano"]
PRODUCTOS = {"ALIMENTOS": ["Arroz 2 kg", "Aceite 1 L", "Atún en lata", "Café molido", "Azúcar 1 kg"],
             "ROPA": ["Camiseta algodón", "Jean clásico", "Chompa térmica", "Zapatos de cuero", "Gorra deportiva"],
             "MEDICINA": ["Paracetamol 500 mg", "Ibuprofeno 400 mg", "Vitamina C", "Alcohol antiséptico", "Gasas estériles"],
             "ELECTRODOMESTICOS": ["Licuadora", "Microondas", "Refrigeradora", "Lavadora", "Plancha a vapor"]}
CARGOS = ["Cajero", "Bodeguero", "Vendedor", "Contador", "Supervisor", "Jefe de sucursal"]


def generar(semilla: int = 33) -> dict[str, list[dict]]:
    rnd = random.Random(semilla)
    ciudades = list(CIUDAD_NODO)
    d: dict[str, list[dict]] = {"clientes": [], "proveedores": [], "empleados": [], "productos": []}
    for i in range(1, 1001):
        d["clientes"].append({"id_cliente": i, "cedula": f"{rnd.randint(1, 24):02d}{rnd.randint(10_000_000, 99_999_999)}",
                              "nombre": f"{rnd.choice(NOMBRES)} {rnd.choice(APELLIDOS)}", "ciudad": ciudades[i % 4],
                              "telefono": f"09{rnd.randint(10_000_000, 99_999_999)}", "email": f"cliente{i}@correo.ec"})
        d["proveedores"].append({"id_proveedor": i, "ruc": f"{rnd.randint(1, 24):02d}{rnd.randint(10_000_000, 99_999_999)}001",
                                 "razon_social": f"Distribuidora {rnd.choice(APELLIDOS)} {i}", "ciudad": ciudades[(i + 1) % 4],
                                 "telefono": f"0{rnd.randint(2, 7)}{rnd.randint(1_000_000, 9_999_999)}"})
        d["empleados"].append({"id_empleado": i, "cedula": f"{rnd.randint(1, 24):02d}{rnd.randint(10_000_000, 99_999_999)}",
                               "nombres": rnd.choice(NOMBRES), "apellidos": f"{rnd.choice(APELLIDOS)} {rnd.choice(APELLIDOS)}",
                               "cargo": rnd.choice(CARGOS), "sueldo": round(rnd.uniform(482, 2200), 2), "ciudad": ciudades[(i + 2) % 4]})
        cat = list(CATEGORIA_NODO)[i % 4]
        d["productos"].append({"id_producto": i, "nombre": f"{rnd.choice(PRODUCTOS[cat])} #{i}", "categoria": cat,
                               "precio": round(rnd.uniform(1, 900), 2), "stock": rnd.randint(0, 400)})
    return d


def vertical(nodo: str, id_empleado: int, rnd: random.Random) -> tuple[str, tuple]:
    vt = VERTICAL[nodo][0]
    h = lambda: secrets.token_hex(32)  # noqa: E731  (dato biométrico/secreto: solo se guarda su hash)
    if nodo == "QUITO":
        return f"INSERT INTO {vt} (id_empleado, iris_hash, ojo) VALUES (%s, %s, %s)", (id_empleado, h(), rnd.choice(["izquierdo", "derecho"]))
    if nodo == "GUAYAQUIL":
        return f"INSERT INTO {vt} (id_empleado, huella_hash, dedo) VALUES (%s, %s, %s)", (id_empleado, h(), rnd.choice(["índice derecho", "pulgar derecho"]))
    if nodo == "CUENCA":
        return (f"INSERT INTO {vt} (id_empleado, facebook, instagram, linkedin) VALUES (%s, %s, %s, %s)",
                (id_empleado, f"fb.com/empleado{id_empleado}", f"@empleado{id_empleado}", f"linkedin.com/in/empleado{id_empleado}"))
    return (f"INSERT INTO {vt} (id_empleado, pregunta, respuesta_hash) VALUES (%s, %s, %s)",
            (id_empleado, rnd.choice(["¿Nombre de su primera mascota?", "¿Ciudad donde nació su madre?", "¿Su comida favorita?"]), h()))


def construir() -> dict[str, str]:
    clave = clave_analista()
    datos = generar()
    rnd = random.Random(7)
    estado = {}
    for nodo, n in NODOS.items():
        if not disponible(nodo):
            estado[nodo] = "NO DISPONIBLE: se construye cuando el nodo esté encendido"
            continue
        conn = conectar(nodo, base=(n["motor"] == "postgresql"))
        c = conn.cursor()
        for s in ddl(nodo):
            if n["motor"] == "mariadb" and s.startswith("CREATE TABLE"):
                c.execute("USE bdd_comercial")
            c.execute(s)
        for s, p in roles(nodo, clave):
            c.execute(s, p) if p else c.execute(s)
        conn.close()
        with cursor(nodo) as c:
            c.execute("SELECT COUNT(*) FROM clientes")
            if c.fetchone()[0]:
                estado[nodo] = "ya tenía datos"
                continue
        # carga: cada fila va SOLO a su fragmento
        with cursor(nodo) as c:
            for tabla, filas in datos.items():
                propias = [f for f in filas if nodo_de(tabla, f) == nodo]
                if propias:
                    cols = ", ".join(propias[0])
                    c.executemany(f"INSERT INTO {tabla} ({cols}) VALUES ({', '.join(['%s'] * len(propias[0]))})",
                                  [tuple(f.values()) for f in propias])
            for e in datos["empleados"]:  # fragmento vertical: el atributo de seguridad de TODOS los empleados
                s, p = vertical(nodo, e["id_empleado"], rnd)
                c.execute(s, p)
            c.execute("DELETE FROM bitacora")  # la carga inicial no cuenta como actividad
        estado[nodo] = "construido"
    # diccionario de distribución en el PRINCIPAL
    with cursor("GUAYAQUIL") as c:
        c.execute("""CREATE TABLE IF NOT EXISTS catalogo_distribucion (relacion VARCHAR(20), fragmento VARCHAR(30), tipo VARCHAR(12),
                     predicado VARCHAR(120), nodo VARCHAR(12), rol VARCHAR(12), motor VARCHAR(12), ubicacion VARCHAR(60),
                     PRIMARY KEY (relacion, fragmento))""")
        c.execute("DELETE FROM catalogo_distribucion")
        filas = []
        for nodo, n in NODOS.items():
            ubic = f"{n['host']}:{n['puerto']}/{n['base']}" + ("/bdd" if n["motor"] == "postgresql" else "")
            for t in ("clientes", "proveedores", "empleados"):
                filas.append((t.upper(), f"{t}_{nodo.lower()}", "HORIZONTAL", f"ciudad = '{NODO_CIUDAD[nodo]}'", nodo, n["rol"], n["motor"], ubic))
            filas.append(("PRODUCTOS", f"productos_{nodo.lower()}", "HORIZONTAL", f"categoria = '{NODO_CATEGORIA[nodo]}'", nodo, n["rol"], n["motor"], ubic))
            vt, vcols, desc = VERTICAL[nodo]
            atributos = ", ".join(x.strip().split()[0] for x in vcols.split(","))
            filas.append(("EMPLEADOS", vt, "VERTICAL", f"{desc}: id_empleado + {atributos}", nodo, n["rol"], n["motor"], ubic))
        c.executemany("INSERT INTO catalogo_distribucion VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", filas)
    return estado


if __name__ == "__main__":
    if (sys.argv[1:] or [""])[0] == "construir":
        for k, v in construir().items():
            print(f"{k}: {v}")
    else:
        print(__doc__)
