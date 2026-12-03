-- =====================================================================================
-- DEMO: replicación de TODAS las tablas en anillo (espejos completos)
--   QUITO     -> GUAYAQUIL : base espejo_quito       (MariaDB laptop :3307)
--   GUAYAQUIL -> CUENCA    : esquema espejo_guayaquil (PostgreSQL laptop :5432, BD lacava_cuenca)
--   CUENCA    -> QUITO     : base espejo_cuenca       (MariaDB PC :3307)
-- Las tablas propias de cada sede no se tocan. Se excluyen solo replica_* (son copias de otra sede).
-- Los agentes ejecutan la ronda cada ~60 s (POST /api/replicacion/sincronizar). Para no esperar:
--   POST http://127.0.0.1:8000/api/replicacion/espejos/sincronizar
-- Comprobación fila por fila de las 3 copias:
--   GET  http://127.0.0.1:8000/api/replicacion/espejos/verificar
-- =====================================================================================

-- 1) En QUITO (HeidiSQL -> 100.77.220.102:3307, lacava_quito): un cambio cualquiera
UPDATE productos SET pro_Precio_Venta = pro_Precio_Venta + 1 WHERE id_Producto = 'PRD-000001';
SELECT id_Producto, pro_Descripcion, pro_Precio_Venta FROM productos WHERE id_Producto = 'PRD-000001';

-- 2) Después de una ronda, en GUAYAQUIL (laptop :3307): la copia de Quito ya lo tiene
SELECT id_Producto, pro_Descripcion, pro_Precio_Venta FROM espejo_quito.productos WHERE id_Producto = 'PRD-000001';
-- ...y Guayaquil conserva sus propios datos sin cambios
SELECT id_Producto, pro_Descripcion, pro_Precio_Venta FROM licoreriadatabase.productos WHERE id_Producto = 'PRD-000001';

-- 3) Todas las tablas de Quito en el espejo, con sus filas
SELECT table_name, table_rows FROM information_schema.tables WHERE table_schema = 'espejo_quito' ORDER BY table_name;
SELECT * FROM espejo_quito.espejo_control;   -- marca de agua: último cambio del log aplicado

-- 4) En CUENCA (PostgreSQL lacava_cuenca): la copia de Guayaquil
SELECT table_name FROM information_schema.tables WHERE table_schema = 'espejo_guayaquil' ORDER BY table_name;
SELECT COUNT(*) FROM espejo_guayaquil.facturas;

-- 5) En QUITO: la copia de Cuenca
SELECT table_name, table_rows FROM information_schema.tables WHERE table_schema = 'espejo_cuenca' ORDER BY table_name;
SELECT COUNT(*) FROM espejo_cuenca.facturas;

-- Volver el precio de la prueba a su valor
UPDATE productos SET pro_Precio_Venta = pro_Precio_Venta - 1 WHERE id_Producto = 'PRD-000001';
