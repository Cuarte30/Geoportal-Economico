import os
import pyproj

# Forzar a GDAL/Rasterio a usar el proj.db interno de Python (evita conflictos con QGIS/SMS en Windows)
os.environ["PROJ_LIB"] = pyproj.datadir.get_data_dir()
os.environ["PROJ_DATA"] = pyproj.datadir.get_data_dir()

import streamlit as st
import streamlit.components.v1 as components
import geopandas as gpd
import pandas as pd
import folium
from folium.plugins import Draw
from streamlit_folium import st_folium
from shapely.geometry import box, mapping, shape
from shapely.validation import make_valid
from shapely import wkt
import numpy as np
import tempfile
import zipfile
import json
import base64
import requests
from io import BytesIO
import rasterio
from rasterio.mask import mask as rio_mask
from rasterio.warp import calculate_default_transform, reproject, Resampling
import matplotlib.cm as cm
from PIL import Image
from datetime import datetime, timedelta
import pystac_client
import planetary_computer

# -------------------------------------------------------------
# CONFIGURACIÓN PÁGINA
# -------------------------------------------------------------
st.set_page_config(
    page_title="Geoportal Económico | División Agropecuaria",
    page_icon="🌾",
    layout="wide",
    initial_sidebar_state="expanded"
)

DATA_DIR = "data_clientes"
DB_FILE = os.path.join(DATA_DIR, "db_estructura.json")

if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR)

# -------------------------------------------------------------
# PERSISTENCIA EN LA NUBE CON GITHUB PRIVADO (REST API)
# -------------------------------------------------------------
def get_github_config():
    try:
        token = st.secrets.get("GITHUB_TOKEN", os.environ.get("GITHUB_TOKEN", ""))
        repo = st.secrets.get("GITHUB_REPO", os.environ.get("GITHUB_REPO", ""))
        branch = st.secrets.get("GITHUB_BRANCH", os.environ.get("GITHUB_BRANCH", "main"))
        if token and repo:
            return token, repo, branch
    except Exception:
        pass
    return None, None, "main"

def github_subir_archivo(ruta_local, mensaje_commit="Actualización desde Geoportal"):
    token, repo, branch = get_github_config()
    if not token or not repo:
        return False
    ruta_repo = ruta_local.replace("\\", "/").lstrip("./")
    url = f"https://api.github.com/repos/{repo}/contents/{ruta_repo}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json"
    }
    try:
        with open(ruta_local, "rb") as f:
            contenido_b64 = base64.b64encode(f.read()).decode("utf-8")

        sha = None
        r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
        if r_get.status_code == 200:
            sha = r_get.json().get("sha")

        payload = {
            "message": mensaje_commit,
            "content": contenido_b64,
            "branch": branch
        }
        if sha:
            payload["sha"] = sha

        r_put = requests.put(url, headers=headers, json=payload, timeout=30)
        return r_put.status_code in (200, 201)
    except Exception as e:
        st.warning(f"No se pudo sincronizar {ruta_repo} con GitHub: {e}")
        return False

def github_descargar_archivo(ruta_local):
    token, repo, branch = get_github_config()
    if not token or not repo:
        return False
    ruta_repo = ruta_local.replace("\\", "/").lstrip("./")
    url = f"https://api.github.com/repos/{repo}/contents/{ruta_repo}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json"
    }
    try:
        r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=20)
        if r_get.status_code == 200:
            data = r_get.json()
            if data.get("content"):
                contenido = base64.b64decode(data["content"])
                os.makedirs(os.path.dirname(ruta_local) or ".", exist_ok=True)
                with open(ruta_local, "wb") as f:
                    f.write(contenido)
                return True
    except Exception:
        pass
    return False

def cargar_db():
    if not os.path.exists(DB_FILE):
        github_descargar_archivo(DB_FILE)

    if os.path.exists(DB_FILE):
        with open(DB_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    else:
        db_inicial = {
            "usuarios": {
                "rodrigo": {"password": "admin123", "role": "admin", "nombre": "Ing. Agr. Rodrigo Díaz Bustos"},
                "alevaudagna": {"password": "cliente123", "role": "client", "nombre": "Ale Vaudagna"}
            },
            "estructura": {
                "alevaudagna": {
                    "La Clotilde": {},
                    "La Calandria": {}
                }
            }
        }
        guardar_db(db_inicial)
        return db_inicial

def guardar_db(db):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=4, ensure_ascii=False)
    github_subir_archivo(DB_FILE, "Actualizar db_estructura.json")

db = cargar_db()

# -------------------------------------------------------------
# UTILIDAD SEGURA PARA CARGAR Y LIMPIAR GEODATAFRAMES
# -------------------------------------------------------------
def limpiar_gdf_para_utm(gdf, epsg_destino=32720):
    gdf = gdf.copy()
    if gdf.crs is None:
        gdf = gdf.set_crs(epsg=4326)
    gdf = gdf[gdf.geometry.notna() & (~gdf.geometry.is_empty)].copy()
    gdf = gdf.to_crs(epsg=epsg_destino)
    gdf['geometry'] = gdf['geometry'].apply(lambda geom: make_valid(geom) if not geom.is_valid else geom)
    gdf = gdf[gdf.geometry.notna() & (~gdf.geometry.is_empty)].copy()
    gdf['geometry'] = gdf['geometry'].buffer(0)
    gdf = gdf[gdf.geometry.notna() & (~gdf.geometry.is_empty)].copy()
    return gdf

