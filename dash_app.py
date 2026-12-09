import base64
import gc
import json
import threading
import traceback
from datetime import datetime
from pathlib import Path
import sys
import time

import dash
from dash import dcc, html, Input, Output, State, callback, no_update
from dash.dependencies import ALL
import dash_bootstrap_components as dbc
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from config import CARPETA_ENTRADA
from pages.components import NAVY, BLUE, AMBER, GREEN, RED, GRAY, DARKGRAY, GOLD, apply_filters
from etl.detector import detectar_tipo
from etl.normalizer import normalizar
from etl.processor import procesar as procesar_etl

from firebase_config import try_load, try_save, get_metadata, load_local, clear_local_cache, load_from_firestore, save_local, save_upload_meta, get_last_files, get_upload_meta
from analysis import generar_analisis, generar_con_gemini, generar_con_opencode
from pages.pedidos import (
    pagina_home, pagina_resumen, pagina_participacion, pagina_pareto,
    pagina_ranking, pagina_embudo, pagina_heatmap, pagina_proyeccion, pagina_detalle,
)
from pages.facturas import (
    pagina_resumen_ventas, pagina_margenes, pagina_mix_producto, pagina_precio_promedio,
)
from pages.inventario import (
    pagina_resumen_stock, pagina_por_bodega, pagina_criticos,
)
from pages.auditoria import pagina_auditoria
from notifications import MODULE_LABELS, inspect_module, excel_safe

# ============================================================
# CACHE
# ============================================================
_data_cache = {}
_cache_timestamps = {}
_cache_lock = threading.Lock()
_busy_ops = set()
_busy_lock = threading.Lock()
_cloud_load_attempted = set()

def _load_cached(module):
    with _cache_lock:
        now = time.time()
        last_load = _cache_timestamps.get(module, 0)
        if (now - last_load) > (24 * 3600):
            _data_cache.pop(module, None)
        if module in _data_cache and _data_cache[module] is not None:
            return _data_cache[module]

    df, backend = try_load(module)
    if not df.empty:
        # Recalcula fechas y campos derivados al leer datos existentes.
        # Esto corrige archivos guardados antes de la normalización local.
        df = procesar_etl(df)
    if df.empty:
        with _cache_lock:
            already_attempted = module in _cloud_load_attempted
            if not already_attempted:
                _cloud_load_attempted.add(module)
        if not already_attempted:
            try:
                cloud_df = load_from_firestore(module)
                if cloud_df is not None and not cloud_df.empty:
                    # load_from_firestore ya persiste el parquet y su metadata real.
                    df = cloud_df
            except Exception:
                # La vista seguirá funcionando y mostrará el estado sin datos.
                df = pd.DataFrame()

    if not df.empty:
        with _cache_lock:
            _data_cache[module] = df
            _cache_timestamps[module] = time.time()
    return df

def _clear_cache(module=None):
    with _cache_lock:
        if module:
            _data_cache.pop(module, None)
            _cache_timestamps.pop(module, None)
            _cloud_load_attempted.discard(module)
        else:
            _data_cache.clear()
            _cache_timestamps.clear()
            _cloud_load_attempted.clear()


def _begin_op(name):
    """Marca una operacion como 'en curso'. Devuelve False si ya estaba activa."""
    with _busy_lock:
        if name in _busy_ops:
            return False
        _busy_ops.add(name)
        return True


def _end_op(name):
    with _busy_lock:
        _busy_ops.discard(name)


def _parse_filters(filters):
    import json
    if isinstance(filters, str):
        try:
            return json.loads(filters)
        except Exception:
            return {}
    return filters if isinstance(filters, dict) else {}

def _date_bounds(df):
    """Devuelve el rango ISO de fechas válido para un módulo."""
    if df is None or df.empty or "_fecha" not in df.columns:
        return None, None
    fechas = pd.to_datetime(df["_fecha"], errors="coerce", dayfirst=True).dropna()
    if fechas.empty:
        return None, None
    return fechas.min().date().isoformat(), fechas.max().date().isoformat()


def _format_ui_date(value):
    try:
        return pd.Timestamp(value).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return str(value)

def _apply_special_filters(data, module, page, pareto_canal, bodega_filter):
    import json
    if (module in ("pedidos", "facturas") and pareto_canal and pareto_canal != "TODOS"
            and "_canal" in data.columns
            and pareto_canal in data["_canal"].astype(str).unique()):
        data = data[data["_canal"] == pareto_canal]
    if module == "inventario" and bodega_filter and bodega_filter not in ([], "[]", None) and "_bodega" in data.columns:
        try:
            selected = json.loads(bodega_filter) if isinstance(bodega_filter, str) else bodega_filter
            if isinstance(selected, list) and selected:
                data = data[data["_bodega"].astype(str).isin([str(s) for s in selected])]
        except Exception:
            pass
    return data


def _build_filter_banner(filters, pareto_canal, bodega_filter):
    """Devuelve un banner visible con todos los filtros activos."""
    import json as _json
    active = []
    rango = filters.get("rango", [])
    if isinstance(rango, list) and len(rango) == 2 and rango[0] and rango[1]:
        active.append(("Periodo", f"{rango[0]} → {rango[1]}", "clear-filter-rango"))
    for key, label in (
        ("asesor", "Asesor"), ("estado", "Estado"),
        ("linea", "Linea"), ("sublinea", "Sublinea"),
    ):
        value = filters.get(key)
        if value and value != "Todos":
            active.append((label, str(value), f"clear-filter-{key}"))
    if pareto_canal and pareto_canal != "TODOS":
        active.append(("Canal", str(pareto_canal), "clear-filter-canal"))
    try:
        bodega_sel = _json.loads(bodega_filter) if isinstance(bodega_filter, str) else bodega_filter
    except Exception:
        bodega_sel = []
    if isinstance(bodega_sel, list) and bodega_sel:
        active.append(("Bodega", ", ".join(str(b) for b in bodega_sel), "clear-filter-bodega"))

    if not active:
        return None

    chips = []
    for label, value, btn_id in active:
        chips.append(html.Span([
            html.Span(f"{label}: ", style={"fontWeight": "bold", "color": NAVY}),
            html.Span(value, style={"color": BLUE}),
            html.Button("×", id={"type": "clear-filter", "name": btn_id.removeprefix("clear-filter-")}, className="filter-chip-remove",
                        style={
                            "background": "none", "border": "none", "cursor": "pointer",
                            "color": GRAY, "fontSize": "1rem", "fontWeight": "bold",
                            "padding": "0 6px", "marginLeft": "6px", "lineHeight": "1",
                        },
                        title=f"Quitar filtro de {label}",
                        **{"aria-label": f"Quitar filtro de {label}"}),
        ], style={
            "display": "inline-flex", "alignItems": "center",
            "background": "rgba(105, 133, 214, 0.10)", "border": f"1px solid {BLUE}",
            "borderRadius": "999px", "padding": "3px 6px 3px 12px",
            "marginRight": "8px", "fontSize": "0.78rem",
        }))

    return html.Div(
        [html.Span("Filtros activos:", style={"fontWeight": "700", "color": GRAY, "fontSize": "0.8rem", "marginRight": "4px"})] + chips,
        className="active-filter-banner",
        role="status",
        **{"aria-live": "polite"},
        style={
            "display": "flex", "flexWrap": "wrap", "alignItems": "center",
            "gap": "4px", "marginBottom": "12px", "padding": "8px 12px",
            "background": "rgba(105, 133, 214, 0.08)", "border": f"1px solid {BLUE}",
            "borderRadius": "10px",
        },
    )


def _status_alert(children, title=None, color="yellow", variant=None,
                  withCloseButton=False, className=None):
    """Aviso compatible con los componentes Bootstrap del panel."""
    body = [html.Strong(title, className="d-block mb-1")] if title else []
    body.extend(children if isinstance(children, list) else [children])
    return dbc.Alert(
        body,
        color={"yellow": "warning", "red": "danger", "green": "success"}.get(color, color),
        dismissable=withCloseButton,
        className=className,
    )


# ============================================================
# APP SETUP
# ============================================================
app = dash.Dash(
    __name__,
    external_stylesheets=[dbc.themes.BOOTSTRAP],
    title="Dashboard Interdoors",
    suppress_callback_exceptions=True,
)
server = app.server


@server.route("/health")
def health_check():
    return {"status": "ok", "service": "Dashboard Interdoors"}, 200


MAX_UPLOAD_ROWS = 50_000


MODULES = {
    "pedidos": {"label": "PEDIDOS", "color": BLUE, "pages": {
        "home": "Home",
        "resumen": "Resumen", "participacion": "Participacion",
        "pareto": "Pareto", "ranking": "Ranking", "embudo": "Embudo",
        "heatmap": "Heatmap", "proyeccion": "Proyeccion", "detalle": "Detalle",
    }},
    "facturas": {"label": "FACTURACION", "color": GREEN, "pages": {
        "resumen_ventas": "Resumen", "margenes": "Margenes",
        "mix_producto": "Mix Producto", "precio_promedio": "Precio Prom.",
    }},
    "inventario": {"label": "INVENTARIO", "color": AMBER, "pages": {
        "resumen_stock": "Resumen", "por_bodega": "Por Bodega",
        "criticos": "Criticos",
    }},
}

SIDEBAR_STYLE = {
    "position": "fixed", "top": 0, "left": 0, "bottom": 0,
    "width": "260px", "padding": "1rem", "backgroundColor": DARKGRAY,
    "color": "white", "overflowY": "auto", "zIndex": 1000,
    "transition": "transform 0.3s ease",
}
CONTENT_STYLE = {"marginLeft": "260px", "padding": "1.5rem", "background": "#F5F5F0", "minHeight": "100vh"}


