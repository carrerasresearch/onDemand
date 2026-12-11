"""HiGlass tile server for the OnDemand HiGlass app.

Runs inside the image built from ../higlass_web.def:

    python3 server.py session.json

It serves, all under /<secret>/ (OOD reaches it at /rnode/<host>/<port>/,
which strips that prefix):

    /<secret>/                    the HiGlass page            (www/index.html)
    /<secret>/static/...          the HiGlass JS bundle       (/opt/higlass/static)
    /<secret>/api/v1/...          the HiGlass server API, for this session's files only:
        tileset_info/?d=UID&d=...   tileset bounds, resolutions, chromsizes
        tiles/?d=UID.z.x[.y]&...    tiles, read from the files on demand
        chrom-sizes/?id=UID         chromosome sizes (TSV)
        tilesets/?dt=...            the session's files, for HiGlass's "Add track" dialog
        ood-session/                the files and settings this page starts from
        ood-viewconf/               GET/POST the last view (zoom, position, tracks),
                                    kept in the session directory

The files are never copied or converted. clodius opens each one the first
time the browser asks for it and then reads only the pixels of the tiles in
view: for an .mcool, the zoom level HiGlass asks for maps to one of the file's
resolutions. Anything without the secret gets a 404.
"""

import json
import logging
import os
import sys
import threading
import time
import warnings
from collections import OrderedDict

import h5py
import pandas as pd
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

import clodius.tiles.bedfile as hg_bed
import clodius.tiles.bigwig as hg_bigwig
import clodius.tiles.cooler as hg_cooler
import clodius.tiles.tabix as hg_tabix

# clodius 0.23: for an indexed BED, a tile whose chromosomes have no entries
# in the index comes back as None, and bedfile.single_indexed_tile then fails
# on it ("'NoneType' object is not subscriptable") instead of drawing an empty
# tile. Hand it an empty result instead. Only this app's BED tiles use it.
_single_indexed_tile = hg_tabix.single_indexed_tile


def _single_indexed_tile_or_empty(*args, **kwargs):
    df = _single_indexed_tile(*args, **kwargs)
    return df if df is not None else {"raw": []}


hg_tabix.single_indexed_tile = _single_indexed_tile_or_empty

log = logging.getLogger("higlass-ood")

SLOW_REQUEST_SECONDS = 3.0
TILE_CACHE_BYTES = 256 * 1024 * 1024
MAX_VIEWCONF_BYTES = 4 * 1024 * 1024


class TileCache:
    """Recently served tiles, so panning back and forth does not re-read the file."""

    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.bytes = 0
        self.items = OrderedDict()
        self.lock = threading.Lock()

    @staticmethod
    def _size(value):
        return len(value.get("dense", "")) + 200 if isinstance(value, dict) else 2000

    def get(self, key):
        with self.lock:
            if key in self.items:
                self.items.move_to_end(key)
                return self.items[key]
        return None

    def put(self, key, value):
        size = self._size(value)
        with self.lock:
            if key in self.items:
                return
            self.items[key] = value
            self.bytes += size
            while self.bytes > self.max_bytes and self.items:
                _, old = self.items.popitem(last=False)
                self.bytes -= self._size(old)