# -------------------------------------------------------------
# FORMULARIO REUTILIZABLE DE CARGA DE LOTES (DIBUJAR O SUBIR)
# -------------------------------------------------------------
def render_formulario_carga(target_client, target_campo, key_prefix="adm"):
    target_lote = st.text_input("Nombre del Lote (ej: Lote 1 - Maíz 26/27)", key=f"{key_prefix}_lote").strip()
    tipo_cultivo = st.selectbox("Cultivo:", ["Soja", "Maíz", "Trigo"], key=f"{key_prefix}_cultivo")

    modo_carga = st.radio(
        "¿Cómo querés cargar el lote?",
        ["📁 Subir archivo (.zip / .kml / .shp)", "✏️ Dibujar lote en el mapa"],
        horizontal=True,
        key=f"{key_prefix}_modo_carga"
    )

    if modo_carga == "✏️ Dibujar lote en el mapa":
        st.caption("Hacé clic en el ícono de polígono o rectángulo (izquierda del mapa), marcá los vértices del lote y cerralo en el primer punto.")
        m = folium.Map(
            location=[-32.37, -62.31],  # Centrado en Noetinger, Córdoba
            zoom_start=12,
            tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
            attr="Google Satellite"
        )
        Draw(
            export=False,
            draw_options={
                "polyline": False,
                "circle": False,
                "rectangle": True,
                "circlemarker": False,
                "marker": False,
                "polygon": {"allowIntersection": False, "showArea": True}
            },
            edit_options={
                "edit": {
                    "poly": {"allowIntersection": False}
                },
                "remove": True
            }
        ).add_to(m)


        salida_mapa = st_folium(
            m,
            width=None,
            height=480,
            returned_objects=["all_drawings"],
            key=f"{key_prefix}_draw_map"
        )


        # Leer siempre la versión más reciente (incluye vértices editados)
        dibujos = salida_mapa.get("all_drawings") if salida_mapa else None
        geom_geojson = None
        if dibujos:
            geom_geojson = dibujos[-1]["geometry"]
        elif salida_mapa and salida_mapa.get("last_active_drawing"):
            geom_geojson = salida_mapa["last_active_drawing"]["geometry"]

        if geom_geojson:
            if st.button("🚀 Guardar Lote Dibujado", type="primary", key=f"{key_prefix}_btn_draw"):
                # ... acá sigue igual el código de guardado que ya tenés


    
                if not target_lote:
                    st.error("Primero escribí el nombre del lote arriba.")
                else:
                    with st.spinner("Generando grilla 10x10m y guardando en la nube..."):
                        geom = shape(geom_geojson)
                        gdf_draw = gpd.GeoDataFrame({"geometry": [geom]}, crs="EPSG:4326")
                        base_gdf = limpiar_gdf_para_utm(gdf_draw, epsg_destino=32720)
                        if base_gdf.empty:
                            st.error("El polígono dibujado no es válido.")
                            return

                        xmin, ymin, xmax, ymax = base_gdf.total_bounds
                        grid_size = 10
                        cols = np.arange(xmin, xmax, grid_size)
                        rows = np.arange(ymin, ymax, grid_size)
                        polygons = [box(x, y, x + grid_size, y + grid_size) for x in cols for y in rows]
                        grid = gpd.GeoDataFrame({'geometry': polygons}, crs=base_gdf.crs)
                        grid_clipped = gpd.clip(grid, base_gdf)

                        grid_clipped['Rinde_tn'] = np.nan
                        grid_clipped['Dosis_Procesada'] = 0.0
                        grid_clipped['Dosis_Urea'] = np.nan

                        folder_path = os.path.join(DATA_DIR, target_client, target_campo.replace(" ", "_"))
                        os.makedirs(folder_path, exist_ok=True)
                        base_name = target_lote.replace(' ', '_')
                        full_file_path = os.path.join(folder_path, f"{base_name}.parquet")
                        gdf_save = grid_clipped[['geometry', 'Rinde_tn', 'Dosis_Procesada', 'Dosis_Urea']].to_crs(epsg=4326)
                        gdf_save.to_parquet(full_file_path)

                        sincronizado_gh = github_subir_archivo(
                            full_file_path,
                            f"Guardar lote dibujado {target_client}/{target_campo}/{target_lote}"
                        )

                        contorno_wkt = gdf_save.geometry.unary_union.convex_hull.wkt
                        db["estructura"].setdefault(target_client, {}).setdefault(target_campo, {})[target_lote] = {
                            "archivo": full_file_path,
                            "cultivo": tipo_cultivo,
                            "contorno_wkt": contorno_wkt,
                            "tiene_rinde": False,
                            "tiene_urea": False
                        }
                        guardar_db(db)
                        msg_nube = " (Respaldado en GitHub ✅)" if sincronizado_gh else " (Guardado en local)"
                        st.success(f"¡Lote '{target_lote}' guardado en Modo Seguimiento!{msg_nube}")

    else:
        uploaded_files = st.file_uploader(
            "Subir Mapas Vectoriales: Contorno, Semilla, Urea y/o Rinde (.zip con SHP o .kml/.shp)",
            type=["zip", "kml", "shp"],
            accept_multiple_files=True,
            key=f"{key_prefix}_files"
        )

        if uploaded_files and target_lote:
            gdfs = []
            with tempfile.TemporaryDirectory() as tmpdir:
                for file in uploaded_files:
                    if file.name.endswith('.zip'):
                        sub_dir = os.path.join(tmpdir, file.name.replace('.zip', ''))
                        os.makedirs(sub_dir, exist_ok=True)
                        zip_path = os.path.join(sub_dir, file.name)
                        with open(zip_path, "wb") as f:
                            f.write(file.getbuffer())
                        with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                            zip_ref.extractall(sub_dir)
                        for root, _, files in os.walk(sub_dir):
                            for shp in [fn for fn in files if fn.endswith('.shp')]:
                                gdfs.append(gpd.read_file(os.path.join(root, shp), on_invalid="ignore"))
                    elif file.name.endswith('.kml'):
                        kml_path = os.path.join(tmpdir, file.name)
                        with open(kml_path, "wb") as f:
                            f.write(file.getbuffer())
                        gdfs.append(gpd.read_file(kml_path, driver='KML', on_invalid="ignore"))
                    elif file.name.endswith('.shp'):
                        shp_path = os.path.join(tmpdir, file.name)
                        with open(shp_path, "wb") as f:
                            f.write(file.getbuffer())
                        gdfs.append(gpd.read_file(shp_path, on_invalid="ignore"))

                if not gdfs:
                    st.error("No se encontraron archivos vectoriales válidos (.shp o .kml).")
                    return

                todas_cols = list(dict.fromkeys([c for g in gdfs for c in g.columns if c != 'geometry']))

                st.markdown("---")
                col_m1, col_m2, col_m3 = st.columns(3)

                with col_m1:
                    SIN_DOSIS = "(Sin mapa de semilla / dosis)"
                    opciones_dosis = [SIN_DOSIS] + todas_cols
                    idx_s = next((i + 1 for i, c in enumerate(todas_cols) if any(k in c.lower() for k in ['prop', 'meta', 'dosis', 'sem'])), 0)
                    col_dosis_sel = st.selectbox("1. Columna Semilla / Dosis:", opciones_dosis, index=idx_s, key=f"{key_prefix}_dosis")
                    unidad_dosis = st.radio(
                        "Unidad de Semilla:",
                        ["Semillas / metro", "Miles de semillas / m (0.02 = 20 sem/m)", "kg / ha", "Dosis Directa"],
                        key=f"{key_prefix}_unidad"
                    )

                with col_m2:
                    SIN_UREA = "(Sin mapa de urea / fertilizante)"
                    opciones_urea = [SIN_UREA] + todas_cols
                    idx_u = next((i + 1 for i, c in enumerate(todas_cols) if any(k in c.lower() for k in ['urea', 'nitro', 'uan', 'fert', 'part'])), 0)
                    col_urea_sel = st.selectbox("2. Columna Urea / Fertilizante (Opcional):", opciones_urea, index=idx_u, key=f"{key_prefix}_urea")

                with col_m3:
                    SIN_RINDE = "(Sin mapa de rinde / Solo seguimiento)"
                    opciones_rinde = [SIN_RINDE] + todas_cols
                    idx_r = next((i + 1 for i, c in enumerate(todas_cols) if any(k in c.lower() for k in ['seco', 'rinde', 'masa', 'yield'])), 0)
                    col_rinde_sel = st.selectbox("3. Columna de Rendimiento (Opcional):", opciones_rinde, index=idx_r, key=f"{key_prefix}_rinde")

                if st.button("🚀 Procesar y Guardar Lote Definitivo", type="primary", key=f"{key_prefix}_btn_proc"):
                    with st.spinner("Generando grilla 10x10m y guardando en la nube..."):
                        base_gdf = limpiar_gdf_para_utm(gdfs[0], epsg_destino=32720)
                        if base_gdf.empty:
                            st.error("El archivo base no contiene geometrías válidas.")
                            return

                        xmin, ymin, xmax, ymax = base_gdf.total_bounds
                        if not np.all(np.isfinite([xmin, ymin, xmax, ymax])) or xmin >= xmax or ymin >= ymax:
                            st.error(f"Las coordenadas del archivo no son válidas (bounds: {xmin}, {ymin}, {xmax}, {ymax}).")
                            return

                        grid_size = 10
                        cols = np.arange(xmin, xmax, grid_size)
                        rows = np.arange(ymin, ymax, grid_size)
                        polygons = [box(x, y, x + grid_size, y + grid_size) for x in cols for y in rows]
                        grid = gpd.GeoDataFrame({'geometry': polygons}, crs=base_gdf.crs)
                        grid_clipped = gpd.clip(grid, base_gdf)

                        joined = grid_clipped.copy()
                        for idx, gdf in enumerate(gdfs):
                            gdf_utm = limpiar_gdf_para_utm(gdf, epsg_destino=32720)
                            if not gdf_utm.empty:
                                for col_idx in ['index_right', 'index_left']:
                                    if col_idx in joined.columns:
                                        joined = joined.drop(columns=[col_idx])
                                    if col_idx in gdf_utm.columns:
                                        gdf_utm = gdf_utm.drop(columns=[col_idx])
                                joined = gpd.sjoin(joined, gdf_utm, how="left", predicate="intersects", rsuffix=f"_{idx}")

                        def buscar_col(df, nombre_col):
                            if nombre_col in df.columns:
                                return nombre_col
                            matches = [c for c in df.columns if c.startswith(f"{nombre_col}_")]
                            return matches[0] if matches else None

                        tiene_rinde = col_rinde_sel != SIN_RINDE
                        col_r_real = buscar_col(joined, col_rinde_sel) if tiene_rinde else None
                        if col_r_real:
                            joined['Rinde_tn'] = pd.to_numeric(joined[col_r_real].astype(str).str.replace(',', '.'), errors='coerce').fillna(0)
                        else:
                            joined['Rinde_tn'] = np.nan
                            tiene_rinde = False

                        col_d_real = buscar_col(joined, col_dosis_sel) if col_dosis_sel != SIN_DOSIS else None
                        if col_d_real:
                            raw_dosis = pd.to_numeric(joined[col_d_real].astype(str).str.replace(',', '.'), errors='coerce').fillna(0)
                            if unidad_dosis == "Miles de semillas / m (0.02 = 20 sem/m)":
                                joined['Dosis_Procesada'] = raw_dosis * 1000.0
                            else:
                                joined['Dosis_Procesada'] = raw_dosis
                        else:
                            joined['Dosis_Procesada'] = 0.0

                        tiene_urea = col_urea_sel != SIN_UREA
                        col_u_real = buscar_col(joined, col_urea_sel) if tiene_urea else None
                        if col_u_real:
                            joined['Dosis_Urea'] = pd.to_numeric(joined[col_u_real].astype(str).str.replace(',', '.'), errors='coerce').fillna(0)
                        else:
                            joined['Dosis_Urea'] = np.nan
                            tiene_urea = False

                        folder_path = os.path.join(DATA_DIR, target_client, target_campo.replace(" ", "_"))
                        os.makedirs(folder_path, exist_ok=True)

                        base_name = target_lote.replace(' ', '_')
                        full_file_path = os.path.join(folder_path, f"{base_name}.parquet")
                        gdf_save = joined[['geometry', 'Rinde_tn', 'Dosis_Procesada', 'Dosis_Urea']].to_crs(epsg=4326)
                        gdf_save.to_parquet(full_file_path)

                        sincronizado_gh = github_subir_archivo(
                            full_file_path,
                            f"Guardar lote {target_client}/{target_campo}/{target_lote}"
                        )

                        contorno_wkt = gdf_save.geometry.unary_union.convex_hull.wkt

                        db["estructura"].setdefault(target_client, {}).setdefault(target_campo, {})[target_lote] = {
                            "archivo": full_file_path,
                            "cultivo": tipo_cultivo,
                            "contorno_wkt": contorno_wkt,
                            "tiene_rinde": tiene_rinde,
                            "tiene_urea": tiene_urea
                        }
                        guardar_db(db)

                        capas_activas = ["Contorno/Semilla"]
                        if tiene_urea:
                            capas_activas.append("Urea")
                        if tiene_rinde:
                            capas_activas.append("Rinde + Economía")

                        msg_nube = " (Respaldado en GitHub ✅)" if sincronizado_gh else " (Guardado en local)"
                        st.success(f"¡Lote '{target_lote}' guardado con: {', '.join(capas_activas)}!{msg_nube}")

