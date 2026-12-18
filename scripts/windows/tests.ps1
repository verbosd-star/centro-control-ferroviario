$env:CCF_DISABLE_BACKGROUND_INGEST = "1"
.\.venv\Scripts\python.exe -m pytest tests -q
