#!/usr/bin/env python3
"""M116 — lazy-import fail-safe birim testi (15 Ara 2026 denetim fix'i).

Doktrin: torch/transformers gibi ağır GPU yığınları YALNIZ gerektiği fonksiyon
içinde import edilir (lazy); ağır bağımlılık yokken bellek.py ve lib modülleri
ÇALIŞMALI (silent failure yerine açık çalışma). Bu test sys.modules'u blokleyerek
ağır bağımlılıkları 'yok' yapar ve iki yolu doğrular:

  1) Modül importları: bellek + 7 lib modülü bloke ortamda import edilebilmeli
  2) CLI yolu: 'bellek.py ara' (deterministik BM25) bloke ortamda exit 0 olmalı

Çalıştırma: PYTHONPATH=lib /home/gm/_python_venv/bin/python tests/lazy_import_test.py
"""

import subprocess
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ / "src"))

PASS: list[str] = []
FAIL: list[str] = []


def denetle(ad: str, kosul: bool) -> None:
    (PASS if kosul else FAIL).append(ad)
    print(("PASS: " if kosul else "FAIL: ") + ad)


AGIR = ["torch", "transformers", "sentence_transformers", "numpy"]

# --- 1) Modül importları (bloke ortam, bu süreçte) ---------------------------
for m in AGIR:
    # mypy: sys.modules tipi Module bekler; bloklama için None kasıtlı
    sys.modules[m] = None  # type: ignore[assignment]  # 'import m' → ImportError

try:
    import krag.cli  # noqa: F401
    from krag import krag_ets  # noqa: F401
    from krag import krag_fihrist  # noqa: F401
    from krag import krag_graph  # noqa: F401
    from krag import krag_pg  # noqa: F401
    from krag import krag_router  # noqa: F401
    from krag import krag_temporal  # noqa: F401
    from krag import krag_yazma  # noqa: F401

    denetle(
        "krag.cli + 8 modül torch/transformers/numpy OLMADAN import edilebilir",
        True,
    )
except Exception as e:  # noqa: BLE001 — test: hata FAIL, crash değil
    denetle(f"modül importları bloke ortamda patladı: {type(e).__name__}: {e}", False)

# --- 2) CLI yolu (ayrı süreç — bootstrap aynı bloklamayı yapar) --------------
BOOT = PROJ / "tmp" / "_lazy_boot.py"
BOOT.parent.mkdir(exist_ok=True)
BOOT.write_text(
    "import runpy, sys\n"
    f"sys.path.insert(0, {str(PROJ / 'src')!r})\n"
    f"for _m in {AGIR!r}:\n"
    "    sys.modules[_m] = None\n"
    f"sys.argv = ['krag', *sys.argv[1:]]\n"
    "runpy.run_module('krag.cli', run_name='__main__')\n",
    encoding="utf-8",
)
r = subprocess.run(
    [sys.executable, str(BOOT), "ara", "konsolidasyon"],
    capture_output=True,
    text=True,
    timeout=120,
)
denetle(
    f"CLI 'ara' bloke ortamda exit 0 (gerçek: {r.returncode})",
    r.returncode == 0 and "konsolidasyon" in (r.stdout or "").lower(),
)

print(f"\nSONUÇ: {len(PASS)} PASS, {len(FAIL)} FAIL" + (f" → {FAIL}" if FAIL else ""))
sys.exit(1 if FAIL else 0)
