import getpass
import urllib.parse
from pathlib import Path

env = Path(__file__).with_name(".env")
password = getpass.getpass("Database password (typing is hidden): ")
url = ("postgresql://chicano_backend_user:" + urllib.parse.quote(password, safe="")
       + "@66.42.83.140:5432/chicano_backend_db")

lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
lines = [l for l in lines if not l.strip().startswith("DATABASE_URL")]   # remove old/broken ones
lines.append("DATABASE_URL=" + url)
env.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("Saved. Host is now 66.42.83.140")