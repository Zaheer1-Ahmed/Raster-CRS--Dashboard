# src/app.py
import io
import os
import uuid
import tempfile
import base64
from dataclasses import dataclass

import numpy as np
import streamlit as st
import rasterio
from rasterio.warp import calculate_default_transform, reproject, transform_bounds
from rasterio.enums import Resampling
from rasterio.errors import RasterioIOError
import matplotlib.cm as cm

import folium
from streamlit_folium import st_folium

from pyproj.database import query_crs_info


st.set_page_config(page_title="Raster CRS Fix + Reproject Dashboard", layout="wide")

# -----------------------
# UI polish (simple + clean)
# -----------------------
st.markdown(
    """
<style>
/* main spacing */
.block-container {padding-top: 1.0rem; padding-bottom: 1.25rem;}

/* headings */
h1 {letter-spacing: 0.2px;}
h2, h3 {margin-top: 0.6rem;}

/* sidebar */
section[data-testid="stSidebar"] {padding-top: 0.25rem;}
section[data-testid="stSidebar"] .stMarkdown p {opacity: 0.9;}

/* info boxes */
div[data-testid="stAlert"] {border-radius: 12px;}
</style>
""",
    unsafe_allow_html=True,
)


@dataclass
class ReprojectResult:
    out_path: str
    out_crs: str
    out_width: int
    out_height: int


def _safe_epsg_to_crs(epsg: int) -> str:
    return f"EPSG:{int(epsg)}"


# -----------------------
# EPSG list utilities
# -----------------------
@st.cache_data(show_spinner=False)
def load_epsg_crs_labels() -> list[str]:
    """
    Full EPSG list labels like:
      'EPSG:4326 | WGS 84'
      'EPSG:3857 | WGS 84 / Pseudo-Mercator'
    Selectbox is searchable by typing inside it.
    """
    infos = query_crs_info(auth_name="EPSG")
    labels = []
    for info in infos:
        code = getattr(info, "code", None)
        name = getattr(info, "name", None)
        if code is None or name is None:
            continue
        labels.append(f"EPSG:{code} | {name}")
    labels.sort(key=lambda s: int(s.split("|")[0].split(":")[1]))
    return labels


def label_to_epsg(label: str) -> int:
    return int(label.split("|")[0].strip().split(":")[1])


def epsg_to_label(epsg: int, labels: list[str]) -> str | None:
    prefix = f"EPSG:{int(epsg)} |"
    for s in labels:
        if s.startswith(prefix):
            return s
    return None


# -----------------------
# Safety: bounds transform (prevents densify errors)
# -----------------------
def safe_transform_bounds(src_crs: str, dst_crs: str, bounds: rasterio.coords.BoundingBox) -> tuple[float, float, float, float]:
    left, bottom, right, top = bounds.left, bounds.bottom, bounds.right, bounds.top
    try:
        return transform_bounds(src_crs, dst_crs, left, bottom, right, top, densify_pts=21)
    except Exception:
        return transform_bounds(src_crs, dst_crs, left, bottom, right, top, densify_pts=0)


def crs_bounds_sanity_check(src_crs: str, bounds: rasterio.coords.BoundingBox) -> tuple[bool, str]:
    left, bottom, right, top = bounds.left, bounds.bottom, bounds.right, bounds.top
    if src_crs.upper() == "EPSG:4326":
        ok = (-180 <= left <= 180) and (-180 <= right <= 180) and (-90 <= bottom <= 90) and (-90 <= top <= 90)
        if not ok:
            return False, (
                "You selected EPSG:4326 (degrees), but the raster bounds look like projected meters. "
                "Choose the real projected source CRS (for Germany often EPSG:25833 or EPSG:32633; sometimes EPSG:3857)."
            )
    return True, ""


# -----------------------
# Raster preview utilities
# -----------------------
def _read_first_band(src: rasterio.io.DatasetReader) -> np.ndarray:
    band = src.read(1, masked=True)
    return np.asarray(band.filled(np.nan), dtype=np.float32)


def _normalize_to_uint8(arr: np.ndarray) -> np.ndarray:
    finite = np.isfinite(arr)
    if not np.any(finite):
        return np.zeros(arr.shape, dtype=np.uint8)

    vmin = np.nanpercentile(arr[finite], 2)
    vmax = np.nanpercentile(arr[finite], 98)

    if not np.isfinite(vmin) or not np.isfinite(vmax) or vmax <= vmin:
        vmin = float(np.nanmin(arr[finite]))
        vmax = float(np.nanmax(arr[finite]))
        if not np.isfinite(vmax) or vmax <= vmin:
            vmax = vmin + 1.0

    scaled = (arr - vmin) / (vmax - vmin)
    scaled = np.clip(scaled, 0.0, 1.0)
    return (scaled * 255.0).astype(np.uint8)


