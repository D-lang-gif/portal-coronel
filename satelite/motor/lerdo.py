"""Área 2 del motor satelital: Lerdo, Dgo. (canal Santa Rosa–Tlahualilo).

AOI = buffer de 500 m alrededor del punto estimado de la fuga reportada por Conagua el 2026-12-02 (25.5588, -103.5462,
sin coordenadas públicas oficiales) + corredor de 300 m a cada lado del canal Santa Rosa–Tlahualilo (OSM) desde su inicio
hasta ~8 km al norte. A diferencia de Gómez Palacio, la zona mezcla campo y mancha urbana: no hay máscara de uso de suelo,
solo NDVI < 0.35 y se descarta el eje del canal (±12 m). Salida: zonas_humedad_lerdo.geojson (+ alertas por motor.py).
Se llama desde motor.py (correr(M, hoy)) o solo:  python satelite/motor/lerdo.py
"""
import json, os, sys
from datetime import date, datetime, timedelta, timezone

import numpy as np
from pyproj import Transformer
from rasterio.features import rasterize, shapes
from scipy import ndimage
from shapely.geometry import LineString, Point, mapping, shape
from shapely.ops import transform as shp_tr, unary_union
from shapely.strtree import STRtree

AQUI = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(AQUI, "cache", "osm_lerdo.json")
ESTADO = os.path.join(AQUI, "estado", "seguimiento_lerdo.json")
L = {"dias_recientes": 21, "claro_min": 0.35, "z_nueva": 2.0, "delta_ndmi": 0.06, "ndvi_max": 0.35, "min_pixeles": 4,
     "hist_max": 0.20, "persistencia_min": 0.6, "buffer_punto_m": 500, "corredor_m": 300, "largo_canal_m": 8000,
     "excluir_eje_canal_m": 12, "nubes_tile_max": 90, "union_m": 60}


def aoi_lerdo():
    d = json.load(open(CACHE, encoding="utf-8"))
    t = Transformer.from_crs("EPSG:4326", "EPSG:32613", always_xy=True).transform
    pts = []
    for i in d["canal_orden"]:
        for p in d["canal"][i]:
            if not pts or p != pts[-1]:
                pts.append(p)
    ln = LineString([t(*p) for p in pts])
    n = min(L["largo_canal_m"], ln.length)
    canal = LineString([ln.interpolate(x) for x in np.arange(0, n, 20)] + [ln.interpolate(n)])
    lat, lon = d["punto_estimado"]
    pt = Point(*t(lon, lat))
    return unary_union([pt.buffer(L["buffer_punto_m"]), canal.buffer(L["corredor_m"])]), canal, pt, d


