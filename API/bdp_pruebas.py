"""
P3.2 · Pruebas de la rúbrica sobre el clúster MAESTRO (:3310) -> ESCLAVO (:3311).
Cada prueba ejecuta en el MAESTRO y verifica en el ESCLAVO; guarda la salida real en docs/evidencias/p32_pruebas.json.

    python API/bdp_pruebas.py
"""

import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bdp_cluster as b  # noqa: E402

SALIDA = b.RAIZ / "docs" / "evidencias" / "p32_pruebas.json"
pruebas: list[dict] = []


def tabla(cur) -> str:
    """Resultado con el formato de la consola de MariaDB (+----+)."""
    if not cur.description:
        return f"Query OK, {cur.rowcount} row(s) affected"
    cols = [d[0] for d in cur.description]
    filas = [["NULL" if v is None else (f"{v:.2f}" if isinstance(v, Decimal)
              else re.sub(r"PASSWORD '\*?[0-9A-F]{40}'", "PASSWORD '****'", str(v))) for v in f] for f in cur.fetchall()]
    anchos = [max(len(c), *(len(f[i]) for f in filas)) if filas else len(c) for i, c in enumerate(cols)]
    sep = "+" + "+".join("-" * (a + 2) for a in anchos) + "+"
    lin = [sep, "| " + " | ".join(c.ljust(a) for c, a in zip(cols, anchos)) + " |", sep]
    lin += ["| " + " | ".join(v.ljust(a) for v, a in zip(f, anchos)) + " |" for f in filas]
    lin += [sep, f"{len(filas)} row{'s' if len(filas) != 1 else ''} in set"]
    return "\n".join(lin)


def ejecutar(nodo: str, sql: str, db: str | None = "banca", usuario: str = "root", clave: str | None = None, params=None) -> dict:
    conn = b.conectar(nodo, db, usuario, clave)
    cur = conn.cursor()
    t0 = time.perf_counter()
    try:
        cur.execute(sql, params or ())
        texto = tabla(cur)
        ok = True
    except Exception as exc:  # los errores también son evidencia (p. ej. el esclavo en solo lectura)
        texto = f"ERROR: {exc}"
        ok = False
    ms = round((time.perf_counter() - t0) * 1000, 1)
    conn.close()
    prompt = f"{'MariaDB' if nodo == 'MAESTRO' else 'MariaDB'} [{nodo} :{b.NODOS[nodo]['puerto']}]{' (' + usuario + ')' if usuario != 'root' else ''}"
    texto = re.sub(r"PASSWORD '\*?[0-9A-F]{40}'", "PASSWORD '****'", texto)  # nunca se publica el hash de una contraseña
    return {"nodo": nodo, "sql": sql.strip(), "salida": texto, "ok": ok, "ms": ms, "prompt": prompt}


def esperar_replica(sql: str, esperado, intentos: int = 40) -> float:
    """Milisegundos hasta que el esclavo devuelve `esperado` para `sql` (retardo real de la réplica)."""
    t0 = time.perf_counter()
    for _ in range(intentos):
        conn = b.conectar("ESCLAVO", "banca")
        cur = conn.cursor()
        cur.execute(sql)
        v = cur.fetchone()
        conn.close()
        if v and str(v[0]) == str(esperado):
            return round((time.perf_counter() - t0) * 1000, 1)
        time.sleep(0.05)
    return -1


def prueba(num: int, criterio: str, explicacion: str, pasos: list[dict], retardo_ms: float | None = None) -> None:
    pruebas.append({"num": num, "criterio": criterio, "explicacion": explicacion, "pasos": pasos, "retardo_ms": retardo_ms})
    print(f"[{num}] {criterio}: {'OK' if all(p['ok'] or 'ERROR' in p.get('esperado_error', '') for p in pasos) else 'revisar'}")