def _downsample_nearest(arr: np.ndarray, max_side: int = 900) -> np.ndarray:
    h, w = arr.shape[:2]
    scale = max(h / max_side, w / max_side, 1.0)
    if scale <= 1.0:
        return arr

    new_h = max(1, int(h / scale))
    new_w = max(1, int(w / scale))

    ys = (np.linspace(0, h - 1, new_h)).astype(int)
    xs = (np.linspace(0, w - 1, new_w)).astype(int)
    return arr[np.ix_(ys, xs)]


def _array_to_png_bytes(arr_u8: np.ndarray, cmap_name: str = "viridis") -> bytes:
    cmap = cm.get_cmap(cmap_name)
    rgba = cmap(arr_u8 / 255.0, bytes=True)  # uint8 RGBA

    from PIL import Image

    bio = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(bio, format="PNG")
    return bio.getvalue()


def raster_preview_overlay_dataurl_and_bounds_wgs84(in_path: str, src_crs: str) -> tuple[str, list]:
    with rasterio.open(in_path) as src:
        west, south, east, north = safe_transform_bounds(src_crs, "EPSG:4326", src.bounds)
        bounds = [[south, west], [north, east]]

        arr = _read_first_band(src)
        arr_u8 = _normalize_to_uint8(arr)
        arr_u8 = _downsample_nearest(arr_u8, max_side=900)

        dst_h, dst_w = arr_u8.shape
        dst_transform = rasterio.transform.from_bounds(west, south, east, north, dst_w, dst_h)
        dst = np.zeros((dst_h, dst_w), dtype=np.uint8)

        sx = src.width / dst_w
        sy = src.height / dst_h
        src_transform_preview = src.transform * rasterio.Affine.scale(sx, sy)

        reproject(
            source=arr_u8,
            destination=dst,
            src_transform=src_transform_preview,
            src_crs=src_crs,
            dst_transform=dst_transform,
            dst_crs="EPSG:4326",
            resampling=Resampling.bilinear,
        )

        png_bytes = _array_to_png_bytes(dst, cmap_name="viridis")
        b64 = base64.b64encode(png_bytes).decode("utf-8")
        return f"data:image/png;base64,{b64}", bounds


# -----------------------
# Reprojection (auto resampling)
# -----------------------
def _auto_resampling_for_export(src: rasterio.io.DatasetReader) -> Resampling:
    try:
        cm_ = src.colormap(1)
        if cm_:
            return Resampling.nearest
    except Exception:
        pass

    try:
        dt = np.dtype(src.dtypes[0])
        if dt.kind in ("i", "u"):
            return Resampling.nearest
    except Exception:
        pass

    return Resampling.bilinear


def reproject_to_geotiff(in_path: str, out_path: str, src_crs: str, dst_crs: str) -> ReprojectResult:
    with rasterio.open(in_path) as src:
        ok, msg = crs_bounds_sanity_check(src_crs, src.bounds)
        if not ok:
            raise ValueError(msg)

        # early bounds check so you get a clean error when CRS assumption is wrong
        try:
            _ = safe_transform_bounds(src_crs, dst_crs, src.bounds)
        except Exception as e:
            raise ValueError(
                "Bounds cannot be transformed with the selected source CRS. "
                "This usually means the assumed source CRS is wrong for this file. "
                f"Details: {e}"
            )

        resampling = _auto_resampling_for_export(src)

        transform, width, height = calculate_default_transform(
            src_crs, dst_crs, src.width, src.height, *src.bounds
        )

        profile = src.profile.copy()
        profile.update(
            crs=dst_crs,
            transform=transform,
            width=width,
            height=height,
            driver="GTiff",
            tiled=True,
            compress="deflate",
            predictor=2,
            BIGTIFF="IF_SAFER",
        )

        with rasterio.open(out_path, "w", **profile) as dst:
            for i in range(1, src.count + 1):
                reproject(
                    source=rasterio.band(src, i),
                    destination=rasterio.band(dst, i),
                    src_transform=src.transform,
                    src_crs=src_crs,
                    dst_transform=transform,
                    dst_crs=dst_crs,
                    resampling=resampling,
                )

    with rasterio.open(out_path) as out_ds:
        return ReprojectResult(
            out_path=out_path,
            out_crs=str(out_ds.crs),
            out_width=out_ds.width,
            out_height=out_ds.height,
        )


