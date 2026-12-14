import os
import psycopg
from dotenv import load_dotenv

load_dotenv()
url = os.environ["DATABASE_URL"]
sep = "&" if "?" in url else "?"

for mode in ("disable", "require"):
    try:
        conn = psycopg.connect(f"{url}{sep}connect_timeout=10&sslmode={mode}")
        print(mode, "-> OK, Postgres", conn.info.server_version)
        conn.close()
    except Exception as e:
        print(mode, "->", type(e).__name__, str(e).splitlines()[0] if str(e) else "")