# ============================================================
# LAYOUT
# ============================================================
def build_sidebar():
    children = [
        html.Div([
            html.Div("INTERDOORS", style={
                "fontSize": "1.3rem", "fontWeight": "bold", "color": "white",
                "letterSpacing": "2px", "textAlign": "center",
            }),
            html.Div("Creando Hogares", style={
                "fontSize": "0.65rem", "color": GOLD, "textAlign": "center",
                "fontStyle": "italic", "letterSpacing": "1px", "marginBottom": "10px",
            }),
            html.Div(style={
                "height": "2px", "background": f"linear-gradient(90deg, transparent, {GOLD}, transparent)",
                "marginBottom": "16px",
            }),
        ]),
    ]

    # Module cards
    for key, mod in MODULES.items():
        children.append(dbc.Button(
            [
                html.Div([
                    html.Span(f"  {mod['label']}",
                              id=f"mod-text-{key}",
                              style={"fontSize": "0.95rem", "fontWeight": "bold", "color": "#94a3b8"}),
                ]),
                html.Div([
                    html.Span(id=f"mod-dot-{key}", style={"fontSize": "0.65rem", "marginRight": "6px"}),
                    html.Span(id=f"mod-badge-{key}",
                              style={"fontSize": "0.7rem", "color": "#94a3b8"}),
                ], style={"display": "flex", "alignItems": "center", "marginTop": "3px"}),
            ],
            id=f"mod-{key}",
            className="w-100 text-start",
            style={
                "backgroundColor": "rgba(255,255,255,0.03)",
                "border": "1px solid rgba(255,255,255,0.06)",
                "borderLeft": "4px solid rgba(255,255,255,0.2)",
                "borderRadius": "8px",
                "padding": "12px 14px",
                "marginBottom": "10px",
                "transition": "background-color 180ms ease, border-color 180ms ease, opacity 180ms ease",
                "opacity": "0.6",
            },
        ))

    children.append(html.Hr(style={"borderColor": "rgba(255,255,255,0.15)"}))

    # Upload section - conditional per module
    children.append(html.Div([
        html.H6(id="upload-module-title", className="text-uppercase small fw-semibold mb-2",
                style={"color": "#94a3b8"}),
        dcc.Upload(
            id="upload-data",
            children=html.Div(["Arrastra o ", html.Span("selecciona .xlsx",
                style={"color": "#93c5fd", "textDecoration": "underline", "cursor": "pointer"})]),
            className="border border-2 border-dashed rounded-3 p-3 text-center small mb-2",
            style={"cursor": "pointer", "borderColor": "rgba(255,255,255,0.3)", "color": "white",
                   "width": "100%", "minHeight": "50px", "display": "flex",
                   "alignItems": "center", "justifyContent": "center"},
            multiple=False,
            accept=".xlsx,.xls",
        ),
        html.Div(id="file-name", className="small mb-1", style={"color": "#93c5fd"}),
        dcc.Loading(
            id="loading-process",
            type="default",
            children=html.Div([
                dbc.Button("Procesar archivo", id="btn-process", color="primary", size="sm", className="w-100 mb-1"),
                html.Div(id="upload-status", style={"fontSize": "0.8rem", "minHeight": "2rem"}),
            ])
        ),
        html.Div(id="mod-last-file", className="small mb-1", style={"color": "#64748b", "minHeight": "1rem"}),
    ], id="upload-section")),

    children.append(html.Hr(style={"borderColor": "rgba(255,255,255,0.15)"}))

    # Action buttons - compact layout
    children.extend([
    dbc.Button("Limpiar datos", id="clear-data", color="danger", size="sm", className="w-100 mb-1"),
    html.Div(id="clear-status", style={"fontSize": "0.75rem", "minHeight": "1.2rem"}),
    html.Hr(style={"borderColor": "rgba(255,255,255,0.15)"}),
    html.H6("Nube", className="text-uppercase small fw-semibold mb-2", style={"color": "#94a3b8"}),
    dbc.Button("Guardar en la nube", id="btn-save-cloud", color="warning", size="sm", className="w-100 mb-1", style={"fontSize": "0.75rem"}),
    dbc.Button("Cargar desde la nube", id="btn-load-cloud", color="info", size="sm", className="w-100 mb-1", style={"fontSize": "0.75rem"}),
    html.Div(id="cloud-status", style={"fontSize": "0.72rem", "minHeight": "1rem", "color": "#94a3b8"}),
    html.Hr(style={"borderColor": "rgba(255,255,255,0.15)"}),

    html.H6("IA Analisis", className="text-uppercase small fw-semibold mb-2", style={"color": "#94a3b8"}),
    dcc.Dropdown(
        id="ai-model-select",
        options=[
            {"label": "OpenCode AI", "value": "opencode"},
            {"label": "Gemini (Google)", "value": "gemini"},
            {"label": "Sin IA (analisis local)", "value": "local"},
        ],
        value="local",
        clearable=False,
        className="mb-2",
        style={"fontSize": "0.8rem"},
    ),
    dbc.Input(id="api-key-input", type="password", placeholder="API Key", size="sm", className="mb-1",
              style={"fontSize": "0.8rem"}),
    dbc.Button("Verificar", id="btn-verify-api", color="success", size="sm", className="w-100 mb-1"),
    html.Div(id="api-status", style={"fontSize": "0.75rem", "color": "#94a3b8", "minHeight": "1.2rem"}),
    dcc.Store(id="store-api-key", data=""),
    dcc.Store(id="store-ai-model", data="local"),
    html.Hr(style={"borderColor": "rgba(255,255,255,0.15)"}),
    html.Div(id="sidebar-info", className="small", style={"color": "#94a3b8"}),
])
    tools_panel = html.Details([
        html.Summary([
            html.Span("Archivos y herramientas"),
            html.Span("Abrir", className="sidebar-tools-hint"),
        ], className="sidebar-tools-summary"),
        html.Div(children[4:-1], className="sidebar-tools-body"),
    ], className="sidebar-tools")
    return html.Div(children[:4] + [children[-1], tools_panel],
                    id="sidebar", style=SIDEBAR_STYLE)


def _notification_bell(scope, label):
    """Campana persistente; cada módulo conserva su propio panel."""
    return html.Details([
        html.Summary([
            html.Span([
                html.Img(src="/assets/bell.svg", alt="", className="notification-icon"),
                html.Span("0", id=f"notification-count-{scope}",
                          className="notification-count"),
            ], className="notification-icon-wrap"),
            html.Span(label, className="notification-bell-label"),
        ], className="notification-trigger",
           **{"aria-label": "Novedades generales" if scope == "all" else f"Novedades de {label}"}),
        html.Div([
            html.Div([
                html.H5("Novedades generales" if scope == "all" else f"Novedades de {label}",
                        className="notification-panel-title"),
                html.P("Hallazgos del archivo completo, independientes de los filtros.",
                       className="notification-panel-help"),
            ], className="notification-panel-header"),
            html.Div(id=f"notification-list-{scope}",
                     children=html.P("Revisando datos…", className="notification-empty")),
            html.Button("Descargar novedades (.xlsx)",
                        id=f"notification-download-{scope}",
                        className="notification-download", disabled=True),
        ], className="notification-panel"),
    ], id=f"notifications-{scope}", className="notification-bell", open=False)