# -------------------------------------------------------------
# MOTOR SATELITAL SENTINEL-2 EN VIVO (PLANETARY COMPUTER STAC)
# -------------------------------------------------------------
@st.cache_data(ttl=3600, show_spinner=False)
def buscar_fechas_sentinel(geojson_geom, fecha_inicio_str, fecha_fin_str, max_nubes=20):
    catalog = pystac_client.Client.open(
        "https://planetarycomputer.microsoft.com/api/stac/v1",
        modifier=planetary_computer.sign_inplace,
    )
    search = catalog.search(
        collections=["sentinel-2-l2a"],
        intersects=geojson_geom,
        datetime=f"{fecha_inicio_str}/{fecha_fin_str}",
        query={"eo:cloud_cover": {"lt": max_nubes}},
    )
    items = list(search.items())

    fechas_dict = {}
    for item in sorted(items, key=lambda x: x.datetime, reverse=True):
        fecha_str = item.datetime.strftime("%Y-%m-%d")
        nubes = item.properties.get("eo:cloud_cover", 0)
        if fecha_str not in fechas_dict:
            fechas_dict[fecha_str] = {
                "id": item.id,
                "fecha": fecha_str,
                "nubes": round(nubes, 1),
                "href_b04": item.assets["B04"].href,
                "href_b08": item.assets["B08"].href,
            }
    return list(fechas_dict.values())

