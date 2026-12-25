from django.db.models import Q

from .models import StockAlertMode


LOW_STOCK_LIMIT = 100
STOCK_ALERT_FILTERS = {
    "out": Q(balance__lte=0),
    "low": Q(balance__gt=0) & (
        Q(stock_alert_mode=StockAlertMode.MARK)
        | Q(balance__lte=LOW_STOCK_LIMIT, stock_alert_mode=StockAlertMode.AUTO)
    ),
    "ignored": Q(balance__gt=0, stock_alert_mode=StockAlertMode.IGNORE),
}
