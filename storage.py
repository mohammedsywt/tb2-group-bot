import asyncio
import json
import logging
import os
from typing import Any

from config import (
    CLOSE_HOUR,
    CLOSE_MINUTE,
    DEFAULT_ABUSIVE_WORDS,
    DEFAULT_BAN_WORDS,
    DEFAULT_WELCOME_ENABLED,
    DEFAULT_WELCOME_TEXT,
    OPEN_HOUR,
    OPEN_MINUTE,
)

logger = logging.getLogger(__name__)
DATA_DIR = os.getenv("DATA_DIR", "/data").strip() or "/data"
os.makedirs(DATA_DIR, exist_ok=True)
DATA_FILE = os.path.join(DATA_DIR, "bot_data.json")
_IO_LOCK = asyncio.Lock()


def default_chat_settings() -> dict[str, Any]:
  return {
      "schedule_enabled": True,
      "open_hour": OPEN_HOUR,
      "open_minute": OPEN_MINUTE,
      "close_hour": CLOSE_HOUR,
      "close_minute": CLOSE_MINUTE,
      "is_closed_by_schedule": False,
      "last_schedule_action": "",  # "open:YYYY-MM-DD" أو "close:YYYY-MM-DD"
      "welcome_enabled": DEFAULT_WELCOME_ENABLED,
      "welcome_text": DEFAULT_WELCOME_TEXT,
      "raid_mode": False,  # وضع الطوارئ / التشديد المؤقت
  }


def _default_data() -> dict[str, Any]:
  return {
      "abusive_words": list(DEFAULT_ABUSIVE_WORDS),
      "ban_words": list(DEFAULT_BAN_WORDS),
      "muted_users": {},  # { "chat_id:user_id": unmute_timestamp }
      "nameless_muted": [],  # ["chat_id:user_id"]
      "known_names": {},  # { "user_id": "Full Name" }
      "managed_chats": [],  # [chat_id]
      "warnings": {},  # { "chat_id:user_id": count }
      "chat_settings": {},  # { "chat_id": {...} }
      "audit_logs": [],  # [{"time": "...", "chat_id": 0, "text": "..."}]
  }


def load_data() -> dict[str, Any]:
  if not os.path.exists(DATA_FILE):
    data = _default_data()
    save_data_sync(data)
    return data
  try:
    with open(DATA_FILE, "r", encoding="utf-8") as f:
      loaded = json.load(f)
      if not isinstance(loaded, dict):
        raise ValueError("صيغة ملف البيانات غير صالحة")
      base = _default_data()
      base.update(loaded)

      settings_map: dict[str, Any] = base.get("chat_settings", {})
      for cid in base.get("managed_chats", []):
        key = str(cid)
        merged = default_chat_settings()
        if isinstance(settings_map.get(key), dict):
          merged.update(settings_map[key])
        settings_map[key] = merged
      base["chat_settings"] = settings_map
      return base
  except Exception as e:
    logger.error(f"فشل تحميل {DATA_FILE}، سيتم استخدام القيم الافتراضية: {e}")
    return _default_data()


def save_data_sync(data: dict[str, Any]) -> None:
  tmp_file = f"{DATA_FILE}.tmp"
  with open(tmp_file, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
  os.replace(tmp_file, DATA_FILE)


async def save_data_async(data: dict[str, Any]) -> None:
  async with _IO_LOCK:
    await asyncio.to_thread(save_data_sync, data)
