#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K-RAG V3: EMBED DAEMON (kalıcı selimkeskin model, HTTP).

Model bir kez yüklenir; her /embed çağrısı ~37 ms (warm) — 10-19.5 sn (cold)
yerine. Rerank daemon'undan (:8090) bağımsız; port 8091.

Reçete legacy V2 vektor_gpu_dolum.py ile BİREBİR (tutarlılık):
  - Model   : bge-m3-turkish-legal (CUDA float16)
  - Pooling : SentenceTransformer (CLS) + normalize_embeddings=True (L2)
  - Boyut   : 1024
  - Girdi   : f"{baslik}\n{metin[:8000]}"  (metin 8000 k'da kesilir)

Uçlar:
  GET  /health → {"ok":bool, "model":str, "dim":int, "device":str, "loaded":bool}
  POST /embed  → {"items":[{"baslik":str,"metin":str}, ...]}
                 veya {"texts":["zaten biçimlendirilmiş", ...]}
                 → {"vectors":[[...1024 f32...], ...], "model":str,
                    "dim":int, "n":int, "ms":int, "device":str}

Fail-safe: model yüklenemezse /health.loaded=false + ok=false; /embed
model yokken 503 döner. encode hatası 500. Müşteri (bellek.py) health'e
bakıp kapalıysa in-process yola döner.

Kullanım : python -m krag.krag_embed_daemon
Log      : stdout (ISO zaman damgalı; a04)
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import config

MODEL_PATH = config.EMBED_MODEL_PATH
MODEL_TAG = "selimkeskin"
DIM = 1024
BATCH = 16
MAX_METIN = 8000
MAX_TEXT = 8192  # "texts" modunda güvenlik üst sınırı (model max_pos=8194 token)
PORT = config.daemon_port()


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


class _Embedder:
    """Selimkeskin modelini bir kez yükler, encode'u kilitli yapar."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.model: Any = None  # SentenceTransformer (gecikmeli yuklenir)
        # Cihaz config'ten (KRAG_EMBED_DEVICE / config.toml): cuda | cpu | auto
        # (auto: CUDA gorunuyorsa cuda, degilse cpu — fn/GPU doluyken de calisir).
        self.device: str = config.EMBED_DEVICE
        if self.device == "auto":
            try:
                import torch

                self.device = "cuda" if torch.cuda.is_available() else "cpu"
            except Exception:
                self.device = "cpu"
        self.load_ms: int = 0
        self.error: str | None = None

    def yukle(self) -> None:
        # CPU'da float16 desteği zayıf → float32 (CPU/CUDA sayısal tutarlılığı
        # ayrı ölçüldü: bkz. bellek 21426 — cosine ≥ 0.999 beklenir/ölçülecek)
        dtype = "float16" if self.device == "cuda" else "float32"
        log(f"model yükleniyor (selimkeskin, {self.device} {dtype})...")
        t0 = time.time()
        try:
            from sentence_transformers import SentenceTransformer

            self.model = SentenceTransformer(
                MODEL_PATH, device=self.device, model_kwargs={"dtype": dtype}
            )
            self.load_ms = int((time.time() - t0) * 1000)
            log(f"model yüklendi ({self.load_ms} ms) — device={self.device}, dim={DIM}")
        except Exception as e:  # noqa: BLE001 — fail-safe: hata durumu raporlanır
            self.error = f"{type(e).__name__}: {e}"
            log(f"[HATA] model yüklenemedi: {self.error}")

    def encode(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        if self.model is None:
            raise RuntimeError(f"model yüklenmemiş: {self.error}")
        vecs: list[list[float]] = []
        with self._lock:
            for i in range(0, len(texts), BATCH):
                parca = texts[i : i + BATCH]
                v = self.model.encode(parca, normalize_embeddings=True, convert_to_numpy=True)
                v = np.asarray(v, dtype="float32")
                if v.shape[1] != DIM:
                    raise RuntimeError(f"boyut {v.shape[1]} != {DIM}")
                vecs.extend(v.tolist())
        return vecs


_EMBEDDER = _Embedder()


class _Handler(BaseHTTPRequestHandler):
    server_version = "KragEmbedDaemon/1.0"

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in ("/health", ""):
            ok = _EMBEDDER.model is not None
            self._json(
                200,
                {
                    "ok": ok,
                    "loaded": ok,
                    "model": MODEL_TAG,
                    "dim": DIM,
                    "device": _EMBEDDER.device,
                    "error": _EMBEDDER.error,
                },
            )
            return
        self._json(404, {"ok": False, "hata": "bulunamadı"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/embed":
            self._json(404, {"ok": False, "hata": "bulunamadı"})
            return
        if _EMBEDDER.model is None:
            self._json(503, {"ok": False, "hata": "model yüklenmedi"})
            return
        try:
            verisi = self._body()
        except Exception as e:  # noqa: BLE001
            self._json(400, {"ok": False, "hata": f"json: {e}"})
            return

        try:
            if "items" in verisi:
                metinler: list[str] = []
                for it in verisi["items"]:
                    b = it.get("baslik") or ""
                    m = (it.get("metin") or "")[:MAX_METIN]
                    metinler.append(f"{b}\n{m}")
            elif "texts" in verisi:
                metinler = [(t or "")[:MAX_TEXT] for t in verisi["texts"]]
            else:
                self._json(400, {"ok": False, "hata": "items veya texts gerekli"})
                return
            if not metinler:
                self._json(400, {"ok": False, "hata": "boş girdi"})
                return

            t0 = time.time()
            vecs = _EMBEDDER.encode(metinler)
            ms = int((time.time() - t0) * 1000)
            log(f"/embed n={len(metinler)} ms={ms}")
            self._json(
                200,
                {
                    "ok": True,
                    "vectors": vecs,
                    "model": MODEL_TAG,
                    "dim": DIM,
                    "n": len(vecs),
                    "ms": ms,
                    "device": _EMBEDDER.device,
                },
            )
        except Exception as e:  # noqa: BLE001 — fail-safe: hatayı raporla
            log(f"[HATA] /embed: {type(e).__name__}: {e}")
            self._json(500, {"ok": False, "hata": str(e)})

    def log_message(self, *args: object) -> None:
        pass  # stdlib gürültüsünü sustur; kendi logumuz var


def main() -> int:
    _EMBEDDER.yukle()
    if _EMBEDDER.model is None:
        log("model yüklenemedi — daemon çıkıyor")
        return 1
    sunucu = ThreadingHTTPServer(("127.0.0.1", PORT), _Handler)
    log(f"embed daemon hazır: http://127.0.0.1:{PORT} (health + embed)")
    try:
        sunucu.serve_forever()
    except KeyboardInterrupt:
        log("daemon durduruldu")
    finally:
        sunucu.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
