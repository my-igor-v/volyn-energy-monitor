"""Strict public paths shared by the reader and the offline checkpoint validator."""
import re
from datetime import datetime

PATHS = {
    "volynoblenergo": r"energy\.volyn\.ua/pro-tovarystvo/novyny/[0-9]{2}/[0-9]{2}/[0-9]{2}/?",
    "suspilne": r"suspilne\.media/(?:[a-z-]+/)?[0-9]+-[a-z0-9-]+/?",
    "ukrinform": r"www\.ukrinform\.ua/rubric-[a-z-]+/[0-9]+-[a-z0-9-]+\.html",
    "interfax": r"interfax\.com\.ua/news/[a-z-]+/[0-9]+\.html",
    "kmu": r"www\.kmu\.gov\.ua/news/[a-z0-9-]+/?",
}

def trusted(publisher, url):
    return (publisher in PATHS and len(url) <= 512 and
            bool(re.fullmatch("https://" + PATHS[publisher], url)))


def canonical(publisher, platform, url):
    if platform != ("html" if publisher == "volynoblenergo" else "rss"):
        return ""
    clean = url.split("#", 1)[0].split("?", 1)[0]
    if not trusted(publisher, clean):
        return ""
    path = clean.split("/", 3)[3]
    if publisher == "volynoblenergo":
        try:
            datetime.strptime(path.rstrip("/").split("novyny/")[1], "%y/%m/%d")
        except ValueError:
            return ""
    elif (re.search(r"(?:^|[-/])(?:token|secret|private|user|session|auth|key|preview|draft|admin|password|access|invite|reset|signed|api|uuid|id)(?:[-/.]|$)", path)
          or re.search(r"--|[a-z0-9]{25}|[a-f0-9]{16}|\d{10}|[a-z]\d+[a-z]", path)
          or re.search(r"[a-f0-9]{8}-[a-f0-9]{4}-", path)
          or any(re.search("[a-z]", word) and re.search("[0-9]", word)
                 for word in re.split(r"[-/.]", path))):
        return ""
    return clean
