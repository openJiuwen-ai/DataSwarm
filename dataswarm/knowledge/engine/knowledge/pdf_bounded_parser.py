# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated PDF adapter: bounded decompression, then existing page extraction."""
from __future__ import annotations

import io
import json
import sys
import zlib

from .document_cleaning import DocumentQualityError
from .document_limits import MAX_EXPANDED_BYTES, check_size, check_texts


def parse_pdf(path: str) -> dict:
    """Decode all streams under one cumulative budget in this child only."""
    import pdfplumber
    from pdfminer import pdftypes
    from pdfminer.ccitt import CCITTFaxDecoder
    from pdfminer.lzw import LZWDecoder
    from semantica.parse import PDFParser

    total = 0
    original_decode = pdftypes.PDFStream.decode
    original_zlib = pdftypes.zlib
    original_lzw = pdftypes.lzwdecode
    original_rle = pdftypes.rldecode
    original_ccitt = pdftypes.ccittfaxdecode

    def bounded_join(parts):
        output = bytearray()
        for part in parts:
            check_size(total + len(output) + len(part), MAX_EXPANDED_BYTES, "PDF 解码流")
            output.extend(part)
        return bytes(output)

    class BoundedZlib:
        error = zlib.error

        @staticmethod
        def decompress(data):
            decoder = zlib.decompressobj()
            try:
                output = decoder.decompress(data, MAX_EXPANDED_BYTES - total + 1)
            except zlib.error as exc:
                # Prevent pdfminer's corrupt-stream fallback from performing
                # another, unbounded decompression outside this adapter.
                raise DocumentQualityError("document_parse_limit", "PDF 压缩流损坏，请修复后上传", {}) from exc
            check_size(total + len(output), MAX_EXPANDED_BYTES, "PDF 解码流")
            if decoder.unconsumed_tail:
                check_size(MAX_EXPANDED_BYTES + 1, MAX_EXPANDED_BYTES, "PDF 解码流")
            if not decoder.eof:
                raise DocumentQualityError("document_parse_limit", "PDF 压缩流损坏，请修复后上传", {})
            return output

    def bounded_rle(data):
        def parts():
            index = 0
            while index < len(data):
                size = data[index]
                index += 1
                if size == 128:
                    return
                if size < 128:
                    yield data[index:index + size + 1]
                    index += size + 1
                else:
                    yield data[index:index + 1] * (257 - size)
                    index += 1
        return bounded_join(parts())

    def bounded_ccitt(data, params):
        columns = int(params.get("Columns", 1728))
        check_size(total + max(0, columns), MAX_EXPANDED_BYTES, "PDF 解码行")
        if columns <= 0 or params.get("K") != -1:
            raise DocumentQualityError("document_parse_limit", "PDF 传真压缩参数不受支持，请转换 PDF 后上传", {})

        class BoundedFax(CCITTFaxDecoder):
            def output_line(self, y, bits):
                check_size(total + len(self._buf) + (len(bits) + 7) // 8,
                           MAX_EXPANDED_BYTES, "PDF 解码流")
                super().output_line(y, bits)

        parser = BoundedFax(columns, bytealign=bool(params.get("EncodedByteAlign")),
                            reversed=bool(params.get("BlackIs1")))
        parser.feedbytes(data)
        return parser.close()

    def decode(stream):
        nonlocal total
        for _filter, params in stream.get_filters():
            if params and "Predictor" in params:
                columns = int(params.get("Columns", 1))
                colors = int(params.get("Colors", 1))
                bits = int(params.get("BitsPerComponent", 8))
                check_size(total + max(0, columns * colors * bits), MAX_EXPANDED_BYTES, "PDF 预测器")
        original_decode(stream)
        total += len(stream.data or b"")
        check_size(total, MAX_EXPANDED_BYTES, "PDF 解码流")

    pdftypes.zlib = BoundedZlib
    pdftypes.lzwdecode = lambda data: bounded_join(LZWDecoder(io.BytesIO(data)).run())
    pdftypes.rldecode = bounded_rle
    pdftypes.ccittfaxdecode = bounded_ccitt
    pdftypes.PDFStream.decode = decode
    try:
        parser = PDFParser()
        with pdfplumber.open(path) as pdf:
            # Includes unreferenced/image streams, not only extracted text.
            seen = set()
            for xref in pdf.doc.xrefs:
                for objid in xref.get_objids():
                    if objid in seen:
                        continue
                    seen.add(objid)
                    obj = pdf.doc.getobj(objid)
                    if isinstance(obj, pdftypes.PDFStream):
                        obj.get_data()
            pages = []
            for number, page in enumerate(pdf.pages, 1):
                parsed = parser._parse_page(page, number, {})
                pages.append(parsed.__dict__)
                check_texts(str(p.get("text") or "") for p in pages)
            metadata = parser._extract_metadata(pdf).__dict__
            metadata["page_count"] = len(pages)
            return {"metadata": metadata, "pages": pages,
                    "full_text": "\n\n".join(p["text"] for p in pages), "total_pages": len(pages)}
    finally:
        pdftypes.PDFStream.decode = original_decode
        pdftypes.zlib = original_zlib
        pdftypes.lzwdecode = original_lzw
        pdftypes.rldecode = original_rle
        pdftypes.ccittfaxdecode = original_ccitt


def main() -> None:
    """Emit a structured response without exposing PDF contents on failures."""
    # Other parser allocations (fonts, tables, predictors) also have a ceiling.
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
    except ImportError:
        pass
    try:
        parsed = parse_pdf(sys.argv[1])
        print(json.dumps({"parsed": parsed}, ensure_ascii=False, default=str))
    except DocumentQualityError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail, "quality": exc.quality}))
    except Exception:
        print(json.dumps({"error": "document_parse_limit", "detail": "PDF 无法安全解析，请修复或拆分文档"}))


if __name__ == "__main__":
    main()