app.layout = html.Div([
    dcc.Store(id="store-module", data="pedidos"),
    dcc.Store(id="store-page", data="resumen"),
    dcc.Store(id="store-filters", data="{}"),
    dcc.Store(id="store-refresh", data=0),
    dcc.Store(id="store-clear", data=0),
    dcc.Store(id="store-filter-refresh", data=0),
    dcc.Store(id="store-tipo", data="pedidos"),
    dcc.Store(id="store-pareto-canal", data="TODOS"),
    dcc.Store(id="store-facturas-rango", data=[]),
    dcc.Store(id="store-bodega-filter", data="[]"),
    dcc.Store(id="store-clear-confirm", data=False),
    dcc.Download(id="download-asesor"),
    dcc.Download(id="download-notifications"),
    dcc.ConfirmDialog(
        id="confirm-clear",
        message="Esto limpiará todos los datos locales y la nube.\n\n¿Continuar?",
        displayed=False,
    ),
    dcc.Interval(id="stale-interval", interval=60 * 60 * 1000, n_intervals=0),
    build_sidebar(),
    html.Div([
        html.Button("☰", id="sidebar-toggle", **{"aria-label": "Abrir menú de módulos"},
            style={
                "display": "none", "position": "fixed", "top": "10px", "left": "10px",
                "zIndex": 1100, "background": DARKGRAY, "color": "white", "border": "none",
                "fontSize": "1.5rem", "width": "40px", "height": "40px", "borderRadius": "8px",
                "cursor": "pointer",
            }
        ),
        html.Div([
            html.Div([
                html.Div([
                    html.Div(id="app-view-context", children="Pedidos", className="app-header-context"),
                    html.H1(id="app-view-title", children="Resumen", className="app-view-title"),
                    html.Div("Explora los datos con los filtros de la vista.", className="app-header-meta"),
                ], className="app-header-main"),
                html.Div([
                    html.Div([
                        html.Span("INTERDOORS", className="app-header-brand"),
                        html.Span("Creando Hogares", className="app-header-slogan"),
                    ], className="app-header-brand-wrap"),
                    html.Div(id="notification-toolbar", className="notification-toolbar"),
                ], className="app-header-right"),
            ], id="app-header", className="app-header"),
            html.Div(id="nav-bar"),
            html.Details(id="filter-bar", className="filter-toolbar filter-drawer",
                         open=False, role="region",
                         **{"aria-label": "Filtros de análisis"}, children=[
                html.Summary([
                    html.Span([
                        html.Span("Filtros de análisis", className="filter-drawer-title", id="filter-drawer-title"),
                        html.Span("Periodo, canal y asesor", className="filter-drawer-description"),
                    ], className="filter-drawer-heading"),
                    html.Div(id="filter-count", className="filter-count",
                             **{"aria-live": "polite", "aria-atomic": "true"}),
                    html.Span("Abrir", className="filter-drawer-open-label"),
                    html.Span("Ocultar", className="filter-drawer-close-label"),
                ], className="filter-drawer-summary"),
                html.Div([
                    html.Div([
                        html.Div(id="filter-toolbar-title", className="filter-toolbar-title"),
                        html.Div([
                            dbc.Button("Aplicar filtros", id="btn-apply-global-filters",
                                       color="primary", size="sm", className="filter-action-primary"),
                            dbc.Button("Limpiar filtros", id="btn-reset-global-filters",
                                       color="light", size="sm", className="filter-action-secondary"),
                        ], className="filter-toolbar-actions"),
                    ], className="filter-toolbar-header"),
                html.Div(id="filter-action-status", className="filter-action-status",
                         role="status", **{"aria-live": "polite"}),
                html.Div([
                    html.Div(id="canal-bar"),
                    html.Div(id="resumen-filter-bar"),
                    html.Div([
                        html.Div([
                            html.Div("1 · Periodo de análisis", className="period-filter-title"),
                            html.Div("Filtra pedidos y facturación sin perder el contexto.", className="period-filter-help"),
                        ], className="period-filter-copy"),
                        html.Div([
                            html.Button("Últimos 7 días", id="period-preset-7d", className="period-preset",
                                        title="Usar los últimos 7 días con datos"),
                            html.Button("Este mes", id="period-preset-month", className="period-preset",
                                        title="Usar el mes de la última fecha disponible"),
                            html.Button("Este año", id="period-preset-year", className="period-preset",
                                        title="Usar el año de la última fecha disponible"),
                            html.Button("Todo el periodo", id="period-preset-all", className="period-preset",
                                        title="Mostrar todo el periodo disponible"),
                        ], className="period-presets", role="group", **{"aria-label": "Atajos de periodo"}),
                        html.Div([
                            html.Div([
                                html.Label("Desde", htmlFor="global-date-range", className="filter-label"),
                                dcc.DatePickerRange(
                                    id="global-date-range",
                                    display_format="DD/MM/YYYY",
                                    start_date_placeholder_text="Fecha inicial…",
                                    end_date_placeholder_text="Fecha final…",
                                    clearable=True,
                                    minimum_nights=0,
                                ),
                            ], className="period-input-wrap"),
                            dbc.Button("Limpiar periodo", id="btn-clear-period", color="light",
                                       size="sm", className="period-clear"),
                        ], className="period-control-row"),
                        html.Div(id="period-range-status", className="period-range-status",
                                 role="status", **{"aria-live": "polite"}),
                    ], id="global-date-group", className="filter-group period-filter", style={"display": "none"}),
                    html.Div([
                        html.Label("2 · Asesor responsable", htmlFor="global-filter-asesor", className="filter-label"),
                        dcc.Dropdown(
                            id="global-filter-asesor",
                            options=[{"label": "Todos", "value": "Todos"}],
                            value="Todos",
                            clearable=False,
                            className="advanced-filter-dropdown",
                        ),
                    ], id="primary-filter-asesor", className="filter-group primary-filter-control"),
                    html.Div(id="primary-filter-bodega", children=html.Div(id="bodega-bar"),
                             className="filter-group primary-filter-control"),
                ], className="filter-primary-row"),
                html.Details([
                    html.Summary(id="filter-advanced-title", className="filter-advanced-summary"),
                    html.Div([
                        html.Div([
                            html.Label("Estado del registro", htmlFor="global-filter-estado", className="advanced-filter-label"),
                            dcc.Dropdown(id="global-filter-estado",
                                         options=[{"label": "Todos", "value": "Todos"}],
                                         value="Todos", clearable=False,
                                         className="advanced-filter-dropdown"),
                        ], className="advanced-filter-control"),
                        html.Div([
                            html.Label("Línea de producto", htmlFor="global-filter-linea", className="advanced-filter-label"),
                            dcc.Dropdown(id="global-filter-linea",
                                         options=[{"label": "Todos", "value": "Todos"}],
                                         value="Todos", clearable=False,
                                         className="advanced-filter-dropdown"),
                        ], className="advanced-filter-control"),
                        html.Div([
                            html.Label("Sublínea de producto", htmlFor="global-filter-sublinea", className="advanced-filter-label"),
                            dcc.Dropdown(id="global-filter-sublinea",
                                         options=[{"label": "Todos", "value": "Todos"}],
                                         value="Todos", clearable=False,
                                         className="advanced-filter-dropdown"),
                        ], className="advanced-filter-control"),
                    ], className="advanced-filter-grid"),
                ], className="filter-details"),
                ], className="filter-drawer-body"),
            ]),
            dcc.Loading(
                html.Div(id="page-content"),
                type="circle", color=BLUE,
                delay_show=120,
                delay_hide=80,
                overlay_style={
                    "visibility": "visible",
                    "backgroundColor": "rgba(245, 245, 240, 0.94)",
                    "opacity": "0.98",
                },
            ),
        ]),
        html.Hr(style={"margin": "16px 0"}),
        html.Div([
            html.Button("   Analizar con IA   ",
                id="btn-single-analysis",
                disabled=False,
                style={
                    "backgroundColor": GOLD, "color": DARKGRAY, "border": f"1px solid {GOLD}",
                    "fontSize": "0.85rem", "padding": "8px 24px", "borderRadius": "6px",
                    "cursor": "pointer", "fontWeight": "bold",
                }
            ),
        ], style={"textAlign": "center", "marginBottom": "12px"}),
        dcc.Loading(
            html.Div(id="analisis-result", style={"padding": "12px", "backgroundColor": "#F5F5F0",
                "borderRadius": "8px", "border": "1px solid #e5e7eb", "minHeight": "50px"}),
            type="default", color=GOLD,
        ),
    ], style=CONTENT_STYLE, className="content-area"),
])

# ===== NAV BAR CALLBACK =====
@callback(
    Output("nav-bar", "children"),
    Output("app-view-context", "children"),
    Output("app-view-title", "children"),
    Output("notification-toolbar", "children"),
    Output("filter-bar", "className"),
    Output("filter-drawer-title", "children"),
    Output("filter-toolbar-title", "children"),
    Output("filter-advanced-title", "children"),
    Input("store-module", "data"),
    Input("store-page", "data"),
)
def render_nav_bar(module, page):
    module = str(module).strip().lower()
    if module not in MODULES:
        module = list(MODULES.keys())[0]
    page = str(page or "").strip().lower()
    mod_info = MODULES[module]
    if page not in mod_info["pages"]:
        page = list(mod_info["pages"].keys())[0]
    buttons = []
    for pk, plabel in mod_info["pages"].items():
        active = pk == page
        buttons.append(html.Button(
            plabel,
            id={"type": "nav-btn", "page": pk},
            className="nav-btn" + (" active" if active else ""),
            **{"aria-current": "page" if active else None},
        ))
    module_label = ("Todos los módulos" if page == "home" else
                    {"pedidos": "Pedidos", "facturas": "Facturación",
                     "inventario": "Inventario"}[module])
    page_label = mod_info["pages"][page]
    return (
        html.Nav(buttons, className="page-tabs", **{"aria-label": "Vistas del módulo"}),
        module_label,
        page_label,
        [
            _notification_bell("all", "General"),
            _notification_bell(module, MODULE_LABELS[module]),
        ],
        f"filter-toolbar filter-drawer module-filters-{module}",
        f"Filtros de {MODULE_LABELS[module]}",
        f"Configura primero los criterios clave de {MODULE_LABELS[module]}.",
        f"Filtros complementarios de {MODULE_LABELS[module]}",
    )

def _get_notification_reports(include_records=False):
    """Usa la misma fuente para las campanas y sus archivos Excel."""
    from firebase_config import get_upload_age_hours, is_data_stale

    reports = {}
    for module in MODULES:
        try:
            data = _load_cached(module)
            meta = get_upload_meta(module)
            alerts, records = inspect_module(
                module, data, meta,
                stale=is_data_stale(module),
                age_hours=get_upload_age_hours(module),
                include_records=include_records,
            )
        except Exception:
            alerts = [{
                "module": module,
                "module_label": MODULE_LABELS[module],
                "code": "error_revision",
                "title": "No se pudo revisar el módulo",
                "detail": "Vuelve a consultar los datos o revisa el archivo origen.",
                "count": None,
                "file": "Sin archivo identificado",
                "updated": "Sin fecha de carga",
            }]
            records = pd.DataFrame()
        reports[module] = (alerts, records)
    return reports


def _notification_items(alerts, show_module=False):
    if not alerts:
        return html.P("Sin novedades detectadas.", className="notification-empty")
    return html.Ul([
        html.Li([
            html.Div([
                html.Strong(alert["title"]),
                html.Span(alert["module_label"], className="notification-module-tag")
                if show_module else None,
            ], className="notification-item-heading"),
            html.P(alert["detail"], className="notification-item-detail"),
            html.Small(f"Origen: {alert['file']}", className="notification-item-source"),
        ], className="notification-item")
        for alert in alerts
    ], className="notification-list")


