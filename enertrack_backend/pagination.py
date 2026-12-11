"""Pagination DRF qui respecte ?page_size= (20 par défaut, 10 000 au plus).

La pagination globale (PageNumberPagination) ignore ?page_size= : les exports qui demandent
page_size=9999 ne recevaient que 20 lignes, et les écrans paginés à 25/50 sautaient des lignes.
"""
from rest_framework.pagination import PageNumberPagination


class PageSizePagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 10000
