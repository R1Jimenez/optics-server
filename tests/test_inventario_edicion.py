"""Edicion masiva de inventario (Almacen > Compra Externa y Mermas)."""
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from controllers import inventario_controller as api
from models.atributos_model import Atributo
from models.atributos_valores_model import AtributosValores
from models.inventario_model import InventarioSucursal, InventarioMovimiento, InventarioEdicionGuardar, InventarioCambio
from models.producto_model import ProductoAtributo

pytestmark = pytest.mark.anyio


async def _listar(db, **filtros):
    args = dict(producto=None, producto_id=None, codigo="PRUEBA0000", estatus=None, sucursal_id=None, valores=[],
                incluir_sin_inventario=False, pagina=1, por_pagina=200)
    args.update(filtros)
    return await api.listar_edicion(db=db, **args)


async def _inventario(db, sucursal_id, producto_id):
    return (await db.execute(
        select(InventarioSucursal).where(
            InventarioSucursal.sucursal_id == sucursal_id, InventarioSucursal.producto_id == producto_id
        ).execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def test_lista_las_sucursales_donde_esta_el_producto(db, escenario):
    e = escenario
    origen = await _listar(db, sucursal_id=e["origen"].id)
    assert [(i.producto_id, i.existe, i.existencia_actual, i.activo) for i in origen.items] == [
        (e["p1"].id, True, 10, True), (e["p2"].id, True, 3, True)
    ]
    # sin filtro de sucursal: solo donde tiene inventario (el destino no lo tiene)
    todas = await _listar(db)
    assert {(i.sucursal_id, i.existe) for i in todas.items} == {(e["origen"].id, True)}
    assert todas.total == 2

    destino = await _listar(db, sucursal_id=e["destino"].id, incluir_sin_inventario=True)
    assert {(i.existe, i.activo, i.existencia_actual) for i in destino.items} == {(False, False, 0)}
    con_faltantes = await _listar(db, incluir_sin_inventario=True)
    sucursales = {i.sucursal_id for i in con_faltantes.items}
    assert {e["origen"].id, e["destino"].id} <= sucursales
    assert con_faltantes.total == 2 * len(sucursales)

    pagina = await _listar(db, sucursal_id=e["origen"].id, por_pagina=1, pagina=2)
    assert (pagina.total, [i.producto_id for i in pagina.items]) == (2, [e["p2"].id])


async def test_filtra_por_valores_de_atributo(db, escenario):
    e = escenario
    atributo = Atributo(atributo="PRUEBA Marca", longitud=2)
    db.add(atributo)
    await db.flush()
    valor = AtributosValores(atributo_id=atributo.id, clave="99", descripcion="PRUEBA RayBan")
    db.add(valor)
    await db.flush()
    db.add(ProductoAtributo(producto_id=e["p2"].id, atributo_id=atributo.id, atributovalor_id=valor.id))
    await db.flush()

    r = await _listar(db, sucursal_id=e["origen"].id, valores=[valor.id])
    assert [i.producto_id for i in r.items] == [e["p2"].id]

    por_id = await _listar(db, codigo=None, producto_id=e["p1"].id)
    assert {(i.producto_id, i.sucursal_id) for i in por_id.items} == {(e["p1"].id, e["origen"].id)}


async def test_guarda_reorden_estado_entradas_y_mermas(db, escenario):
    e = escenario
    o, d, p1, p2 = e["origen"].id, e["destino"].id, e["p1"].id, e["p2"].id
    resultado = await api.guardar_edicion(InventarioEdicionGuardar(cambios=[
        InventarioCambio(sucursal_id=o, producto_id=p1, punto_reorden=4, entrada=5, merma=2),
        InventarioCambio(sucursal_id=o, producto_id=p2, activo=False),
        InventarioCambio(sucursal_id=d, producto_id=p2, activo=True, entrada=3),
        # sin inventario y sin activar: no se crea nada
        InventarioCambio(sucursal_id=d, producto_id=p1, activo=False),
    ]), db, e["usuario"])
    assert (resultado.actualizados, resultado.creados, resultado.movimientos) == (2, 1, 2)

    inv = await _inventario(db, o, p1)
    assert (inv.existencia_actual, inv.punto_reorden) == (13, 4)
    assert (await _inventario(db, o, p2)).activo is False
    nuevo = await _inventario(db, d, p2)
    assert (nuevo.existencia_actual, nuevo.activo) == (3, True)
    assert await _inventario(db, d, p1) is None

    movs = (await db.execute(
        select(InventarioMovimiento.entrada, InventarioMovimiento.merma, InventarioMovimiento.existencia_final, InventarioMovimiento.tipo)
        .where(InventarioMovimiento.inventario_id.in_([inv.id, nuevo.id]))
        .where(InventarioMovimiento.referencia == api.REFERENCIA_EDICION)
        .order_by(InventarioMovimiento.id)
    )).all()
    assert movs == [(5, 2, 13, "Ajuste de Inventario"), (3, 0, 3, "Entrada por Ajuste")]

    # inactivo: deja de aparecer en la busqueda de la sucursal
    encontrados = await api.buscar_productos_sucursal(o, "PRUEBA0000", 15, db)
    assert [x.producto_id for x in encontrados] == [p1]


async def test_merma_mayor_a_la_existencia(db, escenario):
    e = escenario
    with pytest.raises(HTTPException) as exc:
        await api.guardar_edicion(InventarioEdicionGuardar(cambios=[
            InventarioCambio(sucursal_id=e["origen"].id, producto_id=e["p2"].id, entrada=1, merma=5),
        ]), db, e["usuario"])
    assert exc.value.status_code == 400 and "supera la existencia disponible (4)" in exc.value.detail


async def test_rechaza_cambios_repetidos(db, escenario):
    e = escenario
    cambio = InventarioCambio(sucursal_id=e["origen"].id, producto_id=e["p1"].id, entrada=1)
    with pytest.raises(HTTPException) as exc:
        await api.guardar_edicion(InventarioEdicionGuardar(cambios=[cambio, cambio]), db, e["usuario"])
    assert exc.value.status_code == 400
