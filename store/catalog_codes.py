from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce, NullIf


def asin_match(value, *, prefix="", lookup="icontains"):
    return Q(**{f"{prefix}group__asin__{lookup}": value}) | Q(**{f"{prefix}legacy_asin__{lookup}": value})


def catalog_asin(prefix=""):
    return Coalesce(NullIf(F(f"{prefix}group__asin"), Value("")), F(f"{prefix}legacy_asin"), Value(""))
