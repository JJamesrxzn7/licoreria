"""
P3.3 · Pruebas de la rúbrica sobre la BD-D comercial: PRINCIPAL (Guayaquil, MariaDB) · ALTERNO A (Cuenca, PostgreSQL)
· ALTERNO B (Ambato, MariaDB). Guarda la salida real en docs/evidencias/p33_pruebas.json.

    python API/bdd_pruebas.py
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdd_comercial as d  # noqa: E402

SALIDA = d.API.parent / "docs" / "evidencias" / "p33_pruebas.json"
pruebas: list[dict] = []
P, A, B = "GUAYAQUIL", "CUENCA", "AMBATO"


def formatear(cols: list[str], filas: list[tuple]) -> str:
    vals = [["NULL" if v is None else (f"{v:.2f}" if isinstance(v, (Decimal, float)) else " ".join(str(v).split())) for v in f] for f in filas]
    anchos = [max(len(c), *(len(f[i]) for f in vals)) if vals else len(c) for i, c in enumerate(cols)]
    sep = "+" + "+".join("-" * (a + 2) for a in anchos) + "+"
    lin = [sep, "| " + " | ".join(c.ljust(a) for c, a in zip(cols, anchos)) + " |", sep]
    lin += ["| " + " | ".join(v.ljust(a) for v, a in zip(f, anchos)) + " |" for f in vals]
    return "\n".join(lin + [sep, f"{len(vals)} row{'s' if len(vals) != 1 else ''}"])


def prompt(nodo: str, usuario: str | None = None) -> str:
    n = d.NODOS[nodo]
    motor = "PostgreSQL" if n["motor"] == "postgresql" else "MariaDB"
    return f"{motor} [{n['rol']} · {nodo} :{n['puerto']}]" + (f" ({usuario})" if usuario else "")


def ejecutar(nodo: str, sql: str, params: tuple = (), usuario: str | None = None, clave: str | None = None) -> dict:
    t0 = time.perf_counter()
    try:
        conn = d.conectar(nodo, usuario=usuario, clave=clave)
        c = conn.cursor()
        c.execute(sql, params) if params else c.execute(sql)
        texto = formatear([x[0] for x in c.description], c.fetchall()) if c.description else f"Query OK, {c.rowcount} row(s) affected"
        conn.close()
        ok = True
    except Exception as exc:
        texto, ok = f"ERROR: {str(exc).splitlines()[0]}", False
    mostrado = sql.strip()
    for v in params:  # en la evidencia la sentencia se muestra con sus valores reales
        mostrado = mostrado.replace("%s", f"'{v}'" if isinstance(v, str) else str(v), 1)
    return {"nodo": nodo, "sql": mostrado, "salida": texto, "ok": ok, "ms": round((time.perf_counter() - t0) * 1000, 1), "prompt": prompt(nodo, usuario)}


def nota(titulo: str, texto: str) -> dict:
    return {"nodo": "COORDINADOR", "sql": titulo, "salida": texto, "ok": True, "ms": 0, "prompt": "Coordinador BD-D (Python)"}


def prueba(num: int, criterio: str, explicacion: str, pasos: list[dict]) -> None:
    pruebas.append({"num": num, "criterio": criterio, "explicacion": explicacion, "pasos": pasos})
    print(f"[{num}] {criterio}")


def limpiar() -> None:
    """Quita las filas de prueba de una corrida anterior (ids 9001-9010) para que la evidencia sea repetible."""
    for nodo in (P, A, B):
        with d.cursor(nodo) as c:
            for t, pk in (("clientes", "id_cliente"), ("empleados", "id_empleado")):
                c.execute(f"DELETE FROM {t} WHERE {pk} BETWEEN 9001 AND 9010")
            c.execute("DELETE FROM bitacora WHERE id_registro BETWEEN 9001 AND 9010")


def main() -> None:
    limpiar()
    version = {"mariadb": "SELECT @@hostname AS host, @@port AS puerto, @@version AS motor, DATABASE() AS base",
               "postgresql": "SELECT inet_server_port() AS puerto, split_part(version(), ',', 1) AS motor, current_database() AS base, current_schema() AS esquema"}
    pasos = [ejecutar(n, version[d.NODOS[n]["motor"]]) for n in (P, A, B)]
    pasos.append(nota("Disponibilidad de los 4 nodos vista por el coordinador",
                      "\n".join(f"{n:<10} {d.NODOS[n]['rol']:<10} {d.NODOS[n]['host']}:{d.NODOS[n]['puerto']:<6} "
                                f"{'DISPONIBLE' if d.disponible(n) else 'NO DISPONIBLE (PC de escritorio apagada)'}" for n in d.NODOS)))
    pasos.append(ejecutar(P, "SELECT relacion, fragmento, tipo, predicado, nodo, rol FROM catalogo_distribucion ORDER BY tipo, relacion, nodo"))
    prueba(1, "Conexión BD distribuida",
           "El coordinador se conecta al nodo PRINCIPAL (Guayaquil, MariaDB) y a los alternos A (Cuenca, PostgreSQL) y B (Ambato, MariaDB). "
           "El PRINCIPAL guarda el diccionario de distribución: qué fragmento vive en qué nodo y con qué predicado.", pasos)

    # ---- 2 INSERT distribuido: el coordinador decide el nodo por el predicado del fragmento
    pasos = []
    for id_, ciudad in ((9001, "Guayaquil"), (9002, "Cuenca"), (9003, "Ambato")):
        fila = {"id_cliente": id_, "cedula": "0102030405", "nombre": f"Cliente distribuido {ciudad}", "ciudad": ciudad,
                "telefono": "0990000000", "email": f"bdd{id_}@correo.ec"}
        nodo = d.insertar("clientes", fila)
        pasos.append(nota(f"insertar('clientes', {{id_cliente: {id_}, ciudad: '{ciudad}', ...}})",
                          f"predicado ciudad = '{ciudad}'  ->  fragmento clientes_{nodo.lower()}  ->  nodo {nodo} ({d.NODOS[nodo]['rol']})"))
        pasos.append(ejecutar(nodo, "SELECT id_cliente, nombre, ciudad FROM clientes WHERE id_cliente = %s", (id_,)))
    pasos.append(ejecutar(A, "INSERT INTO clientes (id_cliente, cedula, nombre, ciudad) VALUES (9004, '0102030405', 'Fila que no pertenece', 'Quito')"))
    prueba(2, "INSERT distribuido",
           "Se pide al coordinador insertar tres clientes; él aplica el predicado de fragmentación y escribe cada uno en su nodo "
           "(PRINCIPAL, A y B). La última línea intenta forzar un cliente de Quito en el nodo de Cuenca: el CHECK del fragmento lo rechaza.", pasos)

    # ---- 3 DELETE distribuido
    pasos = []
    for id_ in (9001, 9002, 9003):
        nodo = d.localizar("clientes", "id_cliente", id_)
        with d.cursor(nodo) as c:
            c.execute("DELETE FROM clientes WHERE id_cliente = %s", (id_,))
        pasos.append(nota(f"eliminar('clientes', {id_})", f"localizado en {nodo} ({d.NODOS[nodo]['rol']}) -> DELETE ejecutado allí"))
        pasos.append(ejecutar(nodo, "SELECT COUNT(*) AS sigue_existiendo FROM clientes WHERE id_cliente = %s", (id_,)))
    prueba(3, "DELETE distribuido",
           "El coordinador localiza en qué fragmento está cada cliente (la clave es única en toda la relación) y ejecuta el DELETE en ese "
           "nodo; la verificación se hace en el propio nodo: PRINCIPAL, A y B.", pasos)

    # ---- 4 UPDATE distribuido (incluye una reubicación entre fragmentos)
    for id_, ciudad in ((9005, "Guayaquil"), (9006, "Cuenca"), (9007, "Ambato")):
        d.insertar("clientes", {"id_cliente": id_, "cedula": "0102030405", "nombre": f"Cliente {ciudad}", "ciudad": ciudad,
                                "telefono": "0990000000", "email": f"bdd{id_}@correo.ec"})
    pasos = []
    for id_ in (9005, 9006, 9007):
        nodo = d.localizar("clientes", "id_cliente", id_)
        with d.cursor(nodo) as c:
            c.execute("UPDATE clientes SET telefono = %s, email = %s WHERE id_cliente = %s", ("0998887777", f"actualizado{id_}@correo.ec", id_))
        pasos.append(nota(f"actualizar('clientes', {id_}, telefono, email)", f"localizado en {nodo} -> UPDATE local"))
        pasos.append(ejecutar(nodo, "SELECT id_cliente, nombre, ciudad, telefono, email FROM clientes WHERE id_cliente = %s", (id_,)))
    prueba(4, "UPDATE distribuido",
           "Cada UPDATE va al nodo que guarda la fila. Si el cambio no altera el atributo de fragmentación (ciudad), la fila se queda en su "
           "nodo; si lo altera, la fila debe MOVERSE de fragmento, y eso se hace como transacción distribuida (prueba 6).", pasos)

    # ---- 5 SELECT distribuido: local y global
    pasos = [ejecutar(n, "SELECT ciudad, COUNT(*) AS clientes FROM clientes GROUP BY ciudad") for n in (P, A, B)]
    cols, filas, estado = d.seleccionar_global("SELECT ciudad, COUNT(*) AS clientes FROM clientes GROUP BY ciudad")
    pasos.append(nota("SELECT global = UNION ALL de los fragmentos horizontales de CLIENTES",
                      formatear(cols, filas) + "\nEstado de los nodos: " + " · ".join(f"{k}: {v}" for k, v in estado.items())))
    cols, filas, estado = d.seleccionar_global("SELECT categoria, COUNT(*) AS productos, SUM(stock) AS unidades FROM productos GROUP BY categoria")
    pasos.append(nota("SELECT global de PRODUCTOS (fragmentación horizontal por categoría)", formatear(cols, filas)))
    # reconstrucción de un empleado: horizontal (dónde está su fila base) + vertical (un atributo de seguridad en cada nodo)
    emp = 3  # su fila base está en Guayaquil (el fragmento de Quito está en la PC, apagada)
    nodo_base = d.localizar("empleados", "id_empleado", emp)
    with d.cursor(nodo_base) as c:
        c.execute("SELECT id_empleado, nombres, apellidos, cargo, ciudad FROM empleados WHERE id_empleado = %s", (emp,))
        base = c.fetchone()
    partes = [f"Fila base (fragmento horizontal) en {nodo_base}: {base}"]
    for nodo in d.NODOS:
        vt, vcols, desc = d.VERTICAL[nodo]
        try:
            with d.cursor(nodo) as c:
                col = vcols.split()[0]
                c.execute(f"SELECT {col} FROM {vt} WHERE id_empleado = %s", (emp,))
                v = c.fetchone()
                partes.append(f"{desc:<30} ({nodo:<9} · {vt:<13}): {str(v[0])[:24] + '…' if v and len(str(v[0])) > 24 else (v[0] if v else '-')}")
        except Exception:
            partes.append(f"{desc:<30} ({nodo:<9} · {vt:<13}): NO DISPONIBLE (nodo apagado)")
    pasos.append(nota(f"Empleado {emp} reconstruido: JOIN por id_empleado de los fragmentos vertical y horizontal", "\n".join(partes)))
    prueba(5, "SELECT distribuido",
           "Consultas LOCALES en cada nodo (solo ven su fragmento) y consultas GLOBALES del coordinador: la unión de los fragmentos "
           "horizontales y la reconstrucción de un empleado juntando su fila base con los atributos de seguridad guardados en otros nodos. "
           "El nodo Quito estaba apagado: la consulta global responde igual con los demás y lo informa (transparencia ante fallos parciales).",
           pasos)

    # ---- 6 TRANSACTION distribuida: mover un empleado de Cuenca (A, PostgreSQL) a Ambato (B, MariaDB XA), todo o nada
    emp_id = 9008
    d.insertar("empleados", {"id_empleado": emp_id, "cedula": "0102030405", "nombres": "Mateo", "apellidos": "Traslado Prueba",
                             "cargo": "Vendedor", "sueldo": 650, "ciudad": "Cuenca"})
    pg = d.conectar(A)
    pg.autocommit = False
    cpg = pg.cursor()
    mb = d.conectar(B)
    cmb = mb.cursor()
    xid = "bdd_traslado_9008"
    cmb.execute(f"XA START '{xid}'")
    cmb.execute("INSERT INTO empleados (id_empleado, cedula, nombres, apellidos, cargo, sueldo, ciudad) "
                "VALUES (9008, '0102030405', 'Mateo', 'Traslado Prueba', 'Vendedor', 650, 'Ambato')")
    cpg.execute("DELETE FROM empleados WHERE id_empleado = 9008")
    cmb.execute(f"XA END '{xid}'")
    cmb.execute(f"XA PREPARE '{xid}'")            # fase 1: Ambato vota SÍ y guarda su voto en disco
    cpg.execute(f"PREPARE TRANSACTION '{xid}'")   # fase 1: Cuenca vota SÍ (2PC nativo de PostgreSQL)
    cmb.execute(f"XA COMMIT '{xid}'")             # fase 2: los dos votaron SÍ -> COMMIT global
    pg.autocommit = True
    cpg.execute(f"COMMIT PREPARED '{xid}'")
    pg.close()
    mb.close()
    pasos = [nota("Traslado del empleado 9008: Cuenca (A) -> Ambato (B)",
                  "FASE 1  Ambato (MariaDB): XA START · INSERT en empleados (ciudad='Ambato') · XA END · XA PREPARE  -> vota SÍ\n"
                  "        Cuenca (PostgreSQL): BEGIN · DELETE en empleados (ciudad='Cuenca') · PREPARE TRANSACTION -> vota SÍ\n"
                  "FASE 2  XA COMMIT en Ambato · COMMIT PREPARED en Cuenca"),
             ejecutar(A, "SELECT COUNT(*) AS empleado_9008_en_cuenca FROM empleados WHERE id_empleado = 9008"),
             ejecutar(B, "SELECT id_empleado, nombres, apellidos, ciudad FROM empleados WHERE id_empleado = 9008")]
    # caso de falla: mover el 9008 de vuelta, pero el INSERT en Cuenca falla (el CHECK no admite ciudad Ambato) -> ROLLBACK global
    pg = d.conectar(A)
    pg.autocommit = False
    cpg = pg.cursor()
    mb = d.conectar(B)
    cmb = mb.cursor()
    xid = "bdd_traslado_falla"
    cmb.execute(f"XA START '{xid}'")
    cmb.execute("DELETE FROM empleados WHERE id_empleado = 9008")
    try:
        cpg.execute("INSERT INTO empleados (id_empleado, cedula, nombres, apellidos, cargo, sueldo, ciudad) "
                    "VALUES (9008, '0102030405', 'Mateo', 'Traslado Prueba', 'Vendedor', 650, 'Ambato')")
        error = "(no falló)"
    except Exception as exc:
        error = str(exc).splitlines()[0]
    cmb.execute(f"XA END '{xid}'")
    cmb.execute(f"XA ROLLBACK '{xid}'")
    pg.rollback()
    pg.close()
    mb.close()
    pasos += [nota("Traslado con error: Ambato borra (preparado) pero Cuenca rechaza la fila",
                   f"Cuenca: ERROR {error}\n-> el coordinador decide GLOBAL ROLLBACK: XA ROLLBACK en Ambato · ROLLBACK en Cuenca"),
              ejecutar(B, "SELECT id_empleado, ciudad FROM empleados WHERE id_empleado = 9008"),
              ejecutar(A, "SELECT COUNT(*) AS empleado_9008_en_cuenca FROM empleados WHERE id_empleado = 9008")]
    prueba(6, "TRANSACTION distribuida",
           "Mover un empleado de ciudad cambia su fragmento: hay que borrarlo en un nodo e insertarlo en otro como UNA sola transacción. "
           "Se usa commit en dos fases nativo en los dos motores (XA en MariaDB, PREPARE TRANSACTION en PostgreSQL). Si un nodo falla, se deshace en ambos y el empleado no se pierde ni se duplica.", pasos)

    # ---- 7 VIEW de 2 tablas en cada nodo
    pasos = [ejecutar(n, "SELECT id_empleado, nombres, apellidos, ciudad, dato_seguridad FROM v_empleados_seguridad ORDER BY id_empleado LIMIT 3")
             for n in (P, A, B)]
    pasos.insert(0, ejecutar(A, "SELECT pg_get_viewdef('bdd.v_empleados_seguridad'::regclass, true) AS definicion_en_cuenca"))
    prueba(7, "VIEW en BD-D",
           "La vista v_empleados_seguridad une 2 tablas en cada nodo: su fragmento horizontal de EMPLEADOS y su fragmento vertical de "
           "seguridad (huella en Guayaquil, redes en Cuenca, preguntas clave en Ambato). Misma definición en el PRINCIPAL y en los alternos.", pasos)

    # ---- 8 TRIGGER en cada nodo
    for id_, ciudad in ((9009, "Cuenca"), (9010, "Ambato")):
        d.insertar("clientes", {"id_cliente": id_, "cedula": "0102030405", "nombre": f"Cliente trigger {ciudad}", "ciudad": ciudad,
                                "telefono": "0990000000", "email": f"bdd{id_}@correo.ec"})
    pasos = [ejecutar(A, "SELECT trigger_name, event_manipulation, action_timing FROM information_schema.triggers "
                         "WHERE event_object_schema = 'bdd' AND event_object_table = 'clientes' ORDER BY event_manipulation"),
             ejecutar(B, "SELECT TRIGGER_NAME, EVENT_MANIPULATION, ACTION_TIMING FROM information_schema.TRIGGERS "
                         "WHERE TRIGGER_SCHEMA = 'bdd_comercial' ORDER BY EVENT_MANIPULATION")]
    pasos += [ejecutar(n, "SELECT tabla, accion, id_registro, usuario, fecha_hora FROM bitacora WHERE id_registro BETWEEN 9001 AND 9010 ORDER BY id_bitacora")
              for n in (P, A, B)]
    prueba(8, "TRIGGER en BD-D",
           "Cada nodo tiene un trigger de bitácora sobre su fragmento de CLIENTES (INSERT, UPDATE y DELETE). Las operaciones distribuidas de "
           "las pruebas 2 a 4 y las nuevas inserciones quedaron registradas en la bitácora del nodo donde ocurrieron.", pasos)

    # ---- 9 ROLES y USUARIOS
    clave = d.clave_analista()
    pasos = [ejecutar(P, "SELECT User AS usuario_o_rol, Host, is_role FROM mysql.user WHERE User IN ('rol_bdd_consulta', 'bdd_analista') ORDER BY is_role DESC, Host"),
             ejecutar(A, "SELECT r.rolname AS rol, r.rolcanlogin AS puede_entrar, string_agg(m.rolname, ', ') AS miembro_de FROM pg_roles r "
                         "LEFT JOIN pg_auth_members am ON am.member = r.oid LEFT JOIN pg_roles m ON m.oid = am.roleid "
                         "WHERE r.rolname IN ('rol_bdd_consulta', 'bdd_analista') GROUP BY r.rolname, r.rolcanlogin"),
             ejecutar(B, "SELECT User AS usuario_o_rol, Host, is_role FROM mysql.user WHERE User IN ('rol_bdd_consulta', 'bdd_analista') ORDER BY is_role DESC, Host"),
             ejecutar(A, "SELECT current_user AS conectado_como, COUNT(*) AS clientes_visibles FROM clientes", usuario="bdd_analista", clave=clave),
             ejecutar(A, "DELETE FROM clientes WHERE id_cliente = 9009", usuario="bdd_analista", clave=clave),
             ejecutar(B, "SELECT CURRENT_USER() AS conectado_como, CURRENT_ROLE() AS rol_activo, COUNT(*) AS clientes_visibles FROM clientes",
                      usuario="bdd_analista", clave=clave),
             ejecutar(B, "DELETE FROM clientes WHERE id_cliente = 9010", usuario="bdd_analista", clave=clave)]
    prueba(9, "ROLES y USUARIOS en BD-D",
           "En cada nodo existe el rol rol_bdd_consulta (solo SELECT sobre la BD distribuida) y el usuario bdd_analista con ese rol. "
           "Conectado como bdd_analista, consulta en Cuenca (PostgreSQL) y en Ambato (MariaDB), pero el DELETE se rechaza en ambos.", pasos)

    for p in pruebas:  # nunca se publica el hash de una contraseña
        for s in p["pasos"]:
            s["salida"] = re.sub(r"PASSWORD '\*?[0-9A-F]{40}'", "PASSWORD '****'", s["salida"])
    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    SALIDA.write_text(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "pruebas": pruebas}, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print("evidencias:", SALIDA)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    main()