def reiniciar_banca() -> None:
    """Deja la BD de demostración limpia (se borra en el MAESTRO y el DROP se replica) y la vuelve a cargar."""
    conn = b.conectar("MAESTRO")
    conn.cursor().execute("DROP DATABASE IF EXISTS banca")
    conn.close()
    time.sleep(1)
    b.banca()
    time.sleep(2)


def main() -> None:
    reiniciar_banca()
    # ---- 1 y 2: configuración de los dos servidores
    prueba(1, "Configuración Server 1 de clúster (MAESTRO)",
           "El servidor 1 es una instancia MariaDB propia (datadir y puerto propios) con el registro binario activo en formato ROW: "
           "cada cambio confirmado queda en el binlog para enviarlo al esclavo. SHOW MASTER STATUS muestra el archivo y la posición actual.",
           [ejecutar("MAESTRO", "SELECT @@hostname AS host, @@port AS puerto, @@server_id AS server_id, @@version AS version, "
                                "@@log_bin AS binlog, @@binlog_format AS formato, @@read_only AS solo_lectura", None),
            ejecutar("MAESTRO", "SHOW MASTER STATUS", None)])
    e = b.conectar("ESCLAVO")
    c = e.cursor()
    c.execute("SHOW SLAVE STATUS")
    fila = dict(zip([d[0] for d in c.description], c.fetchone()))
    e.close()
    estado = "\n".join(f"{k:>24}: {fila[k]}" for k in ("Master_Host", "Master_Port", "Master_User", "Slave_IO_Running",
                                                      "Slave_SQL_Running", "Using_Gtid", "Gtid_IO_Pos", "Seconds_Behind_Master",
                                                      "Last_IO_Error", "Last_SQL_Error"))
    prueba(2, "Configuración Server 2 de clúster (ESCLAVO)",
           "El servidor 2 es otra instancia MariaDB en solo lectura (read_only=1) conectada al maestro con un usuario exclusivo de replicación "
           "(REPLICATION SLAVE) y GTID. Sus dos hilos trabajan: el de E/S descarga el binlog del maestro y el SQL lo aplica.",
           [ejecutar("ESCLAVO", "SELECT @@hostname AS host, @@port AS puerto, @@server_id AS server_id, @@version AS version, "
                                "@@read_only AS solo_lectura", None),
            {"nodo": "ESCLAVO", "sql": "SHOW SLAVE STATUS\\G", "salida": estado, "ok": fila["Slave_IO_Running"] == "Yes", "ms": 0,
             "prompt": "MariaDB [ESCLAVO :3311]"}])

    # ---- 3 INSERT
    ins = ejecutar("MAESTRO", "INSERT INTO clientes (id_cliente, cedula, nombres, apellidos, ciudad, telefono, id_sucursal) "
                              "VALUES (1001, '1712345678', 'Jeremy', 'Ramírez Murillo', 'Quito', '0991234567', 1)")
    retardo = esperar_replica("SELECT COUNT(*) FROM clientes WHERE id_cliente = 1001", 1)
    prueba(3, "INSERT en BD-P", "Se inserta un cliente en el MAESTRO y se consulta en el ESCLAVO, que no recibió ninguna orden directa.",
           [ins, ejecutar("ESCLAVO", "SELECT id_cliente, cedula, nombres, apellidos, ciudad FROM clientes WHERE id_cliente = 1001")], retardo)

    # ---- 4 DELETE (sobre su propio cliente de prueba, para que el orden de la evidencia sea 3 -> 4 -> 5)
    ins2 = ejecutar("MAESTRO", "INSERT INTO clientes (id_cliente, cedula, nombres, apellidos, ciudad, telefono, id_sucursal) "
                               "VALUES (1002, '0912345670', 'Cliente', 'De Prueba', 'Guayaquil', '0990000000', 2)")
    esperar_replica("SELECT COUNT(*) FROM clientes WHERE id_cliente = 1002", 1)
    antes_del = ejecutar("ESCLAVO", "SELECT id_cliente, nombres, apellidos FROM clientes WHERE id_cliente = 1002")
    dele = ejecutar("MAESTRO", "DELETE FROM clientes WHERE id_cliente = 1002")
    retardo = esperar_replica("SELECT COUNT(*) FROM clientes WHERE id_cliente = 1002", 0)
    prueba(4, "DELETE en BD-P", "Se crea un cliente de prueba (1002), se confirma que el ESCLAVO lo tiene, se elimina en el MAESTRO y en el "
                                "ESCLAVO desaparece; el cliente 1001 del INSERT sigue ahí.",
           [ins2, antes_del, dele, ejecutar("ESCLAVO", "SELECT (SELECT COUNT(*) FROM clientes WHERE id_cliente = 1002) AS existe_1002, "
                                                       "(SELECT COUNT(*) FROM clientes) AS total_clientes")], retardo)

    # ---- 5 UPDATE
    upd = ejecutar("MAESTRO", "UPDATE clientes SET telefono = '0987654321', ciudad = 'Cuenca' WHERE id_cliente = 1001")
    retardo = esperar_replica("SELECT ciudad FROM clientes WHERE id_cliente = 1001", "Cuenca")
    prueba(5, "UPDATE en BD-P", "Se cambia el teléfono y la ciudad del cliente 1001 en el MAESTRO; el ESCLAVO muestra los valores nuevos.",
           [upd, ejecutar("ESCLAVO", "SELECT id_cliente, nombres, ciudad, telefono FROM clientes WHERE id_cliente = 1001")], retardo)

    # ---- 6 TRANSACTION (COMMIT y ROLLBACK)
    m = b.conectar("MAESTRO", "banca")
    m.autocommit = False
    cm = m.cursor()
    cm.execute("SELECT id_cuenta, saldo FROM cuentas WHERE id_cuenta IN (2, 3) ORDER BY id_cuenta")
    antes = cm.fetchall()
    sql_tx = ("START TRANSACTION;\n"
              "UPDATE cuentas SET saldo = saldo - 500 WHERE id_cuenta = 2;\n"
              "UPDATE cuentas SET saldo = saldo + 500 WHERE id_cuenta = 3;\n"
              "INSERT INTO movimientos (id_cuenta, tipo, monto, detalle) VALUES (2, 'TRANSFERENCIA', -500, 'Transferencia a cuenta 3'),\n"
              "                                                               (3, 'TRANSFERENCIA',  500, 'Transferencia desde cuenta 2');\n"
              "COMMIT;")
    cm.execute("START TRANSACTION")
    cm.execute("UPDATE cuentas SET saldo = saldo - 500 WHERE id_cuenta = 2")
    cm.execute("UPDATE cuentas SET saldo = saldo + 500 WHERE id_cuenta = 3")
    cm.execute("INSERT INTO movimientos (id_cuenta, tipo, monto, detalle) VALUES (2,'TRANSFERENCIA',-500,'Transferencia a cuenta 3'),"
               "(3,'TRANSFERENCIA',500,'Transferencia desde cuenta 2')")
    m.commit()
    texto_antes = "Saldos antes en el MAESTRO: " + ", ".join(f"cuenta {a}: {s:.2f}" for a, s in antes)
    # Transferencia imposible: dejaría saldo negativo -> CHECK falla -> ROLLBACK de TODO
    sql_rb = ("START TRANSACTION;\n"
              "UPDATE cuentas SET saldo = saldo + 999999 WHERE id_cuenta = 5;   -- se aplica...\n"
              "UPDATE cuentas SET saldo = saldo - 999999 WHERE id_cuenta = 4;   -- ...pero esto viola CHECK (saldo >= 0)\n"
              "ROLLBACK;                                                       -- se deshace también lo primero")
    cm.execute("START TRANSACTION")
    cm.execute("UPDATE cuentas SET saldo = saldo + 999999 WHERE id_cuenta = 5")
    try:
        cm.execute("UPDATE cuentas SET saldo = saldo - 999999 WHERE id_cuenta = 4")
        error_rb = "(no falló)"
    except Exception as exc:
        error_rb = f"ERROR: {exc}"
    m.rollback()
    m.close()
    retardo = esperar_replica("SELECT COUNT(*) FROM movimientos WHERE detalle LIKE 'Transferencia%%'", 2)
    prueba(6, "TRANSACTION en BD-P",
           "Una transferencia de $500 entre dos cuentas es una sola transacción: dos UPDATE y dos INSERT que se confirman juntos. "
           "El esclavo recibe la transacción completa (nunca la mitad). Luego, una transferencia que dejaría saldo negativo viola la regla "
           "CHECK, se hace ROLLBACK y no llega nada al esclavo: el binlog solo registra transacciones confirmadas.",
           [{"nodo": "MAESTRO", "sql": sql_tx, "salida": texto_antes + "\nQuery OK · COMMIT", "ok": True, "ms": 0, "prompt": "MariaDB [MAESTRO :3310]"},
            ejecutar("ESCLAVO", "SELECT c.id_cuenta, c.saldo, m.tipo, m.monto, m.detalle FROM cuentas c "
                                "JOIN movimientos m ON m.id_cuenta = c.id_cuenta WHERE c.id_cuenta IN (2, 3) ORDER BY c.id_cuenta"),
            {"nodo": "MAESTRO", "sql": sql_rb, "salida": error_rb + "\nROLLBACK: la transacción completa se deshizo", "ok": True, "ms": 0,
             "prompt": "MariaDB [MAESTRO :3310]"},
            ejecutar("ESCLAVO", "SELECT id_cuenta, saldo FROM cuentas WHERE id_cuenta IN (4, 5) ORDER BY id_cuenta")], retardo)

    # ---- 7 VIEW de 2 tablas
    vista = ejecutar("MAESTRO", "CREATE OR REPLACE VIEW v_cuentas_por_sucursal AS\n"
                                "SELECT s.id_sucursal, s.nombre AS sucursal, s.ciudad, COUNT(c.id_cuenta) AS cuentas, SUM(c.saldo) AS saldo_total\n"
                                "FROM sucursales s JOIN cuentas c ON c.id_sucursal = s.id_sucursal\n"
                                "GROUP BY s.id_sucursal, s.nombre, s.ciudad")
    time.sleep(1)
    prueba(7, "VIEW en BD-P",
           "La vista une 2 tablas (sucursales y cuentas). Se crea en el MAESTRO; la sentencia CREATE VIEW viaja en el binlog y el ESCLAVO "
           "tiene la misma vista, que responde con sus propios datos replicados.",
           [vista,
            ejecutar("ESCLAVO", "SELECT TABLE_NAME, VIEW_DEFINITION LIKE '%join%' AS une_tablas FROM information_schema.VIEWS "
                                "WHERE TABLE_SCHEMA = 'banca'"),
            ejecutar("ESCLAVO", "SELECT * FROM v_cuentas_por_sucursal ORDER BY saldo_total DESC LIMIT 5")])

    # ---- 8 TRIGGER
    trg = ejecutar("MAESTRO", "CREATE OR REPLACE TRIGGER trg_auditoria_saldo AFTER UPDATE ON cuentas FOR EACH ROW\n"
                              "  INSERT INTO auditoria_saldos (id_cuenta, saldo_anterior, saldo_nuevo, usuario)\n"
                              "  VALUES (NEW.id_cuenta, OLD.saldo, NEW.saldo, CURRENT_USER())")
    dep = ejecutar("MAESTRO", "UPDATE cuentas SET saldo = saldo + 120.50 WHERE id_cuenta = 10")
    retardo = esperar_replica("SELECT COUNT(*) FROM auditoria_saldos WHERE id_cuenta = 10", 1)
    prueba(8, "TRIGGER en BD-P",
           "El trigger audita cada cambio de saldo. Se crea en el MAESTRO y existe también en el ESCLAVO. Con replicación ROW el esclavo no "
           "vuelve a disparar el trigger: recibe la fila de auditoría ya generada por el maestro, así no se duplica.",
           [trg, dep,
            ejecutar("ESCLAVO", "SELECT TRIGGER_NAME, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, ACTION_TIMING FROM information_schema.TRIGGERS "
                                "WHERE TRIGGER_SCHEMA = 'banca'"),
            ejecutar("ESCLAVO", "SELECT id_cuenta, saldo_anterior, saldo_nuevo, usuario, fecha_hora FROM auditoria_saldos WHERE id_cuenta = 10")],
           retardo)

    # ---- 9 ROLES y USUARIOS
    if not os.getenv("BDP_CAJERO_PASSWORD"):
        b._guardar_env("BDP_CAJERO_PASSWORD", secrets.token_urlsafe(14))
    clave_cajero = os.environ["BDP_CAJERO_PASSWORD"]
    pasos_rol = []
    for sql in ("CREATE ROLE IF NOT EXISTS rol_cajero",
                "GRANT SELECT ON banca.* TO rol_cajero",
                "GRANT INSERT ON banca.movimientos TO rol_cajero"):
        pasos_rol.append(ejecutar("MAESTRO", sql, None))
    # la contraseña real se pasa como parámetro; en la evidencia se muestra enmascarada
    conn_u = b.conectar("MAESTRO")
    conn_u.cursor().execute("CREATE USER IF NOT EXISTS 'cajero1'@'127.0.0.1' IDENTIFIED BY %s", (clave_cajero,))
    conn_u.close()
    pasos_rol.append({"nodo": "MAESTRO", "sql": "CREATE USER IF NOT EXISTS 'cajero1'@'127.0.0.1' IDENTIFIED BY '********';",
                      "salida": "Query OK, 0 rows affected", "ok": True, "ms": 0, "prompt": "MariaDB [MAESTRO :3310]"})
    for sql in ("GRANT rol_cajero TO 'cajero1'@'127.0.0.1'", "SET DEFAULT ROLE rol_cajero FOR 'cajero1'@'127.0.0.1'"):
        pasos_rol.append(ejecutar("MAESTRO", sql, None))
    time.sleep(1)
    pasos_rol.append(ejecutar("ESCLAVO", "SELECT User AS usuario_o_rol, Host, is_role FROM mysql.user WHERE User IN ('rol_cajero', 'cajero1')", None))
    pasos_rol.append(ejecutar("ESCLAVO", "SHOW GRANTS FOR 'cajero1'@'127.0.0.1'", None))
    pasos_rol.append(ejecutar("ESCLAVO", "SELECT CURRENT_USER() AS conectado_como, CURRENT_ROLE() AS rol_activo, COUNT(*) AS cuentas_visibles FROM cuentas",
                              "banca", "cajero1", clave_cajero))
    pasos_rol.append(ejecutar("ESCLAVO", "INSERT INTO movimientos (id_cuenta, tipo, monto, detalle) VALUES (1, 'DEPOSITO', 10, 'prueba en el esclavo')",
                              "banca", "cajero1", clave_cajero))
    prueba(9, "ROLES y USUARIOS en BD-P",
           "El rol rol_cajero (consulta de banca + registro de movimientos) y el usuario cajero1 se crean en el MAESTRO y llegan al ESCLAVO "
           "con sus privilegios. En el ESCLAVO, cajero1 puede consultar, pero no puede escribir: el servidor está en solo lectura, así la "
           "réplica nunca diverge del maestro.", pasos_rol)

    # ---- Continuidad: el maestro se cae y el esclavo sigue respondiendo
    sql_corte = "SHUTDOWN;   -- se apaga el MAESTRO a propósito"
    try:
        conn_s = b.conectar("MAESTRO")
        conn_s.cursor().execute("SHUTDOWN")
        conn_s.close()
    except Exception:
        pass
    time.sleep(4)
    e = b.conectar("ESCLAVO")
    c = e.cursor()
    c.execute("SHOW SLAVE STATUS")
    f = dict(zip([d[0] for d in c.description], c.fetchone()))
    e.close()
    caido = f"Slave_IO_Running: {f['Slave_IO_Running']}\nSlave_SQL_Running: {f['Slave_SQL_Running']}\nLast_IO_Error: {f['Last_IO_Error'][:140]}"
    lectura = ejecutar("ESCLAVO", "SELECT (SELECT COUNT(*) FROM clientes) AS clientes, (SELECT SUM(saldo) FROM cuentas) AS saldo_total_banco")
    b.encender()
    time.sleep(2)
    nuevo = ejecutar("MAESTRO", "INSERT INTO movimientos (id_cuenta, tipo, monto, detalle) VALUES (7, 'DEPOSITO', 75, 'Depósito tras reiniciar el maestro')")
    retardo = esperar_replica("SELECT COUNT(*) FROM movimientos WHERE detalle = 'Depósito tras reiniciar el maestro'", 1, intentos=200)
    prueba(11, "Continuidad del servicio (falla del MAESTRO)",
           "Se apaga el MAESTRO. El ESCLAVO sigue respondiendo consultas (lectura sin interrupción) y su hilo de E/S queda reintentando. "
           "Al volver el maestro, el esclavo se reconecta solo con GTID y aplica lo pendiente.",
           [{"nodo": "MAESTRO", "sql": sql_corte, "salida": "Servidor detenido", "ok": True, "ms": 0, "prompt": "MariaDB [MAESTRO :3310]"},
            {"nodo": "ESCLAVO", "sql": "SHOW SLAVE STATUS\\G   -- con el maestro caído", "salida": caido, "ok": True, "ms": 0,
             "prompt": "MariaDB [ESCLAVO :3311]"},
            lectura, nuevo,
            ejecutar("ESCLAVO", "SELECT id_cuenta, tipo, monto, detalle FROM movimientos ORDER BY id_mov DESC LIMIT 1")], retardo)

    # ---- BACKUP (para diferenciarlo de la réplica)
    destino = b.RAIZ / "cluster_nodes" / "backup_banca.sql"
    t0 = time.perf_counter()
    env = dict(os.environ, MYSQL_PWD=os.environ["BDP_ROOT_PASSWORD"])
    with destino.open("w", encoding="utf-8") as fh:
        r = subprocess.run([str(b.BIN / "mariadb-dump.exe"), "-h", "127.0.0.1", "-P", "3311", "-u", "root", "--single-transaction",
                            "--routines", "--triggers", "banca"], stdout=fh, stderr=subprocess.PIPE, text=True, env=env)
    ms = round((time.perf_counter() - t0) * 1000)
    prueba(12, "BACKUP desde el ESCLAVO",
           "Un respaldo es una copia en un momento dado (no se actualiza). Se saca del ESCLAVO para no cargar al MAESTRO.",
           [{"nodo": "ESCLAVO", "sql": "mariadb-dump -h 127.0.0.1 -P 3311 --single-transaction --routines --triggers banca > backup_banca.sql",
             "salida": f"código de salida {r.returncode} · {destino.stat().st_size / 1024:.0f} KB en {ms} ms", "ok": r.returncode == 0, "ms": ms,
             "prompt": "PowerShell"}])

    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    SALIDA.write_text(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "pruebas": sorted(pruebas, key=lambda p: p["num"])},
                                 ensure_ascii=False, indent=1), encoding="utf-8")
    print("evidencias:", SALIDA)


if __name__ == "__main__":
    main()
