import asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta
import logging
import random
import re
from zoneinfo import ZoneInfo

import httpx
from telegram import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    BOT_TOKEN,
    FLOOD_MAX_MESSAGES,
    FLOOD_MUTE_MINUTES,
    FLOOD_WINDOW_SECONDS,
    HOMS_CITY,
    HOMS_COUNTRY,
    HOMS_LAT,
    HOMS_LON,
    MAX_WARNINGS,
    OPEN_HOUR,
    OPEN_MINUTE,
    OWNER_ID,
    PRAYER_REMINDER_MINUTES,
    TIMEZONE,
    WARN_MUTE_HOURS,
    ZIKR_INTERVAL_MINUTES,
)
from storage import default_chat_settings, load_data, save_data_async

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TZ = ZoneInfo(TIMEZONE)
DATA = load_data()

# ذاكرة مؤقتة لمراقبة التكرار والإغراق: { "chat_id:user_id": deque([(timestamp, norm_text), ...]) }
FLOOD_TRACKER: dict[str, deque[tuple[float, str]]] = defaultdict(deque)

# كاش مؤقت لصلاحيات المشرفين لتسريع فحص الرسائل: { (chat_id, user_id): (is_priv, expire_ts) }
ADMIN_CACHE: dict[tuple[int, int], tuple[bool, float]] = {}
ADMIN_CACHE_TTL_SECONDS = 180.0

# كاش يومي لمواقيت الصلاة: ("YYYY-MM-DD", {"Fajr": "05:12", ...})
PRAYER_CACHE: tuple[str, dict[str, str]] | None = None

PRAYER_NAMES_AR = {
    "Fajr": "الفجر",
    "Dhuhr": "الظهر",
    "Asr": "العصر",
    "Maghrib": "المغرب",
    "Isha": "العشاء",
}
DEFAULT_AZKAR_LIST = [
    "سُبْحَانَ اللَّهِ وَبِحَمْدِهِ، سُبْحَانَ اللَّهِ الْعَظِيمِ.",
    "لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ.",
    "أَسْتَغْفِرُ اللَّهَ الْعَظِيمَ الَّذِي لَا إِلَهَ إِلَّا هُوَ الْحَيَّ الْقَيُّومَ وَأَتُوبُ إِلَيْهِ.",
    "اللَّهُمَّ صَلِّ وَسَلِّمْ وَبَارِكْ عَلَى نَبِيِّنَا مُحَمَّدٍ.",
    "لَا حَوْلَ وَلَا قُوَّةَ إِلَّا بِاللَّهِ الْعَلِيِّ الْعَظِيمِ.",
    "سُبْحَانَ اللَّهِ، وَالْحَمْدُ لِلَّهِ، وَلَا إِلَهَ إِلَّا اللَّهُ، وَاللَّهُ أَكْبَرُ.",
    "رَبِّ اغْفِرْ لِي وَتُبْ عَلَيَّ إِنَّكَ أَنْتَ التَّوَّابُ الْغَفُورُ.",
    "حَسْبُنَا اللَّهُ وَنِعْمَ الْوَكِيلُ.",
]

try:
  from config import AZKAR_LIST as _CONFIG_AZKAR

  AZKAR_LIST = (
      list(_CONFIG_AZKAR) if _CONFIG_AZKAR else list(DEFAULT_AZKAR_LIST)
  )
except ImportError:
  AZKAR_LIST = list(DEFAULT_AZKAR_LIST)
# تعبير نمطي لاكتشاف جميع أنواع الروابط
URL_REGEX = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|"
    r"\b[a-zA-Z0-9-]+\.(com|net|org|io|me|sy|edu|gov|co|info|xyz|app|link|site)\b(/\S*)?)",
    re.IGNORECASE,
)

# التحقق من وجود حرف حقيقي واحد على الأقل (عربي، إنجليزي، أو رقم)
VALID_NAME_REGEX = re.compile(r"[a-zA-Z\u0600-\u06FF0-9]")

# كتم مخصص بالرد: كتم 30د أو كتم 2س أو كتم 1ي
CUSTOM_MUTE_REGEX = re.compile(r"^كتم\s+(\d+)\s*(د|دقيقة|س|ساعة|ي|يوم)$")

# تعديل أوقات الفتح والإغلاق: فتح 08:30 أو اغلاق 23:00
TIME_SET_REGEX = re.compile(r"^(فتح|اغلاق|إغلاق)\s+(\d{1,2}):(\d{2})$")

ARABIC_DIACRITICS_REGEX = re.compile(r"[\u064B-\u065F\u0670]")

MUTE_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

UNMUTE_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


# --- دوال مساعدة ---
def is_owner(user_id: int) -> bool:
  return user_id == OWNER_ID


def normalize_arabic_text(text: str) -> str:
  cleaned = ARABIC_DIACRITICS_REGEX.sub("", text.lower())
  replacements = {
      "أ": "ا",
      "إ": "ا",
      "آ": "ا",
      "ى": "ي",
      "ة": "ه",
      "ؤ": "و",
      "ئ": "ي",
  }
  for src, dst in replacements.items():
    cleaned = cleaned.replace(src, dst)
  return re.sub(r"\s+", " ", cleaned).strip()


def contains_word(normalized_text: str, word: str) -> bool:
  norm_word = normalize_arabic_text(word)
  if not norm_word:
    return False
  pattern = rf"(?<![a-zA-Z\u0600-\u06FF0-9_]){re.escape(norm_word)}(?![a-zA-Z\u0600-\u06FF0-9_])"
  return bool(re.search(pattern, normalized_text))