# -----------------------
# Session state
# -----------------------
if "tmp_dir" not in st.session_state:
    st.session_state.tmp_dir = tempfile.mkdtemp(prefix="rasterdash_")

if "in_path" not in st.session_state:
    st.session_state.in_path = None

if "out_path" not in st.session_state:
    st.session_state.out_path = None

if "out_meta" not in st.session_state:
    st.session_state.out_meta = None

if "uploaded_name" not in st.session_state:
    st.session_state.uploaded_name = None


# -----------------------
# App title
# -----------------------
st.markdown(
    "<h1 style='margin-bottom:0.2rem;'>Raster CRS Fix and Reproject</h1>"
    "<p style='opacity:0.85; margin-top:0;'>Upload a GeoTIFF, choose Source and Target CRS, preview on map, then export.</p>",
    unsafe_allow_html=True,
)

# -----------------------
# Sidebar controls (simpler UI)
# -----------------------
st.sidebar.markdown("### Settings")

uploaded = st.sidebar.file_uploader("Upload GeoTIFF (.tif/.tiff)", type=["tif", "tiff"])
if not uploaded:
    st.info("Upload a GeoTIFF from the sidebar to start.")
    st.stop()

upload_sig = (uploaded.name, uploaded.size)
if st.session_state.get("upload_sig") != upload_sig:
    st.session_state.upload_sig = upload_sig
    st.session_state.out_path = None
    st.session_state.out_meta = None
    st.session_state.uploaded_name = uploaded.name

    st.session_state.in_path = os.path.join(
        st.session_state.tmp_dir, f"input_{uuid.uuid4().hex}.tif"
    )
    with open(st.session_state.in_path, "wb") as f:
        f.write(uploaded.getbuffer())

in_path = st.session_state.in_path

try:
    with rasterio.open(in_path) as src:
        detected_crs = src.crs
        detected_epsg = src.crs.to_epsg() if src.crs else None
        bounds_tuple = (src.bounds.left, src.bounds.bottom, src.bounds.right, src.bounds.top)
        info_dict = {
            "Bands": src.count,
            "Width": src.width,
            "Height": src.height,
            "Driver": src.driver,
            "Detected CRS": str(detected_crs) if detected_crs else None,
            "Detected EPSG": int(detected_epsg) if detected_epsg else None,
            "Bounds": bounds_tuple,
            "DType (band 1)": str(src.dtypes[0]) if src.count >= 1 else None,
        }
except RasterioIOError as e:
    st.error(f"Could not read raster: {e}")
    st.stop()

# CRS selection: keep it simple (Common list + optional full list)
epsg_labels_all = load_epsg_crs_labels()

COMMON_CRS = [
    4326,   # WGS84
    3857,   # Web Mercator
    25833,  # ETRS89 / UTM 33N (Germany)
    32633,  # WGS84 / UTM 33N
    25832,  # ETRS89 / UTM 32N
    32632,  # WGS84 / UTM 32N
    31467,  # DHDN / GK 3
    31468,  # DHDN / GK 4
    3035,   # LAEA Europe
    6933,   # EASE-Grid 2.0 Global
]
common_labels = [epsg_to_label(e, epsg_labels_all) for e in COMMON_CRS]
common_labels = [x for x in common_labels if x is not None]

st.sidebar.markdown("### CRS")
use_detected = False
if detected_crs is not None:
    use_detected = st.sidebar.checkbox("Use detected CRS", value=True)

show_full_list = st.sidebar.checkbox("Show full EPSG list", value=False)

default_source_epsg = detected_epsg if detected_epsg else 4326
default_target_epsg = 3857

default_source_label = epsg_to_label(default_source_epsg, epsg_labels_all) or (common_labels[0] if common_labels else epsg_labels_all[0])
default_target_label = epsg_to_label(default_target_epsg, epsg_labels_all) or (common_labels[0] if common_labels else epsg_labels_all[0])

source_options = epsg_labels_all if show_full_list else common_labels
target_options = epsg_labels_all if show_full_list else common_labels

if default_source_label not in source_options:
    source_options = epsg_labels_all if show_full_list else (common_labels + [default_source_label])
