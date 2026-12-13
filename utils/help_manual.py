"""Catálogo, recursos locais e pesquisa do manual da Central de Ajuda."""

from dataclasses import dataclass
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import unicodedata


_IDENTIFIER = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
_PATH_PART = re.compile(r"[a-zA-Z0-9_-](?:[a-zA-Z0-9._-]*[a-zA-Z0-9_-])?")
_TOPIC_URL = re.compile(rf"help:({_IDENTIFIER.pattern})(?:#({_IDENTIFIER.pattern}))?")
_ANCHOR_URL = re.compile(rf"#({_IDENTIFIER.pattern})")
_IMAGE_URL = re.compile(rf"help-image:({_IDENTIFIER.pattern})")
_HTML_BLOCKS = frozenset("h1 h2 h3 h4 h5 h6 p div section article header footer blockquote li dl dt dd tr td th caption br hr pre".split())
_HTML_TAGS = _HTML_BLOCKS | frozenset(
    "html head title meta body a img b big strong em i small u s span code kbd samp sub sup tt ul ol table thead tbody tfoot col colgroup font".split()
)
_HTML_ATTRIBUTES = frozenset("id class lang dir title align valign style width height bgcolor".split())
_TAG_ATTRIBUTES = {
    "a": frozenset({"name", "href"}), "img": frozenset({"src", "alt"}),
    "table": frozenset({"cellpadding", "cellspacing", "border", "summary"}),
    "td": frozenset({"colspan", "rowspan"}), "th": frozenset({"colspan", "rowspan"}),
    "ol": frozenset({"start", "type"}), "li": frozenset({"value"}),
    "meta": frozenset({"charset"}), "font": frozenset({"color", "face", "size"}),
}
_UNSAFE_CSS = re.compile(r"url|[\\@<]", re.IGNORECASE)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)


class ManualError(Exception):
    """Indica um recurso local indisponível ou inválido."""


@dataclass(frozen=True)
class ManualTopic:
    identifier: str
    title: str
    page: str
    anchor: str
    icon: str
    children: tuple["ManualTopic", ...]


@dataclass(frozen=True)
class ManualPage:
    html: str
    text_parts: tuple[str, ...]
    anchors: dict[str, int]
    images: frozenset[str]


@dataclass(frozen=True)
class SearchResult:
    topic: ManualTopic
    chapter: str
    snippet: str
    title_matches: tuple[tuple[int, int], ...]
    snippet_matches: tuple[tuple[int, int], ...]


def manual_directory() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller: extração temporária no OneFile e recursos internos no OneDir.
        # Não procurar ao lado do executável: uma cópia antiga poderia ocultar o manual da versão atual.
        bundle = Path(sys._MEIPASS).resolve()
        # No .app OneDir, o PyInstaller coloca dados em Contents/Resources e
        # cria links em Frameworks. Use o destino real sem relaxar a validação do manual.
        if (bundle.name == "Frameworks" and bundle.parent.name == "Contents"
                and bundle.parent.parent.suffix == ".app"):
            bundle = bundle.parent / "Resources"
        return bundle / "manual"
    return Path(__file__).resolve().parents[1] / "manual"


def topic_link(url: str):
    match = _TOPIC_URL.fullmatch(url)
    if match:
        return match[1], match[2] or ""
    match = _ANCHOR_URL.fullmatch(url)
    return ("", match[1]) if match else None


def image_link(url: str) -> str | None:
    match = _IMAGE_URL.fullmatch(url)
    return match[1] if match else None


def _check_css(css):
    if _UNSAFE_CSS.search(_CSS_COMMENT.sub("", css)):
        raise ManualError("CSS")


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ManualError("Manifesto")
    return result


def _path_parts(path, directory, suffix):
    if not isinstance(path, str):
        raise ManualError("Caminho")
    parts = path.split("/")
    if (tuple(parts[:len(directory)]) != directory or len(parts) <= len(directory)
            or any(not _PATH_PART.fullmatch(part) for part in parts)
            or not parts[-1].endswith(suffix)):
        raise ManualError("Caminho")
    return parts


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text_parts = []
        self.anchors = {}
        self.images = set()
        self.in_head = False

    def handle_starttag(self, tag, attrs):
        if tag not in _HTML_TAGS:
            raise ManualError("HTML")
        allowed = _HTML_ATTRIBUTES | _TAG_ATTRIBUTES.get(tag, frozenset())
        for name, value in attrs:
            if name not in allowed or value is None:
                raise ManualError("HTML")
            if name == "href" and topic_link(value) is None:
                raise ManualError("Link")
            if name == "src":
                identifier = image_link(value)
                if identifier is None:
                    raise ManualError("Imagem")
                self.images.add(identifier)
            if name == "style":
                _check_css(value)
            if name in {"id", "name"}:
                if not _IDENTIFIER.fullmatch(value) or value in self.anchors:
                    raise ManualError("Âncora")
                self.anchors[value] = len(self.text_parts)
        if tag == "head":
            self.in_head = True
        if tag in _HTML_BLOCKS:
            self.text_parts.append(" ")
        if tag == "img":
            self.text_parts.extend((" ", dict(attrs).get("alt", ""), " "))

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
        if tag in _HTML_BLOCKS:
            self.text_parts.append(" ")

    def handle_data(self, data):
        if not self.in_head:
            self.text_parts.append(data)