class Tileset:
    """One file of this session. Opened lazily, on the first request for it."""

    datatypes = {"cooler": "matrix", "bigwig": "vector", "bed": "bedlike"}
    filetypes = {"cooler": "cooler", "bigwig": "bigwig", "bed": "bedfile"}

    def __init__(self, uid, entry, session):
        self.uid = uid
        self.path = entry["path"]
        self.name = entry.get("name") or os.path.basename(self.path)
        self.kind = entry["kind"]
        self.index = entry.get("index") or None
        self.session = session
        self.lock = threading.Lock()
        self._info = None

    @property
    def datatype(self):
        return self.datatypes[self.kind]

    def info(self):
        with self.lock:
            if self._info is None:
                t0 = time.monotonic()
                if self.kind == "cooler":
                    with h5py.File(self.path, "r") as f:
                        if "resolutions" not in f and "0" not in f:
                            raise ValueError(
                                "this is a single-resolution cooler. HiGlass needs a "
                                "multi-resolution .mcool: convert it once with cooler zoomify")
                    info = dict(hg_cooler.tileset_info(self.path))
                elif self.kind == "bigwig":
                    info = hg_bigwig.tileset_info(self.path, chromsizes=self.session.chromsizes_for(self))
                else:
                    chromsizes = self.session.chromsizes_for(self)
                    series = pd.Series({c: int(s) for c, s in chromsizes}) if chromsizes else None
                    info = hg_bed.tileset_info(self.path, chromsizes=series, index_filename=self.index)
                info["name"] = self.name
                self._info = info
                log.info("opened %s (%s) in %.2f s", self.path, self.kind, time.monotonic() - t0)
            return self._info

    def chromsizes(self):
        return self.info().get("chromsizes") or []

    def tiles(self, tile_ids):
        info = self.info()
        if "error" in info:
            return [(t, {"error": info["error"]}) for t in tile_ids]
        with self.lock:
            if self.kind == "cooler":
                return hg_cooler.tiles(self.path, tile_ids)
            chromsizes = self.session.chromsizes_for(self)
            if self.kind == "bigwig":
                return hg_bigwig.tiles(self.path, tile_ids, chromsizes=chromsizes)
            series = pd.Series({c: int(s) for c, s in chromsizes})
            return hg_bed.tiles(self.path, tile_ids, series, self.index)

    def listing(self):
        return {
            "uuid": self.uid,
            "name": self.name,
            "datatype": self.datatype,
            "filetype": self.filetypes[self.kind],
            "coordSystem": "",
            "coordSystem2": "",
            "description": self.path,
            "private": True,
        }


class Session:
    def __init__(self, config):
        self.config = config
        self.tilesets = OrderedDict()
        for i, entry in enumerate(config["files"]):
            uid = f"ood{i}"
            self.tilesets[uid] = Tileset(uid, entry, self)
        self.cache = TileCache(TILE_CACHE_BYTES)

    def reference(self):
        """The tileset whose chromosome order defines the genome coordinates:
        the first .mcool, or else the first bigWig. BED files have no
        chromosome sizes of their own."""
        for kind in ("cooler", "bigwig"):
            for ts in self.tilesets.values():
                if ts.kind == kind:
                    return ts
        return None

    def chromsizes_for(self, ts):
        ref = self.reference()
        if ref is None or ref is ts:
            return None
        return ref.chromsizes()


def query_list(request, field):
    return [v for k, v in request.query_params.multi_items() if k == field]