async def is_admin_or_owner(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
  user = update.effective_user
  chat = update.effective_chat
  if not user or not chat:
    return False
  if is_owner(user.id):
    return True
  if chat.type not in ["group", "supergroup"]:
    return False

  now_ts = datetime.now(TZ).timestamp()
  cache_key = (chat.id, user.id)
  cached = ADMIN_CACHE.get(cache_key)
  if cached and now_ts < cached[1]:
    return cached[0]

  try:
    member = await context.bot.get_chat_member(chat.id, user.id)
    is_priv = member.status in [
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ]
    ADMIN_CACHE[cache_key] = (is_priv, now_ts + ADMIN_CACHE_TTL_SECONDS)
    return is_priv
  except Exception as e:
    logger.warning(f"تعذر التحقق من صلاحية العضو {user.id}: {e}")
    return False


def get_full_name(user) -> str:
  parts = [user.first_name or "", user.last_name or ""]
  return " ".join(p for p in parts if p).strip()


def has_valid_name(name: str) -> bool:
  return bool(VALID_NAME_REGEX.search(name))


def get_chat_cfg(chat_id: int) -> dict:
  settings_map = DATA.setdefault("chat_settings", {})
  key = str(chat_id)
  cfg = default_chat_settings()
  if isinstance(settings_map.get(key), dict):
    cfg.update(settings_map[key])
  settings_map[key] = cfg
  return cfg


async def register_chat(chat_id: int) -> None:
  changed = False
  if chat_id not in DATA["managed_chats"]:
    DATA["managed_chats"].append(chat_id)
    changed = True
  key = str(chat_id)
  if key not in DATA.setdefault("chat_settings", {}):
    DATA["chat_settings"][key] = default_chat_settings()
    changed = True
  if changed:
    await save_data_async(DATA)


async def notify_owner_silent(
    context: ContextTypes.DEFAULT_TYPE, text: str
) -> None:
  if not OWNER_ID:
    return
  try:
    await context.bot.send_message(
        chat_id=OWNER_ID,
        text=text,
        parse_mode=ParseMode.MARKDOWN,
        disable_notification=True,
    )
  except Exception as e:
    logger.warning(f"تعذر إرسال إشعار للمالك: {e}")


async def apply_mute(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    until_dt: datetime | None = None,
):
  await context.bot.restrict_chat_member(
      chat_id=chat_id,
      user_id=user_id,
      permissions=MUTE_PERMISSIONS,
      until_date=until_dt,
  )
  key = f"{chat_id}:{user_id}"
  if until_dt:
    DATA["muted_users"][key] = until_dt.timestamp()
  else:
    DATA["muted_users"].pop(key, None)
  await save_data_async(DATA)


async def apply_unmute(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int
):
  await context.bot.restrict_chat_member(
      chat_id=chat_id,
      user_id=user_id,
      permissions=UNMUTE_PERMISSIONS,
  )
  key = f"{chat_id}:{user_id}"
  changed = False
  if DATA["muted_users"].pop(key, None) is not None:
    changed = True
  if key in DATA["nameless_muted"]:
    DATA["nameless_muted"].remove(key)
    changed = True
  if changed:
    await save_data_async(DATA)


def parse_duration_to_delta(amount: int, unit: str) -> timedelta:
  if unit in ("د", "دقيقة"):
    return timedelta(minutes=amount)
  if unit in ("س", "ساعة"):
    return timedelta(hours=amount)
  return timedelta(days=amount)


def format_duration_ar(amount: int, unit: str) -> str:
  if unit in ("د", "دقيقة"):
    if amount == 1:
      return "دقيقة واحدة"
    if amount == 2:
      return "دقيقتين"
    if 3 <= amount <= 10:
      return f"{amount} دقائق"
    return f"{amount} دقيقة"

  if unit in ("س", "ساعة"):
    if amount == 1:
      return "ساعة واحدة"
    if amount == 2:
      return "ساعتين"
    if 3 <= amount <= 10:
      return f"{amount} ساعات"
    return f"{amount} ساعة"

  if amount == 1:
    return "يوم واحد"
  if amount == 2:
    return "يومين"
  if 3 <= amount <= 10:
    return f"{amount} أيام"
  return f"{amount} يوماً"


# --- مراقبة انضمام الأعضاء وفحص الأسماء والترحيب ---
async def track_member_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
  result = update.chat_member
  if not result:
    return

  chat = result.chat
  if chat.type not in ["group", "supergroup"]:
    return
  await register_chat(chat.id)
  cfg = get_chat_cfg(chat.id)

  old_status = result.old_chat_member.status
  new_status = result.new_chat_member.status
  user = result.new_chat_member.user

  if user.is_bot:
    return

  if old_status in [
      ChatMemberStatus.LEFT,
      ChatMemberStatus.BANNED,
  ] and new_status in [
      ChatMemberStatus.MEMBER,
      ChatMemberStatus.RESTRICTED,
  ]:
    full_name = get_full_name(user)
    uid_str = str(user.id)
    need_save = False
    if DATA["known_names"].get(uid_str) != full_name:
      DATA["known_names"][uid_str] = full_name
      need_save = True

    if not has_valid_name(full_name):
      try:
        await apply_mute(context, chat.id, user.id, until_dt=None)
        key = f"{chat.id}:{user.id}"
        if key not in DATA["nameless_muted"]:
          DATA["nameless_muted"].append(key)
          need_save = True
        if need_save:
          await save_data_async(DATA)
        await context.bot.send_message(
            chat_id=chat.id,
            text=(
                f"تم كتم العضو [{full_name or 'حساب بلا اسم'}](tg://user?id={user.id}) "
                "تلقائياً لأن اسمه عبارة عن رموز فقط. يرجى وضع اسم حقيقي ثم مراسلة الإدارة."
            ),
            parse_mode=ParseMode.MARKDOWN,
            disable_notification=True,
        )
      except Exception as e:
        logger.error(f"فشل كتم العضو بلا اسم: {e}")
      return

    if need_save:
      await save_data_async(DATA)

    if cfg.get("welcome_enabled", True):
      welcome_tpl = cfg.get("welcome_text") or ""
      msg_text = welcome_tpl.replace("{name}", full_name or "عضونا الجديد")
      try:
        await context.bot.send_message(
            chat_id=chat.id,
            text=msg_text,
            disable_notification=True,
        )
      except Exception as e:
        logger.error(f"فشل إرسال رسالة الترحيب: {e}")


# --- فحص تغيير الاسم وفك الكتم التلقائي عند تعديله ---
async def check_name_change(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  user = update.effective_user
  chat = update.effective_chat
  if not user or not chat or user.is_bot:
    return
  if chat.type not in ["group", "supergroup"]:
    return

  uid_str = str(user.id)
  current_name = get_full_name(user)
  old_name = DATA["known_names"].get(uid_str)

  if old_name is None:
    DATA["known_names"][uid_str] = current_name
    return

  if old_name != current_name:
    DATA["known_names"][uid_str] = current_name
    key = f"{chat.id}:{user.id}"
    if key in DATA["nameless_muted"] and has_valid_name(current_name):
      try:
        await apply_unmute(context, chat.id, user.id)
      except Exception as e:
        logger.error(f"خطأ بفك الكتم بعد تعديل الاسم: {e}")


# --- فتح وإغلاق مجموعة واحدة ---
async def open_single_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, announce: bool = True
) -> None:
  await context.bot.set_chat_permissions(
      chat_id=chat_id, permissions=UNMUTE_PERMISSIONS
  )
  cfg = get_chat_cfg(chat_id)
  cfg["is_closed_by_schedule"] = False
  if announce:
    await context.bot.send_message(
        chat_id=chat_id,
        text="صباح الخير، تم فتح الدردشة في المجموعة.",
    )


async def close_single_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, announce: bool = True
) -> None:
  await context.bot.set_chat_permissions(
      chat_id=chat_id, permissions=MUTE_PERMISSIONS
  )
  cfg = get_chat_cfg(chat_id)
  cfg["is_closed_by_schedule"] = True
  if announce:
    cfg_open_h = cfg.get("open_hour", OPEN_HOUR)
    cfg_open_m = cfg.get("open_minute", OPEN_MINUTE)
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"تصبحون على خير، تم إغلاق الدردشة حتى الساعة {cfg_open_h:02d}:{cfg_open_m:02d}.",
    )