@callback(
    Output("notification-count-all", "children"),
    Output("notification-count-pedidos", "children"),
    Output("notification-count-facturas", "children"),
    Output("notification-count-inventario", "children"),
    Output("notification-list-all", "children"),
    Output("notification-list-pedidos", "children"),
    Output("notification-list-facturas", "children"),
    Output("notification-list-inventario", "children"),
    Output("notification-download-all", "disabled"),
    Output("notification-download-pedidos", "disabled"),
    Output("notification-download-facturas", "disabled"),
    Output("notification-download-inventario", "disabled"),
    Input("store-refresh", "data"),
    Input("store-clear", "data"),
    Input("stale-interval", "n_intervals"),
)
def render_notifications(_refresh, _clear, _interval):
    reports = _get_notification_reports()
    scopes = ["all", "pedidos", "facturas", "inventario"]
    all_alerts = [alert for module in MODULES
                  for alert in reports[module][0]]
    alerts_by_scope = {"all": all_alerts}
    alerts_by_scope.update({
        module: reports[module][0] for module in MODULES
    })
    counts = [str(len(alerts_by_scope[scope])) for scope in scopes]
    contents = [_notification_items(alerts_by_scope[scope], scope == "all")
                for scope in scopes]
    disabled = [not alerts_by_scope[scope] for scope in scopes]
    return (*counts, *contents, *disabled)


@callback(
    Output("download-notifications", "data"),
    Input("notification-download-all", "n_clicks_timestamp"),
    Input("notification-download-pedidos", "n_clicks_timestamp"),
    Input("notification-download-facturas", "n_clicks_timestamp"),
    Input("notification-download-inventario", "n_clicks_timestamp"),
    prevent_initial_call=True,
)
def download_notifications(*_timestamps):
    triggered = dash.ctx.triggered_id
    clicked_value = dash.ctx.triggered[0].get("value") if dash.ctx.triggered else None
    scopes = {
        "notification-download-all": list(MODULES),
        "notification-download-pedidos": ["pedidos"],
        "notification-download-facturas": ["facturas"],
        "notification-download-inventario": ["inventario"],
    }
    if (triggered not in scopes
            or not isinstance(clicked_value, (int, float))
            or clicked_value <= 0):
        return no_update

    from zoneinfo import ZoneInfo
    reports = _get_notification_reports(include_records=True)
    selected = scopes[triggered]
    now = datetime.now(ZoneInfo("America/Bogota"))
    summary_rows = []
    for module in selected:
        for alert in reports[module][0]:
            summary_rows.append({
                "Módulo": alert["module_label"],
                "Novedad": alert["title"],
                "Registros afectados": alert["count"],
                "Detalle": alert["detail"],
                "Archivo origen": alert["file"],
                "Última carga": alert["updated"],
                "Fecha del reporte": now.strftime("%d/%m/%Y %H:%M"),
            })
    if not summary_rows:
        return no_update
    summary = pd.DataFrame(summary_rows)

    def write_xlsx(buffer):
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            excel_safe(summary).to_excel(writer, sheet_name="Novedades", index=False)
            for module in selected:
                detail = reports[module][1]
                if not detail.empty:
                    duplicates = detail.attrs.get("duplicados")
                    excel_safe(detail).to_excel(
                        writer, sheet_name=MODULE_LABELS[module][:24], index=False
                    )
                    if duplicates is not None and not duplicates.empty:
                        excel_safe(duplicates).to_excel(
                            writer, sheet_name=f"{MODULE_LABELS[module][:21]} duplicados",
                            index=False
                        )

    scope_name = "general" if len(selected) > 1 else selected[0]
    filename = f"novedades_{scope_name}_{now:%Y%m%d}.xlsx"
    return dcc.send_bytes(write_xlsx, filename)


# ===== CANAL FILTER CALLBACK (PEDIDOS + FACTURAS) =====
@callback(
    Output("canal-bar", "children"),
    Input("store-module", "data"),
    Input("store-page", "data"),
    Input("store-pareto-canal", "data"),
    Input("store-refresh", "data"),
)
def render_canal_bar(module, page, pareto_canal, _refresh):
    module = str(module).strip().lower()
    page = str(page).strip().lower()
    if module not in ("pedidos", "facturas"):
        return None
    df = _load_cached(str(module).strip().lower())
    if df.empty:
        return None
    canales = ["TODOS"] + sorted(df["_canal"].dropna().unique().tolist()) if "_canal" in df.columns else ["TODOS"]
    buttons = []
    for c in canales:
        active = c == pareto_canal
        buttons.append(html.Button(c,
            id={"type": "canal-btn", "name": c},
            className="filter-btn" + (" active" if active else ""),
        ))
    return html.Div([
        html.Span("2 · Canal", className="filter-label"),
        html.Span(buttons, className="filter-buttons"),
    ])


@callback(
    Output("global-date-group", "style"),
    Output("global-date-range", "min_date_allowed"),
    Output("global-date-range", "max_date_allowed"),
    Output("global-date-range", "start_date"),
    Output("global-date-range", "end_date"),
    Output("period-range-status", "children"),
    Input("store-module", "data"),
    Input("store-refresh", "data"),
    Input("store-clear", "data"),
    Input("store-filter-refresh", "data"),
    Input("period-preset-7d", "n_clicks"),
    Input("period-preset-month", "n_clicks"),
    Input("period-preset-year", "n_clicks"),
    Input("period-preset-all", "n_clicks"),
    State("store-filters", "data"),
)
def sync_global_dates(module, _refresh, _clear, _filter_refresh,
                      _preset_7d, _preset_month, _preset_year, _preset_all, filters_json):
    hidden = ({"display": "none"}, None, None, None, None, "")
    module = str(module).strip().lower()
    if module not in {"pedidos", "facturas"}:
        return hidden

    df = _load_cached(module)
    min_date, max_date = _date_bounds(df)
    if not min_date or not max_date:
        return hidden

    filters = _parse_filters(filters_json)
    rango = filters.get("rango", [])
    start_date = rango[0] if isinstance(rango, list) and len(rango) == 2 and rango[0] else min_date
    end_date = rango[1] if isinstance(rango, list) and len(rango) == 2 and rango[1] else max_date

    preset = dash.ctx.triggered_id
    if preset in {"period-preset-7d", "period-preset-month", "period-preset-year", "period-preset-all"}:
        end_ts = pd.Timestamp(max_date)
        if preset == "period-preset-7d":
            start_ts = end_ts - pd.Timedelta(days=6)
        elif preset == "period-preset-month":
            start_ts = end_ts.replace(day=1)
        elif preset == "period-preset-year":
            start_ts = end_ts.replace(month=1, day=1)
        else:
            start_ts = pd.Timestamp(min_date)
        start_date = max(start_ts.date().isoformat(), min_date)
        end_date = max_date

    try:
        start_date = pd.Timestamp(start_date).date().isoformat()
        end_date = pd.Timestamp(end_date).date().isoformat()
        if pd.Timestamp(start_date) > pd.Timestamp(end_date):
            start_date, end_date = min_date, max_date
    except (TypeError, ValueError):
        start_date, end_date = min_date, max_date

    status = (
        f"Datos disponibles: {_format_ui_date(min_date)} — {_format_ui_date(max_date)}"
        f" · Seleccionado: {_format_ui_date(start_date)} — {_format_ui_date(end_date)}"
    )
    return {"display": "flex"}, min_date, max_date, start_date, end_date, status

@callback(
    Output("store-filters", "data", allow_duplicate=True),
    Output("store-facturas-rango", "data", allow_duplicate=True),
    Output("store-filter-refresh", "data", allow_duplicate=True),
    Input("global-date-range", "start_date"),
    Input("global-date-range", "end_date"),
    Input("btn-clear-period", "n_clicks"),
    State("store-filters", "data"),
    State("store-filter-refresh", "data"),
    State("store-module", "data"),
    prevent_initial_call=True,
)
def update_global_dates(start_date, end_date, _clear_clicks, current_json, refresh_count, module):
    filters = _parse_filters(current_json)
    filters = dict(filters)
    next_refresh = (refresh_count or 0) + 1

    if dash.ctx.triggered_id == "btn-clear-period" or (start_date is None and end_date is None):
        filters.pop("rango", None)
        return json.dumps(filters), [], next_refresh

    if not (start_date and end_date):
        return no_update, no_update, no_update

    try:
        start_iso = pd.Timestamp(start_date).date().isoformat()
        end_iso = pd.Timestamp(end_date).date().isoformat()
        if pd.Timestamp(start_iso) > pd.Timestamp(end_iso):
            return no_update, no_update, no_update
    except (TypeError, ValueError):
        return no_update, no_update, no_update

    # El rango completo representa "sin filtro". Esto evita que, tras limpiar,
    # la sincronización de fechas vuelva a guardar el periodo completo como activo.
    module = str(module or "").strip().lower()
    if module in {"pedidos", "facturas"}:
        min_date, max_date = _date_bounds(_load_cached(module))
        if min_date and max_date and start_iso == min_date and end_iso == max_date:
            filters.pop("rango", None)
            return json.dumps(filters), [], next_refresh

    filters["rango"] = [start_iso, end_iso]
    return json.dumps(filters), [start_iso, end_iso], next_refresh