def make_app(session, secret):
    def tileset_info(request):
        out = {}
        for uid in query_list(request, "d"):
            ts = session.tilesets.get(uid)
            if ts is None:
                out[uid] = {"error": f"No such tileset: {uid}"}
                continue
            try:
                out[uid] = ts.info()
            except Exception as e:  # the file is unreadable or not a supported file
                log.exception("tileset_info %s", ts.path)
                out[uid] = {"error": f"{ts.name}: {e}"}
        return JSONResponse(out)

    async def tiles(request):
        # HiGlass sends the tile ids in the query string; some track types
        # add options in a POST body, which these file types do not need.
        ids = list(dict.fromkeys(query_list(request, "d")))
        if not ids:
            return JSONResponse({"error": "No tiles requested"}, 400)
        return await run_in_threadpool(_tiles, ids)

    def _tiles(ids):
        t0 = time.monotonic()
        out, missing = {}, {}
        for tid in ids:
            hit = session.cache.get(tid)
            if hit is not None:
                out[tid] = hit
            else:
                missing.setdefault(tid.split(".")[0], []).append(tid)
        for uid, tids in missing.items():
            ts = session.tilesets.get(uid)
            if ts is None:
                for t in tids:
                    out[t] = {"error": f"No such tileset: {uid}"}
                continue
            try:
                for tid, value in ts.tiles(tids):
                    out[tid] = value
                    session.cache.put(tid, value)
            except Exception as e:
                log.exception("tiles %s %s", ts.path, tids[:3])
                for t in tids:
                    out.setdefault(t, {"error": str(e)})
        dt = time.monotonic() - t0
        if dt > SLOW_REQUEST_SECONDS:
            log.warning("slow tile request: %d tiles in %.1f s (%s)", len(ids), dt, ids[0])
        return JSONResponse(out)

    def chrom_sizes(request):
        ts = session.tilesets.get(request.query_params.get("id", ""))
        if ts is None:
            return JSONResponse({"error": "No such tileset"}, 404)
        chromsizes = session.chromsizes_for(ts) or ts.chromsizes()
        return PlainTextResponse("".join(f"{c}\t{s}\n" for c, s in chromsizes))

    def tilesets(request):
        wanted = set(query_list(request, "dt"))
        results = [ts.listing() for ts in session.tilesets.values()
                   if not wanted or ts.datatype in wanted]
        return JSONResponse({"count": len(results), "results": results})

    def ood_session(request):
        ref = session.reference()
        body = {
            "files": [ts.listing() for ts in session.tilesets.values()],
            "reference": ref.uid if ref else None,
            "region": session.config.get("region") or "",
            "genome_length": None,
            "chromsizes": [],
        }
        if ref is not None:
            try:
                body["chromsizes"] = ref.chromsizes()
                body["genome_length"] = sum(int(s) for _, s in body["chromsizes"])
            except Exception as e:
                body["error"] = f"{ref.name}: {e}"
        return JSONResponse(body)

    state_file = os.path.join(session.config["state_dir"], "viewconf.json")

    async def ood_viewconf(request):
        if request.method == "POST":
            data = await request.body()
            if len(data) > MAX_VIEWCONF_BYTES:
                return JSONResponse({"error": "too large"}, 413)
            try:
                json.loads(data)
            except ValueError:
                return JSONResponse({"error": "not JSON"}, 400)
            tmp = state_file + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, state_file)
            return JSONResponse({"saved": True})
        if os.path.isfile(state_file):
            return FileResponse(state_file, media_type="application/json",
                                headers={"Cache-Control": "no-store"})
        return Response("null", media_type="application/json", headers={"Cache-Control": "no-store"})

    def index(request):
        return FileResponse(os.path.join(session.config["www"], "index.html"),
                            headers={"Cache-Control": "no-store"})

    def not_found(request):
        return Response("Not found", 404)

    api = [
        Route("/tileset_info/", tileset_info),
        Route("/tiles/", tiles, methods=["GET", "POST"]),
        Route("/chrom-sizes/", chrom_sizes),
        Route("/tilesets/", tilesets),
        Route("/ood-session/", ood_session),
        Route("/ood-viewconf/", ood_viewconf, methods=["GET", "POST"]),
    ]
    routes = [
        Route(f"/{secret}/", index),
        Mount(f"/{secret}/api/v1", routes=api),
        Mount(f"/{secret}/static", app=StaticFiles(directory=session.config["static"])),
        Route("/{path:path}", not_found, methods=["GET", "POST", "HEAD", "PUT", "DELETE"]),
    ]
    app = Starlette(routes=routes)
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
    app.add_middleware(SecurityHeaders)
    return app


class SecurityHeaders:
    """Never send the secret URL to other sites; no content sniffing."""

    extra = [(b"referrer-policy", b"same-origin"), (b"x-content-type-options", b"nosniff")]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"]) + self.extra
            await send(message)

        await self.app(scope, receive, send_with_headers)


def main():
    with open(sys.argv[1]) as f:
        config = json.load(f)
    # clodius logs every BED tile at INFO; keep its warnings only
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    # clodius tries float16 for each tile and falls back to float32 when the
    # values do not fit (balanced maps at coarse zoom): correct tiles, but a
    # RuntimeWarning per tile in the session log.
    warnings.filterwarnings("ignore", "overflow encountered in cast", RuntimeWarning, "clodius")
    log.setLevel(logging.INFO)
    session = Session(config)
    for ts in session.tilesets.values():
        log.info("tileset %s: %s %s", ts.uid, ts.kind, ts.path)
    app = make_app(session, config["secret"])
    uvicorn.run(app, host="0.0.0.0", port=int(config["port"]), access_log=False,
                log_level="warning", timeout_keep_alive=30)


if __name__ == "__main__":
    main()
