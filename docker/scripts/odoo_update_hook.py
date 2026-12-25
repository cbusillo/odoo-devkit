# ruff: noqa: INP001
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial, wraps
from inspect import signature
from typing import Any, Final

from odoo import models
from odoo.addons.base.models.ir_model import IrModelFields
from odoo.addons.base.models.ir_ui_view import IrUiView
from odoo.exceptions import ValidationError
from odoo.sql_db import Cursor, db_connect
from odoo.tools import SQL, sql

_logger = logging.getLogger(__name__)
_RETRY_WITH_LOADED_VIEWS: Final = "devkit_retry_with_loaded_views"
_HOOK_INSTALLED: Final = "devkit_update_hook_installed"


def _odoo_method(model: type, name: str, *parameters: str) -> Callable[..., Any]:
    method = getattr(model, name, None)
    if not callable(method) or tuple(signature(method).parameters) != ("self", *parameters):
        message = f"Odoo changed {model.__name__}.{name}. Update Devkit's module update hook before upgrading."
        raise RuntimeError(message)
    return method


def _deferred_view_ids(views: IrUiView, check_view_ids: set[int]) -> set[int]:
    registry = views.env.registry
    matches = views.env.execute_query(
        SQL(
            """
            SELECT data.res_id, data.module, data.name, data.noupdate, module.state
              FROM ir_model_data AS data
              JOIN ir_ui_view AS view ON view.id = data.res_id
              LEFT JOIN ir_module_module AS module ON module.name = data.module
             WHERE data.model = 'ir.ui.view' AND view.inherit_id IS NOT NULL AND data.res_id IN %s
            """,
            tuple(views.ids),
        )
    )
    deferred = set()
    protected = set(check_view_ids)
    for view_id, module, name, noupdate, state in matches:
        if noupdate or f"{module}.{name}" in registry.loaded_xmlids:
            protected.add(view_id)
        elif state == "to upgrade" or module in registry.updated_modules:
            deferred.add(view_id)
        else:
            protected.add(view_id)
    deferred.difference_update(protected)
    if not deferred:
        return deferred

    for view in views:
        if view.id in deferred:
            continue
        parent = view.inherit_id
        while parent.id in deferred:
            deferred.remove(parent.id)
            parent = parent.inherit_id
    return deferred


def _report_dropped_column(cursor: Cursor, table: str, column: str, filled_before: int) -> None:
    with db_connect(cursor.dbname).cursor() if cursor.closed else nullcontext(cursor) as readback:
        if not sql.column_exists(readback, table, column):
            _logger.warning(
                "Odoo update removed populated column %s.%s: %d filled rows before, 0 after.",
                table,
                column,
                filled_before,
            )


def _count_droppable_columns(fields: IrModelFields) -> dict[tuple[str, str], int]:
    cursor = fields.env.cr
    counts = {}
    for field in fields:
        model = fields.env.get(field.model)
        if model is None or not field.store or field.name in models.MAGIC_COLUMNS:
            continue
        table = model._table  # noqa: SLF001
        if not sql.column_exists(cursor, table, field.name) or sql.table_kind(cursor, table) != sql.TableKind.Regular:
            continue
        cursor.execute(SQL("SELECT count(%s) FROM %s", SQL.identifier(field.name), SQL.identifier(table)))
        ((filled_before,),) = cursor.fetchall()
        if filled_before:
            counts[table, field.name] = filled_before
    return counts


def _with_validation_retry(native_check: Callable[..., Any]) -> Callable[..., bool]:
    @wraps(native_check)
    def check_xml(self: IrUiView) -> bool:
        try:
            return native_check(self)
        except ValidationError as original_error:
            if self.env.registry.loaded or self.env.registry.ready or self.env.context.get("load_all_views"):
                raise
            try:
                return native_check(self.with_context(**{_RETRY_WITH_LOADED_VIEWS: tuple(self.ids)}))
            except ValidationError:
                raise original_error from None

    return check_xml


def migrate(_cr: Cursor, _version: str | None) -> None:
    native_filter = _odoo_method(IrUiView, "_filter_loaded_views", "check_view_ids")
    native_check = _odoo_method(IrUiView, "_check_xml")
    native_drop = _odoo_method(IrModelFields, "_drop_column")
    native_xmlid_query = _odoo_method(IrUiView, "_get_filter_xmlid_query", "modules")
    if vars(native_check).get(_HOOK_INSTALLED):
        return

    @wraps(native_filter)
    def filter_loaded_views(self: IrUiView, check_view_ids: set[int]) -> IrUiView:
        views = native_filter(self, check_view_ids)
        if not views or not self.env.context.get(_RETRY_WITH_LOADED_VIEWS):
            return views
        deferred = _deferred_view_ids(views, check_view_ids)
        return views.filtered(lambda view: view.id not in deferred)

    @wraps(native_xmlid_query)
    def filter_primary_view_xmlids(self: IrUiView, *, modules: tuple[str, ...]) -> SQL:
        query = native_xmlid_query(self, modules=modules)
        checked = self.env.context.get(_RETRY_WITH_LOADED_VIEWS)
        if not checked:
            return query
        primary = self.filtered(lambda view: view.mode == "primary" and view.inherit_id)
        deferred = _deferred_view_ids(primary, set(checked)) if primary else set()
        if not deferred:
            return query
        return SQL("SELECT res_id FROM (%s) AS loaded WHERE res_id NOT IN %s", query, tuple(deferred))

    @wraps(native_drop)
    def drop_column(self: IrModelFields) -> bool:
        counts = _count_droppable_columns(self)
        result = native_drop(self)
        for (table, column), filled_before in counts.items():
            if not sql.column_exists(self.env.cr, table, column):
                self.env.cr.postcommit.add(partial(_report_dropped_column, self.env.cr, table, column, filled_before))
        return result

    check_xml = _with_validation_retry(native_check)
    vars(check_xml)[_HOOK_INSTALLED] = True
    IrUiView._filter_loaded_views = filter_loaded_views  # noqa: SLF001
    IrUiView._get_filter_xmlid_query = filter_primary_view_xmlids  # noqa: SLF001
    IrUiView._check_xml = check_xml  # noqa: SLF001
    IrModelFields._drop_column = drop_column  # noqa: SLF001
