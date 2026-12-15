"""K-RAG V2 — Ortak sabitler (tek kaynak; E-09 / ADIM 6, 23 Eyl).

Model adı: llama-server'ın /v1/models çıktısından CANLI OKUNUR (dondurulmuş
değil). 'default' alias'ı da çalışır (ölçüldü) ama açık isim = sürüm
değişikliğinde sessiz hata YOK — ad, sunucunun bildirdiği adla eşleşir.
"""

import json
import os
import urllib.request
from pathlib import Path

CHAT_URL = "http://localhost:8080/v1/chat/completions"
# EMBED_URL (8080 /v1/embeddings) silindi 15 Ara: V2 27B-embed yolu olu (aktif = daemon :8091)

MODELS_URL = "http://localhost:8080/v1/models"

# Adım 4 (hukuk K kolu, 27 Eyl): KRAG_DB env override — okuma yolu tek DB kaynağı.
# Varsayılan DEĞİŞMEZ (proje bellek.db); mevcut 107 test bu varsayılanla koşar.
_PROJ = Path(__file__).resolve().parent.parent


def db_yolu() -> Path:
    """DB yolu (tek kaynak): KRAG_DB env varsa orası, yoksa proje bellek.db."""
    return Path(os.environ.get("KRAG_DB") or (_PROJ / "bellek.db"))


_MODEL_AD: str | None = None


def model_adi() -> str:
    """llama-server'ın bildirdiği tam model adı (canlı; hata → 'default').

    İlk çağrıda /v1/models'e istek atılır; sonuç önbelleklenir. Sunucu kapalıysa
    veya yanıt bozuksa 'default' döner (llama-server bunu alias olarak kabul eder —
    ölçüldü, 23 Eyl).
    """
    global _MODEL_AD
    if _MODEL_AD is None:
        try:
            with urllib.request.urlopen(MODELS_URL, timeout=5) as resp:
                veri = json.loads(resp.read())
            mlist = veri.get("models") or []
            if mlist:
                _MODEL_AD = mlist[0].get("model") or "default"
            else:
                _MODEL_AD = "default"
        except Exception:
            _MODEL_AD = "default"
    return _MODEL_AD
