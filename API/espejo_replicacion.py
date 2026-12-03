"""
Espejos completos en anillo: TODAS las tablas de cada sede copiadas, idénticas y al día, en el servidor de la siguiente.

    QUITO (MariaDB lacava_quito)          ──► GUAYAQUIL  base  espejo_quito      (MariaDB, mismo servidor :3307 de BD 4)
    GUAYAQUIL (MariaDB licoreriadatabase) ──► CUENCA     esquema espejo_guayaquil (PostgreSQL lacava_cuenca)
    CUENCA (PostgreSQL lacava_cuenca)     ──► QUITO      base  espejo_cuenca      (MariaDB, mismo servidor :3307 de BD 1)

Las tablas propias de cada sede no se tocan: el espejo vive aparte, con el mismo nombre de tabla, las mismas columnas,
la misma llave primaria y las mismas filas que el origen. Se excluyen solo las tablas replica_* (son la copia que esa
sede guarda de OTRA sede; reenviarlas haría que los datos dieran vueltas por el anillo).

Cómo se mantiene al día (replicación lógica tipo "log shipping + redo"):
  1. cluster_replicacion copia el LOG DE CAMBIOS del origen (log_auditoria) a replica_<origen>_log en el destino.
  2. Este módulo lee de esa tabla los cambios nuevos (marca de agua en <espejo>.espejo_control), saca la llave primaria
     de cada fila tocada (valor anterior y nuevo), lee esa fila AHORA en el origen y la reemplaza en el espejo; si ya no
     existe en el origen (DELETE), la borra del espejo. Releer la fila hace la operación idempotente y convergente.
  3. log_auditoria del origen se copia por su secuencia (log_seq), recuperando huecos de transacciones tardías.
  4. Red de seguridad en cada ronda: conteo de filas por tabla en origen y espejo; si difiere (o la tabla no tiene
     triggers, como demo_*), la tabla se recopia completa.
Motores distintos: los tipos se traducen (MariaDB <-> PostgreSQL); entre MariaDB se usa el SHOW CREATE TABLE original.
Sin llaves foráneas en el espejo: es una copia de lectura, se carga por tablas sin orden de dependencias.

CLI:  python espejo_replicacion.py sincronizar [ENLACE]   (la primera vez crea y carga todo)
      python espejo_replicacion.py verificar   [ENLACE]   (compara fila por fila, columna por columna)
"""

import asyncio
import hashlib
import json
import re
import sys
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from cluster_replicacion import ANILLO, _conectar

router = APIRouter(tags=["Espejos completos en anillo"])

ESPEJO = {"QUITO->GUAYAQUIL": "espejo_quito", "GUAYAQUIL->CUENCA": "espejo_guayaquil", "CUENCA->QUITO": "espejo_cuenca"}
CONTROL = "espejo_control"
LOG = "log_auditoria"
EXCLUIR = ("replica_",)
FEED_MAX = 3000          # cambios del log leídos por ronda
LOTE = 400               # llaves / filas por sentencia
VENTANA_HUECOS = timedelta(minutes=15)
_META: dict[str, tuple[float, dict]] = {}


# ------------------------------------------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------------------------------------------

def _qi(nombre: str, kind: str) -> str:
    return f'"{nombre}"' if kind == "pg" else f"`{nombre}`"


def _tabla_espejo(esq: str, t: str, kind: str) -> str:
    return f"{_qi(esq, kind)}.{_qi(t, kind)}"


@contextmanager
def _tx(conn, kind: str):
    if kind == "pg":
        with conn.transaction():
            yield
        return
    conn.start_transaction()
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _trozos(lista: list, n: int = LOTE):
    for i in range(0, len(lista), n):
        yield lista[i:i + n]


def _a_destino(v: Any, kind_d: str, es_fecha: bool) -> Any:
    if isinstance(v, datetime) and v.tzinfo:
        v = v.astimezone().replace(tzinfo=None)
    if isinstance(v, bytearray):
        v = bytes(v)
    if kind_d == "my":
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
    elif es_fecha and isinstance(v, str):      # fechas '0000-00-00' de MariaDB no existen en PostgreSQL
        return None
    return v