@st.cache_data(ttl=3600, show_spinner=False)
def obtener_matriz_ndvi(href_b04, href_b08, poligono_wgs84_wkt):
    geom_wgs84 = wkt.loads(poligono_wgs84_wkt)
    gdf_poly = gpd.GeoDataFrame({"geometry": [geom_wgs84]}, crs="EPSG:4326")

    with rasterio.open(href_b04) as src_red:
        gdf_utm = gdf_poly.to_crs(src_red.crs)
        geoms_utm = [mapping(gdf_utm.geometry.iloc[0])]
        red_crop, out_transform = rio_mask(src_red, geoms_utm, crop=True)
        src_crs = src_red.crs

    with rasterio.open(href_b08) as src_nir:
        nir_crop, _ = rio_mask(src_nir, geoms_utm, crop=True)

    red = red_crop[0].astype(np.float32)
    nir = nir_crop[0].astype(np.float32)

    denom = nir + red
    ndvi = np.where(denom > 0, (nir - red) / denom, np.nan)
    ndvi = np.where((red == 0) & (nir == 0), np.nan, ndvi)

    dst_crs = rasterio.crs.CRS.from_wkt(pyproj.CRS.from_epsg(4326).to_wkt())
    height, width = ndvi.shape
    left, bottom, right, top = rasterio.transform.array_bounds(height, width, out_transform)

    dst_transform, dst_width, dst_height = calculate_default_transform(
        src_crs, dst_crs, width, height, left, bottom, right, top
    )

    ndvi_4326 = np.empty((dst_height, dst_width), dtype=np.float32)
    reproject(
        source=ndvi,
        destination=ndvi_4326,
        src_transform=out_transform,
        src_crs=src_crs,
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        resampling=Resampling.nearest,
        src_nodata=np.nan,
        dst_nodata=np.nan
    )

    lon_min = dst_transform[2]
    lat_max = dst_transform[5]
    lon_max = lon_min + dst_width * dst_transform[0]
    lat_min = lat_max + dst_height * dst_transform[4]
    bounds = [[lat_min, lon_min], [lat_max, lon_max]]

    return ndvi_4326, bounds

def renderizar_imagen_ndvi(ndvi_4326, modo_contraste="Contrastado"):
    mask_nan = np.isnan(ndvi_4326) | (ndvi_4326 < -1.0) | (ndvi_4326 > 1.0)
    validos = ndvi_4326[~mask_nan]

    if modo_contraste == "Contrastado" and len(validos) > 0:
        vmin = float(np.percentile(validos, 2))
        vmax = float(np.percentile(validos, 98))
        if vmax - vmin < 0.02:
            vmin = float(np.min(validos))
            vmax = float(np.max(validos))
    else:
        vmin, vmax = 0.15, 0.85

    rango = (vmax - vmin) if (vmax - vmin) > 0 else 0.01
    norm = np.clip((ndvi_4326 - vmin) / rango, 0, 1)
    rgba = (cm.RdYlGn(norm) * 255).astype(np.uint8)
    rgba[mask_nan, 3] = 0

    return Image.fromarray(rgba, mode="RGBA"), vmin, vmax

@st.cache_data(ttl=3600, show_spinner=False)
def calcular_serie_temporal_ndvi(fechas_lista, poligono_wgs84_wkt):
    registros = []
    for item in fechas_lista:
        try:
            mat, _ = obtener_matriz_ndvi(item["href_b04"], item["href_b08"], poligono_wgs84_wkt)
            validos = mat[~np.isnan(mat) & (mat >= -1.0) & (mat <= 1.0)]
            if len(validos) > 0:
                registros.append({
                    "Fecha": item["fecha"],
                    "NDVI Promedio": round(float(np.mean(validos)), 3),
                    "NDVI Máx (p95)": round(float(np.percentile(validos, 95)), 3),
                    "NDVI Mín (p05)": round(float(np.percentile(validos, 5)), 3),
                    "Nubes (%)": item["nubes"]
                })
        except Exception:
            continue
    if not registros:
        return pd.DataFrame()
    return pd.DataFrame(registros).sort_values("Fecha").reset_index(drop=True)

