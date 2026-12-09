"""Novedades de calidad y actualización para los tres módulos."""
from collections import defaultdict

import pandas as pd


MODULE_LABELS = {
    "pedidos": "Pedidos",
    "facturas": "Facturación",
    "inventario": "Inventario",
}

REQUIRED_FIELDS = {
    "pedidos": [
        ("_documento", "número de pedido"),
        ("_cliente", "razón social"),
        ("_valor", "valor pendiente"),
    ],
    "facturas": [
        ("_documento", "número de factura"),
        ("_cliente", "razón social"),
        ("_valor", "valor de venta"),
    ],
    "inventario": [
        ("_referencia", "referencia"),
        ("_bodega", "bodega"),
        ("_cantidad", "existencia"),
        ("_valor", "valor de inventario"),
    ],
}

EXPORT_FIELDS = {
    "pedidos": [
        ("_fecha", "Fecha"), ("_documento", "Pedido"),
        ("_cliente", "Razón social"), ("_vendedor", "Asesor"),
        ("_canal", "Canal"), ("_estado", "Estado"),
        ("_linea", "Línea"), ("_sublinea", "Sublínea"),
        ("_referencia", "Referencia"), ("_cantidad", "Unidades pedidas"),
        ("_cantidad_pen", "Unidades pendientes"),
        ("_valor", "Valor pendiente"), ("_valor_sec", "Valor comprometido"),
    ],
    "facturas": [
        ("_fecha", "Fecha"), ("_documento", "Factura"),
        ("_cliente", "Razón social"), ("_vendedor", "Vendedor"),
        ("_canal", "Canal"), ("_estado", "Estado"),
        ("_grupo", "Grupo"), ("_linea", "Línea"),
        ("_sublinea", "Sublínea"), ("_cantidad", "Unidades"),
        ("_valor", "Ventas"), ("_costo", "Costo"),
        ("_margen", "Margen"),
    ],
    "inventario": [
        ("_fecha", "Fecha"), ("_bodega", "Bodega"),
        ("_ubicacion", "Ubicación"), ("_referencia", "Referencia"),
        ("_linea", "Línea"), ("_sublinea", "Sublínea"),
        ("_estado", "Estado"), ("_cantidad", "Existencia"),
        ("_cantidad_pen", "Comprometido"),
        ("_cantidad_com", "Disponible"), ("_valor", "Valor inventario"),
    ],
}


def _missing_mask(series):
    missing = series.isna()
    if not pd.api.types.is_numeric_dtype(series):
        missing = missing | series.astype(str).str.strip().isin(
            ["", "nan", "None", "NaT"]
        )
    return missing


def inspect_module(module, data, meta=None, stale=False, age_hours=None,
                   include_records=False):
    """Devuelve novedades y filas afectadas del conjunto completo."""
    label = MODULE_LABELS[module]
    meta = meta or {}
    alerts = []
    row_issues = defaultdict(list)
    frame = data.reset_index(drop=True) if data is not None else pd.DataFrame()

    def add(code, title, detail, count=None, mask=None):
        alerts.append({
            "module": module,
            "module_label": label,
            "code": code,
            "title": title,
            "detail": detail,
            "count": count,
            "file": str(meta.get("archivo") or "Sin archivo identificado"),
            "updated": str(meta.get("fecha") or "Sin fecha de carga"),
        })
        if include_records and mask is not None:
            for index in frame.index[mask]:
                row_issues[int(index)].append(title)

    if frame.empty:
        add("sin_datos", "Sin datos cargados",
            "Carga el archivo del módulo para consultar sus indicadores.")
        return alerts, pd.DataFrame()

    for field, field_label in REQUIRED_FIELDS[module]:
        if field not in frame.columns:
            add(f"campo_{field}", f"Falta {field_label}",
                f"El archivo no contiene el campo {field_label}.")
            continue
        mask = _missing_mask(frame[field])
        count = int(mask.sum())
        if count:
            add(f"vacio_{field}", f"Sin {field_label}",
                f"{count:,} registros necesitan {field_label}.",
                count, mask)

    if module in ("pedidos", "facturas"):
        if "_fecha" not in frame.columns:
            add("campo_fecha", "Falta fecha",
                "El archivo no contiene fechas para analizar el periodo.")
        else:
            mask = pd.to_datetime(frame["_fecha"], errors="coerce").isna()
            count = int(mask.sum())
            if count:
                add("fecha_invalida", "Fechas vacías o inválidas",
                    f"{count:,} registros tienen una fecha que no se puede analizar.",
                    count, mask)

    duplicate_mask = frame.duplicated(keep=False)
    duplicate_count = int(frame.duplicated().sum())
    if duplicate_count:
        add("duplicados", "Duplicados exactos",
            f"{duplicate_count:,} filas duplicadas adicionales. La descarga incluye todas las copias para compararlas.",
            duplicate_count, duplicate_mask)

    if "_valor" in frame.columns:
        mask = pd.to_numeric(frame["_valor"], errors="coerce") < 0
        count = int(mask.sum())
        if count:
            add("valor_negativo", "Valores negativos",
                f"{count:,} registros tienen un valor negativo.",
                count, mask)

    if stale:
        age = (f" hace {int(age_hours / 24)} días"
               if age_hours is not None else "")
        add("desactualizado", "Actualización pendiente",
            f"El archivo de {label} se cargó{age}. Revisa si existe una versión más reciente.")

    if not include_records or not row_issues:
        return alerts, pd.DataFrame()

    fields = [(field, title) for field, title in EXPORT_FIELDS[module]
              if field in frame.columns]
    indexes = sorted(row_issues)
    detail = frame.loc[indexes, [field for field, _ in fields]].copy()
    detail.rename(columns=dict(fields), inplace=True)
    detail.insert(0, "Registro", [index + 1 for index in indexes])
    detail.insert(0, "Novedades", ["; ".join(row_issues[index])
                                   for index in indexes])
    detail.insert(0, "Módulo", label)

    # Para duplicados exportar todas las copias, incluida la primera fila
    # de cada grupo, y conservar todas las columnas originales del archivo.
    if include_records and duplicate_count:
        duplicates = frame.loc[duplicate_mask].copy()
        keys = list(frame.columns)
        groups = duplicates.groupby(keys, dropna=False, sort=False)
        duplicates.insert(0, "Copia", groups.cumcount().to_numpy() + 1)
        duplicates.insert(0, "Grupo", groups.ngroup().to_numpy() + 1)
        duplicates.insert(0, "Registro", duplicates.index.to_numpy() + 1)
        duplicates.insert(0, "Novedad", "Duplicados exactos")
        duplicates.insert(0, "Módulo", label)
        # La hoja separada contiene únicamente las filas que explican el aviso.
        detail.attrs["duplicados"] = duplicates.reset_index(drop=True)
    return alerts, detail


def excel_safe(frame):
    """Evita que texto del archivo origen se interprete como fórmula."""
    result = frame.copy()
    for column in result.select_dtypes(include="object").columns:
        result[column] = result[column].map(
            lambda value: "'" + value
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
            else value
        )
    return result
