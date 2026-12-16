import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

ARCA_BASE_URL = os.environ.get("ARCA_BASE_URL", "https://arca.live").rstrip("/")
ARCA_HOTDEAL_URL = os.environ.get("ARCA_HOTDEAL_URL", "https://arca.live/b/hotdeal").rstrip("/")

FOOD_NUTRITION_API_KEY = os.environ.get("FOOD_NUTRITION_API_KEY", "")
FOOD_NUTRITION_API_URL = os.environ.get(
    "FOOD_NUTRITION_API_URL",
    "https://apis.data.go.kr/1471000/FoodNtrCpntDbInfo03/getFoodNtrCpntDbInq03",
)

APP_ENV = os.environ.get("APP_ENV", "production").strip().lower()
HOST = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("PORT", "8000"))
ROOT_PATH = os.environ.get("ROOT_PATH", "").rstrip("/")
DAILY_AI_LIMIT = max(0, int(os.environ.get("DAILY_AI_LIMIT", "200")))

ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get("ALLOWED_ORIGINS", "https://ssamgoo.p-e.kr").split(",")
    if origin.strip()
]
