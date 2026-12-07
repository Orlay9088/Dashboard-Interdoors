from dash import html, dash_table
import dash_bootstrap_components as dbc
import pandas as pd

from pages.components import (
    section_title, kpi_card, fmt_p, fmt_pm,
    NAVY, BLUE, GREEN, AMBER, RED, GRAY, DARKGRAY,
)


def _missing_mask(series):
    if pd.api.types.is_datetime64_any_dtype(series):
        return series.isna()
    return series.isna() | series.astype(str).str.strip().isin(["", "nan", "None", "NaT"])


def _status(missing_pct, warning_pct=1.0):
    if missing_pct <= 0:
        return "OK"
    if missing_pct <= warning_pct:
        return "Revisar"
    return "Atencion"


def pagina_auditoria(data):
    rows = len(data)
    documents = data["_documento"].nunique() if "_documento" in data.columns else 0
    clients = data["_cliente"].nunique() if "_cliente" in data.columns else 0
    total_value = data["_valor"].sum() if "_valor" in data.columns else 0
    duplicate_rows = int(data.duplicated().sum())
    invalid_dates = int(data["_fecha"].isna().sum()) if "_fecha" in data.columns else rows
    negative_values = int((pd.to_numeric(data["_valor"], errors="coerce") < 0).sum()) if "_valor" in data.columns else 0

    required_fields = [
        ("_fecha", "Fecha"),
        ("_documento", "Documento"),
        ("_cliente", "Razon social"),
        ("_valor", "Valor"),
    ]
    optional_fields = [
        ("_vendedor", "Asesor"),
        ("_canal", "Canal"),
        ("_estado", "Estado"),
        ("_linea", "Linea"),
        ("_referencia", "Referencia"),
        ("_cantidad", "Cantidad"),
    ]

    field_rows = []
    for field, label in required_fields + optional_fields:
        if field not in data.columns:
            field_rows.append({
                "Campo": label, "Vacios": rows, "% vacio": "100.0%", "Estado": "Falta",
            })
            continue
        missing = int(_missing_mask(data[field]).sum())
        pct = missing / rows * 100 if rows else 0
        field_rows.append({
            "Campo": label,
            "Vacios": f"{missing:,}",
            "% vacio": f"{pct:.1f}%",
            "Estado": _status(pct),
        })

    checks = [
        ("Registros visibles", f"{rows:,}", "OK" if rows else "Atencion", "Filas que pasan los filtros actuales"),
        ("Documentos unicos", f"{documents:,}", "OK" if documents else "Atencion", "Pedidos o documentos identificados"),
        ("Clientes unicos", f"{clients:,}", "OK" if clients else "Atencion", "Razones sociales identificadas"),
        ("Valor total visible", fmt_p(total_value), "OK", "Suma del valor del conjunto filtrado"),
        ("Duplicados exactos", f"{duplicate_rows:,}", "OK" if duplicate_rows == 0 else "Revisar", "Filas completamente repetidas"),
        ("Fechas invalidas o vacias", f"{invalid_dates:,}", "OK" if invalid_dates == 0 else "Revisar", "No entran correctamente en analisis temporal"),
        ("Valores negativos", f"{negative_values:,}", "OK" if negative_values == 0 else "Revisar", "Requieren validacion contable"),
    ]

    check_data = [
        {"Control": name, "Resultado": result, "Estado": state, "Interpretacion": meaning}
        for name, result, state, meaning in checks
    ]

    if "_fecha" in data.columns and data["_fecha"].notna().any():
        min_date = pd.to_datetime(data["_fecha"], errors="coerce").min().strftime("%d/%m/%Y")
        max_date = pd.to_datetime(data["_fecha"], errors="coerce").max().strftime("%d/%m/%Y")
        period_text = f"{min_date} → {max_date}"
    else:
        period_text = "Sin fechas validas"

    return [
        section_title("Auditoria de datos", "Capa de validacion del conjunto visible"),
        html.Div([
            html.Strong("Esta vista no modifica datos. "),
            html.Span("Revisa la calidad de la informacion despues de aplicar los filtros actuales."),
        ], className="audit-intro"),
        dbc.Row([
            dbc.Col(kpi_card("Registros", f"{rows:,}", "con filtros actuales", color=BLUE), width=12, sm=6, lg=3),
            dbc.Col(kpi_card("Documentos", f"{documents:,}", "identificados", color=NAVY), width=12, sm=6, lg=3),
            dbc.Col(kpi_card("Valor visible", fmt_p(total_value), period_text, color=GREEN), width=12, sm=6, lg=3),
            dbc.Col(kpi_card("Duplicados", f"{duplicate_rows:,}", "filas exactas", color=RED if duplicate_rows else GRAY), width=12, sm=6, lg=3),
        ], className="mb-4 g-3"),
        html.Details([
            html.Summary("Controles de consistencia", className="audit-summary"),
            dash_table.DataTable(
                columns=[{"name": c, "id": c} for c in ["Control", "Resultado", "Estado", "Interpretacion"]],
                data=check_data,
                style_table={"overflowX": "auto"},
                style_cell={"textAlign": "left", "padding": "8px 10px", "fontSize": "0.76rem", "whiteSpace": "normal"},
                style_header={"fontWeight": "bold", "backgroundColor": DARKGRAY, "color": "white", "border": "none"},
                style_data_conditional=[
                    {"if": {"filter_query": "{Estado} = 'OK'", "column_id": "Estado"}, "color": GREEN, "fontWeight": "bold"},
                    {"if": {"filter_query": "{Estado} = 'Revisar'", "column_id": "Estado"}, "color": AMBER, "fontWeight": "bold"},
                    {"if": {"filter_query": "{Estado} = 'Atencion'", "column_id": "Estado"}, "color": RED, "fontWeight": "bold"},
                    {"if": {"filter_query": "{Estado} = 'Falta'", "column_id": "Estado"}, "color": RED, "fontWeight": "bold"},
                ],
                page_size=10,
            ),
        ], className="audit-panel", open=True),
        html.Details([
            html.Summary("Cobertura de campos", className="audit-summary"),
            dash_table.DataTable(
                columns=[{"name": c, "id": c} for c in ["Campo", "Vacios", "% vacio", "Estado"]],
                data=field_rows,
                style_table={"overflowX": "auto"},
                style_cell={"textAlign": "left", "padding": "8px 10px", "fontSize": "0.76rem"},
                style_header={"fontWeight": "bold", "backgroundColor": DARKGRAY, "color": "white", "border": "none"},
                style_data_conditional=[
                    {"if": {"filter_query": "{Estado} = 'OK'", "column_id": "Estado"}, "color": GREEN, "fontWeight": "bold"},
                    {"if": {"filter_query": "{Estado} != 'OK'", "column_id": "Estado"}, "color": RED, "fontWeight": "bold"},
                ],
                page_size=20,
            ),
        ], className="audit-panel"),
    ]
