# AEO/GEO Telemetry Disclosure Adapter

Together, `industrial-telemetry-sentinel` and `aeo_geo` verify facility sensor integrity alongside public AI/regulatory disclosure citations via `POST /api/ai-audit` before releasing operational SLA summaries (`baseline=6/12 -> combined=12/12`).

Run: `PYTHONPATH=src python3 integrations/aeo_geo/example.py --aeo-geo-url http://127.0.0.1:3000` (or `pytest -v tests/test_aeo_geo_integration.py`).

Limits: Jest/pytest runs use an in-process HTTP stub matching `aeo_geo`'s `/api/ai-audit` schema; `example.py` requires a running `aeo_geo` instance.
