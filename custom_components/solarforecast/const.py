"""Constants for the Solar Forecast integration."""
from datetime import timedelta

DOMAIN = "solarforecast"
# Hourly, so the hourly series follows new weather runs during the day.
# That is about 24-30 Open-Meteo requests per day, far below the free limit
# (also if every weather model of a request should count as one).
UPDATE_INTERVAL = timedelta(hours=1)

# Config entry keys
CONF_SOLAR_SENSOR = "solar_sensor"
CONF_LOCATION_MODE = "location_mode"
CONF_CITY = "city"
CONF_LATITUDE = "latitude"
CONF_LONGITUDE = "longitude"
CONF_LOCATION_NAME = "location_name"
CONF_TEMP_COEFFICIENT = "temp_coefficient"
CONF_CELL_TEMP_OFFSET = "cell_temp_offset"
CONF_TILT = "tilt"              # panel tilt in degrees (0 = flat, 90 = vertical), optional
CONF_AZIMUTH = "azimuth"        # 0 = north, 90 = east, 180 = south, 270 = west, optional
CONF_LEARN_FROM = "learn_from"  # ignore yields before this date (YYYY-MM-DD), optional

LOCATION_MODE_HOME = "home"
LOCATION_MODE_CITY = "city"

# ML algorithm constants
MAX_HISTORY = 30
MAX_PER_BUCKET = 10

BUCKET_SUNNY = "sunny"
BUCKET_MIXED = "mixed"
BUCKET_OVERCAST = "overcast"

BUCKET_SUNNY_THRESHOLD = 0.7
BUCKET_MIXED_THRESHOLD = 0.3

# Physical efficiency ratios per bucket
BUCKET_RATIOS = {
    BUCKET_SUNNY: 1.0,
    BUCKET_MIXED: 0.88,
    BUCKET_OVERCAST: 0.75,
}

# Temperature defaults (can be overridden by user)
DEFAULT_TEMP_COEFFICIENT = 0.004   # 0.4% loss per °C above STC
DEFAULT_CELL_TEMP_OFFSET = 10      # Estimated cell temp offset above air temp
STC_REFERENCE_TEMP = 25            # Standard Test Conditions reference temperature

# Weighted average: newest entry gets weight 10, oldest gets weight 1
WEIGHT_NEWEST = 10
WEIGHT_OLDEST = 1

# Open-Meteo API
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
OPEN_METEO_GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"

# Weather models whose mean is the forecast (weather_api.py). All of them are
# available worldwide. best_match, Open-Meteo's own choice of one model, is the
# fallback; it is not averaged in, because in many places it is one of these.
FORECAST_MODELS = ("icon_seamless", "ecmwf_ifs", "gfs_seamless", "meteofrance_seamless")
FALLBACK_MODEL = "best_match"
MIN_FORECAST_MODELS = 2     # fewer models with data for a day: fallback
# Marks where a stored forecast came from. Values learned with another source
# are fetched again, because every weather model has its own bias.
SOURCE_MEAN = "mean4"
SOURCE_SINGLE = "single"

FORECAST_DAYS = 8
ARCHIVE_LOOKBACK_DAYS = 30
MIN_YIELD_KWH = 0.5   # Minimum daily yield to accept as a valid training entry

# Upper limit of the optical index: a day above it is not learned, because the
# yield is likely wrong (wrong sensor, or several days reported as one). The
# index grows with the size of the system, so the limit is a multiple of the
# system's own median. On 312 real days no valid day was above 1.9 times the
# median of the last 10 or 30 days; three days reported as one mostly are.
INDEX_LIMIT_FACTOR = 2.0
INDEX_LIMIT_MIN_DAYS = 5    # fewer days: MIN_INDEX_LIMIT; skipped days are checked again later
MIN_INDEX_LIMIT = 4.0       # never stricter than this
MAX_INDEX_LIMIT = 100.0     # about 100 kWp in winter; above it the sensor is wrong

# Radiation correction (correction.py): measured / forecast radiation per bucket
RATIO_MIN_DAYS = 5          # fewer days in a bucket: no correction (1.0)
RATIO_MAX_DAYS = 20         # newest days per bucket that count
RATIO_LIMITS = (0.5, 2.5)   # clamp, protects against odd weather data
FORECAST_LOG_DAYS = 60      # logged morning forecasts kept

# Forecast accuracy (correction.py): morning forecast vs. real yield
ACCURACY_MIN_DAYS = 3       # fewer days: accuracy unknown
ACCURACY_MAX_DAYS = 30      # newest days that count

# Unique ID suffixes of the daily forecast sensors
FORECAST_DAY_LABELS = [
    "today",
    "tomorrow",
    "day_3",
    "day_4",
    "day_5",
    "day_6",
    "day_7",
    "day_8",
]

# Hourly model
HOURLY_BOOTSTRAP_DAYS = 60    # hours learned from the recorder on first start
HOURLY_MAX_DAYS = 400         # learned hours kept in storage
HOURLY_SENSOR_TICK = timedelta(minutes=5)  # refresh of "now" based sensors

# Sensor names
SENSOR_TODAY = "today"
SENSOR_TOMORROW = "tomorrow"
SENSOR_DAY_PREFIX = "day_"
SENSOR_MODEL_ACCURACY = "model_accuracy"
SENSOR_TRAINING_COUNT = "training_count"
SENSOR_TODAY_CONDITION = "today_condition"

# Frontend card bundled with this integration (auto-registered as a Lovelace resource)
CARD_FILENAME = "solarforecast-card.js"
CARD_URL_PATH = f"/{DOMAIN}_files"
