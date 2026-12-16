"""HTML documents: main article text is extracted, page chrome is not."""

from src.ingestion.document_extractor import extract_pages_from_document

ARTICLE = " ".join(["Bơm ly tâm cần được mồi nước trước khi khởi động để tránh chạy khô."] * 6)
HTML = f"""<html><head><title>Hướng dẫn</title></head><body>
<nav><a href="/">Trang chủ</a> | <a href="/lien-he">Liên hệ menu điều hướng</a></nav>
<article><h1>Vận hành bơm</h1><p>{ARTICLE}</p><p>{ARTICLE}</p></article>
<footer>Bản quyền chân trang 2026</footer></body></html>"""


def test_html_extraction_main_text(tmp_path):
    path = tmp_path / "guide.html"
    path.write_text(HTML, encoding="utf-8")
    pages = extract_pages_from_document(str(path))
    assert len(pages) == 1 and pages[0]["page_number"] == 1
    text = pages[0]["text"]
    assert "mồi nước" in text
    assert "menu điều hướng" not in text and "chân trang" not in text


def test_html_without_article_falls_back_to_visible_text(tmp_path):
    path = tmp_path / "tiny.html"
    path.write_text("<html><body><div>Ngắn gọn</div><script>var x=1;</script></body></html>", encoding="utf-8")
    text = extract_pages_from_document(str(path))[0]["text"]
    assert "Ngắn gọn" in text and "var x" not in text
