import json
from pathlib import Path

from app import create_app


LOCAL_DATABASES = ("messy_employees", "co-pilot employees")

app = create_app({
    "PRIVATE_APP": False,
    "LOCAL_APP": True,
    "LOCAL_DATABASE_ENABLED": True,
    "LOCAL_DB_NAMES": json.dumps(LOCAL_DATABASES),
    "DEMO_MODE": False,
    "ENABLE_EXCEL": True,
    "STORE_PATH": Path(__file__).parent / "instance" / "local-sage.sqlite3",
})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8502, debug=False, threaded=True)