# -------------------------------------------------------------
# GENERADOR HTML DE MAPA TRIPLE SINCRONIZADO + CURSOR ESPEJO
# -------------------------------------------------------------
def generar_html_triple_mapa(gdf_lote, centro_lat, centro_lon, img_ndvi, bounds_ndvi,
                             tiene_rinde, tiene_urea, modo_ndvi, ndvi_min_pal, ndvi_max_pal,
                             col_centro='MargenUSD_ha', titulo_centro='Margen Bruto (USD/ha)'):
    buf = BytesIO()
    img_ndvi.save(buf, format="PNG")
    ndvi_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    ndvi_uri = f"data:image/png;base64,{ndvi_b64}"

    def make_color_fn(serie):
        serie_valid = serie.fillna(0)
        vmin = float(serie_valid.min())
        vmax = float(serie_valid.max())
        rango = (vmax - vmin) if (vmax - vmin) > 0 else 1.0
        def get_c(val):
            v = 0.0 if pd.isna(val) else float(val)
            pct = (v - vmin) / rango
            if pct < 0.5:
                f = pct / 0.5
                r = 231 + int((241 - 231) * f)
                g = 76 + int((196 - 76) * f)
                b = 60 + int((15 - 60) * f)
            else:
                f = (pct - 0.5) / 0.5
                r = 241 + int((39 - 241) * f)
                g = 196 + int((174 - 196) * f)
                b = 15 + int((96 - 15) * f)
            return f"#{r:02x}{g:02x}{b:02x}"
        return get_c, vmin, vmax

    color_dosis, d_min, d_max = make_color_fn(gdf_lote['Dosis_Procesada'])
    if col_centro in gdf_lote.columns and gdf_lote[col_centro].notna().any():
        color_centro, c_min, c_max = make_color_fn(gdf_lote[col_centro])
    else:
        color_centro, c_min, c_max = color_dosis, d_min, d_max

    gdf_tmp = gdf_lote[['geometry', 'Dosis_Procesada']].copy()
    gdf_tmp['Dosis_Procesada'] = gdf_tmp['Dosis_Procesada'].fillna(0).round(2)
    gdf_tmp['c_dosis'] = gdf_lote['Dosis_Procesada'].apply(color_dosis)

    if tiene_urea and 'Dosis_Urea' in gdf_lote.columns:
        gdf_tmp['Dosis_Urea'] = gdf_lote['Dosis_Urea'].fillna(0).round(1)
    else:
        gdf_tmp['Dosis_Urea'] = 0.0

    if tiene_rinde:
        gdf_tmp['Rinde_tn'] = gdf_lote['Rinde_tn'].fillna(0).round(2)
        gdf_tmp['MargenUSD_ha'] = gdf_lote['MargenUSD_ha'].fillna(0).round(2)
        gdf_tmp['c_centro'] = gdf_lote[col_centro].apply(color_centro)
    else:
        gdf_tmp['Rinde_tn'] = 0.0
        gdf_tmp['MargenUSD_ha'] = 0.0
        gdf_tmp['c_centro'] = gdf_lote[col_centro].apply(color_centro) if col_centro in gdf_lote.columns else gdf_tmp['c_dosis']

    geojson_str = gdf_tmp.to_json()

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8" />
      <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
      <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
      <style>
        body {{ margin: 0; padding: 0; background: #0e1117; font-family: sans-serif; }}
        .grid-3 {{ display: flex; gap: 6px; width: 100%; height: 480px; }}
        .panel {{ flex: 1; position: relative; border-radius: 6px; overflow: hidden; border: 1px solid #333; }}
        .map {{ width: 100%; height: 100%; }}
        .badge {{
          position: absolute; top: 8px; left: 50%; transform: translateX(-50%);
          z-index: 1000; background: rgba(15, 23, 42, 0.85); color: #fff;
          padding: 4px 10px; border-radius: 4px; font-size: 12px; font-weight: bold;
          pointer-events: none; border: 1px solid #475569; white-space: nowrap;
        }}
        .legend {{
          position: absolute; bottom: 12px; right: 10px; z-index: 1000;
          background: rgba(20, 20, 20, 0.88); color: #fff; padding: 5px 8px;
          border-radius: 4px; font-size: 10px; width: 145px; border: 1px solid #555;
        }}
        .bar {{ height: 8px; border-radius: 2px; margin: 3px 0; background: linear-gradient(to right, #e74c3c, #f1c40f, #27ae60); }}
        .vals {{ display: flex; justify-content: space-between; }}
      </style>
    </head>
    <body>
      <div class="grid-3">
        <div class="panel">
          <div class="badge">1. Prescripción Semilla</div>
          <div id="map1" class="map"></div>
          <div class="legend">
            <b>Semilla / Dosis</b>
            <div class="bar"></div>
            <div class="vals"><span>{d_min:.1f}</span><span>{d_max:.1f}</span></div>
          </div>
        </div>
        <div class="panel">
          <div class="badge">2. {titulo_centro}</div>
          <div id="map2" class="map"></div>
          <div class="legend">
            <b>{titulo_centro}</b>
            <div class="bar"></div>
            <div class="vals"><span>{c_min:.1f}</span><span>{c_max:.1f}</span></div>
          </div>
        </div>
        <div class="panel">
          <div class="badge">3. NDVI {modo_ndvi}</div>
          <div id="map3" class="map"></div>
          <div class="legend">
            <b>NDVI {modo_ndvi}</b>
            <div class="bar" style="background: linear-gradient(to right, #a50026, #fee08b, #006837);"></div>
            <div class="vals"><span>{ndvi_min_pal:.2f}</span><span>{ndvi_max_pal:.2f}</span></div>
          </div>
        </div>
      </div>

      <script>
        var center = [{centro_lat}, {centro_lon}];
        var tileUrl = 'https://mt1.google.com/vt/lyrs=y&x={{x}}&y={{y}}&z={{z}}';
        var geoData = {geojson_str};
        var colCentro = '{col_centro}';
        var tieneRinde = {'true' if tiene_rinde else 'false'};
        var tieneUrea = {'true' if tiene_urea else 'false'};

        var m1 = L.map('map1', {{ center: center, zoom: 15, zoomControl: true }});
        var m2 = L.map('map2', {{ center: center, zoom: 15, zoomControl: false }});
        var m3 = L.map('map3', {{ center: center, zoom: 15, zoomControl: false }});

        L.tileLayer(tileUrl, {{ maxZoom: 20 }}).addTo(m1);
        L.tileLayer(tileUrl, {{ maxZoom: 20 }}).addTo(m2);
        L.tileLayer(tileUrl, {{ maxZoom: 20 }}).addTo(m3);

        L.geoJSON(geoData, {{
          style: function(f) {{
            return {{ fillColor: f.properties.c_dosis, color: '#000', weight: 0.1, fillOpacity: 0.65 }};
          }},
          onEachFeature: function(f, layer) {{
            layer.bindTooltip('Semilla / Dosis: ' + f.properties.Dosis_Procesada.toFixed(1));
          }}
        }}).addTo(m1);

        L.geoJSON(geoData, {{
          style: function(f) {{
            return {{ fillColor: f.properties.c_centro, color: '#000', weight: 0.1, fillOpacity: 0.65 }};
          }},
          onEachFeature: function(f, layer) {{
            if (colCentro === 'Dosis_Urea') {{
              layer.bindTooltip('Urea: ' + f.properties.Dosis_Urea.toFixed(1) + ' kg/ha');
            }} else if (tieneRinde) {{
              var txt = 'Rinde: ' + f.properties.Rinde_tn + ' tn/ha<br>Margen: $' + f.properties.MargenUSD_ha;
              if (tieneUrea) txt += '<br>Urea: ' + f.properties.Dosis_Urea.toFixed(1) + ' kg/ha';
              layer.bindTooltip(txt);
            }} else {{
              layer.bindTooltip('Semilla / Dosis: ' + f.properties.Dosis_Procesada.toFixed(1));
            }}
          }}
        }}).addTo(m2);

        L.imageOverlay('{ndvi_uri}', {bounds_ndvi}, {{ opacity: 0.88 }}).addTo(m3);

        var maps = [m1, m2, m3];
        var syncing = false;
        maps.forEach(function(src) {{
          src.on('move', function() {{
            if (syncing) return;
            syncing = true;
            var c = src.getCenter();
            var z = src.getZoom();
            maps.forEach(function(dst) {{
              if (dst !== src) dst.setView(c, z, {{ animate: false }});
            }});
            syncing = false;
          }});
        }});

        var mkOpts = {{ radius: 7, color: '#fff', weight: 2, fillColor: '#ff1744', fillOpacity: 0.95, interactive: false }};
        var markers = [L.circleMarker([0,0], mkOpts), L.circleMarker([0,0], mkOpts), L.circleMarker([0,0], mkOpts)];

        maps.forEach(function(src, idx) {{
          src.on('mousemove', function(e) {{
            maps.forEach(function(dst, j) {{
              if (j !== idx) {{
                if (!dst.hasLayer(markers[j])) markers[j].addTo(dst);
                markers[j].setLatLng(e.latlng);
              }}
            }});
          }});
          src.on('mouseout', function() {{
            markers.forEach(function(mk, j) {{
              if (maps[j].hasLayer(mk)) maps[j].removeLayer(mk);
            }});
          }});
        }});
      </script>
    </body>
    </html>
    """

# -------------------------------------------------------------
# LOGIN Y CONTROL DE SESIÓN
# -------------------------------------------------------------
if 'logged_in' not in st.session_state:
    st.session_state.logged_in = False
if 'user' not in st.session_state:
    st.session_state.user = None

def login():
    st.title("🌾 Geoportal Económico | División Agropecuaria")
    st.subheader("Acceso a la Plataforma")
    with st.form("login_form"):
        user_input = st.text_input("Usuario")
        pass_input = st.text_input("Contraseña", type="password")
        if st.form_submit_button("Ingresar"):
            user_clean = user_input.strip().lower()
            if user_clean in db["usuarios"] and db["usuarios"][user_clean]["password"] == pass_input:
                st.session_state.logged_in = True
                st.session_state.user = user_clean
                st.session_state.user_data = db["usuarios"][user_clean]
                st.rerun()
            else:
                st.error("Usuario o contraseña incorrectos.")

if not st.session_state.logged_in:
    login()
    st.stop()

# -------------------------------------------------------------
# SIDEBAR - BRANDING Y USUARIO
# -------------------------------------------------------------
if os.path.exists("imagen.png"):
    st.sidebar.image(Image.open("imagen.png"), width=130)
else:
    st.sidebar.title("🌱 División Agropecuaria")

user_info = st.session_state.user_data
st.sidebar.markdown(f"**Usuario:** {user_info['nombre']}")
st.sidebar.caption(f"Rol: {'Administrador' if user_info['role'] == 'admin' else 'Cliente'}")

tok_ok, repo_ok, _ = get_github_config()
if tok_ok:
    st.sidebar.caption(f"☁️ GitHub Sync: `{repo_ok}`")
else:
    st.sidebar.caption("💾 Modo local (sin Secrets de GitHub)")

if st.sidebar.button("Cerrar Sesión"):
    st.session_state.logged_in = False
    st.session_state.user = None
    st.rerun()

st.sidebar.markdown("---")

# -------------------------------------------------------------
# PANEL DE ADMINISTRADOR
# -------------------------------------------------------------
if user_info['role'] == 'admin':
    st.title("👨‍💼 Panel de Administración | División Agropecuaria")
    tab1, tab2 = st.tabs(["📤 Cargar / Procesar Lote", "👤 Gestión de Clientes y Campos"])

    with tab2:
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Crear Nuevo Cliente**")
            new_user = st.text_input("Usuario Cliente").strip().lower()
            new_pass = st.text_input("Contraseña Cliente", value="123456")
            new_nombre = st.text_input("Nombre Completo / Empresa")
            if st.button("Crear Cliente"):
                if new_user and new_user not in db["usuarios"]:
                    db["usuarios"][new_user] = {"password": new_pass, "role": "client", "nombre": new_nombre}
                    db["estructura"][new_user] = {}
                    guardar_db(db)
                    st.success(f"Cliente '{new_nombre}' creado y sincronizado.")
                    st.rerun()
        with c2:
            st.markdown("**Agregar Campo a Cliente**")
            clientes_list = [u for u, d in db["usuarios"].items() if d["role"] == "client"]
            if clientes_list:
                client_sel = st.selectbox("Seleccionar Cliente:", clientes_list)
                new_campo = st.text_input("Nombre del Campo (ej: La Clotilde)")
                if st.button("Agregar Campo"):
                    if new_campo and new_campo not in db["estructura"][client_sel]:
                        db["estructura"][client_sel][new_campo] = {}
                        guardar_db(db)
                        st.success(f"Campo '{new_campo}' agregado y sincronizado.")
                        st.rerun()

    with tab1:
        st.subheader("Procesar y Guardar Mapa de Lote")
        clientes_disponibles = [u for u, d in db["usuarios"].items() if d["role"] == "client"]
        if not clientes_disponibles:
            st.warning("Crea un cliente primero.")
            st.stop()

        col_a, col_b = st.columns(2)
        with col_a:
            target_client = st.selectbox("Cliente Destino:", clientes_disponibles)
        with col_b:
            campos_del_cliente = list(db["estructura"].get(target_client, {}).keys())
            if not campos_del_cliente:
                st.warning("Agrega un campo a este cliente primero.")
                st.stop()
            target_campo = st.selectbox("Campo:", campos_del_cliente)

        render_formulario_carga(target_client, target_campo, key_prefix="adm")

# -------------------------------------------------------------
# VISTA DEL CLIENTE (VISOR TRIPLE + PESTAÑA PARA AGREGAR LOTES)
# -------------------------------------------------------------
else:
    st.title("🌾 Visor Económico y Satelital en Vivo")
    st.markdown("**División Agropecuaria** | *Monitoreo satelital Sentinel-2 y análisis por píxel.*")

    client_id = st.session_state.user
    estructura_cliente = db["estructura"].get(client_id, {})

    tab_visor, tab_cargar = st.tabs(["🛰️ Mis Lotes y Comparador", "➕ Agregar mi propio lote"])

    with tab_cargar:
        st.subheader("Subí o dibujá tus propios lotes para monitoreo satelital")
        st.caption("Todo lo que cargues acá queda guardado de forma privada solo en tu cuenta.")

        col_cc1, col_cc2 = st.columns(2)
        with col_cc1:
            campos_mios = list(estructura_cliente.keys())
            opcion_nuevo = "➕ Crear nuevo campo..."
            campo_elegido = st.selectbox("Seleccionar Campo:", campos_mios + [opcion_nuevo], key="cli_campo_sel")
        with col_cc2:
            if campo_elegido == opcion_nuevo:
                nuevo_campo_cli = st.text_input("Nombre del nuevo campo:", key="cli_new_campo").strip()
                if st.button("Crear Campo", key="cli_btn_campo") and nuevo_campo_cli:
                    if nuevo_campo_cli not in estructura_cliente:
                        db["estructura"].setdefault(client_id, {})[nuevo_campo_cli] = {}
                        guardar_db(db)
                        st.success(f"Campo '{nuevo_campo_cli}' creado.")
                        st.rerun()
                campo_destino_cli = nuevo_campo_cli
            else:
                campo_destino_cli = campo_elegido

        if campo_destino_cli and campo_destino_cli in db["estructura"].get(client_id, {}):
            render_formulario_carga(client_id, campo_destino_cli, key_prefix="cli")
        elif campo_elegido == opcion_nuevo:
            st.info("Escribí el nombre de tu campo y tocá 'Crear Campo' para poder cargar o dibujar el lote.")

    with tab_visor:
        if not estructura_cliente:
            st.info("Aún no tenés campos cargados. Usá la pestaña **➕ Agregar mi propio lote** para subir o dibujar el primero.")
            st.stop()

        st.sidebar.header("📁 Selección de Campo y Lote")
        campo_sel = st.sidebar.selectbox("Campo:", list(estructura_cliente.keys()))
        lotes_disponibles = estructura_cliente.get(campo_sel, {})
        if not lotes_disponibles:
            st.warning(f"El campo '{campo_sel}' no tiene lotes cargados.")
            st.stop()

        lote_sel = st.sidebar.selectbox("Lote:", list(lotes_disponibles.keys()))
        info_lote = lotes_disponibles[lote_sel]
        cultivo = info_lote["cultivo"]

        file_path = info_lote["archivo"]
        if not os.path.exists(file_path):
            with st.spinner("Descargando datos del lote desde la nube..."):
                github_descargar_archivo(file_path)

        if os.path.exists(file_path):
            gdf_lote = gpd.read_parquet(file_path)
            tiene_rinde = info_lote.get("tiene_rinde", False) or (gdf_lote['Rinde_tn'].notna().any() and (gdf_lote['Rinde_tn'].fillna(0) > 0).any())
            tiene_urea = (
                'Dosis_Urea' in gdf_lote.columns
                and (info_lote.get("tiene_urea", False) or (gdf_lote['Dosis_Urea'].notna().any() and (gdf_lote['Dosis_Urea'].fillna(0) > 0).any()))
            )

            st.sidebar.markdown("---")
            st.sidebar.header("💰 Parámetros Financieros")

            if tiene_rinde:
                precio_grano = st.sidebar.number_input("Precio Grano (USD/tn)", value=320.0 if cultivo == "Soja" else (180.0 if cultivo == "Maíz" else 210.0))
                costo_fijo = st.sidebar.number_input("Costo Fijo (USD/ha)", value=200.0)
                urea_serie = gdf_lote['Dosis_Urea'].fillna(0) if tiene_urea else 0.0

                if cultivo == "Soja":
                    costo_semilla_kg = st.sidebar.number_input("Costo Semilla (USD/kg)", value=1.08)
                    pms_g = st.sidebar.number_input("PMS (g)", value=155.0)
                    dist_surco = st.sidebar.number_input("Distancia surcos (m)", value=0.42)
                    sem_ha = gdf_lote['Dosis_Procesada'] * (10000.0 / dist_surco)
                    costo_sem_ha = (sem_ha * (pms_g / 1000.0) / 1000.0) * costo_semilla_kg
                    ingreso_ha = gdf_lote['Rinde_tn'] * precio_grano
                    margen_ha = ingreso_ha - costo_sem_ha - costo_fijo
                elif cultivo == "Maíz":
                    costo_bolsa = st.sidebar.number_input("Costo Bolsa Maíz (USD)", value=220.0)
                    costo_urea_tn = st.sidebar.number_input("Costo Urea (USD/tn)", value=550.0)
                    costo_sem_ha = costo_bolsa
                    costo_urea_ha = (urea_serie / 1000.0) * costo_urea_tn if tiene_urea else 0.0
                    ingreso_ha = gdf_lote['Rinde_tn'] * precio_grano
                    margen_ha = ingreso_ha - costo_sem_ha - costo_urea_ha - costo_fijo
                else:
                    costo_semilla_trigo_kg = st.sidebar.number_input("Costo Semilla Trigo (USD/kg)", value=0.60)
                    costo_urea_trigo_tn = st.sidebar.number_input("Costo Urea (USD/tn)", value=550.0)
                    costo_sem_ha = 120.0 * costo_semilla_trigo_kg
                    costo_urea_ha = (urea_serie / 1000.0) * costo_urea_trigo_tn if tiene_urea else 0.0
                    ingreso_ha = gdf_lote['Rinde_tn'] * precio_grano
                    margen_ha = ingreso_ha - costo_sem_ha - costo_urea_ha - costo_fijo

                gdf_lote['MargenUSD_ha'] = margen_ha.round(2)
                gdf_lote['IngresoUSD_ha'] = ingreso_ha.round(2)

                st.subheader(f"📍 {campo_sel} — {lote_sel} ({cultivo})")
                c1, c2, c3 = st.columns(3)
                c1.metric("Margen Bruto Promedio", f"{gdf_lote['MargenUSD_ha'].mean():.2f} USD/ha")
                c2.metric("Rendimiento Promedio", f"{gdf_lote['Rinde_tn'].mean():.2f} tn/ha")
                c3.metric("Ingreso Promedio", f"{gdf_lote['IngresoUSD_ha'].mean():.2f} USD/ha")
            else:
                st.sidebar.info("Este lote está en **Seguimiento de Campaña** (sin mapa de rinde cargado aún).")
                st.subheader(f"📍 {campo_sel} — {lote_sel} ({cultivo}) — Modo Seguimiento")
                if tiene_urea:
                    c1, c2, c3 = st.columns(3)
                    c1.metric("Semilla Promedio", f"{gdf_lote['Dosis_Procesada'].mean():.2f}")
                    c2.metric("Urea Promedio", f"{gdf_lote['Dosis_Urea'].mean():.1f} kg/ha")
                    c3.metric("Estado del Lote", "En campaña (Sin rinde)")
                else:
                    c1, c2 = st.columns(2)
                    c1.metric("Semilla / Dosis Promedio", f"{gdf_lote['Dosis_Procesada'].mean():.2f}")
                    c2.metric("Estado del Lote", "En campaña (Sin rinde)")

            centro_lat = float(gdf_lote.geometry.centroid.y.mean())
            centro_lon = float(gdf_lote.geometry.centroid.x.mean())

            st.markdown("---")
            st.subheader("🛰️ Calendario Satelital Sentinel-2 & Comparador Sincronizado")

            col_f1, col_f2, col_f3 = st.columns([1, 1, 2])
            with col_f1:
                fecha_desde = st.date_input("Buscar imágenes desde:", value=datetime.now() - timedelta(days=180))
            with col_f2:
                fecha_hasta = st.date_input("Hasta:", value=datetime.now())
            with col_f3:
                max_nubes = st.slider("Nubosidad máxima permitida (%):", 0, 50, 15)

            contorno_wkt = info_lote.get("contorno_wkt") or gdf_lote.geometry.unary_union.convex_hull.wkt
            geom_poly = wkt.loads(contorno_wkt)
            geojson_query = mapping(geom_poly)

            with st.spinner("Consultando pasadas del satélite Sentinel-2 sobre el lote..."):
                fechas_sentinel = buscar_fechas_sentinel(
                    geojson_query,
                    fecha_desde.strftime("%Y-%m-%d"),
                    fecha_hasta.strftime("%Y-%m-%d"),
                    max_nubes
                )

            if fechas_sentinel:
                col_s1, col_s2 = st.columns([2, 2])
                with col_s1:
                    opciones_fechas = [f"📅 {f['fecha']}  |  ☁️ Nubes: {f['nubes']}%" for f in fechas_sentinel]
                    seleccion_str = st.selectbox("Seleccioná la fecha de pasada satelital:", opciones_fechas)
                    idx_sel = opciones_fechas.index(seleccion_str)
                    item_sat = fechas_sentinel[idx_sel]
                with col_s2:
                    modo_ndvi = st.radio(
                        "Paleta de visualización NDVI:",
                        ["Contrastado", "Estándar"],
                        captions=["Escalado al mín/máx real del lote", "Escala fija global (0.15 a 0.85)"],
                        horizontal=True
                    )

                with st.spinner(f"Calculando NDVI ({modo_ndvi}) del {item_sat['fecha']}..."):
                    matriz_ndvi, bounds_ndvi = obtener_matriz_ndvi(
                        item_sat["href_b04"],
                        item_sat["href_b08"],
                        contorno_wkt
                    )
                    img_ndvi, ndvi_min_pal, ndvi_max_pal = renderizar_imagen_ndvi(matriz_ndvi, modo_contraste=modo_ndvi)

                if tiene_rinde:
                    opciones_centro = ["Margen Bruto (USD/ha)", "Rendimiento (tn/ha)"]
                    if tiene_urea:
                        opciones_centro.append("Urea (kg/ha)")
                    capa_centro_opcion = st.radio("Mapa central (2):", opciones_centro, horizontal=True)
                    if "Margen" in capa_centro_opcion:
                        col_c = 'MargenUSD_ha'
                    elif "Rendimiento" in capa_centro_opcion:
                        col_c = 'Rinde_tn'
                    else:
                        col_c = 'Dosis_Urea'
                    tit_c = capa_centro_opcion
                elif tiene_urea:
                    col_c = 'Dosis_Urea'
                    tit_c = "Urea (kg/ha)"
                else:
                    col_c = 'Dosis_Procesada'
                    tit_c = "Dosis / Prescripción"

                st.caption("Mové o hacé zoom en cualquiera de los 3 mapas: todos se sincronizan y muestran el cursor espejo rojo en el mismo punto.")

                html_triple = generar_html_triple_mapa(
                    gdf_lote, centro_lat, centro_lon, img_ndvi, bounds_ndvi,
                    tiene_rinde, tiene_urea, modo_ndvi, ndvi_min_pal, ndvi_max_pal,
                    col_centro=col_c, titulo_centro=tit_c
                )
                components.html(html_triple, height=500, scrolling=False)

                if tiene_rinde:
                    st.markdown("---")
                    st.subheader("📊 Análisis Económico por Rango de Dosis / Ambiente")
                    gdf_eco = gdf_lote.copy()
                    if gdf_eco['Dosis_Procesada'].nunique() > 6:
                        gdf_eco['Ambiente'] = pd.qcut(gdf_eco['Dosis_Procesada'], q=3, duplicates='drop').astype(str)
                    else:
                        gdf_eco['Ambiente'] = gdf_eco['Dosis_Procesada'].round(1).astype(str)

                    agg_dict = {
                        'Pixeles': ('Rinde_tn', 'count'),
                        'Dosis_Prom': ('Dosis_Procesada', 'mean'),
                        'Rinde_Prom_tn': ('Rinde_tn', 'mean'),
                        'Margen_Prom_USD_ha': ('MargenUSD_ha', 'mean')
                    }
                    if tiene_urea:
                        agg_dict['Urea_Prom_kg_ha'] = ('Dosis_Urea', 'mean')

                    resumen = gdf_eco.groupby('Ambiente', observed=True).agg(**agg_dict).reset_index()
                    resumen['Superficie_ha'] = (resumen['Pixeles'] * 0.01).round(2)
                    resumen['Margen_Total_USD'] = (resumen['Superficie_ha'] * resumen['Margen_Prom_USD_ha']).round(0)

                    cols_mostrar = ['Ambiente', 'Superficie_ha', 'Dosis_Prom']
                    if tiene_urea:
                        cols_mostrar.append('Urea_Prom_kg_ha')
                    cols_mostrar += ['Rinde_Prom_tn', 'Margen_Prom_USD_ha', 'Margen_Total_USD']
                    resumen = resumen[cols_mostrar]

                    st.dataframe(resumen, use_container_width=True, hide_index=True)

                st.markdown("---")
                st.subheader("📈 Evolución del NDVI en la Campaña")
                if st.button("Calcular curva histórica NDVI de las fechas encontradas"):
                    with st.spinner("Calculando estadística NDVI para cada pasada satelital..."):
                        df_evol = calcular_serie_temporal_ndvi(fechas_sentinel, contorno_wkt)
                    if not df_evol.empty:
                        st.line_chart(df_evol.set_index("Fecha")[["NDVI Mín (p05)", "NDVI Promedio", "NDVI Máx (p95)"]])
                        st.dataframe(df_evol, use_container_width=True, hide_index=True)
                        csv_bytes = df_evol.to_csv(index=False).encode("utf-8")
                        st.download_button(
                            "⬇️ Descargar Evolución NDVI (.csv)",
                            data=csv_bytes,
                            file_name=f"evolucion_ndvi_{lote_sel.replace(' ', '_')}.csv",
                            mime="text/csv"
                        )
                    else:
                        st.warning("No se pudieron extraer valores válidos de NDVI para esas fechas.")
            else:
                st.info("No se encontraron imágenes Sentinel-2 libres de nubes en el rango de fechas seleccionado. Ampliá las fechas o el porcentaje de nubes.")
        else:
            st.error("No se encontró el archivo del lote ni en el servidor ni en GitHub.")