# --- فحص الجدولة اليومية لكل مجموعة كل دقيقة ---
async def check_scheduled_chats(context: ContextTypes.DEFAULT_TYPE):
  now = datetime.now(TZ)
  today_str = now.strftime("%Y-%m-%d")
  changed = False

  for chat_id in list(DATA["managed_chats"]):
    cfg = get_chat_cfg(chat_id)
    if not cfg.get("schedule_enabled", True):
      continue

    open_h = int(cfg.get("open_hour", OPEN_HOUR))
    open_m = int(cfg.get("open_minute", OPEN_MINUTE))
    close_h = int(cfg.get("close_hour", 0))
    close_m = int(cfg.get("close_minute", 0))

    last_action = cfg.get("last_schedule_action", "")

    if now.hour == open_h and now.minute == open_m:
      tag = f"open:{today_str}"
      if last_action != tag:
        try:
          await open_single_chat(context, chat_id, announce=True)
          cfg["last_schedule_action"] = tag
          changed = True
        except Exception as e:
          logger.error(f"فشل فتح المجموعة {chat_id}: {e}")

    elif now.hour == close_h and now.minute == close_m:
      tag = f"close:{today_str}"
      if last_action != tag:
        try:
          await close_single_chat(context, chat_id, announce=True)
          cfg["last_schedule_action"] = tag
          changed = True
        except Exception as e:
          logger.error(f"فشل إغلاق المجموعة {chat_id}: {e}")

  if changed:
    await save_data_async(DATA)


# --- فحص دوري لفك الكتم المؤقت وتنظيف الذاكرة المؤقتة ---
async def maintenance_tick(context: ContextTypes.DEFAULT_TYPE):
  now_ts = datetime.now(TZ).timestamp()

  expired_keys = [
      key for key, ts in DATA["muted_users"].items() if now_ts >= ts
  ]
  for key in expired_keys:
    try:
      chat_id_str, user_id_str = key.split(":", 1)
      await apply_unmute(context, int(chat_id_str), int(user_id_str))
    except Exception as e:
      logger.error(f"فشل فك الكتم التلقائي لـ {key}: {e}")
      DATA["muted_users"].pop(key, None)
      await save_data_async(DATA)

  stale_admin_keys = [
      k for k, (_, exp) in ADMIN_CACHE.items() if now_ts >= exp
  ]
  for k in stale_admin_keys:
    ADMIN_CACHE.pop(k, None)

  stale_flood_keys = []
  for f_key, q in FLOOD_TRACKER.items():
    while q and (now_ts - q[0][0]) > FLOOD_WINDOW_SECONDS:
      q.popleft()
    if not q:
      stale_flood_keys.append(f_key)
  for f_key in stale_flood_keys:
    FLOOD_TRACKER.pop(f_key, None)


# --- خدمات الطقس وأوقات الصلاة والأذكار والإحصائيات ---
async def fetch_homs_weather_text() -> str:
  url = (
      f"https://api.open-meteo.com/v1/forecast?"
      f"latitude={HOMS_LAT}&longitude={HOMS_LON}&current_weather=true"
  )
  async with httpx.AsyncClient(timeout=8) as client:
    resp = await client.get(url)
    resp.raise_for_status()
    data = resp.json()
    cw = data.get("current_weather", {})
    temp = cw.get("temperature", "—")
    wind = cw.get("windspeed", "—")
    return (
        f"الطقس الحالي في **{HOMS_CITY}** (حمص):\n"
        f"• الحرارة: **{temp}°C**\n"
        f"• سرعة الرياح: **{wind} كم/س**"
    )


