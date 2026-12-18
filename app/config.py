import os

from dotenv import load_dotenv

load_dotenv()

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")

# PostgreSQL is used when DATABASE_URL is configured (Render).
# SQLite remains the default for local development and tests.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "sunnest.db")

SERVICE_AREA = ["ahmedabad", "gandhinagar", "vadodara", "surat", "rajkot"]
MIN_BILL = 1500
MAX_HISTORY = 12
MAX_AGENT_ITERATIONS = int(os.getenv("MAX_AGENT_ITERATIONS", "5"))
