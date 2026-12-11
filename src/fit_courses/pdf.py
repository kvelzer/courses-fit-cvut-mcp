"""Extract a bounded page range or inspect page metadata in a disposable subprocess."""

import io
import json
import sys

MAX_PAGES_PER_CALL = 30
TEXT_BUDGET = 16000
FULL_TEXT_BUDGET = 2_000_000


def _resolve(obj):
    return obj.get_object() if hasattr(obj, "get_object") else obj


def count_images(page, *, max_depth=4):
    """Count image XObjects on a page without decoding image pixel streams."""
    seen = set()

    def walk(container, depth):
        if depth > max_depth or not isinstance(container, dict):
            return 0
        resources = _resolve(container.get("/Resources"))
        if not isinstance(resources, dict):
            return 0
        xobjects = _resolve(resources.get("/XObject"))
        if not isinstance(xobjects, dict):
            return 0
        total = 0
        for raw in xobjects.values():
            ref = getattr(raw, "idnum", None)
            if ref is not None:
                if ref in seen:
                    continue
                seen.add(ref)
            obj = _resolve(raw)
            if not isinstance(obj, dict):
                continue
            subtype = obj.get("/Subtype")
            if subtype == "/Image":
                total += 1
            elif subtype == "/Form":
                total += walk(obj, depth + 1)
        return total

    try:
        return walk(page, 0)
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0


def page_label(labels, number):
    try:
        return str(labels[number - 1])
    except (IndexError, TypeError):
        return str(number)


def extract(data, start, end, offset):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    count = len(reader.pages)
    if count < 1 or not 1 <= start <= count or end < start:
        return {"error": "INVALID_RANGE: Page range is outside this PDF."}
    rows = []
    budget = TEXT_BUDGET
    try:
        labels = reader.page_labels
    except (AttributeError, KeyError, TypeError, ValueError):
        labels = []
    last_target = min(end, count, start + MAX_PAGES_PER_CALL - 1)
    for number in range(start, last_target + 1):
        page_obj = reader.pages[number - 1]
        text = page_obj.extract_text() or ""
        if offset > len(text):
            return {"error": "INVALID_RANGE: Offset is outside the selected PDF page."}
        piece = text[offset : offset + budget]
        rows.append(
            {
                "page": number,
                "label": page_label(labels, number),
                "text": piece,
                "has_text": bool(text.strip()),
                "image_count": count_images(page_obj),
            }
        )
        budget -= len(piece)
        if offset + len(piece) < len(text):
            return {
                "pages": rows,
                "total_pages": count,
                "next_page": number,
                "next_offset": offset + len(piece),
            }
        offset = 0
        if not budget:
            break
    last = rows[-1]["page"]
    return {
        "pages": rows,
        "total_pages": count,
        "next_page": last + 1 if last < count else None,
        "next_offset": 0,
    }


def full_text(data, char_budget=FULL_TEXT_BUDGET):
    """Extract every page's text for indexing, stopping at a total character budget."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    try:
        labels = reader.page_labels
    except (AttributeError, KeyError, TypeError, ValueError):
        labels = []
    rows = []
    for number, page_obj in enumerate(reader.pages, start=1):
        text = " ".join((page_obj.extract_text() or "").split())
        if len(text) > char_budget:
            text = text[:char_budget]
        char_budget -= len(text)
        rows.append({"page": number, "label": page_label(labels, number), "text": text})
        if char_budget <= 0:
            return {"pages": rows, "total_pages": len(reader.pages), "truncated": True}
    return {"pages": rows, "total_pages": len(reader.pages), "truncated": False}


def page_info(data, number):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    count = len(reader.pages)
    if count < 1 or not 1 <= number <= count:
        return {"error": "INVALID_RANGE: Page number is outside this PDF."}
    try:
        labels = reader.page_labels
    except (AttributeError, KeyError, TypeError, ValueError):
        labels = []
    return {
        "page": number,
        "label": page_label(labels, number),
        "total_pages": count,
    }


def apply_limits():
    try:
        import resource
    except ImportError:
        return
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    except (ValueError, OSError):
        pass
    if sys.platform.startswith("linux"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2,) * 2)
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    apply_limits()
    raw = sys.stdin.buffer.read()
    if len(sys.argv) == 3 and sys.argv[1] == "info":
        result = page_info(raw, int(sys.argv[2]))
    elif len(sys.argv) == 2 and sys.argv[1] == "text":
        result = full_text(raw)
    else:
        result = extract(raw, *map(int, sys.argv[1:]))
    print(json.dumps(result))