def _fold(text):
    return "".join(char for char in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(char))


def _match_spans(text, terms):
    folded = []
    positions = []
    for index, character in enumerate(text):
        value = _fold(character)
        folded.append(value)
        positions.extend([index] * len(value))
    ranges = []
    for match in re.finditer("|".join(map(re.escape, terms)), "".join(folded)):
        start, end = positions[match.start()], positions[match.end() - 1] + 1
        if ranges and start < ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return tuple(ranges)


def _excerpt(text, hit, match_length):
    start = max(0, hit - 45)
    if start:
        boundary = text.rfind(" ", 0, start + 1)
        if boundary >= 0:
            start = boundary + 1
    end = min(len(text), max(start + 155, hit + match_length))
    if end < len(text):
        boundary = text.rfind(" ", hit + match_length, end + 1)
        if boundary >= 0:
            end = boundary
    return ("… " if start else "") + text[start:end].strip() + (" …" if end < len(text) else "")


class HelpManual:
    """Abre o catálogo agora e carrega capítulos e imagens conforme o uso."""

    def __init__(self, root: Path | None = None, *, locale: str = "pt-BR"):
        candidate = Path(root) if root is not None else manual_directory()
        try:
            self.root = candidate.resolve(strict=True)
            expected_parent = candidate.parent.resolve(strict=True)
            if not self.root.is_dir() or self.root != expected_parent / candidate.name:
                raise ManualError("Pasta do manual")
            manifest = json.loads(self._read("manifest.json", (), ".json"), object_pairs_hook=_unique_keys)
        except (OSError, RuntimeError, ValueError) as error:
            raise ManualError("Manifesto") from error
        if not isinstance(manifest, dict) or type(manifest.get("schema")) is not int or manifest["schema"] != 1:
            raise ManualError("Manifesto")
        locales = manifest.get("locales")
        if (not isinstance(locales, list) or not locales or len(locales) > 2
                or any(value not in ("pt-BR", "en") for value in locales)
                or len(set(locales)) != len(locales)):
            raise ManualError("Idiomas")
        self.locales = tuple(locales)
        self.locale = locale if locale in locales else "en" if "en" in locales else locales[0]
        images = manifest.get("images", {})
        if not isinstance(images, dict):
            raise ManualError("Imagens")
        for identifier, image in images.items():
            if not _IDENTIFIER.fullmatch(identifier):
                raise ManualError("Imagem")
            _path_parts(image, ("images",), ".png")
        self._images = images

        chapters = manifest.get("chapters")
        if not isinstance(chapters, list) or not chapters:
            raise ManualError("Capítulos")
        identifiers = set()
        self.topics = {}
        self.chapter_titles = {}
        try:
            self.chapters = tuple(self._topic(chapter, identifiers) for chapter in chapters)
            for chapter in self.chapters:
                self._add_to_index(chapter, chapter.title)
        except RecursionError as error:
            raise ManualError("Capítulos") from error
        introductions = manifest.get("introductions", {})
        if (not isinstance(introductions, dict)
                or any(not isinstance(identifier, str) or identifier not in self.topics
                       for identifier in introductions.values())):
            raise ManualError("Introduções")
        self.introductions = introductions
        self._pages = {}
        self._search_index = None
        self.search_has_unavailable_pages = False

    def _topic(self, data, seen, inherited_pages=None):
        if not isinstance(data, dict):
            raise ManualError("Seção")
        identifier = data.get("id")
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier) or identifier in seen:
            raise ManualError("Seção")
        seen.add(identifier)
        titles = data.get("titles")
        if (not isinstance(titles, dict) or set(titles) != set(self.locales)
                or any(not isinstance(title, str) or not title.strip() for title in titles.values())):
            raise ManualError("Título")
        pages = data.get("pages", inherited_pages)
        if not isinstance(pages, dict) or set(pages) != set(self.locales):
            raise ManualError("Página")
        for language, path in pages.items():
            _path_parts(path, (language,), ".html")
        anchor = data.get("anchor", "")
        icon = data.get("icon", "")
        children = data.get("sections", [])
        if (not isinstance(anchor, str) or (anchor and not _IDENTIFIER.fullmatch(anchor))
                or not isinstance(icon, str) or not isinstance(children, list)):
            raise ManualError("Seção")
        return ManualTopic(identifier, titles[self.locale], pages[self.locale], anchor, icon,
                           tuple(self._topic(child, seen, pages) for child in children))

    def _add_to_index(self, topic, chapter_title):
        self.topics[topic.identifier] = topic
        self.chapter_titles[topic.identifier] = chapter_title
        for child in topic.children:
            self._add_to_index(child, chapter_title)

    def _file(self, value, directory, suffix):
        parts = _path_parts(value, directory, suffix)
        try:
            base = self.root.joinpath(*directory)
            path = self.root.joinpath(*parts).resolve(strict=True)
            if (base.resolve(strict=True) != base or not path.is_relative_to(base)
                    or path.suffix != suffix or not path.is_file()):
                raise ManualError("Caminho")
            return path
        except (OSError, RuntimeError) as error:
            raise ManualError("Arquivo") from error

    def _read(self, value, directory, suffix):
        try:
            return self._file(value, directory, suffix).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise ManualError("Arquivo") from error

    def stylesheet(self):
        css = self._read("style.css", (), ".css")
        _check_css(css)
        return css

    def image(self, identifier):
        if identifier not in self._images:
            raise ManualError("Imagem")
        return self._file(self._images[identifier], ("images",), ".png")

    def publication_files(self) -> set[str]:
        """Valida e lista os caminhos relativos usados nesta edição do manual."""
        self.stylesheet()
        files = {"manifest.json", "style.css"}
        used_images = set()
        for topic in self.topics.values():
            used_images.update(self.page(topic).images)
            files.add(topic.page)
        for identifier in used_images:
            self.image(identifier)
            files.add(self._images[identifier])
        return files

    def page(self, topic: ManualTopic) -> ManualPage:
        if topic.identifier not in self.topics or self.topics[topic.identifier] != topic:
            raise ManualError("Seção")
        cached = self._pages.get(topic.page)
        if cached is None:
            html = self._read(topic.page, (self.locale,), ".html")
            parser = _PageParser()
            try:
                parser.feed(html)
                parser.close()
            except (AssertionError, ValueError) as error:
                raise ManualError("HTML") from error
            if not "".join(parser.text_parts).strip():
                raise ManualError("Página")
            cached = ManualPage(html, tuple(parser.text_parts), parser.anchors, frozenset(parser.images))
            self._pages[topic.page] = cached
        if topic.anchor and topic.anchor not in cached.anchors:
            raise ManualError("Âncora")
        return cached

    def _index_text(self):
        # As âncoras de seções que dividem um arquivo delimitam seus trechos de pesquisa.
        sections = {}
        entries = []
        for topic in self.topics.values():
            try:
                page = self.page(topic)
            except ManualError:
                self.search_has_unavailable_pages = True
                continue
            offset = page.anchors[topic.anchor] if topic.anchor else 0
            sections.setdefault(topic.page, set()).add(offset)
            entries.append((topic, page, offset))
        index = []
        for topic, page, start in entries:
            end = min((offset for offset in sections[topic.page] if offset > start), default=len(page.text_parts))
            text = " ".join("".join(page.text_parts[start:end]).split())
            index.append((topic, text, _fold(topic.title), _fold(text)))
        return index

    def search(self, query: str) -> list[SearchResult]:
        phrase = _fold(" ".join(query.split()))
        if not phrase:
            return []
        if self._search_index is None:
            self._search_index = self._index_text()
        terms = tuple(dict.fromkeys((phrase, *phrase.split())))
        ranked = []
        for topic, text, title_folded, text_folded in self._search_index:
            if not all(term in title_folded or term in text_folded for term in phrase.split()):
                continue
            rank = 0 if phrase in title_folded else 1 if phrase in text_folded else 2
            matches = _match_spans(text, terms)
            hit = matches[0][0] if matches else 0
            snippet = _excerpt(text, hit, len(phrase))
            result = SearchResult(topic, self.chapter_titles[topic.identifier], snippet,
                                  _match_spans(topic.title, terms), _match_spans(snippet, terms))
            ranked.append((rank, result))
        return [result for _, result in sorted(ranked, key=lambda entry: entry[0])]
