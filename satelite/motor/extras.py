"""Extras del motor satelital (v1.1): Landsat 8/9, Sentinel-1 (radar) y alertas.

- Landsat 8/9 Collection 2 L2 vía Microsoft Planetary Computer (gratis, token público de solo lectura que
  `planetary_computer` pide solo; no hay llaves ni contraseñas en el repo). 30 m, remuestreado a la rejilla de 20 m.
  Aporta pasadas extra (revisita) y se marca `sensor: landsat`. NDMI = (NIR - SWIR1)/(NIR + SWIR1), NDVI = (NIR - Rojo)/(NIR + Rojo).
- Sentinel-1 RTC (radar, independiente de nubes) vía Planetary Computer: cambio de retrodispersión VV (dB) dentro de
  cada zona, última pasada contra mediana de pasadas previas. Solo un indicador de apoyo: el radar es ruidoso y
  el suelo mojado sube VV, pero también lo hacen riego, rugosidad y humedad del suelo por lluvia.
Todo es opcional: si el servicio falla, el motor sigue con Sentinel-2 y lo anota en `sensores`.
"""
import warnings; warnings.filterwarnings("ignore")
from datetime import timedelta
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import from_bounds

PC = "https://planetarycomputer.microsoft.com/api/stac/v1"


def _pc():
    import planetary_computer as pc
    from pystac_client import Client
    return Client.open(PC, modifier=pc.sign_inplace)


def landsat_items(bbox, ini, hoy, nubes_max=70):
    cat = _pc()
    its = list(cat.search(collections=["landsat-c2-l2"], bbox=bbox, datetime=f"{ini}/{hoy + timedelta(days=1)}",
                          query={"platform": {"in": ["landsat-8", "landsat-9"]}, "eo:cloud_cover": {"lt": nubes_max}},
                          max_items=300).items())
    return sorted(its, key=lambda i: i.datetime)


def _a_rejilla(href, shp, tr, crs, res=Resampling.bilinear):
    """Lee el COG y lo remuestrea a la rejilla destino (shp, tr, crs)."""
    dst = np.zeros(shp, "f4")
    with rasterio.open(href) as s:
        b = transform_bounds(crs, s.crs, *rasterio.transform.array_bounds(shp[0], shp[1], tr), densify_pts=5)
        pad = 60
        w = from_bounds(b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad, s.transform).round_offsets().round_lengths()
        a = s.read(1, window=w, boundless=True, fill_value=0).astype("f4")
        reproject(a, dst, src_transform=s.window_transform(w), src_crs=s.crs, dst_transform=tr, dst_crs=crs, resampling=res)
    return dst


def indices_landsat(item, shp, tr, crs):
    """(ndmi, ndvi, agua, ok) en la rejilla dada. Máscara por píxel con QA_PIXEL (nube, sombra, cirro, nieve, relleno)."""
    A = item.assets
    qa = _a_rejilla(A["qa_pixel"].href, shp, tr, crs, Resampling.nearest).astype("uint16")
    malo = (qa & 0b111111) != 0                                   # bits 0 relleno,1 nube dil.,2 cirro,3 nube,4 sombra,5 nieve
    from scipy import ndimage
    malo = ndimage.binary_dilation(malo, iterations=1) | malo
    sc = lambda x: x * 0.0000275 - 0.2
    nir = sc(_a_rejilla(A["nir08"].href, shp, tr, crs)); sw = sc(_a_rejilla(A["swir16"].href, shp, tr, crs))
    rojo = sc(_a_rejilla(A["red"].href, shp, tr, crs))
    with np.errstate(divide="ignore", invalid="ignore"):
        ndmi = (nir - sw) / (nir + sw); ndvi = (nir - rojo) / (nir + rojo)
    ok = ~malo & np.isfinite(ndmi) & np.isfinite(ndvi) & (nir > 0) & (sw > 0) & (nir < 1.0)
    ndmi[~ok] = np.nan; ndvi[~ok] = np.nan
    agua = np.zeros(shp, bool)                                     # no se usa agua de Landsat (encharcamientos solo con S2)
    return ndmi.astype("f4"), ndvi.astype("f4"), agua, ok


def radar_zonas(geoms_wgs, hoy, dias_ref=75, n_ref=6):
    """Para cada polígono WGS84: cambio de VV (dB) de la pasada S1 más reciente contra la mediana de las previas.
    Devuelve (lista de dict|None, meta). Nunca lanza excepción."""
    import planetary_computer as pc
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union
    meta = {"sensor": "Sentinel-1 RTC (Planetary Computer)", "pasadas": [], "estado": "no usado"}
    if not geoms_wgs:
        return [], meta
    try:
        cat = _pc()
        u = unary_union(geoms_wgs); bb = list(u.buffer(0.002).bounds)
        its = sorted(cat.search(collections=["sentinel-1-rtc"], bbox=bb,
                                datetime=f"{hoy - timedelta(days=dias_ref)}/{hoy + timedelta(days=1)}").items(), key=lambda i: i.datetime)
        if len(its) < 3:
            meta["estado"] = f"pocas pasadas ({len(its)})"; return [None] * len(geoms_wgs), meta
        orb = max(set(i.properties.get("sat:orbit_state") for i in its), key=[i.properties.get("sat:orbit_state") for i in its].count)
        its = [i for i in its if i.properties.get("sat:orbit_state") == orb]
        meta["pasadas"] = [i.datetime.date().isoformat() for i in its]; meta["orbita"] = orb
        out = []
        series = []
        ok_fechas = []
        for it in its:
            try:   # los COG de S1 terminan en .tiff: el motor limita CPL_VSIL_CURL_ALLOWED_EXTENSIONS a .tif
                with rasterio.Env(CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff"), rasterio.open(it.assets["vv"].href) as s:
                    b = transform_bounds("EPSG:4326", s.crs, *bb)
                    w = from_bounds(*b, s.transform).round_offsets().round_lengths()
                    a = s.read(1, window=w, boundless=True, fill_value=np.nan, masked=False).astype("f4")
                    series.append((a, s.window_transform(w), s.crs)); ok_fechas.append(it.datetime.date().isoformat())
            except Exception:
                continue
        meta["pasadas"] = ok_fechas
        if len(series) < 3:
            meta["estado"] = f"pocas pasadas legibles ({len(series)})"; return [None] * len(geoms_wgs), meta
        from rasterio.features import geometry_mask
        from pyproj import Transformer
        from shapely.ops import transform as shp_tr
        for g in geoms_wgs:
            vals = []
            for a, t, crs in series:
                tf = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
                m = ~geometry_mask([mapping(shp_tr(tf, g.buffer(0.00015)))], out_shape=a.shape, transform=t)
                v = a[m]; v = v[np.isfinite(v) & (v > 0)]
                vals.append(float(np.mean(10 * np.log10(v))) if v.size >= 3 else np.nan)
            vals = np.array(vals)
            if np.isfinite(vals[-1]) and np.isfinite(vals[:-1]).sum() >= 2:
                ref = float(np.nanmedian(vals[:-1][-n_ref:]))
                out.append({"vv_ultima_db": round(float(vals[-1]), 2), "vv_previas_mediana_db": round(ref, 2),
                            "delta_vv_db": round(float(vals[-1] - ref), 2), "fecha_ultima": meta["pasadas"][-1]})
            else:
                out.append(None)
        meta["estado"] = "ok"
        return out, meta
    except Exception as e:
        meta["estado"] = f"error: {type(e).__name__}"
        return [None] * len(geoms_wgs), meta
