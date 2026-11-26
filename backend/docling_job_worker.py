"""Isolated processor for the ontology document-job parse flow."""
import base64
from html.parser import HTMLParser
from io import BytesIO
import json
import logging
import re

from docling.datamodel.base_models import ConversionStatus
from docling.document_converter import DocumentStream
from trustgraph.base import ConsumerSpec, LibrarianSpec
from trustgraph.decoding.docling.processor import Processor

_SOURCE = re.compile(r"urn:doc:yunhe:p01:[0-9a-f-]{36}:[1-9][0-9]*")
log = logging.getLogger(__name__)


class PageContent(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.tables = []
        self.rows = None
        self.row = None
        self.cell = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.rows = []
        if tag == "tr" and self.rows is not None:
            self.row = []
        if tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        self.parts.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == "table" and self.rows is not None:
            self.tables.append(self.rows)
            self.rows = None

    @property
    def text(self):
        return " ".join(" ".join(self.parts).split())


class JobProcessor(Processor):
    def __init__(self, **params):
        super().__init__(**params)
        self.specifications = [s for s in self.specifications if isinstance(s, (ConsumerSpec, LibrarianSpec))]

    async def on_message(self, message, consumer, flow):
        source = message.value().document_id
        if not _SOURCE.fullmatch(source):
            log.warning("Ignored document outside the application parse protocol")
            return
        try:
            data = base64.b64decode(await flow.librarian.fetch_document_content(source, timeout=15), validate=True)
            converted = self.converter.convert(DocumentStream(name="source.pdf", stream=BytesIO(data)),
                                               max_num_pages=8, max_file_size=8 * 1024 * 1024,
                                               raises_on_error=True)
            if converted.status != ConversionStatus.SUCCESS or converted.errors:
                raise ValueError("Incomplete conversion")
            doc = converted.document
            page_count = max(doc.pages, default=0)
            pages = []
            for number, html, _, _ in self.get_page_texts(doc):
                if not 1 <= number <= page_count <= 8:
                    raise ValueError("Invalid physical page number")
                page = PageContent(html)
                if not page.text:
                    continue
                page_id = f"{source}:page:{number}"
                # shortcut: 每页一个文本块，需长页细粒度召回时再细分。
                chunk_id = page_id + ":chunk:1"
                pages.append({"page": number, "id": page_id, "text": page.text, "tables": page.tables,
                              "chunks": [{"id": chunk_id, "text": page.text}]})
            if not pages or sum(len(page["text"]) for page in pages) > 24000:
                raise ValueError("Empty document or too much text")
            for page in pages:
                await flow.librarian.save_child_document(page["id"], source, page["text"],
                                                         document_type="page", title=f"Page {page['page']}", timeout=15)
                for chunk in page["chunks"]:
                    await flow.librarian.save_child_document(chunk["id"], page["id"], chunk["text"], timeout=15)
            result = {"status": "succeeded", "source": source, "page_count": page_count, "pages": pages}
        except Exception as exc:
            log.warning("Docling job %s failed: %s", source, type(exc).__name__)
            result = {"status": "failed", "source": source}
        await flow.librarian.save_child_document(source + ":result", source, json.dumps(result, ensure_ascii=False),
                                                 document_type="job-result", kind="application/json", timeout=15)
        log.info("Docling job %s: %s", source, result["status"])


if __name__ == "__main__":
    JobProcessor.launch("ontology-docling-jobs", __doc__)
