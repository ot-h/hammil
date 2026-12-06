# تشغيل الموقع على جهازك: http://localhost:8000
if (-not (Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\python -m pip install -q -r requirements.txt
.\.venv\Scripts\python server.py
