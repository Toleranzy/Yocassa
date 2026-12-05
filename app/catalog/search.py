from unicodedata import normalize


def normalize_catalog_name(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())
