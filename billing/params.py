"""14/12/2026 — lecture des paramètres de requête : une valeur mal formée donne une erreur 400, jamais une 500."""
from django.utils.dateparse import parse_date
from rest_framework.exceptions import ValidationError


def int_param(value, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError({name: f"Entier attendu, reçu {value!r}."})


def date_param(value, name: str):
    try:
        d = parse_date(str(value))
    except ValueError:
        d = None
    if d is None:
        raise ValidationError({name: f"Date attendue (AAAA-MM-JJ), reçu {value!r}."})
    return d
