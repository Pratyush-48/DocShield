import io
import re
import zipfile
from typing import Optional
from urllib.parse import unquote

from lxml import etree

from .redaction_service import UnsupportedDocumentError

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
COMPAT_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
RELATIONSHIP_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
NAMESPACES = {"w": WORD_NS, "mc": COMPAT_NS}

VISIBLE_TEXT_TAGS = (f"{{{WORD_NS}}}t", f"{{{WORD_NS}}}delText")
FIELD_CODE_TAGS = (f"{{{WORD_NS}}}instrText",)
AUTHOR_ATTR = f"{{{WORD_NS}}}author"
INITIALS_ATTR = f"{{{WORD_NS}}}initials"

BLOCK_CHAR = "█"
MAX_UNPACKED_BYTES = 150 * 1024 * 1024

TEXT_PARTS = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$")
RELATIONSHIP_PARTS = re.compile(r"^word/_rels/.+\.rels$")
PROPERTY_PARTS = frozenset({"docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"})
NO_MATCH = re.compile(r"(?!)")

_parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)


def _open_package(data: bytes) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise UnsupportedDocumentError("The Word file is corrupted.") from error
    if sum(info.file_size for info in archive.infolist()) > MAX_UNPACKED_BYTES:
        raise UnsupportedDocumentError("The Word file is too large once unpacked.")
    if "word/document.xml" not in archive.namelist():
        raise UnsupportedDocumentError("This is not a valid Word document.")
    return archive


def _parse(content: bytes) -> etree._Element:
    return etree.fromstring(content, _parser)


def _serialize(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _text_part_names(archive: zipfile.ZipFile) -> list[str]:
    names = [name for name in archive.namelist() if TEXT_PARTS.match(name)]
    return sorted(names, key=lambda name: (name != "word/document.xml", name))


def _paragraph_groups(root: etree._Element, tags: tuple[str, ...]) -> list[list[etree._Element]]:
    """Group text nodes by their nearest paragraph, so nested paragraphs (text boxes, tables in cells) stay separate."""
    groups: dict[etree._Element, list[etree._Element]] = {}
    for node in root.iter(*tags):
        owners = node.xpath("ancestor::w:p[1]", namespaces=NAMESPACES)
        if owners:
            groups.setdefault(owners[0], []).append(node)
    return list(groups.values())


def _is_fallback_copy(group: list[etree._Element]) -> bool:
    return bool(group[0].xpath("ancestor::mc:Fallback", namespaces=NAMESPACES))


def extract_paragraphs(data: bytes) -> list[str]:
    archive = _open_package(data)
    paragraphs: list[str] = []
    for name in _text_part_names(archive):
        root = _parse(archive.read(name))
        for group in _paragraph_groups(root, VISIBLE_TEXT_TAGS):
            if _is_fallback_copy(group):
                continue
            text = "".join(node.text or "" for node in group)
            if text.strip():
                paragraphs.append(text)
    return paragraphs


def _term_pattern(terms: list[str]) -> re.Pattern[str]:
    words_by_term = {tuple(term.split()) for term in terms}
    ordered = sorted((words for words in words_by_term if words), key=lambda words: len(" ".join(words)), reverse=True)
    if not ordered:
        return NO_MATCH
    alternatives = (r"\s+".join(re.escape(word) for word in words) for words in ordered)
    return re.compile("|".join(alternatives), re.IGNORECASE)


def _mask_group(group: list[etree._Element], pattern: re.Pattern[str]) -> None:
    originals = [node.text or "" for node in group]
    joined = "".join(originals)
    masked = pattern.sub(lambda found: BLOCK_CHAR * len(found.group()), joined)
    if masked == joined:
        return
    offset = 0
    for node, original in zip(group, originals):
        piece = masked[offset : offset + len(original)]
        offset += len(original)
        if piece != original:
            node.text = piece


def _anonymize_authors(root: etree._Element) -> None:
    for element in root.xpath("//*[@w:author or @w:initials]", namespaces=NAMESPACES):
        if element.get(AUTHOR_ATTR) is not None:
            element.set(AUTHOR_ATTR, "Author")
        if element.get(INITIALS_ATTR) is not None:
            element.set(INITIALS_ATTR, "A")


def _mask_part(content: bytes, pattern: re.Pattern[str]) -> bytes:
    root = _parse(content)
    for tags in (VISIBLE_TEXT_TAGS, FIELD_CODE_TAGS):
        for group in _paragraph_groups(root, tags):
            _mask_group(group, pattern)
    _anonymize_authors(root)
    return _serialize(root)


def _neutralize_links(content: bytes, pattern: re.Pattern[str]) -> bytes:
    root = _parse(content)
    for relationship in root.iter(f"{{{RELATIONSHIP_NS}}}Relationship"):
        if relationship.get("TargetMode") != "External":
            continue
        if pattern.search(unquote(relationship.get("Target", ""))):
            relationship.set("Target", "about:blank")
    return _serialize(root)


def _empty_properties(content: bytes) -> bytes:
    root = _parse(content)
    for child in list(root):
        root.remove(child)
    return _serialize(root)


def _rewrite(archive: zipfile.ZipFile, replacements: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for info in archive.infolist():
            replacement: Optional[bytes] = replacements.get(info.filename)
            target.writestr(info, replacement if replacement is not None else archive.read(info.filename))
    return output.getvalue()


def redact_package(data: bytes, terms: list[str]) -> bytes:
    pattern = _term_pattern(terms)
    archive = _open_package(data)
    replacements: dict[str, bytes] = {}
    for name in archive.namelist():
        if TEXT_PARTS.match(name):
            replacements[name] = _mask_part(archive.read(name), pattern)
        elif RELATIONSHIP_PARTS.match(name):
            replacements[name] = _neutralize_links(archive.read(name), pattern)
        elif name in PROPERTY_PARTS:
            replacements[name] = _empty_properties(archive.read(name))
    return _rewrite(archive, replacements)