def _norm(v: Any) -> str | None:
    """Valor comparable entre motores (14.50 = 14.5, True = 1, CHAR con relleno = sin relleno, timestamptz = hora local)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, datetime):
        if v.tzinfo:
            v = v.astimezone().replace(tzinfo=None)
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v.normalize(), "f")
    if isinstance(v, (bytes, bytearray)):
        try:
            return bytes(v).decode("utf-8").rstrip()
        except UnicodeDecodeError:
            return bytes(v).hex()
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, ensure_ascii=False)
    return str(v).rstrip()


def _norm_llave(v: Any) -> Any:
    return v.rstrip() if isinstance(v, str) else v


# ------------------------------------------------------------------------------------------------
# Metadatos del origen y traducción de tipos
# ------------------------------------------------------------------------------------------------

def _meta_origen(sede: str, cur, kind: str) -> dict[str, dict]:
    cache = _META.get(sede)
    if cache and time.time() - cache[0] < 300:
        return cache[1]
    esquema = "current_schema()" if kind == "pg" else "DATABASE()"
    coltype = "NULL" if kind == "pg" else "column_type"
    cur.execute(f"SELECT table_name FROM information_schema.tables WHERE table_schema = {esquema} AND table_type = 'BASE TABLE'")
    tablas = {str(r[0]): {"nombre": str(r[0]), "cols": [], "pk": []} for r in cur.fetchall()
              if not str(r[0]).lower().startswith(EXCLUIR)}
    cur.execute(f"SELECT table_name, column_name, data_type, {coltype}, character_maximum_length, numeric_precision, "
                f"numeric_scale, is_nullable FROM information_schema.columns WHERE table_schema = {esquema} "
                f"ORDER BY table_name, ordinal_position")
    for t, col, dt, ct, ln, prec, esc, nul in cur.fetchall():
        if str(t) in tablas:
            tablas[str(t)]["cols"].append({"nombre": str(col), "tipo": str(dt).lower(), "coltype": str(ct or "").lower(),
                                           "len": ln, "prec": prec, "esc": esc, "nulo": str(nul) == "YES"})
    cur.execute(f"""SELECT k.table_name, k.column_name FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage k ON k.constraint_name = tc.constraint_name
         AND k.table_schema = tc.table_schema AND k.table_name = tc.table_name
        WHERE tc.table_schema = {esquema} AND tc.constraint_type = 'PRIMARY KEY' ORDER BY k.table_name, k.ordinal_position""")
    for t, col in cur.fetchall():
        if str(t) in tablas:
            tablas[str(t)]["pk"].append(str(col))
    meta = {t.lower(): m for t, m in tablas.items()}
    for m in meta.values():
        m["fechas"] = [c["tipo"] in ("date", "datetime", "timestamp") for c in m["cols"]]
    _META[sede] = (time.time(), meta)
    return meta


def _tipo_pg(c: dict) -> str:
    d, sin_signo = c["tipo"], "unsigned" in c["coltype"]
    if d == "char":
        return f"CHAR({c['len']})"
    if d == "varchar":
        return f"VARCHAR({c['len']})"
    if d == "tinyint":
        return "SMALLINT"
    if d == "smallint":
        return "INTEGER" if sin_signo else "SMALLINT"
    if d in ("int", "mediumint"):
        return "BIGINT" if sin_signo else "INTEGER"
    if d == "bigint":
        return "NUMERIC(20)" if sin_signo else "BIGINT"
    if d == "decimal":
        return f"NUMERIC({c['prec']},{c['esc']})"
    if d == "double":
        return "DOUBLE PRECISION"
    if d == "float":
        return "REAL"
    if d in ("datetime", "timestamp"):
        return "TIMESTAMP"
    if d in ("date", "time"):
        return d.upper()
    if d == "year":
        return "SMALLINT"
    if d.endswith("blob") or d in ("binary", "varbinary"):
        return "BYTEA"
    return "TEXT"


def _tipo_my(c: dict, es_pk: bool) -> str:
    d = c["tipo"]
    if d == "character":
        return f"CHAR({c['len'] or 1})" if (c["len"] or 1) <= 255 else f"VARCHAR({c['len']})"
    if d == "character varying":
        return f"VARCHAR({c['len']})" if c["len"] else ("VARCHAR(255)" if es_pk else "LONGTEXT")
    if d == "text":
        return "VARCHAR(255)" if es_pk else "LONGTEXT"
    if d in ("integer", "smallint", "bigint"):
        return {"integer": "INT", "smallint": "SMALLINT", "bigint": "BIGINT"}[d]
    if d == "numeric":
        return f"DECIMAL({c['prec']},{c['esc']})" if c["prec"] else "DECIMAL(38,12)"
    if d == "boolean":
        return "TINYINT(1)"
    if d.startswith("timestamp"):
        return "DATETIME(6)"
    if d.startswith("time"):
        return "TIME(6)"
    if d == "date":
        return "DATE"
    if d == "double precision":
        return "DOUBLE"
    if d == "real":
        return "FLOAT"
    if d == "uuid":
        return "CHAR(36)"
    if d == "bytea":
        return "LONGBLOB"
    return "LONGTEXT"


def _ddl_espejo(cur_o, kind_o: str, kind_d: str, esq: str, t: str, m: dict) -> str:
    destino = _tabla_espejo(esq, t, kind_d)
    if kind_o == "my" and kind_d == "my":       # mismo motor: la definición original, sin llaves foráneas
        cur_o.execute(f"SHOW CREATE TABLE {_qi(m['nombre'], 'my')}")
        ddl = cur_o.fetchone()[1]
        lineas = [ln for ln in ddl.split("\n") if not re.match(r"\s*(CONSTRAINT\s+`[^`]+`\s+)?FOREIGN KEY", ln)]
        ddl = re.sub(r",(\s*\n\))", r"\1", "\n".join(lineas))
        return re.sub(r"^CREATE TABLE `[^`]+`", f"CREATE TABLE {destino}", ddl, count=1)
    pk = {p.lower() for p in m["pk"]}
    defs = []
    for c in m["cols"]:
        tipo = _tipo_pg(c) if kind_d == "pg" else _tipo_my(c, c["nombre"].lower() in pk)
        defs.append(f"{_qi(c['nombre'].lower(), kind_d)} {tipo}{'' if c['nulo'] else ' NOT NULL'}")
    if m["pk"]:
        defs.append(f"PRIMARY KEY ({', '.join(_qi(p.lower(), kind_d) for p in m['pk'])})")
    cola = "" if kind_d == "pg" else " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
    return f"CREATE TABLE {destino} ({', '.join(defs)}){cola}"


# ------------------------------------------------------------------------------------------------
# Copia de filas
# ------------------------------------------------------------------------------------------------

def _select(m: dict, kind_o: str) -> str:
    return f"SELECT {', '.join(_qi(c['nombre'], kind_o) for c in m['cols'])} FROM {_qi(m['nombre'], kind_o)}"


def _condicion_pk(cols: list[str], n: int, kind: str) -> str:
    tupla = "(" + ", ".join(["%s"] * len(cols)) + ")"
    return f"({', '.join(_qi(c, kind) for c in cols)}) IN ({', '.join([tupla] * n)})"


def _insertar(cur_d, kind_d: str, esq: str, t: str, m: dict, filas: list) -> None:
    if not filas:
        return
    cols = ", ".join(_qi(c["nombre"].lower(), kind_d) for c in m["cols"])
    tupla = "(" + ", ".join(["%s"] * len(m["cols"])) + ")"
    fechas = m["fechas"]
    for trozo in _trozos(filas, 200):       # un INSERT de varias filas por trozo: una sola ida y vuelta por la WAN
        sql = f"INSERT INTO {_tabla_espejo(esq, t, kind_d)} ({cols}) VALUES {', '.join([tupla] * len(trozo))}"
        cur_d.execute(sql, [_a_destino(v, kind_d, f) for fila in trozo for v, f in zip(fila, fechas)])


def _copiar_tabla(cur_o, kind_o, conn_d, cur_d, kind_d, esq, t, m) -> int:
    cur_o.execute(_select(m, kind_o))
    filas = cur_o.fetchall()
    with _tx(conn_d, kind_d):
        cur_d.execute(f"DELETE FROM {_tabla_espejo(esq, t, kind_d)}")
        _insertar(cur_d, kind_d, esq, t, m, filas)
    return len(filas)


def _reemplazar_por_llave(cur_o, kind_o, conn_d, cur_d, kind_d, esq, t, m, llaves: list[tuple]) -> tuple[int, int]:
    """Lee esas llaves en el origen y las deja iguales en el espejo: las que ya no existen se borran."""
    pk_o, pk_d = m["pk"], [p.lower() for p in m["pk"]]
    idx = [[c["nombre"] for c in m["cols"]].index(p) for p in pk_o]
    escritas = borradas = 0
    for trozo in _trozos(llaves):
        planas = [v for llave in trozo for v in llave]
        cur_o.execute(f"{_select(m, kind_o)} WHERE {_condicion_pk(pk_o, len(trozo), kind_o)}", planas)
        filas = cur_o.fetchall()
        with _tx(conn_d, kind_d):
            cur_d.execute(f"DELETE FROM {_tabla_espejo(esq, t, kind_d)} WHERE {_condicion_pk(pk_d, len(trozo), kind_d)}", planas)
            _insertar(cur_d, kind_d, esq, t, m, filas)
        encontradas = {tuple(_norm_llave(f[i]) for i in idx) for f in filas}
        escritas += len(filas)
        borradas += sum(1 for llave in trozo if llave not in encontradas)
    return escritas, borradas


def _seguir_log(cur_o, kind_o, conn_d, cur_d, kind_d, esq, m) -> int:
    """log_auditoria es solo de inserción: se copia por log_seq, recuperando huecos de transacciones que confirmaron tarde."""
    seq_o = next(c["nombre"] for c in m["cols"] if c["nombre"].lower() == "log_seq")
    espejo = _tabla_espejo(esq, LOG, kind_d)
    cur_d.execute(f"SELECT COALESCE(MAX(log_seq), 0), COUNT(*) FROM {espejo}")
    marca, n_espejo = (int(x) for x in cur_d.fetchone())
    cur_o.execute(f"SELECT COUNT(*) FROM {_qi(m['nombre'], kind_o)} WHERE {_qi(seq_o, kind_o)} <= %s", (marca,))
    n_origen = int(cur_o.fetchone()[0])
    filas = []
    if n_origen != n_espejo:
        cur_o.execute(f"SELECT {_qi(seq_o, kind_o)} FROM {_qi(m['nombre'], kind_o)} WHERE {_qi(seq_o, kind_o)} <= %s", (marca,))
        en_origen = {int(r[0]) for r in cur_o.fetchall()}
        cur_d.execute(f"SELECT log_seq FROM {espejo}")
        en_espejo = {int(r[0]) for r in cur_d.fetchall()}
        faltan, sobran = sorted(en_origen - en_espejo), sorted(en_espejo - en_origen)
        for trozo in _trozos(faltan):
            cur_o.execute(f"{_select(m, kind_o)} WHERE {_qi(seq_o, kind_o)} IN ({', '.join(['%s'] * len(trozo))})", trozo)
            filas += cur_o.fetchall()
        for trozo in _trozos(sobran):
            with _tx(conn_d, kind_d):
                cur_d.execute(f"DELETE FROM {espejo} WHERE log_seq IN ({', '.join(['%s'] * len(trozo))})", trozo)
    cur_o.execute(f"{_select(m, kind_o)} WHERE {_qi(seq_o, kind_o)} > %s ORDER BY {_qi(seq_o, kind_o)} LIMIT 50000", (marca,))
    filas += cur_o.fetchall()
    with _tx(conn_d, kind_d):
        _insertar(cur_d, kind_d, esq, LOG, m, filas)
    return len(filas)


# ------------------------------------------------------------------------------------------------
# Una ronda por enlace
# ------------------------------------------------------------------------------------------------

def _bloquear(cur_d, kind_d: str, esq: str) -> bool:
    if kind_d == "pg":
        cur_d.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (esq,))
    else:
        cur_d.execute("SELECT GET_LOCK(%s, 0)", (esq,))
    return bool(cur_d.fetchone()[0])


def _liberar(cur_d, kind_d: str, esq: str) -> None:
    try:
        cur_d.execute("SELECT pg_advisory_unlock(hashtext(%s))" if kind_d == "pg" else "SELECT RELEASE_LOCK(%s)", (esq,))
        cur_d.fetchall()
    except Exception:
        pass


def _columnas_espejo(cur_d, kind_d: str, esq: str) -> dict[str, list[str]]:
    cur_d.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = %s "
                  "ORDER BY table_name, ordinal_position", (esq,))
    salida: dict[str, list[str]] = {}
    for t, col in cur_d.fetchall():
        salida.setdefault(str(t).lower(), []).append(str(col).lower())
    return salida


def _contar(cur, kind: str, nombres: list[tuple[str, str]]) -> dict[str, int]:
    """nombres = [(clave, tabla calificada)] -> conteos en UNA consulta."""
    if not nombres:
        return {}
    cur.execute(" UNION ALL ".join(f"SELECT '{k}', COUNT(*) FROM {q}" for k, q in nombres))
    return {str(k): int(n) for k, n in cur.fetchall()}


def sincronizar_espejo(enlace: dict) -> dict[str, Any]:
    t0 = time.perf_counter()
    esq = ESPEJO[enlace["id"]]
    res = {"enlace": enlace["id"], "espejo": esq, "servidorDestino": enlace["destino"]}
    conn_o = conn_d = None
    try:
        conn_d, kind_d = _conectar(enlace["destino"])
        cur_d = conn_d.cursor()
        if kind_d == "pg":
            cur_d.execute(f'CREATE SCHEMA IF NOT EXISTS "{esq}"')
        else:
            cur_d.execute(f"CREATE DATABASE IF NOT EXISTS `{esq}` CHARACTER SET utf8mb4")
        if not _bloquear(cur_d, kind_d, esq):
            return {**res, "ok": True, "omitido": "otra réplica de la API está actualizando este espejo",
                    "ms": round((time.perf_counter() - t0) * 1000, 1)}
        ctrl = _tabla_espejo(esq, CONTROL, kind_d)
        cur_d.execute(f"CREATE TABLE IF NOT EXISTS {ctrl} (clave VARCHAR(40) PRIMARY KEY, valor BIGINT NOT NULL, "
                      f"fecha {'TIMESTAMP' if kind_d == 'pg' else 'DATETIME'} NOT NULL)")
        conn_o, kind_o = _conectar(enlace["origen"])
        cur_o = conn_o.cursor()
        meta = _meta_origen(enlace["origen"], cur_o, kind_o)

        # 1) Estructura: tabla que falta o cambió de columnas -> se crea de nuevo y se carga completa
        actuales = _columnas_espejo(cur_d, kind_d, esq)
        copiadas: dict[str, int] = {}
        for t, m in sorted(meta.items()):
            esperadas = [c["nombre"].lower() for c in m["cols"]]
            if actuales.get(t) != esperadas:
                if t in actuales:
                    cur_d.execute(f"DROP TABLE {_tabla_espejo(esq, t, kind_d)}")
                cur_d.execute(_ddl_espejo(cur_o, kind_o, kind_d, esq, t, m))
                if t != LOG:
                    copiadas[t] = _copiar_tabla(cur_o, kind_o, conn_d, cur_d, kind_d, esq, t, m)
        for t in set(actuales) - set(meta) - {CONTROL}:      # la tabla ya no existe en el origen
            cur_d.execute(f"DROP TABLE {_tabla_espejo(esq, t, kind_d)}")

        # 2) Cambios nuevos del log replicado -> fila actual del origen
        cur_d.execute(f"SELECT clave, valor, fecha FROM {ctrl}")
        control = {str(k): (int(v), f) for k, v, f in cur_d.fetchall()}
        tabla_log = enlace["tabla"]
        if "marca" not in control:        # primera ronda: todo se acaba de copiar completo
            cur_d.execute(f"SELECT COALESCE(MAX(log_seq_origen), 0), COUNT(*) FROM {tabla_log}")
            marca, n_hasta = (int(x) for x in cur_d.fetchone())
            cambios: list = []
            recuperados = 0
        else:
            marca, n_hasta = control["marca"][0], control["n"][0]
            cur_d.execute(f"SELECT COUNT(*) FROM {tabla_log} WHERE log_seq_origen <= %s", (marca,))
            n_ahora = int(cur_d.fetchone()[0])
            extra, params = "", [marca]
            if n_ahora != n_hasta:        # la réplica del log recuperó huecos por debajo de la marca
                extra, params = " OR (log_seq_origen <= %s AND replicado_en >= %s)", [marca, marca, control["marca"][1] - VENTANA_HUECOS]
            cur_d.execute(f"SELECT log_seq_origen, tabla, valor_anterior, valor_nuevo FROM {tabla_log} "
                          f"WHERE log_seq_origen > %s{extra} ORDER BY log_seq_origen LIMIT {FEED_MAX}", params)
            cambios = cur_d.fetchall()
            recuperados = sum(1 for c in cambios if int(c[0]) <= marca)
            nuevos = [c for c in cambios if int(c[0]) > marca]
            n_hasta = n_ahora + len(nuevos)
            marca = max([marca] + [int(c[0]) for c in nuevos])

        llaves: dict[str, set] = {}
        completas: set[str] = set()
        for _seq, tabla, antes, despues in cambios:
            t = str(tabla or "").lower()
            if t not in meta or t == LOG:
                continue
            pk = [p.lower() for p in meta[t]["pk"]]
            for texto in (antes, despues):
                if not texto:
                    continue
                try:
                    d = {str(k).lower(): v for k, v in json.loads(texto).items()}
                except (TypeError, ValueError, AttributeError):
                    completas.add(t)
                    continue
                if pk and all(p in d and d[p] is not None for p in pk):
                    llaves.setdefault(t, set()).add(tuple(_norm_llave(d[p]) for p in pk))
                else:
                    completas.add(t)
        escritas = borradas = 0
        for t, ks in llaves.items():
            if t in completas or t in copiadas:
                continue
            e, b = _reemplazar_por_llave(cur_o, kind_o, conn_d, cur_d, kind_d, esq, t, meta[t], sorted(ks, key=str))
            escritas, borradas = escritas + e, borradas + b

        # 3) log_auditoria completo del origen
        log_nuevas = _seguir_log(cur_o, kind_o, conn_d, cur_d, kind_d, esq, meta[LOG]) if LOG in meta else 0

        # 4) Red de seguridad: conteos por tabla (y tablas sin llave o sin triggers)
        resto = [t for t in meta if t != LOG and t not in copiadas]
        n_o = _contar(cur_o, kind_o, [(t, _qi(meta[t]["nombre"], kind_o)) for t in resto])
        n_d = _contar(cur_d, kind_d, [(t, _tabla_espejo(esq, t, kind_d)) for t in resto])
        for t in resto:
            if t in completas or n_o.get(t) != n_d.get(t):
                copiadas[t] = _copiar_tabla(cur_o, kind_o, conn_d, cur_d, kind_d, esq, t, meta[t])

        with _tx(conn_d, kind_d):
            cur_d.execute(f"DELETE FROM {ctrl}")
            cur_d.execute(f"INSERT INTO {ctrl} (clave, valor, fecha) VALUES ('marca', %s, NOW()), ('n', %s, NOW())", (marca, n_hasta))
        _liberar(cur_d, kind_d, esq)
        return {**res, "ok": True, "tablas": len(meta), "cambiosLeidos": len(cambios), "huecosRecuperados": recuperados,
                "filasAplicadas": escritas, "filasBorradas": borradas, "logNuevas": log_nuevas,
                "tablasCopiadasCompletas": copiadas, "marcaDeAgua": marca,
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as exc:
        return {**res, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    finally:
        for c in (conn_o, conn_d):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass


# ------------------------------------------------------------------------------------------------
# Verificación fila por fila y estado
# ------------------------------------------------------------------------------------------------

def _huellas(cur, sql: str) -> Counter:
    cur.execute(sql)
    return Counter(hashlib.md5(json.dumps([_norm(v) for v in fila], ensure_ascii=False).encode()).hexdigest()
                   for fila in cur.fetchall())


def verificar_espejo(enlace: dict, tabla: str | None = None) -> dict[str, Any]:
    """Compara TODAS las filas y columnas de cada tabla del origen con su espejo (huella MD5 por fila)."""
    t0 = time.perf_counter()
    esq = ESPEJO[enlace["id"]]
    conn_o, kind_o = _conectar(enlace["origen"])
    conn_d, kind_d = _conectar(enlace["destino"])
    try:
        cur_o, cur_d = conn_o.cursor(), conn_d.cursor()
        _META.pop(enlace["origen"], None)
        meta = _meta_origen(enlace["origen"], cur_o, kind_o)
        actuales = _columnas_espejo(cur_d, kind_d, esq)
        tablas = []
        for t, m in sorted(meta.items()):
            if tabla and t != tabla.lower():
                continue
            if t not in actuales:
                tablas.append({"tabla": t, "filasOrigen": None, "filasEspejo": None, "identica": False, "nota": "falta en el espejo"})
                continue
            o = _huellas(cur_o, _select(m, kind_o))
            cols = ", ".join(_qi(c["nombre"].lower(), kind_d) for c in m["cols"])
            e = _huellas(cur_d, f"SELECT {cols} FROM {_tabla_espejo(esq, t, kind_d)}")
            distintas = sum(((o - e) + (e - o)).values())
            tablas.append({"tabla": t, "filasOrigen": sum(o.values()), "filasEspejo": sum(e.values()),
                           "identica": distintas == 0, "filasDistintas": distintas})
        return {"enlace": enlace["id"], "origen": enlace["origen"], "espejo": f"{enlace['destino']} · {esq}",
                "tablas": tablas, "tablasIdenticas": sum(t["identica"] for t in tablas), "totalTablas": len(tablas),
                "filasComparadas": sum(t["filasOrigen"] or 0 for t in tablas),
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    finally:
        conn_o.close()
        conn_d.close()


def _enlace(nombre: str) -> dict:
    for e in ANILLO:
        if nombre.upper() in (e["id"], e["origen"], ESPEJO[e["id"]].upper()):
            return e
    raise HTTPException(status_code=404, detail=f"Enlace desconocido: {nombre}")


@router.post("/api/replicacion/espejos/sincronizar")
async def espejos_sincronizar():
    t0 = time.perf_counter()
    res = await asyncio.gather(*(asyncio.to_thread(sincronizar_espejo, e) for e in ANILLO))
    return {"ms": round((time.perf_counter() - t0) * 1000, 1), "espejos": res}


@router.get("/api/replicacion/espejos/verificar")
async def espejos_verificar(enlace: str | None = Query(default=None), tabla: str | None = Query(default=None)):
    enlaces = [_enlace(enlace)] if enlace else ANILLO
    res = await asyncio.gather(*(asyncio.to_thread(verificar_espejo, e, tabla) for e in enlaces), return_exceptions=True)
    return {"espejos": [r if not isinstance(r, Exception) else {"error": str(r)[:200]} for r in res]}


if __name__ == "__main__":
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    accion = sys.argv[1] if len(sys.argv) > 1 else "sincronizar"
    enlaces = [_enlace(sys.argv[2])] if len(sys.argv) > 2 else ANILLO
    for e in enlaces:
        if accion == "verificar":
            r = verificar_espejo(e)
            print(f"{r['enlace']:18} -> {r['espejo']}: {r['tablasIdenticas']}/{r['totalTablas']} tablas idénticas, "
                  f"{r['filasComparadas']} filas comparadas ({r['ms']} ms)")
            for t in r["tablas"]:
                if not t["identica"]:
                    print("   DIFERENTE:", t)
        else:
            print(json.dumps(sincronizar_espejo(e), ensure_ascii=False, default=str))