# ===== BODEGA BAR CALLBACK (Inventario) =====
@callback(
    Output("bodega-bar", "children"),
    Input("store-module", "data"),
    Input("store-refresh", "data"),
    Input("store-filter-refresh", "data"),
    State("store-bodega-filter", "data"),
)
def render_bodega_bar(module, _refresh, _filter_refresh, bodega_filter):
    if str(module).strip().lower() != "inventario":
        return None
    df = _load_cached("inventario")
    if df.empty or "_bodega" not in df.columns:
        return None
    bodega_options = [{"label": f"Bodega {str(b)}", "value": str(b)}
                      for b in sorted(df["_bodega"].dropna().unique())]
    import json
    current_sel = json.loads(bodega_filter) if isinstance(bodega_filter, str) else bodega_filter
    if not isinstance(current_sel, list):
        current_sel = []
    return html.Div([
        html.Label("1 · Bodega principal", htmlFor="bodega-dropdown", className="filter-label"),
        dcc.Dropdown(
            id="bodega-dropdown",
            options=bodega_options,
            value=current_sel,
            multi=True,
            placeholder="Todas las bodegas",
            className="filter-dropdown",
            clearable=True,
        ),
    ], className="filter-group")

# ===== BODEGA FILTER CALLBACK =====
@callback(
    Output("store-bodega-filter", "data"),
    Input("bodega-dropdown", "value"),
)
def select_bodega(selected):
    import json
    if not selected or len(selected) == 0:
        return "[]"
    return json.dumps(selected)


# ===== FILTROS AVANZADOS UNIFICADOS =====
@callback(
    Output("global-filter-asesor", "options"),
    Output("global-filter-asesor", "value"),
    Output("global-filter-estado", "options"),
    Output("global-filter-estado", "value"),
    Output("global-filter-linea", "options"),
    Output("global-filter-linea", "value"),
    Output("global-filter-sublinea", "options"),
    Output("global-filter-sublinea", "value"),
    Input("store-module", "data"),
    Input("store-refresh", "data"),
    Input("store-filters", "data"),
)
def render_advanced_filter_options(module, _refresh, filters_json):
    module = str(module).strip().lower()
    df = _load_cached(module)
    filters = _parse_filters(filters_json)

    def options_for(field):
        if df.empty or field not in df.columns:
            return [{"label": "Todos", "value": "Todos"}]
        values = sorted({str(v).strip() for v in df[field].dropna() if str(v).strip()})
        return [{"label": "Todos", "value": "Todos"}] + [
            {"label": value, "value": value} for value in values
        ]

    def current_for(key, options):
        value = filters.get(key, "Todos")
        valid = {item["value"] for item in options}
        return value if value in valid else "Todos"

    opts_asesor = options_for("_vendedor")
    opts_estado = options_for("_estado")
    opts_linea = options_for("_linea")
    opts_sublinea = options_for("_sublinea")
    return (
        opts_asesor, current_for("asesor", opts_asesor),
        opts_estado, current_for("estado", opts_estado),
        opts_linea, current_for("linea", opts_linea),
        opts_sublinea, current_for("sublinea", opts_sublinea),
    )


@callback(
    Output("store-filters", "data", allow_duplicate=True),
    Output("store-pareto-canal", "data", allow_duplicate=True),
    Output("store-facturas-rango", "data", allow_duplicate=True),
    Output("store-bodega-filter", "data", allow_duplicate=True),
    Output("store-filter-refresh", "data", allow_duplicate=True),
    Output("filter-action-status", "children"),
    Input("btn-apply-global-filters", "n_clicks"),
    Input("btn-reset-global-filters", "n_clicks"),
    State("global-filter-asesor", "value"),
    State("global-filter-estado", "value"),
    State("global-filter-linea", "value"),
    State("global-filter-sublinea", "value"),
    State("store-filters", "data"),
    State("store-filter-refresh", "data"),
    State("store-module", "data"),
    prevent_initial_call=True,
)
def handle_global_filter_actions(_apply_clicks, _reset_clicks, asesor, estado,
                                 linea, sublinea, filters_json, refresh_count, module):
    triggered = dash.ctx.triggered_id
    next_refresh = (refresh_count or 0) + 1
    if triggered == "btn-reset-global-filters":
        return (
            json.dumps({}), "TODOS", [], "[]", next_refresh,
            f"Filtros limpiados. Mostrando todos los datos de {MODULE_LABELS.get(module, 'este módulo')}.",
        )
    if triggered != "btn-apply-global-filters":
        return (no_update,) * 6

    filters = dict(_parse_filters(filters_json))
    for key, value in (
        ("asesor", asesor), ("estado", estado),
        ("linea", linea), ("sublinea", sublinea),
    ):
        if value and value != "Todos":
            filters[key] = value
        else:
            filters.pop(key, None)
    return (
        json.dumps(filters), no_update, no_update, no_update, next_refresh,
        f"Filtros aplicados a {MODULE_LABELS.get(module, 'este módulo')}.",
    )


@callback(
    Output("filter-count", "children"),
    Input("store-filters", "data"),
    Input("store-pareto-canal", "data"),
    Input("store-facturas-rango", "data"),
    Input("store-bodega-filter", "data"),
    Input("store-module", "data"),
)
def render_filter_count(filters_json, pareto_canal, facturas_range, bodega_filter, module):
    filters = _parse_filters(filters_json)
    module = str(module or "").strip().lower()
    count = 0
    date_active = isinstance(filters.get("rango"), list) and len(filters["rango"]) == 2
    if module in {"pedidos", "facturas"} and date_active:
        count += 1
    applicable = ("estado", "linea", "sublinea")
    if module in {"pedidos", "facturas"}:
        applicable += ("asesor",)
    count += sum(1 for key in applicable if filters.get(key) and filters.get(key) != "Todos")
    if module in {"pedidos", "facturas"} and pareto_canal and pareto_canal != "TODOS" and "canal" not in filters:
        count += 1
    if module == "facturas" and not date_active and isinstance(facturas_range, list) and len(facturas_range) == 2:
        count += 1
    try:
        selected_bodegas = json.loads(bodega_filter) if isinstance(bodega_filter, str) else bodega_filter
    except Exception:
        selected_bodegas = []
    if module == "inventario" and isinstance(selected_bodegas, list):
        count += 1 if selected_bodegas else 0
    return f"{count} filtro{'s' if count != 1 else ''} activo{'s' if count != 1 else ''}" if count else "Sin filtros adicionales"

# ===== PAGE CONTENT CALLBACK =====
@callback(
    Output("page-content", "children"),
    Input("store-module", "data"),
    Input("store-page", "data"),
    Input("store-filters", "data"),
    Input("store-refresh", "data"),
    Input("store-clear", "data"),
    Input("store-pareto-canal", "data"),
    Input("store-facturas-rango", "data"),
    Input("store-bodega-filter", "data"),
)
def render_page_content(module, page, filters, refresh_count, clear_count, pareto_canal, facturas_range, bodega_filter):
    import json, traceback
    try:
        module = str(module).strip().lower()
        if module not in MODULES:
            module = list(MODULES.keys())[0]
        page = str(page or "").strip().lower()
        mod_info = MODULES[module]
        if page not in mod_info["pages"]:
            page = list(mod_info["pages"].keys())[0]
        if isinstance(filters, str):
            try: filters = json.loads(filters)
            except: filters = {}
        if not isinstance(filters, dict):
            filters = {}
        if module == "inventario":
            filters = {k: v for k, v in filters.items() if k not in ("rango", "asesor") }

        df = _load_cached(module)
        if df.empty:
            return _status_alert([html.Div(f"No hay datos para {mod_info['label']}."),
                             html.Div("Sube un archivo Excel en el panel lateral.", className="small mt-1")],
                            title="Sin Datos", color="yellow", withCloseButton=True)
        data = apply_filters(df, filters)
        if data.empty:
            return _status_alert("Filtros no devuelven resultados.", title="Sin resultados", color="yellow")

        data = _apply_special_filters(data, module, page, pareto_canal, bodega_filter)

        page_funcs = {
            "pedidos": {"home":pagina_home, "resumen":pagina_resumen,"participacion":pagina_participacion,"pareto":pagina_pareto,
                        "ranking":pagina_ranking,"embudo":pagina_embudo,"heatmap":pagina_heatmap,"proyeccion":pagina_proyeccion,
                        "detalle":pagina_detalle, "auditoria":pagina_auditoria},
            "facturas": {"resumen_ventas":pagina_resumen_ventas,"margenes":pagina_margenes,
                         "mix_producto":pagina_mix_producto,"precio_promedio":pagina_precio_promedio,
                         "auditoria":pagina_auditoria},
            "inventario": {"resumen_stock":pagina_resumen_stock,"por_bodega":pagina_por_bodega,"criticos":pagina_criticos,
                           "auditoria":pagina_auditoria},
        }
        func = page_funcs.get(module, {}).get(page)
        if not func:
            return _status_alert(f"Pagina no encontrada", title="Error", color="red")
        try:
            if func is pagina_home:
                content = func(data, canal=pareto_canal)
            else:
                content = func(data)
            banner = _build_filter_banner(filters, pareto_canal, bodega_filter)
            if banner is not None:
                content = [banner] + (content if isinstance(content, list) else [content])
            return html.Div(content)
        except Exception as e:
            return _status_alert([html.Div(f"Error: {module}/{page}", style={"fontWeight":"bold"}),
                             html.Div(str(e), className="small text-muted mt-1"),
                             html.Div(traceback.format_exc().replace("\n","<br>"), style={"fontSize":"0.6rem","maxHeight":"150px","overflow":"auto"})],
                            title="Error de Pagina", color="red", withCloseButton=True)
    except Exception as e:
        return _status_alert([html.Div("ERROR GLOBAL", style={"fontWeight":"bold", "color": RED, "fontSize":"1.2rem"}),
                         html.Div(str(e), style={"fontSize":"0.7rem", "color": RED}),
                         html.Div(traceback.format_exc().replace("\n","<br>"), style={"fontSize":"0.55rem","maxHeight":"200px","overflow":"auto","fontFamily":"monospace"})],
                        title="Error Critico en Dashboard", color="red", withCloseButton=True)


