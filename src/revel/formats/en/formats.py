"""English writes the day before the month and uses a 24-hour clock (#2108).

These override Django's US defaults (``DATETIME_FORMAT`` etc.). The other languages keep Django's own.
"""

DATE_FORMAT = "j F Y"
DATETIME_FORMAT = "j F Y, H:i"
TIME_FORMAT = "H:i"
MONTH_DAY_FORMAT = "j F"
SHORT_DATE_FORMAT = "d/m/Y"
SHORT_DATETIME_FORMAT = "d/m/Y H:i"