async def send_homs_weather(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  if not update.message:
    return
  try:
    msg = await fetch_homs_weather_text()
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
  except Exception:
    await update.message.reply_text("تعذر جلب حالة الطقس حالياً.")


async def fetch_prayer_times_text() -> str:
  async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
    resp = await client.get(
        "https://api.aladhan.com/v1/timingsByCity",
        params={"city": HOMS_CITY, "country": HOMS_COUNTRY, "method": 4},
    )
  resp.raise_for_status()
  timings = resp.json()["data"]["timings"]
  return (
      f"أوقات الصلاة اليوم في **حمص**:\n"
      f"• الفجر: `{timings['Fajr']}`\n"
      f"• الشروق: `{timings['Sunrise']}`\n"
      f"• الظهر: `{timings['Dhuhr']}`\n"
      f"• العصر: `{timings['Asr']}`\n"
      f"• المغرب: `{timings['Maghrib']}`\n"
      f"• العشاء: `{timings['Isha']}`\n\n"
      f"_«أَلَا بِذِكْرِ اللَّهِ تَطْمَئِنُّ الْقُلُوبُ»_"
  )


async def cmd_prayer(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return
  try:
    msg = await fetch_prayer_times_text()
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
  except Exception:
    await update.message.reply_text("تعذر جلب أوقات الصلاة حالياً.")


async def get_today_prayer_timings(today_str: str) -> dict[str, str]:
  global PRAYER_CACHE
  if PRAYER_CACHE and PRAYER_CACHE[0] == today_str:
    return PRAYER_CACHE[1]

  async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
    resp = await client.get(
        "https://api.aladhan.com/v1/timingsByCity",
        params={"city": HOMS_CITY, "country": HOMS_COUNTRY, "method": 4},
    )
  resp.raise_for_status()
  raw_timings = resp.json()["data"]["timings"]
  cleaned = {
      k: str(raw_timings[k]).split()[0][:5]
      for k in PRAYER_NAMES_AR
      if k in raw_timings
  }
  PRAYER_CACHE = (today_str, cleaned)
  return cleaned


async def check_prayer_alerts(context: ContextTypes.DEFAULT_TYPE):
  if not DATA.get("managed_chats"):
    return

  now = datetime.now(TZ)
  today_str = now.strftime("%Y-%m-%d")
  current_hhmm = now.strftime("%H:%M")
  reminder_hhmm = (now + timedelta(minutes=PRAYER_REMINDER_MINUTES)).strftime(
      "%H:%M"
  )

  try:
    timings = await get_today_prayer_timings(today_str)
  except Exception as e:
    logger.warning(f"تعذر جلب مواقيت الصلاة للتنبيه التلقائي: {e}")
    return

  alert_type = None
  matched_prayer = None
  for prayer_key, prayer_time in timings.items():
    if PRAYER_REMINDER_MINUTES > 0 and prayer_time == reminder_hhmm:
      alert_type = "pre"
      matched_prayer = prayer_key
      break
    if prayer_time == current_hhmm:
      alert_type = "adhan"
      matched_prayer = prayer_key
      break

  if not matched_prayer or not alert_type:
    return

  alert_tag = f"{today_str}:{matched_prayer}:{alert_type}"
  if DATA.get("last_prayer_alert") == alert_tag:
    return

  prayer_ar = PRAYER_NAMES_AR[matched_prayer]
  prayer_hhmm = timings[matched_prayer]

  if alert_type == "pre":
    alert_text = (
        f"⏳ تبقى **{PRAYER_REMINDER_MINUTES}** دقائق على أذان **{prayer_ar}** "
        f"في **حمص** ({prayer_hhmm}).\n"
        f"_«حَافِظُوا عَلَى الصَّلَوَاتِ وَالصَّلَاةِ الْوُسْطَىٰ»_"
    )
  else:
    alert_text = (
        f"🕌 حان الآن موعد أذان **{prayer_ar}** حسب التوقيت المحلي لمدينة **حمص** ({prayer_hhmm}).\n"
        f"_«أَلَا بِذِكْرِ اللَّهِ تَطْمَئِنُّ الْقُلُوبُ»_"
    )

  sent_any = False
  for chat_id in list(DATA["managed_chats"]):
    cfg = get_chat_cfg(chat_id)
    if not cfg.get("prayer_alerts_enabled", True):
      continue
    try:
      await context.bot.send_message(
          chat_id=chat_id,
          text=alert_text,
          parse_mode=ParseMode.MARKDOWN,
      )
      sent_any = True
    except Exception as e:
      logger.error(f"فشل إرسال تنبيه صلاة {prayer_ar} للمجموعة {chat_id}: {e}")

  if sent_any:
    DATA["last_prayer_alert"] = alert_tag
    await save_data_async(DATA)


async def send_periodic_zikr(context: ContextTypes.DEFAULT_TYPE):
  if not DATA.get("managed_chats") or not AZKAR_LIST:
    return

  zikr_text = f"🌿 {random.choice(AZKAR_LIST)}"
  for chat_id in list(DATA["managed_chats"]):
    cfg = get_chat_cfg(chat_id)
    if cfg.get("is_closed_by_schedule", False):
      continue
    if not cfg.get("zikr_enabled", True):
      continue
    try:
      await context.bot.send_message(
          chat_id=chat_id,
          text=zikr_text,
          disable_notification=True,
      )
    except Exception as e:
      logger.error(f"فشل إرسال الذكر الدوري للمجموعة {chat_id}: {e}")


def build_stats_text(chat_id: int | None = None) -> str:
  total_chats = len(DATA.get("managed_chats", []))
  total_known_users = len(DATA.get("known_names", {}))
  total_active_mutes = len(DATA.get("muted_users", {}))
  total_nameless = len(DATA.get("nameless_muted", []))
  total_warnings = sum(DATA.get("warnings", {}).values())

  lines = [
      "📊 **إحصائيات البوت والمراقبة:**",
      f"• المجموعات المُدارة: **{total_chats}**",
      f"• الحسابات المسجّلة: **{total_known_users}**",
      f"• الكتم المؤقت النشط: **{total_active_mutes}**",
      f"• المكتومون بسبب الاسم: **{total_nameless}**",
      f"• إجمالي الإنذارات المسجّلة: **{total_warnings}**",
  ]
  if chat_id is not None:
    cfg = get_chat_cfg(chat_id)
    sched_state = "مفعّلة" if cfg.get("schedule_enabled", True) else "معطّلة"
    welc_state = "مفعّل" if cfg.get("welcome_enabled", True) else "معطّل"
    lines.extend([
        "",
        "⚙️ **إعدادات هذه المجموعة:**",
        f"• الجدولة التلقائية: **{sched_state}** ({cfg.get('open_hour', 8):02d}:{cfg.get('open_minute', 0):02d} - {cfg.get('close_hour', 0):02d}:{cfg.get('close_minute', 0):02d})",
        f"• الترحيب التلقائي: **{welc_state}**",
    ])
  return "\n".join(lines)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user:
    return
  if not is_owner(update.effective_user.id):
    return
  chat_id = (
      update.effective_chat.id
      if update.effective_chat
      and update.effective_chat.type in ["group", "supergroup"]
      else None
  )
  await update.message.reply_text(
      build_stats_text(chat_id), parse_mode=ParseMode.MARKDOWN
  )


# --- عرض معلومات حساب ---
async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_chat:
    return
  target = (
      update.message.reply_to_message.from_user
      if update.message.reply_to_message
      and update.message.reply_to_message.from_user
      else update.effective_user
  )
  if not target:
    return

  role = "غير محدد"
  if update.effective_chat.type in ["group", "supergroup"]:
    try:
      member = await context.bot.get_chat_member(
          update.effective_chat.id, target.id
      )
      status_map = {
          ChatMemberStatus.OWNER: "مالك المجموعة",
          ChatMemberStatus.ADMINISTRATOR: "مشرف",
          ChatMemberStatus.MEMBER: "عضو",
          ChatMemberStatus.RESTRICTED: "مقيّد / مكتوم",
          ChatMemberStatus.LEFT: "غادر المجموعة",
          ChatMemberStatus.BANNED: "محظور",
      }
      role = status_map.get(member.status, "غير معروف")
    except Exception:
      role = "تعذر جلب الصفة"

  warn_count = 0
  if update.effective_chat.type in ["group", "supergroup"]:
    warn_count = DATA.get("warnings", {}).get(
        f"{update.effective_chat.id}:{target.id}", 0
    )

  username = f"@{target.username}" if target.username else "لا يوجد"
  text = (
      f"معلومات الحساب:\n"
      f"• الاسم: **{get_full_name(target) or '—'}**\n"
      f"• المعرف (ID): `{target.id}`\n"
      f"• اليوزر: {username}\n"
      f"• الصفة: **{role}**\n"
      f"• الإنذارات: **{warn_count}/{MAX_WARNINGS}**"
  )
  await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


# --- أوامر المالك ---
async def cmd_mute_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user or not update.effective_chat:
    return
  if not is_owner(update.effective_user.id):
    return

  try:
    await update.message.delete()
  except Exception:
    pass

  reply = update.message.reply_to_message
  if not reply or not reply.from_user:
    return

  until = datetime.now(TZ) + timedelta(days=1)
  await apply_mute(context, update.effective_chat.id, reply.from_user.id, until)


async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user or not update.effective_chat:
    return
  if not is_owner(update.effective_user.id):
    return

  try:
    await update.message.delete()
  except Exception:
    pass

  target_id = None
  if update.message.reply_to_message and update.message.reply_to_message.from_user:
    target_id = update.message.reply_to_message.from_user.id
  elif context.args and context.args[0].isdigit():
    target_id = int(context.args[0])

  if target_id:
    await apply_unmute(context, update.effective_chat.id, target_id)


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user or not update.effective_chat:
    return
  if not is_owner(update.effective_user.id):
    return

  try:
    await update.message.delete()
  except Exception:
    pass

  target_id = None
  if update.message.reply_to_message and update.message.reply_to_message.from_user:
    target_id = update.message.reply_to_message.from_user.id
  elif context.args and context.args[0].isdigit():
    target_id = int(context.args[0])

  if target_id:
    await context.bot.unban_chat_member(
        chat_id=update.effective_chat.id,
        user_id=target_id,
        only_if_banned=True,
    )


async def cmd_set_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user or not update.effective_chat:
    return
  if not is_owner(update.effective_user.id):
    return
  if update.effective_chat.type not in ["group", "supergroup"]:
    return

  await register_chat(update.effective_chat.id)
  cfg = get_chat_cfg(update.effective_chat.id)
  new_text = " ".join(context.args or []).strip()
  if not new_text:
    await update.message.reply_text(
        "استخدم الأمر بهذا الشكل:\n`/setwelcome أهلاً بك {name} في المجموعة.`",
        parse_mode=ParseMode.MARKDOWN,
    )
    return

  cfg["welcome_text"] = new_text
  cfg["welcome_enabled"] = True
  await save_data_async(DATA)
  await update.message.reply_text("تم تحديث رسالة الترحيب وتفعيلها.")


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user:
    return
  if not is_owner(update.effective_user.id):
    return

  await update.message.reply_text("جاري إيقاف البوت لإعادة التشغيل...")
  context.application.stop_running()


# --- لوحة التحكم التفاعلية ---
def build_panel_keyboard() -> InlineKeyboardMarkup:
  keyboard = [
      [
          InlineKeyboardButton("فتح الكروب الآن", callback_data="open_now"),
          InlineKeyboardButton("قفل الكروب الآن", callback_data="close_now"),
      ],
      [
          InlineKeyboardButton("الجدولة التلقائية", callback_data="toggle_sched"),
          InlineKeyboardButton("رسالة الترحيب", callback_data="toggle_welc"),
      ],
      [
          InlineKeyboardButton("الكلمات المسيئة", callback_data="list_abusive"),
          InlineKeyboardButton("كلمات الحظر الفوري", callback_data="list_ban"),
      ],
      [
          InlineKeyboardButton("أوقات الصلاة", callback_data="show_prayer"),
          InlineKeyboardButton("إحصائيات", callback_data="show_stats"),
      ],
      [
          InlineKeyboardButton("إيقاف / إعادة تشغيل", callback_data="restart_bot"),
      ],
  ]
  return InlineKeyboardMarkup(keyboard)


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message or not update.effective_user:
    return
  if not is_owner(update.effective_user.id):
    return
  await update.message.reply_text(
      "لوحة التحكم السريعة للبوت:", reply_markup=build_panel_keyboard()
  )


async def handle_panel_buttons(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  query = update.callback_query
  if not query or not query.from_user or not query.message:
    return
  if not is_owner(query.from_user.id):
    await query.answer("غير مصرح لك.", show_alert=True)
    return

  await query.answer()
  action = query.data
  chat_id = query.message.chat.id
  cfg = get_chat_cfg(chat_id)

  if action == "open_now":
    await open_single_chat(context, chat_id, announce=False)
    await save_data_async(DATA)
    await query.edit_message_text(
        "تم فتح الدردشة في المجموعة.", reply_markup=build_panel_keyboard()
    )
  elif action == "close_now":
    await close_single_chat(context, chat_id, announce=False)
    await save_data_async(DATA)
    await query.edit_message_text(
        "تم إغلاق الدردشة في المجموعة.", reply_markup=build_panel_keyboard()
    )
  elif action == "toggle_sched":
    cfg["schedule_enabled"] = not cfg.get("schedule_enabled", True)
    await save_data_async(DATA)
    state_txt = "مفعّلة" if cfg["schedule_enabled"] else "معطّلة"
    await query.edit_message_text(
        f"تم جعل الجدولة التلقائية: **{state_txt}**\n"
        "لتغيير الوقت أرسل مثلاً: `فتح 08:00` أو `اغلاق 00:00`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_panel_keyboard(),
    )
  elif action == "toggle_welc":
    cfg["welcome_enabled"] = not cfg.get("welcome_enabled", True)
    await save_data_async(DATA)
    state_txt = "مفعّل" if cfg["welcome_enabled"] else "معطّل"
    await query.edit_message_text(
        f"تم جعل رسالة الترحيب: **{state_txt}**\n"
        "لتعديل النص استخدم: `/setwelcome النص {name}`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_panel_keyboard(),
    )
  elif action == "list_abusive":
    words = " ، ".join(DATA["abusive_words"]) or "لا يوجد"
    await query.edit_message_text(
        f"الكلمات المسيئة (حذف صامت):\n`{words}`\n\n"
        "لإضافة كلمة: `/addbad الكلمة`\nلحذف كلمة: `/delbad الكلمة`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_panel_keyboard(),
    )
  elif action == "list_ban":
    words = " ، ".join(DATA["ban_words"]) or "لا يوجد"
    await query.edit_message_text(
        f"كلمات الحظر الفوري:\n`{words}`\n\n"
        "لإضافة كلمة: `/addban الكلمة`\nلحذف كلمة: `/delban الكلمة`",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_panel_keyboard(),
    )
  elif action == "show_prayer":
    try:
      prayer_msg = await fetch_prayer_times_text()
      await query.message.reply_text(prayer_msg, parse_mode=ParseMode.MARKDOWN)
    except Exception:
      await query.message.reply_text("تعذر جلب أوقات الصلاة حالياً.")
  elif action == "show_stats":
    await query.message.reply_text(
        build_stats_text(chat_id), parse_mode=ParseMode.MARKDOWN
    )
  elif action == "restart_bot":
    await query.edit_message_text("جاري إيقاف البوت لإعادة التشغيل...")
    context.application.stop_running()


# --- أوامر تعديل قوائم الكلمات للمالك ---
async def manage_word_list(
    update: Update, list_key: str, mode: str, args: list[str] | None
):
  if not update.message or not update.effective_user:
    return
  if not is_owner(update.effective_user.id):
    return
  try:
    await update.message.delete()
  except Exception:
    pass
  if not args:
    return
  word = " ".join(args).strip().lower()
  if not word:
    return

  target_list: list[str] = DATA[list_key]
  if mode == "add" and word not in target_list:
    target_list.append(word)
    await save_data_async(DATA)
  elif mode == "del" and word in target_list:
    target_list.remove(word)
    await save_data_async(DATA)


async def cmd_addbad(update: Update, context: ContextTypes.DEFAULT_TYPE):
  await manage_word_list(update, "abusive_words", "add", context.args)


async def cmd_delbad(update: Update, context: ContextTypes.DEFAULT_TYPE):
  await manage_word_list(update, "abusive_words", "del", context.args)


async def cmd_addban(update: Update, context: ContextTypes.DEFAULT_TYPE):
  await manage_word_list(update, "ban_words", "add", context.args)


async def cmd_delban(update: Update, context: ContextTypes.DEFAULT_TYPE):
  await manage_word_list(update, "ban_words", "del", context.args)


# --- فحص التكرار والإغراق (Anti-Flood) ---
def check_flood(chat_id: int, user_id: int, norm_text: str) -> bool:
  now_ts = datetime.now(TZ).timestamp()
  key = f"{chat_id}:{user_id}"
  q = FLOOD_TRACKER[key]

  while q and (now_ts - q[0][0]) > FLOOD_WINDOW_SECONDS:
    q.popleft()

  q.append((now_ts, norm_text))

  if len(q) >= FLOOD_MAX_MESSAGES:
    q.clear()
    return True

  if norm_text:
    same_count = sum(1 for _, prev_txt in q if prev_txt == norm_text)
    if same_count >= 3:
      q.clear()
      return True

  return False


# --- المعالج الرئيسي للرسائل ---
async def monitor_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return

  chat = update.effective_chat
  user = update.effective_user
  if not chat or not user or chat.type not in ["group", "supergroup"]:
    return

  if chat.id not in DATA["managed_chats"]:
    await register_chat(chat.id)

  if user.is_bot:
    return

  text = (update.message.text or update.message.caption or "").strip()
  norm_text = normalize_arabic_text(text)
  is_privileged = await is_admin_or_owner(update, context)

  # 1) تفاعلات المشرفين والمالك بالرد على رسالة أو ضبط أوقات المجموعة
  if is_privileged:
    time_match = TIME_SET_REGEX.match(norm_text)
    if time_match and is_owner(user.id):
      action_word, h_str, m_str = time_match.groups()
      hour, minute = int(h_str), int(m_str)
      if 0 <= hour <= 23 and 0 <= minute <= 59:
        cfg = get_chat_cfg(chat.id)
        if action_word == "فتح":
          cfg["open_hour"] = hour
          cfg["open_minute"] = minute
          cfg["schedule_enabled"] = True
          cfg["last_schedule_action"] = ""
          await save_data_async(DATA)
          await update.message.reply_text(
              f"تم ضبط وقت الفتح التلقائي على `{hour:02d}:{minute:02d}`.",
              parse_mode=ParseMode.MARKDOWN,
          )
        else:
          cfg["close_hour"] = hour
          cfg["close_minute"] = minute
          cfg["schedule_enabled"] = True
          cfg["last_schedule_action"] = ""

          now = datetime.now(TZ)
          target_dt = now.replace(
              hour=hour, minute=minute, second=0, microsecond=0
          )
          if now >= target_dt:
            await close_single_chat(context, chat.id, announce=True)
            cfg["last_schedule_action"] = f"close:{now.strftime('%Y-%m-%d')}"

          await save_data_async(DATA)
          await update.message.reply_text(
              f"تم ضبط وقت الإغلاق التلقائي على `{hour:02d}:{minute:02d}`.",
              parse_mode=ParseMode.MARKDOWN,
          )
      return

    if update.message.reply_to_message:
      target_user = update.message.reply_to_message.from_user
      if target_user and not target_user.is_bot:
        if text == "نام":
          try:
            await update.message.delete()
            now = datetime.now(TZ)
            next_open = now.replace(
                hour=OPEN_HOUR, minute=OPEN_MINUTE, second=0, microsecond=0
            )
            if now >= next_open:
              next_open += timedelta(days=1)
            await apply_mute(context, chat.id, target_user.id, next_open)
          except Exception as e:
            logger.error(f"خطأ في أمر نام: {e}")
          return

        mute_match = CUSTOM_MUTE_REGEX.match(norm_text)
        if mute_match:
          amount = int(mute_match.group(1))
          unit = mute_match.group(2)
          if amount > 0:
            try:
              await update.message.delete()
              until = datetime.now(TZ) + parse_duration_to_delta(amount, unit)
              await apply_mute(context, chat.id, target_user.id, until)

              target_name = get_full_name(target_user) or str(target_user.id)
              duration_text = format_duration_ar(amount, unit)

              await context.bot.send_message(
                  chat_id=chat.id,
                  text=(
                      f"🔇 تم كتم العضو [{target_name}](tg://user?id={target_user.id}) "
                      f"لمدة **{duration_text}**."
                  ),
                  parse_mode=ParseMode.MARKDOWN,
              )
            except Exception as e:
              logger.error(f"خطأ في الكتم المخصص: {e}")
          return

        if text == "طرد":
          try:
            await update.message.delete()
            await context.bot.ban_chat_member(
                chat_id=chat.id, user_id=target_user.id
            )
          except Exception as e:
            logger.error(f"خطأ في أمر طرد: {e}")
          return

        if norm_text in ("انذار", "إنذار"):
          try:
            await update.message.delete()
            w_key = f"{chat.id}:{target_user.id}"
            warnings_map = DATA.setdefault("warnings", {})
            count = int(warnings_map.get(w_key, 0)) + 1
            if count >= MAX_WARNINGS:
              warnings_map[w_key] = 0
              await save_data_async(DATA)
              until = datetime.now(TZ) + timedelta(hours=WARN_MUTE_HOURS)
              await apply_mute(context, chat.id, target_user.id, until)
              await context.bot.send_message(
                  chat_id=chat.id,
                  text=(
                      f"تم كتم [{get_full_name(target_user) or target_user.id}](tg://user?id={target_user.id}) "
                      f"لمدة {WARN_MUTE_HOURS} ساعة بعد بلوغ الحد الأقصى للإنذارات ({MAX_WARNINGS})."
                  ),
                  parse_mode=ParseMode.MARKDOWN,
              )
            else:
              warnings_map[w_key] = count
              await save_data_async(DATA)
              await context.bot.send_message(
                  chat_id=chat.id,
                  text=(
                      f"⚠️ تم تسجيل إنذار للعضو [{get_full_name(target_user) or target_user.id}](tg://user?id={target_user.id}) "
                      f"({count}/{MAX_WARNINGS})."
                  ),
                  parse_mode=ParseMode.MARKDOWN,
              )
          except Exception as e:
            logger.error(f"خطأ في تسجيل الإنذار: {e}")
          return

        if norm_text in ("تصفير الانذارات", "تصفير الإنذارات"):
          try:
            await update.message.delete()
            w_key = f"{chat.id}:{target_user.id}"
            DATA.setdefault("warnings", {}).pop(w_key, None)
            await save_data_async(DATA)
            await context.bot.send_message(
                chat_id=chat.id,
                text=(
                    f"تم تصفير إنذارات العضو [{get_full_name(target_user) or target_user.id}](tg://user?id={target_user.id})."
                ),
                parse_mode=ParseMode.MARKDOWN,
            )
          except Exception as e:
            logger.error(f"خطأ في تصفير الإنذارات: {e}")
          return

  # 2) الطقس في حمص والأذكار (متاح للجميع)
  if text in ["طقس", "جو", "الطقس", "الجو"]:
    await send_homs_weather(update, context)
    return

  if norm_text in ["ذكر", "اذكار", "أذكار"]:
    if AZKAR_LIST:
      await update.message.reply_text(f"🌿 {random.choice(AZKAR_LIST)}")
    return

  # 3) فحص مخالفات الأعضاء العاديين
  if check_flood(chat.id, user.id, norm_text):
    try:
      await update.message.delete()
      until = datetime.now(TZ) + timedelta(minutes=FLOOD_MUTE_MINUTES)
      await apply_mute(context, chat.id, user.id, until)
      await notify_owner_silent(
          context,
          f"تم كتم `{user.id}` ({get_full_name(user) or '—'}) لمدة {FLOOD_MUTE_MINUTES} دقيقة بسبب التكرار/الإغراق في ({chat.title or chat.id}).",
      )
    except Exception as e:
      logger.error(f"خطأ في كتم الإغراق: {e}")
    return

  has_entity_link = any(
      ent.type in ["url", "text_link"]
      for ent in (
          update.message.entities or update.message.caption_entities or []
      )
  )
  if has_entity_link or URL_REGEX.search(text):
    try:
      await update.message.delete()
      await apply_mute(context, chat.id, user.id, until_dt=None)
    except Exception as e:
      logger.error(f"خطأ في حظر رابط: {e}")
    return

  if any(contains_word(norm_text, w) for w in DATA["ban_words"]):
    try:
      await update.message.delete()
      await context.bot.ban_chat_member(chat_id=chat.id, user_id=user.id)
    except Exception as e:
      logger.error(f"خطأ في الحظر الفوري: {e}")
    return

  if any(contains_word(norm_text, w) for w in DATA["abusive_words"]):
    try:
      await update.message.delete()
    except Exception as e:
      logger.error(f"خطأ في حذف كلمة مسيئة: {e}")
    return

  # فحص الاسم فقط للعضو المكتوم بسبب الاسم ليُفك كتمه تلقائياً فور تعديله
  if f"{chat.id}:{user.id}" in DATA["nameless_muted"]:
    await check_name_change(update, context)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
  if not update.message:
    return

  keyboard = InlineKeyboardMarkup([
      [
          InlineKeyboardButton(
              "🕌 أوقات الصلاة (حمص)", callback_data="quick_prayer"
          ),
          InlineKeyboardButton(
              "🌤️ الطقس في حمص", callback_data="quick_weather"
          ),
      ],
      [
          InlineKeyboardButton("⚙️ لوحة التحكم", callback_data="quick_panel"),
          InlineKeyboardButton("ℹ️ معلومات البوت", callback_data="quick_info"),
      ],
  ])

  await update.message.reply_text(
      "أهلاً بك، البوت يعمل وجاهز لخدمتك.\n"
      "اختر أحد الخيارات السريعة بالأسفل أو استخدم الأوامر المباشرة:",
      reply_markup=keyboard,
  )


async def start_callback_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
  query = update.callback_query
  if not query or not query.data or not query.message:
    return

  await query.answer()

  if query.data == "quick_prayer":
    try:
      prayer_msg = await fetch_prayer_times_text()
      await query.message.reply_text(prayer_msg, parse_mode=ParseMode.MARKDOWN)
    except Exception:
      await query.message.reply_text("تعذر جلب أوقات الصلاة حالياً.")
  elif query.data == "quick_weather":
    try:
      weather_msg = await fetch_homs_weather_text()
      await query.message.reply_text(weather_msg, parse_mode=ParseMode.MARKDOWN)
    except Exception:
      await query.message.reply_text("تعذر جلب حالة الطقس حالياً.")
  elif query.data == "quick_panel":
    await query.message.reply_text(
        "استخدم الأمر /panel لفتح لوحة التحكم (للمالك)."
    )
  elif query.data == "quick_info":
    await query.message.reply_text(
        "استخدم الأمر /info لعرض معلومات الحساب أو /stats لعرض الإحصائيات."
    )


# --- تشغيل البوت وجدولة المهام ---
def main():
  loop = asyncio.new_event_loop()
  asyncio.set_event_loop(loop)

  app = ApplicationBuilder().token(BOT_TOKEN).build()

  job_queue = app.job_queue
  if job_queue:
    job_queue.run_repeating(check_scheduled_chats, interval=60, first=10)
    job_queue.run_repeating(maintenance_tick, interval=60, first=15)
    job_queue.run_repeating(check_prayer_alerts, interval=30, first=20)
    if ZIKR_INTERVAL_MINUTES > 0:
      job_queue.run_repeating(
          send_periodic_zikr,
          interval=ZIKR_INTERVAL_MINUTES * 60,
          first=ZIKR_INTERVAL_MINUTES * 60,
      )

  app.add_handler(CommandHandler("start", cmd_start))
  app.add_handler(CommandHandler("panel", cmd_panel))
  app.add_handler(CommandHandler("info", cmd_info))
  app.add_handler(CommandHandler("stats", cmd_stats))
  app.add_handler(CommandHandler("prayer", cmd_prayer))
  app.add_handler(CommandHandler("mute", cmd_mute_day))
  app.add_handler(CommandHandler("unmute", cmd_unmute))
  app.add_handler(CommandHandler("unban", cmd_unban))
  app.add_handler(CommandHandler("setwelcome", cmd_set_welcome))
  app.add_handler(CommandHandler("restart", cmd_restart))

  app.add_handler(CommandHandler("addbad", cmd_addbad))
  app.add_handler(CommandHandler("delbad", cmd_delbad))
  app.add_handler(CommandHandler("addban", cmd_addban))
  app.add_handler(CommandHandler("delban", cmd_delban))

  app.add_handler(
      CallbackQueryHandler(start_callback_handler, pattern="^quick_")
  )
  app.add_handler(CallbackQueryHandler(handle_panel_buttons))

  app.add_handler(
      ChatMemberHandler(track_member_join, ChatMemberHandler.CHAT_MEMBER)
  )
  app.add_handler(
      MessageHandler(
          (filters.TEXT | filters.CAPTION) & (~filters.COMMAND),
          monitor_messages,
      )
  )

  logger.info("البوت يعمل ...")
  app.run_polling(
      allowed_updates=["message", "chat_member", "callback_query"]
  )


if __name__ == "__main__":
  main()