# ===== EXPORTAR PEDIDOS DE UN ASESOR =====
@callback(
    Output("download-asesor", "data"),
    Input({"type": "download-asesor-btn", "asesor": ALL}, "n_clicks_timestamp"),
    State("store-module", "data"),
    State("store-filters", "data"),
    State("store-pareto-canal", "data"),
    State("store-bodega-filter", "data"),
    prevent_initial_call=True,
)
def download_asesor_orders(click_timestamps, module, filters, pareto_canal, bodega_filter):
    triggered = dash.ctx.triggered_id
    triggered_value = dash.ctx.triggered[0].get("value") if dash.ctx.triggered else None
    if (not isinstance(triggered, dict)
            or triggered.get("type") != "download-asesor-btn"
            or not isinstance(triggered_value, (int, float))
            or triggered_value <= 0):
        return no_update
    advisor = str(triggered.get("asesor") or "").strip()
    if not advisor or str(module).strip().lower() != "pedidos":
        return no_update

    data = _load_cached("pedidos")
    if data.empty:
        return no_update
    filters = _parse_filters(filters)
    data = apply_filters(data, filters)
    data = _apply_special_filters(data, "pedidos", "ranking", pareto_canal, bodega_filter)
    data = data[data["_vendedor"].astype(str) == advisor].copy()
    if data.empty:
        return no_update

    detail_columns = [
        ("_fecha", "Fecha"), ("_documento", "Numero de pedido"),
        ("_cliente", "Razon social"), ("_vendedor", "Asesor"),
        ("_canal", "Canal"), ("_linea", "Linea"),
        ("_referencia", "Referencia"), ("_estado", "Estado"),
        ("_cantidad", "Cantidad solicitada"), ("_cantidad_pen", "Cantidad pendiente"),
        ("_valor", "Valor pedido"), ("_valor_sec", "Valor comprometido"),
    ]
    detail_columns = [(field, label) for field, label in detail_columns if field in data.columns]
    detail_export = data[[field for field, _ in detail_columns]].copy()
    detail_export = detail_export.rename(columns=dict(detail_columns))

    group_kwargs = {"Valor": ("_valor", "sum")}
    if "_fecha" in data.columns:
        group_kwargs["Fecha"] = ("_fecha", "min")
    if "_canal" in data.columns:
        group_kwargs["Canal"] = ("_canal", "first")
    if "_estado" in data.columns:
        group_kwargs["Estado"] = ("_estado", "first")
    top_orders = (
        data.groupby(["_documento", "_cliente"], dropna=False)
        .agg(**group_kwargs)
        .reset_index()
        .sort_values("Valor", ascending=False)
        .head(3)
        .rename(columns={"_documento": "Numero de pedido", "_cliente": "Razon social"})
    )

    summary = pd.DataFrame([{
        "Asesor": advisor,
        "Pedidos": int(data["_documento"].nunique()),
        "Clientes": int(data["_cliente"].nunique()),
        "Valor total": float(data["_valor"].sum()),
        "Valor comprometido": float(data["_valor_sec"].sum()) if "_valor_sec" in data.columns else 0,
        "Filtros aplicados": ", ".join(f"{k}: {v}" for k, v in filters.items() if v),
    }])

    def write_xlsx(buffer):
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            summary.to_excel(writer, sheet_name="Resumen", index=False)
            top_orders.to_excel(writer, sheet_name="Top 3 pedidos", index=False)
            detail_export.to_excel(writer, sheet_name="Detalle pedidos", index=False)

    import re
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", advisor).strip("_")[:60] or "asesor"
    return dcc.send_bytes(write_xlsx, f"pedidos_{safe_name}.xlsx")

# ===== SINGLE ANALYSIS CALLBACK =====
@callback(
    Output("analisis-result", "children"),
    Output("btn-single-analysis", "disabled"),
    Input("btn-single-analysis", "n_clicks"),
    State("store-module", "data"),
    State("store-page", "data"),
    State("store-filters", "data"),
    State("store-api-key", "data"),
    State("store-ai-model", "data"),
    State("store-pareto-canal", "data"),
    State("store-bodega-filter", "data"),
    prevent_initial_call=True,
)
def generate_analysis_single(n_clicks, module, page, filters, api_key, ai_model, pareto_canal, bodega_filter):
    import json
    module = str(module).strip().lower()
    if module not in MODULES: module = list(MODULES.keys())[0]
    if page not in MODULES[module]["pages"]: page = list(MODULES[module]["pages"].keys())[0]
    if isinstance(filters, str):
        try: filters = json.loads(filters)
        except: filters = {}
    if not isinstance(filters, dict): filters = {}

    df = _load_cached(module)
    if df.empty: return html.Div("Sin datos. Sube un archivo primero.", className="text-muted"), False
    data = apply_filters(df, filters)
    if data.empty: return html.Div("Sin resultados con estos filtros.", className="text-muted"), False
    data = _apply_special_filters(data, module, page, pareto_canal, bodega_filter)

    result = None
    try:
        if ai_model == "opencode" and api_key:
            result = generar_con_opencode(module, page, data, api_key)
        elif ai_model == "gemini" and api_key:
            result = generar_con_gemini(module, page, data, api_key)

        if not result:
            result = generar_analisis(module, page, data)
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return html.Div(
            f"Error en el analisis: {str(e)}",
            className="text-muted", style={"color": RED},
        ), False
    return result, False

# ============================================================
# CALLBACKS
# ============================================================

# Sidebar: update module badges + sidebar info (merged to avoid double data loading)
@callback(
    [Output(f"mod-badge-{k}", "children") for k in MODULES] +
    [Output("sidebar-info", "children")],
    Input("store-refresh", "data"),
    Input("store-clear", "data"),
)
def update_badges_and_sidebar(_refresh, _clear):
    from firebase_config import get_upload_age_hours, is_data_stale, STALE_HOURS
    meta = get_metadata()
    badges = []
    info_lines = []
    alertas = []

    for tipo in ["pedidos", "facturas", "inventario"]:
        count = meta.get(tipo, 0)
        stale = is_data_stale(tipo)
        if count > 0:
            badge_text = f"{count:,} reg"
            if stale:
                badge_text = f"{badge_text} | actualizar"
            badges.append(badge_text)
            info_lines.append(f"{tipo}: {count:,}")
        else:
            badges.append("vacio")
        age = get_upload_age_hours(tipo)
        if age is not None and age > STALE_HOURS:
            alertas.append(f"{tipo}: +{int(age / 24)}d")
        elif stale:
            dias = int(age / 24) if age else 0
            alertas.append(f"{tipo}:   {dias}d (viernes)")

    syncs = meta.get("syncs_remaining", 0)
    sync_info = f"| Firestore: {syncs}/3" if syncs > 0 else "| Firestore: agotado"

    sidebar_lines = []
    if info_lines:
        sidebar_lines.append(html.Div(" | ".join(info_lines),
            style={"color": GREEN, "fontWeight": "bold"}))
    else:
        sidebar_lines.append(html.Div("Sin datos. Sube un archivo.", style={"color": AMBER}))
    sidebar_lines.append(html.Div(sync_info, className="small", style={"color": "#94a3b8"}))
    if alertas:
        sidebar_lines.append(html.Div(
            f"   Datos desactualizados: {', '.join(alertas)}",
            style={"color": RED, "fontWeight": "bold", "fontSize": "0.68rem", "marginTop": "6px", "lineHeight": "1.3"}
        ))

    return tuple(badges) + (html.Div(sidebar_lines),)


# Sidebar: show last uploaded file for current module
@callback(
    Output("mod-last-file", "children"),
    Input("store-module", "data"),
    Input("store-refresh", "data"),
)
def update_last_file(module, _refresh):
    from firebase_config import get_upload_meta
    module = str(module).strip().lower()
    if module not in MODULES:
        module = "pedidos"

    info = get_upload_meta(module)
    if not info.get("registros") and not info.get("archivo"):
        try:
            _load_cached(module)
            info = get_upload_meta(module)
        except Exception:
            pass

    try:
        records = int(info.get("registros") or 0)
    except Exception:
        records = 0
    filename = str(info.get("archivo") or "")
    fecha = str(info.get("fecha") or "")
    if not records and not filename and not fecha:
        return ""

    if fecha:
        try:
            fecha_text = datetime.fromisoformat(fecha.replace("Z", "+00:00")).strftime("%d/%m/%Y %H:%M")
        except Exception:
            fecha_text = fecha[:16].replace("T", " ")
    else:
        fecha_text = "sin fecha"

    return html.Div([
        html.Div(f"Origen: {filename or 'Firestore'}", style={"color": "#93c5fd"}),
        html.Div(f"Actualizado: {fecha_text} · {records:,} registros",
                 style={"color": "#94a3b8", "fontSize": "0.7rem"}),
    ])


# Sidebar: update upload section title
@callback(
    Output("upload-module-title", "children"),
    Input("store-module", "data"),
)
def update_upload_title(module):
    mod = MODULES.get(str(module).strip().lower(), MODULES["pedidos"])
    return f"{mod['label']} — Subir archivo"


