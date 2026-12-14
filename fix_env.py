from getpass import getpass
from pathlib import Path
from urllib.parse import quote

env_file = Path(__file__).resolve().parent / ".env"
password = quote(getpass("Database password (typing is hidden): ").strip(), safe="")

lines = [
    line for line in env_file.read_text(encoding="utf-8-sig").splitlines()
    if "DATABASE_URL" not in line
]
lines.append(
    f"DATABASE_URL=postgresql://chicano_backend_user:{password}"
    "@localhost:5432/chicano_backend_db"
)
env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("Fixed:", env_file)