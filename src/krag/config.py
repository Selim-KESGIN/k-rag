"""k-rag — tek konfigurasyon kaynagi (yollar, portlar, esikler).

Hicbir modun makineye ozel sabit (mutlak yol, port, soket, model yolu)
gommaz; hepsi buradan okunur. Varsayilanlar makineden bagimsizdir.

Cozumleme sirasi (ustten alta):
  1. Ortam degiskenleri (KRAG_* — ayrica BELLEK_TAU geriye-donuk uyumlu)
  2. Config dosyasi: $KRAG_CONFIG > ./config.toml > ~/.config/k-rag/config.toml
  3. Asagidaki varsayilanlar

Ornek dosya: config.example.toml (repo koku).
"""

from __future__ import annotations

import getpass
import json
import os
import tomllib
import urllib.request
from pathlib import Path

_PKG = Path(__file__).resolve().parent


def _toml_yukle() -> dict[str, object]:
    """Ilk bulunabilir config.toml'u oku; yoksa bos dict."""
    adaylar = []
    if os.environ.get("KRAG_CONFIG"):
        adaylar.append(Path(os.environ["KRAG_CONFIG"]))
    adaylar.append(Path.cwd() / "config.toml")
    adaylar.append(Path.home() / ".config" / "k-rag" / "config.toml")
    for yol in adaylar:
        try:
            with yol.open("rb") as f:
                return tomllib.load(f)
        except FileNotFoundError:
            continue
    return {}


_CFG: dict[str, object] = _toml_yukle()


def _deger(env: str, bölüm: str, anahtar: str, varsayilan):
    """env > toml > varsayilan (tek noktadan cozumleme)."""
    if os.environ.get(env):
        return os.environ[env]
    alt = _CFG.get(bölüm)
    if isinstance(alt, dict) and anahtar in alt:
        return alt[anahtar]
    return varsayilan


# ---------------------------------------------------------------------------
# PostgreSQL (tek depolama motoru; docker compose ile de kurulabilir)
# ---------------------------------------------------------------------------
PG_HOST = str(_deger("KRAG_PG_HOST", "pg", "host", "localhost"))
PG_PORT = int(_deger("KRAG_PG_PORT", "pg", "port", 5437))
PG_DB = str(_deger("KRAG_PG_DB", "pg", "db", "krag_v3"))
PG_USER = str(_deger("KRAG_PG_USER", "pg", "user", getpass.getuser()))
_PG_PASSWORD = _deger("KRAG_PG_PASSWORD", "pg", "password", None)


def pg_kwargs() -> dict[str, object]:
    """psycopg2 baglanti sozlesmesi (socket ya da TCP — host'a gore)."""
    kw: dict[str, object] = {
        "host": PG_HOST,
        "port": PG_PORT,
        "dbname": PG_DB,
        "user": PG_USER,
    }
    if _PG_PASSWORD:
        kw["password"] = _PG_PASSWORD
    return kw


def pg_dsn(dbname: str | None = None) -> str:
    dsn = f"host={PG_HOST} port={PG_PORT} dbname={dbname or PG_DB} user={PG_USER}"
    if _PG_PASSWORD:
        dsn += f" password={_PG_PASSWORD}"
    return dsn


# ---------------------------------------------------------------------------
# Embedding daemon (:8091) + model
# ---------------------------------------------------------------------------
def _yol_deger(env: str, bölüm: str, anahtar: str, varsayilan: str) -> str:
    """Yol degeri: ~ acilir, mutlak/evrel korumasi (env > toml > varsayilan)."""
    return os.path.expanduser(str(_deger(env, bölüm, anahtar, varsayilan)))