if default_target_label not in target_options:
    target_options = epsg_labels_all if show_full_list else (common_labels + [default_target_label])

source_label = st.sidebar.selectbox(
    "Source CRS (assume if missing/wrong)",
    options=source_options,
    index=source_options.index(default_source_label) if default_source_label in source_options else 0,
)

target_label = st.sidebar.selectbox(
    "Target CRS (export)",
    options=target_options,
    index=target_options.index(default_target_label) if default_target_label in target_options else 0,
)

src_crs = str(detected_crs) if (use_detected and detected_crs is not None) else _safe_epsg_to_crs(label_to_epsg(source_label))
dst_crs = _safe_epsg_to_crs(label_to_epsg(target_label))

ok, msg = crs_bounds_sanity_check(src_crs, rasterio.open(in_path).bounds)
if not ok:
    st.sidebar.warning(msg)

st.sidebar.caption(f"Source: {src_crs}")
st.sidebar.caption(f"Target: {dst_crs}")

convert = st.sidebar.button("Reproject and Save", type="primary", use_container_width=True)


# -----------------------
# Main layout (map + info)
# -----------------------
left, right = st.columns([0.42, 0.58], gap="large")

with left:
    st.markdown("### Raster info")
    with st.expander("Show details", expanded=True):
        st.write(info_dict)

    if st.session_state.out_path and os.path.exists(st.session_state.out_path):
        meta = st.session_state.out_meta or {}
        st.success(
            f"Export ready: {st.session_state.uploaded_name} "
            f"({meta.get('crs')}, {meta.get('width')}x{meta.get('height')})"
        )

        with open(st.session_state.out_path, "rb") as f:
            st.download_button(
                "Download GeoTIFF",
                data=f,
                file_name=st.session_state.uploaded_name,  # same name as uploaded (as you asked)
                mime="image/tiff",
                use_container_width=True,
            )

with right:
    st.markdown("### Map preview (Folium)")

    try:
        in_data_url, in_bounds = raster_preview_overlay_dataurl_and_bounds_wgs84(in_path, src_crs)

        out_path = st.session_state.out_path
        has_out = bool(out_path and os.path.exists(out_path))

        if has_out:
            with rasterio.open(out_path) as out_ds:
                out_crs_actual = str(out_ds.crs)
            out_data_url, out_bounds = raster_preview_overlay_dataurl_and_bounds_wgs84(out_path, out_crs_actual)
            bounds_for_center = out_bounds
        else:
            out_data_url, out_bounds = None, None
            bounds_for_center = in_bounds

        center_lat = (bounds_for_center[0][0] + bounds_for_center[1][0]) / 2.0
        center_lon = (bounds_for_center[0][1] + bounds_for_center[1][1]) / 2.0

        m = folium.Map(location=[center_lat, center_lon], zoom_start=10, tiles="OpenStreetMap")

        folium.raster_layers.ImageOverlay(
            image=in_data_url,
            bounds=in_bounds,
            opacity=0.65,
            name="Input",
            interactive=True,
            cross_origin=False,
            zindex=2,
        ).add_to(m)

        if has_out and out_data_url is not None and out_bounds is not None:
            folium.raster_layers.ImageOverlay(
                image=out_data_url,
                bounds=out_bounds,
                opacity=0.75,
                name="Reprojected",
                interactive=True,
                cross_origin=False,
                zindex=3,
            ).add_to(m)

        folium.LayerControl(collapsed=True).add_to(m)
        st_folium(m, width=900, height=560)

        st.caption("Preview is displayed in EPSG:4326 for Folium. Your export uses the target CRS.")
    except Exception as e:
        st.error(f"Map preview failed: {e}")


# -----------------------
# Export action (save with same name)
# -----------------------
if convert:
    # Save in temp folder, but keep the SAME filename for the output
    # (Streamlit download also uses the same name)
    out_path = os.path.join(st.session_state.tmp_dir, st.session_state.uploaded_name)

    try:
        result = reproject_to_geotiff(
            in_path=in_path,
            out_path=out_path,
            src_crs=src_crs,
            dst_crs=dst_crs,
        )

        st.session_state.out_path = result.out_path
        st.session_state.out_meta = {
            "crs": result.out_crs,
            "width": result.out_width,
            "height": result.out_height,
        }

        st.toast("Reprojection completed.", icon="✅")
        st.rerun()

    except Exception as e:
        st.session_state.out_path = None
        st.session_state.out_meta = None
        st.error(f"Reprojection failed: {e}")