@callback(
    Output("file-name", "children"),
    Input("upload-data", "filename"),
)
def show_file_name(filename):
    return f"Archivo: {filename}" if filename else ""


@callback(
    Output("store-module", "data"),
    Output("store-page", "data"),
    Output("file-name", "children", allow_duplicate=True),
    Output("upload-status", "children"),
    Input("mod-pedidos", "n_clicks"),
    Input("mod-facturas", "n_clicks"),
    Input("mod-inventario", "n_clicks"),
    State("store-page", "data"),
    prevent_initial_call=True,
)
def switch_module(*args):
    clicks = args[:3]
    current_page = args[3]
    ctx = dash.ctx
    if not ctx.triggered:
        return no_update, no_update, no_update, no_update
    mod_id = ctx.triggered[0]["prop_id"].split(".")[0]
    module = mod_id.replace("mod-", "")
    pages = MODULES[module]["pages"]
    if current_page in pages:
        page = current_page
    else:
        page = "resumen" if module == "pedidos" else list(pages.keys())[0]
    return module, page, "", ""


@callback(
    Output("mod-pedidos", "style"),
    Output("mod-facturas", "style"),
    Output("mod-inventario", "style"),
    Output("mod-text-pedidos", "style"),
    Output("mod-text-facturas", "style"),
    Output("mod-text-inventario", "style"),
    Output("mod-dot-pedidos", "children"),
    Output("mod-dot-facturas", "children"),
    Output("mod-dot-inventario", "children"),
    Output("mod-badge-pedidos", "style"),
    Output("mod-badge-facturas", "style"),
    Output("mod-badge-inventario", "style"),
    Input("store-module", "data"),
)
def highlight_active_module(module):
    BASE = {
        "borderRadius": "8px",
        "padding": "12px 14px",
        "marginBottom": "10px",
        "transition": "background-color 180ms ease, border-color 180ms ease, opacity 180ms ease",
    }
    styles = {}
    texts = {}
    dots = {}
    badges = {}
    for key, mod in MODULES.items():
        active = key == module
        color = mod["color"]
        if active:
            styles[f"mod-{key}"] = {
                **BASE,
                "backgroundColor": f"rgba(255,255,255,0.15)",
                "border": f"1px solid {color}",
                "borderLeft": f"4px solid {color}",
                "boxShadow": "none",
                "opacity": "1",
            }
            texts[f"mod-text-{key}"] = {
                "fontSize": "0.95rem", "fontWeight": "600",
                "color": "white",
            }
            dots[f"mod-dot-{key}"] = "●"
            badges[f"mod-badge-{key}"] = {
                "fontSize": "0.7rem", "color": color, "fontWeight": "600",
            }
        else:
            styles[f"mod-{key}"] = {
                **BASE,
                "backgroundColor": "rgba(255,255,255,0.08)",
                "border": "1px solid rgba(255,255,255,0.12)",
                "borderLeft": f"4px solid {color}88",
                "opacity": "0.85",
            }
            texts[f"mod-text-{key}"] = {
                "fontSize": "0.95rem", "fontWeight": "600",
                "color": "#94a3b8",
            }
            dots[f"mod-dot-{key}"] = ""
            badges[f"mod-badge-{key}"] = {
                "fontSize": "0.7rem", "color": "#94a3b8",
            }
    return (
        styles["mod-pedidos"], styles["mod-facturas"], styles["mod-inventario"],
        texts["mod-text-pedidos"], texts["mod-text-facturas"], texts["mod-text-inventario"],
        dots["mod-dot-pedidos"], dots["mod-dot-facturas"], dots["mod-dot-inventario"],
        badges["mod-badge-pedidos"], badges["mod-badge-facturas"], badges["mod-badge-inventario"],
    )


@callback(
    Output("upload-status", "children", allow_duplicate=True),
    Output("store-refresh", "data"),
    Output("store-module", "data", allow_duplicate=True),
    Output("store-tipo", "data"),
    Output("store-page", "data", allow_duplicate=True),
    Output("store-filters", "data", allow_duplicate=True),
    Input("btn-process", "n_clicks"),
    State("upload-data", "contents"),
    State("upload-data", "filename"),
    State("store-refresh", "data"),
    State("store-module", "data"),
    prevent_initial_call=True,
)
def process_upload(n_clicks, contents, filename, refresh_count, active_module):
    import json
    if not _begin_op("process"):
        return html.Div("Procesando archivo anterior...", style={"color": AMBER}), no_update, no_update, no_update, no_update, no_update
    try:
        if not contents:
            return html.Div("Selecciona un archivo Excel primero.", style={"color": AMBER}), no_update, no_update, no_update, no_update, no_update
        if not filename:
            return html.Div("Selecciona un archivo.", style={"color": AMBER}), no_update, no_update, no_update, no_update, no_update
        if not filename.endswith((".xlsx", ".xls")):
            return html.Div("Solo archivos Excel.", style={"color": RED}), no_update, no_update, no_update, no_update, no_update
        content_type, content_string = contents.split(",", 1)
        decoded = base64.b64decode(content_string)
        CARPETA_ENTRADA.mkdir(parents=True, exist_ok=True)
        ruta = CARPETA_ENTRADA / Path(filename).name
        with open(ruta, "wb") as f:
            f.write(decoded)

        tipo, sheet, header_row = detectar_tipo(str(ruta))
        if tipo == "generic":
            return html.Div([
                html.Div(f"No se pudo identificar el tipo de archivo", style={"color": RED, "fontWeight": "bold"}),
                html.Div(f"Columnas encontradas no coinciden con pedidos, facturas ni inventario.", className="small", style={"color": "#f87171"}),
                html.Div(f"Verifica que el archivo tenga las columnas requeridas.", className="small mt-1", style={"color": GRAY}),
            ]), no_update, no_update, no_update, no_update, no_update
        df_raw = pd.read_excel(str(ruta), sheet_name=sheet, header=header_row)
        n_raw = len(df_raw)
        if n_raw > MAX_UPLOAD_ROWS:
            return html.Div([
                html.Div(f"Archivo demasiado grande: {n_raw:,} filas", style={"color": RED, "fontWeight": "bold"}),
                html.Div(f"Maximo permitido: {MAX_UPLOAD_ROWS:,} filas. Verifica que sea el archivo correcto.",
                         className="small", style={"color": "#f87171"}),
            ]), no_update, no_update, no_update, no_update, no_update
        df_norm = normalizar(df_raw, tipo)
        del df_raw
        df_proc = procesar_etl(df_norm)
        del df_norm
        n_reg = try_save(df_proc, tipo, filename)
        _data_cache[tipo] = df_proc
        _cache_timestamps[tipo] = time.time()
        gc.collect()

        if tipo not in MODULES:
            tipo = str(active_module).strip().lower()
        if tipo not in MODULES:
            tipo = "pedidos"
        first_page = list(MODULES[tipo]["pages"].keys())[0]

        current_mod = str(active_module).strip().lower()
        switch_msg = ""
        if current_mod != tipo:
            switch_msg = html.Div(f"   Cambia al modulo {tipo.upper()} para ver los datos",
                                  style={"color": GRAY, "fontSize": "0.7rem"})

        return html.Div([
            html.Div(f"OK: {filename}", style={"color": "#93c5fd"}),
            html.Div(f"{tipo.upper()}: {n_reg:,} registros guardados",
                     style={"color": GREEN, "fontWeight": "bold"}),
            switch_msg,
        ]), refresh_count + 1, no_update, tipo, no_update, json.dumps({})
    except Exception as e:
        detalle = traceback.format_exc()
        print(detalle)
        return html.Div([
            html.Div("Error procesando archivo", style={"color": RED, "fontWeight": "bold"}),
            html.Div(str(e), className="small", style={"color": "#f87171"}),
        ]), no_update, no_update, no_update, no_update, no_update
    finally:
        _end_op("process")





@callback(
    Output("confirm-clear", "displayed"),
    Output("clear-status", "children", allow_duplicate=True),
    Input("clear-data", "n_clicks"),
    prevent_initial_call=True,
)
def show_clear_confirm(n):
    return True, ""


@callback(
    Output("clear-status", "children"),
    Output("store-clear", "data"),
    Output("store-filters", "data", allow_duplicate=True),
    Output("store-pareto-canal", "data", allow_duplicate=True),
    Output("store-facturas-rango", "data", allow_duplicate=True),
    Output("store-bodega-filter", "data", allow_duplicate=True),
    Output("store-filter-refresh", "data", allow_duplicate=True),
    Input("confirm-clear", "submit_n_clicks"),
    State("store-clear", "data"),
    State("store-filter-refresh", "data"),
    prevent_initial_call=True,
)
def execute_clear_confirmed(submit_n, clear_count, filter_refresh):
    import json
    if not submit_n:
        return no_update, no_update, no_update, no_update, no_update, no_update, no_update
    _clear_cache()
    clear_local_cache()
    return (
        html.Div("Datos limpiados.", style={"color": GREEN}),
        (clear_count or 0) + 1,
        json.dumps({}),
        "TODOS",
        [],
        "[]",
        (filter_refresh or 0) + 1,
    )