EMBED_MODEL_PATH = _yol_deger(
    "KRAG_MODEL_PATH",
    "embed",
    "model_path",
    str(Path.home() / ".cache" / "k-rag" / "models" / "bge-m3-turkish-legal-selimkeskin"),
)
EMBED_MODEL_ID = str(
    _deger(
        "KRAG_MODEL_ID",
        "embed",
        "model_id",
        "SelimKeskin/bge-m3-turkish-legal",
    )
)
# fihrist (CLI) alt-indeksi modeli — ana bellek modelinden farkli olabilir
FIHRIST_MODEL_PATH = _yol_deger(
    "KRAG_FIHRIST_MODEL",
    "embed",
    "fihrist_model_path",
    str(Path.home() / ".cache" / "k-rag" / "models" / "bge-m3-base"),
)
# cuda | cpu | auto (auto: CUDA gorunur ise cuda, degilse cpu)
EMBED_DEVICE = str(_deger("KRAG_EMBED_DEVICE", "embed", "device", "auto")).lower()
_DAEMON_PORT = int(_deger("KRAG_DAEMON_PORT", "embed", "port", 8091))
DAEMON_URL = str(
    _deger("KRAG_DAEMON_URL", "embed", "daemon_url", f"http://127.0.0.1:{_DAEMON_PORT}")
)
RERANK_URL = str(_deger("KRAG_RERANK_URL", "rerank", "url", "http://127.0.0.1:8090"))


def daemon_port() -> int:
    return _DAEMON_PORT


# ---------------------------------------------------------------------------
# Opsiyonel LLM sunucusu (OpenAI-uyumlu; cekirdek bellek isleri bunu istemez)
# ---------------------------------------------------------------------------
LLM_BASE_URL = str(_deger("KRAG_LLM_URL", "llm", "base_url", "http://localhost:8080/v1")).rstrip(
    "/"
)
CHAT_URL = f"{LLM_BASE_URL}/chat/completions"
MODELS_URL = f"{LLM_BASE_URL}/models"

_MODEL_AD: str | None = None


def model_adi() -> str:
    """LLM sunucusunun bildirdigi tam model adi (canli; hata → 'default').

    Eski davranis korunur: ilk cagrida /v1/models okunur ve onbelleklenir;
    sunucu kapali/bozuk ise 'default' doner.
    """
    global _MODEL_AD
    if _MODEL_AD is None:
        try:
            with urllib.request.urlopen(MODELS_URL, timeout=5) as resp:
                veri = json.loads(resp.read())
            mlist = veri.get("models") or []
            _MODEL_AD = (mlist[0].get("model") if mlist else None) or "default"
        except Exception:
            _MODEL_AD = "default"
    return _MODEL_AD


# ---------------------------------------------------------------------------
# Retriever esikleri (olcumle secilmis varsayilanlar; bkz. docs/)
# ---------------------------------------------------------------------------
TAU = float(_deger("KRAG_TAU", "retrieval", "tau", 0.6546))
# fihrist (CLI) esigi — geriye-donuk uyumlu BELLEK_TAU env'i da okunur
FIHRIST_TAU = float(
    os.environ.get("BELLEK_TAU") or _deger("KRAG_FIHRIST_TAU", "retrieval", "fihrist_tau", 0.71)
)
HUB_THRESHOLD = int(_deger("KRAG_HUB_THRESHOLD", "retrieval", "hub_threshold", 61))
# Final küme kabul eşiği (abstention kapısı, 16 Ara): küme skoru bundan düşükse
# kayıt düşer; hepsi düşerse BOŞ küme = bilinçli "bilmiyorum". 0.0 = kapalı
# (varsayılan; opt-in). Kalibre değer (bu projenin altın seti): 0.29
# (bootstrap %95 CI [0.255, 0.300], TAVAN %5 yanlış-kabul).
KUME_MIN_SKOR = float(_deger("KRAG_KUME_MIN_SKOR", "retrieval", "kume_min_skor", 0.0))


# ---------------------------------------------------------------------------
# Veri yollari (loglar, kalibre artefaktlari, SQLite test modu)
# ---------------------------------------------------------------------------
DATA_DIR = Path(
    _yol_deger(
        "KRAG_DATA_DIR",
        "paths",
        "data_dir",
        str(Path.home() / ".local" / "share" / "k-rag"),
    )
)


def data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def artefakt_dir() -> Path:
    p = data_dir() / "artefakt"
    p.mkdir(parents=True, exist_ok=True)
    return p


def log_path(ad: str) -> Path:
    p = data_dir() / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p / ad


def db_yolu() -> Path:
    """SQLite test modu DB yolu (KRAG_DB env); PG varsayilan davranisi icin
    krag_pg.baglanti() KRAG_DB set degilse PG'ye gider — bu fonksiyon yalniz
    KRAG_DB set ise anlam tasir (V2 zinciriyle ayni sozlesme)."""
    return Path(os.environ.get("KRAG_DB") or (data_dir() / "bellek.db"))