def correr(M, hoy, sin_png=True):
    """M = módulo motor (se reutilizan lectura, índices, lluvia, escritura). Devuelve (n_zonas, alertas_nuevas, meta)."""
    from pystac_client import Client
    import extras
    log = M.log
    aoi, canal, pt, osm = aoi_lerdo()
    a_wgs = Transformer.from_crs("EPSG:32613", "EPSG:4326", always_xy=True).transform
    bbox = list(shp_tr(a_wgs, aoi).bounds)
    log(f"Lerdo: AOI {aoi.area/1e6:.1f} km², canal {canal.length:.0f} m, bbox {[round(v, 4) for v in bbox]}")
    cat = Client.open(M.CFG["stac"])
    ini = hoy - timedelta(days=M.CFG["ventana_dias"])
    items = list(cat.search(collections=[M.CFG["coleccion"]], bbox=bbox, datetime=f"{ini}/{hoy + timedelta(days=1)}",
                            query={"eo:cloud_cover": {"lt": L["nubes_tile_max"]}}, max_items=500).items())
    from collections import Counter
    tile = Counter(i.properties.get("grid:code") for i in items).most_common(1)[0][0]
    vistos, its = set(), []
    for it in sorted([i for i in items if i.properties.get("grid:code") == tile], key=lambda i: i.datetime):
        if it.datetime.date() not in vistos:
            vistos.add(it.datetime.date()); its.append(it)
    import rasterio
    with rasterio.open(its[-1].assets["scl"].href) as s:
        w = M.ventana(s, bbox); shp = (int(w.height), int(w.width)); tr = s.window_transform(w); crs = s.crs
    t_crs = Transformer.from_crs("EPSG:32613", crs, always_xy=True).transform
    aoi_r = rasterize([(shp_tr(t_crs, aoi), 1)], out_shape=shp, transform=tr, dtype="uint8").astype(bool)
    eje = rasterize([(shp_tr(t_crs, canal.buffer(L["excluir_eje_canal_m"])), 1)], out_shape=shp, transform=tr, dtype="uint8").astype(bool)
    analizable = aoi_r & ~eje
    serie = M.lluvia_diaria(min(hoy - timedelta(days=372), ini - timedelta(days=8)), hoy)

    # --- lectura (per-pixel SCL en S2; QA_PIXEL en Landsat). Una escena se usa si queda >= claro_min del AOI útil.
    from concurrent.futures import ThreadPoolExecutor
    def proc(it):
        try: return it, M.indices(it, bbox, shp)
        except Exception as e: return it, e
    esc, dat = [], []
    with ThreadPoolExecutor(6) as ex:
        for it, r in ex.map(proc, its):
            d = it.datetime.date()
            rec = {"id": it.id, "fecha": d.isoformat(), "sensor": "sentinel-2", "nubes_tile_pct": round(it.properties.get("eo:cloud_cover", 0), 1),
                   "lluvia_mm_3d": M.lluvia_previa(serie, d, 3), "lluvia_mm_7d": M.lluvia_previa(serie, d, 7)}
            if isinstance(r, Exception):
                rec.update(uso="omitida", motivo=f"error de lectura: {type(r).__name__}"); esc.append(rec); continue
            dat.append((rec, r[0], r[1], r[3])); esc.append(rec)
    sensores = {"sentinel-2": "ok"}
    try:
        lit = extras.landsat_items(bbox, ini, hoy)
        def procl(it):
            try: return it, extras.indices_landsat(it, shp, tr, crs)
            except Exception as e: return it, e
        n_l = 0
        with ThreadPoolExecutor(3) as ex:
            for it, r in ex.map(procl, lit):
                d = it.datetime.date()
                rec = {"id": it.id, "fecha": d.isoformat(), "sensor": it.properties.get("platform", "landsat"),
                       "nubes_tile_pct": round(it.properties.get("eo:cloud_cover", 0), 1),
                       "lluvia_mm_3d": M.lluvia_previa(serie, d, 3), "lluvia_mm_7d": M.lluvia_previa(serie, d, 7)}
                if isinstance(r, Exception):
                    rec.update(uso="omitida", motivo=f"error de lectura: {type(r).__name__}"); esc.append(rec); continue
                dat.append((rec, r[0], r[1], r[3])); esc.append(rec); n_l += 1
        sensores["landsat-8/9"] = f"ok ({n_l} escenas leídas)"
    except Exception as e:
        sensores["landsat-8/9"] = f"no disponible ({type(e).__name__})"
    log("Lerdo sensores:", sensores)
    usables = []
    for rec, ndmi, ndvi, ok in dat:
        claro = float(ok[aoi_r].mean()); rec["claro_aoi_pct"] = round(100 * claro, 1)
        l3, l7 = rec["lluvia_mm_3d"], rec["lluvia_mm_7d"]
        if claro < L["claro_min"]:
            rec.update(uso="omitida", motivo="nubes/sombras sobre más del 65 % del área"); continue
        if (l3 is not None and l3 > M.CFG["lluvia_3d_max"]) or (l7 is not None and l7 > M.CFG["lluvia_7d_max"]):
            rec.update(uso="tras_lluvia", motivo="lluvia previa"); continue
        v = ndmi[aoi_r & np.isfinite(ndmi)]
        if v.size < 300:
            rec.update(uso="omitida", motivo="muy pocos píxeles útiles"); continue
        rec["uso"] = "seca"; usables.append((rec, ndmi, ndvi))
    usables.sort(key=lambda x: x[0]["fecha"])
    esc.sort(key=lambda r: r["fecha"])
    meta = {"generado": datetime.now(timezone.utc).isoformat(timespec="seconds"), "motor": M.VERSION, "area": "Lerdo, Dgo. (canal Santa Rosa–Tlahualilo)",
            "punto_estimado": osm["punto_estimado"], "sensores": sensores,
            "nota": "Zonas candidatas a revisar con cámara; no confirman fuga. El punto de la fuga de Conagua (2026-12-02) no tiene coordenadas públicas; "
                    "el AOI cubre ±500 m de la estimación y un corredor de 300 m del canal.",
            "escenas": [{k: r.get(k) for k in ("fecha", "sensor", "claro_aoi_pct", "nubes_tile_pct", "lluvia_mm_7d", "uso", "motivo")} for r in esc[-25:]]}
    feats = []
    if len(usables) >= 8:
        fechas = [x[0]["fecha"] for x in usables]; sens = [x[0]["sensor"] for x in usables]
        lim = (hoy - timedelta(days=L["dias_recientes"])).isoformat()
        jr = [j for j, f in enumerate(fechas) if f >= lim]; hist = [j for j in range(len(fechas)) if j not in jr]
        NM = np.stack([x[1] for x in usables]); NV = np.stack([x[2] for x in usables])
        Z = np.full(NM.shape, np.nan, "f4")
        for k in range(len(usables)):
            v = NM[k][aoi_r & np.isfinite(NM[k])]
            if v.size >= 300: Z[k] = (NM[k] - np.median(v)) / max(float(np.std(v)), 0.01)
        val = np.isfinite(Z)
        base = np.nanmedian(NM[hist], 0); ndvi_med = np.nanmedian(NV, 0)
        A = val & (Z > L["z_nueva"]) & ((NM - base) > L["delta_ndmi"])
        nh = val[hist].sum(0); histA = A[hist].sum(0) / np.maximum(nh, 1)
        vr = val[jr].sum(0) if jr else np.zeros(shp); recA = A[jr].sum(0) / np.maximum(vr, 1) if jr else np.zeros(shp)
        m_nueva = analizable & (ndvi_med < L["ndvi_max"]) & (vr >= 1) & (recA >= L["persistencia_min"]) & (histA < L["hist_max"])
        m_nueva = ndimage.binary_opening(m_nueva) if m_nueva.sum() > 40 else m_nueva
        log(f"Lerdo: escenas útiles {len(usables)} ({fechas[0]}..{fechas[-1]}), recientes {[fechas[j] for j in jr]}, px candidatos {int(m_nueva.sum())}")
        calles = [(c["n"], shp_tr(t_crs if False else Transformer.from_crs("EPSG:4326", "EPSG:32613", always_xy=True).transform, LineString(c["g"]))) for c in osm["calles"]]
        tree = STRtree([g for _, g in calles]); geoms = [g for _, g in calles]; nombres = [n for n, _ in calles]
        w_wgs = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform
        w_utm = Transformer.from_crs(crs, "EPSG:32613", always_xy=True).transform
        lab, n = ndimage.label(m_nueva, structure=np.ones((3, 3)))
        for k in range(1, n + 1):
            m = lab == k; px = int(m.sum())
            if px < L["min_pixeles"]: continue
            g = unary_union([shape(x) for x, v in shapes(m.astype("uint8"), mask=m, transform=tr) if v == 1])
            gu = shp_tr(w_utm, g); cen = gu.centroid
            pres = []
            for j in range(len(usables)):
                vv = val[j][m]
                pres.append(bool(A[j][m][vv].mean() >= 0.5) if vv.mean() >= 0.5 else None)
            if not (jr and any(pres[j] for j in jr)): continue
            ult = max(j for j, p in enumerate(pres) if p); ini_r = ult; n_r = 0
            for j in range(ult, -1, -1):
                if pres[j] is None: continue
                if pres[j]: ini_r, n_r = j, n_r + 1
                else: break
            prev = [j for j in range(ini_r) if val[j][m].mean() >= 0.5]
            seca_antes = bool(prev) and (np.nanmean(A[prev][:, m]) < L["hist_max"])
            en_ult = next((p for p in reversed(pres) if p is not None), False)
            nom = nombres[tree.nearest(cen)]; dcal = float(geoms[tree.nearest(cen)].distance(cen))
            zr = float(np.nanmean(Z[jr][:, m])); dpt = float(cen.distance(pt)); dcan = float(cen.distance(canal))
            score = 100 * min(1, max(0, 0.35 * min(1, (zr - 2) / 3) + 0.30 * float(recA[m].mean()) + 0.15 * min(1, (date.fromisoformat(fechas[ult]) - date.fromisoformat(fechas[ini_r])).days / 60) + 0.20 * min(1, px / 15)))
            feats.append(dict(geom=shp_tr(w_wgs, g.simplify(10)), cen=shp_tr(w_wgs, g.centroid), px=px, n=n_r, desde=fechas[ini_r], hasta=fechas[ult],
                              en_ult=bool(en_ult), seca=seca_antes, zr=zr, dpt=dpt, dcan=dcan, calle=nom, dcal=dcal, score=score, area=px * 400,
                              sensores=sorted({sens[j] for j in range(len(usables)) if pres[j]}), ndmi=float(np.nanmedian(NM[-1][m])) if np.isfinite(NM[-1][m]).any() else None,
                              ndmi_base=float(np.nanmedian(base[m]))))
    else:
        log("Lerdo: escenas útiles insuficientes; sin zonas")
    ult_escena = usables[-1][0]["fecha"] if usables else None
    meta["ultima_escena_usada"] = ult_escena
    # --- radar (apoyo, independiente de nubes)
    rad, rmeta = extras.radar_zonas([f["geom"] for f in feats], hoy) if feats else ([], {"estado": "sin zonas"})
    meta["radar"] = rmeta; sensores["sentinel-1"] = rmeta.get("estado")
    for f, r in zip(feats, rad): f["radar"] = r
    # --- seguimiento entre corridas
    est = json.load(open(ESTADO, encoding="utf-8")) if os.path.exists(ESTADO) else {"version": 1, "ultima_escena": None, "contador": 0, "zonas": {}}
    nueva_pasada = ult_escena is not None and (est["ultima_escena"] is None or ult_escena > est["ultima_escena"])
    prev_ids = set(est["zonas"]); usados = set(); nuevas = []
    for f in sorted(feats, key=lambda f: -f["score"]):
        best, bi = None, 0
        for zid, z in est["zonas"].items():
            if zid in usados: continue
            dist = M.a_utm(Point(z["cen"])).distance(M.a_utm(f["cen"])); v = M.iou(shape(z["geom"]), f["geom"])
            if (v >= M.CFG["iou_min"] or dist <= L["union_m"]) and v + (1 - dist / 1000) > bi: best, bi = zid, v + (1 - dist / 1000)
        if best is None:
            est["contador"] += 1; best = f"LER-H{est['contador']:03d}"
            est["zonas"][best] = {"primera_deteccion": f["desde"], "alta_motor": hoy.isoformat(), "corridas": 0}
        z = est["zonas"][best]; usados.add(best); z["primera_deteccion"] = min(z["primera_deteccion"], f["desde"])
        if nueva_pasada: z["corridas"] = z.get("corridas", 0) + 1; z["sin_detectar"] = 0
        z.update(geom=M.geo(f["geom"]), cen=[round(f["cen"].x, 6), round(f["cen"].y, 6)], ultima=f["hasta"])
        f["id"] = best; f["primera"] = z["primera_deteccion"]
    secas_est = []
    if nueva_pasada:
        for zid in [k for k in est["zonas"] if k not in usados]:
            z = est["zonas"][zid]; z["sin_detectar"] = z.get("sin_detectar", 0) + 1; secas_est.append(zid)
            if z["sin_detectar"] >= 3: est["zonas"].pop(zid)
        est["ultima_escena"] = ult_escena
    out = []
    for f in sorted(feats, key=lambda f: -f["score"]):
        conf2 = f["n"] >= 2
        estado = "activa" if f["en_ult"] else "seca-posible reparación"
        if not conf2: estado_conf = "por confirmar (1 pasada)"
        else: estado_conf = "confirmada en ≥ 2 pasadas"
        c = f["cen"]
        out.append({"type": "Feature", "geometry": M.geo(f["geom"]), "properties": {
            "id": f["id"], "tipo": "humedad", "area": "Lerdo", "clase": "nueva" if f["seca"] else "constante",
            "categoria": "nueva" if f["seca"] else "humedad constante (posible fuga vieja, descarga, tanque o riego)",
            "lat": round(c.y, 6), "lon": round(c.x, 6), "centro": [round(c.x, 6), round(c.y, 6)],
            "calle_cercana": f["calle"], "dist_calle_m": round(f["dcal"]),
            "primera_vez_visto": f["desde"], "ultima_vez_visto": f["hasta"], "estado": estado, "confirmacion": estado_conf,
            "pasadas": f["n"], "area_m2": f["area"], "pixeles": f["px"], "intensidad": round(f["score"]), "escala_intensidad": "0-100",
            "confianza": "media" if conf2 else "baja", "prioridad": "media" if conf2 else "baja",
            "dist_punto_fuga_conagua_m": round(f["dpt"]), "dist_canal_m": round(f["dcan"]),
            "z_ciudad": round(f["zr"], 2), "ndmi_ultima": round(f["ndmi"], 3) if f["ndmi"] is not None else None, "ndmi_base_historia": round(f["ndmi_base"], 3),
            "sensores": f["sensores"], "radar": f.get("radar"),
            "fuente": "Copernicus Sentinel-2 L2A (Earth Search) + Landsat 8/9 (Planetary Computer) + Sentinel-1 RTC (apoyo); calles © OpenStreetMap",
            "etiqueta": M.ETIQUETA, "origen": "motor_satelital",
            "explicacion": (f"Humedad nueva respecto a su historia del último año (NDMI +{f['ndmi']-f['ndmi_base']:.2f} sobre su mediana), sin vegetación densa; "
                            f"húmeda desde {f['desde']}, vista por última vez {f['hasta']}; {'activa' if f['en_ult'] else 'ya no se ve húmeda en la escena más reciente: pudo secarse o repararse'}. "
                            + ("Pasó la prueba «recién mojada». " if f["seca"] else "No pasó la prueba de «recién mojada» (ya se veía húmeda antes). ")
                            + ("Vista en una sola pasada: por confirmar. " if not conf2 else "")
                            + "Indicador satelital: no confirma fuga; en esta zona el riego agrícola también moja el suelo."),
            "metodo": "NDMI B8A/B11 20 m (Landsat NIR/SWIR1 a 30 m); z por escena vs el área > 2 y +0.06 sobre la mediana histórica del píxel; NDVI (B08/B04) < 0.35; ≥ 4 px; escenas tras lluvia excluidas; máscara SCL/QA por píxel."}})
    dest = os.path.join(M.SALIDA, "zonas_humedad_lerdo.geojson")
    M.escribir(dest, {"type": "FeatureCollection", "metadata": meta, "features": out})
    with open(ESTADO, "w", encoding="utf-8") as fh: json.dump(est, fh, ensure_ascii=False, separators=(",", ":"))
    ip = os.path.join(M.SALIDA, "index.json")
    idx = json.load(open(ip, encoding="utf-8")) if os.path.exists(ip) else {"archivos": []}
    if "zonas_humedad_lerdo.geojson" not in idx.setdefault("archivos", []): idx["archivos"].append("zonas_humedad_lerdo.geojson")
    M.escribir(ip, idx, indent=1)
    alertas = []
    for f, o in zip(sorted(feats, key=lambda f: -f["score"]), out):
        if f["id"] not in prev_ids:
            p = o["properties"]
            alertas.append({"area": "Lerdo", "zona": p["id"], "tipo": "zona_nueva", "lat": p["lat"], "lon": p["lon"], "calle_cercana": p["calle_cercana"],
                            "primera_vez_visto": p["primera_vez_visto"], "ultima_vez_visto": p["ultima_vez_visto"], "estado": p["estado"],
                            "confirmacion": p["confirmacion"], "area_m2": p["area_m2"], "confianza": p["confianza"]})
    for zid in secas_est:
        z = est["zonas"].get(zid)
        if z and z.get("sin_detectar") == 1:
            alertas.append({"area": "Lerdo", "zona": zid, "tipo": "zona_seca_posible_reparacion", "lat": z["cen"][1], "lon": z["cen"][0],
                            "primera_vez_visto": z["primera_deteccion"], "ultima_vez_visto": z.get("ultima"), "estado": "seca-posible reparación"})
    log(f"Lerdo listo: {len(out)} zonas, {len(alertas)} alertas")
    return len(out), alertas, meta


if __name__ == "__main__":
    sys.path.insert(0, AQUI)
    import motor as M
    M.os.makedirs(M.SALIDA, exist_ok=True)
    n, al, _ = correr(M, datetime.now(timezone.utc).date())
    print(json.dumps(al, ensure_ascii=False, indent=1))