@callback(
    Output("cloud-status", "children"),
    Output("store-refresh", "data", allow_duplicate=True),
    Input("btn-save-cloud", "n_clicks"),
    State("store-refresh", "data"),
    prevent_initial_call=True,
)
def save_to_cloud(n, count):
    from firebase_config import save_all_to_firestore
    if not _begin_op("save_cloud"):
        return html.Div("Guardando... espera a que termine.", style={"color": AMBER}), no_update
    try:
        results = save_all_to_firestore()
    except Exception as e:
        return html.Div(f"Error guardando: {str(e)}", style={"color": RED}), no_update
    finally:
        _end_op("save_cloud")
    gc.collect()
    lines = []
    for tipo, (n_reg, status) in results.items():
        if n_reg > 0:
            lines.append(f"{tipo}: {n_reg:,} reg guardados")
        else:
            lines.append(f"{tipo}: {status}")
    return html.Div("Guardado: " + " | ".join(lines), style={"color": GREEN}), count + 1


@callback(
    Output("cloud-status", "children", allow_duplicate=True),
    Output("store-refresh", "data", allow_duplicate=True),
    Input("btn-load-cloud", "n_clicks"),
    State("store-refresh", "data"),
    prevent_initial_call=True,
)
def load_from_cloud(n, count):
    from firebase_config import load_all_from_firestore
    if not _begin_op("load_cloud"):
        return html.Div("Cargando... espera a que termine.", style={"color": AMBER}), no_update
    _clear_cache()
    try:
        results = load_all_from_firestore()
    except Exception as e:
        return html.Div(f"Error cargando: {str(e)}", style={"color": RED}), no_update
    finally:
        _end_op("load_cloud")
    gc.collect()
    lines = []
    for tipo, (n_reg, status) in results.items():
        if n_reg > 0:
            lines.append(f"{tipo}: {n_reg:,} reg cargados")
        else:
            lines.append(f"{tipo}: {status}")
    return html.Div("Cargado: " + " | ".join(lines), style={"color": GREEN}), count + 1


@callback(
    Output("api-status", "children"),
    Output("store-api-key", "data"),
    Output("store-ai-model", "data"),
    Input("btn-verify-api", "n_clicks"),
    State("api-key-input", "value"),
    State("ai-model-select", "value"),
    prevent_initial_call=True,
)
def verify_model(n, api_key, model):
    if not api_key or not api_key.strip():
        return html.Div("Ingresa una API Key.", style={"color": AMBER}), no_update, no_update
    import requests
    key = api_key.strip()
    if model == "opencode":
        try:
            resp = requests.post("https://api.opencode.ai/v1/chat/completions",
                json={"model": "opencode", "messages": [{"role":"user","content":"hi"}]},
                headers={"Authorization": f"Bearer {key}"}, timeout=8)
            if resp.ok:
                return html.Div("OpenCode verificado", style={"color": GREEN, "fontWeight":"bold"}), key, model
            code = resp.status_code
            return html.Div(f"Error {code}: {'clave invalida' if code==401 else 'servidor'}", style={"color": RED}), no_update, no_update
        except Exception:
            return html.Div("Sin conexion con OpenCode", style={"color": RED}), no_update, no_update
    elif model == "gemini":
        try:
            resp = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
                params={"key": key}, json={"contents":[{"parts":[{"text":"hi"}]}]}, timeout=8)
            if resp.ok:
                return html.Div("Gemini verificado", style={"color": GREEN, "fontWeight":"bold"}), key, model
            code = resp.status_code
            msg = "clave invalida" if code == 400 else "limite excedido" if code == 429 else str(code)
            return html.Div(f"Error {code}: {msg}", style={"color": RED}), no_update, no_update
        except Exception:
            return html.Div("Sin conexion con Gemini", style={"color": RED}), no_update, no_update
    else:
        return html.Div("Modo local activado", style={"color": GRAY}), api_key if api_key and api_key.strip() else "", "local"


# Navigation via pattern-matching buttons
@callback(
    Output("store-page", "data", allow_duplicate=True),
    Output("analisis-result", "children", allow_duplicate=True),
    Input({"type": "nav-btn", "page": ALL}, "n_clicks"),
    State("store-page", "data"),
    prevent_initial_call=True,
)
def navigate_buttons(n_clicks, current_page):
    ctx = dash.ctx
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not any(item.get("value") for item in ctx.triggered):
        return no_update, no_update
    page = str(triggered.get("page") or "").strip().lower()
    if not page or page == str(current_page or "").strip().lower():
        return no_update, no_update
    return page, ""


# Pareto canal selector callback
@callback(
    Output("store-pareto-canal", "data", allow_duplicate=True),
    Output("store-filters", "data", allow_duplicate=True),
    Input({"type": "canal-btn", "name": ALL}, "n_clicks"),
    State("store-pareto-canal", "data"),
    State("store-filters", "data"),
    prevent_initial_call=True,
)
def select_pareto_canal(n_clicks, current, filters_json):
    import json
    ctx = dash.ctx
    if not ctx.triggered:
        return no_update, no_update
    triggered = ctx.triggered[0]["prop_id"]
    obj = json.loads(triggered.rsplit(".n_clicks", 1)[0])
    name = obj["name"]
    if name == current:
        return no_update, no_update
    filters = _parse_filters(filters_json)
    if name == "TODOS":
        filters.pop("canal", None)
    else:
        filters["canal"] = name
    return name, json.dumps(filters)


# ===== HOME NAVIGATION: Click "Ir al modulo" → switch module =====
@callback(
    Output("store-module", "data", allow_duplicate=True),
    Output("store-page", "data", allow_duplicate=True),
    Input({"type": "home-nav", "mod": ALL, "page": ALL}, "n_clicks"),
    prevent_initial_call=True,
)
def home_navigate_module(n_clicks):
    ctx = dash.ctx
    triggered = ctx.triggered_id
    if not isinstance(triggered, dict) or not any(item.get("value") for item in ctx.triggered):
        return no_update, no_update
    module = str(triggered.get("mod") or "pedidos").strip().lower()
    page = str(triggered.get("page") or "resumen").strip().lower()
    if module not in MODULES or page not in MODULES[module]["pages"]:
        return no_update, no_update
    return module, page


# ===== CROSS-FILTERING: Click en gráfico → actualizar store-filters =====
@callback(
    Output("store-pareto-canal", "data", allow_duplicate=True),
    Output("store-filters", "data", allow_duplicate=True),
    Input("chart-canal-pie", "clickData"),
    State("store-filters", "data"),
    prevent_initial_call=True,
)
def crossfilter_canal(clickData, filters_json):
    if not clickData:
        return no_update, no_update
    try:
        canal = clickData["points"][0]["label"]
        filters = _parse_filters(filters_json)
        filters["canal"] = canal
        return canal, json.dumps(filters)
    except Exception:
        return no_update, no_update


@callback(
    Output("store-filters", "data", allow_duplicate=True),
    Input("chart-asesor-participacion", "clickData"),
    Input("chart-ranking-asesores", "clickData"),
    State("store-filters", "data"),
    prevent_initial_call=True,
)
def crossfilter_asesor(click_part, click_rank, current_json):
    import json
    ctx = dash.ctx
    if not ctx.triggered:
        return no_update
    try:
        clickData = ctx.triggered[0]["value"]
        if not clickData:
            return no_update
        asesor = clickData["points"][0].get("y") or clickData["points"][0].get("label")
        if asesor:
            try:
                filters = json.loads(current_json) if isinstance(current_json, str) else (current_json or {})
            except Exception:
                filters = {}
            filters = dict(filters)
            filters["asesor"] = asesor
            return json.dumps(filters)
    except Exception:
        pass
    return no_update


# ===== LIMPIAR FILTROS INDIVIDUALES =====
@callback(
    Output("store-filters", "data", allow_duplicate=True),
    Output("store-pareto-canal", "data", allow_duplicate=True),
    Output("store-facturas-rango", "data", allow_duplicate=True),
    Output("store-bodega-filter", "data", allow_duplicate=True),
    Output("store-filter-refresh", "data", allow_duplicate=True),
    Input({"type": "clear-filter", "name": ALL}, "n_clicks"),
    State("store-filters", "data"),
    State("store-facturas-rango", "data"),
    State("store-bodega-filter", "data"),
    State("store-filter-refresh", "data"),
    prevent_initial_call=True,
)
def clear_filter_chip(n_clicks, filters_json, facturas_range, bodega_filter, filter_refresh):
    triggered = dash.ctx.triggered_id
    if not isinstance(triggered, dict) or not any(n_clicks or []):
        return (no_update,) * 5
    name = triggered.get("name")
    filters = _parse_filters(filters_json)
    pareto = no_update
    if name == "canal":
        filters.pop("canal", None)
        pareto = "TODOS"
    elif name == "rango":
        filters.pop("rango", None)
        facturas_range = []
    elif name in {"asesor", "estado", "linea", "sublinea"}:
        filters.pop(name, None)
    elif name == "bodega":
        bodega_filter = "[]"
    else:
        return (no_update,) * 5
    return json.dumps(filters), pareto, facturas_range, bodega_filter, (filter_refresh or 0) + 1

@callback(
    Output("sidebar-toggle", "style"),
    Input("stale-interval", "n_intervals"),
    prevent_initial_call=False,
)
def check_stale_periodic(_n):
    from firebase_config import is_data_stale
    styles = {
        "display": "none", "position": "fixed", "top": "10px", "left": "10px",
        "zIndex": 1100, "background": "#1e293b", "color": "white", "border": "none",
        "fontSize": "1.5rem", "width": "40px", "height": "40px", "borderRadius": "8px",
        "cursor": "pointer",
    }
    try:
        for mod in ["pedidos", "facturas", "inventario"]:
            if is_data_stale(mod):
                styles["background"] = "#b91c1c"
                styles["color"] = "#fef2f2"
                break
    except Exception:
        pass
    return styles

