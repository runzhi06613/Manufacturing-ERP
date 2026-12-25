from hashlib import sha256
from unicodedata import normalize


def receipt_key(source, reference=""):
    reference = " ".join(normalize("NFKC", reference).casefold().split())
    source = " ".join(normalize("NFKC", source).casefold().split())
    identity = f"reference:{reference}" if reference else f"source:{source}"
    return sha256(identity.encode()).hexdigest() if reference or source else None
